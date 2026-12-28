# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""The controller owns the standby cue and the flags (1amfwm7k6dv, AC4).

The standby cue after each event that writes it; the flag rule F1, F2, F5,
F6 and F7 (a load has a token, a UI toggle a number, a report is taken only
from the own box, for the load held, and when no later click overrides it);
what a load, an unload, a GO and a STOP do to one another (E9), a refused
load's answer included; ``armed`` and the timecode (E8).
"""

import logging
import threading
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

from cuemsengine.comms.NodesHub import ActionType, NodeOperation, OperationType
from cuemsengine.cues import chain_pass

from . import go_kit as kit

OWN = kit.CONTROLLER_UUID
A, B, C = (kit.cue_id(n) for n in "ABC")


def _abc(**enabled):
    def make():
        return kit.Script(*(kit.cue(n, enabled=enabled.get(n, True)) for n in "ABC"))

    return make


class Master:
    """The MTC master as libmtcmaster drives it: ``play`` on a playing one
    pauses it."""

    def __init__(self):
        self.playing = False
        self.paused = 0

    def play(self):
        if self.playing:
            self.paused += 1
        self.playing = not self.playing

    def stop(self):
        self.playing = False


@pytest.fixture
def ctrl():
    with kit.controller() as engine:
        engine.tc = Master()
        engine.opened = []  # the master's state each time GO opened

        set_status = engine.set_status

        def noting(name, value, *args, **kwargs):
            if (name, value) == ("armed", "yes"):
                engine.opened.append(engine.tc.playing)
            return set_status(name, value, *args, **kwargs)

        with (
            patch.object(engine, "start_timecode", engine.tc.play),
            patch.object(engine, "stop_timecode", engine.tc.stop),
            patch.object(engine, "set_status", noting),
        ):
            yield engine


def _status(target, sender=OWN, **data):
    return NodeOperation(
        type=OperationType.STATUS,
        action=ActionType.UPDATE,
        sender=sender,
        target=target,
        data=data,
    )


def _token(ctrl):
    """The token of the load the controller holds, or None."""
    return getattr(ctrl, "_load_token", None)


def _armed(ctrl, *nodes, token="held"):
    """Each node reports armed: for the load held, another token, or with
    no token (None), as an older node does."""
    if token == "held":
        token = _token(ctrl)
    for node in nodes:
        data = {"armed": "yes"}
        if token is not None:
            data["load"] = token
        ctrl.status_operation_callback(_status("armed_ready", node, **data))


def _report(ctrl, cue, enabled, after=0, c=1, token="held", sender=OWN):
    ctrl.status_operation_callback(
        _status(
            "cue_enabled",
            sender,
            cue_id=cue,
            enabled=enabled,
            load=_token(ctrl) if token == "held" else token,
            after=after,
            c=c,
        )
    )


@contextmanager
def _reading(ctrl, make, nodes=(OWN,), at_read=None, at_probe=None):
    """A load reads ``make()``; the cluster probe is answered by ``nodes``.
    ``at_read`` runs before the script is read (no table yet), ``at_probe``
    in the probe (the table is made, the load command not sent)."""

    def read(project):
        if at_read is not None:
            at_read()
        ctrl.script = make()

    def resolve():
        with ctrl._cluster_lock:
            ctrl._adopted_nodes = set(nodes)
            ctrl._required_nodes = set(nodes)
            ctrl._armed_nodes = set()
        if at_probe is not None:
            at_probe()

    with (
        patch.object(ctrl, "read_script", read),
        patch.object(ctrl, "_resolve_cluster_state", resolve),
    ):
        yield


def _load(ctrl, make=None, nodes=(OWN,), project="show", arm=True, **at):
    with _reading(ctrl, make or _abc(), nodes, **at):
        result = ctrl.load_project(project)
    if arm and result:
        _armed(ctrl, *nodes)
    return result


def _sent(ctrl, name=None):
    return [f for f in kit.forwarded(ctrl) if name is None or f[0] == name]


def _lines(caplog, level, starts=""):
    return [
        r.getMessage()
        for r in caplog.records
        if r.levelno == level and r.getMessage().startswith(starts)
    ]


# ---------------------------------------------------------------------------
# the standby cue after each event
# ---------------------------------------------------------------------------


def test_a_load_leaves_the_first_enabled_cue_and_names_it_to_the_nodes(ctrl):
    seen = {}
    _load(
        ctrl,
        _abc(A=False),
        at_read=lambda: seen.update(read=ctrl.get_status("nextcue")),
    )
    assert seen == {"read": ""}  # from the start of the load: none
    assert ctrl._standby is ctrl.script.find(B)
    assert ctrl.get_status("nextcue") == B
    assert _sent(ctrl) == [("load", "show", {"load": ctrl._load_token, "standby": B})]
    assert len(ctrl._load_token) == 32


def test_the_start_of_a_load_forgets_the_previous_standby_cue_and_token(ctrl):
    _load(ctrl)
    first, seen = ctrl._load_token, {}
    _load(
        ctrl,
        at_read=lambda: seen.update(
            standby=ctrl._standby, token=ctrl._load_token, cues=dict(ctrl._cues)
        ),
    )
    assert seen == {"standby": None, "token": None, "cues": {}}
    assert ctrl._load_token not in (None, first)


def test_a_failed_load_leaves_none(ctrl):
    def fail():
        raise ValueError("bad script")

    _load(ctrl)
    assert _load(ctrl, at_read=fail) is False
    assert ctrl._standby is None and ctrl.get_status("nextcue") == ""
    assert ctrl._load_token is None and ctrl._load_run is None
    assert ctrl.get_status("armed") == "no"


def test_an_unload_leaves_none_and_is_queued_in_its_hold(ctrl):
    _load(ctrl)
    ctrl.unload_project("")
    assert ctrl._standby is None and ctrl.get_status("nextcue") == ""
    assert ctrl._load_token is None and ctrl._cues == {}
    assert _sent(ctrl)[-1] == ("unload", "", {})
    assert ctrl.script is None and ctrl._load_run is None


def test_a_stop_puts_it_back_on_the_first_enabled_cue_and_names_it(ctrl):
    """By the controller's flags of that moment: A was disabled meanwhile."""
    _load(ctrl)
    ctrl.go_script(None)
    ctrl._cue_enabled_handler(f"{A} 0")
    ctrl.stop_script("stop")
    assert ctrl._standby is ctrl.script.find(B)
    assert ctrl.get_status("nextcue") == B
    assert _sent(ctrl)[-1] == (
        "stop",
        "stop",
        {"standby": B, "load": ctrl._load_token, "flags": {}},
    )


def test_a_stop_with_no_enabled_cue_names_none(ctrl):
    _load(ctrl)
    ctrl.go_script(None)
    for cue in (A, B, C):
        ctrl._cue_enabled_handler(f"{cue} 0")
    ctrl.stop_script("stop")
    assert ctrl._standby is None
    assert _sent(ctrl)[-1][2]["standby"] == ""


def test_a_stop_while_nothing_runs_changes_nothing(ctrl):
    _load(ctrl)
    ctrl._setnextcue_handler(C)
    before = len(_sent(ctrl))
    assert ctrl.stop_script("stop") is None
    assert ctrl._standby is ctrl.script.find(C)
    assert ctrl.get_status("armed") == "yes"
    assert len(_sent(ctrl)) == before


def test_a_selection_is_the_standby_cue_enabled_or_not(ctrl):
    _load(ctrl, _abc(C=False))
    ctrl._setnextcue_handler(C.upper())
    assert ctrl._standby is ctrl.script.find(C)
    assert ctrl.get_status("nextcue") == C
    assert _sent(ctrl)[-1] == ("setnextcue", C, {"load": _token(ctrl)})


@pytest.mark.parametrize("value", [kit.cue_id("Z"), "", None, "not-an-id"])
def test_a_selection_of_an_unknown_cue_is_refused(ctrl, value, caplog):
    _load(ctrl)
    before = len(_sent(ctrl))
    with caplog.at_level(logging.WARNING):
        ctrl._setnextcue_handler(value)
    assert ctrl._standby is ctrl.script.find(A)
    assert len(_sent(ctrl)) == before
    assert len(_lines(caplog, logging.WARNING, "setnextcue refused")) == 1


def test_a_selection_with_no_project_is_refused(ctrl, caplog):
    with caplog.at_level(logging.WARNING):
        ctrl._setnextcue_handler(A)
    assert ctrl._standby is None and _sent(ctrl) == []
    assert len(_lines(caplog, logging.WARNING, "setnextcue refused")) == 1


def test_a_go_names_its_cue_and_leaves_the_next_standby_cue(ctrl):
    """N2: the first enabled cue behind the first ``pause`` cue of the
    chain; none at the end."""

    def make():
        return kit.Script(
            kit.cue("A", "go"),
            kit.cue("B", "pause"),
            kit.cue("C", "pause", enabled=False),
            kit.cue("D", "pause"),
        )

    _load(ctrl, make)
    ctrl.go_script(None)
    ctrl.go_script(None)
    gos = [value for _, value, _ in _sent(ctrl, "go")]
    assert [(g["cue"], g["next"]) for g in gos] == [
        (A, kit.cue_id("D")),
        (kit.cue_id("D"), ""),
    ]
    assert ctrl._standby is None and ctrl.get_status("nextcue") == ""


def test_a_go_and_a_selection_name_the_load_they_are_for(ctrl):
    _load(ctrl)
    ctrl._setnextcue_handler(kit.cue_id("B"))
    ctrl.go_script(None)
    beside = {name: extra for name, _, extra in _sent(ctrl)}
    assert beside["go"]["load"] == beside["setnextcue"]["load"] == _token(ctrl)
    assert _token(ctrl) is not None


def test_a_go_that_fails_before_it_is_sent_keeps_the_standby_cue(ctrl):
    """The next press starts the same cue: none is skipped."""
    _load(ctrl)
    with (
        patch.object(ctrl, "_go_lead_ms", side_effect=RuntimeError("clock")),
        pytest.raises(RuntimeError, match="clock"),
    ):
        ctrl.go_script(None)
    assert _sent(ctrl, "go") == []
    assert ctrl._standby is ctrl.script.find(A)

    listener = MagicMock()
    listener.is_receiving.side_effect = [False, RuntimeError("clock")]
    with (
        patch.object(ctrl, "mtc_listener", listener),
        pytest.raises(RuntimeError, match="clock"),
    ):
        ctrl.go_script(None)
    assert _sent(ctrl, "go") == []
    assert ctrl._standby is ctrl.script.find(A)


def test_a_go_with_no_standby_cue_sends_nothing_and_writes_nothing(ctrl, caplog):
    """D2."""
    _load(ctrl, _abc(A=False, B=False, C=False))
    assert ctrl._standby is None
    ctrl.set_status("running", "no")
    before = len(_sent(ctrl))
    with caplog.at_level(logging.INFO):
        assert ctrl.go_script(None) is None
    assert len(_sent(ctrl)) == before
    assert ctrl.get_status("running") == "no"
    assert _lines(caplog, logging.INFO, "No more cues") == [
        "No more cues. Press STOP to restart."
    ]


def test_a_walk_that_raises_sends_the_go_with_no_next_and_keeps_the_standby_cue(
    ctrl, caplog
):
    _load(ctrl)
    with (
        patch.object(chain_pass, "standby_after", side_effect=RuntimeError("boom")),
        caplog.at_level(logging.ERROR),
    ):
        assert ctrl.go_script(None) is True
    value = _sent(ctrl, "go")[-1][1]
    assert value["cue"] == A and "next" not in value
    assert ctrl._standby is ctrl.script.find(A)
    assert len(_lines(caplog, logging.ERROR, f"GO on {A}")) == 1


def test_an_older_nodes_nextcue_status_is_not_taken(ctrl):
    _load(ctrl)
    ctrl.status_operation_callback(_status("nextcue", nextcue=C))
    assert ctrl._standby is ctrl.script.find(A)
    assert ctrl.get_status("nextcue") == A


def test_an_item_that_cannot_be_linked_costs_one_error_and_the_load_goes_on(
    ctrl, caplog
):
    link = ctrl._link_item

    def failing(cuelist, index, item, cues):
        if str(item.id) == B:
            raise RuntimeError("boom")
        return link(cuelist, index, item, cues)

    with (
        patch.object(ctrl, "_link_item", failing),
        caplog.at_level(logging.ERROR),
    ):
        assert _load(ctrl) is True
    assert len(_lines(caplog, logging.ERROR, "Error linking item")) == 1
    assert ctrl._standby is ctrl.script.find(A)
    assert sorted(ctrl._cues) == sorted([A, B, C, str(ctrl.script.cuelist.id)])


def test_link_script_links_as_a_node_does_and_arms_nothing(ctrl):
    def make():
        inner = kit.cuelist("inner", [kit.cue("X"), kit.cue("Y")])
        script = kit.Script(kit.cue("A"), inner, kit.cue("C"))
        for item in [script.cuelist.contents[0], inner, *inner.contents]:
            item.target, item._target_object = None, None
        return script

    _load(ctrl, make)
    a, inner, c = ctrl.script.cuelist.contents
    x, y = inner.contents
    assert (a._target_object, inner._target_object) == (inner, c)
    assert (x._target_object, y._target_object, c._target_object) == (y, None, None)
    assert ctrl._cues[kit.cue_id("Y")] is y


# ---------------------------------------------------------------------------
# the flags: F1, F2, F5
# ---------------------------------------------------------------------------


def test_a_toggle_goes_out_with_the_token_and_its_cues_number(ctrl):
    _load(ctrl)
    for value in (f"{B} 0", f"{B} 1", f"{C} 0"):
        ctrl._cue_enabled_handler(value)
    token = ctrl._load_token
    assert _sent(ctrl, "cue_enabled") == [
        ("cue_enabled", f"{B} 0", {"load": token, "n": 1}),
        ("cue_enabled", f"{B} 1", {"load": token, "n": 2}),
        ("cue_enabled", f"{C} 0", {"load": token, "n": 1}),
    ]
    assert ctrl.cue_enabled_status[B] is True and ctrl.script.find(B).enabled is True
    assert ctrl.cue_enabled_status[C] is False and ctrl.script.find(C).enabled is False
    assert ctrl._standby is ctrl.script.find(A)  # no toggle moves it (D30)


def test_the_numbers_start_again_with_each_load(ctrl):
    _load(ctrl)
    ctrl._cue_enabled_handler(f"{B} 0")
    ctrl._cue_enabled_handler(f"{B} 1")
    _load(ctrl)
    ctrl._cue_enabled_handler(f"{B} 0")
    assert _sent(ctrl, "cue_enabled")[-1][2] == {"load": ctrl._load_token, "n": 1}


def test_e7_a_late_answer_to_an_earlier_toggle_does_not_undo_a_later_one(ctrl):
    """Off, then on; then the answer to the first, as a node that still
    answers toggles sends it. Before, the controller took each answer as it
    came: B was off again there, and a GO at A left C."""
    _load(ctrl)
    ctrl._cue_enabled_handler(f"{B} 0")
    ctrl._cue_enabled_handler(f"{B} 1")
    ctrl.status_operation_callback(_status("cue_enabled", cue_id=B, enabled=False))
    assert ctrl.cue_enabled_status[B] is True
    ctrl.go_script(None)
    assert _sent(ctrl, "go")[-1][1]["next"] == B


def test_a_toggle_before_the_table_is_refused(ctrl, caplog):
    with caplog.at_level(logging.WARNING):
        _load(ctrl, at_read=lambda: ctrl._cue_enabled_handler(f"{B} 0"))
    assert _lines(caplog, logging.WARNING, "cue_enabled: unknown") == [
        f"cue_enabled: unknown cue_id {B}"
    ]
    assert _sent(ctrl, "cue_enabled") == []
    assert ctrl.cue_enabled_status[B] is True


def test_a_toggle_between_the_table_and_the_load_command_goes_out_first(ctrl):
    """With the new load's token: the nodes keep it until they hold that
    load. Disabling the first cue does not move the standby cue (D10)."""
    _load(ctrl, at_probe=lambda: ctrl._cue_enabled_handler(f"{A} 0"))
    token = ctrl._load_token
    assert _sent(ctrl) == [
        ("cue_enabled", f"{A} 0", {"load": token, "n": 1}),
        ("load", "show", {"load": token, "standby": A}),
    ]
    assert ctrl._standby is ctrl.script.find(A)


def test_a_selection_before_the_table_is_refused(ctrl, caplog):
    with caplog.at_level(logging.WARNING):
        _load(ctrl, at_read=lambda: ctrl._setnextcue_handler(C))
    assert len(_lines(caplog, logging.WARNING, "setnextcue refused")) == 1
    assert ctrl._standby is ctrl.script.find(A)
    assert _sent(ctrl, "setnextcue") == []


def test_a_selection_between_the_table_and_the_load_command_rides_the_load(ctrl):
    _load(ctrl, at_probe=lambda: ctrl._setnextcue_handler(C))
    assert _sent(ctrl) == [("load", "show", {"load": ctrl._load_token, "standby": C})]
    assert ctrl._standby is ctrl.script.find(C)


def test_a_report_of_the_own_box_is_taken(ctrl):
    _load(ctrl, nodes=(OWN, "other"))
    _report(ctrl, B, False)
    assert ctrl.cue_enabled_status[B] is False
    assert ctrl.script.find(B).enabled is False
    ctrl.go_script(None)
    assert _sent(ctrl, "go")[-1][1]["next"] == C


@pytest.mark.parametrize(
    "why, beside",
    [
        ("not from this box's own node engine", {"sender": "other"}),
        ("not for the load held", {"token": "an-earlier-load"}),
        ("not for the load held", {"token": None}),
        ("cue not in the loaded project", {"cue": kit.cue_id("Z")}),
        ("no toggle number or count", {"after": None}),
        ("no toggle number or count", {"c": None}),
    ],
)
def test_a_report_that_is_not_taken(ctrl, why, beside, caplog):
    _load(ctrl, nodes=(OWN, "other"))
    beside = dict(beside)
    cue = beside.pop("cue", B)
    with caplog.at_level(logging.DEBUG):
        _report(ctrl, cue, False, **beside)
    assert ctrl.cue_enabled_status[B] is True and ctrl.script.find(B).enabled is True
    sender = beside.get("sender", OWN)
    level = logging.INFO if sender == OWN else logging.DEBUG
    assert _lines(caplog, level, "Flag report") == [
        f"Flag report for cue {cue} from {sender} not taken: {why}"
    ]


def test_a_report_of_an_earlier_load_of_a_duplicate_is_not_taken(ctrl):
    """The same cue ids in both projects."""
    _load(ctrl)
    earlier = ctrl._load_token
    _load(ctrl, project="copy")
    _report(ctrl, B, False, token=earlier)
    assert ctrl.cue_enabled_status[B] is True


def test_a_click_made_after_the_toggle_a_report_saw_has_the_last_word(ctrl):
    """``after`` below the last number sent: dropped; equal: taken."""
    _load(ctrl)
    ctrl._cue_enabled_handler(f"{B} 1")
    ctrl._cue_enabled_handler(f"{B} 1")
    _report(ctrl, B, False, after=1, c=1)
    assert ctrl.cue_enabled_status[B] is True
    _report(ctrl, B, False, after=2, c=2)
    assert ctrl.cue_enabled_status[B] is False


def test_a_report_counts_only_above_the_last_count_taken_for_its_cue(ctrl):
    _load(ctrl)
    _report(ctrl, B, False, c=5)
    _report(ctrl, B, True, c=4)  # below
    _report(ctrl, B, True, c=5)  # equal
    assert ctrl.cue_enabled_status[B] is False
    _report(ctrl, B, True, c=6)  # above
    assert ctrl.cue_enabled_status[B] is True


def test_two_reports_of_one_cue_that_cross_leave_the_later_write(ctrl):
    _load(ctrl)
    _report(ctrl, B, True, c=2)
    _report(ctrl, B, False, c=1)
    assert ctrl.cue_enabled_status[B] is True


def test_two_reports_of_two_cues_that_cross_are_both_taken(ctrl):
    _load(ctrl)
    _report(ctrl, C, False, c=2)
    _report(ctrl, B, False, c=1)
    assert ctrl.cue_enabled_status[B] is False
    assert ctrl.cue_enabled_status[C] is False


def test_the_reports_of_a_second_run_are_taken(ctrl):
    """The node's count goes on across a STOP: the script is the same."""
    _load(ctrl)
    ctrl.go_script(None)
    _report(ctrl, B, False, c=1)
    ctrl.stop_script("stop")
    _armed(ctrl, OWN)
    ctrl.go_script(None)
    assert _sent(ctrl, "go")[-1][1]["next"] == C  # decided before the report
    _report(ctrl, B, True, c=2)
    assert ctrl.cue_enabled_status[B] is True


# ---------------------------------------------------------------------------
# the flags a STOP carries: F6
# ---------------------------------------------------------------------------


def _acts(name, action, target):
    made = kit.cue(name)
    made.action_type = action
    made.action_target = target
    return made


def _aimed():
    """B is aimed at twice, D is in a CueList inside a CueList, L is a
    CueList; A by a ``play`` only, C by nothing; the top list by one."""
    inner = kit.cuelist("inner", [kit.cue("D")])
    script = kit.Script(
        kit.cue("A"),
        _acts("off-B", "disable", B),
        _acts("on-B", "enable", B),
        _acts("off-D", "disable", kit.cue_id("D")),
        _acts("off-L", "disable", kit.cue_id("L")),
        _acts("play-A", "play", A),
        _acts("off-lost", "disable", kit.cue_id("not in the script")),
        kit.cue("B"),
        kit.cue("C"),
        kit.cuelist("L", [inner]),
    )
    script.cuelist.contents.append(_acts("off-top", "disable", script.cuelist.id))
    return script


def _flags(ctrl):
    """The flags of the last STOP, by cue name."""
    name = {kit.cue_id(n): n for n in "ABCDL"}
    return {name[k]: v for k, v in _sent(ctrl, "stop")[-1][2]["flags"].items()}


def _run_and_stop(ctrl, *between):
    ctrl.go_script(None)
    for step in between:
        step()
    ctrl.stop_script("stop")
    _armed(ctrl, OWN)


def test_a_stop_carries_the_flag_of_each_cue_an_action_aims_at(ctrl):
    _load(ctrl, _aimed)
    _run_and_stop(ctrl, lambda: _report(ctrl, B, False))
    assert _flags(ctrl) == {"B": [1, False], "D": [1, True], "L": [1, True]}
    assert _sent(ctrl, "stop")[-1][2]["load"] == ctrl._load_token


def test_a_stops_number_is_the_cues_next(ctrl):
    """One count with the UI toggles; a second STOP takes the next ones."""
    _load(ctrl, _aimed)
    ctrl._cue_enabled_handler(f"{B} 0")
    ctrl._cue_enabled_handler(f"{B} 1")
    _run_and_stop(ctrl)
    assert _flags(ctrl) == {"B": [3, True], "D": [1, True], "L": [1, True]}
    ctrl._cue_enabled_handler(f"{B} 0")
    assert _sent(ctrl, "cue_enabled")[-1][2]["n"] == 4
    _run_and_stop(ctrl)
    assert _flags(ctrl) == {"B": [5, False], "D": [2, True], "L": [2, True]}


def test_a_stop_while_nothing_runs_takes_no_number(ctrl):
    _load(ctrl, _aimed)
    ctrl.stop_script("stop")
    assert _sent(ctrl, "stop") == [] and ctrl._toggle_n == {}


def test_a_report_a_stop_overtook_is_dropped_and_a_later_one_taken(ctrl, caplog):
    _load(ctrl, _aimed)
    _run_and_stop(ctrl)
    with caplog.at_level(logging.INFO):
        _report(ctrl, B, False, after=0, c=1)
    assert ctrl.cue_enabled_status[B] is True
    (line,) = _lines(caplog, logging.INFO, "Flag report")
    assert line.endswith("a UI toggle or a STOP made after it has the last word")
    ctrl.go_script(None)
    _report(ctrl, B, False, after=1, c=2)
    assert ctrl.cue_enabled_status[B] is False


def test_the_standby_cue_and_the_flags_are_of_one_instant(ctrl):
    """The first cue is off by an ActionCue: the STOP names the second and
    carries that flag."""

    def make():
        return kit.Script(kit.cue("A"), kit.cue("B"), _acts("off-A", "disable", A))

    _load(ctrl, make)
    _run_and_stop(ctrl, lambda: _report(ctrl, A, False))
    beside = _sent(ctrl, "stop")[-1][2]
    assert beside["standby"] == B and _flags(ctrl) == {"A": [1, False]}


def test_a_stop_whose_flags_cannot_be_made_goes_out_without_them(ctrl, caplog):
    _load(ctrl, _aimed)
    ctrl.go_script(None)
    with (
        patch.object(ctrl, "_stop_flags", side_effect=RuntimeError("no")),
        caplog.at_level(logging.ERROR),
    ):
        ctrl.stop_script("stop")
    assert set(_sent(ctrl, "stop")[-1][2]) == {"standby", "load"}
    assert ctrl.get_status("running") == "no" and ctrl._toggle_n == {}
    assert len(_lines(caplog, logging.ERROR, "STOP: the flags")) == 1


# ---------------------------------------------------------------------------
# E9: a load, an unload, a GO and a STOP against one another
# ---------------------------------------------------------------------------


def test_a_go_first_refuses_the_load_and_the_unload(ctrl):
    _load(ctrl)
    ctrl.go_script(None)
    before = len(_sent(ctrl))
    assert _load(ctrl, arm=False) is False
    with pytest.raises(RuntimeError, match="Cannot unload while running"):
        ctrl.unload_project("")
    assert ctrl.get_status("running") == "yes" and ctrl.get_status("armed") == "yes"
    assert ctrl.tc.playing and len(_sent(ctrl)) == before
    assert ctrl._standby is ctrl.script.find(B)


@pytest.mark.parametrize("first", ["load", "unload"])
def test_a_go_behind_the_first_hold_of_a_load_or_an_unload_is_refused(ctrl, first):
    _load(ctrl)
    went = []

    def go():
        went.append(ctrl.go_script(None))

    if first == "load":
        _load(ctrl, at_read=go)
    else:
        with patch.object(ctrl, "_unload_project_run", side_effect=go):
            ctrl.unload_project("")
    assert went == [None]
    assert _sent(ctrl, "go") == []
    assert ctrl.get_status("running") != "yes"


def test_a_stop_closes_go_until_the_nodes_report_again(ctrl):
    _load(ctrl)
    ctrl.go_script(None)
    ctrl.stop_script("stop")
    assert ctrl.get_status("armed") == "no" and not ctrl.tc.playing
    assert ctrl.go_script(None) is None
    assert len(_sent(ctrl, "go")) == 1
    _armed(ctrl, OWN)
    assert ctrl.get_status("armed") == "yes" and ctrl.tc.playing
    assert ctrl.go_script(None) is True


def test_a_stop_during_a_load_stops_nothing(ctrl):
    _load(ctrl)
    stopped = []
    _load(ctrl, at_probe=lambda: stopped.append(ctrl.stop_script("stop")))
    assert stopped == [None]
    assert _sent(ctrl, "stop") == []
    assert ctrl.get_status("armed") == "yes"


def _editor_replies(ctrl):
    return [
        c.args[0] for c in ctrl.communications_thread.reply_to_editor.call_args_list
    ]


@pytest.mark.parametrize(
    "deploy_only, action", [(False, "project_ready"), (True, "project_deploy")]
)
def test_a_load_refused_while_a_show_runs_answers_the_editor_once(
    ctrl, deploy_only, action, caplog
):
    """Before: no reply, and the editor reported a timeout 25 s later."""
    _load(ctrl)
    ctrl.go_script(None)
    token, before = _token(ctrl), len(_sent(ctrl))
    ctrl.set_editor_request("request-7")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        result = ctrl.load_project("copy", context="ctx", deploy_only=deploy_only)
    sentence = "Cannot load project copy while running. Stop playback first."
    assert result is False
    assert _editor_replies(ctrl) == [
        {
            "type": "error",
            "value": sentence,
            "action_uuid": "request-7",
            "action": action,
        }
    ]
    assert ctrl.get_editor_request() == ""
    assert _lines(caplog, logging.WARNING) == [sentence]
    assert _lines(caplog, logging.ERROR) == []
    # nothing cleared, closed or sent
    assert (_token(ctrl), len(_sent(ctrl))) == (token, before)
    assert ctrl.get_status("armed") == "yes" and ctrl.get_status("load") == "show"
    assert ctrl.get_status("nextcue") == B and ctrl.tc.playing


def test_a_load_refused_over_osc_answers_nobody_and_keeps_the_editors_request(
    ctrl, caplog
):
    _load(ctrl)
    ctrl.go_script(None)
    ctrl.set_editor_request("request-7")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert ctrl.deploy_project("copy") is None
    assert _editor_replies(ctrl) == []
    assert ctrl.get_editor_request() == "request-7"
    assert _lines(caplog, logging.WARNING) == [
        "Cannot load project copy while running. Stop playback first."
    ]


@pytest.mark.parametrize("second", ["editor", "osc"])
def test_a_second_load_during_a_load_is_refused(ctrl, second, caplog):
    """The editor's against an OSC load held in its work, and the reverse."""
    results = []

    def other():
        if second == "editor":
            ctrl.set_editor_request("request-2")
            results.append(ctrl.load_project("copy", context="ctx"))
        else:
            results.append(ctrl.load_project("copy"))

    ctrl.set_editor_request("" if second == "editor" else "request-1")
    with caplog.at_level(logging.WARNING):
        assert _load(ctrl, at_read=other) is True
    sentence = "Cannot load project copy: another load or unload is in progress."
    assert results == [False]
    assert _lines(caplog, logging.WARNING, "Cannot load") == [sentence]
    assert ctrl.get_status("load") == "show" and len(_sent(ctrl, "load")) == 1
    if second == "editor":
        assert _editor_replies(ctrl) == [
            {
                "type": "error",
                "value": sentence,
                "action_uuid": "request-2",
                "action": "project_ready",
            }
        ]
    else:
        assert _editor_replies(ctrl) == []
        assert ctrl.get_editor_request() == "request-1"


def test_an_unload_during_a_load_raises_and_the_load_goes_on(ctrl):
    raised = []

    def unload():
        with pytest.raises(RuntimeError) as error:
            ctrl.unload_project("")
        raised.append(str(error.value))

    assert _load(ctrl, at_read=unload) is True
    assert raised == ["Cannot unload while a load or an unload is in progress."]
    assert ctrl.get_status("load") == "show" and _sent(ctrl, "unload") == []
    assert ctrl._load_run is None


def test_a_load_and_an_unload_during_an_unloads_cleanup_are_refused(ctrl, caplog):
    """The marker stays through the cleanup. Before: the load was taken,
    the nodes read it, and the cleanup then wiped it on the controller."""
    _load(ctrl)
    results = []
    cleanup = ctrl._unload_project_run

    def held():
        with _reading(ctrl, _abc()):
            results.append(ctrl.load_project("copy"))
        with pytest.raises(RuntimeError) as error:
            ctrl.unload_project("")
        results.append(str(error.value))
        return cleanup()

    with (
        patch.object(ctrl, "_unload_project_run", held),
        caplog.at_level(logging.WARNING),
    ):
        assert ctrl.unload_project("") is True
    assert [name for name, _, _ in _sent(ctrl)] == ["load", "unload"]
    assert results == [False, "Cannot unload while a load or an unload is in progress."]
    assert _lines(caplog, logging.WARNING, "Cannot load") == [
        "Cannot load project copy: another load or unload is in progress."
    ]
    assert ctrl.script is None and ctrl.get_status("load") == ""
    assert ctrl._load_token is None and ctrl._load_run is None
    assert _load(ctrl, project="copy") is True  # and the next load is taken


def test_a_load_is_taken_after_an_unload_whose_hold_raised(ctrl):
    """The marker does not outlive an unload that failed."""
    _load(ctrl)
    with (
        patch.object(
            ctrl, "_forward_command_to_nodes", side_effect=RuntimeError("bus")
        ),
        pytest.raises(RuntimeError, match="bus"),
    ):
        ctrl.unload_project("")
    assert ctrl._load_run is None
    assert _load(ctrl, project="copy") is True
    assert ctrl.get_status("load") == "copy"


def test_a_load_is_taken_after_a_load_whose_hold_raised(ctrl):
    with (
        patch.object(ctrl, "_close_go", side_effect=RuntimeError("hold")),
        pytest.raises(RuntimeError, match="hold"),
    ):
        ctrl.load_project("show")
    assert ctrl._load_run is None
    assert _load(ctrl) is True


def test_a_load_that_fails_clears_its_marker(ctrl):
    def fail():
        raise ValueError("bad script")

    assert _load(ctrl, at_read=fail) is False
    assert ctrl._load_run is None
    assert _load(ctrl) is True


def test_the_standby_lock_makes_decide_write_and_queue_one_step(ctrl):
    """A GO and a selection on two threads: the selection is wholly before
    the GO (the GO names it) or wholly after it (it follows the GO on the
    bus), never the GO naming one cue and the bus order saying another."""
    _load(ctrl)
    for _ in range(200):
        ctrl._setnextcue_handler(A)
        ctrl.set_status("armed", "yes")
        del ctrl.forwarded[:]
        threads = [
            threading.Thread(target=ctrl.go_script, args=(None,)),
            threading.Thread(target=ctrl._setnextcue_handler, args=(C,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        order = [(name, value) for name, value, _ in _sent(ctrl)]
        go = next(value for name, value in order if name == "go")
        if order[0][0] == "setnextcue":
            assert (go["cue"], ctrl.get_status("nextcue")) == (C, "")
        else:
            assert (go["cue"], go["next"]) == (A, B)
            assert ctrl.get_status("nextcue") == C


# ---------------------------------------------------------------------------
# E8: ``armed`` and the timecode
# ---------------------------------------------------------------------------


def test_go_opens_when_every_required_node_has_reported_the_load_held(ctrl):
    _load(ctrl, nodes=(OWN, "other"), arm=False)
    assert ctrl.get_status("armed") == "no" and ctrl.tc.playing
    _armed(ctrl, OWN)
    assert ctrl.get_status("armed") == "no"
    _armed(ctrl, "other")
    assert ctrl.get_status("armed") == "yes"
    assert (ctrl.tc.playing, ctrl.tc.paused, ctrl.opened) == (True, 0, [True])


def test_e8_the_re_arm_reports_of_a_stop_do_not_open_go_for_the_next_load(ctrl):
    """A STOP, then a load while the nodes still re-arm: their reports
    arrive in the load's cluster probe. Before: they were counted for the
    new load, GO opened before the nodes had read it, and the second start
    paused the timecode."""
    _load(ctrl, nodes=(OWN, "other"))
    earlier = _token(ctrl)
    ctrl.go_script(None)
    ctrl.stop_script("stop")
    seen = {}

    def late_reports():
        _armed(ctrl, OWN, "other", token=earlier)
        seen["armed"] = ctrl.get_status("armed")

    _load(ctrl, nodes=(OWN, "other"), arm=False, at_probe=late_reports)
    assert seen == {"armed": "no"}
    assert ctrl.get_status("armed") == "no"
    assert (ctrl.tc.playing, ctrl.tc.paused) == (True, 0)
    _armed(ctrl, OWN, "other")
    assert ctrl.get_status("armed") == "yes"
    assert (ctrl.tc.playing, ctrl.tc.paused) == (True, 0)
    assert ctrl.opened == [True, True]


def test_e8_the_reports_of_one_load_do_not_open_go_for_the_next(ctrl):
    _load(ctrl, nodes=(OWN, "other"), arm=False)
    earlier = _token(ctrl)
    _load(
        ctrl,
        nodes=(OWN, "other"),
        arm=False,
        at_probe=lambda: _armed(ctrl, OWN, "other", token=earlier),
    )
    assert ctrl.get_status("armed") == "no"
    assert (ctrl.tc.playing, ctrl.tc.paused) == (True, 0)
    _armed(ctrl, OWN, "other")
    assert ctrl.get_status("armed") == "yes" and ctrl.opened == [True]


def test_a_report_with_no_token_counts_as_before(ctrl):
    """An older node."""
    _load(ctrl, nodes=(OWN, "other"), arm=False)
    _armed(ctrl, OWN, "other", token=None)
    assert ctrl.get_status("armed") == "yes"
    assert (ctrl.tc.playing, ctrl.tc.paused, ctrl.opened) == (True, 0, [True])


def test_a_report_after_an_unload_opens_nothing(ctrl):
    _load(ctrl)
    earlier = ctrl._load_token
    ctrl.unload_project("")
    _armed(ctrl, OWN, token=earlier)
    assert ctrl.get_status("armed") == "no" and not ctrl.tc.playing


def test_an_older_nodes_report_opens_nothing_while_no_load_is_held(ctrl):
    """It names no load: during a load's read, and during an unload's
    cleanup, when the nodes of the load before are still the known ones."""
    seen = []

    def report(*args, **kwargs):
        _armed(ctrl, OWN, token=None)
        seen.append((ctrl.get_status("armed"), ctrl.tc.playing))

    _load(ctrl)
    _load(ctrl, project="copy", at_read=report)
    with patch.object(ctrl, "reset_script", report):
        ctrl.unload_project("")
    assert seen == [("no", False), ("no", False)]


def test_the_timecode_is_never_stopped_while_a_show_runs(ctrl):
    """A load, an unload and a second GO against a running show."""
    _load(ctrl)
    ctrl.go_script(None)
    _load(ctrl, arm=False)
    with pytest.raises(RuntimeError):
        ctrl.unload_project("")
    ctrl.go_script(None)
    assert (ctrl.tc.playing, ctrl.tc.paused) == (True, 0)
    assert ctrl.get_status("running") == "yes"
