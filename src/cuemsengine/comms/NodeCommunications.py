# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

import asyncio
import queue
import threading
from typing import Any, Callable, Optional

from cuemsutils.log import Logger

from .AsyncCommsThread import AsyncCommsThread
from .NodesHub import ActionType, NodeOperation, NodesHub, OperationType

# 1amfwm7k6dv: what the receive hook kept for the command a worker thread is
# running. The callback's signature has no room for it.
_RUNNING = threading.local()


def receive_record():
    """What the receive hook returned for the command the calling thread is
    running; None on any other thread, or when the hook kept nothing."""
    return getattr(_RUNNING, "record", None)


class _Lane:
    """A queue and one daemon thread: what is put in is run in the order it
    was put (1amfwm7k6dv). The thread starts at the first put."""

    def __init__(self, name: str, run: Callable[[tuple], None]):
        self._name = name
        self._run = run
        self._queue: queue.SimpleQueue = queue.SimpleQueue()
        self._thread: Optional[threading.Thread] = None
        self._start_lock = threading.Lock()
        self._stopped = False

    def put(self, item: tuple) -> None:
        if self._stopped:
            return
        self._queue.put(item)
        if self._thread is None:
            with self._start_lock:
                if self._thread is None:
                    self._thread = threading.Thread(
                        target=self._loop, name=self._name, daemon=True
                    )
                    self._thread.start()

    def stop(self) -> None:
        """Nothing more is taken from the queue. The command being run is
        not waited for (a load can take minutes; the thread is a daemon)."""
        self._stopped = True
        self._queue.put(None)

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None or self._stopped:
                return
            self._run(item)


class NodeCommunications(AsyncCommsThread):
    # Commands that take no part in the run and must not wait behind a load
    # or a STOP's re-arm: a queue and a thread of their own. Still a queue:
    # two values of one fader are applied in the order they were sent.
    SIDE_COMMANDS = ("player_control",)

    def __init__(
        self,
        hub_address: str,
        node_id: str,
        command_callback: Optional[Callable[[str, Any], None]] = None,
    ):
        """
        Initialize AsyncCommsThread for NodeEngine.

        - Runs `OscNodesHub` in `DIALER` mode
        - Sends players to `ControllerEngine`
        - Receives COMMAND operations from ControllerEngine via NNG
        - Routes commands to NodeEngine handlers

        Parameters:
        - hub_address: TCP/IPC address for OSC hub (e.g.,
          - "tcp://127.0.0.1:5555")
        - node_id: Unique identifier for this node
        - command_callback: Optional callback for handling received commands.
                           Called with (command_name: str, value: Any)
        """
        super().__init__()
        self.nng_hub = NodesHub(hub_address, mode=NodesHub.Mode.DIALER)
        self.node_id = node_id
        self._command_callback = command_callback
        # Called synchronously, in bus order, before the command is queued;
        # returning True consumes the message (869fc8ytz).
        self._receive_hook: Optional[Callable[[str, Any], Any]] = None
        # 1amfwm7k6dv: the commands run one at a time, in the order they
        # were received.
        self._commands = _Lane("NNG-Commands", self._run_command)
        self._side = _Lane("NNG-PlayerControl", self._run_command)

        self.nng_hub.set_receive_callbacks(
            {
                OperationType.COMMAND: self._handle_command_operation,
            }
        )

    def set_command_callback(self, callback: Callable[[str, Any], None]) -> None:
        """Set the callback for handling received commands.

        Args:
            callback: Function to call when a command is received.
                     Called with (command_name: str, value: Any)
        """
        self._command_callback = callback
        Logger.debug("Command callback set in NodeCommunications")

    def set_receive_hook(self, hook: Callable[[str, Any], Any]) -> None:
        """Set a hook called for every command in BUS order, on the receiver,
        before the command is queued (869fc8ytz).

        The hook runs when the command is RECEIVED; the command itself runs
        when its turn comes, after everything received before it. The hook
        must not block. Returning True consumes the message (it is not
        queued). Anything else it returns is kept with the command and is
        what receive_record() gives the callback (1amfwm7k6dv). An exception
        is logged and the command still runs, with nothing kept.
        """
        self._receive_hook = hook

    def stop(self, timeout: Optional[float] = None) -> None:
        """No command starts after this; then the comms thread is stopped."""
        self._commands.stop()
        self._side.stop()
        super().stop(timeout)

    def create_all_tasks(self):
        """Create async tasks for node communications."""
        Logger.info("Starting all tasks in NodeCommunications")
        Logger.info(f"NNG hub mode: {self.nng_hub.mode}")
        Logger.info(f"NNG hub address: {self.nng_hub.address}")
        callbacks = (
            list(self.nng_hub._on_operation_received.keys())
            if self.nng_hub._on_operation_received
            else "None"
        )
        Logger.info(f"Command callbacks registered: {callbacks}")
        return [
            asyncio.create_task(self.nng_hub.start()),
            asyncio.create_task(self.nng_hub.start_message_receiver()),
        ]

    def _handle_command_operation(self, operation: NodeOperation) -> None:
        """Handle a COMMAND operation received from ControllerEngine.

        The receiver never runs a command itself (a load takes seconds, and
        the receive hook of a STOP sent meanwhile must not wait for it). It
        runs the hook and queues the command: one thread runs the commands
        one at a time, in the order they were received (1amfwm7k6dv; a
        thread per command let a load and an unload change places on their
        way to the engine's command lock). SIDE_COMMANDS have their own
        queue and thread.

        Args:
            operation: The NodeOperation containing the command
        """
        if operation.type != OperationType.COMMAND:
            return

        # Cluster liveness probe — controller broadcasts ping, we reply pong.
        # Must be cheap and independent of project state. Reply is fire-and-
        # forget on the running event loop (we're already inside it via the
        # receiver coroutine).
        if operation.target == "ping":
            pong = NodeOperation(
                type=OperationType.STATUS,
                action=ActionType.UPDATE,
                sender=self.node_id,
                target="pong",
                data={},
            )
            asyncio.create_task(self.nng_hub.send_operation(pong))
            Logger.debug(f"Replied pong to ping from {operation.sender}")
            return

        command_name = operation.target
        data = operation.data or {}
        value = data.get("value")
        address = data.get("address", f"/engine/command/{command_name}")

        Logger.info(f"Received command via NNG: {command_name} = {repr(value)}")

        if self._receive_hook is not None:
            try:
                # D31 (d), 1amfwm7jnqf: a UI toggle carries the controller's
                # MTC at its send beside the unchanged value (None otherwise).
                # 1amfwm7k6dv: the hook also gets the operation's whole data
                # (the load's token and standby cue, a toggle's number, a
                # GO's named cue ride beside the unchanged value).
                record = self._receive_hook(
                    command_name, value, sent_ms=data.get("sent_ms"), data=data
                )
            except Exception as e:
                # Never lose a GO, a STOP or a load to a bug in the hook.
                Logger.error(f"Receive hook failed for {command_name}: {e}")
                record = None
            if record is True:
                return
            if record is False:
                record = None
        else:
            record = None

        if self._command_callback:
            lane = self._side if command_name in self.SIDE_COMMANDS else self._commands
            lane.put((command_name, value, address, record))
        else:
            Logger.warning("No command callback set for NodeCommunications")

    def _run_command(self, item: tuple) -> None:
        """One queued command, on its lane's thread. Never raises: the
        thread must outlive a handler's bug."""
        command_name, value, address, record = item
        _RUNNING.record = record
        try:
            self._command_callback(command_name, value, address)
        except Exception as e:
            # With the traceback: the message alone ("[Errno 1]
            # Operation not permitted") does not say which step of
            # the command failed (869evtdf7).
            Logger.error(
                f"Error executing command callback for {command_name}: {e}",
                exc_info=True,
            )
        finally:
            _RUNNING.record = None

    #########################
    # Nng comms to Controller
    #########################
    def send_operation(self, operation: NodeOperation, timeout: Optional[float] = None):
        """
        Send a NodeOperation to the controller (thread-safe).

        Parameters:
        - operation: NodeOperation to send
        - timeout: Optional timeout in seconds (defaults to `self.timeout`)
        """
        return self.run_coroutine(self.nng_hub.send_operation, operation, timeout)

    def send_operation_nowait(self, operation: NodeOperation) -> None:
        """Queue a NodeOperation to the controller without waiting for it.

        For senders that must never block: a cue's own thread, or a caller
        holding a lock. Raises if the comms loop is not running.
        """
        if not self.event_loop:
            raise AttributeError(f"{self.name} event loop is not initialized")
        asyncio.run_coroutine_threadsafe(
            self.nng_hub.send_operation(operation), self.event_loop
        )

    def add_player(self, player_id: str, data: dict, timeout: Optional[float] = None):
        """
        Add a player to the OSC hub (thread-safe).

        Parameters:
        - player_id: Unique identifier for the player
        - data: Player data to send
        - timeout: Optional timeout in seconds (defaults to `self.timeout`)
        """
        operation = NodeOperation(
            type=OperationType.PLAYER,
            action=ActionType.ADD,
            sender=self.node_id,
            target=player_id,
            data=data,
        )
        return self.send_operation(operation, timeout)

    def remove_player(self, player_id: str, timeout: Optional[float] = None):
        """
        Remove a player from the OSC hub (thread-safe).

        Parameters:
        - player_id: Unique identifier of the player to remove
        - timeout: Optional timeout in seconds (defaults to `self.timeout`)
        """
        operation = NodeOperation(
            type=OperationType.PLAYER,
            action=ActionType.REMOVE,
            sender=self.node_id,
            target=player_id,
            data=None,
        )
        return self.send_operation(operation, timeout)

    def add_cue(self, cue_id: str, offset: str, timeout: Optional[float] = None):
        """
        Add a cue to the OSC hub (thread-safe).

        Parameters:
        - cue_id: Unique identifier of the cue to add
        - data: Data to send
        - timeout: Optional timeout in seconds (defaults to `self.timeout`)
        """
        operation = NodeOperation(
            type=OperationType.CUE,
            action=ActionType.ADD,
            sender=self.node_id,
            target=cue_id,
            data={"id": cue_id, "offset": offset},
        )
        return self.send_operation(operation, timeout)

    def remove_cue(self, cue_id: str, timeout: Optional[float] = None):
        """
        Remove a cue from the OSC hub (thread-safe).

        Parameters:
        - cue_id: Unique identifier of the cue to remove
        - timeout: Optional timeout in seconds (defaults to `self.timeout`)
        """
        operation = NodeOperation(
            type=OperationType.CUE,
            action=ActionType.REMOVE,
            sender=self.node_id,
            target=cue_id,
            data={"id": cue_id},
        )
        return self.send_operation(operation, timeout)

    def update_mixer_status(
        self,
        entries: dict,
        output_index: str = "0",
        timeout: Optional[float] = None,
    ):
        """Send an authoritative audio-mixer gain snapshot to the controller.

        Used so the UI can read back the true mixer volume (jack-volume itself
        is write-only). Sent on settle events (mixer startup / after
        reset_volumes), NOT per UI write — a per-write report would race the
        controller's optimistic populate.

        Parameters:
        - entries: {"master": gain, "0": gain, …} linear gains
        - output_index: mixer instance index (always "0" today)
        - timeout: Optional timeout in seconds (defaults to `self.timeout`)
        """
        operation = NodeOperation(
            type=OperationType.STATUS,
            action=ActionType.UPDATE,
            sender=self.node_id,
            target="audiomixer_status",
            data={"output_index": output_index, "entries": entries},
        )
        return self.send_operation(operation, timeout)

    def update_cue(self, cue_id: str, percentage: int, timeout: Optional[float] = None):
        """
        Send a cue percentage progress update to the controller (thread-safe).

        Used during playback to report in-progress status (values 1-99).

        Callers MUST throttle calls to CUE_STATUS_UPDATE_HZ (defined in
        loop_cue.py)
        before invoking this method to limit NNG traffic over the network in
        multi-node deployments (Tier 1 of the two-tier throttle strategy).
        The controller applies a second throttle (CUE_BROADCAST_MIN_INTERVAL)
        before
        forwarding to the UI via WebSocket (Tier 2).

        Parameters:
        - cue_id: Unique identifier of the cue being played
        - percentage: Playback progress (1-99); 1 = started, 99 = almost done
        - timeout: Optional timeout in seconds (defaults to `self.timeout`)
        """
        operation = NodeOperation(
            type=OperationType.CUE,
            action=ActionType.UPDATE,
            sender=self.node_id,
            target=cue_id,
            data={"id": cue_id, "percentage": percentage},
        )
        return self.send_operation(operation, timeout)
