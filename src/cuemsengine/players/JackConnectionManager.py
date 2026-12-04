# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

"""
JACK Connection Manager

This module provides a simple interface for managing JACK audio connections
using the python-jack (JACK-Client) library.

One request at a time (1amfwm7mmq0). A manager's jack.Client is shared by
every thread of the engine (arm, GO, re-arm, STOP), and libjack lets one thread
at a time talk to a client: two requests on one client's socket cross or lose
their replies ("Could not read result type"), and a client closed under
another thread's call is freed memory. At jaen on 2026-12-04 seven audio cues
arming at once killed the node-engine with SIGSEGV; on test3 the same load gave
4 failures in 10 cycles (3 SIGSEGV, 1 hang). So every use of the client, its
opening and its closing included, happens under the manager's lock.
"""

import errno
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from time import monotonic, sleep

try:
    import jack
except (ImportError, OSError):
    jack = None

from cuemsutils.log import Logger, logged

from ..tools import test_knobs

# 869feynrj §4.5d: the playback latency comes from `jack_lsp -l -p`, not from
# the Python client. The venv's JACK-Client (0.5.7 on the deployed stack) has
# no Port.get_latency_range and its cffi does not declare jack_latency_range_t
# (step 3 on test2: every node start failed the query).
JACK_LSP = "jack_lsp"
JACK_LSP_TIMEOUT_S = 2.0
_PLAYBACK_LATENCY = re.compile(r"port playback latency = \[\s*(\d+)\s+(\d+)\s*\]")
_PROPERTIES = re.compile(r"properties:\s*(.*)")

# 1amfwm7mmq0, D4 b (Ion, 2026-12-04): a call waits for the client at most
# LOCK_WAIT_S, then gives up. A call already inside libjack cannot be
# interrupted, so a stuck one would otherwise stall every JACK call of the node
# (the STOP's included) for good.
LOCK_WAIT_S = 5.0
# A hold longer than this logs one WARNING with its duration.
SLOW_HOLD_S = 1.0

# jack_get_ports takes a POSIX extended regular expression.
_ERE_SPECIAL = frozenset(".[]()*+?{}|^$\\")


def _exact(port_name: str) -> str:
    """A name_pattern that matches exactly `port_name`: its ERE
    metacharacters escaped, anchored at both ends."""
    return "^" + "".join("\\" + c if c in _ERE_SPECIAL else c for c in port_name) + "$"


class JackClientBusy(jack.JackError if jack is not None else Exception):
    """A call gave up waiting for the client (another call has held it past
    LOCK_WAIT_S). Raised inside the class only; the public methods return
    their failure value and ``busy()`` says why."""


def parse_jack_lsp_playback_latency(text: str) -> int | None:
    """The largest playback latency (frames, the range's max) over the
    physical playback ports (properties ``input`` and ``physical``) in the
    output of ``jack_lsp -l -p``, or None when there is none.

    Port names start a line; their attributes are indented below them. Other
    unindented lines (a comment, a stray path) are ports with no properties
    and never count."""
    ports = []
    current = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            current = {"latency": None, "properties": set()}
            ports.append(current)
            continue
        if current is None:
            continue
        m = _PLAYBACK_LATENCY.search(line)
        if m:
            current["latency"] = int(m.group(2))
            continue
        m = _PROPERTIES.search(line)
        if m:
            current["properties"] = {p.strip() for p in m.group(1).split(",") if p}
    latencies = [
        p["latency"]
        for p in ports
        if p["latency"] is not None and {"input", "physical"} <= p["properties"]
    ]
    return max(latencies) if latencies else None


class JackConnectionManager:
    """Manager for JACK audio connections.

    Uses the python-jack (JACK-Client) library to manage JACK port connections.
    Creates a lightweight client just for querying and connection management.
    """

    def __init__(self, client_name: str = "cuems_connection_manager"):
        """Initialize the JACK connection manager.

        Args:
            client_name: Name for the JACK client (default:
            'cuems_connection_manager')
        """
        self.client_name = client_name
        self._client = None
        self._init_lock_state()
        self._initialize_client()

    def _init_lock_state(self):
        """The lock around every use of the client (1amfwm7mmq0). Re-entrant:
        a connect's reset and retry run inside the connect's own hold. It is
        the innermost lock of the engine: nothing called under it takes
        another one (only jack and Logger)."""
        self._lock = threading.RLock()
        # The current outermost hold: (id, op, since), or None. Its id marks
        # it stuck (_stuck) when a waiter gave up on it.
        self._owner = None
        self._hold = None
        self._hold_seq = 0
        self._stuck = None
        self._mark = threading.Lock()
        self._local = threading.local()  # .gave_up: this thread's last call

    def busy(self) -> bool:
        """True when the last call this thread made gave up waiting for the
        client: its failure value means "could not ask", not an answer from
        JACK. Callers that would misread one check this right after the call
        (AudioMixer's port wait and repair, run_cue's GO port check). Per
        thread, so the holder returning meanwhile does not erase it."""
        return getattr(self._local, "gave_up", False)

    def _give_up(self, op: str, hold) -> None:
        """A waiter gives up: the first one on this hold logs one ERROR and
        marks the hold stuck. Always raises JackClientBusy."""
        self._local.gave_up = True
        first = False
        with self._mark:
            if hold is not None and self._stuck != hold[0]:
                self._stuck = hold[0]
                first = True
        if first:
            Logger.error(
                f"JACK client busy: {op} gave up after {LOCK_WAIT_S:.1f} s; "
                f"{hold[1]} has held the client for {monotonic() - hold[2]:.1f} s "
                "(1amfwm7mmq0). JACK calls fail at once until it returns: audio "
                "cues armed meanwhile may be SILENT"
            )
        raise JackClientBusy(f"{op}: gave up waiting for the JACK client")

    @contextmanager
    def _held(self, op: str):
        """Hold the client for `op`, waiting at most LOCK_WAIT_S.

        Nested calls of the holder (a connect's reset and retry) go straight
        in, whatever any marker says. Another thread tries without blocking
        first; then, unless the current hold is already marked stuck (it gives
        up at once), it waits up to LOCK_WAIT_S. The first waiter to give up
        on a hold logs one ERROR naming both operations and marks that hold
        stuck; the mark ends with the hold. Nothing is reset: the stuck call
        may still return."""
        lock = self._lock
        if self._owner == threading.get_ident():
            with lock:
                yield
            return
        if not lock.acquire(blocking=False):
            hold = self._hold
            if hold is not None and self._stuck == hold[0]:
                self._local.gave_up = True
                raise JackClientBusy(f"{op}: the JACK client is held by {hold[1]}")
            if not lock.acquire(timeout=LOCK_WAIT_S):
                hold = self._hold
                if hold is None and lock.acquire(blocking=False):
                    pass  # the hold ended just now: go on
                else:
                    self._give_up(op, hold)
        self._local.gave_up = False
        self._hold_seq += 1
        hold = (self._hold_seq, op, monotonic())
        self._owner = threading.get_ident()
        self._hold = hold
        try:
            yield
        finally:
            took = monotonic() - hold[2]
            with self._mark:
                if self._stuck == hold[0]:
                    self._stuck = None
            self._hold = None
            self._owner = None
            lock.release()
            if took > SLOW_HOLD_S:
                Logger.warning(f"JACK client held {took:.1f} s by {op}")

    def _initialize_client(self):
        """Initialize the JACK client. Called with the client held."""
        if jack is None:
            Logger.warning(
                "JACK library not available -- JackConnectionManager running"
                "in no-op mode"
            )
            self._client = None
            return
        try:
            # Create a client without ports, just for connection management
            self._client = jack.Client(self.client_name, no_start_server=True)
            Logger.debug(
                f"JACK connection manager client '{self.client_name}' initialized"
            )
        except jack.JackError as e:
            Logger.error(f"Failed to initialize JACK client: {e}")
            self._client = None

    @property
    def client(self):
        """Get the JACK client, reinitializing if necessary.

        An open client is returned without waiting for the lock: the callers
        outside this class only test it for None (AudioMixer). Opening one
        happens under the lock."""
        client = self._client
        if client is not None:
            return client
        try:
            with self._held("open the JACK client"):
                if self._client is None:
                    self._initialize_client()
                return self._client
        except JackClientBusy:
            return self._client

    def _reset_client(self, failed=None):
        """Discard the current client so the next access reinitializes.

        Needed because jackd can deregister our client after a process-graph
        error (e.g. an audioplayer XRun that trips ProcessGraphAsyncMaster).
        Python still holds a reference to a dead handle; every subsequent
        connect/disconnect silently returns -1. Calling this on a JackError
        lets the retry path get a fresh, registered client.

        Under the lock, and only if `failed` (the client the error came from)
        is still the current one: a client is closed once, and never under
        another thread's call (1amfwm7mmq0, the SIGSEGV).
        """
        try:
            with self._held("reset the JACK client"):
                if self._client is None:
                    return
                if failed is not None and self._client is not failed:
                    return
                try:
                    self._client.close()
                except Exception:
                    pass
                self._client = None
        except JackClientBusy:
            pass

    @logged
    def get_ports(
        self,
        pattern: str = None,
        is_audio: bool = True,
        is_output: bool = None,
        is_input: bool = None,
    ) -> list[str]:
        """Get list of JACK ports.

        Args:
            pattern: Optional regex pattern to filter port names
            is_audio: Filter for audio ports (default: True)
            is_output: Filter for output ports (default: None = all)
            is_input: Filter for input ports (default: None = all)

        Returns:
            List of port names
        """
        try:
            with self._held(f"get_ports {pattern!r}"):
                client = self.client
                if client is None:
                    Logger.error("JACK client not initialized")
                    return []

                try:
                    ports = client.get_ports(
                        name_pattern=pattern if pattern else "",
                        is_audio=is_audio,
                        is_output=is_output,
                        is_input=is_input,
                    )
                    port_names = [p.name for p in ports]
                    Logger.debug(f"Found {len(port_names)} JACK ports")
                    return port_names

                except jack.JackError as e:
                    Logger.error(f"Error getting JACK ports: {e}")
                    return []
                except Exception as e:
                    Logger.error(f"Unexpected error getting JACK ports: {e}")
                    return []
        except JackClientBusy:
            return []

    def port_exists(self, port_name: str) -> bool:
        """Check if a JACK port exists.

        Args:
            port_name: Full name of the port (e.g., 'client_name:port_name')

        Returns:
            True if the port exists, False otherwise
        """
        try:
            with self._held(f"port_exists {port_name}"):
                client = self.client
                if client is None:
                    return False

                try:
                    ports = client.get_ports(name_pattern=_exact(port_name))
                    return len(ports) > 0
                except Exception:
                    return False
        except JackClientBusy:
            return False

    @logged
    def connect_by_name(self, source_port: str, destination_port: str) -> bool:
        """Connect two JACK ports by name.

        Args:
            source_port: Name of the source port (output)
            destination_port: Name of the destination port (input)

        Returns:
            True if connection successful, False otherwise
        """
        try:
            with self._held(f"connect {source_port} -> {destination_port}"):
                return self._connect(source_port, destination_port)
        except JackClientBusy:
            return False

    def _connect(self, source_port: str, destination_port: str) -> bool:
        """connect_by_name with the client held: the call and its retry are
        one critical section.

        No is_connected() check first: connect itself says an edge exists
        (EEXIST, jack.h:992-993), and that query would sleep 1.1 periods
        whenever a graph change is pending (jackd2 WaitGraphChange), which
        every connect and disconnect leaves behind."""
        for attempt in (0, 1):
            client = self.client
            if client is None:
                Logger.error("JACK client not initialized")
                return False
            try:
                if attempt == 0:
                    stall_s = test_knobs.jack_stall_s()
                    if stall_s:
                        sleep(stall_s)  # rig only: a stuck libjack call
                client.connect(source_port, destination_port)
                Logger.info(f"Connected {source_port} -> {destination_port}")
                return True
            except jack.JackError as e:
                if getattr(e, "code", None) == errno.EEXIST:
                    # Connected already (another thread wired it, or a stale
                    # diff): success, and no sign of a dead client.
                    Logger.debug(
                        f"Ports already connected: {source_port} -> "
                        f"{destination_port}"
                    )
                    return True
                if attempt == 0:
                    Logger.warning(
                        f"connect failed, retrying with fresh client:"
                        f"{source_port} -> {destination_port}: {e}"
                    )
                    self._reset_client(client)
                    continue
                Logger.warning(
                    f"Failed to connect {source_port} -> {destination_port}: {e}"
                )
                return False
            except Exception as e:
                Logger.error(f"Unexpected error connecting JACK ports: {e}")
                return False
        return False

    @logged
    def disconnect_by_name(self, source_port: str, destination_port: str) -> bool:
        """Disconnect two JACK ports by name.

        Args:
            source_port: Name of the source port (output)
            destination_port: Name of the destination port (input)

        Returns:
            True if disconnection successful, False otherwise
        """
        try:
            with self._held(f"disconnect {source_port} -> {destination_port}"):
                return self._disconnect(source_port, destination_port)
        except JackClientBusy:
            return False

    def _edge_state(self, client, source_port: str, destination_port: str) -> str:
        """'gone' (no source port), 'absent' (no such edge) or 'present'.
        A query that fails raises JackError: it tells nothing."""
        ports = client.get_ports(name_pattern=_exact(source_port))
        if not ports:
            return "gone"
        connections = client.get_all_connections(ports[0])
        if destination_port in [c.name for c in connections]:
            return "present"
        return "absent"

    def _disconnect(self, source_port: str, destination_port: str) -> bool:
        """disconnect_by_name with the client held.

        What is not there is disconnected already (1amfwm7mmq0 scope 4):
        disconnect_player lists a port's edges, then disconnects them one by
        one, and a player that exits in between, or an edge another thread
        removed, must not cost a reset of the shared client. A query that
        failed is a failure like any other: reset, then one retry."""
        for attempt in (0, 1):
            client = self.client
            if client is None:
                Logger.error("JACK client not initialized")
                return False
            try:
                state = self._edge_state(client, source_port, destination_port)
                if state != "present":
                    why = "port gone" if state == "gone" else "not connected"
                    Logger.debug(
                        f"Nothing to disconnect ({why}): "
                        f"{source_port} -> {destination_port}"
                    )
                    return True
                client.disconnect(source_port, destination_port)
                Logger.info(f"Disconnected {source_port} -> {destination_port}")
                return True
            except jack.JackError as e:
                if attempt == 0:
                    Logger.warning(
                        f"disconnect failed, retrying with fresh client:"
                        f"{source_port} -> {destination_port}: {e}"
                    )
                    self._reset_client(client)
                    continue
                Logger.warning(
                    f"Failed to disconnect {source_port} -> {destination_port}: {e}"
                )
                return False
            except Exception as e:
                Logger.error(f"Unexpected error disconnecting JACK ports: {e}")
                return False
        return False

    @logged
    def get_connections(self, port_name: str) -> list[str]:
        """Get all connections for a given port.

        Args:
            port_name: Name of the port to query

        Returns:
            List of connected port names
        """
        try:
            with self._held(f"get_connections {port_name}"):
                client = self.client
                if client is None:
                    Logger.error("JACK client not initialized")
                    return []

                try:
                    # Get the port object
                    ports = client.get_ports(name_pattern=_exact(port_name))
                    if not ports:
                        Logger.warning(f"Port not found: {port_name}")
                        return []

                    port = ports[0]

                    # Get connections
                    connections = client.get_all_connections(port)
                    connection_names = [conn.name for conn in connections]

                    return connection_names

                except jack.JackError as e:
                    Logger.error(f"Error getting connections for port {port_name}: {e}")
                    return []
                except Exception as e:
                    Logger.error(f"Unexpected error getting connections: {e}")
                    return []
        except JackClientBusy:
            return []

    @logged
    def is_connected(self, source_port: str, destination_port: str) -> bool:
        """Check if two ports are connected.

        Args:
            source_port: Name of the source port
            destination_port: Name of the destination port

        Returns:
            True if connected, False otherwise
        """
        connections = self.get_connections(source_port)
        return destination_port in connections

    def playback_latency(self) -> tuple[int, int, int] | None:
        """(latency frames, sample rate, period frames) of the system
        playback ports, or None when JACK does not answer (one WARNING).

        The latency is the largest playback latency of the physical sinks,
        read with ``jack_lsp -l -p`` (1536 frames at -p512 -n3; run as the
        engine's user, jackd's, with a 2 s timeout); the rate and the period
        are the JACK client's. Called once at node start, on the starting
        thread (869feynrj §4.5d: a node's output latency is known before
        any audio player exists).

        jack_lsp runs outside the client lock (up to 2 s); the rate and the
        period are read afterwards, under the lock, from the client current
        then: another thread may have reset and reopened it meanwhile
        (1amfwm7mmq0)."""
        if self.client is None:
            Logger.warning("JACK playback latency: no JACK client")
            return None
        try:
            done = subprocess.run(
                [shutil.which(JACK_LSP) or JACK_LSP, "-l", "-p"],
                capture_output=True,
                text=True,
                timeout=JACK_LSP_TIMEOUT_S,
            )
            if done.returncode != 0:
                raise RuntimeError(
                    f"jack_lsp exited {done.returncode}: {(done.stderr or '').strip()}"
                )
            frames = parse_jack_lsp_playback_latency(done.stdout or "")
            if frames is None:
                raise RuntimeError("no physical playback port in jack_lsp -l -p")
            with self._held("playback_latency rate and period"):
                client = self._client
                if client is None:
                    raise RuntimeError("the JACK client was reset during jack_lsp")
                return frames, int(client.samplerate), int(client.blocksize)
        except Exception as e:
            Logger.warning(f"JACK playback latency query failed: {e!r}")
            return None

    def __del__(self):
        """Cleanup JACK client on deletion. Never blocks: with the lock held
        elsewhere (which a collected manager should not see) the close is
        skipped rather than made under another thread's call."""
        lock = getattr(self, "_lock", None)
        if lock is not None and not lock.acquire(blocking=False):
            return
        try:
            client = getattr(self, "_client", None)
            if client is not None:
                try:
                    client.close()
                    Logger.debug(
                        f"JACK connection manager client '{self.client_name}' closed"
                    )
                except Exception as e:
                    Logger.debug(f"Error closing JACK client: {e}")
        finally:
            if lock is not None:
                lock.release()
