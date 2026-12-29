# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""What the tests of 1amfwm7k6dv share: scripts of real cues linked as a load
links them, a NodeEngine shell that runs the real command handlers with a
recording CueHandler, the node's real receiver (NodeCommunications over a
NodesHub that is never started) fed by the test, and a cluster: a
ControllerEngine whose forwards reach every node's receiver and whose status
callback gets what the nodes send.
"""

import asyncio
import hashlib
import importlib
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from cuemsutils.cues import ActionCue, CueList

from cuemsengine.comms.NodeCommunications import NodeCommunications
from cuemsengine.comms.NodesHub import ActionType, NodeOperation, OperationType
from cuemsengine.core.EngineStatus import EngineStatus
from cuemsengine.cues.CueHandler import _root_seq_value


def cue_id(name: str) -> str:
    """The same id for the same name, in the version 4 form a cue id has."""
    return str(uuid.UUID(bytes=hashlib.md5(name.encode()).digest(), version=4))


class KitCue(ActionCue):
    """A cue with no player. ``owners``: the nodes it is local to (None:
    every node)."""

    def localize_cue(self, node_id=None):
        owners = getattr(self, "_owners", None)
        self._local = owners is None or node_id in owners


def cue(name, post_go="pause", enabled=True, local=True, owners=None):
    made = KitCue({"id": cue_id(name)})
    made.name = name
    made.post_go = post_go
    made.enabled = enabled
    made.target = None
    made._target_object = None
    made._local = local
    made._owners = owners
    return made


def cuelist(name, contents, post_go="pause", enabled=True):
    made = CueList({"id": cue_id(name)})
    made.name = name
    made.post_go = post_go
    made.enabled = enabled
    made.contents = list(contents)
    made.target = None
    made._target_object = None
    made._local = True
    return made


def aim(source, target):
    source.target = target.id
    source._target_object = target


def link(top):
    """As a loaded script: an item with no target of its own aims at its next
    sibling, the last of a list at nothing (BaseEngine._link_item)."""
    for index, item in enumerate(top.contents):
        if item._target_object is None and index + 1 < len(top.contents):
            aim(item, top.contents[index + 1])
        if isinstance(item, CueList):
            link(item)
    return top


class Script:
    """The part of a CuemsScript the engines read."""

    def __init__(self, *contents, name="show"):
        self.cuelist = link(cuelist(f"{name}-top", contents))
        self.name = name
        self.unix_name = name

    def find(self, wanted):
        return self.cuelist.find(wanted)


def names(cues) -> list:
    return [getattr(c, "name", c) for c in cues]


# ---------------------------------------------------------------------------
# a node
# ---------------------------------------------------------------------------

_acting = threading.local()


@contextmanager
def acting(node):
    """The calling thread runs this node's code: the engine modules'
    CUE_HANDLER (one name for every shell in the process) is this node's."""
    before = getattr(_acting, "node", None)
    _acting.node = node
    try:
        yield
    finally:
        _acting.node = before


class _Router:
    """Stands for the modules' CUE_HANDLER: each use goes to the recorder of
    the node the calling thread acts for, else of the last node made."""

    last = None

    def __getattr__(self, name):
        node = getattr(_acting, "node", None) or _Router.last
        return getattr(node.handler, name)


_ROUTER = _Router()


def _root(root_seq):
    """Stands for NodeEngine's chain_pass_root: notes the root of the pass
    for the acting node, then the real one."""
    node = getattr(_acting, "node", None) or _Router.last
    node.roots.append(root_seq)
    return _root_seq_value(root_seq)


class Node:
    """A NodeEngine shell (no comms, no players) with its module's CUE_HANDLER
    replaced by a recorder. ``started``: the cue each GO handed to
    CueHandler.go, in order; ``entries``: the cue each GO's pass begins on,
    local or not; ``roots``: how many UI toggles each of those passes counts
    as received before its GO. ``events``: ("go", name), ("arm", name) and
    what a test adds, in the order they happened. ``sent``: the operations
    the engine sent to the controller.

    A ``load`` reads ``scripts[project]()`` (a new script each time); the
    deploy, the teardown and the players are not there."""

    def __init__(
        self, script=None, pointer=None, mtc_ms=10_000.0, name="node-1", scripts=None
    ):
        self.module = importlib.import_module("cuemsengine.NodeEngine")
        self.started, self.events, self.sent = [], [], []
        self.entries, self.roots = [], []
        self.name = name
        self.scripts = scripts or {}
        self.uplink = None
        engine = object.__new__(self.module.NodeEngine)
        engine._command_lock = threading.Lock()
        engine._loading_lock = threading.Lock()
        engine._loading = False
        engine._project_generation = 1
        engine._selection_epoch = 0
        engine._legacy_period = []
        engine.status = EngineStatus()
        engine.script = script
        engine.ongoing_cue = None
        engine.next_cue_pointer = pointer
        engine.go_offset = 0
        engine.with_mtc = True
        engine.mtc_listener = MagicMock()
        engine.mtc_listener.main_tc.milliseconds_exact = mtc_ms
        engine.mtc_listener.interpolated_ms.return_value = mtc_ms
        engine.cm = SimpleNamespace(node_uuid=name)
        engine._follow_relay = None
        engine.set_oscquery_comms()
        self.engine = engine

        handler = MagicMock()
        handler.arm_epoch.return_value = 1
        handler.find_armed_cue.return_value = True
        handler.retake.return_value = None
        handler.cancel_child.return_value = False
        handler._interpolated_clock.return_value = lambda: mtc_ms
        handler.go.side_effect = self._go
        handler.mint_pass.side_effect = self._mint
        handler.arm.side_effect = self._arm
        handler.communications_thread.send_operation.side_effect = self._send
        handler.communications_thread.send_operation_nowait.side_effect = self._send
        handler.communications_thread.update_nextcue.side_effect = self._nextcue
        self.handler = handler
        players = MagicMock()
        players.get_audio_mixer_client.return_value = None
        players.get_gradient_client.return_value = None
        gate = MagicMock()
        gate.pending_fade_wait_s.return_value = 0.0
        base = importlib.import_module("cuemsengine.core.BaseEngine")
        quiet = (
            "_teardown_project",
            "check_unrouted_video_outputs",
            "_finish_loop_period_probe",
            "set_show_lock_file",
            "remove_show_lock_file",
            "unload_video_devs",
            "_dmx_reset",
            "_gradient_cancel_all",
            "_prearm_after_advance",
            "_prearm_lookahead",
        )
        self._before, _Router.last = _Router.last, self
        self._patches = [
            patch.object(self.module, "CUE_HANDLER", _ROUTER),
            patch.object(base, "CUE_HANDLER", _ROUTER),
            patch.object(self.module, "PLAYER_HANDLER", players),
            patch.object(self.module, "START_GATE", gate),
            patch.object(self.module, "chain_pass_root", _root),
            patch.object(engine, "deploy_project", MagicMock(return_value=True)),
            patch.object(engine, "ready_project", self._read),
            patch.object(
                engine, "_start_loop_period_probe", MagicMock(return_value=None)
            ),
        ] + [patch.object(engine, method, MagicMock()) for method in quiet]
        for p in self._patches:
            p.start()

    def _go(self, first, *args, layout=None, **kwargs):
        self.started.append(first)
        self.entries.append(layout[0][0] if layout else first)
        self.events.append(("go", first.name))
        return MagicMock(name="main thread")

    def _mint(self, layout, anchor_ms=None, root_seq=0):
        self.entries.append(layout[0][0])
        self.roots.append(root_seq)

    def _arm(self, armed, *args, **kwargs):
        self.events.append(("arm", armed.name))

    def _read(self, project):
        self.engine.script = self.scripts[project]()
        self.events.append(("read", project))

    def _send(self, operation, timeout=None):
        self.sent.append(operation)
        if self.uplink is not None:
            self.uplink(operation)

    def _nextcue(self, cue_id, timeout=None):
        """An engine that still reports its pointer (NodeCommunications'
        update_nextcue, as it was)."""
        self._send(
            NodeOperation(
                type=OperationType.STATUS,
                action=ActionType.UPDATE,
                sender=self.name,
                target="nextcue",
                data={"nextcue": cue_id},
            )
        )

    def armed(self) -> list:
        """The cues armed since the last ``read`` (or ever)."""
        out = []
        for kind, what in self.events:
            if kind == "read":
                out = []
            elif kind == "arm":
                out.append(what)
        return out

    def close(self):
        """Nodes are closed in the reverse of the order they were made."""
        for p in reversed(self._patches):
            p.stop()
        _Router.last = self._before

    @property
    def pointer(self):
        return self.engine.next_cue_pointer

    def log(self, level="warning"):
        """The module's Logger replaced: ``lines()`` gives that level's."""
        return _Lines(self.module, level)


class _Lines:
    def __init__(self, module, level):
        self._patch = patch.object(module, "Logger")
        self._level = level

    def __enter__(self):
        self._log = self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()

    def lines(self, level=None):
        calls = getattr(self._log, level or self._level).call_args_list
        return [str(c.args[0]) for c in calls]


@contextmanager
def node(script=None, pointer=None, **kwargs):
    made = Node(script, pointer, **kwargs)
    try:
        yield made
    finally:
        made.close()


# ---------------------------------------------------------------------------
# the node's receiver
# ---------------------------------------------------------------------------


def command(name, value="", **extra) -> NodeOperation:
    """A command as the controller forwards it: ``value`` and ``address``,
    and what rides beside them."""
    data = {"value": value, "address": f"/engine/command/{name}"}
    data.update(extra)
    return NodeOperation(
        type=OperationType.COMMAND,
        action=ActionType.UPDATE,
        sender="controller",
        target=name,
        data=data,
    )


class Receiver:
    """NodeCommunications as the engine wires it (the hook, then the command's
    handler), its NodesHub never started: ``receive`` runs the hub's own
    receiver loop over the operations given, in order, and returns when the
    last has been handed on. ``hold(name)`` keeps the callback of the next
    command of that name from starting until ``release()``; ``ran`` lists
    (command, thread name) as each callback starts."""

    def __init__(self, node):
        self.node = node
        self.engine = node.engine
        self.ran = []
        self._held = {}
        self._gate = threading.Event()
        self._gate.set()
        self._idle = threading.Event()
        self._idle.set()
        self._pending = 0
        self._count = threading.Lock()
        self.comms = NodeCommunications("tcp://127.0.0.1:1", "node-1")
        self.comms.set_receive_hook(self._hook)
        self.comms.set_command_callback(self._callback)

    def _hook(self, name, value, **beside):
        with acting(self.node):
            return self.engine._on_command_received(name, value, **beside)

    def _callback(self, name, value, address=None):
        self.ran.append((name, threading.current_thread().name))
        try:
            if self._held.pop(name, None):
                self._gate.wait(10)
            with acting(self.node):
                self.engine._handle_nng_command(name, value, address)
        finally:
            with self._count:
                self._pending -= 1
                if self._pending == 0:
                    self._idle.set()

    def hold(self, name):
        self._held[name] = True
        self._gate.clear()

    def release(self):
        self._gate.set()

    def receive(self, *operations):
        waiting = list(operations)
        with self._count:
            self._pending += sum(1 for op in waiting if op.target != "ping")
            if self._pending:
                self._idle.clear()

        async def run():
            async def get_operation():
                if not waiting:
                    raise asyncio.CancelledError
                return waiting.pop(0)

            self.comms.nng_hub.get_operation = get_operation
            try:
                await self.comms.nng_hub.start_message_receiver()
            except asyncio.CancelledError:
                pass

        asyncio.run(run())

    def consumed(self, count=1):
        """``count`` of the received commands never reach the callback (the
        hook took them): do not wait for them."""
        with self._count:
            self._pending -= count
            if self._pending == 0:
                self._idle.set()

    def done(self, seconds=5.0) -> bool:
        """Every command received so far has run."""
        return self._idle.wait(seconds)

    def close(self):
        self._gate.set()
        for lane in ("_commands", "_side"):
            if hasattr(self.comms, lane):
                getattr(self.comms, lane).stop()


def until(condition, seconds=5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if condition():
            return True
        time.sleep(0.005)
    return bool(condition())


# ---------------------------------------------------------------------------
# a cluster
# ---------------------------------------------------------------------------

CONTROLLER_UUID = "test-controller-uuid"


@contextmanager
def controller():
    """A ControllerEngine with its config, its comms and its MTC master
    replaced; ``forwarded`` lists every operation it sent to the nodes and
    ``master`` what its timecode was told."""
    with ExitStack() as stack:
        config = stack.enter_context(patch("cuemsengine.core.BaseEngine.ConfigManager"))
        stack.enter_context(
            patch(
                "cuemsengine.core.BaseEngine.BaseEngine.get_controller_ip",
                return_value="localhost",
            )
        )
        cm = config.return_value
        cm.node_conf = {"uuid": CONTROLLER_UUID, "mtc_port": "MTC_MIDI_PORT"}
        cm.library_path = str(Path(__file__).parent / ".." / "dev" / "test_xml_files")
        cm.tmp_path = "/tmp"

        from cuemsengine.ControllerEngine import ControllerEngine

        engine = ControllerEngine(with_mtc=False)
        engine.forwarded = []
        engine.deliver = None
        engine.master = []

        def send(operation):
            engine.forwarded.append(operation)
            if engine.deliver is not None:
                engine.deliver(operation)
            return _sent()

        engine.communications_thread = Mock()
        engine.communications_thread.nng_hub.send_operation = send
        stack.enter_context(
            patch(
                "cuemsengine.ControllerEngine.asyncio.run_coroutine_threadsafe",
                lambda coroutine, loop: coroutine.close(),
            )
        )
        for method, told in (("start_timecode", "play"), ("stop_timecode", "stop")):
            stack.enter_context(
                patch.object(
                    engine, method, lambda told=told: engine.master.append(told)
                )
            )
        for method in ("set_show_lock_file", "remove_show_lock_file"):
            stack.enter_context(patch.object(engine, method, Mock()))
        try:
            yield engine
        finally:
            engine.stop()


async def _sent():
    """What the bus's send returns to the controller: never awaited here."""


def forwarded(engine) -> list:
    """(command, value, what rides beside it) of each forward, in order."""
    out = []
    for operation in engine.forwarded:
        extra = {
            k: v for k, v in operation.data.items() if k not in ("value", "address")
        }
        out.append((operation.target, operation.data.get("value"), extra))
    return out


class Cluster:
    """A controller and node shells. ``scripts``: {project: factory}; each
    engine reads its own copy. A load is the controller's own load_project,
    with the cluster probe answered by every node."""

    def __init__(self, engine, scripts, nodes=("node-1",), own_box="node-1"):
        self.controller = engine
        self.scripts = scripts
        self.nodes, self.receivers = {}, {}
        self._stack = ExitStack()
        engine.cm.node_conf["uuid"] = own_box
        for name in nodes:
            made = Node(name=name, scripts=scripts)
            made.uplink = engine.status_operation_callback
            self.nodes[name] = made
            self.receivers[name] = Receiver(made)
        engine.deliver = self._deliver
        self._stack.enter_context(patch.object(engine, "read_script", self._read))
        self._stack.enter_context(
            patch.object(engine, "_resolve_cluster_state", self._resolve)
        )

    def _read(self, project):
        self.controller.script = self.scripts[project]()

    def _resolve(self):
        with self.controller._cluster_lock:
            self.controller._adopted_nodes = set(self.nodes)
            self.controller._required_nodes = set(self.nodes)
            self.controller._armed_nodes = set()

    def _deliver(self, operation):
        for receiver in self.receivers.values():
            receiver.receive(operation)

    def settle(self, seconds=5.0) -> bool:
        return all(r.done(seconds) for r in self.receivers.values())

    def load(self, project="show"):
        self.controller.load_project(project)
        assert self.settle()
        assert until(lambda: self.controller.get_status("armed") == "yes")

    def close(self):
        for receiver in self.receivers.values():
            receiver.close()
        for made in reversed(list(self.nodes.values())):
            made.close()
        self._stack.close()


@contextmanager
def cluster(scripts, nodes=("node-1",), own_box="node-1"):
    with controller() as engine:
        made = Cluster(engine, scripts, nodes, own_box)
        try:
            yield made
        finally:
            made.close()
