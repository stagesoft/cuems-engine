# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A `stop` action ends the run of its target that it found, on every node and
every time (1amfwm7qc43).

Plan: cuems-RELATIONS `Plans/2026-12-28-stop-action-newer-start-1amfwm7qc43.md`,
AC2 and AC3. Two defects: the `stop` waited 0.1 s and then unloaded its target
without looking whether a `play` had started it meanwhile; and the mark it
leaves on another node's cue was never taken back, so the next `stop` of that
cue answered "Already stopped" and let this node's cues behind it play.

The stage is the one of test_stop_ends_the_run.py: a real CueHandler, the
players stubbed, go() starting no thread.
"""

import copy
import re
import sys

import pytest
from cuemsutils.cues import AudioCue, CueList, DmxCue, VideoCue

from cuemsengine.cues import chain_pass
from tests.chain_sim.driver import run_scenario
from tests.test_chain_scenarios import BY_ID
from tests.test_stop_ends_the_run import no_toggles  # noqa: F401
from tests.test_stop_ends_the_run import quiet  # noqa: F401
from tests.test_stop_ends_the_run import (
    AH,
    START,
    _action,
    _cue,
    _dmx,
    _Stage,
    _tracer,
)

KINDS = {
    "audio": lambda **kw: _cue("T", AudioCue, **kw),
    "video": lambda **kw: _cue("T", VideoCue, **kw),
    "DMX": lambda **kw: _dmx("T", **kw),
    "list": lambda **kw: _cue("T", CueList, **kw),
    "list of videos": lambda **kw: _cue("T", CueList, **kw),
}


class _Client:
    """The videocomposer's client: what is sent to it."""

    remote_port = 1

    def __init__(self):
        self.sent = []

    def set_value(self, path, value):
        self.sent.append((path, value))

    def __getattr__(self, name):
        return lambda *a, **k: None

    @property
    def hidden(self):
        return ("/videocomposer/layer/layer/visible", 0) in self.sent

    def hides(self, name):
        return (f"/videocomposer/layer/{name}/visible", 0) in self.sent


class _Stopped(_Stage):
    """T on this node, N behind it in its chain, and a `stop` action on T."""

    def __init__(self, kind="audio", playing=True, pre=0, action="stop"):
        n = self.n = _cue("N", pre=400)
        t = self.t = KINDS[kind](pre=pre, post_go="go", target=n)
        inside = []
        if kind == "list":
            inside = t.contents = [_cue("child", pre=0)]
        elif kind == "list of videos":
            inside = t.contents = [_cue(c, VideoCue, pre=0) for c in ("child", "B")]
        self.inside = inside
        t._osc = self.client = _Client()
        for c in inside:
            c._osc, c._layer_ids = self.client, [c.name]
        k = self.k = _action(action, t, pre=0)
        super().__init__(k, t, n, *inside)
        self.playing = playing
        self.new = None

    def start(self, on_stage=False):
        """A GO of T, its chain unrolled, as its thread would."""
        assert self.ch.go(self.t, self.mtc, self.mtc.now) is not None
        self.ch.go(self.n, self.mtc, self.mtc.now, pass_=self.t._pass)
        self.t._revealed = on_stage
        if self.inside and on_stage:
            # The list's own setup and reveal: its child is on stage with it.
            self.ch._mark_cuelist_child(self.t, self.t._go_generation)
            if self.t._marked_child is not None:
                self.t._marked_child._revealed = True

    def start_again(self, on_stage=True):
        self.start(on_stage)
        self.client.sent.clear()
        self.new = self.t._pass, self.t._go_generation, self.n._go_generation
        # Unloaded already: its own thread arms it again, late (D1, a known
        # limit).
        self.too_late = not self.t.loaded

    def act(self, when=None, trace=None):
        """The `stop` action, with ``when()`` run in its 0.1 s."""
        for p in self.patches:
            p.start()
        try:
            if self.playing:
                self.start(on_stage=True)
            self.effects.clear()
            wait = AH.time.sleep

            def sleep(seconds):
                if when is not None:
                    when()
                wait(seconds)

            AH.time.sleep = sleep
            handler = AH._ACTION_HANDLERS[self.k.action_type]
            if trace is None:
                self.result = handler(self.ch, self.k, self.t, self.mtc, self.mtc.now)
            else:
                trace(lambda: handler(self.ch, self.k, self.t, self.mtc, START))
        finally:
            for p in reversed(self.patches):
                p.stop()
        return self

    def wrong(self):
        """What is not as the new start left it."""
        t, n = self.t, self.n
        run, t_gen, n_gen = self.new
        checks = {
            "T unloaded": self.too_late
            or (("released", "T") not in self.effects and t.loaded),
            "its child unloaded": ("released", "child") not in self.effects,
            "T stopped": t._playing and not t._stop_requested,
            "T taken": t._pass is run and t._go_generation == t_gen,
            "N stopped": n._playing and not n._stop_requested,
            "N taken": n._pass is run and n._go_generation == n_gen,
        }
        return [name for name, right in checks.items() if not right]


# ---------------------------------------------------------------------------
# a start of the target after the stop's mark
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("playing", (True, False), ids=("playing", "armed"))
@pytest.mark.parametrize("kind", KINDS)
def test_a_start_in_the_stops_wait_is_left_alone(kind, playing):
    stage = _Stopped(kind, playing)
    stage.act(when=stage.start_again)
    assert stage.wrong() == []
    assert stage.result["status"] == "applied"


@pytest.mark.parametrize("kind", KINDS)
def test_a_stop_alone_still_unloads_and_cancels(kind):
    stage = _Stopped(kind).act()
    assert ("released", "T") in stage.effects and not stage.t.loaded
    assert not stage.t._playing and stage.n._stop_requested


@pytest.mark.parametrize("action", ("stop", "pause", "fade_out"))
def test_a_start_at_every_line_of_the_action(action, quiet):  # noqa: F811
    """The start is put where the action holds no lock, line by line: before
    its mark it is stopped with the rest, after it nothing is touched, but for
    a cue whose unloading has begun."""
    seen = {}
    first = _Stopped(action=action)
    first.act(trace=lambda run: _traced(first, run, lambda at: seen.setdefault(at)))
    assert len(seen) > 10, "the trace saw nothing"
    wrong, after = [], 0
    for point in seen:
        chain_pass.forget()
        stage = _Stopped(action=action)
        marked = []

        def on_line(_):
            if stage.new is None:
                marked.append(stage.t._stop_requested)
                stage.start_again()

        stage.act(trace=lambda run: _traced(stage, run, on_line, point))
        if stage.new is None:
            wrong.append((point[:2], "not reached"))
        elif marked[0]:
            after += 1
            if stage.wrong():
                wrong.append((point[:2], stage.wrong()))
    assert after > 5, "no start came after the mark"
    assert not wrong, f"{len(wrong)} lines: " + "\n".join(map(str, wrong[:12]))


def _traced(stage, run, on_line, only=None):
    before = sys.gettrace()
    sys.settrace(_tracer(stage, on_line, only))
    try:
        run()
    finally:
        sys.settrace(before)


# ---------------------------------------------------------------------------
# the picture of the run that was stopped
# ---------------------------------------------------------------------------


def test_the_old_picture_does_not_wait_for_a_later_start():
    """T starts again with a prewait: the stop takes the old picture away."""
    stage = _Stopped("video", pre=5000)
    stage.act(when=lambda: stage.start_again(on_stage=False))
    assert stage.wrong() == [] and stage.client.hidden


@pytest.mark.parametrize("on_stage", (True, False), ids=("on stage", "due now"))
def test_no_black_flash_when_it_starts_at_once(on_stage):
    stage = _Stopped("video")
    stage.act(when=lambda: stage.start_again(on_stage))
    assert stage.wrong() == [] and not stage.client.hidden


def test_a_run_that_will_be_silent_does_not_keep_the_old_picture():
    """T is disabled while it plays, which does not stop it; then it is stopped
    and started again: its new run shows nothing, so nothing may stay."""
    stage = _Stopped("video")

    def disabled_and_started():
        stage.t.enabled = False
        stage.start_again(on_stage=False)

    stage.act(when=disabled_and_started)
    assert stage.t._thread_silent and stage.client.hidden


def _list_stopped_and_started(before=lambda stage: None, pre=0, on_stage=False):
    """A list with its first video on stage is stopped and started again."""
    stage = _Stopped("list of videos", pre=pre)

    def again():
        before(stage)
        stage.start_again(on_stage)

    stage.act(when=again)
    assert "T unloaded" not in stage.wrong()
    return stage.client


def test_a_lists_old_picture_does_not_wait_for_a_later_start():
    """A list has no picture: the one of the stopped run is its child's."""
    client = _list_stopped_and_started(pre=5000)
    assert client.hides("child") and not client.hides("B")


@pytest.mark.parametrize("on_stage", (True, False), ids=("on stage", "due now"))
def test_no_black_flash_when_a_list_starts_at_once(on_stage):
    client = _list_stopped_and_started(on_stage=on_stage)
    assert not client.hides("child") and not client.hides("B")


@pytest.mark.parametrize("on_stage", (True, False), ids=("on stage", "due now"))
@pytest.mark.parametrize("off", ("the list", "its child"))
def test_a_lists_old_picture_goes_if_the_new_run_does_not_show_it(off, on_stage):
    """Disabled while on stage, which does not stop it: the new run shows
    nothing, or the next child, B."""

    def disabled(stage):
        (stage.t if off == "the list" else stage.inside[0]).enabled = False

    client = _list_stopped_and_started(disabled, on_stage=on_stage)
    assert client.hides("child") and not client.hides("B")


def test_a_child_started_on_its_own_keeps_its_picture():
    """The child has a GO of its own since the stop: it is not the list's."""

    def its_own_go(stage):
        assert stage.ch.go(stage.inside[0], stage.mtc, stage.mtc.now) is not None

    assert not _list_stopped_and_started(its_own_go, pre=5000).hides("child")


# ---------------------------------------------------------------------------
# a target of another node
# ---------------------------------------------------------------------------


def _cancelled_on_n2(action, again):
    """S45 (A on n1; B, +30 s, and C behind it on n2; K stops A at +5 s), then
    the same once more after ``again``: n2's answers, and what it started."""
    sc = copy.deepcopy(BY_ID["S45"])
    sc["events"] = [
        ["go", "A", 100000.0],
        ["go", "K", 105000.0],
        *again,
        ["go", "A", 120000.0],
        ["go", "K", 125000.0],
    ]
    sc["until_s"] = 90.0
    next(c for c in sc["script"] if c["name"] == "K")["action"] = action
    n2 = run_scenario(sc)["n2"]
    names = {v: k for k, v in n2["ids"].items()}
    lines = [m for _, _, m in n2["journal"]]
    said = [m.split(": ", 1)[1] for m in lines if m.startswith(f"Action {action} on")]
    shown = [re.match(r"Cue (\S+) revealed at mtc", m) for m in lines]
    started = [names.get(m.group(1)) for m in shown if m]
    return said, sorted(n for n in started if n in ("B", "C"))


@pytest.mark.parametrize("action", ("stop", "pause"))
@pytest.mark.parametrize(
    "again", ([["stop_all", 110000.0]], []), ids=("a STOP between", "no STOP")
)
def test_another_nodes_cue_is_stopped_every_time(action, again):
    assert _cancelled_on_n2(action, again) == (["applied", "applied"], [])
