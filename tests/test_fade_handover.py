# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""The hand-over of an Auto follow on a FadeCue (1amfwm7qc40, 1amfwm7qcam).

Plan: cuems-RELATIONS `Plans/2026-12-28-auto-follow-handover-end-1amfwm7qc40.md`,
rev 11, AC2, AC3 and AC5.

- the end of a fade is its start plus its duration on every node, done or not;
- whether its target is on is one answer on every node: a target switched off
  after its last round was decided is on until its next round;
- off: no length, the next cue comes at the fade's start; a target that is on
  stage on this node is faded all the same.

The real go_threaded, run_cue, reveal_cue, loop_cue and action handler on a
clock of their own; the players and the gradient client are stubbed.
"""

import sys
from threading import Lock
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cuemsutils.cues import ActionCue, AudioCue, CueList
from cuemsutils.cues.FadeCue import FadeCue
from cuemsutils.tools.CTimecode import CTimecode

import cuemsengine.cues.ActionHandler  # noqa: F401
import cuemsengine.cues.CueHandler  # noqa: F401
import cuemsengine.cues.loop_cue  # noqa: F401
import cuemsengine.cues.run_cue  # noqa: F401
from cuemsengine.cues import chain_pass
from tests.test_dispatch_reorder import _ch, _FakeMtc

# The package exports functions under the names of these modules.
AH = sys.modules["cuemsengine.cues.ActionHandler"]
CH = sys.modules["cuemsengine.cues.CueHandler"]
LC = sys.modules["cuemsengine.cues.loop_cue"]
RC = sys.modules["cuemsengine.cues.run_cue"]

W = chain_pass.W_MS
START = 10_000.0
LENGTH = 3_000.0


@pytest.fixture(autouse=True)
def no_toggles():
    chain_pass.forget()
    yield
    chain_pass.forget()


def _target(here=True, on_stage=True, enabled=True):
    """The target of the fade: ``here``, on the node that owns it."""
    t = AudioCue()
    t.enabled = enabled
    t.post_go = "pause"
    t._local = here
    t.loaded = here
    t._playing = t._revealed = here and on_stage
    t._superseded_playing = False
    t._stop_requested = False
    t._go_generation = 1
    t._osc = MagicMock()
    t._osc.remote_port = 1
    t._osc.get_value_if_set.return_value = 1.0
    return t


def _fade(target, duration="00:00:03.000"):
    f = FadeCue(
        {
            "action_target": str(target.id) if target is not None else "gone",
            "target_value": 20,
            "duration": duration,
            "curve_type": "linear",
        }
    )
    f._action_target_object = target
    f.enabled = True
    f.post_go = "go_at_end"
    f._target_object = SimpleNamespace(id="N", _go_generation=0)
    f._local = f.loaded = True
    f._stop_requested = f._revealed = False
    f._go_generation = 1
    return f


def _round(ch, cue, anchor, root=0):
    """A pass of ``cue`` alone, as go() mints it on every node."""
    with ch._lock:
        return ch._mint_pass_locked([(cue, float(anchor))], float(anchor), root)


def _new_ch():
    ch = _ch()
    ch._lock = Lock()
    ch._chain_epoch = 0
    ch.go_from = MagicMock(return_value=None)
    ch._follow = MagicMock()
    ch._follow.stop_pending = False
    ch._follow.run_seq = 1
    ch._follow.pending_instants.return_value = []
    return ch


def _run(ch, cue, start=START, client=True, send=None, build=None):
    """One pass of ``cue`` from its dispatch to its hand-over."""
    mtc = _FakeMtc(start)
    gradient = MagicMock()
    if send is not None:
        gradient.send_fade.side_effect = send
    p = _round(ch, cue, start)
    results = []
    act = AH.ACTION_HANDLER.execute_action

    def execute(*a, **k):
        results.append(act(*a, **k))
        return results[-1]

    patches = [
        patch.object(CH, "sleep", side_effect=mtc.advance),
        patch.object(LC, "sleep", side_effect=mtc.advance),
        patch.object(
            AH.PLAYER_HANDLER,
            "get_gradient_client",
            return_value=gradient if client else None,
        ),
        patch.object(AH.ACTION_HANDLER, "execute_action", side_effect=execute),
        patch.object(AH.ACTION_HANDLER, "_cue_handler", ch),
    ]
    if build is not None:
        patches.append(patch.object(AH, "_build_fade_payload", side_effect=build))
    for x in patches:
        x.start()
    try:
        ch.go_threaded(cue, mtc, float(start), 1, p)
    finally:
        for x in patches:
            x.stop()
    seed = ch.go_from.call_args.args[2] if ch.go_from.called else None
    return SimpleNamespace(
        handover=None if seed is None else seed - start,
        ended=mtc.now - start,
        sent=gradient.send_fade.call_count,
        result=results[0] if results else None,
    )


# ---------------------------------------------------------------------------
# the end of a fade (AC2)
# ---------------------------------------------------------------------------


class TestTheEndIsTheSameEverywhere:
    def test_on_the_targets_node(self):
        out = _run(_new_ch(), _fade(_target()))
        assert (out.handover, out.sent) == (LENGTH, 1)
        assert out.result["status"] == "applied"

    def test_on_a_node_without_the_target(self):
        out = _run(_new_ch(), _fade(_target(here=False)))
        assert (out.handover, out.sent) == (LENGTH, 0)
        assert out.ended >= LENGTH

    def test_the_target_is_not_loaded(self):
        t = _target(on_stage=False)
        t.loaded = False
        out = _run(_new_ch(), _fade(t))
        assert out.result["reason"] == "Target is not loaded"
        assert out.handover == LENGTH

    def test_no_gradient_client(self):
        out = _run(_new_ch(), _fade(_target()), client=False)
        assert out.result["status"] == "failed"
        assert out.handover == LENGTH

    def test_the_send_fails(self):
        out = _run(_new_ch(), _fade(_target()), send=OSError("x"))
        assert out.result["status"] == "failed"
        assert out.handover == LENGTH

    def test_the_payload_cannot_be_built(self):
        """A video with no layer, for one."""
        out = _run(_new_ch(), _fade(_target()), build=ValueError("no layer"))
        assert out.result["reason"] == "no layer"
        assert out.handover == LENGTH

    def test_no_target_at_all(self):
        out = _run(_new_ch(), _fade(None))
        assert out.result["status"] == "rejected"
        assert out.handover == LENGTH

    @pytest.mark.parametrize("end_s", (5, 63))
    def test_the_end_of_an_earlier_go_is_not_used(self, end_s):
        f = _fade(_target(here=False))
        f._end_mtc = CTimecode(framerate=25, start_seconds=end_s)
        assert _run(_new_ch(), f).handover == LENGTH

    def test_the_postwait_comes_after_it(self):
        f = _fade(_target(here=False))
        f.postwait = "00:00:01.000"
        assert _run(_new_ch(), f).handover == LENGTH + 1000

    def test_no_duration_no_length(self):
        f = _fade(_target(here=False))
        dict.__setitem__(f, "duration", None)
        out = _run(_new_ch(), f)
        assert out.handover == 0
        assert out.ended <= 40


def test_the_end_against_the_one_the_handler_wrote():
    """AC3: over 1000 start instants, the end the handler used to write after
    the send, one frame apart at most."""
    f = _fade(_target())
    mtc = _FakeMtc(0)
    for i in range(1000):
        start = START + i * 7.3
        RC.run_cue(f, mtc, start)
        old = CTimecode(
            framerate=25, start_seconds=int(start) / 1000.0
        ) + f.duration.return_in_other_framerate(25)
        new = f._end_mtc.milliseconds_exact
        assert abs(new - old.milliseconds_exact) <= 40
        assert abs(new - (start + LENGTH)) <= 40


# ---------------------------------------------------------------------------
# is the target on? (AC5)
# ---------------------------------------------------------------------------


@pytest.fixture(params=(True, False), ids=("owner", "other node"))
def here(request):
    return request.param


class TestATargetSwitchedOff:
    """The hand-over is the same on the owner and on another node; the owner
    alone sends the fade."""

    def _go(self, here, off_at, how="ui", started=START - 5000, **target):
        """A fade at START on a target started at ``started`` and switched off
        at ``off_at``."""
        ch = _new_ch()
        t = _target(here=here, **target)
        if started is not None:
            _round(ch, t, started)
        if how == "ui":
            chain_pass.ui_toggle(t, False, off_at, off_at, 1)
        else:
            chain_pass.action_toggle(t, False, off_at)
        return _run(ch, _fade(t))

    @pytest.mark.parametrize("how", ("ui", "action"))
    def test_while_it_plays_it_is_faded(self, here, how):
        out = self._go(here, START - 2000, how)
        assert out.handover == LENGTH
        assert out.sent == int(here)

    def test_after_it_ended_the_fade_keeps_its_length(self, here):
        """D4: it is on until it starts again, also after its end."""
        out = self._go(here, START - 2000, on_stage=False)
        assert out.handover == LENGTH

    @pytest.mark.parametrize("how", ("ui", "action"))
    def test_before_its_start_the_fade_is_refused_at_once(self, here, how):
        out = self._go(here, START - 7000, how, on_stage=False)
        assert out.handover == 0
        assert out.ended <= 40
        assert out.sent == 0
        assert out.result["reason"] == "Target is disabled"

    def test_never_started(self, here):
        out = self._go(here, START - 2000, started=None, on_stage=False)
        assert (out.handover, out.sent) == (0, 0)

    def test_disabled_in_the_script(self, here):
        ch = _new_ch()
        t = _target(here=here, on_stage=False, enabled=False)
        _round(ch, t, START - 5000)
        out = _run(ch, _fade(t))
        assert (out.handover, out.sent) == (0, 0)

    def test_switched_on_again_counts_from_then(self, here):
        ch = _new_ch()
        t = _target(here=here)
        _round(ch, t, START - 5000)
        chain_pass.ui_toggle(t, False, START - 7000, START - 7000, 1)
        chain_pass.ui_toggle(t, True, START - 4000, START - 4000, 2)
        assert _run(ch, _fade(t)).handover == LENGTH

    def test_after_a_stop_its_round_is_over(self, here):
        ch = _new_ch()
        t = _target(here=here)
        _round(ch, t, START - 5000)
        chain_pass.ui_toggle(t, False, START - 3000, START - 3000, 1)
        ch.stop_all_cues()
        t._playing = t._revealed = t._stop_requested = False
        out = _run(ch, _fade(t))
        assert (out.handover, out.sent) == (0, 0)

    def test_the_records_folded_since_change_nothing(self, here):
        ch = _new_ch()
        t = _target(here=here)
        _round(ch, t, START - 5000)
        chain_pass.ui_toggle(t, False, START - 3000, START - 3000, 1)
        assert chain_pass.retire(START - 1000) == 1
        out = _run(ch, _fade(t))
        assert (out.handover, out.sent) == (LENGTH, int(here))

    @pytest.mark.parametrize("before", (1100, 990, 600, 400, 10))
    def test_two_owners_decide_w_before_the_start(self, here, before):
        """Switched off ``before`` ms before the target's start, prewait 2 s:
        what a cue with two owners did at start - W is what the fade reads."""
        ch = _new_ch()
        t = _target(here=here)
        t.prewait = "00:00:02.000"
        start = START - 5000
        _round(ch, t, start - 2000)
        chain_pass.ui_toggle(t, False, start - before, start - before, 1)
        plays = chain_pass.common_enabled(t, start - W, 0)
        assert plays is (before < 2 * W)
        t._playing = t._revealed = here and plays
        out = _run(ch, _fade(t))
        assert out.handover == (LENGTH if plays else 0)
        assert out.sent == int(here and plays)

    @pytest.mark.parametrize("heard", ("before", "after"))
    def test_a_newer_go_for_later_than_the_fade(self, here, heard):
        """External review of rev 9, finding 1: the GO is heard before the fade
        on one node and after it on the other."""
        ch = _new_ch()
        t = _target(here=here)
        _round(ch, t, START - 5000)
        chain_pass.ui_toggle(t, False, START - 3000, START - 3000, 1)
        if heard == "before":
            _round(ch, t, START + 80, root=1)
        out = _run(ch, _fade(t))
        assert (out.handover, out.sent) == (LENGTH, int(here))


class TestADisableActionAtTheInstantTheTargetDecides:
    """Code review, finding 1. A ``disable`` action and the target in one
    pass: the steps of a node run in the order of their instants, then of
    their places in the pass, so the action comes first or second for every
    node, and the target is off or pending."""

    def _go(self, here, pre_ms, action_first=True):
        """GO at the anchor; the action acts there; the target starts
        ``pre_ms`` after it. Then a fade at START."""
        ch = _new_ch()
        t = _target(here=here)
        anchor = START - 5000
        t.prewait = f"00:00:0{pre_ms // 1000}.{pre_ms % 1000:03d}"
        a = ActionCue({"action_type": "disable", "action_target": str(t.id)})
        a._action_target_object = t
        layout = [(a, anchor), (t, anchor)]
        with ch._lock:
            p = ch._mint_pass_locked(
                layout if action_first else layout[::-1], anchor, 0
            )
        # What an owner of a cue with two decides, at its place among the steps.
        order = [(anchor, layout.index((a, anchor)) if action_first else 1, "act")]
        order.append((anchor + pre_ms - W, 1 if action_first else 0, "decide"))
        plays = None
        for _, _, what in sorted(order):
            if what == "act":
                AH._toggle("disable", a, t, _FakeMtc(anchor), anchor)
            else:
                plays = chain_pass.common_enabled(
                    t, max(anchor + pre_ms - W, anchor), p.root_seq
                )
        t._playing = t._revealed = here and plays
        return plays, _run(ch, _fade(t))

    @pytest.mark.parametrize("action_first", (True, False))
    @pytest.mark.parametrize("pre_ms", (0, 300, 499, 500, 501, 2000))
    def test_the_fade_reads_what_the_target_did(self, here, pre_ms, action_first):
        plays, out = self._go(here, pre_ms, action_first)
        assert plays is (pre_ms < W or (pre_ms == W and not action_first))
        assert out.handover == (LENGTH if plays else 0)
        assert out.sent == int(here and plays)


class TestATargetOnStageIsAlwaysFaded:
    def _child(self):
        """A child of a CueList is in no layout: it has no pass."""
        t = _target()
        t.enabled = False
        return t

    def test_a_cuelists_child(self):
        out = _run(_new_ch(), _fade(self._child()))
        assert out.sent == 1
        assert out.handover == 0  # the common answer, as on every node

    def test_a_target_a_newer_go_has_taken(self):
        t = self._child()
        t._revealed, t._superseded_playing = False, True
        assert _run(_new_ch(), _fade(t)).sent == 1

    @pytest.mark.parametrize("mark", ("_follow_committed", "_visible_at_gen"))
    @pytest.mark.parametrize("starts, sent", ((START, 1), (START + 40, 0)))
    def test_a_target_whose_player_starts_by_itself(self, mark, starts, sent):
        """Code review, finding 2: its start is committed and has come; its
        thread marks it revealed at its next poll."""
        t = self._child()
        t._revealed = False
        setattr(t, mark, True if mark == "_follow_committed" else 1)
        t._start_mtc = CTimecode(framerate=25, start_seconds=starts / 1000)
        assert _run(_new_ch(), _fade(t)).sent == sent

    def test_not_one_that_was_stopped(self):
        t = self._child()
        t._stop_requested = True
        assert _run(_new_ch(), _fade(t)).sent == 0


class TestAFadeInsideACueList:
    """It runs in its parent's pass and asks by itself."""

    def _run_child(self, target, ch):
        f = _fade(target)
        parent = CueList({"contents": [f]})
        parent._go_generation = 1
        _round(ch, parent, START)
        gradient = MagicMock()
        with (
            patch.object(AH.ACTION_HANDLER, "_cue_handler", ch),
            patch.object(
                AH.PLAYER_HANDLER, "get_gradient_client", return_value=gradient
            ),
            RC.installed_pass(1, parent),
        ):
            result = AH.ACTION_HANDLER.execute_action(f, _FakeMtc(START), START)
        return result, gradient.send_fade.call_count

    def test_the_target_was_disabled_while_it_plays(self):
        ch, t = _new_ch(), _target()
        _round(ch, t, START - 5000)
        chain_pass.ui_toggle(t, False, START - 2000, START - 2000, 1)
        result, sent = self._run_child(t, ch)
        assert (result["status"], sent) == ("applied", 1)

    def test_the_target_is_off(self):
        ch, t = _new_ch(), _target(on_stage=False, enabled=False)
        result, sent = self._run_child(t, ch)
        assert (result["reason"], sent) == ("Target is disabled", 0)


def test_a_fade_reads_the_toggles_of_its_own_pass():
    """A newer GO, heard on this node only, has written its pass on the fade
    (a later cue of its layout) and not dispatched it yet: this thread still
    counts the toggles its own GO had seen."""
    ch = _new_ch()
    t = _target(here=False)
    f = _fade(t)
    # Sent 200 ms before the fade: it does not count, unless a GO came after.
    chain_pass.ui_toggle(t, False, START - 200, START - 200, 7)

    def step_wait(cue, *a, **k):
        _round(ch, f, START + 100, root=7)

    ch._step_wait = step_wait
    assert _run(ch, f).handover == LENGTH


def test_a_newer_go_of_the_fade_keeps_its_own_end():
    """The old thread reaches its reveal after a newer GO took the cue: it
    must not clear the end the newer pass has set."""
    ch = _new_ch()
    t = _target(here=False, enabled=False)
    f = _fade(t)
    newer = CTimecode(framerate=25, start_seconds=99)

    def step_wait(cue, *a, **k):
        cue._go_generation = 2
        cue._end_mtc = newer

    ch._step_wait = step_wait
    out = _run(ch, f)
    assert out.handover is None
    assert f._end_mtc is newer
