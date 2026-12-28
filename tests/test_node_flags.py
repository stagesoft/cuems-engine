# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A node's flags belong to the load whose script it holds (1amfwm7k6dv, the
flag rule F3, F4, F6 and F7; AC3 e and f).

A UI toggle carries the token of its load: the node applies it at its receipt
when it holds that load's script, and keeps it otherwise until it has read
that script. An ActionCue's change is reported with the values of its write.
A STOP carries the controller's flags of the cues ActionCues aim at.
The ``armed`` report names the load.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from cuemsengine.cues import ActionHandler as action_handler
from cuemsengine.cues import chain_pass

from . import go_kit as kit

B = kit.cue_id("B")


def _show(name="show"):
    def make():
        return kit.Script(*(kit.cue(n) for n in "ABC"), name=name)

    return make


def _load(project="show", token="T1", standby="A"):
    return kit.command("load", project, load=token, standby=kit.cue_id(standby))


def _toggle(cue="B", on=False, token="T1", n=1, sent_ms=9_990.0):
    beside = {"sent_ms": sent_ms}
    if token is not None:
        beside.update(load=token, n=n)
    return kit.command("cue_enabled", f"{kit.cue_id(cue)} {int(on)}", **beside)


def _receive(node, *operations):
    receiver = kit.Receiver(node)
    receiver.receive(*operations)
    assert receiver.done()
    receiver.close()
    return receiver


def _flag(node, name="B"):
    return node.engine.script.find(kit.cue_id(name)).enabled


def _answers(node):
    return [op.data for op in node.sent if op.target == "cue_enabled"]


def _armed_reports(node):
    return [op.data for op in node.sent if op.target == "armed_ready"]


def _kept_lines(log):
    return [line for line in log.lines("info") if "(kept for this load)" in line]


# ---------------------------------------------------------------------------
# F3: a UI toggle and the load it is for
# ---------------------------------------------------------------------------


def test_a_toggle_received_before_its_load_command_is_applied_before_the_arm():
    """The load names B, a ``pause`` cue, as the standby cue: disabled by
    the kept toggle before anything is armed, it arms nothing."""
    with kit.node(scripts={"show": _show()}) as node:
        with node.log() as log:
            _receive(node, _toggle(n=1), _load(standby="B"))
            assert _kept_lines(log) == [f"Cue {B} set to disabled (kept for this load)"]
        assert _flag(node) is False
        assert node.armed() == ["show-top"]
        assert node.engine._flag_home.n == {B: 1}
        assert node.engine._kept == {}
        assert _answers(node) == []


def test_a_toggle_received_while_its_script_is_being_read_is_applied_before_the_arm():
    reading, read = threading.Event(), threading.Event()
    make = _show()

    def slow():
        reading.set()
        assert read.wait(5)
        return make()

    with kit.node(scripts={"show": slow}) as node:
        receiver = kit.Receiver(node)
        receiver.receive(_load(standby="B"))
        assert reading.wait(5)
        receiver.receive(_toggle(n=1))
        read.set()
        assert receiver.done()
        receiver.close()
        assert _flag(node) is False
        assert node.armed() == ["show-top"]
        assert node.engine._flag_home.n == {B: 1}
        assert _answers(node) == []


def test_a_toggle_for_the_script_held_is_applied_at_its_receipt():
    """Not at its turn: the command thread is held. It is not answered: the
    controller owns the flag and has told the UI."""
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        receiver = kit.Receiver(node)
        receiver.hold("cue_enabled")
        receiver.receive(_toggle(n=3))
        assert _flag(node) is False
        assert node.engine._flag_home.n == {B: 3}
        receiver.release()
        assert receiver.done()
        receiver.close()
        assert _flag(node) is False
        assert _answers(node) == []


def test_the_side_effects_of_a_token_toggle_are_for_the_cue_the_hook_wrote():
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        cue = node.engine.script.find(B)
        node.engine._apply_cue_enabled_side_effects = MagicMock()
        _receive(node, _toggle(n=1))
        node.engine._apply_cue_enabled_side_effects.assert_called_once_with(cue, False)


def test_a_toggle_of_another_load_is_never_applied():
    with kit.node(scripts={"show": _show(), "copy": _show("copy")}) as node:
        _receive(node, _load())
        with node.log("info") as log:
            _receive(node, _toggle(token="T-other", n=1))
            assert [line for line in log.lines() if line.endswith("kept")] == [
                f"cue_enabled for {B} is for a load this node does not hold: kept"
            ]
        assert _flag(node) is True
        assert node.engine._kept == {"T-other": {B: (1, False)}}
        with node.log() as log:
            _receive(node, _load("copy", token="T2"))
            assert _kept_lines(log) == []
        assert node.engine._kept == {}
        assert _flag(node) is True
        assert _answers(node) == []


def test_only_the_last_kept_toggle_of_a_cue_is_applied():
    with kit.node(scripts={"show": _show()}) as node:
        with node.log() as log:
            _receive(node, _toggle(on=False, n=1), _toggle(on=True, n=2), _load())
            assert _kept_lines(log) == [f"Cue {B} set to enabled (kept for this load)"]
        assert _flag(node) is True
        assert node.engine._flag_home.n == {B: 2}


def test_a_toggle_with_no_token_is_applied_and_answered_as_before():
    """An older controller."""
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        _receive(node, _toggle(token=None))
        assert _flag(node) is False
        assert _answers(node) == [{"cue_id": B, "enabled": False}]


@pytest.mark.parametrize("why", ["refused", "deploy"])
def test_toggles_kept_for_a_load_that_fails_stay_until_the_next_load_command(why):
    """The node keeps its previous script, its flags and its token, and
    reports no ``armed`` for the load it did not make (limit 2)."""
    with kit.node(scripts={"show": _show(), "copy": _show("copy")}) as node:
        _receive(node, _load())
        old = node.engine.script
        if why == "refused":
            node.engine.set_status("running", "yes")
        else:
            node.engine.deploy_project.return_value = False
        _receive(node, _toggle(token="T2", n=1), _load("copy", token="T2"))

        assert node.engine.script is old and _flag(node) is True
        assert node.engine._kept == {"T2": {B: (1, False)}}
        home = node.engine._flag_home
        assert (home.token, home.held) == ("T1", True)
        assert [report["load"] for report in _armed_reports(node)] == ["T1"]

        node.engine.set_status("running", "no")
        node.engine.deploy_project.return_value = True
        _receive(node, _load("copy", token="T3"))
        assert node.engine._kept == {}
        assert _flag(node) is True


def test_an_unload_drops_every_kept_toggle_at_its_receipt():
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        receiver = kit.Receiver(node)
        receiver.hold("cue_enabled")
        receiver.receive(_toggle(token="T2", n=1), kit.command("unload", ""))
        assert node.engine._kept == {}
        receiver.release()
        assert receiver.done()
        receiver.close()
        assert node.engine.script is None
        assert node.engine._flag_home is None


def test_a_load_lets_go_of_the_old_script_before_its_teardown():
    """From there no toggle writes the old script's flags."""
    with kit.node(scripts={"show": _show(), "copy": _show("copy")}) as node:
        _receive(node, _load())
        old_home, seen = node.engine._flag_home, []
        node.engine._teardown_project.side_effect = lambda reason: seen.append(
            old_home.held
        )
        _receive(node, _load("copy", token="T2"))
        assert seen == [False]
        assert node.engine._flag_home.token == "T2" and node.engine._flag_home.held


# ---------------------------------------------------------------------------
# F4: an ActionCue's change and its report
# ---------------------------------------------------------------------------


def _action(node, action, name="B"):
    """An enable / disable ActionCue acts on a cue of the node's script:
    the write and its outcome, as ActionHandler makes them."""
    target = node.engine.script.find(kit.cue_id(name))
    with kit.acting(node):
        return action_handler._toggle(
            action, kit.cue(f"{action}-{name}"), target, node.engine.mtc_listener, None
        )


def _sink(node, outcome):
    with kit.acting(node):
        node.engine._action_result_sink(outcome)


def test_a_report_has_the_values_of_its_write():
    """The sink runs after a later toggle has arrived: the report still says
    what the ActionCue's write left, and the number of the last toggle
    applied before that write."""
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        _receive(node, _toggle(on=True, n=4))
        # The action acts more than W after that toggle was sent: the toggle
        # counts before it (a later one would keep the last word, S72).
        node.engine.mtc_listener.main_tc.milliseconds_exact = 11_000.0
        outcome = _action(node, "disable")
        _receive(node, _toggle(on=True, n=5, sent_ms=10_990.0))
        _sink(node, outcome)
        assert _answers(node) == [
            {"cue_id": B, "enabled": False, "load": "T1", "after": 4, "c": 1}
        ]
        assert _flag(node) is True


def test_a_report_is_queued_and_not_dropped_by_a_timeout():
    """As the node's stop_project is: they leave in the order of the calls."""
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        comms = node.handler.communications_thread
        comms.send_operation.reset_mock()
        _sink(node, _action(node, "disable"))
        queued = [c.args[0].target for c in comms.send_operation_nowait.mock_calls]
        assert queued == ["cue_enabled"]
        waited = [c.args[0].target for c in comms.send_operation.mock_calls]
        assert "cue_enabled" not in waited


def test_reports_are_counted_per_script():
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        _sink(node, _action(node, "disable", "B"))
        _sink(node, _action(node, "disable", "C"))
        _sink(node, _action(node, "enable", "B"))
        assert [(a["cue_id"], a["c"]) for a in _answers(node)] == [
            (B, 1),
            (kit.cue_id("C"), 2),
            (B, 3),
        ]
        assert all(a["after"] == 0 for a in _answers(node))


def test_an_action_that_changes_nothing_reports_nothing():
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        outcome = _action(node, "enable")
        assert outcome["status"] == "applied_no_change" and "_flag" not in outcome
        _sink(node, outcome)
        assert _answers(node) == []
        assert node.engine._flag_home.count == 0


def test_the_outcome_on_the_bus_has_no_private_key():
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        outcome = _action(node, "disable")
        assert "_flag" in outcome
        public = action_handler.public_outcome(outcome)
        assert "_flag" not in public
        assert public == {k: v for k, v in outcome.items() if k != "_flag"}


def test_an_outcome_held_across_a_load_arms_nothing_in_the_new_script():
    """A duplicated project has the same cue ids. The report made while the
    old script was held carries the old load's token, which the controller
    drops; nothing of the new script is armed or disarmed."""
    with kit.node(scripts={"show": _show(), "copy": _show("copy")}) as node:
        _receive(node, _load())
        outcome = _action(node, "enable" if not _flag(node) else "disable")
        _receive(node, _load("copy", token="T2"))
        node.handler.reset_mock()
        _sink(node, outcome)
        assert [a["load"] for a in _answers(node)] == ["T1"]
        node.handler.disarm.assert_not_called()
        node.handler.retake.assert_not_called()
        assert _flag(node) is True


def test_an_action_of_a_script_the_node_let_go_of_reports_nothing():
    """Its write comes after the next load began: no report, no count, and
    nothing armed or disarmed."""
    with kit.node(scripts={"show": _show(), "copy": _show("copy")}) as node:
        _receive(node, _load())
        old = node.engine.script.find(B)
        _receive(node, _load("copy", token="T2"))
        node.handler.reset_mock()
        with kit.acting(node):
            outcome = action_handler._toggle(
                "disable", kit.cue("late"), old, node.engine.mtc_listener, None
            )
        assert outcome["status"] == "applied" and "_flag" not in outcome
        _sink(node, outcome)
        assert _answers(node) == []
        assert node.engine._flag_home.count == 0
        node.handler.disarm.assert_not_called()
        assert _flag(node) is True


def _written_while_disarming(node, enabled_again=True):
    """The recorder's disarm: the cue is not armed any more and, before it
    returns, someone else has enabled the cue."""
    target = node.engine.script.find(B)

    def disarm(cue, reason=None):
        node.events.append(("disarm", cue.name))
        node.handler.find_armed_cue.return_value = False
        if enabled_again:
            target.enabled = True
        return True

    node.handler.disarm.side_effect = disarm


def _disarms_and_arms(node):
    return [e for e in node.events if e[0] in ("disarm", "arm")]


def test_a_disarm_that_comes_after_the_cue_was_enabled_again_arms_it():
    """The second look: a toggle of the same run wrote the flag between this
    ActionCue's look at it and its disarm, and found the cue still armed."""
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        outcome = _action(node, "disable")
        del node.events[:]
        _written_while_disarming(node)
        with node.log() as log:
            _sink(node, outcome)
            assert kit.until(lambda: ("arm", "B") in node.events)
        assert _disarms_and_arms(node) == [("disarm", "B"), ("arm", "B")]
        assert [x for x in log.lines("info") if "armed again" in x] == [
            f"Cue {B}: enabled again while this was disarming it; armed again"
        ]
        node.handler.retake.assert_called_once()  # the disable's own


@pytest.mark.parametrize("why", ["still disabled", "the disarm was refused"])
def test_a_disarm_is_followed_by_no_arm_when(why):
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        outcome = _action(node, "disable")
        del node.events[:]
        _written_while_disarming(node, enabled_again=False)
        if why == "the disarm was refused":  # its run was ended by a STOP

            def refused(cue, reason=None):
                node.engine.script.find(B).enabled = True
                return False

            node.handler.disarm.side_effect = refused
        with patch.object(node.engine, "_arm_enabled_cue") as arm:
            _sink(node, outcome)
        node.handler.disarm.assert_called_once()
        arm.assert_not_called()


def test_the_second_look_at_a_cuelist_arms_its_first_enabled_child():
    """The list's flag was written, the child's was not: the look is at the
    list's, the arm is the child's."""

    def make():
        child_off = kit.cue("D", enabled=False)
        inner = kit.cuelist("B", [child_off, kit.cue("E"), kit.cue("F")])
        return kit.Script(kit.cue("A"), inner, name="show")

    with kit.node(scripts={"show": make}) as node:
        _receive(node, _load())
        outcome = _action(node, "disable")
        del node.events[:]
        _written_while_disarming(node)
        _sink(node, outcome)
        assert kit.until(lambda: ("arm", "E") in node.events)
        assert _disarms_and_arms(node) == [("disarm", "E"), ("arm", "E")]


def test_an_action_whose_flag_was_written_again_arms_and_disarms_nothing():
    """Between its write and its sink a toggle enabled the cue: it reports
    its own write, and leaves the player to the toggle."""
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        outcome = _action(node, "disable")
        node.engine.script.find(B).enabled = True
        with node.log() as log:
            _sink(node, outcome)
        assert [a["enabled"] for a in _answers(node)] == [False]
        node.handler.disarm.assert_not_called()
        assert any("written again since" in x for x in log.lines("info"))


# ---------------------------------------------------------------------------
# F6: the flags a STOP carries
# ---------------------------------------------------------------------------


def _stop(flags=None, token="T1", standby="A", **beside):
    if flags is not None:
        beside["flags"] = flags
    return kit.command(
        "stop", "stop", load=token, standby=kit.cue_id(standby), **beside
    )


def test_a_stops_flags_are_written_before_the_re_arm():
    """The re-arm walks the script by them: B, off on this node only, is
    armed; C, on here only, is not."""

    def make():
        return kit.Script(
            kit.cue("A", post_go="go"), kit.cue("B", post_go="go"), kit.cue("C")
        )

    seen = []
    with kit.node(scripts={"show": make}) as node:
        _receive(node, _load())
        _sink(node, _action(node, "disable", "B"))
        ready = node.engine.ready_script

        def noting(*args, **kwargs):
            seen.append((_flag(node, "B"), _flag(node, "C")))
            return ready(*args, **kwargs)

        c = kit.cue_id("C")
        with patch.object(node.engine, "ready_script", noting), node.log() as log:
            _receive(node, _stop({B: [1, True], c: [1, False]}))
        assert seen == [(True, False)]
        assert node.engine._flag_home.n == {B: 1, c: 1}
        assert [x for x in log.lines("info") if x.startswith("STOP: cue")] == [
            f"STOP: cue {B} set to True, as the controller has it",
            f"STOP: cue {c} set to False, as the controller has it",
        ]


def test_a_stop_writes_a_cuelist_and_a_cue_inside_one():
    def make():
        return kit.Script(kit.cue("A"), kit.cuelist("L", [kit.cue("D")]), name="show")

    with kit.node(scripts={"show": make}) as node:
        _receive(node, _load())
        flags = {kit.cue_id("L"): [1, False], kit.cue_id("D"): [1, False]}
        _receive(node, _stop(flags))
        assert _flag(node, "L") is False and _flag(node, "D") is False


def test_a_toggle_received_after_the_stop_keeps_the_last_word():
    """It is received while the STOP waits for its turn: its number is above
    the STOP's."""
    with kit.node(scripts={"show": _show()}) as node:
        receiver = kit.Receiver(node)
        receiver.receive(_load())
        assert receiver.done()
        receiver.hold("stop")
        receiver.receive(_stop({B: [1, False]}), _toggle(on=True, n=2))
        assert _flag(node) is True
        receiver.release()
        assert receiver.done()
        receiver.close()
        assert _flag(node) is True and node.engine._flag_home.n == {B: 2}


@pytest.mark.parametrize(
    "beside",
    [
        {"token": "T0", "flags": {B: [1, False]}},
        {"token": None, "flags": {B: [1, False]}},
        {"flags": None},
        {"flags": {}},
        {"flags": {kit.cue_id("not here"): [1, False]}},
    ],
)
def test_a_stop_that_writes_no_flag(beside):
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        with node.log("error") as log:
            _receive(node, _stop(**beside))
        assert _flag(node) is True and node.engine._flag_home.n == {}
        assert log.lines() == []
        assert len(_armed_reports(node)) == 2


@pytest.mark.parametrize(
    "flags",
    [
        [B, 1, False],
        {B: False},
        {B: [1, False], kit.cue_id("C"): [None, False]},
        {B: [1, False], kit.cue_id("C"): [True, False]},
        {B: [1, False], kit.cue_id("C"): [1]},
    ],
)
def test_flags_a_node_cannot_read_write_nothing_and_the_node_arms(flags):
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, _load())
        with node.log("error") as log:
            _receive(node, _stop(flags))
        assert _flag(node) is True and node.engine._flag_home.n == {}
        (line,) = log.lines()
        assert line.startswith("STOP: its flags are not usable")
        assert len(_armed_reports(node)) == 2


# ---------------------------------------------------------------------------
# F6 and F8 across a cluster
# ---------------------------------------------------------------------------


def test_a_flag_only_one_node_changed_is_the_controllers_again_after_a_stop():
    """The other box ran a ``disable`` that the controller's own box did not
    (a GO it did not start): after the STOP every copy is the own box's."""

    def make():
        off = kit.cue("off-B")
        off.action_type, off.action_target = "disable", B
        return kit.Script(kit.cue("A"), kit.cue("B"), off, name="show")

    with kit.cluster({"show": make}, nodes=("node-1", "node-2")) as made:
        made.load()
        made.controller.go_script(None)
        assert made.settle()
        other = made.nodes["node-2"]
        _sink(other, _action(other, "disable"))
        assert [_flag(n) for n in made.nodes.values()] == [True, False]
        made.controller.stop_script("stop")
        assert made.settle()
        assert [_flag(n) for n in made.nodes.values()] == [True, True]
        assert made.controller.script.find(B).enabled is True


# ---------------------------------------------------------------------------
# F7: the ``armed`` report names the load
# ---------------------------------------------------------------------------


def test_the_armed_report_carries_the_token_of_the_script_held():
    """After a load it is made after the swap; a STOP's re-arm repeats it."""
    with kit.node(scripts={"show": _show(), "copy": _show("copy")}) as node:
        _receive(node, _load())
        _receive(node, kit.command("stop", "stop", standby=kit.cue_id("A")))
        _receive(node, _load("copy", token="T2"))
        assert [report.get("load") for report in _armed_reports(node)] == [
            "T1",
            "T1",
            "T2",
        ]
        assert node.engine._flag_home.token == "T2"


def test_a_load_with_no_token_is_reported_without_one():
    """An older controller: ``armed`` alone, as before."""
    with kit.node(scripts={"show": _show()}) as node:
        _receive(node, kit.command("load", "show"))
        assert ["load" in report for report in _armed_reports(node)] == [False]
        assert node.pointer.name == "A"


# ---------------------------------------------------------------------------
# (f) the lock order
# ---------------------------------------------------------------------------


def test_a_token_toggle_a_stop_the_swap_and_an_action_do_not_deadlock():
    """The flag lock is taken inside CueHandler's lock by a STOP
    (stop_all_cues -> forget) and on its own by the hook, the swap and an
    ActionCue; the hook retires records (CueHandler's lock) before it takes
    the flag lock, never inside it. Each on a thread of its own, with the
    real CueHandler."""
    import importlib

    from cuemsengine.cues.CueHandler import CUE_HANDLER

    module = importlib.import_module("cuemsengine.NodeEngine")
    assert module.CUE_HANDLER is CUE_HANDLER
    engine = object.__new__(module.NodeEngine)
    engine.script = _show()()
    engine._follow_relay = None
    engine._project_generation = 1
    engine.ongoing_cue = None
    engine.mtc_listener = MagicMock()
    engine.mtc_listener.main_tc.milliseconds_exact = 10_000.0
    engine._init_entry_state()
    engine._hold_script("T1")
    target = engine.script.find(B)
    actor = kit.cue("actor")
    rounds, failures = 5_000, []

    def toggles():
        for n in range(1, rounds + 1):
            engine._on_command_received(
                "cue_enabled",
                f"{B} {n % 2}",
                sent_ms=9_990.0,
                data={"load": "T1", "n": n},
            )

    def stops():
        for _ in range(rounds):
            CUE_HANDLER.stop_all_cues()

    def swaps():
        for _ in range(rounds):
            engine._let_go()
            engine._hold_script("T1")

    def actions():
        for n in range(rounds):
            action_handler._toggle(
                "enable" if n % 2 else "disable",
                actor,
                target,
                engine.mtc_listener,
                None,
            )

    def guarded(work):
        def run():
            try:
                work()
            except Exception as e:  # a failure must not look like a hang
                failures.append(f"{work.__name__}: {e!r}")

        return run

    threads = [
        threading.Thread(target=guarded(work), name=work.__name__, daemon=True)
        for work in (toggles, stops, swaps, actions)
    ]
    limit = time.monotonic() + 60.0
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(max(0.0, limit - time.monotonic()))
    assert [t.name for t in threads if t.is_alive()] == []
    assert failures == []
    with chain_pass._FLAG_LOCK:
        assert engine._flag_home.held
