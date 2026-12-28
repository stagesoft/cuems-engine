# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

import asyncio
import json
import math
import os
import threading
import time
from functools import partial
from uuid import uuid4

from cuemsutils.cues import ActionCue
from cuemsutils.log import Logger, logged
from cuemsutils.xml.Settings import NetworkMap

from .comms.ControllerCommunications import ControllerCommunications
from .comms.NodesHub import ActionType, NodeOperation, OperationType
from .core.BaseEngine import BaseEngine
from .core.libmtc import libmtcmaster
from .cues import chain_pass, go_lead
from .tools import test_knobs
from .tools.engine_version import engine_version

# Where cuems-nodeconf binds its NNG responder. Checked before an adopt so a
# disabled daemon is an instant, explanatory refusal instead of a 15 s stall.
NODECONF_IPC_PATH = "/tmp/nodeconf.ipc"
# Adopt/un-adopt is a local XML rewrite; it has no business taking longer.
NODECONF_TIMEOUT_S = 5.0
# Shortest gap between two real cluster probes served to the UI. Each probe
# pings every adopted node, and the settings panel polls while it is open.
CLUSTER_STATUS_CLAMP_S = 2.0


class ControllerEngine(BaseEngine):
    """
    The main engine class for the CUEMS system.

    An object of this class runs all the inner logical part of communications
    with:
      - The WebSocket system
      - The Ossia System
      - The MTC System
      - The NodeEngine local and remote instances
      - The NNG communication system

    It is responsible for:
      - Monitoring the NodeEngine local and remote instances
      - Restarting the NodeEngine local and remote instances
      - Updating the NodeEngine local and remote instances
      - Handling the NodeEngine local and remote instances failures
      - Handling the NNG communication system
      - Handling the WebSocket system
      - Handling the Ossia System
      - Handling the MTC master system
      - Handling the NodeConf system
    """

    # Controller→UI WebSocket throttle for cue percentage updates.
    # State transitions (0, 1, 100) always bypass this and broadcast
    # immediately.
    # Only in-progress percentage values (2-99) are throttled.
    # Two-tier throttle: Tier 1 is node-side (CUE_STATUS_UPDATE_HZ in
    # loop_cue.py);
    # Tier 2 is here, capping WS broadcasts even when multiple nodes send
    # updates
    # in quick succession.
    CUE_BROADCAST_MIN_INTERVAL = 0.25  # seconds — max 4 Hz to UI per cue

    def __init__(self, **kwargs):
        # Must be set before super().__init__() because BaseEngine sets
        # self.timecode = None which triggers on_timecode_change() via the
        # property setter, and that method reads these attributes.
        # last whole-second value broadcast to UI
        self._last_timecode_second: int = -1
        # Per-cue status dict: maps cue uuid → int status value.
        # Values: 0=unplayed, 1-99=playing (1 until percentage enabled),
        # 100=played, -1=error
        self.cue_status: dict[str, int] = {}
        # Per-cue enabled status: maps cue uuid → bool.
        # Initialised from XML on load_project, updated by show-time toggles.
        # Resets to XML values on reload; persists across stop/go.
        self.cue_enabled_status: dict[str, bool] = {}
        # Per-cue last-broadcast timestamps for WS throttle (Tier 2).
        self._cue_broadcast_timestamps: dict[str, float] = {}
        # Per-mixer-channel volume state: maps
        # "{node_uuid}/{output_index}/{channel}"
        # to float 0.0-1.0. Channel is "master" or a stringified index.
        # Persists
        # across project loads; resets only on engine restart. All access is on
        # the asyncio event loop (WS receive handler + _on_ws_client_connect),
        # so no lock is needed — keep it that way.
        self.mixer_status: dict[str, float] = {}

        # Per-cue names of the loaded script, {uuid: name}. Rebuilt at every
        # load and broadcast AFTER the load status, replayed to late joiners,
        # emptied on unload. The late-join dump reads it before the first load,
        # so it must exist from __init__.
        self.cue_names: dict[str, str] = {}

        # Cluster-state tracking. Populated at load time by
        # _resolve_cluster_state
        # (chunk 3); used to gate the armed=yes flip on all required nodes
        # having
        # reported armed_ready. _pong_responses is populated by the comms
        # thread
        # via status_operation_callback as pong replies arrive. All set
        # mutations
        # and the read in _probe_cluster_liveness happen under _cluster_lock.
        self._adopted_nodes: set[str] = set()
        self._required_nodes: set[str] = set()
        self._armed_nodes: set[str] = set()
        self._pong_responses: set[str] = set()
        self._pong_expected: set[str] = set()
        self._pong_event = threading.Event()
        self._cluster_lock = threading.Lock()
        # What the last load found wrong with the cluster, kept so it can be
        # pushed at load time AND replayed to a browser that connects later
        # (with boot auto-load the UI is normally opened after the load).
        # Initialised here on purpose: _on_ws_client_connect reads it, and a
        # client connecting before the first load of a freshly restarted engine
        # would otherwise raise AttributeError mid-coroutine and take the rest
        # of the late-join dump down with it. _load_id is bumped on every
        # resolve so a UI can tell an operator's retry from a reconnect replay.
        self._load_diagnosis: dict | None = None
        self._load_id: int = 0
        # One-shot watchdog: fires N seconds after _resolve_cluster_state if
        # _armed_nodes still doesn't cover _required_nodes (e.g. a node ponged
        # alive but then died mid-rsync). Logs an error listing the pending
        # nodes. Does NOT force armed=yes — operator decides.
        self._arm_watchdog: threading.Timer | None = None

        # Run counter for cross-node Auto follows (869fc8ytz). Every GO ships
        # it; STOP, load and unload bump it BEFORE they forward anything; a
        # node's follow message is relayed only if it carries the current
        # value. Started from the clock so a restarted controller never
        # reuses a value a node still holds. The lock makes "bump" and
        # "check, then forward a follow" atomic, so a relayed follow is
        # always queued to the nodes ahead of the STOP that ends its run.
        # Never held across a wait or the cluster probe.
        self._run_seq: int = time.time_ns() // 1_000_000
        self._run_seq_lock = threading.Lock()

        # 869feynrj §4.5d (D8): each node's output latency + one JACK period
        # (out_latency_ms in its armed_ready, and the out_latency STATUS on a
        # new maximum), the maximum per node for the load. The GO lead L is
        # computed from it per operator GO. Reset at every load and unload.
        self._node_out_latency: dict[str, float] = {}
        self._lead_logged: set = set()

        # 1amfwm7k6dv: the standby cue and the flags of the load.
        self._init_standby_state()

        super().__init__(**kwargs)
        self.set_editor_request("")
        self.set_node_operation_callback()

    def _init_standby_state(self) -> None:
        """1amfwm7k6dv: the controller owns the standby cue and the flags.

        _standby: the cue OBJECT the next GO starts, or None. Under
        _standby_lock, as is everything below but the two _tc_ fields.
        _standby_lock: one hold makes "decide, write and queue to the nodes"
        one step for a GO, a STOP, a load, an unload, a selection, a toggle
        and a node's report, so the nodes receive those commands in the
        order the controller decided them. Nothing waits inside it: no
        sleep, no join, no bus reply, no socket, and never the MTC master.
        Re-entrant only so that a test bus that answers inside a forward
        does not deadlock; the engine itself never re-enters it.
        _load_token: the token of the load whose script is held (F1); None
        from the start of a load until its table is made, and after an
        unload. On the wire: ``load``.
        _load_run: the load or the unload in progress (an object), from its
        hold to the end of its cleanup; None when there is none. A load and
        an unload are refused meanwhile: a load that came between an
        unload's hold and its cleanup would be wiped by that cleanup, with
        the nodes holding it. It gates nothing else: toggles, selections
        and reports go by _load_token.
        _load_sent: the load command of _load_token has been queued.
        _cues: {id text: cue} of the loaded script (BaseEngine.link_script).
        _toggle_n: {id text: the last number sent to the nodes for the cue},
        by a UI toggle (F2) or by a STOP (F6).
        _stop_wait: the run (run_seq) whose stop_project from another box
        waits for this box's own; under _run_seq_lock.
        _report_c: {id text: count of the last report taken for it} (F5).
        _tc_want: (what the timecode must do, "play" or "stop" or None; how
        many stops have been decided). Written only under _standby_lock, as
        one tuple.
        _tc_lock, _tc_state, _tc_stops: the MTC master is started and
        stopped only by _apply_timecode, under _tc_lock and never under
        _standby_lock; _tc_state is what it was last told ("playing",
        "stopped", None before the first), _tc_stops how many of the decided
        stops it has done."""
        self._standby = None
        self._standby_lock = threading.RLock()
        self._load_token = None
        self._load_run = None
        self._load_sent = False
        self._cues = {}
        self._toggle_n = {}
        self._report_c = {}
        self._stop_wait = None
        self._tc_want = (None, 0)
        self._tc_lock = threading.Lock()
        self._tc_state = None
        self._tc_stops = 0

    def _set_standby(self, cue, why: str) -> None:
        """The standby cue is ``cue`` (None: none): kept, told to the UI,
        logged. Call with _standby_lock."""
        self._standby = cue
        cue_id = str(cue.id) if cue is not None else ""
        self.set_status("nextcue", cue_id)
        Logger.info(f'Next cue updated: {cue_id or "(none)"} ({why})')

    def _close_go(self) -> None:
        """GO is closed until the nodes report armed again: armed=no, nobody
        counted as armed, no watchdog. Call with _standby_lock."""
        self.set_status("armed", "no")
        with self._cluster_lock:
            self._armed_nodes.clear()
        self._cancel_arm_watchdog()

    def _forget_flags(self) -> None:
        """No load is held: no token, no table, no numbers. Call with
        _standby_lock."""
        self._load_token = None
        self._load_sent = False
        self._cues = {}
        self._toggle_n = {}
        self._report_c = {}
        self.cue_enabled_status = {}

    def _want_timecode(self, want: str) -> None:
        """Decide what the timecode must do. Call with _standby_lock; the
        MTC master is not touched here (see _apply_timecode)."""
        stops = self._tc_want[1]
        self._tc_want = (want, stops + 1 if want == "stop" else stops)

    def _apply_timecode(self) -> None:
        """Bring the MTC master to the newest decision. NEVER with
        _standby_lock: stopping the master waits for its thread.

        Whoever decided calls this after its hold; whichever caller gets
        _tc_lock reads the newest decision, so the order in which callers
        arrive does not matter. A stop decided since the last one done is
        done first (the timecode starts again from 0), then the master is
        started if the newest decision is "play" and it is not playing: a
        start is never sent to a playing master, which would pause it
        (libmtcmaster's play() toggles)."""
        with self._tc_lock:
            want, stops = self._tc_want
            if stops != self._tc_stops:
                if self._tc_state != "stopped":
                    self.stop_timecode()
                    self._tc_state = "stopped"
                self._tc_stops = stops
                # Clear THIS process's 24h MTC wrap accumulator on the
                # transition, co-orchestrated with the stop above. (Plan 4)
                listener = getattr(self, "mtc_listener", None)
                if listener is not None:
                    listener.reset_24h_state()
            if want == "play" and self._tc_state != "playing":
                self.start_timecode()
                self._tc_state = "playing"

    def start(self):
        # The rig-row knobs this controller honours (869feynrj step 5): one
        # WARNING when any is active, nothing otherwise.
        test_knobs.announce()
        self.create_timecode()
        self.set_comms()
        # Always re-detect after create_timecode(): the MtcMaster sender port
        # ("MtcMaster:MTCPort") only appears in the ALSA port list AFTER the
        # sender is created.  Connecting the listener directly to that port is
        # the most reliable loopback path; any earlier detection would have
        # picked a wrong/fallback port (e.g. rtpmidid:Announcements).
        Logger.info("Re-detecting MIDI port after MTC sender creation...")
        if self.mtc_listener is not None:
            self.mtc_listener._MtcListener__open_port(None)
            self.mtc_listener.start()
        super().start()

    def set_status(self, property: str, value: str, strict: bool = False) -> None:
        """
        Set status and push to UI via WebSocket when running, armed, or load.
        """
        super().set_status(property, value, strict)
        if property in ("running", "armed", "load", "nextcue"):
            self._broadcast_status(property, value)

    @logged
    def set_comms(self):
        # Start communicators with WebSocket handler on port 9190
        self.set_communicators()

    def set_communicators(self):
        Logger.info("Setting up Communicators")

        # Get NNG hub port from config (must match NodeEngine)
        if hasattr(self, "cm") and self.cm and hasattr(self.cm, "node_conf"):
            nng_hub_port = self.cm.node_conf.get("nng_hub_port", 9093)
            # Use port 9190 for WebSocket OSC - we start BEFORE pyossia to
            # claim this port
            # This allows UI to send commands via Apache's /realtime proxy to
            # ws://127.0.0.1:9190
            websocket_osc_port = self.cm.node_conf.get("oscquery_ws_port", 9190)
            node_id = self.cm.node_conf.get("uuid", "controller")
        else:
            nng_hub_port = 9093
            websocket_osc_port = 9190  # Take port 9190 for WebSocket OSC
            node_id = "controller"

        # LISTENER binds to all interfaces (0.0.0.0) so it does not depend on
        # the
        # avahi link-local address (169.254.x.x) being assigned before startup.
        # NodeEngine (DIALER) still targets the specific controller_url IP.
        nng_hub_address = f"tcp://0.0.0.0:{nng_hub_port}"

        Logger.info(f"NNG Hub address: {nng_hub_address}")

        # WebSocket OSC configuration for receiving commands from UI
        # Uses port 9190 (same as Apache /realtime proxy target) to receive
        # OSC commands directly. Started BEFORE pyossia to claim the port.
        websocket_osc_config = {
            "host": "0.0.0.0",
            "port": websocket_osc_port,
            "node_id": node_id,
        }
        Logger.info(f"WebSocket OSC port: {websocket_osc_port}")

        self.communications_thread = ControllerCommunications(
            nng_hub_address=nng_hub_address,
            editor_callback=self.editor_command_callback,
            node_operation_callback=self.node_operation_callback,
            websocket_osc_config=websocket_osc_config,
        )

        # Register command handlers for WebSocket OSC
        self._register_osc_command_handlers()
        self.communications_thread.set_on_client_connect(self._on_ws_client_connect)

        self.communications_thread.start()

        # Wait for NNG thread to initialize (prevents race condition in
        # nni_random)
        from time import sleep

        max_wait = 5.0  # seconds
        wait_interval = 0.1
        waited = 0.0
        while waited < max_wait:
            if (
                self.communications_thread.is_alive()
                and self.communications_thread.event_loop is not None
            ):
                Logger.info(f"NNG communications thread ready after {waited:.1f}s")
                break
            sleep(wait_interval)
            waited += wait_interval
        else:
            Logger.warning(f"NNG communications thread not ready after {max_wait}s")

    def _register_osc_command_handlers(self):
        """Register OSC command handlers for WebSocket OSC receiving.

        These handlers are called when commands are received from the UI via
        WebSocket OSC. Commands are also forwarded to NodeEngine via NNG.
        """
        # Command handlers - same as used in _command_poll_loop
        self.communications_thread.register_command_handler(
            "/engine/command/go", self.go_script, forward_to_nodes=False
        )
        self.communications_thread.register_command_handler(
            "/engine/command/load", self.deploy_project, forward_to_nodes=False
        )
        self.communications_thread.register_command_handler(
            "/engine/command/stop", self.stop_script, forward_to_nodes=False
        )
        self.communications_thread.register_command_handler(
            "/engine/command/setnextcue",
            self._setnextcue_handler,
            forward_to_nodes=False,
        )
        self.communications_thread.register_command_handler(
            "/engine/command/cue_enabled",
            self._cue_enabled_handler,
            forward_to_nodes=False,
        )

        # Register wildcard handler for player messages (engine format)
        self.communications_thread.register_osc_handler(
            "/engine/players/*", self._handle_player_osc_message
        )

        self._register_node_osc_handlers()

        Logger.info("OSC command handlers registered for WebSocket receiving")

    def _register_node_osc_handlers(self) -> None:
        """Register the direct player OSC route for every adopted node.

        UI sends /{node_uuid}/<type>/... for both controller and worker nodes;
        without per-node registration the WS dispatcher silently drops the
        message and the NNG forward never happens. The set deduplicates so the
        controller's own UUID isn't registered twice (it appears in both
        node_conf and network_map['node_list']).

        Called at startup and again after a nodelist_modify, so a node adopted
        from the UI gets its route without an engine restart. Re-registering is
        safe: register_osc_handler is dict-keyed, so a repeat overwrites.

        ⚠ get_nodes_by_adoption() mutates online/adopted from str to bool IN
        PLACE, so it only survives one pass over a given dict. Call this either
        at startup or immediately after ConfigManager.load_network_map() has
        installed a fresh dict — see _reload_network_map(). A REMOVE leaves the
        old route registered on purpose: traffic from a non-adopted node is
        already filtered by _adopted_nodes at the callbacks.
        """
        node_uuids: set[str] = set()
        own_uuid = (
            self.cm.node_conf.get("uuid", "") if hasattr(self, "cm") and self.cm else ""
        )
        if own_uuid:
            node_uuids.add(own_uuid)
        try:
            if self.cm and self.cm.network_map:
                adopted, _new = NetworkMap.get_nodes_by_adoption(self.cm.network_map)
                for entry in adopted:
                    nuuid = (entry.get("node") or {}).get("uuid")
                    if nuuid:
                        node_uuids.add(nuuid)
        except Exception as e:
            Logger.warning(f"Could not enumerate node UUIDs from network_map: {e}")

        for nuuid in node_uuids:
            self.communications_thread.register_osc_handler(
                f"/{nuuid}/*", self._handle_direct_player_osc_message
            )
            Logger.info(f"Registered direct player OSC handler for /{nuuid}/*")

    def _handle_direct_player_osc_message(self, address: str, args: list):
        """Handle direct player OSC messages from UI (/<node_uuid>/<type>/...).

        These are forwarded directly to the local node's player handlers.
        """
        value = args[0] if args else None

        # Parse: /<node_uuid>/<type>/<...>
        # parts[0] is node_uuid, parts[1] is type (audiomixer, jadeo, etc.)
        parts = address.strip("/").split("/")
        if len(parts) < 2:
            Logger.warning(f"Invalid direct player OSC address: {address}")
            return

        Logger.debug(f"Direct player OSC: {address} = {repr(value)}")

        # Shadow audio mixer volume so /realtime clients can recover state on
        # reconnect or page reload. Address shape:
        #   /{node_uuid}/audio/mixer/{output_index}/{channel}/volume
        # NaN/Inf are dropped to avoid polluting the dict.
        if (
            len(parts) >= 6
            and parts[1] == "audio"
            and parts[2] == "mixer"
            and parts[-1] == "volume"
            and value is not None
        ):
            try:
                vol = float(value)
            except (TypeError, ValueError):
                vol = None
            if vol is not None and math.isfinite(vol):
                node_uuid_part, output_index, channel = (
                    parts[0],
                    parts[3],
                    parts[4],
                )
                key = f"{node_uuid_part}/{output_index}/{channel}"
                self.mixer_status[key] = vol
                self._broadcast_status(
                    f"audio/mixer/{node_uuid_part}/{output_index}/{channel}/volume",
                    vol,
                )

        # Forward to NodeEngine via NNG as player_control
        operation = NodeOperation(
            type=OperationType.COMMAND,
            action=ActionType.UPDATE,
            sender=(
                self.cm.node_conf.get("uuid", "controller")
                if hasattr(self, "cm") and self.cm
                else "controller"
            ),
            target="player_control",
            data={"address": address, "value": value},
        )

        try:
            import asyncio

            asyncio.run_coroutine_threadsafe(
                self.communications_thread.nng_hub.send_operation(operation),
                self.communications_thread.event_loop,
            )
            Logger.debug(
                f"Forwarded direct player OSC to nodes: {address} = {repr(value)}"
            )
        except Exception as e:
            Logger.error(f"Error forwarding direct player OSC to nodes: {e}")

    def _handle_player_osc_message(self, address: str, args: list):
        """Handle player-related OSC messages from UI.

        These are forwarded to NodeEngine via NNG for player control
        (video, audio mixer, DMX, etc.)
        """
        # Forward to NodeEngine via NNG
        value = args[0] if args else None

        # Create a COMMAND operation for player control
        operation = NodeOperation(
            type=OperationType.COMMAND,
            action=ActionType.UPDATE,
            sender=(
                self.cm.node_conf.get("uuid", "controller")
                if hasattr(self, "cm") and self.cm
                else "controller"
            ),
            target="player_control",
            data={"address": address, "value": value},
        )

        try:
            import asyncio

            asyncio.run_coroutine_threadsafe(
                self.communications_thread.nng_hub.send_operation(operation),
                self.communications_thread.event_loop,
            )
            Logger.debug(f"Forwarded player OSC to nodes: {address} = {repr(value)}")
        except Exception as e:
            Logger.error(f"Error forwarding player OSC to nodes: {e}")

    def _forward_load_to_nodes(self, project_name: str) -> None:
        """Forward a load command to NodeEngine via NNG, with the load's
        token and the standby cue the controller holds (1amfwm7k6dv). Call
        with _standby_lock."""
        standby = self._standby
        self._forward_command_to_nodes(
            "/engine/command/load",
            project_name,
            extra={
                "load": self._load_token,
                "standby": str(standby.id) if standby is not None else "",
            },
        )

    def stop(self):
        self.stop_comms()
        super().stop()

    @logged
    def stop_comms(self):
        if self.with_mtc:
            self.stop_timecode()
        if hasattr(self, "communications_thread"):
            self.communications_thread.stop()

    #########################
    # Timecode
    #########################
    def create_timecode(self):
        if self.with_mtc:
            self.mtcmaster = libmtcmaster.MTCSender_create()
        else:
            Logger.info("Midi TimeCode requires with_mtc to be True.")

    def start_timecode(self):
        if self.with_mtc:
            libmtcmaster.MTCSender_play(self.mtcmaster)
            Logger.info("Midi TimeCode started.")
        else:
            Logger.info("Midi TimeCode requires with_mtc to be True.")

    def stop_timecode(self):
        if self.with_mtc:
            libmtcmaster.MTCSender_stop(self.mtcmaster)
            Logger.info("Midi TimeCode stopped.")
        else:
            Logger.info("Midi TimeCode requires with_mtc to be True.")

    #########################
    # Operation callbacks
    #########################
    def set_node_operation_callback(self):
        self.node_operation_callback = {
            OperationType.PLAYER: self.player_operation_callback,
            OperationType.CUE: self.cue_operation_callback,
            OperationType.STATUS: self.status_operation_callback,
        }

    def player_operation_callback(self, operation: NodeOperation):
        """
        Callback invoked when players are received from nodes.

        Parameters:
        - operation: NodeOperation with sender, target (player_id), and action
        """
        Logger.info(f"Player operation received: {operation}")

    def cue_operation_callback(self, operation: NodeOperation):
        """Callback invoked when cues are received from nodes.

        Handles three action types:
        - ADD: cue started playing on a node → status 1, broadcast immediately
        - REMOVE: cue finished playing on a node → status 100, broadcast
          - immediately
        - UPDATE: percentage progress from a node (future) → throttled
          - broadcast
        """
        Logger.info(f"Cue operation received: {operation}")
        cue_id = operation.data.get("id") if operation.data else None

        # Drop operations for cues not belonging to the current project.
        # This prevents stale REMOVE/ADD notifications from the NodeEngine
        # (sent when it disarms the previous project) from being broadcast
        # to the UI as unknown UUIDs.
        if cue_id and cue_id not in self.cue_status:
            Logger.debug(
                f"Ignoring cue operation for unknown/stale cue_id {cue_id}"
                f"(action={operation.action})"
            )
            return

        # No cue starts while the show is not running: go_script sets running
        # before it forwards the GO. An ADD here is a node reporting a start it
        # dispatched just before a STOP reached it (a stop_project cue on a
        # multi-node cluster, 869fhjdq5); without this gate it would show the
        # cue at 1 after the reset and its disarm's REMOVE would then make it
        # 100, with a spurious cue_started/cue_ended for the Companion relay.
        if (
            operation.action in (ActionType.ADD, ActionType.UPDATE)
            and self.get_status("running") != "yes"
        ):
            Logger.debug(
                f"Ignoring cue {operation.action} for {cue_id}: not running "
                "(a late start report after a STOP)"
            )
            return

        if operation.action == ActionType.ADD:
            # Cue started playing: mark as playing (1) and broadcast
            # immediately.
            if cue_id:
                self.cue_status[cue_id] = 1
                self._broadcast_cue_status(cue_id, 1, force=True)
            try:
                self.status.currentcue = [
                    operation.data["id"],
                    operation.data["offset"],
                ]
                Logger.debug(f"Current cue updated: {self.status.currentcue}")
            except Exception as e:
                Logger.error(f"Error updating currentcue: {e}")

        elif operation.action == ActionType.REMOVE:
            # Cue finished playing: mark as played (100) and broadcast
            # immediately.
            # Only transition to 100 if the cue was actually playing (status ==
            # 1).
            # REMOVEs that arrive while status is 0 (e.g. NodeEngine disarming
            # the
            # previous project after a reload) are stale and must be silently
            # dropped.
            if cue_id:
                if self.cue_status.get(cue_id) == 1:
                    self.cue_status[cue_id] = 100
                    self._broadcast_cue_status(cue_id, 100, force=True)
                else:
                    Logger.debug(
                        f"Ignoring stale REMOVE for cue {cue_id}"
                        f"(status={self.cue_status.get(cue_id)}, expected 1)"
                    )
            self.status.remove_currentcue(operation.data["id"])
            Logger.debug(f"Cue removed from currentcue: {operation.data['id']}")

        elif operation.action == ActionType.UPDATE:
            # Future: percentage progress updates from loop_cue() during
            # playback.
            # Throttled by _broadcast_cue_status (Tier 2 / controller-side).
            # The node-side Tier 1 throttle (CUE_STATUS_UPDATE_HZ) limits NNG
            # traffic.
            if cue_id:
                pct = operation.data.get("percentage", 1)
                self.cue_status[cue_id] = pct
                self._broadcast_cue_status(cue_id, pct)  # throttled
            Logger.debug(
                f"Cue percentage update: {cue_id} ="
                f"{operation.data.get('percentage')}"
            )

        else:
            Logger.warning(f"Unknown cue action: {operation.action}")

    def status_operation_callback(self, operation: NodeOperation):
        """Callback invoked when status updates are received from nodes.

        Handles stop_project, armed_ready, nextcue, cue_enabled, follow and
        pong notifications.
        """
        Logger.info(f"Status operation received: {operation}")
        if operation.target == "pong":
            # Cluster liveness probe reply. Runs on the AsyncCommsThread event
            # loop; _probe_cluster_liveness on the main thread waits on the
            # event.
            with self._cluster_lock:
                self._pong_responses.add(operation.sender)
                if self._pong_responses >= self._pong_expected:
                    self._pong_event.set()
            Logger.debug(f"Pong from {operation.sender}")
            return
        if operation.target == "stop_project":
            # The authored end of the show (869fhjdq5): a node revealed a
            # stop_project ActionCue. First valid message wins; see the handler.
            self._handle_stop_project(operation)
        elif operation.target == "armed_ready":
            if operation.data and operation.data.get("armed") == "yes":
                # Aggregate per-node: only flip armed=yes when all required
                # nodes have reported. Filter foreign senders to keep the
                # tracker bounded.
                sender = operation.sender
                if sender not in self._adopted_nodes:
                    Logger.debug(f"Ignoring armed_ready from non-adopted node {sender}")
                    return
                # 1amfwm7k6dv (F7): a report that names a load counts only
                # for the load the controller holds; one that names none (an
                # older node) counts for any. With no load held none counts.
                with self._standby_lock:
                    token = self._load_token
                    if token is None or operation.data.get("load", token) != token:
                        Logger.info(
                            f"Ignoring armed_ready from {sender}: it is not for "
                            "the load held"
                        )
                        return
                    with self._cluster_lock:
                        self._armed_nodes.add(sender)
                        armed_now = set(self._armed_nodes)
                        required = set(self._required_nodes)
                    complete = armed_now >= required
                    if complete and self.get_status("armed") != "yes":
                        # The timecode must run before GO opens: decided
                        # here, done below, outside the hold.
                        self._want_timecode("play")
                Logger.info(f"Node {sender} armed ({len(armed_now)}/{len(required)})")
                self._note_engine_version(sender, operation.data.get("engine_version"))
                self._note_node_latency(sender, operation.data.get("out_latency_ms"))
                legacy = operation.data.get("legacy_period")
                if legacy:
                    # 869ejxng3 §4.2: the operator sees a mixed-mode cluster
                    # before GO (a loop period missed the node's load budget).
                    Logger.warning(
                        f"Node {sender}: {len(legacy)} looping cue(s) "
                        f"without a loop period, legacy loop (a gap per pass) on "
                        f"that node for this load: {legacy}"
                    )
                if complete:
                    # Started here only if it is not playing: after a STOP.
                    # A load started it before it sent the load command.
                    self._apply_timecode()
                    with self._standby_lock:
                        with self._cluster_lock:
                            still = self._armed_nodes >= self._required_nodes
                        if (
                            self._load_token == token
                            and still
                            and self._tc_want[0] == "play"
                            and self.get_status("armed") != "yes"
                        ):
                            if self.go_offset is None:
                                Logger.info(
                                    "Re-arm after stop complete — restarting timecode"
                                    "and enabling GO"
                                )
                                self.go_offset = 0
                            else:
                                Logger.info("All required nodes armed — enabling GO")
                            self.set_status("armed", "yes")
                            self._cancel_arm_watchdog()
        elif operation.target == "nextcue":
            # 1amfwm7k6dv: the controller owns the standby cue. An older
            # node still says where its own pointer is; it is not taken.
            Logger.debug(
                f"nextcue status from {operation.sender} not taken: "
                f"{operation.data!r}"
            )
        elif operation.target == "cue_enabled":
            self._take_flag_report(operation)
        elif operation.target == "audiomixer_status":
            # Authoritative mixer gain snapshot from a node (sent on mixer
            # startup / after reset_volumes). This is the ONLY node-sourced feed
            # of mixer_status; it lets the UI recover the TRUE gain rather than a
            # stale UI-write echo. jack-volume itself is write-only, so the node
            # reports what it commanded. Key shape matches the UI-write shadow:
            # "{node_uuid}/{output_index}/{channel}".
            node_uuid = operation.sender
            # Filter foreign/unadopted senders (mirrors armed_ready /
            # stop_project) so the shadow can't grow from nodes the cluster
            # never adopted. A pre-load startup snapshot from a not-yet-adopted
            # node is dropped, but the UI's unity default matches the post-reset
            # state, and the load-time reset snapshot (node adopted by then)
            # reconciles.
            if node_uuid not in self._adopted_nodes:
                Logger.debug(f"Ignoring audiomixer_status from non-adopted {node_uuid}")
                return
            data = operation.data or {}
            output_index = data.get("output_index", "0")
            entries = data.get("entries", {})
            if not isinstance(entries, dict):
                Logger.debug(f"audiomixer_status from {node_uuid} had non-dict entries")
                return
            updated = 0
            for channel, vol in entries.items():
                try:
                    v = float(vol)
                except (TypeError, ValueError):
                    continue
                if not math.isfinite(v):
                    continue
                key = f"{node_uuid}/{output_index}/{channel}"
                self.mixer_status[key] = v
                self._broadcast_status(
                    f"audio/mixer/{node_uuid}/{output_index}/{channel}/volume", v
                )
                updated += 1
            Logger.info(f"Mixer status from {node_uuid}: {updated} channel(s) updated")
        elif operation.target == "follow":
            self._relay_follow(operation)
        elif operation.target == "out_latency":
            # 869feynrj §4.5d: a node saw a larger output latency after its
            # armed_ready (an audio cue armed later, N3).
            if operation.sender not in self._adopted_nodes:
                Logger.debug(
                    f"Ignoring out_latency from non-adopted {operation.sender}"
                )
                return
            data = operation.data if isinstance(operation.data, dict) else {}
            self._note_node_latency(operation.sender, data.get("out_latency_ms"))
        else:
            Logger.debug(f"Unknown status target: {operation.target}")

    def _take_flag_report(self, operation: NodeOperation) -> None:
        """A node reports that an ActionCue changed a cue's flag (1amfwm7k6dv,
        F5). Taken only from this box's own node engine (D9), for the load
        held, if no UI toggle of that cue was made after the one the node
        had applied (``after``), and if it is newer than the last report
        taken for that cue (``c``). Then the table, the cue object and the
        UI. Anything else is dropped: an older node's answer to a toggle, a
        report of another load, one a later click overrides.

        A STOP numbers the flags it carries as toggles (F6), so a report
        made before the node took a STOP's flags is dropped too: every node
        then holds what that STOP carried, and the standby cue was chosen
        by it. The ActionCue's change is not made; the line below says so."""
        data = operation.data if isinstance(operation.data, dict) else {}
        cue_id = str(data.get("cue_id") or "")
        sender = operation.sender
        why = None
        with self._standby_lock:
            token = self._load_token
            cue = self._cues.get(cue_id)
            after, count = data.get("after"), data.get("c")
            if sender != self._controller_uuid():
                why = "not from this box's own node engine"
            elif token is None or data.get("load") != token:
                why = "not for the load held"
            elif cue is None or cue_id not in self.cue_enabled_status:
                why = "cue not in the loaded project"
            elif not isinstance(after, int) or not isinstance(count, int):
                why = "no toggle number or count"
            elif after < self._toggle_n.get(cue_id, 0):
                why = "a UI toggle or a STOP made after it has the last word"
            elif count <= self._report_c.get(cue_id, 0):
                why = "an older report"
            else:
                enabled = bool(data.get("enabled", True))
                self._report_c[cue_id] = count
                self.cue_enabled_status[cue_id] = enabled
                cue.enabled = enabled
                self._broadcast_cue_enabled(cue_id, enabled)
        if why is not None:
            # Every ActionCue on every other node writes one of the first kind.
            log = Logger.debug if sender != self._controller_uuid() else Logger.info
            log(f"Flag report for cue {cue_id} from {sender} not taken: {why}")
        else:
            Logger.info(f"Cue {cue_id} enabled status updated from node: {enabled}")

    def _note_node_latency(self, node: str, ms) -> None:
        """Keep the per-node maximum of out_latency_ms for this load."""
        if not isinstance(ms, (int, float)) or isinstance(ms, bool) or ms <= 0:
            return
        latencies = self._latencies()
        previous = latencies.get(node)
        if previous is None or ms > previous:
            latencies[node] = float(ms)
            Logger.info(f"Node {node}: output latency {ms:.1f} ms")

    def _go_lead_ms(self) -> float:
        """L for this operator GO (869feynrj §4.5d): max(floor, max over the
        required nodes of out_latency_ms + delta + margin), capped. A node
        that reported no latency (an older node engine) does not raise L
        (INFO once per load); the cap names the node that asked for more
        (WARNING once per load and node)."""
        required = set(getattr(self, "_required_nodes", ()) or ())
        known = self._latencies()
        logged = self.__dict__.setdefault("_lead_logged", set())
        latencies = {n: known.get(n) for n in required}
        for node, lat in latencies.items():
            if lat is None and ("none", node) not in logged:
                logged.add(("none", node))
                Logger.info(
                    f"Node {node} reports no output latency (an older node "
                    "engine, or none known there): it does not raise the GO "
                    "lead"
                )
        lead, capped_by, wanted = go_lead.go_lead_ms(latencies)
        forced = test_knobs.forced_lead_ms()
        if forced is not None:
            # R15 / R16 (test knob, inert in production): L forced after the
            # cap; lead_ms in the GO payload carries it.
            Logger.warning(f"TEST KNOB: L forced to {forced:.1f} ms")
            lead = forced
        if lead > go_lead.OLD_NODE_ACCEPT_MS and "old_nodes" not in logged:
            logged.add("old_nodes")
            Logger.warning(
                f"GO lead {lead:.0f} ms is above {go_lead.OLD_NODE_ACCEPT_MS:.0f} "
                "ms: older node engines (rc6-7, no lead_ms) reject an anchor led "
                "this far and start on their own MTC, L early; run the same "
                "engine on every node of the cluster"
            )
        if capped_by is not None and ("cap", capped_by) not in logged:
            logged.add(("cap", capped_by))
            Logger.warning(
                f"GO lead capped at {lead:.0f} ms: node {capped_by} asks for "
                f"{wanted:.0f} ms (output latency "
                f"{known.get(capped_by, 0):.0f} ms); its audio starts will be "
                "late by the difference"
            )
        return lead

    def _latencies(self) -> dict:
        return self.__dict__.setdefault("_node_out_latency", {})

    def _reset_node_latency(self) -> None:
        self._node_out_latency = {}
        self._lead_logged = set()

    def _bump_run_seq(self, why: str) -> None:
        """A run ends here (STOP, load, unload): follow messages sent for it
        are no longer relayed. Call BEFORE forwarding the command."""
        with self._run_seq_lock:
            self._run_seq += 1
            seq = self._run_seq
        Logger.debug(f"run_seq -> {seq} ({why})")

    def _relay_follow(self, operation: NodeOperation) -> None:
        """Relay a cross-node Auto follow message (announce or cancel) to
        every node (869fc8ytz). The controller keeps no follow state: the
        node that owns the source decides, the others act. Dropped when the
        sender is not adopted, a cue is not in the loaded project, the show
        is not running, or the message belongs to an earlier run."""
        data = operation.data if isinstance(operation.data, dict) else None
        if data is None:
            Logger.warning(f"Follow message without data from {operation.sender}")
            return
        what = (
            f"follow {data.get('op')} {data.get('source')} -> {data.get('target')}"
            f" at {data.get('seed_ms')} from {operation.sender}"
        )
        if operation.sender not in self._adopted_nodes:
            Logger.warning(f"Dropping {what}: sender is not an adopted node")
            return
        if (
            data.get("source") not in self.cue_status
            or data.get("target") not in self.cue_status
        ):
            Logger.warning(f"Dropping {what}: cue not in the loaded project")
            return
        with self._run_seq_lock:
            if (
                self.get_status("running") != "yes"
                or data.get("run_seq") != self._run_seq
            ):
                Logger.info(
                    f"Dropping {what}: not part of the current run "
                    f"(run_seq {data.get('run_seq')}, current {self._run_seq}, "
                    f"running={self.get_status('running')})"
                )
                return
            self._forward_command_to_nodes("/engine/command/follow", data)
        Logger.info(f"Relayed {what}")

    # How long another box's stop_project waits for this box's own.
    _STOP_PROJECT_OWN_WAIT_S = 0.5

    def _handle_stop_project(self, operation: NodeOperation) -> None:
        """A node revealed a stop_project ActionCue, the authored end of the
        show (ClickUp 869fhjdq5). Run the operator STOP for it.

        Validated like a follow message (_relay_follow): adopted sender, cue in
        the loaded project and of the right type, show running, current
        run_seq. ActionCues are local on every node, so every node sends one
        of these.

        1amfwm7k6dv (Ion, 2026-12-23): the show ends at the message of THIS
        box's own node engine. The controller takes flag reports from that
        node only (D9), and that node queues the reports of the ActionCues
        due before its stop_project ahead of it: so the STOP chooses the
        standby cue, and carries the flags, with those changes made. The
        first message of another box starts one wait per run
        (_STOP_PROJECT_OWN_WAIT_S); if the own one has not ended the run by
        then, that message does. The others are dropped at INFO.

        The lock is released BEFORE stop_script: it takes _run_seq_lock itself
        in _bump_run_seq. stop_script checks the run again in its own hold
        (``run_seq``), so a STOP and a GO made in between, or during the
        wait, leave the new run alone.
        """
        data = operation.data if isinstance(operation.data, dict) else None
        if data is None:
            Logger.warning(f"stop_project message without data from {operation.sender}")
            return
        cue_id = str(data.get("cue", ""))
        sender = operation.sender
        what = (
            f"stop_project from {sender} (cue {cue_id}, run_seq {data.get('run_seq')})"
        )
        if sender not in self._adopted_nodes:
            Logger.warning(f"Dropping {what}: sender is not an adopted node")
            return
        if cue_id not in self.cue_status:
            Logger.warning(f"Dropping {what}: cue not in the loaded project")
            return
        cue = self.script.find(cue_id) if self.script is not None else None
        if not (
            isinstance(cue, ActionCue)
            and getattr(cue, "action_type", None) == "stop_project"
        ):
            Logger.warning(f"Dropping {what}: the cue is not a stop_project ActionCue")
            return
        with self._run_seq_lock:
            if (
                self.get_status("running") != "yes"
                or data.get("run_seq") != self._run_seq
            ):
                Logger.info(
                    f"Dropping {what}: not part of the current run "
                    f"(run_seq {data.get('run_seq')}, current {self._run_seq}, "
                    f"running={self.get_status('running')})"
                )
                return
            run_seq = self._run_seq
            own = self._controller_uuid()
            wait = waiting = False
            if sender != own:
                wait, waiting = True, self._stop_wait == run_seq
                self._stop_wait = run_seq
        if wait:
            if waiting:
                Logger.info(f"Dropping {what}: already waiting for this box's own")
                return
            Logger.info(
                f"{what}: waiting {self._STOP_PROJECT_OWN_WAIT_S} s for this "
                "box's own node engine to report it"
            )
            timer = threading.Timer(
                self._STOP_PROJECT_OWN_WAIT_S,
                self._stop_project_late,
                args=(what, run_seq),
            )
            timer.daemon = True
            timer.start()
            return
        name = self.cue_names.get(cue_id, "")
        Logger.info(
            f'stop_project cue {cue_id} ("{name}") from node {sender}: '
            "stopping the show"
        )
        self.stop_script(None, run_seq=run_seq)

    def _stop_project_late(self, what: str, run_seq: int) -> None:
        """The wait of another box's stop_project is over (a timer thread).
        Nothing is decided here: stop_script does, in its hold."""
        try:
            if self.stop_script(None, run_seq=run_seq):
                Logger.warning(
                    f"{what}: no stop_project of this box's own node engine "
                    f"was handled in {self._STOP_PROJECT_OWN_WAIT_S} s (not "
                    "sent, or not handled yet); the show was stopped for this "
                    "message. A flag an ActionCue changed at the end may not "
                    "count."
                )
        except Exception as e:
            Logger.error(f"{what}: the show could not be stopped ({e})", exc_info=True)

    #########################
    # Editor commands
    #########################

    def editor_command_callback(self, item: dict, context):
        Logger.debug(f"Received editor command: {item}, with context: {context}")
        _item_keys = item.keys()
        if "value" not in _item_keys:
            item["value"] = ""
        if "action_uuid" not in _item_keys:
            self.error_to_editor(context, "No action uuid submitted")
        self.set_editor_request(item["action_uuid"])

        if "type" in _item_keys:
            if item["type"] not in ["error", "initial_settings"]:

                self.set_editor_request("")
            self.error_to_editor(context, "Response not recognized")

        try:
            self.handle_editor_command(
                action=item["action"],
                value=item["value"],
                context=context,
                modify_action=item.get("modify_action"),
            )
        except Exception as e:
            Logger.error(f"{type(e)} handling editor command: {e}")

            request_uuid = self.get_editor_request()
            self.set_editor_request("")
            self.error_to_editor(
                context,
                value=f"Command {type(e)}: {e}",
                request_uuid=request_uuid,
            )

    def handle_editor_command(self, action, value, context=None, modify_action=None):
        # nodelist_modify cannot ride the dispatch table below: every entry is
        # invoked as command_dict[action](value, context) — a two-argument
        # contract with nowhere to put modify_action. Registering it there sends
        # modify_action=None to nodeconf, which answers
        # {'OK': False, 'error': 'Invalid modify_action: None'} to EVERY click.
        # So bind the message here and dispatch it directly.
        if action == "nodelist_modify":
            message = {
                "action": action,
                "value": value,
                "modify_action": modify_action,
            }
            if self.nodelist_modify(message, context):
                self.confirm_to_editor(context, type=action, value="OK")
                self.set_editor_request("")
            return

        command_dict = {
            "project_deploy": partial(self.load_project, deploy_only=True),
            "project_ready": self.load_project,
            "hw_discovery": self.hwdiscovery,
            "nodeconf": self.nodeconf,
            "go_script": self.go_script,
            "project_status": self.get_project_status,
            "project_unload": self.unload_project,
            "cluster_status": self.get_cluster_status,
        }
        if action in command_dict.keys():
            result = command_dict[action](value, context)
            if result:
                reply_value = result if isinstance(result, dict) else "OK"
                self.confirm_to_editor(context, type=action, value=reply_value)
                # Clear the editor request after successful confirmation
                self.set_editor_request("")

        else:
            raise ValueError(f"Command {action} not recognized")

    def confirm_to_editor(self, context, type=None, value=None):
        return_message = {
            "type": type,
            "value": value,
            "action_uuid": self.get_editor_request(),
        }
        Logger.debug(f"Sending confirm to editor: {return_message}")

        try:
            self.communications_thread.reply_to_editor(return_message, context)
        except Exception as e:
            Logger.error(f"{type(e)} confirming to editor: {e}")

    def error_to_editor(self, context, value=None, request_uuid=None, action=None):
        if not request_uuid:
            request_uuid = self.get_editor_request()
        return_message = {
            "type": "error",
            "value": value,
            "action_uuid": request_uuid,
        }
        if action:
            return_message["action"] = action
        Logger.debug(f"Sending error to editor: {return_message}")
        try:
            self.communications_thread.reply_to_editor(return_message, context)
        except Exception as e:
            Logger.error(f"{type(e)} sending error to editor: {e}")

    def set_editor_request(self, value):
        self._editor_request_uuid = value

    def get_editor_request(self):
        return self._editor_request_uuid

    #########################
    # External services
    #########################

    def hwdiscovery(self, message: dict, context=None) -> bool:
        Logger.debug(f"sending HW discovery request: {message}")
        try:
            reply = self.communications_thread.request_to_hwdiscovery(message)
            Logger.debug(f"Received HW discovery reply: {reply}")
            if "OK" in reply.values():
                return True
            else:
                return False
        except Exception as e:
            Logger.error(f"{type(e)} sending HW discovery request: {e}")
            return False

    def nodeconf(self, message: dict, context=None) -> bool:
        Logger.debug(f"sending nodeconf request: {message}")
        try:
            reply = self.communications_thread.request_to_nodeconf(message)
            Logger.debug(f"Received nodeconf reply: {reply}")
            if "OK" in reply.values():
                return True
            else:
                return False
        except Exception as e:
            Logger.error(f"{type(e)} sending nodeconf request: {e}")
            return False

    def _nodelist_refuse(self, context, msg: str) -> bool:
        """Refuse a nodelist_modify with one clean sentence for the operator.

        Every failure path in nodelist_modify goes through here and returns
        False. It must NOT raise: editor_command_callback's except clause also
        replies (prefixing "Command <class 'RuntimeError'>: ..."), and the
        editor wraps that again as "Engine reports error: ...". Raising after
        replying would also put two replies on a single NNG Rep context.

        Clears the pending editor request the same way the generic error path
        does (see editor_command_callback): capture the uuid, clear it, then
        reply with it explicitly, so no stale uuid is left behind for whatever
        reads get_editor_request() next.
        """
        Logger.error(f"nodelist_modify refused: {msg}")
        request_uuid = self.get_editor_request()
        self.set_editor_request("")
        self.error_to_editor(
            context, value=msg, request_uuid=request_uuid, action="nodelist_modify"
        )
        return False

    def nodelist_modify(self, message: dict, context=None) -> bool:
        """Adopt or un-adopt a node, then refresh our cached topology.

        Forwards {'action','value','modify_action'} to cuems-nodeconf over
        /tmp/nodeconf.ipc, which flips <adopted> in network_map.xml. On success
        we re-read that file, because our own copy was loaded once at startup
        (ConfigManager(load_all=True)) and would otherwise keep the GO gate
        blind to the change until an engine restart.

        Returns True only when nodeconf confirmed AND our reload succeeded; the
        caller confirms "OK" to the editor on True. Every False path has
        already sent an explanatory error.
        """
        node_uuid = message.get("value")
        modify_action = message.get("modify_action")
        Logger.info(f"nodelist_modify: {modify_action} node {node_uuid}")

        # Adoption is a setup-time operation. Refuse (never stop anything) when
        # a project is running, and also when one is merely loaded: the GO
        # gate's _required_nodes snapshot is computed once, in load_project, so
        # a REMOVE accepted now would leave it waiting on a node the operator
        # just removed until the next load.
        if self.get_status("running") == "yes":
            return self._nodelist_refuse(
                context,
                "Cannot modify the node list while a project is running. "
                "Stop playback first.",
            )
        if self.get_status("load"):
            return self._nodelist_refuse(
                context,
                "Cannot modify the node list while a project is loaded. "
                "Unload the project first.",
            )

        if not node_uuid or not isinstance(node_uuid, str):
            return self._nodelist_refuse(
                context, f"nodelist_modify needs a node uuid, got {node_uuid!r}"
            )
        if modify_action not in ("ADD", "REMOVE"):
            return self._nodelist_refuse(
                context,
                f"Invalid modify_action: {modify_action!r}. Must be 'ADD' or 'REMOVE'",
            )

        # Fail fast when the daemon is not there at all. Measured on the rig:
        # with the socket absent, request_to_nodeconf does NOT return quickly —
        # it burns the full 15 s IPC timeout and then raises. Editor commands
        # are serialized by the engine's single listener, so a second click
        # queues behind the first and can blow the editor's own 25 s timeout,
        # turning a clear refusal into "Engine did not respond". nodeconf ships
        # disabled on most of the fleet, so this is the common path, not a rare
        # one.
        if not os.path.exists(NODECONF_IPC_PATH):
            return self._nodelist_refuse(
                context,
                "The node configuration service (cuems-nodeconf) is not "
                "running on this controller, so the node list cannot be "
                "changed. Enable it with: systemctl enable --now cuems-nodeconf",
            )

        try:
            reply = self.communications_thread.request_to_nodeconf(
                message, timeout=NODECONF_TIMEOUT_S
            )
        except Exception as e:
            return self._nodelist_refuse(
                context, f"Could not reach cuems-nodeconf: {type(e).__name__}: {e}"
            )

        # Communicator.send_request swallows every exception and returns None —
        # an absent socket (nodeconf disabled, which is the fleet default) and a
        # peer that never answers both land here.
        if reply is None:
            return self._nodelist_refuse(
                context,
                "The node configuration service (cuems-nodeconf) is not "
                "responding. Is it enabled on this controller?",
            )
        if not isinstance(reply, dict):
            return self._nodelist_refuse(
                context, f"Unexpected reply from cuems-nodeconf: {reply!r}"
            )
        if not reply.get("OK", False):
            return self._nodelist_refuse(
                context, reply.get("error", "cuems-nodeconf reported an error")
            )

        Logger.info(
            f"nodelist_modify: cuems-nodeconf confirmed {modify_action} "
            f"for node {node_uuid}"
        )

        # nodeconf has already rewritten network_map.xml. If we cannot re-read
        # it the operation is a PARTIAL success: the map (and so the editor and
        # the UI) is correct, only this process is behind. Say exactly that
        # instead of confirming OK over a stale topology.
        try:
            self._reload_network_map()
        except Exception as e:
            Logger.error(f"{type(e).__name__} reloading network_map: {e}")
            return self._nodelist_refuse(
                context,
                f"Node {modify_action.lower()}ed, but the engine could not "
                f"reload the topology ({type(e).__name__}: {e}) — restart "
                f"cuems-controller-engine before loading a project.",
            )
        return True

    def _reload_network_map(self) -> None:
        """Re-read network_map.xml and re-register per-node OSC routes.

        Targeted on purpose: ConfigManager.load_network_map() reassigns
        self.cm.network_map to a NEW dict, so a concurrent reader sees either
        the old one or the new one, never a torn one. A full
        ConfigManager(load_all=True) would also re-read settings and mappings —
        that is the "restart both daemons" trap, not what we want here.

        ORDER MATTERS: _register_node_osc_handlers() calls
        NetworkMap.get_nodes_by_adoption(), which mutates online/adopted from
        str to bool IN PLACE and therefore survives only one pass over a given
        dict (same hazard _adopted_uuids_from_network_map documents). It is safe
        only on the freshly reloaded dict — never call it as a standalone
        "shortcut" refresh.
        """
        self.cm.load_network_map()
        Logger.info("network_map reloaded after a node list change")
        self._register_node_osc_handlers()

    #########################
    # Status Updates (stub - OSCQuery removed)
    #########################

    def set_oscquery_values(self, values: dict):
        """Stub for OSCQuery value setting - OSCQuery server has been removed.

        Status updates are now handled via internal state tracking.
        TODO: Implement WebSocket status push if UI needs real-time status.
        """
        for key, value in values.items():
            Logger.debug(f"Status update (no-op): {key} = {repr(value)}")

    def _collect_project_nodes(self, cuelist) -> set[str]:
        """Walk a cuelist and return the set of node UUIDs referenced by any
        cue's output_name.

        output_name format depends on cue type:
          - video / audio: "<36-char UUID>_<index>" (e.g.
            - "07131798-...-...d18f_0")
          - DMX:           "<UUID>" (no suffix)
        In both cases, output_name[:36] is the node UUID. We validate with a
        cheap UUID-shape check (hyphens at positions 8/13/18/23) so garbage
        output names don't leak non-UUID strings into the set.
        """
        from cuemsutils.cues import CueList

        nodes: set[str] = set()
        if not (hasattr(cuelist, "contents") and cuelist.contents):
            return nodes
        for item in cuelist.contents:
            if item is None:
                continue
            outputs = getattr(item, "outputs", None) or []
            for out in outputs:
                if not isinstance(out, dict):
                    continue
                name = out.get("output_name") or ""
                if len(name) >= 36:
                    head = name[:36]
                    if (
                        head[8] == "-"
                        and head[13] == "-"
                        and head[18] == "-"
                        and head[23] == "-"
                    ):
                        nodes.add(head)
            if isinstance(item, CueList):
                nodes.update(self._collect_project_nodes(item))
        return nodes

    def _collect_cue_ids(self, cuelist) -> list[str]:
        """
        Recursively collect all cue IDs from a cuelist (including nested
        CueLists).
        """
        from cuemsutils.cues import CueList

        ids = []
        if hasattr(cuelist, "contents") and cuelist.contents:
            for item in cuelist.contents:
                if item is None:
                    continue
                ids.append(item.id)
                if isinstance(item, CueList):
                    ids.extend(self._collect_cue_ids(item))
        return ids

    def _collect_cue_names(self, cuelist) -> dict[str, str]:
        """Recursively collect cue names from a cuelist, same walk as
        _collect_cue_ids (nested CueLists included, as items and recursed).

        Reads the name as a dict item, not through the Cue.name property: the
        property raises KeyError on a cue that has no name key. None becomes
        "" and anything else is str()-ed as is (never `or ""`, so a name an
        old cuems-utils coerced to 0/False still prints).
        """
        from cuemsutils.cues import CueList

        names = {}
        if hasattr(cuelist, "contents") and cuelist.contents:
            for item in cuelist.contents:
                if item is None:
                    continue
                name = item.get("name")
                names[item.id] = "" if name is None else str(name)
                if isinstance(item, CueList):
                    names.update(self._collect_cue_names(item))
        return names

    def _collect_cue_enabled(self, cuelist) -> dict[str, bool]:
        """Recursively collect cue enabled states from a cuelist."""
        from cuemsutils.cues import CueList

        result = {}
        if hasattr(cuelist, "contents") and cuelist.contents:
            for item in cuelist.contents:
                if item is None:
                    continue
                result[item.id] = chain_pass.cue_enabled(item)
                if isinstance(item, CueList):
                    result.update(self._collect_cue_enabled(item))
        return result

    def _broadcast_cue_name(self, cue_id: str, name: str) -> None:
        """
        Broadcast a cue's name to UI at /engine/status/cue_name/{uuid}.
        Sent once per load (no throttle), like cue_enabled.
        """
        if (
            hasattr(self, "communications_thread")
            and self.communications_thread
            and hasattr(self.communications_thread, "broadcast_osc")
        ):
            self.communications_thread.broadcast_osc(
                f"/engine/status/cue_name/{cue_id}", name
            )

    def _broadcast_cue_enabled(self, cue_id: str, enabled: bool) -> None:
        """
        Broadcast per-cue enabled status to UI at
        /engine/status/cue_enabled/{uuid}.
        """
        if (
            hasattr(self, "communications_thread")
            and self.communications_thread
            and hasattr(self.communications_thread, "broadcast_osc")
        ):
            self.communications_thread.broadcast_osc(
                f"/engine/status/cue_enabled/{cue_id}", 1 if enabled else 0
            )

    def _broadcast_cue_status(
        self, cue_id: str, value: int, force: bool = False
    ) -> None:
        """
        Broadcast per-cue status to UI via WebSocket OSC at
        /engine/status/cue/{uuid}.

        Values: 0=unplayed, 1-99=playing (1 until percentage is enabled),
        100=played, -1=error.

        State transitions (force=True: values 0, 1, 100) bypass throttle and
        broadcast
        immediately. In-progress percentage updates (2-99) are throttled
        per-cue to
        CUE_BROADCAST_MIN_INTERVAL to limit WS traffic even when multiple
        remote nodes
        send updates in quick succession (Tier 2 of the two-tier throttle
        strategy).
        """
        if not force:
            now = time.monotonic()
            last = self._cue_broadcast_timestamps.get(cue_id, 0)
            if now - last < self.CUE_BROADCAST_MIN_INTERVAL:
                return
            self._cue_broadcast_timestamps[cue_id] = now
        if (
            hasattr(self, "communications_thread")
            and self.communications_thread
            and hasattr(self.communications_thread, "broadcast_osc")
        ):
            self.communications_thread.broadcast_osc(
                f"/engine/status/cue/{cue_id}", value
            )

    def _broadcast_status(self, key: str, value) -> None:
        """Push status to UI via WebSocket OSC (realtime)."""
        if (
            hasattr(self, "communications_thread")
            and self.communications_thread
            and hasattr(self.communications_thread, "broadcast_osc")
        ):
            self.communications_thread.broadcast_osc(f"/engine/status/{key}", value)

    @staticmethod
    def _cluster_warning_payload(diagnosis: dict | None) -> str:
        """Serialize a load diagnosis for the OSC status channel.

        OSC cannot carry lists, so this travels as a JSON string — the same
        thing the codebase already does elsewhere on this channel. A cleared
        diagnosis serializes to empty lists rather than being withheld: a clean
        load after a bad one has to actively erase the previous warning, or it
        stays on the operator's screen forever.
        """
        d = diagnosis or {}
        return json.dumps(
            {
                "load_id": d.get("load_id", 0),
                "project": d.get("project", ""),
                "missing": d.get("missing", []),
                "unreachable": d.get("unreachable", []),
            }
        )

    def _broadcast_cluster_warning(self, diagnosis: dict | None) -> None:
        """Push the load diagnosis to every connected UI. Always sent."""
        self._broadcast_status(
            "cluster_warning", self._cluster_warning_payload(diagnosis)
        )

    def _clear_load_diagnosis(self) -> None:
        """Forget the last load's diagnosis and erase it from every UI.

        Called wherever a load ENDS — a new load starting, a load failing
        early, an unload — but deliberately NOT from _clear_playback_state(),
        which also runs on STOP: a stopped project is still loaded, and its
        missing nodes are still missing.
        """
        with self._cluster_lock:
            self._load_diagnosis = None
        self._broadcast_cluster_warning(None)

    async def _on_ws_client_connect(self, websocket) -> None:
        """Send full state dump to a newly connected WebSocket client."""
        from .osc.WebSocketOscHandler import build_osc_message

        # Engine status
        for key in ("running", "armed", "load", "nextcue"):
            val = self.get_status(key)
            if val is not None:
                data = build_osc_message(f"/engine/status/{key}", val)
                if data:
                    await websocket.send(data)

        # Last load's cluster diagnosis. Replayed here because with boot
        # auto-load the browser is normally opened well after the load, so the
        # push in _resolve_cluster_state has nobody listening.
        with self._cluster_lock:
            diagnosis = dict(self._load_diagnosis) if self._load_diagnosis else None
        data = build_osc_message(
            "/engine/status/cluster_warning",
            self._cluster_warning_payload(diagnosis),
        )
        if data:
            await websocket.send(data)

        # Per-cue playback status
        for cid, status in self.cue_status.items():
            data = build_osc_message(f"/engine/status/cue/{cid}", status)
            if data:
                await websocket.send(data)

        # Per-cue enabled status
        for cid, enabled in self.cue_enabled_status.items():
            data = build_osc_message(
                f"/engine/status/cue_enabled/{cid}", 1 if enabled else 0
            )
            if data:
                await websocket.send(data)

        # Per-cue names (after `load` above, like the live burst)
        for cid, name in self.cue_names.items():
            data = build_osc_message(f"/engine/status/cue_name/{cid}", name)
            if data:
                await websocket.send(data)

        # Per-mixer-channel volume status.
        # Scale note: each entry is one ~80-byte WS message. Acceptable up to
        # ~500 entries (~40 KB / ~500 ms over LAN). If a deployment ever
        # exceeds that (e.g. 8 nodes × 64 channels), switch to a single OSC
        # bundle via build_osc_bundle() instead of per-message sends.
        for key, vol in self.mixer_status.items():
            data = build_osc_message(f"/engine/status/audio/mixer/{key}/volume", vol)
            if data:
                await websocket.send(data)

        Logger.info("Late-join state dump sent to new WebSocket client")

    def on_timecode_change(self, value) -> None:
        """
        Broadcast timecode to UI as integer ms (whole seconds only), once per
        second.
        """
        try:
            ms = int(value) if value is not None else 0
        except (TypeError, ValueError):
            return
        current_second = ms // 1000
        if current_second != self._last_timecode_second:
            self._last_timecode_second = current_second
            self._broadcast_status("timecode", current_second * 1000)
            Logger.debug(f"Timecode broadcast {current_second}s")

    def _clear_playback_state(self):
        """
        Clear runtime playback tracking: timestamps, the UI's timecode, and
        the timecode itself.

        1amfwm7k6dv: what a load, a STOP and an unload decide -- armed=no,
        nobody counted as armed, no watchdog, the standby cue, "stop the
        timecode" -- is decided in their hold of _standby_lock (_close_go,
        _set_standby, _want_timecode). This runs after that hold, outside
        it: stopping the MTC master waits.
        """
        self._cue_broadcast_timestamps.clear()
        self._last_timecode_second = -1
        self._broadcast_status("timecode", 0)
        self._apply_timecode()

    #########################
    # Project management
    #########################

    def _refuse_load(self, project_name, why, context, deploy_only) -> bool:
        """Refuse a load with one sentence, and return False.

        The editor waits for a reply to its request: it gets this sentence
        as an error, once (no raise: editor_command_callback's except would
        prefix the text with the exception's class and log it as an ERROR).
        The OSC load (deploy_project) has no context: nobody waits for a
        reply, and the pending editor request is another command's, so it is
        left alone. Called outside _standby_lock: the reply waits for its
        send.
        """
        msg = f"Cannot load project {project_name}{why}"
        Logger.warning(msg)
        if context is not None:
            request_uuid = self.get_editor_request()
            self.set_editor_request("")
            self.error_to_editor(
                context,
                value=msg,
                request_uuid=request_uuid,
                action="project_deploy" if deploy_only else "project_ready",
            )
        return False

    def load_project(self, project_name, context=None, deploy_only=False):
        run = object()
        refused = None
        # The hold is inside the try: a load that raises in it leaves no
        # marker behind, which would refuse every later one.
        try:
            with self._standby_lock:
                if self.get_status("running") == "yes":
                    refused = " while running. Stop playback first."
                elif self._load_run is not None:
                    # The editor's loads and unloads come one at a time; this
                    # is the OSC load path crossing one of them.
                    refused = ": another load or unload is in progress."
                else:
                    Logger.info(f"Loading project {project_name}")
                    # From here until the table is made there is no token, no
                    # table and no standby cue, and GO is closed: a GO, a
                    # toggle, a selection or a node's report in between finds
                    # nothing of the previous project to act on.
                    self._load_run = run
                    self._bump_run_seq("load")
                    self._close_go()
                    self._forget_flags()
                    self._set_standby(None, "load")
                    self._want_timecode("stop")
            if refused is not None:
                return self._refuse_load(project_name, refused, context, deploy_only)
            return self._load_project_run(project_name, context, deploy_only)
        finally:
            with self._standby_lock:
                if self._load_run is run:
                    self._load_run = None

    def _load_project_run(self, project_name, context, deploy_only):
        self._clear_playback_state()
        self._reset_node_latency()
        self.reset_script()
        # Before anything can fail. load_project_config() and read_script()
        # both return False further down, and without this the previous
        # project's warning would stay on screen for a project that, to the
        # operator, just failed to load. A successful _resolve_cluster_state
        # overwrites it a few lines later.
        self._clear_load_diagnosis()
        # The same argument, applied to the load status. reset_script() drops
        # self.script, but nothing dropped `load`, so a failed load left the
        # engine holding no project while still broadcasting the PREVIOUS
        # project's name on /engine/status/load. That lie reached the transport
        # bar and power-bridge alike — project_loaded() stayed True, so
        # /setnextcue and /gocue were accepted against a project the engine no
        # longer had. The two signals now die together, which is what lets
        # get_project_status() trust either of them.
        # Deliberate cost: during a *successful* load the transport bar shows
        # "—" until the new name arrives, instead of the stale previous one.
        self.set_status("load", "")

        if deploy_only:
            Logger.info(f"Deploy only requested for {project_name}")
            return True

        try:
            self.cm.load_project_config(project_name)
        except Exception as e:
            Logger.error(f"Error loading project config: {e}")

            request_uuid = self.get_editor_request()
            self.set_editor_request("")
            self.error_to_editor(
                context,
                f"Project config error: {e}",
                request_uuid=request_uuid,
                action="project_ready",
            )
            return False

        try:
            self.read_script(project_name)
        except Exception as e:
            Logger.error(f"Error loading project script: {e}")

            request_uuid = self.get_editor_request()
            self.set_editor_request("")
            self.error_to_editor(
                context,
                f"Project script error: {e}",
                request_uuid=request_uuid,
                action="project_ready",
            )
            return False

        Logger.info(f"Script from {project_name} loaded")
        self.script.unix_name = project_name

        # 1amfwm7k6dv: the controller walks the links (the standby cue after
        # a GO), so its script is linked as a node's is; nothing is armed.
        cues = self.link_script()

        # Initialise per-cue status: every cue starts as unplayed (0).
        # Broadcasts one WS message per cue so the UI can populate its cue
        # list.
        self.cue_status = {cid: 0 for cid in self._collect_cue_ids(self.script.cuelist)}
        for cid in self.cue_status:
            self._broadcast_cue_status(cid, 0, force=True)
        Logger.info(f"Cue status initialised for {len(self.cue_status)} cues")

        # Initialise per-cue enabled status from XML (resets show-time
        # overrides). 1amfwm7k6dv: one hold mints the load's token (F1) and
        # makes the table, the numbers and the standby cue, the first
        # enabled cue of the script. From here toggles and selections are
        # taken for this load.
        with self._standby_lock:
            self._load_token = uuid4().hex
            self._cues = cues
            self._toggle_n = {}
            self._report_c = {}
            self.cue_enabled_status = self._collect_cue_enabled(self.script.cuelist)
            for cid, enabled in self.cue_enabled_status.items():
                self._broadcast_cue_enabled(cid, enabled)
            self._set_standby(chain_pass.first_enabled(self.script.cuelist), "load")
        Logger.info(
            f"Cue enabled status initialised for {len(self.cue_enabled_status)} cues"
        )

        # Update internal status.
        # This broadcast carries the project's unix_name, NOT its uuid, and
        # that is a decision rather than a leftover: the frontend prints this
        # string in the transport bar and matches it against project.unix_name,
        # so switching it to a uuid shows the operator a raw uuid and breaks
        # that match. Consumers that need the uuid ask project_status, which
        # returns both (869dr2k2h, closed the additive way).
        self.set_status("load", project_name)

        # Per-cue names, deliberately AFTER the load status (unlike cue_status
        # and cue_enabled above): duplicated projects share cue uuids, so a
        # client treats a change of `load` as "new table" and refills it from
        # this burst. Keep this order.
        self.cue_names = self._collect_cue_names(self.script.cuelist)
        for cid, name in self.cue_names.items():
            self._broadcast_cue_name(cid, name)
        Logger.info(f"Cue names initialised for {len(self.cue_names)} cues")

        # Probe cluster, derive _required_nodes for GO gating, refresh <online>
        # in network_map. Done BEFORE _forward_load_to_nodes so the gating set
        # is in place by the time nodes start sending armed_ready.
        self._resolve_cluster_state()

        # Timecode starts on load; runs until next load or engine shutdown.
        # 1amfwm7k6dv: decided and started BEFORE the load command is
        # queued, and only here for a load: a node's armed_ready, which can
        # arrive as soon as the command is out, finds it playing and does
        # not start it again (a second start would pause it).
        with self._standby_lock:
            self._want_timecode("play")
        self._apply_timecode()

        # Forward load command to NodeEngine via NNG (nodes will arm cues),
        # with the token and the standby cue as they are in this hold: a
        # selection or a toggle made before it rode the table or is named
        # here, one made after it is queued behind the load command.
        with self._standby_lock:
            # Enable mtc_callback → on_timecode_change → broadcast
            self.go_offset = 0
            self._load_sent = True
            self._forward_load_to_nodes(project_name)

        # armed=yes is NOT set here -- it's set when NodeEngine reports
        # armed_ready via status_operation_callback, ensuring cues are actually
        # armed before the UI shows GO as available

        # Confirm the project is loaded
        self.set_show_lock_file()
        Logger.info(f"Project {project_name} loaded")
        # Note: Don't clear editor_request here - handle_editor_command will
        # clear it after confirmation
        return True

    def deploy_project(self, project_name):
        self.load_project(project_name)

    def go_script(self, value, context=None):
        if self.get_status("armed") != "yes":
            Logger.warning("Cues not armed. GO not available.")
            return

        if not self.script:
            Logger.warning("No script loaded, cannot process GO command.")
            return

        # R1 (test knob, inert in production): the press lands on a set
        # phase of its MTC frame. Before the hold: it waits (1amfwm7k6dv).
        if self.mtc_listener is not None and self.mtc_listener.is_receiving():
            test_knobs.wait_for_phase(self._interpolated_mtc_ms)

        # 1amfwm7k6dv: one hold decides the cue this GO starts and the
        # standby cue it leaves, and queues the GO: a selection, a toggle, a
        # STOP or another GO is wholly before it or wholly after it, here
        # and on every node.
        with self._standby_lock:
            return self._go_script_held(value)

    def _go_script_held(self, value):
        if self.get_status("armed") != "yes":
            Logger.warning("Cues not armed. GO not available.")
            return

        if not self.script:
            Logger.warning("No script loaded, cannot process GO command.")
            return

        cue = self._standby
        if cue is None:
            # D2: nothing to start; no GO is sent and nothing changes.
            Logger.info("No more cues. Press STOP to restart.")
            return

        self.set_status("running", "yes")

        # Ship OUR GO instant to every node instead of letting each one read
        # its own MTC whenever it happens to execute the command. Badajoz,
        # 2026-09-25: a node whose setnextcue pre-arm held _command_lock for
        # ~500ms read its own MTC ~520ms later than the other two boxes and
        # anchored its whole Auto-continue chain late -- MTC-following cannot
        # correct a wrong anchor, only agreeing on one avoids it. Nodes older
        # than this fix never read `value` on "go" (NodeEngine.go_script), so
        # this is safe to send unconditionally; a node running this fix falls
        # back to its own local MTC (NodeEngine._resolve_go_anchor) whenever
        # this dict is absent, malformed, or the lag looks wrong.
        # Only a LIVE reading may become the cluster's anchor: a listener that
        # never opened its port reads 0.0 forever, and shipping that made
        # every node fire 4.48s late on test2 (2026-09-25). Without a live
        # reading, send the GO without an anchor -- each node falls back to
        # its own MTC, exactly as before this fix.
        # Always a dict (869fc8ytz): it carries the run counter that
        # cross-node follow messages are checked against. Nodes read nothing
        # else from the GO value, so the caller's own `value` is not passed on.
        #
        # 869feynrj §4.5b-d, D11: the anchor is LED -- the interpolated MTC at
        # the press + L, ceiled to the next MTC frame -- so the cues of this
        # GO are set up and their follows committed before their start, and
        # every start stays on the 40 ms grid. lead_ms rides along so a node
        # checks plausibility against the press instant and its own fallback
        # leads by the same L. The one other place L is applied is that
        # fallback (S0-13): seeds are never led.
        lead = self._go_lead_ms()
        go_value = {"run_seq": self._run_seq, "lead_ms": round(lead, 3)}
        # 1amfwm7k6dv: the GO names the cue it starts and the standby cue it
        # leaves ("" for none). If the walk fails the GO goes out without
        # ``next`` (each node walks from the named cue itself) and the
        # controller's standby cue stays where it is, with an ERROR.
        # The standby cue moves only once the GO is queued: a GO that fails
        # before that is lost, but the next press starts the same cue.
        go_value["cue"] = str(cue.id)
        after = cue
        try:
            after = chain_pass.standby_after(cue)
        except Exception as e:
            Logger.error(
                f"GO on {cue.id}: the standby cue after it could not be "
                f"worked out ({e}); it stays on {cue.id}"
            )
        else:
            go_value["next"] = str(after.id) if after is not None else ""
        if self.mtc_listener is not None:
            if self.mtc_listener.is_receiving():
                now = self._interpolated_mtc_ms()
                anchor = go_lead.ceil_frame(now + lead)
                go_value["go_mtc_ms"] = anchor
                self._log_go_lead(now, lead, anchor)
                # R11 (test knob, inert in production): an MTC jump mid-pass.
                self._test_mtc_jump(anchor)
            else:
                Logger.error(
                    "GO: controller MTC listener is not receiving -- sending GO "
                    "without a shared anchor; each node will anchor on its own "
                    "MTC. Check the controller's MIDI/MTC setup."
                )

        # Forward GO to NodeEngine via NNG (needed when called from editor;
        # when called from WebSocket the comms layer also forwards, but the
        # NodeEngine's run_command is idempotent so a double-call is harmless)
        # ``load``: a node that holds another load starts nothing.
        self._forward_command_to_nodes(
            "/engine/command/go", go_value, extra={"load": self._load_token}
        )
        if after is not cue:
            self._set_standby(after, "go")

        Logger.info("GO command processed")
        return True

    def _log_go_lead(self, press_ms: float, lead: float, anchor: float) -> None:
        """869feynrj step 3: one line per operator GO that ships a led anchor
        (fixed wording, ms with one decimal)."""
        required = set(getattr(self, "_required_nodes", ()) or ())
        known = self._latencies()
        source = go_lead.lead_source({n: known.get(n) for n in required})
        who = f"L from {source[0]} {source[1]:.1f} ms" if source else "L floor"
        Logger.info(
            f"GO lead: press {press_ms:.1f} ms (interp), L {lead:.1f} ms, anchor "
            f"{anchor:.1f} ms (ceil +{anchor - (press_ms + lead):.1f} ms), "
            f"lead_ms {lead:.1f}, {who}"
        )

    def _test_mtc_jump(self, anchor: float) -> threading.Thread | None:
        """R11 (869feynrj step 5, test knob CUEMS_TEST_MTC_JUMP, inert without
        CUEMS_TEST_KNOBS=1): once the interpolated MTC passes anchor + after,
        move the MTC generator by delta with MTCSender_setTime (it pauses,
        sends the new full-frame position and resumes), so every node sees one
        real jump during the pass. Off the GO's path: a daemon thread."""
        plan = test_knobs.mtc_jump_next()
        if plan is None or getattr(self, "mtcmaster", None) is None:
            return None
        after, delta, k, n = plan
        due = anchor + after

        def run():
            deadline = time.monotonic() + 30.0
            while self._interpolated_mtc_ms() < due:
                if time.monotonic() > deadline:
                    Logger.warning(
                        f"TEST KNOB: MTC jump {k}/{n} not done: MTC never "
                        f"reached {due:.1f} ms"
                    )
                    return
                time.sleep(0.002)
            cur = self._interpolated_mtc_ms()
            target = max(0.0, cur + delta) % 86_400_000.0
            libmtcmaster.MTCSender_setTime(self.mtcmaster, int(round(target * 1e6)))
            Logger.warning(
                f"TEST KNOB: MTC jump {k}/{n} at anchor+{cur - anchor:.1f} ms: "
                f"{cur:.1f} -> {target:.1f} ms (delta {delta:+.1f} ms)"
            )

        t = threading.Thread(target=run, name="TestMtcJump", daemon=True)
        t.start()
        return t

    def _interpolated_mtc_ms(self) -> float:
        """MtcListener.interpolated_ms, or the whole-frame main_tc."""
        listener = self.mtc_listener
        fn = getattr(listener, "interpolated_ms", None)
        if callable(fn):
            try:
                value = fn()
            except Exception:
                value = None
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
        return listener.main_tc.milliseconds_exact

    def _setnextcue_handler(self, value):
        """
        Handle setnextcue from UI.

        1amfwm7k6dv: the controller owns the standby cue. The id is
        lower-cased (script ids are), refused with a WARNING when no project
        is loaded or the id is not one of its cues, else it becomes the
        standby cue and is queued to the nodes in the same hold. While a
        load has not sent its command yet nothing is queued: the load
        command names the standby cue itself.
        """
        cue_id = str(value).strip().lower() if value else ""
        with self._standby_lock:
            cue = self._cues.get(cue_id) if self._load_token is not None else None
            if cue is None:
                Logger.warning(
                    f"setnextcue refused: {value!r} is not a cue of the loaded "
                    "project"
                )
                return
            self._set_standby(cue, "selection")
            if self._load_sent:
                self._forward_command_to_nodes(
                    "/engine/command/setnextcue",
                    cue_id,
                    extra={"load": self._load_token},
                )

    def _cue_enabled_handler(self, value):
        """Handle cue_enabled toggle from UI.

        Value format: "<cue_id> <0|1>" (space-separated UUID and enabled flag).
        """
        if not value or not isinstance(value, str):
            Logger.warning(f"Invalid cue_enabled value: {repr(value)}")
            return

        parts = value.split(" ", 1)
        if len(parts) != 2 or parts[1] not in ("0", "1"):
            Logger.warning(
                f'Invalid cue_enabled format (expected "uuid 0|1"): {repr(value)}'
            )
            return

        cue_id, enabled_str = parts
        enabled = enabled_str == "1"

        # D31 (d), 1amfwm7jnqf: the controller's MTC at the send rides beside
        # the unchanged string; none when the listener is not receiving.
        sent_ms = self._toggle_send_time()
        # 1amfwm7k6dv (F2): the controller owns the flag. One hold numbers
        # the toggle for its cue, writes the table and the cue object, tells
        # the UI and queues it with the load's token: the nodes receive the
        # toggles of a cue in the order of their numbers. It does not move
        # the standby cue (D10).
        with self._standby_lock:
            cue = self._cues.get(cue_id) if self._load_token is not None else None
            if cue is None or cue_id not in self.cue_enabled_status:
                Logger.warning(f"cue_enabled: unknown cue_id {cue_id}")
                return
            number = self._toggle_n.get(cue_id, 0) + 1
            self._toggle_n[cue_id] = number
            self.cue_enabled_status[cue_id] = enabled
            cue.enabled = enabled
            self._broadcast_cue_enabled(cue_id, enabled)
            extra = {"load": self._load_token, "n": number}
            if sent_ms is not None:
                extra["sent_ms"] = sent_ms
            self._forward_command_to_nodes(
                "/engine/command/cue_enabled", value, extra=extra
            )
        Logger.info(f'Cue {cue_id} {"enabled" if enabled else "disabled"}')

    def _note_engine_version(self, sender, version) -> None:
        """D16 (1amfwm7jnqf): the node's cuems-engine version, from its
        armed_ready, logged once per load and node; a WARNING when it differs
        from this controller's or is absent (an older node). GO is never
        blocked by it. Never raises."""
        try:
            seen = self.__dict__.setdefault("_engine_versions_seen", set())
            key = (getattr(self, "_load_id", 0), sender)
            if key in seen:
                return
            seen.add(key)
            theirs = str(version) if version else "unknown"
            Logger.info(f"Node {sender} runs cuems-engine {theirs}")
            own = engine_version()
            if theirs != own:
                Logger.warning(
                    f"Engine version mismatch: node {sender} runs {theirs}, this "
                    f"controller {own}; run the same cuems-engine on every box "
                    "of this cluster"
                )
        except Exception as e:
            Logger.error(f"Engine version of node {sender} not checked: {e}")

    def _toggle_send_time(self) -> float | None:
        """This controller's MTC now, or None when its listener is not
        receiving (or there is none). Never raises."""
        listener = getattr(self, "mtc_listener", None)
        if listener is None:
            return None
        try:
            receiving = listener.is_receiving()
        except Exception:
            receiving = False
        if receiving is not True:
            return None
        try:
            return float(self._interpolated_mtc_ms())
        except Exception:
            return None

    def _forward_command_to_nodes(self, address: str, value, extra=None) -> None:
        """Forward a generic command to NodeEngine via NNG. ``extra``: more
        keys for the operation's data, beside ``value`` and ``address`` (an
        engine up to 0.1.0rc6-8 reads those two by key and ignores the
        rest)."""
        if not hasattr(self, "communications_thread") or not self.communications_thread:
            Logger.warning(
                "Cannot forward command to nodes: communications thread not available"
            )
            return

        parts = address.strip("/").split("/")
        command_name = parts[-1] if parts else address

        operation = NodeOperation(
            type=OperationType.COMMAND,
            action=ActionType.UPDATE,
            sender=(
                self.cm.node_conf.get("uuid", "controller")
                if hasattr(self, "cm") and self.cm
                else "controller"
            ),
            target=command_name,
            data={"value": value, "address": address, **(extra or {})},
        )

        try:
            asyncio.run_coroutine_threadsafe(
                self.communications_thread.nng_hub.send_operation(operation),
                self.communications_thread.event_loop,
            )
            Logger.debug(f"Forwarded command to nodes: {command_name} = {repr(value)}")
        except Exception as e:
            Logger.error(f"Error forwarding command to nodes: {e}")

    def _controller_uuid(self) -> str:
        if hasattr(self, "cm") and self.cm:
            return self.cm.node_conf.get("uuid", "controller")
        return "controller"

    def _adopted_uuids_from_network_map(self) -> set[str]:
        """Read adopted node UUIDs from the in-memory network_map.

        We avoid NetworkMap.get_nodes_by_adoption() because it mutates the dict
        via strtobool — only works on the first pass; subsequent calls raise
        because `adopted`/`online` are no longer string-typed.
        """
        out: set[str] = set()
        try:
            node_list = (self.cm.network_map or {}).get("node_list", [])
            for entry in node_list:
                if not isinstance(entry, dict):
                    continue
                node = entry.get("node") or {}
                uuid = node.get("uuid")
                adopted = node.get("adopted", False)
                if isinstance(adopted, str):
                    adopted = adopted.strip().lower() in ("true", "1", "yes")
                if adopted and uuid:
                    out.add(uuid)
        except Exception as e:
            Logger.warning(f"Could not read network_map: {e}")
        return out

    def _node_label(self, uuid: str) -> str:
        """Human-readable name for a node, for LOG LINES ONLY.

        A bare UUID in a journal is unreadable under pressure, so the log says
        `node01 (2b6f…)`. Wire payloads stay UUID-only: role_id/alias are
        mutable projections per the node-identity contract, and the browser
        already resolves them from initial_mappings. Two sources of truth for a
        name is exactly what that contract forbids.
        """
        try:
            node_list = (self.cm.network_map or {}).get("node_list", [])
            for entry in node_list:
                if not isinstance(entry, dict):
                    continue
                node = entry.get("node") or {}
                if node.get("uuid") != uuid:
                    continue
                for field in ("alias", "role_id", "hostname"):
                    name = node.get(field)
                    if name:
                        return f"{name} ({uuid[:8]}…)"
                break
        except Exception:
            pass
        return uuid

    def _probe_cluster_liveness(self, timeout: float = 1.5) -> set[str]:
        """Broadcast a ping to all nodes and collect pong replies.

        ⚠ NOT re-entrant, and not safe to run twice concurrently: the pong
        bookkeeping below (_pong_responses / _pong_expected / _pong_event) is
        shared instance state with no per-call correlation id, so two probes in
        flight would eat each other's replies. Nothing enforces that — it holds
        only because every caller arrives through the engine's single editor
        listener, which awaits one command's handler before accepting the next
        (see ControllerCommunications.editor_listener). If editor commands are
        ever processed concurrently, this needs a real lock or a correlation id
        first. get_cluster_status made this reachable from the UI, so the
        invariant now matters beyond project loads.

        The set of senders that respond within `timeout` is the authoritative
        "alive right now" view of the cluster. The controller's own UUID is
        always included (it never needs to ping itself).

        Returns the set of UUIDs that are alive.
        """
        controller_uuid = self._controller_uuid()
        adopted_uuids = self._adopted_uuids_from_network_map()

        expected = adopted_uuids - {controller_uuid}

        with self._cluster_lock:
            self._pong_responses.clear()
            self._pong_expected = set(expected)
        self._pong_event.clear()

        if not expected:
            Logger.debug("Cluster probe: no remote nodes to ping")
            return {controller_uuid}

        if not hasattr(self, "communications_thread") or not self.communications_thread:
            Logger.warning("Cluster probe skipped: communications thread not available")
            return {controller_uuid}

        ping_op = NodeOperation(
            type=OperationType.COMMAND,
            action=ActionType.UPDATE,
            sender=controller_uuid,
            target="ping",
            data={"value": None, "address": "/engine/cluster/ping"},
        )
        try:
            asyncio.run_coroutine_threadsafe(
                self.communications_thread.nng_hub.send_operation(ping_op),
                self.communications_thread.event_loop,
            )
        except Exception as e:
            Logger.warning(f"Could not broadcast cluster ping: {e}")
            return {controller_uuid}

        # Early-exit wait. The comms thread sets the event when all expected
        # pongs have arrived; otherwise we wake on timeout with whatever did.
        self._pong_event.wait(timeout=timeout)

        with self._cluster_lock:
            alive = set(self._pong_responses)
        alive.add(controller_uuid)
        Logger.debug(
            f"Cluster probe: expected={sorted(expected)} "
            f"alive_remote={sorted(alive - {controller_uuid})}"
        )
        return alive

    def _resolve_cluster_state(self) -> None:
        """Probe the cluster and decide which nodes the GO gate must wait for.

        Snapshots three sets at load time:
          - adopted: UUIDs from network_map.xml
          - alive:   UUIDs that ponged within the probe window
          - project: UUIDs referenced by any cue's output_name in self.script

        Computes self._required_nodes = adopted & alive & project, then
        always adds the controller's own UUID (its node-engine always
        processes the load and sends armed_ready, so this is reachable —
        and prevents the degenerate set() >= set() = True case from
        flipping armed=yes before any node has loaded).

        Categorizes each adopted node and logs info / warning / error.
        Resets _armed_nodes for the new project.
        """
        controller_uuid = self._controller_uuid()
        adopted = self._adopted_uuids_from_network_map()
        try:
            project = self._collect_project_nodes(self.script.cuelist)
        except Exception as e:
            Logger.warning(f"Could not collect project nodes: {e}")
            project = set()
        alive = self._probe_cluster_liveness()

        # Categorize for operator visibility.
        for uuid in sorted(adopted):
            in_alive = uuid in alive
            in_project = uuid in project
            if in_alive and in_project:
                continue  # the silent happy path — tracked via armed_ready
            if in_alive and not in_project:
                Logger.info(
                    f"node {self._node_label(uuid)} online but unused by this "
                    f"project"
                )
            elif not in_alive and in_project:
                # Say what the code below actually does. `required` is
                # (adopted & alive & project), so this node is EXCLUDED from
                # the gate: GO is enabled without it and its cues stay silent.
                # The old wording here claimed "GO blocked", which sent anyone
                # debugging a mute show from the journal the wrong way.
                Logger.error(
                    f"node {self._node_label(uuid)} is used by this project "
                    f"but did not respond to ping; its cues will NOT play. "
                    f"GO is NOT blocked — the node is excluded from the arm "
                    f"gate."
                )
            else:
                Logger.warning(
                    f"node {self._node_label(uuid)} is adopted but did not "
                    f"respond to ping; not required by this project — "
                    f"investigate why it is offline"
                )

        # The two categories worth telling the operator about. Warn loudly,
        # never block: `required` below is untouched by any of this.
        #
        # The controller is excluded from both. It is added to `required`
        # unconditionally, so it can never be a node whose cues silently do not
        # play — and it is not always flagged `adopted` in network_map.xml, so
        # without this it would be reported as "not in the cluster" on a
        # perfectly healthy load. A false alarm here is worse than no alarm:
        # it teaches operators to ignore the real one.
        missing = sorted(project - adopted - {controller_uuid})
        unreachable = sorted((project & adopted) - alive - {controller_uuid})

        # Project nodes that are NOT adopted at all — script is broken for
        # this cluster.
        for uuid in missing:
            Logger.warning(
                f"project references node {self._node_label(uuid)} which is "
                f"not in the cluster; cues for it will not fire"
            )

        required = (adopted & alive & project) | {controller_uuid}

        with self._cluster_lock:
            self._adopted_nodes = set(adopted)
            self._required_nodes = required
            self._armed_nodes.clear()
            self._load_id += 1
            self._load_diagnosis = {
                "load_id": self._load_id,
                "project": str(self.get_status("load") or ""),
                "missing": missing,
                "unreachable": unreachable,
            }
            diagnosis = dict(self._load_diagnosis)

        Logger.info(
            f"Cluster state resolved: required={sorted(required)} "
            f"alive={sorted(alive)} adopted={sorted(adopted)} "
            f"project={sorted(project)}"
        )

        # Tell the UI, even when both lists are empty — see
        # _cluster_warning_payload.
        self._broadcast_cluster_warning(diagnosis)

        # The probe's `alive` set is a runtime liveness snapshot (sub-second,
        # used here for GO gating). The <online> field in network_map.xml is
        # a different concept: nodeconf's startup-discovery flag, persisted
        # so that adopted-but-currently-absent nodes keep their identity
        # records instead of being dropped from the map. The engine must NOT
        # overwrite that with its runtime view. See CLAUDE.md "Node identity"
        # / "<online> field ownership" for the full rationale.

        self._arm_arm_watchdog()

    _ARM_WATCHDOG_S = 120.0

    def _arm_arm_watchdog(self, what: str = "Load") -> None:
        """(Re)start the watchdog timer that surfaces a stalled (re-)arm.

        Fires _ARM_WATCHDOG_S seconds after a load, or after a STOP (869fhjdq5:
        an unattended show that fails to re-arm would otherwise answer every
        /go with a silent 409), if not all required nodes have reported
        armed_ready by then. Logs an error naming the still-pending UUIDs so
        the operator sees what's wedged. `what` names the operation in that
        line: "Load stalled" or "Re-arm after STOP stalled".
        """
        self._cancel_arm_watchdog()
        self._arm_watchdog_what = what
        timer = threading.Timer(self._ARM_WATCHDOG_S, self._on_arm_watchdog_fire)
        timer.daemon = True
        self._arm_watchdog = timer
        timer.start()

    def _cancel_arm_watchdog(self) -> None:
        timer = self._arm_watchdog
        if timer is not None:
            timer.cancel()
            self._arm_watchdog = None

    def _on_arm_watchdog_fire(self) -> None:
        with self._cluster_lock:
            armed = set(self._armed_nodes)
            required = set(self._required_nodes)
        pending = required - armed
        if not pending:
            return
        what = getattr(self, "_arm_watchdog_what", "Load")
        Logger.error(
            f"{what} stalled: nodes still pending armed_ready after "
            f"{self._ARM_WATCHDOG_S:.0f}s: {sorted(pending)}"
        )

    def _stop_flags(self) -> dict:
        """What a STOP makes equal on every node (F6): the flag of each cue
        an enable / disable ActionCue of this script may have written, as
        the cue's next toggle. Only cues of the flag table: a report is
        taken for no other (the top list), so its flag here is never an
        ActionCue's. Call with _standby_lock held. A number is taken only
        once the whole table is made."""
        out = {}
        for cue in self._cues.values():
            if getattr(cue, "action_type", None) not in ("enable", "disable"):
                continue
            target = self._cues.get(str(getattr(cue, "action_target", "") or ""))
            tid = str(getattr(target, "id", ""))
            if tid not in self.cue_enabled_status or tid in out:
                continue
            out[tid] = [self._toggle_n.get(tid, 0) + 1, bool(target.enabled)]
        for tid, (number, _) in out.items():
            self._toggle_n[tid] = number
        return out

    def stop_script(self, value, run_seq=None):
        """
        Handle STOP command - stop timecode, update status and forward to
        nodes.

        ``run_seq``: only for an authored stop_project, the run it was sent
        for; checked in the hold. None for the operator's STOP.
        """
        # 1amfwm7k6dv: one hold ends the run, puts the standby cue back on
        # the first enabled cue of the script (by the controller's flags)
        # and queues the STOP, which names that cue: every node arms from it.
        with self._standby_lock:
            if self.get_status("running") != "yes":
                if run_seq is None:
                    Logger.info("Script not running, nothing to stop.")
                else:
                    Logger.info(f"stop_project of run {run_seq}: the show is stopped")
                return
            if run_seq is not None and run_seq != self._run_seq:
                Logger.info(
                    f"stop_project of run {run_seq} dropped: that run has ended "
                    f"(current {self._run_seq})"
                )
                return

            self._bump_run_seq("stop")
            self.go_offset = None
            self.set_status("running", "no")
            self._close_go()
            self._want_timecode("stop")
            # The nodes re-arm now; watch it as a load is watched (869fhjdq5).
            self._arm_arm_watchdog(what="Re-arm after STOP")
            standby = chain_pass.first_enabled(getattr(self.script, "cuelist", None))
            self._set_standby(standby, "stop")
            extra = {
                "standby": str(standby.id) if standby is not None else "",
                "load": self._load_token,
            }
            # The run has ended above: nothing here may keep the STOP from
            # the nodes (a second STOP would answer "not running").
            try:
                extra["flags"] = self._stop_flags()
            except Exception as e:
                Logger.error(
                    f"STOP: the flags it carries could not be made ({e}); "
                    "it goes out without them, each node keeps its own"
                )
            self._forward_command_to_nodes("/engine/command/stop", value, extra=extra)

        # Outside the hold: the timecode itself (stopping the master waits).
        self._clear_playback_state()

        # Reset all cue statuses to unplayed (0) and broadcast to UI.
        for cid in self.cue_status:
            self.cue_status[cid] = 0
            self._broadcast_cue_status(cid, 0, force=True)

        Logger.info("STOP command processed - timecode stopped; nodes will re-arm")
        return True

    def get_project_status(self, value, context=None):
        """Return the current project load/playback state.

        Three states, deliberately distinct:

        * `running` — a project is loaded AND playing.
        * `loaded`  — a project is loaded and NOT playing. This is the state
          the reply used to collapse into `none`, which made a loaded-but-
          stopped project indistinguishable from no project at all — and left
          this reply contradicting /engine/status/load, which kept naming the
          project all along.
        * `none`    — no project.

        `loaded` says nothing about readiness: the GO gate waits on `armed`,
        published separately on /engine/status/armed. A project whose nodes
        never answer sits in `loaded` for the whole 120 s arm watchdog and
        never becomes GO-able. Do not treat this field as a GO gate.

        `project_uuid` is populated in both `running` and `loaded`, and the
        invariant is one-way: **a status other than `none` always carries a
        non-empty uuid**. That is why `running` with no script — which the
        guards in load_project/unload_project should make unreachable —
        degrades to `none` here rather than to a `running` a client cannot
        act on.

        `project_unix_name` is the same string /engine/status/load broadcasts,
        returned here so a consumer that needs the uuid never has to make that
        broadcast carry one (869dr2k2h).

        The load state is read from two attributes that another thread can be
        mutating mid-load. They are ANDed, so a torn read falls to `none` —
        never to a `loaded` naming a project the engine does not hold.
        """
        running = self.get_status("running") == "yes"
        loaded = self.script is not None and bool(self.get_status("load"))

        if running:
            status = "running"
        elif loaded:
            status = "loaded"
        else:
            status = "none"

        if status == "none" or self.script is None:
            return {"status": "none", "project_uuid": "", "project_unix_name": ""}

        # unix_name is not a CuemsScript field — load_project attaches it by
        # hand — so any script built by another path simply lacks it.
        return {
            "status": status,
            "project_uuid": str(self.script.id),
            "project_unix_name": str(getattr(self.script, "unix_name", "") or ""),
        }

    def get_cluster_status(self, value, context=None) -> dict:
        """Return who is adopted and who answers right now.

        Two different signals, deliberately kept apart (the UI must never merge
        them):

        * `adopted` — from network_map.xml, i.e. what cuems-nodeconf knows.
        * `alive`   — this engine's sub-second ping/pong, the only thing the GO
          gate trusts. `<online>` in the XML is nodeconf's discovery view and
          is NOT this.

        `age_s` is how old the probe behind this answer is, computed here: the
        browser cannot interpret our monotonic clock.

        Read-only — it never loads, unloads, arms or stops anything, so it is
        safe while a show runs. Repeat calls inside CLUSTER_STATUS_CLAMP_S are
        served from cache so a polling panel cannot turn into a ping flood.
        Always returns a populated dict: the dispatch path confirms only on a
        truthy result, and an empty one would leave the editor waiting out its
        25 s timeout.
        """
        now = time.monotonic()
        cached = getattr(self, "_cluster_status_cache", None)
        if cached is not None and (now - cached[0]) < CLUSTER_STATUS_CLAMP_S:
            probed_at, payload = cached
        else:
            alive = self._probe_cluster_liveness()
            adopted = self._adopted_uuids_from_network_map()
            payload = {
                "alive": sorted(alive),
                "adopted": sorted(adopted),
                "controller": self._controller_uuid(),
            }
            probed_at = time.monotonic()
            self._cluster_status_cache = (probed_at, payload)

        # Read the diagnosis fresh, OUTSIDE the clamp. Folding it into the
        # cached payload would serve the pre-transition diagnosis to any poll
        # landing within CLUSTER_STATUS_CLAMP_S of a load, unload or reload —
        # a warning outliving its cause, which is the worst outcome this
        # surface has. The clamp exists to stop ping floods; a lock-guarded
        # dict read is not a ping. Same treatment as age_s.
        with self._cluster_lock:
            diagnosis = dict(self._load_diagnosis) if self._load_diagnosis else {}

        return dict(
            payload,
            age_s=round(time.monotonic() - probed_at, 3),
            missing=diagnosis.get("missing", []),
            unreachable=diagnosis.get("unreachable", []),
        )

    def unload_project(self, value, context=None):
        """Unload the current project. Rejects if playback is running."""
        # One hold forgets the load (no token, no table, no standby cue, GO
        # closed) and queues the unload; the cleanup follows outside it, with
        # the marker _load_run kept until it is over: a load that came in
        # between would finish and then be wiped by this cleanup, the nodes
        # holding the new project and the controller none. Refused while a
        # load or another unload is in progress, as while running: the
        # editor's loads and unloads come one at a time, so only the OSC load
        # path can cross one.
        run = object()
        try:
            with self._standby_lock:
                if self.get_status("running") == "yes":
                    raise RuntimeError(
                        "Cannot unload while running. Stop playback first."
                    )
                if self._load_run is not None:
                    raise RuntimeError(
                        "Cannot unload while a load or an unload is in progress."
                    )
                self._load_run = run
                self._bump_run_seq("unload")
                self._close_go()
                self._forget_flags()
                self._set_standby(None, "unload")
                self._want_timecode("stop")
                # A real unload, not a STOP: a node's STOP re-arms the project
                # it still holds (869fh8kef). The whole cluster must run this
                # engine; an older node has no unload handler and keeps the
                # project armed until the next load.
                self._forward_command_to_nodes("/engine/command/unload", value)
            return self._unload_project_run()
        finally:
            # Also when the hold itself raised after it set the marker: a
            # marker left behind would refuse every load until a restart. A
            # refused unload never set it, and leaves the other's alone.
            with self._standby_lock:
                if self._load_run is run:
                    self._load_run = None

    def _unload_project_run(self):
        """The unload's cleanup, outside _standby_lock; unload_project keeps
        its marker (_load_run) until this returns."""
        self._clear_playback_state()
        self.reset_script()
        self.cue_status = {}
        self.cue_names = {}
        self.set_status("load", "")
        # No project loaded → no required/adopted snapshot. Without this, a
        # late armed_ready from a slow node could flip armed=yes on an
        # unloaded project.
        with self._cluster_lock:
            self._required_nodes.clear()
            self._adopted_nodes.clear()
        self._reset_node_latency()
        self._clear_load_diagnosis()
        self.remove_show_lock_file()
        Logger.info("Project unloaded")
        return True
