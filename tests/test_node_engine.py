# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""Tests for NodeEngine.start() late-bind protocol (T023a)."""

import sys
from unittest.mock import MagicMock, patch

sys.modules.setdefault("cuemsutils.tools.Osc_nodes_hub", MagicMock())


def test_node_engine_start_late_binds_deploy_manager_loop():
    """
    T023a: NodeEngine.start() must bind
    CUE_HANDLER.communications_thread.event_loop
    to self.deploy_manager.loop after set_nng_comms() starts the comms thread.
    """
    sentinel_loop = object()

    from cuemsengine.NodeEngine import NodeEngine

    node = object.__new__(NodeEngine)
    node.nng_hub_address = "tcp://10.0.0.1:9999"
    node.deploy_manager = MagicMock()
    node.deploy_manager.loop = None
    node.mtc_listener = MagicMock()
    node.stop_requested = False
    node.cm = MagicMock()
    node.cm.node_uuid = "test-node-uuid"

    with (
        patch("cuemsengine.NodeEngine.CUE_HANDLER") as mock_cue_handler,
        patch.object(node, "set_oscquery_comms"),
        patch.object(node, "set_players"),
        patch.object(node, "_setup_nng_command_callback"),
        patch("cuemsengine.core.BaseEngine.BaseEngine.start"),
    ):

        mock_cue_handler.communications_thread.event_loop = sentinel_loop
        node.start()

    assert node.deploy_manager.loop is sentinel_loop, (
        "NodeEngine.start() must late-bind"
        "CUE_HANDLER.communications_thread.event_loop "
        "to deploy_manager.loop"
    )


# ---------------------------------------------------------------------------
# arm-on-enable / disarm-on-disable side effects (ClickUp 869e25wzb)
#
# NodeEngine keeps no handle on the ReArm:<id> daemon thread it spawns, so
# these tests synchronize by polling the patched CUE_HANDLER mock (and, where
# useful, joining the thread found via threading.enumerate()).
# ---------------------------------------------------------------------------

import threading
import time
from unittest.mock import MagicMock as _MM


class _FakeCue:
    """Minimal cue double for the enabled side-effects paths."""

    def __init__(
        self, cue_id="cue-1", enabled=True, local=True, playing=False, next_cue=None
    ):
        self.id = cue_id
        self.enabled = enabled
        self._local = local
        self._playing = playing
        self._next = next_cue

    def get_next_cue(self):
        return self._next


def _make_node(script_cue="unset", next_cue_pointer=None):
    from cuemsengine.NodeEngine import NodeEngine

    node = object.__new__(NodeEngine)
    node._project_generation = 1
    node.next_cue_pointer = next_cue_pointer
    if script_cue is None:
        node.script = None
    else:
        node.script = MagicMock()
        node.script.find.return_value = None if script_cue == "unset" else script_cue
    node._notify_cue_enabled = _MM()
    return node


def _flag_outcome(cue, action_type="enable", token="load-1"):
    """The outcome of an enable/disable ActionCue as ActionHandler emits it
    for a cue of the script the node holds (1amfwm7k6dv, F4): the report is
    made in the hold that wrote the flag and rides in ``_flag``."""
    from cuemsengine.cues import chain_pass

    with chain_pass._FLAG_LOCK:
        cue._flag_home = chain_pass.FlagHome(token, {str(cue.id): cue})
        cue.enabled = action_type == "enable"
        report = chain_pass.action_report(cue, cue.enabled)
    return {
        "action_type": action_type,
        "status": "applied",
        "target_id": cue.id,
        "_flag": (cue, report),
    }


def _wait_until(cond, timeout=2.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def _join_rearm(cue_id, timeout=2.0):
    for t in threading.enumerate():
        if t.name == f"ReArm:{cue_id}":
            t.join(timeout)


def _join_prearm(cue_id, timeout=2.0):
    for t in threading.enumerate():
        if t.name == f"PreArm:{cue_id}":
            t.join(timeout)


class TestApplyCueEnabledSideEffects:

    def test_enable_local_unarmed_arms_async(self):
        cue = _FakeCue()
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            node._apply_cue_enabled_side_effects(cue, True)
            assert _wait_until(lambda: ch.arm.called), "async ReArm never armed the cue"
            _join_rearm(cue.id)
            ch.arm.assert_called_once_with(
                cue, init=True, epoch=ch.arm_epoch.return_value
            )

    def test_enable_non_local_does_not_arm(self):
        cue = _FakeCue(local=False)
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            node._apply_cue_enabled_side_effects(cue, True)
            _join_rearm(cue.id)
            ch.arm.assert_not_called()

    def test_enable_already_armed_does_not_rearm(self):
        cue = _FakeCue()
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            node._apply_cue_enabled_side_effects(cue, True)
            _join_rearm(cue.id)
            ch.arm.assert_not_called()

    def test_disable_idle_armed_disarms(self):
        cue = _FakeCue(playing=False)
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            # An idle cue is in no pass, so there is nothing to retake: the
            # real retake() returns None here, and a MagicMock's truthy
            # default would wrongly suppress the disarm-if-idle.
            ch.retake.return_value = None
            node._apply_cue_enabled_side_effects(cue, False)
            ch.disarm.assert_called_once_with(cue, reason="disabled", flagged=cue)

    def test_disable_playing_does_not_disarm(self):
        cue = _FakeCue(playing=True)
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            node._apply_cue_enabled_side_effects(cue, False)
            ch.disarm.assert_not_called()

    def test_toggle_after_playback_finished_disarms(self):
        # Regression for the _go_generation false-positive: a cue that played
        # once and was re-armed while idle has _playing=False (cleared by
        # disarm()/stop_all_cues()) and MUST be disarmable on disable.
        cue = _FakeCue(playing=False)
        cue._go_generation = (
            3  # played before — the old heuristic read this as "playing"
        )
        cue.loaded = True
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            # An idle cue is in no pass, so there is nothing to retake: the
            # real retake() returns None here, and a MagicMock's truthy
            # default would wrongly suppress the disarm-if-idle.
            ch.retake.return_value = None
            node._apply_cue_enabled_side_effects(cue, False)
            ch.disarm.assert_called_once_with(cue, reason="disabled", flagged=cue)

    def test_disable_does_not_move_the_pointer(self):
        """D30 (S18): a toggle does not move the next-cue pointer. A cue
        disabled while it is the standby stays the standby; a GO there passes
        it silent with its waits and its post_go."""
        follow = _FakeCue(cue_id="cue-2")
        cue = _FakeCue(next_cue=follow)
        node = _make_node(next_cue_pointer=cue)
        node.mtc_listener = _MM()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch.retake.return_value = None
            node._apply_cue_enabled_side_effects(cue, False)
        assert node.next_cue_pointer is cue
        # and the node sends no ``nextcue`` status (the controller owns it)
        assert not [
            c for c in ch.communications_thread.mock_calls if "nextcue" in str(c)
        ]

    def test_disable_of_a_cue_a_pass_holds_retakes_it_and_does_not_disarm(self):
        """§3: retake is all a toggle does to a running pass; the cue it took
        a silent thread for is not disarmed: an enable before its commit must
        find it armed."""
        cue = _FakeCue(playing=False)
        node = _make_node()
        node.mtc_listener = _MM()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            ch.retake.return_value = _MM()  # the silent thread that replaced it
            node._apply_cue_enabled_side_effects(cue, False)
            ch.retake.assert_called_once_with(cue, node.mtc_listener)
            ch.disarm.assert_not_called()

    def test_enable_retakes_at_the_enable_not_at_the_end_of_the_arm(self):
        """D33 (S99): a cue enabled during its pass is retaken at the enable;
        the thread the retake starts waits for the arm in flight and plays
        late if the arm ends after its start (never silent for a slow arm).
        Before, the rejoin ran at the end of the arm and missed the slot."""
        cue = _FakeCue(enabled=True)
        node = _make_node()
        node.mtc_listener = _MM()
        release = threading.Event()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch.arm.side_effect = lambda *a, **k: release.wait(2.0)
            node._apply_cue_enabled_side_effects(cue, True)
            # the arm is still running: the retake has happened already
            ch.retake.assert_called_once_with(cue, node.mtc_listener)
            release.set()
            assert _wait_until(lambda: ch.arm.called)
            _join_rearm(cue.id)
            ch.retake.assert_called_once()  # not again at the end of the arm

    def test_cuelist_target_reacts_on_first_enabled_child(self):
        from cuemsutils.cues import CueList

        child_disabled = _FakeCue(cue_id="child-0", enabled=False)
        child_enabled = _FakeCue(cue_id="child-1", enabled=True)
        cl = CueList.__new__(CueList)
        cl.contents = [child_disabled, child_enabled]
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            node._apply_cue_enabled_side_effects(cl, True)
            assert _wait_until(lambda: ch.arm.called), "CueList child never armed"
            _join_rearm(child_enabled.id)
            ch.arm.assert_called_once_with(
                child_enabled, init=True, epoch=ch.arm_epoch.return_value
            )


class TestArmWithEnabledGuard:

    def test_disabled_during_arm_disarms(self):
        cue = _FakeCue()
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:

            def slow_arm(c, init=False, epoch=None):
                c.enabled = False  # disable lands while media is loading

            ch.arm.side_effect = slow_arm
            ch.find_armed_cue.return_value = True
            node._arm_with_enabled_guard(cue, project_gen=1)
            ch.disarm.assert_called_once_with(cue, reason="disabled", flagged=cue)

    def test_generation_change_mid_arm_disarms_nothing(self):
        """Replaces test_generation_change_mid_arm_disarms (869f9wqpn). A
        STOP/reload during the arm is arm()'s business now: it abandons the
        arm before publishing it. Disarming here, after the fact, could hit
        a cue the next run was already playing -- or, after a reload of the
        same project, the NEW object's player (Cue equality is by id)."""
        cue = _FakeCue()
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:

            def gen_bump_arm(c, init=False, epoch=None):
                node._project_generation = 2  # STOP/reload during the arm

            ch.arm.side_effect = gen_bump_arm
            ch.find_armed_cue.return_value = True
            node._arm_with_enabled_guard(cue, project_gen=1)
            ch.disarm.assert_not_called()
            # D33: the retake happens at the enable, never at the end of an arm
            ch.retake.assert_not_called()

    def test_the_arm_carries_the_epoch_its_spawner_captured(self):
        cue = _FakeCue()
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            node._arm_with_enabled_guard(cue, project_gen=1, arm_epoch=7)
            ch.arm.assert_called_once_with(cue, init=True, epoch=7)

    def _spawned_with(self, trigger):
        """Run `trigger(node, cue, ch)` and return the args the ReArm thread
        was started with."""
        cue = _FakeCue(cue_id="cue-1")
        node = _make_node(script_cue=cue)
        node._arm_with_enabled_guard = _MM()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch.arm_epoch.return_value = 5
            trigger(node, cue, ch)
            assert _wait_until(lambda: node._arm_with_enabled_guard.called)
            ch.arm_epoch.return_value = 6  # a STOP after the spawn
        return cue, node._arm_with_enabled_guard.call_args.args

    def test_a_ui_enable_captures_the_epoch_when_it_spawns_the_rearm(self):
        cue, args = self._spawned_with(
            lambda node, cue, ch: node._handle_cue_enabled("cue-1 1")
        )
        assert args == (cue, 1, 5)

    def test_an_enable_action_captures_the_epoch_on_the_action_thread_too(self):
        """_apply_cue_enabled_side_effects is also reached from an ActionCue's
        own thread (_action_result_sink), not only from the command thread."""

        def from_the_action_sink(node, cue, ch):
            with patch("cuemsengine.cues.ActionHandler.ACTION_HANDLER"):
                node._action_result_sink(_flag_outcome(cue))

        cue, args = self._spawned_with(from_the_action_sink)
        assert args == (cue, 1, 5)

    def test_generation_change_before_arm_aborts(self):
        cue = _FakeCue()
        node = _make_node()
        node._project_generation = 2
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            node._arm_with_enabled_guard(cue, project_gen=1)
            ch.arm.assert_not_called()

    def test_arm_raises_is_logged_not_propagated(self):
        cue = _FakeCue()
        node = _make_node()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.arm.side_effect = RuntimeError("media missing")
            node._arm_with_enabled_guard(cue, project_gen=1)  # must not raise
            ch.disarm.assert_not_called()


class TestActionResultSinkEnableDisable:

    def _sink(self, node, outcome):
        with patch("cuemsengine.cues.ActionHandler.ACTION_HANDLER") as ah:
            node._action_result_sink(outcome)
        return ah

    def test_enable_applied_notifies_and_arms(self):
        cue = _FakeCue()
        node = _make_node(script_cue=cue)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            self._sink(node, _flag_outcome(cue))
            node._notify_cue_enabled.assert_called_once_with(
                cue.id,
                True,
                report={"enabled": True, "load": "load-1", "after": 0, "c": 1},
            )
            assert _wait_until(lambda: ch.arm.called)
            _join_rearm(cue.id)
            ch.arm.assert_called_once_with(
                cue, init=True, epoch=ch.arm_epoch.return_value
            )

    def test_applied_no_change_is_a_no_op(self):
        cue = _FakeCue()
        node = _make_node(script_cue=cue)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            self._sink(
                node,
                {
                    "action_type": "enable",
                    "status": "applied_no_change",
                    "target_id": cue.id,
                },
            )
            node._notify_cue_enabled.assert_not_called()
            _join_rearm(cue.id)
            ch.arm.assert_not_called()

    # F4 (1amfwm7k6dv): a node reports a flag only for a cue of the script
    # it holds. An outcome with no ``_flag`` is one whose target was not such
    # a cue when the handler wrote: nothing is reported, armed or disarmed.

    def test_script_none_reports_nothing(self):
        node = _make_node(script_cue=None)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            self._sink(
                node,
                {"action_type": "enable", "status": "applied", "target_id": "cue-x"},
            )
            node._notify_cue_enabled.assert_not_called()
            ch.arm.assert_not_called()

    def test_cue_not_found_reports_nothing(self):
        node = _make_node()  # script.find -> None
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            self._sink(
                node,
                {"action_type": "disable", "status": "applied", "target_id": "cue-x"},
            )
            node._notify_cue_enabled.assert_not_called()
            ch.disarm.assert_not_called()

    def test_a_script_let_go_since_the_write_is_reported_and_nothing_armed(self):
        """The report was made while the script was held, so it goes out; the
        teardown that began since takes everything, so nothing is armed."""
        from cuemsengine.cues import chain_pass

        cue = _FakeCue()
        node = _make_node(script_cue=cue)
        node._apply_cue_enabled_side_effects = _MM()
        outcome = _flag_outcome(cue)
        with chain_pass._FLAG_LOCK:
            cue._flag_home.held = False
        with patch("cuemsengine.NodeEngine.CUE_HANDLER"):
            self._sink(node, outcome)
        node._notify_cue_enabled.assert_called_once()
        node._apply_cue_enabled_side_effects.assert_not_called()

    def test_side_effect_failure_does_not_starve_notify(self):
        cue = _FakeCue()
        node = _make_node(script_cue=cue)
        node._apply_cue_enabled_side_effects = _MM(side_effect=RuntimeError("boom"))
        # Must not raise (a raise would be swallowed by _emit_outcome and
        # previously starved the notify)
        outcome = _flag_outcome(cue)
        self._sink(node, outcome)
        node._notify_cue_enabled.assert_called_once_with(
            cue.id, True, report=outcome["_flag"][1]
        )


class TestHandleCueEnabledDelegates:

    def test_the_hook_sets_the_flag_and_the_command_thread_does_not(self):
        """D31 (d), §3: the receive hook applies the toggle in bus order
        (chain_pass.ui_toggle); the command thread no longer writes the flag.
        It runs the side effects and the STATUS for the flag AS IT IS by then
        (a later toggle may have landed in the hook meanwhile)."""
        cue = _FakeCue(enabled=True)
        node = _make_node(script_cue=cue)
        node._follow_relay = None
        node._ui_seq = 0
        node.mtc_listener = _MM()
        node.mtc_listener.main_tc.milliseconds_exact = 1000.0
        node.mtc_listener.interpolated_ms.return_value = 1000.0
        node._apply_cue_enabled_side_effects = _MM()

        assert (
            node._on_command_received("cue_enabled", f"{cue.id} 0", sent_ms=995.0)
            is not True
        )  # the command thread still runs
        assert cue.enabled is False  # set in the hook, at once

        cue.enabled = True  # a later toggle, already applied by its hook
        node._handle_cue_enabled(f"{cue.id} 0")  # the first one's command thread
        assert cue.enabled is True  # not written back by the command thread
        node._apply_cue_enabled_side_effects.assert_called_once_with(cue, True)
        node._notify_cue_enabled.assert_called_once_with(cue.id, True)


# ---------------------------------------------------------------------------
# GO anchor -- the controller's own MTC instant, not each node's live read
# (Badajoz 2026-09-25: setnextcue's synchronous _arm_ahead held
# _command_lock for ~500ms; by the time go_script ran, this node's own MTC
# read ~520ms later than the other two boxes', anchoring its whole
# Auto-continue chain late. MTC-following cannot correct a wrong anchor.)
# ---------------------------------------------------------------------------


class TestResolveGoAnchor:
    """_resolve_go_anchor prefers the controller's GO instant over this
    node's own live MTC read, with a bounded, explained fallback."""

    # 869feynrj §4.5c-d, D11: the plausibility check runs against
    # anchor - lead_ms (go_lead.GO_LEAD_FLOOR_MS when the controller sends
    # none), and the local fallback is the node's MTC + the lead, ceiled to
    # the frame.
    def _node(self, local_ms):
        from cuemsengine.NodeEngine import NodeEngine

        node = object.__new__(NodeEngine)
        node.mtc_listener = _MM()
        node.mtc_listener.main_tc.milliseconds_exact = local_ms
        node.mtc_listener.interpolated_ms.return_value = local_ms
        return node

    @staticmethod
    def _led(local_ms, lead_ms=None):
        from cuemsengine.cues.go_lead import GO_LEAD_FLOOR_MS, ceil_frame

        return ceil_frame(local_ms + (GO_LEAD_FLOOR_MS if lead_ms is None else lead_ms))

    def test_uses_controller_instant_within_tolerance(self):
        node = self._node(local_ms=79760.0)
        assert node._resolve_go_anchor({"go_mtc_ms": 79240.0}) == 79240.0

    def test_accepts_controller_instant_slightly_ahead(self):
        # go_script on the controller runs microseconds before this node
        # reads its own MTC to compute lag -- allow a small future slack.
        node = self._node(local_ms=1000.0)
        assert node._resolve_go_anchor({"go_mtc_ms": 1150.0}) == 1150.0

    def test_falls_back_to_local_when_value_is_none(self):
        node = self._node(local_ms=79760.0)
        assert node._resolve_go_anchor(None) == self._led(79760.0)

    def test_falls_back_to_local_when_value_is_a_bare_string(self):
        # the editor's go_script path still sends an arbitrary string
        node = self._node(local_ms=79760.0)
        assert node._resolve_go_anchor("complex_test") == self._led(79760.0)

    def test_falls_back_to_local_when_dict_lacks_the_key(self):
        node = self._node(local_ms=79760.0)
        assert node._resolve_go_anchor({}) == self._led(79760.0)

    def test_falls_back_to_local_when_controller_instant_is_far_in_the_future(self):
        from cuemsengine.cues.go_lead import GO_LEAD_FLOOR_MS
        from cuemsengine.NodeEngine import NodeEngine

        node = self._node(local_ms=1000.0)
        # 201ms ahead of local once the lead (the floor: no lead_ms) is taken
        # off -- past the 200ms future-slack tolerance, so this reads as a
        # stale or misrouted message, not a fast controller
        tol = NodeEngine._GO_ANCHOR_FUTURE_TOL_MS
        assert node._resolve_go_anchor(
            {"go_mtc_ms": 1000.0 + GO_LEAD_FLOOR_MS + tol - 1.0}
        ) != self._led(1000.0)
        assert node._resolve_go_anchor(
            {"go_mtc_ms": 1000.0 + GO_LEAD_FLOOR_MS + tol + 1.0}
        ) == self._led(1000.0)

    def test_falls_back_to_local_when_lag_looks_like_a_24h_wrap_asymmetry(self):
        # the controller resets its 24h wrap accumulator on load AND stop;
        # a node resets it only on load -- an implausibly stale controller
        # value must not be trusted over the node's own MTC.
        node = self._node(local_ms=90_000_000.0)
        assert node._resolve_go_anchor({"go_mtc_ms": 0.0}) == self._led(90_000_000.0)


class TestGoScriptUsesResolvedAnchor:
    """go_script must seed the chain from _resolve_go_anchor's result, not a
    raw live MTC read. The anchor-selection logic itself is covered by
    TestResolveGoAnchor above; this only pins the wiring."""

    def _node_ready_to_go(self):
        node = _make_node()
        node.with_mtc = True
        node.mtc_listener = _MM()
        node.ongoing_cue = None
        cue = _FakeCue(cue_id="cue-1", enabled=True, local=True)
        node.next_cue_pointer = cue
        node.set_status = _MM()
        return node, cue

    def test_anchors_from_resolve_go_anchor_result(self):
        node, cue = self._node_ready_to_go()
        with (
            patch("cuemsengine.NodeEngine.CUE_HANDLER") as mock_ch,
            patch.object(
                node, "_resolve_go_anchor", return_value=79240.0
            ) as mock_resolve,
        ):
            mock_ch.find_armed_cue.return_value = True
            mock_ch.go.return_value = _MM()
            node.go_script({"go_mtc_ms": 79240.0})

        mock_resolve.assert_called_once_with({"go_mtc_ms": 79240.0})
        mock_ch.go.assert_called_once()
        call_args = mock_ch.go.call_args.args
        assert call_args[0] is cue
        assert call_args[2] == 79240.0  # GO_mtc + Σ(0, chain breaks at cue itself)
        assert node.go_offset == 79240.0


# ---------------------------------------------------------------------------
# setnextcue's lookahead moves off _command_lock (Badajoz 2026-09-25,
# 869f79ecc). The incident's ~500ms delay lived entirely in _arm_ahead's
# walk from the selected cue, not in arming the selected cue itself -- that
# stays synchronous (a GO right after setnextcue needs it immediately).
# ---------------------------------------------------------------------------


class TestSetNextCuePreArm:

    def _node(self, cue):
        node = _make_node(script_cue=cue)
        node._project_generation = 1
        node._selection_epoch = 0
        return node

    def test_arms_selected_cue_synchronously_before_returning(self):
        cue = _FakeCue(cue_id="cue-1")
        node = self._node(cue)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = []
            node.set_next_cue("cue-1")
            ch.arm.assert_called_once_with(cue, init=True)
        _join_prearm(cue.id)

    def test_lookahead_runs_off_the_calling_thread(self):
        cue = _FakeCue(cue_id="cue-1")
        node = self._node(cue)
        release = threading.Event()
        entered = threading.Event()

        def blocking_arm_ahead(*args, **kwargs):
            entered.set()
            release.wait(timeout=2.0)
            return []

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.side_effect = blocking_arm_ahead
            t0 = time.time()
            node.set_next_cue("cue-1")
            elapsed = time.time() - t0
        assert elapsed < 0.2, "set_next_cue must not block on _arm_ahead"
        assert _wait_until(entered.is_set), "PreArm thread never started"
        release.set()
        _join_prearm(cue.id)

    def test_prearm_passes_should_continue_and_arms_audio_too(self):
        """869f79ecc, decided 2026-09-26 on measured data: audio is NOT
        excluded from the PreArm walk any more. JACK port waits measured
        0-0.6 s per audioplayer (Badajoz, taller, test2 node01) and at most
        one extra concurrent arm results from PreArm, far from arm()'s 5 s
        waiter timeout; excluding it cost ~320 ms of late audio on every
        run where audio follows local cues."""
        cue = _FakeCue(cue_id="cue-1")
        node = self._node(cue)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = []
            node.set_next_cue("cue-1")
            _join_prearm(cue.id)

        assert ch._arm_ahead.called
        call = ch._arm_ahead.call_args
        assert call.args[0] is cue
        assert callable(call.kwargs["should_continue"])
        assert not call.kwargs.get("skip_arming_types"), "audio must not be excluded"

    def test_repeated_selection_bumps_selection_epoch(self):
        cue_a = _FakeCue(cue_id="cue-a")
        cue_b = _FakeCue(cue_id="cue-b")
        node = _make_node()
        node.script.find.side_effect = [cue_a, cue_b]
        node._project_generation = 1
        node._selection_epoch = 0
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True  # already armed -- skip sync arm
            ch._arm_ahead.return_value = []
            node.set_next_cue("cue-a")
            assert node._selection_epoch == 1
            node.set_next_cue("cue-b")
            assert node._selection_epoch == 2
        _join_prearm(cue_a.id)
        _join_prearm(cue_b.id)

    def test_should_continue_reflects_the_epoch_at_spawn_time(self):
        """869f79ecc blocker #3: a stale PreArm thread's should_continue
        must go False as soon as a LATER selection lands, even though it
        captured its own epoch before that happened."""
        cue = _FakeCue(cue_id="cue-1")
        node = self._node(cue)
        captured = {}

        def capture_and_return(
            target, should_continue=None, skip_arming_types=(), arm_epoch=None
        ):
            captured["should_continue"] = should_continue
            return []

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.side_effect = capture_and_return
            node.set_next_cue("cue-1")
            _join_prearm(cue.id)

        assert captured["should_continue"]() is True
        node._selection_epoch += 1  # a later selection landed
        assert captured["should_continue"]() is False

    def test_project_generation_bump_also_stops_the_walk(self):
        cue = _FakeCue(cue_id="cue-1")
        node = self._node(cue)
        captured = {}

        def capture_and_return(
            target, should_continue=None, skip_arming_types=(), arm_epoch=None
        ):
            captured["should_continue"] = should_continue
            return []

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.side_effect = capture_and_return
            node.set_next_cue("cue-1")
            _join_prearm(cue.id)

        assert captured["should_continue"]() is True
        node._project_generation += 1  # a STOP/load bumped it
        assert captured["should_continue"]() is False

    def test_never_disarms_when_the_project_changed_underneath(self):
        """Replaces test_disarms_newly_armed_cues_when_project_changed_
        underneath (869f79ecc). Whatever the walk published before the load
        is in the armed list, and the load's own disarm_all removes it;
        whatever it was still arming is abandoned inside arm(). A disarm from
        this thread, after the load, would act on stale objects that compare
        EQUAL to the new project's (Cue equality is by id) and kill the new
        project's players."""
        cue = _FakeCue(cue_id="cue-1")
        node = self._node(cue)
        armed_by_walk = _FakeCue(cue_id="armed-by-walk")

        def swap_script_and_return(
            target, should_continue=None, skip_arming_types=(), arm_epoch=None
        ):
            node.script = MagicMock()  # a different project loaded meanwhile
            node._project_generation += 1
            return [armed_by_walk]

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.side_effect = swap_script_and_return
            node.set_next_cue("cue-1")
            _join_prearm(cue.id)
            ch.disarm.assert_not_called()

    def test_the_lookahead_carries_the_epoch_captured_by_set_next_cue(self):
        cue = _FakeCue(cue_id="cue-1")
        node = self._node(cue)
        release = threading.Event()

        def wait_then_return(*args, **kwargs):
            release.wait(timeout=2.0)
            return []

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            ch.arm_epoch.return_value = 11
            ch._arm_ahead.side_effect = wait_then_return
            node.set_next_cue("cue-1")  # on the command thread: epoch 11
            ch.arm_epoch.return_value = 12  # a STOP lands before the walk runs
            release.set()
            _join_prearm(cue.id)

        assert ch._arm_ahead.call_args.kwargs["arm_epoch"] == 11

    def test_does_not_disarm_anything_when_same_script(self):
        cue = _FakeCue(cue_id="cue-1")
        node = self._node(cue)
        armed_by_walk = _FakeCue(cue_id="armed-by-walk")

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = [armed_by_walk]
            node.set_next_cue("cue-1")
            _join_prearm(cue.id)
            ch.disarm.assert_not_called()


# ---------------------------------------------------------------------------
# A node pre-arms its next local segment when a GO advances its pointer with
# nothing local to play (Medina sala1, 2026-09-30). Shape: ctrl go -> ctrl
# PAUSE -> node go -> node pause. The load-time walk stops at the ctrl pause,
# so the node armed nothing; GO 1 only advanced the pointer; GO 2 found the
# node's first cue unarmed and fired it late (240 ms at sala1, 120 ms on
# test2 with the full 869f79ecc build). Fix: on that advance, arm what the
# NEXT GO will dispatch on this node -- the same go-chain walk go_script uses
# -- on a PreArm background thread (target + lookahead), off _command_lock.
# ---------------------------------------------------------------------------


class _ChainCue(_FakeCue):
    """_FakeCue plus the chain fields go_script / the pre-arm walk read."""

    def __init__(self, cue_id, local, post_go, enabled=True):
        from cuemsutils.tools.CTimecode import CTimecode

        super().__init__(cue_id=cue_id, enabled=enabled, local=local)
        self.post_go = post_go
        self._target_object = None
        # the layout of a pass reads every cue's waits (1amfwm7jnqf §1)
        self.prewait = CTimecode(start_seconds=0)
        self.postwait = CTimecode(start_seconds=0)


def _chain(*cues):
    """Link cues in order: _target_object = next sibling, and get_next_cue()
    = the cue after the chain's hand-off (first cue after a non-'go' one),
    which is what Cue.get_next_cue returns for a flat list."""
    for a, b in zip(cues, cues[1:]):
        a._target_object = b
        a.target = b.id  # as a loaded script has it (1amfwm7k6dv)
    for i, c in enumerate(cues):
        nxt = None
        j = i
        while j < len(cues):
            if cues[j].post_go != "go":
                nxt = cues[j + 1] if j + 1 < len(cues) else None
                break
            j += 1
        c._next = nxt
    return cues


def _go_node(pointer, ongoing=None):
    node = _make_node()
    node.with_mtc = True
    node.mtc_listener = _MM()
    node.ongoing_cue = ongoing
    node.next_cue_pointer = pointer
    node.set_status = _MM()
    node._selection_epoch = 0
    node._resolve_go_anchor = _MM(return_value=1000.0)
    return node


class TestFirstLocalEnabledInGoChain:

    def test_returns_start_when_it_is_local_and_enabled(self):
        (n1,) = _chain(_ChainCue("n1", True, "pause"))
        from cuemsengine.core.BaseEngine import BaseEngine

        assert BaseEngine._first_local_enabled_in_go_chain(n1) is n1

    def test_walks_other_nodes_go_cues_to_the_local_one(self):
        c1, n1 = _chain(_ChainCue("c1", False, "go"), _ChainCue("n1", True, "pause"))
        from cuemsengine.core.BaseEngine import BaseEngine

        assert BaseEngine._first_local_enabled_in_go_chain(c1) is n1

    def test_stops_at_another_nodes_hand_off(self):
        c1, c2, n1 = _chain(
            _ChainCue("c1", False, "go"),
            _ChainCue("c2", False, "pause"),
            _ChainCue("n1", True, "go"),
        )
        from cuemsengine.core.BaseEngine import BaseEngine

        assert BaseEngine._first_local_enabled_in_go_chain(c1) is None

    def test_skips_a_local_disabled_cue_in_the_chain(self):
        """The load walk used to stop at a local-but-DISABLED cue (non-None,
        so no fallback) and arm() then refused it: nothing pre-armed. Same
        predicate as go_script now: _local AND enabled."""
        d1, n1 = _chain(
            _ChainCue("d1", True, "go", enabled=False), _ChainCue("n1", True, "pause")
        )
        from cuemsengine.core.BaseEngine import BaseEngine

        assert BaseEngine._first_local_enabled_in_go_chain(d1) is n1

    def test_none_start_is_none(self):
        from cuemsengine.core.BaseEngine import BaseEngine

        assert BaseEngine._first_local_enabled_in_go_chain(None) is None


class TestAdvanceWithNoLocalCuePreArms:

    def test_sala1_shape_first_go_arms_the_nodes_first_segment(self):
        c1, c2, n1, n2 = _chain(
            _ChainCue("c1", False, "go"),
            _ChainCue("c2", False, "pause"),
            _ChainCue("n1", True, "go"),
            _ChainCue("n2", True, "pause"),
        )
        node = _go_node(pointer=c1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = []
            node.go_script({"go_mtc_ms": 1000.0})
            _join_prearm(n1.id)

        assert node.next_cue_pointer is n1
        ch.go.assert_not_called()
        ch.arm.assert_called_once()
        assert ch.arm.call_args.args == (n1,)
        assert ch.arm.call_args.kwargs["init"] is True
        assert ch._arm_ahead.call_args.args[0] is n1
        assert callable(ch._arm_ahead.call_args.kwargs["should_continue"])

    def test_later_segment_behind_another_nodes_pause(self):
        """After the node already played (ongoing_cue set), a GO whose chain
        is all other-node cues still arms the node's NEXT segment."""
        played, c3, n3 = _chain(
            _ChainCue("played", True, "pause"),
            _ChainCue("c3", False, "pause"),
            _ChainCue("n3", True, "pause"),
        )
        node = _go_node(pointer=c3, ongoing=played)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = []
            node.go_script({"go_mtc_ms": 1000.0})
            _join_prearm(n3.id)

        assert node.next_cue_pointer is n3
        ch.arm.assert_called_once()
        assert ch.arm.call_args.args == (n3,)
        assert ch.arm.call_args.kwargs["init"] is True

    def test_nothing_armed_when_the_next_go_is_another_nodes_too(self):
        c1, c2, c3, n1 = _chain(
            _ChainCue("c1", False, "pause"),
            _ChainCue("c2", False, "pause"),
            _ChainCue("c3", False, "go"),
            _ChainCue("n1", True, "pause"),
        )
        node = _go_node(pointer=c1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            node.go_script({"go_mtc_ms": 1000.0})

        # Pointer is c2 (another node's hand-off): nothing for us next GO,
        # so nothing is armed yet -- no whole-show preload.
        assert node.next_cue_pointer is c2
        ch.arm.assert_not_called()
        ch._arm_ahead.assert_not_called()

    def test_already_armed_target_is_not_re_armed_but_lookahead_runs(self):
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            ch._arm_ahead.return_value = []
            node.go_script({"go_mtc_ms": 1000.0})
            _join_prearm(n1.id)

        ch.arm.assert_not_called()
        assert ch._arm_ahead.call_args.args[0] is n1

    def test_advance_prearm_is_abandoned_by_a_stop_or_new_selection(self):
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)
        captured = {}

        def capture(target, should_continue=None, skip_arming_types=(), arm_epoch=None):
            captured["should_continue"] = should_continue
            return []

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.side_effect = capture
            node.go_script({"go_mtc_ms": 1000.0})
            _join_prearm(n1.id)

        assert captured["should_continue"]() is True
        node._project_generation += 1  # STOP / load
        assert captured["should_continue"]() is False


class TestAdvancePreArmRunsOffTheCommandLock:
    """The advance pre-arm must not arm inside run_command's _command_lock:
    an operator STOP (or the next GO) arriving while an audio cue spawns and
    waits for its JACK ports would wait for the whole arm -- the same
    arm-inside-the-lock shape 869f79ecc removed from set_next_cue's
    lookahead. A GO that lands mid-arm is still safe: arm() makes it wait on
    the in-progress arm instead of arming twice.

    And the PreArm thread never disarms anything (869f9wqpn): what it arms
    belongs to the STOP/load epoch captured when it was spawned, and arm()
    itself refuses or abandons an arm whose epoch has moved."""

    def test_target_is_armed_on_the_prearm_thread_not_the_callers(self):
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)
        node._command_lock = threading.Lock()
        node.commands_dict = {"go": node.go_script}
        arming_threads = []

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = []
            ch.arm.side_effect = lambda *a, **k: arming_threads.append(
                threading.current_thread().name
            )
            node.run_command("go", {"go_mtc_ms": 1000.0})
            _join_prearm(n1.id)

        assert arming_threads == [f"PreArm:{n1.id}"]

    def test_a_stop_before_the_thread_runs_skips_the_arm(self):
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)
        node._project_generation = 7
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = []
            node._prearm_segment(n1, 6, node._selection_epoch, ch.arm_epoch())

        ch.arm.assert_not_called()

    def test_the_epoch_is_captured_on_the_command_thread(self):
        """Not by the PreArm thread when it gets to run: a STOP in between
        would hand it the NEW epoch and its arm would look current."""
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)
        node._prearm_segment = _MM()
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.arm_epoch.return_value = 3
            node.go_script({"go_mtc_ms": 1000.0})
            assert _wait_until(lambda: node._prearm_segment.called)
            ch.arm_epoch.return_value = 4

        assert node._prearm_segment.call_args.args == (n1, 1, 1, 3)

    def test_the_target_arm_carries_the_walk_guards_and_the_epoch(self):
        """arm()'s own post_go / action-target recursion must honour the
        same abort guards and belong to the same epoch."""
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)
        walks = []
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = []
            ch.arm_epoch.return_value = 9
            ch.arm.side_effect = lambda cue, init=False, walk=None: walks.append(walk)
            node._prearm_segment(n1, node._project_generation, node._selection_epoch, 9)

        (walk,) = walks
        assert walk.epoch == 9
        assert walk.should_continue() is True
        node._project_generation += 1
        assert walk.should_continue() is False
        assert ch._arm_ahead.call_args.kwargs["arm_epoch"] == 9

    def test_a_project_change_during_the_arm_disarms_nothing(self):
        """Replaces build 2's test_a_project_change_during_the_arm_undoes_it."""
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)

        def arm_while_a_new_project_loads(cue, init=False, walk=None):
            node.script = _MM()
            node._project_generation += 1
            ch.arm_epoch.return_value = 2
            return False  # arm() abandoned it

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch.arm_epoch.return_value = 1
            ch.arm.side_effect = arm_while_a_new_project_loads
            node._prearm_segment(n1, node._project_generation, node._selection_epoch, 1)

        ch.disarm.assert_not_called()
        ch._arm_ahead.assert_not_called()

    def test_a_stop_during_the_target_arm_disarms_nothing_and_skips_the_lookahead(
        self,
    ):
        """Replaces build 3's test_a_stop_during_the_target_arm_undoes_
        everything_it_armed. That undo ran AFTER arm() had published the cue:
        the restarted run's GO could already be playing it (STOP -> GO -> GO
        inside one in-flight arm), and the undo cut it."""
        c1, n1, n2 = _chain(
            _ChainCue("c1", False, "pause"),
            _ChainCue("n1", True, "go"),
            _ChainCue("n2", True, "pause"),
        )
        node = _go_node(pointer=c1)

        def arm_across_a_stop(cue, init=False, walk=None):
            ch.arm_epoch.return_value = 2  # stop_all_cues()
            node._project_generation += 1  # ...then ready_script
            return False

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch.arm_epoch.return_value = 1
            ch.arm.side_effect = arm_across_a_stop
            node._prearm_segment(n1, node._project_generation, node._selection_epoch, 1)

        ch.disarm.assert_not_called()
        ch._arm_ahead.assert_not_called()

    def test_the_lookahead_is_skipped_once_the_stop_has_begun(self):
        """stop_all_cues() moves the epoch before ready_script bumps the
        project generation; the walk must not start in that gap."""
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True  # target already armed
            ch.arm_epoch.return_value = 2  # the STOP began; generation unchanged
            node._prearm_segment(n1, node._project_generation, node._selection_epoch, 1)

        ch._arm_ahead.assert_not_called()

    def test_the_lookahead_disarms_nothing_after_a_stop(self):
        """Replaces build 3's test_the_lookahead_undoes_its_walk_after_a_
        stop_too."""
        (n1,) = _chain(_ChainCue("n1", True, "pause"))
        node = _go_node(pointer=None)
        extra = _ChainCue("x", True, "pause")

        def walk_across_a_stop(
            cue, should_continue=None, skip_arming_types=(), arm_epoch=None
        ):
            node._project_generation += 1
            return [extra]

        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch._arm_ahead.side_effect = walk_across_a_stop
            node._prearm_lookahead(
                n1, node._project_generation, node._selection_epoch, ch.arm_epoch()
            )

        ch.disarm.assert_not_called()


class TestGoDispatchesACueStillArming:
    """D32 (S98, S100; Design §4): a GO whose cue is enabled but not armed yet
    dispatches at once. _go_script no longer arms before go() (and
    _skip_unarmed_cue is gone): the cue's own thread arms it or waits for the
    arm in flight, and plays late; a failed arm silences that cue on this
    node only. The pointer moves as on any GO; the command lock is not held
    for an arm. (Replaces TestGoThatCannotArmItsCueSkipsIt and
    TestReArmDoesNotRejoinAnUnarmedCue: no skip, no rejoin.)"""

    def _go(self, node, ch, in_flight):
        ch.find_armed_cue.return_value = False
        ch._arm_ahead.return_value = []
        ch.describe_arm_in_flight.return_value = in_flight
        ch.go.return_value = _MM()
        node.go_script({"go_mtc_ms": 1000.0})

    def test_a_cue_still_arming_is_dispatched_at_once(self):
        n1, n2 = _chain(_ChainCue("n1", True, "pause"), _ChainCue("n2", True, "pause"))
        node = _go_node(pointer=n1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            self._go(node, ch, "held by PreArm:n1 for 0.3s")
            ch.arm.assert_not_called()
            ch.go.assert_called_once()
            assert ch.go.call_args.args[0] is n1
            assert ch.go.call_args.args[2] == 1000.0  # its arrival, the anchor
        assert node.next_cue_pointer is n2
        node.set_status.assert_called_with("running", "yes")

    def test_a_cue_whose_arm_failed_is_still_dispatched(self):
        """The GO no longer returns when its first local cue cannot be armed
        (rc_1: nothing of the pass was dispatched on this node, S101): the
        thread goes on silent with its body and hand-over, the rest of the
        node's pass is dispatched (S100)."""
        n1, n2 = _chain(_ChainCue("n1", True, "pause"), _ChainCue("n2", True, "pause"))
        node = _go_node(pointer=n1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            with patch("cuemsengine.NodeEngine.Logger") as log:
                self._go(node, ch, None)
            ch.arm.assert_not_called()
            ch.go.assert_called_once()
        assert not [c for c in log.error.call_args_list if "SKIPPED" in str(c.args[0])]
        assert node.next_cue_pointer is n2

    def test_a_disabled_standby_is_dispatched_as_a_silent_thread(self):
        """D30 (S18): the GO on a disabled standby cue dispatches it (go()
        gives it a silent thread); the pointer moves past the first pause."""
        n1, n2 = _chain(
            _ChainCue("n1", True, "pause", enabled=False),
            _ChainCue("n2", True, "pause"),
        )
        node = _go_node(pointer=n1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            self._go(node, ch, None)
            ch.go.assert_called_once()
            assert ch.go.call_args.args[0] is n1
        assert node.next_cue_pointer is n2


# ---------------------------------------------------------------------------
# Pre-arm measurement: the armed inventory is logged after every GO and at
# the end of every PreArm thread (Plans/2026-10-01-engine-prearm-past-pauses-
# and-inventory.md, Part A). A line, nothing else: no behaviour changes.
# ---------------------------------------------------------------------------


class TestArmedInventoryIsLogged:
    def _inventory_calls(self, ch):
        # Sorted: the PreArm thread a GO starts may log before the GO does.
        return sorted(c.args[0] for c in ch.log_armed_inventory.call_args_list)

    def test_after_a_dispatched_go(self):
        (n1,) = _chain(_ChainCue("n1", True, "pause"))
        node = _go_node(pointer=n1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            ch.go.return_value = _MM()
            node.go_script({"go_mtc_ms": 1000.0})
        assert self._inventory_calls(ch) == ["GO"]

    def test_after_a_go_with_nothing_local(self):
        c1, n1 = _chain(_ChainCue("c1", False, "pause"), _ChainCue("n1", True, "pause"))
        node = _go_node(pointer=c1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            ch._arm_ahead.return_value = []
            node.go_script({"go_mtc_ms": 1000.0})
            _join_prearm(n1.id)
        assert self._inventory_calls(ch) == ["GO", "PreArm:n1"]

    def test_after_a_go_whose_cue_is_not_armed_yet(self):
        """D32: that GO now dispatches its cue (no skip, no PreArm of the
        next segment on the skip path): the inventory is the GO's."""
        n1, n2 = _chain(_ChainCue("n1", True, "pause"), _ChainCue("n2", True, "pause"))
        node = _go_node(pointer=n1)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = False
            ch._arm_ahead.return_value = []
            ch.describe_arm_in_flight.return_value = None
            ch.go.return_value = _MM()
            node.go_script({"go_mtc_ms": 1000.0})
            _join_prearm(n2.id)
        ch.go.assert_called_once()
        assert self._inventory_calls(ch) == ["GO"]

    def test_not_without_a_script(self):
        node = _make_node(script_cue=None)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            node.go_script({"go_mtc_ms": 1000.0})
        ch.log_armed_inventory.assert_not_called()

    def test_at_the_end_of_the_set_next_cue_prearm(self):
        cue = _FakeCue(cue_id="cue-1")
        node = _make_node(script_cue=cue)
        node._selection_epoch = 0
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            ch.find_armed_cue.return_value = True
            ch._arm_ahead.return_value = []
            node.set_next_cue("cue-1")
            _join_prearm(cue.id)
        assert self._inventory_calls(ch) == ["PreArm:cue-1"]

    def test_also_when_the_prearm_was_abandoned(self):
        (n1,) = _chain(_ChainCue("n1", True, "pause"))
        node = _go_node(pointer=None)
        with patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch:
            node._project_generation = 2  # a STOP/load: the walk is stale
            node._prearm_thread(node._prearm_segment, n1, 1, 0, 0)
        assert self._inventory_calls(ch) == ["PreArm:n1"]
        ch.arm.assert_not_called()

    def test_after_the_load_and_the_stop_re_arm(self):
        node = _make_node()
        node.unload_video_devs = _MM()
        node.initial_cuelist_process = _MM()
        node._report_mixer_status = _MM()
        node.script.cuelist.contents = []
        with (
            patch("cuemsengine.NodeEngine.CUE_HANDLER") as ch,
            patch("cuemsengine.NodeEngine.PLAYER_HANDLER"),
        ):
            node.ready_script(reason="load")
            node.ready_script(reason="stop")
        assert [c.args[0] for c in ch.log_armed_inventory.call_args_list] == [
            "load",
            "stop",
        ]
