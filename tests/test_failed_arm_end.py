# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A cue whose arm failed hands over when it would have, had it played
(1amfwm7pwmh, scope 1).

Plan: cuems-RELATIONS `Plans/2026-12-28-stop-reaches-unarmed-cues-1amfwm7pwmh.md`,
rev 2, AC2. Up to 0.1.0rc6-15 its end was one pass after its start, whatever
its ``loop``, and an owner whose arm failed did not ask the common question.
The end must be equal, not close: two instants more than 1 ms apart are two
follows (FollowRelay).
"""

import random
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cuemsutils.cues import AudioCue, VideoCue
from cuemsutils.tools.CTimecode import CTimecode
from cuemsutils.tools.media_sidecars import Period

from cuemsengine.cues import chain_pass, loop_mode
from tests.test_stop_ends_the_run import (  # noqa: F401
    START,
    _action,
    _cue,
    _Stage,
    no_toggles,
    quiet,
)

LC = sys.modules["cuemsengine.cues.loop_cue"]
RC = sys.modules["cuemsengine.cues.run_cue"]

W = chain_pass.W_MS
REST = dict(rule="", frames_rule="", vfr=False, size=0, mtime=0, ffprobe="")
SOUND = Period(num=220727, den=44100, rate=44100, real_frames=None, fps=None, **REST)
FILM = Period(num=240240, den=48000, rate=48000, real_frames=115, fps="25/1", **REST)


# ---------------------------------------------------------------------------
# the end after its passes
# ---------------------------------------------------------------------------


def _played_end(cue, start_ms, caps):
    """The end the real setup and loop give the cue where it plays."""
    mtc = SimpleNamespace(
        main_tc=CTimecode(framerate=25, start_seconds=start_ms / 1000)
    )

    def to_the_end(_seconds):
        mtc.main_tc = cue._end_mtc

    players = SimpleNamespace(
        audio_player=lambda c: SimpleNamespace(caps=frozenset()),
        video_caps=caps,
        canvas_ready=lambda *a: True,
        get_audio_mixer=lambda *a: None,
    )
    with (
        patch.object(RC, "PLAYER_HANDLER", players),
        patch.object(RC, "_audio_ports_ok_at_go", return_value=True),
        patch.object(LC, "START_GATE", MagicMock()),
        patch.object(LC, "PLAYER_HANDLER", MagicMock()),
        patch.object(LC, "sleep", side_effect=to_the_end),
    ):
        if isinstance(cue, AudioCue):
            RC.run_audioCue(cue, mtc, start_ms)
            LC.loop_audioCue(cue, mtc)
        else:
            RC._run_videoCue_held(cue, mtc, start_ms, [], {})
            LC.loop_videoCue(cue, mtc)
    return cue._end_mtc.milliseconds_exact


KINDS = {
    "audio, period known": (AudioCue, SOUND, ()),
    "audio, period not known": (AudioCue, None, ()),
    "video, the videocomposer wraps": (VideoCue, FILM, (loop_mode.VC_LOOP_PERIOD,)),
    "video, legacy, period known": (VideoCue, FILM, ()),
    "video, legacy, no period": (VideoCue, None, ()),
}


@pytest.mark.parametrize("loop", (1, 3))
@pytest.mark.parametrize("kind", KINDS)
def test_the_end_is_the_one_of_a_node_where_it_plays(kind, loop, quiet):  # noqa: F811
    cls, period, caps = KINDS[kind]
    rng = random.Random(1)
    for _ in range(300):
        start = rng.uniform(0, 90_000_000)  # up to 25 h
        cue = _cue("A", cls, loop=loop, body="00:00:05.200", _loop_period=period)
        cue._osc = MagicMock()
        cue._go_generation = 1
        mine = loop_mode.end_after(cue, 25, start, loop, caps).milliseconds_exact
        assert mine == pytest.approx(_played_end(cue, start, caps), abs=0.001)


# ---------------------------------------------------------------------------
# its hand-over
# ---------------------------------------------------------------------------


def _run(cue, off_at=None):
    """The instants its follow was announced for and fired at, from its
    start, and what else it did. ``off_at``: the cue is disabled in the UI
    then, from its start."""
    n = _cue("N", pre=0)
    cue.post_go, cue._target_object = "go_at_end", n
    stage = _Stage(cue, n)
    start = START + cue.prewait.milliseconds_exact
    told, fired = [], []
    stage.ch._follow.announce = lambda c, ms, seq: told.append(ms)
    go = stage.ch.go

    def spy(c, mtc, ms=None, *a, **k):
        if c is n:
            fired.append(ms)
        return go(c, mtc, ms, *a, **k)

    stage.ch.go = spy
    advance, left = stage.mtc.advance, [off_at] if off_at is not None else []

    def pass_time(seconds):
        advance(seconds)
        if left and stage.mtc.now >= start + left[0]:
            sent = start + left.pop()
            chain_pass.ui_toggle(cue, False, sent, stage.mtc.now, 5)

    stage.mtc.advance = pass_time
    stage.run()
    return (
        [round(x - start, 3) for x in told],
        [round(x - start, 3) for x in fired],
        stage,
    )


@pytest.mark.parametrize("cls", (AudioCue, VideoCue))
@pytest.mark.parametrize("loop, length", ((1, 200.0), (3, 600.0)))
def test_after_all_its_passes(cls, loop, length):
    told, fired, _ = _run(_cue("A", cls, fails=True, loop=loop))
    assert (told, fired) == ([length], [length])


@pytest.mark.parametrize("post", (0, 80))
def test_with_its_postwait(post):
    told, fired, _ = _run(_cue("A", fails=True, loop=3, post=post))
    assert (told, fired) == ([600.0 + post], [600.0 + post])


@pytest.mark.parametrize("cls", (AudioCue, VideoCue))
def test_an_endless_one_never_does(cls):
    """It holds its place until it is stopped (here a pause, 600 ms on), and
    is not reported finished: the first node that says so marks it finished
    for all."""
    told, fired, stage = _run(_cue("A", cls, fails=True, loop=0, _endless=True))
    assert (told, fired) == ([], [])
    assert stage.mtc.now > START + 600
    assert ("finished", "A") not in stage.effects


def test_no_length_in_its_media():
    """Its end cannot be computed: as before, one pass of what is known."""
    cue = _cue("A", fails=True, loop=3)
    with patch.object(loop_mode, "end_after", side_effect=ValueError("no length")):
        told, fired, _ = _run(cue)
    assert told == fired == [200.0]


class TestSeveralOwners:
    """The owner whose arm failed hands over with the ones where it plays."""

    def _both(self, off_at):
        out = []
        for fails in (False, True):
            chain_pass.forget()
            cue = _cue("A", pre=2000, fails=fails, loop=3, several=True)
            told, fired, _ = _run(cue, off_at)
            out.append((told, fired))
        return out

    def test_on(self):
        plays, failed = self._both(None)
        assert plays == failed == ([600.0], [600.0])

    def test_off_in_time(self):
        plays, failed = self._both(-2 * W - 100)  # it counts W after it was sent
        assert plays == failed == ([0.0], [0.0])

    def test_off_too_late(self):
        plays, failed = self._both(-2 * W + 100)
        assert plays == failed == ([600.0], [600.0])

    def test_it_waits_for_a_disable_due_before(self):
        """The disable action is due before the decision and runs late: its
        step is waited for before this cue gives back its own."""
        cue = _cue("A", pre=2000, fails=True, several=True)
        action = _action("disable", cue, pre=1000)
        stage = _Stage(cue, action)
        order = stage.ch._step_order()
        key = (START + 1000, START, "other pass", 0, 1)
        order.add(key, "the disable")
        asked = []
        real, common = order.wait_turn, stage.ch._common

        def wait_turn(k, *a, **kw):
            if k[0] == START + 2000 - W and order.first_before(k):
                chain_pass.action_toggle(cue, False, START + 1000)
                order.done(key)
            return real(k, *a, **kw)

        def ask(c, due):
            asked.append(common(c, due))
            return asked[-1]

        with (
            patch.object(order, "wait_turn", wait_turn),
            patch.object(stage.ch, "_common", ask, create=True),
        ):
            stage.run()
        assert asked[0] is False
