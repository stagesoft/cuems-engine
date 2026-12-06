# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A fake JACK server for the shared-client tests (1amfwm7mmq0).

libjack lets one thread at a time talk to a client: two requests on one
client's socket cross their replies or lose one ("Could not read result type"),
and a client closed under another thread's call is freed memory (the
SIGSEGV of jaen, 2026-12-04). This fake does not crash; it counts instead:

- ``max_inside``: the most threads inside calls of this world's clients at
  once (``__init__`` and ``close`` included). One JackConnectionManager owns
  every client of its world, so anything above 1 is the race (C1).
- ``after_close``: calls made on a client already closed (C2).
- ``double_close``: a client closed twice (C2).

``wedge()`` makes the next ``connect`` block inside the client until
``release()``, and every other call on that client block with it: a libjack
call that never returns (the 19:03 hang on test3).
"""

from __future__ import annotations

import errno
import re
import threading
import time
from collections import deque

import jack


class Port:
    def __init__(self, name: str):
        self.name = name

    def __repr__(self):
        return f"Port({self.name!r})"


class World:
    def __init__(self, ports=(), edges=(), delay: float = 0.0):
        self.ports = set(ports)
        self.edges = set(edges)
        self.delay = delay
        self.close_delay = 0.0
        self.stale_edges = False  # the query misses edges (graph change pending)
        self.query_fails = False  # get_all_connections raises JackError
        self.connect_hooks = deque()  # callables(client, src, dst), one per connect
        self.clients = []
        self.calls = []  # (op, args) for every call that reached a client
        self.max_inside = 0
        self.after_close = 0
        self.double_close = 0
        self._inside = 0
        self._g = threading.Lock()
        self._wedge_armed = False
        self.wedged = threading.Event()  # a connect is stuck inside
        self._released = threading.Event()
        self._released.set()

    # -- the factory patched over jack.Client --------------------------------
    def client(self, name, *args, **kwargs):
        return FakeClient(self, name)

    # -- hang control ---------------------------------------------------------
    def wedge(self):
        """The next connect blocks inside its client until release()."""
        self._released.clear()
        self._wedge_armed = True

    def release(self):
        self._wedge_armed = False
        self._released.set()

    # -- bookkeeping ------------------------------------------------------------
    def enter(self, op, args):
        with self._g:
            self._inside += 1
            self.max_inside = max(self.max_inside, self._inside)
            self.calls.append((op, args))

    def leave(self):
        with self._g:
            self._inside -= 1

    def ops(self, op):
        return [a for o, a in self.calls if o == op]


class FakeClient:
    """The parts of jack.Client that JackConnectionManager uses."""

    samplerate = 48000
    blocksize = 512

    def __init__(self, world: World, name: str):
        self.world = world
        self.name = name
        self.closed = 0
        world.enter("init", (name,))
        try:
            time.sleep(world.delay)
            world.clients.append(self)
        finally:
            world.leave()

    def _call(self, op, args, body):
        w = self.world
        w.enter(op, args)
        try:
            if self.closed:
                with w._g:
                    w.after_close += 1
                raise jack.JackError(f"{op} on a closed client")
            if op != "connect" and w.wedged.is_set() and not w._released.is_set():
                # Another call is stuck inside libjack: this one never returns
                # before it does (in libjack it would cross its reply).
                w._released.wait()
            time.sleep(w.delay)
            return body()
        finally:
            w.leave()

    def get_ports(self, name_pattern="", is_audio=None, is_output=None, is_input=None):
        w = self.world

        def body():
            rx = re.compile(name_pattern or "")
            return [Port(p) for p in sorted(w.ports) if rx.search(p)]

        return self._call("get_ports", (name_pattern,), body)

    def get_all_connections(self, port):
        w = self.world
        name = port.name if isinstance(port, Port) else port

        def body():
            if w.query_fails:
                raise jack.JackError("Could not read result type = 25")
            if w.stale_edges:
                return []
            out = [d for s, d in w.edges if s == name]
            out += [s for s, d in w.edges if d == name]
            return [Port(p) for p in sorted(out)]

        return self._call("get_all_connections", (name,), body)

    def connect(self, src, dst):
        w = self.world

        def body():
            if w._wedge_armed:
                w._wedge_armed = False
                w.wedged.set()
                w._released.wait()
            if w.connect_hooks:
                w.connect_hooks.popleft()(self, src, dst)
            if src not in w.ports or dst not in w.ports:
                raise jack.JackErrorCode(f"Error connecting {src!r} -> {dst!r}", -1)
            if (src, dst) in w.edges:
                raise jack.JackErrorCode(
                    f"Connection {src!r} -> {dst!r} already exists", errno.EEXIST
                )
            w.edges.add((src, dst))

        return self._call("connect", (src, dst), body)

    def disconnect(self, src, dst):
        w = self.world

        def body():
            if (src, dst) not in w.edges:
                raise jack.JackErrorCode(f"Couldn't disconnect {src!r} -> {dst!r}", -1)
            w.edges.discard((src, dst))

        return self._call("disconnect", (src, dst), body)

    def close(self):
        w = self.world
        w.enter("close", (self.name,))
        try:
            time.sleep(w.close_delay)
            with w._g:
                if self.closed:
                    w.double_close += 1
                self.closed += 1
        finally:
            w.leave()


def run_within(fn, timeout: float):
    """fn() in a helper thread; fail the test if it is still blocked after
    `timeout` s (the thread is a daemon: a hang on the old code cannot hang
    the suite). Returns (value, seconds taken)."""
    out = {}

    def run():
        t0 = time.monotonic()
        try:
            out["value"] = fn()
        except BaseException as e:  # noqa: BLE001
            out["error"] = e
        out["took"] = time.monotonic() - t0

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    assert not t.is_alive(), f"still blocked after {timeout} s"
    if "error" in out:
        raise out["error"]
    return out.get("value"), out["took"]
