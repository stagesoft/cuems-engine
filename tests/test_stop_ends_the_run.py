# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A STOP or a load ends every cue of the run, armed or not (1amfwm7pwmh).

Plan: cuems-RELATIONS `Plans/2026-12-28-stop-reaches-unarmed-cues-1amfwm7pwmh.md`,
rev 2, AC3. The rule: before anything a cue's thread does outside its own
player (the next cue, an action, a flag, a disarm, "finished", an
announcement), it checks under CueHandler._lock that its run is still alive,
and acts in that same hold.

``TestAStopAtEveryLine`` does not look for the gaps by hand: it runs a cue's
thread once, notes every line of the engine's cue code it goes through where a
STOP could land (the lock is free), and runs it again once per line with a
STOP put exactly there, the cues armed again and, in the second round, a new
GO. Nothing the old thread does afterwards may show.

Not covered, on purpose: what a thread sends to its own player (the STOP waits
50 ms and then resets every player), and a message to the controller already on
its way out (it would need a field that says which run it is from).
"""

import ast
import logging
import os
import sys
import uuid
from functools import cache
from threading import Lock
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cuemsutils.cues import ActionCue, AudioCue, CueList, VideoCue
from cuemsutils.cues.FadeCue import FadeCue
from cuemsutils.tools.CTimecode import CTimecode

import cuemsengine.cues.ActionHandler  # noqa: F401
import cuemsengine.cues.CueHandler  # noqa: F401
import cuemsengine.cues.loop_cue  # noqa: F401
import cuemsengine.cues.run_cue  # noqa: F401
from cuemsengine.cues import chain_pass
from tests.test_dispatch_reorder import _FakeMtc

# The package exports functions under the names of these modules.
AH = sys.modules["cuemsengine.cues.ActionHandler"]
CH = sys.modules["cuemsengine.cues.CueHandler"]
LC = sys.modules["cuemsengine.cues.loop_cue"]
RC = sys.modules["cuemsengine.cues.run_cue"]

CUES_DIR = os.path.dirname(CH.__file__) + os.sep
START = 10_000.0


@pytest.fixture(autouse=True)
def no_toggles():
    chain_pass.forget()
    yield
    chain_pass.forget()


@pytest.fixture
def quiet():
    """No journal lines: thousands of runs."""
    logging.disable(logging.CRITICAL)
    yield
    logging.disable(logging.NOTSET)


# ---------------------------------------------------------------------------
# the stage
# ---------------------------------------------------------------------------


class _Null:
    """Takes any call and does nothing: thousands of MagicMock are slow."""

    remote_port = 1

    def __getattr__(self, name):
        return lambda *a, **k: None

    def get_value_if_set(self, path):
        return 1.0


def _tc(ms):
    return CTimecode(start_seconds=ms / 1000)


def _cue(name, cls=AudioCue, pre=40, post=0, post_go="pause", target=None, **kw):
    c = cls({"id": str(uuid.uuid4())})
    c.name, c.post_go = name, post_go
    c.enabled = kw.pop("enabled", True)
    c.prewait, c.postwait = _tc(pre), _tc(post)
    if cls in (AudioCue, VideoCue):
        c._layer_ids = []
        c.loop = kw.pop("loop", 1)
        c.media = {
            "file_name": "x",
            "id": "",
            "duration": kw.pop("body", "00:00:00.200"),
            "regions": [],
        }
        c._loop_period = None
    c._target_object = target
    c._local = kw.pop("local", True)
    c._stop_requested = c._revealed = c._playing = False
    c._go_generation = 0
    c._osc = _Null()
    c.loaded = c._local and c.enabled and not kw.get("fails")
    c._fails = kw.pop("fails", False)
    if c._fails:
        c.loaded = False
    c._several = kw.pop("several", False)
    c._endless = kw.pop("_endless", False)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _action(kind, on, **kw):
    a = _cue(f"{kind} action", ActionCue, **kw)
    a.action_type = kind
    if on is not None:
        a.action_target = str(on.id)
    a._action_target_object = on
    return a


def _playing(name="P", **kw):
    """A cue already on stage when the run is watched."""
    c = _cue(name, **kw)
    c._playing = c._revealed = True
    return c


class _Stage:
    """A real CueHandler with the edges of the engine stubbed: ``effects`` is
    what its threads do outside their own player. go() starts no thread: the
    cue watched runs on the test's own thread."""

    def __init__(self, watched, *others):
        self.watched = watched
        self.cues = [watched, *others]
        self.effects = []
        self.mtc = _FakeMtc(START)
        self.stopped_at = None
        self.queue = []
        ch = self.ch = object.__new__(CH.CueHandler)
        ch._lock = Lock()
        ch._armed_cues, ch._armed_cues_set = [], set()
        ch._disarm_epoch = ch._chain_epoch = ch._last_stop_chain_epoch = 0
        ch.communications_thread = comms = _Null()
        comms.remove_cue = lambda i, **k: self.note("finished", i)
        ch._follow = relay = _Null()
        relay.stop_pending, relay.run_seq = False, 1
        relay.pending_instants = lambda: []
        relay.announce = lambda c, *a: self.note("announce", c.id)
        relay.cancel = lambda c, *a: self.note("cancel", c.id)
        ch.arm = self.arm
        ch._arm_ahead = lambda *a, **k: []
        ch._release_cue_resources = lambda c, *a, **k: self.note("released", c.id)
        ch._several_owners = lambda c: bool(c._several)
        ch.wait_for_cue = lambda *a, **k: None
        for c in self.cues:
            if c.loaded:
                self._publish(c)
        gradient = _Null()
        gradient.send_fade = lambda **k: self.note("fade", k["motion_id"])
        stage = self

        class Started:
            """go()'s thread: written down, not run. One that go() had
            committed when the STOP came is run: its run is over and it must
            find out by itself."""

            def __init__(self, target=None, args=(), kwargs=None, **k):
                self.call = (target, args, kwargs or {})
                self.name = "GO"

            def start(self):
                if stage.stopped_at is not None:
                    self.call[0](*self.call[1], **self.call[2])
                    return
                stage.queue.append(self.call)
                stage.note("start", self.call[1][0].id)

        class AtOnce(Started):
            def start(self):
                self.call[0](*self.call[1], **self.call[2])

        def sink(outcome):
            if outcome["status"] == "applied" and outcome["target_id"] is None:
                self.note("stop_project", outcome.get("origin_cue_id"))

        def sleep(seconds):
            self.mtc.advance(seconds)
            if watched._endless and self.mtc.now > START + 600:
                watched._stop_requested = True  # a pause ends an endless one

        player = AH.PLAYER_HANDLER
        self.patches = [
            patch.object(CH, "sleep", sleep),
            patch.object(LC, "sleep", sleep),
            patch.object(AH, "time", SimpleNamespace(sleep=sleep)),
            patch.object(CH, "Thread", Started),
            patch.object(AH.threading, "Thread", AtOnce),
            patch.object(player, "get_gradient_client", lambda: gradient),
            patch.object(player, "live_audio_players", lambda: []),
            patch.object(
                player, "audio_player", lambda c: SimpleNamespace(caps=frozenset())
            ),
            patch.object(player, "get_audio_mixer", lambda *a: None),
            patch.object(RC, "_audio_ports_ok_at_go", lambda *a, **k: True),
            patch.object(LC, "START_GATE", _Null()),
            patch.object(AH.ACTION_HANDLER, "_cue_handler", ch),
            patch.object(AH.ACTION_HANDLER, "_result_sink", sink),
            patch.object(AH.ACTION_HANDLER, "_emit_enabled", True),
        ]

    def note(self, what, which):
        self.effects.append((what, self.name(which)))

    def name(self, which):
        return next((c.name for c in self.cues if str(c.id) == str(which)), str(which))

    def _publish(self, cue):
        cue.loaded, cue._armed_at = True, monotonic()
        self.ch._armed_cues.append(cue)
        self.ch._armed_cues_set.add(cue.id)

    def arm(self, cue, init=False, walk=None, epoch=None, wait_report=None):
        if epoch is not None and epoch != self.ch._disarm_epoch:
            return False
        if cue.loaded or cue._fails or not cue.enabled or not cue._local:
            return False
        self._publish(cue)
        self.note("armed", cue.id)
        return True

    def stop(self, go_again=False):
        """STOP and arm again, as NodeEngine.stop_playback does; then, if
        asked, a new GO."""
        ch = self.ch
        ch.stop_all_cues()
        with ch._lock:
            ch._disarm_epoch += 1  # disarm_all's
            ch._armed_cues, ch._armed_cues_set = [], set()
            held = set(ch._arming_registry())
        for c in self.cues:
            c._playing = False
            # A release that began before the STOP: the new arm waits for it.
            c.loaded = False
            if c._local and c.enabled and not c._fails and c.id not in held:
                self._publish(c)
                c._stop_requested = False
        if go_again:
            ch.go(self.watched, self.mtc, self.mtc.now + 1000.0)
        self.effects.clear()
        self.queue.clear()
        self.stopped_at = self.state()

    def state(self):
        """What the next run finds."""
        ch = self.ch
        return {
            "passes": ch._pass_count,
            "loop guard": dict(ch.__dict__.get("_entered", {})),
            "live": sorted(ch._live_passes()),
        } | {
            c.name: (
                bool(c.enabled),
                c.loaded,
                c.id in ch._armed_cues_set,
                bool(c._stop_requested),
                c._go_generation,
                getattr(c, "_go_epoch", 0),
                c._playing,
                c._revealed,
                id(getattr(c, "_pass", None)),
            )
            for c in self.cues
        }

    def run(self, trace=None):
        """The watched cue, from its GO to the end of its thread."""
        for p in self.patches:
            p.start()
        try:
            self.ch.go(self.watched, self.mtc, START)
            target, args, kwargs = self.queue.pop()
            self.effects.clear()
            before = sys.gettrace()  # a coverage run's
            if trace is not None:
                sys.settrace(trace)
            try:
                target(*args, **kwargs)
            finally:
                sys.settrace(before)
        finally:
            for p in reversed(self.patches):
                p.stop()
        return self

    def could_stop_here(self):
        """No lock a STOP needs is held by the thread watched."""
        return not (
            self.ch._lock.locked()
            or chain_pass._FLAG_LOCK._is_owned()
            or self.ch._step_order()._cv._is_owned()
        )


# ---------------------------------------------------------------------------
# a STOP at every line
# ---------------------------------------------------------------------------


@cache
def _inside_a_journal_line(path):
    """The lines of a file inside a Logger call, its first one apart: one
    place for a STOP, not five."""
    with open(path) as f:
        tree = ast.parse(f.read())
    return {
        line
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func).startswith("Logger.")
        for line in range(node.lineno + 1, node.end_lineno + 1)
    }


def _where(frame):
    """The engine's lines this thread is at, from the innermost out."""
    at = []
    while frame is not None:
        name = frame.f_code.co_filename
        if name.startswith(CUES_DIR):
            at.append((frame.f_code.co_name, frame.f_lineno))
        frame = frame.f_back
    return tuple(at)


def _tracer(stage, on_line, only=None):
    """Calls ``on_line`` with where the thread is, before each line of the
    engine's cue code at which a STOP could land (``only`` that place)."""

    def local(frame, event, arg):
        if stage.stopped_at is not None:
            return None
        if (
            event == "line"
            and (only is None or only[0] == (frame.f_code.co_name, frame.f_lineno))
            and frame.f_lineno not in _inside_a_journal_line(frame.f_code.co_filename)
            and stage.could_stop_here()
        ):
            at = _where(frame)
            if only is None or at == only:
                on_line(at)
        return local

    def trace(frame, event, arg):
        if stage.stopped_at is None and frame.f_code.co_filename.startswith(CUES_DIR):
            return local
        return None

    return trace


# A message to the controller decided before the STOP and sent after it.
MESSAGES = {
    "_report_finished",
    "_end_illumination",
    "cancel_pending_descendants",
    "_release_cue",
}


def _after_a_stop_at_every_line(build, go_again):
    seen = {}
    stage = build()
    stage.run(_tracer(stage, lambda at: seen.setdefault(at, None)))
    assert len(seen) > 30, "the trace saw nothing"
    # From here on a stop_project's message is decided; the relay drops it if
    # the STOP came, and the controller by its run_seq after a new GO.
    handled = [n for n, p in enumerate(seen) if p[0][0] == "_handle_stop_project"]
    sent = handled[-1] if handled else len(seen)
    wrong = []
    for n, point in enumerate(seen):
        chain_pass.forget()
        stage = build()

        def on_line(_):
            stage.stop(go_again)
            stage.releasing = set(stage.ch._arming_registry())

        stage.run(_tracer(stage, on_line, point))
        if stage.stopped_at is None:
            wrong.append((point[:2], "not reached"))
            continue
        releasing = {stage.name(i) for i in stage.releasing}
        effects = [
            e
            for e in stage.effects
            if not (e[0] == "finished" and MESSAGES & {f for f, _ in point})
            and not (e[0] == "stop_project" and n >= sent)
            and not (e[0] == "released" and e[1] in releasing)
        ]
        now = stage.state()
        changed = [k for k, v in stage.stopped_at.items() if now[k] != v]
        if effects or changed:
            wrong.append((point[:2], effects, changed))
    return wrong


def _follow(cue):
    """``cue`` with an Auto follow to N."""
    n = _cue("N")
    cue.post_go, cue._target_object = "go_at_end", n
    return _Stage(cue, n)


def _acts(kind, on_stage=True, **kw):
    """An ActionCue on a cue, with an Auto follow to N behind it."""
    t = _playing("T") if on_stage else _cue("T", **kw)
    n = _cue("N")
    a = _action(kind, t, post_go="go_at_end", target=n)
    return _Stage(a, t, n)


def _fades():
    t, n = _playing("T"), _cue("N")
    f = _cue("fade", FadeCue, post_go="go_at_end", target=n)
    f.action_type, f.target_value = "fade_action", 20
    f.duration, f.curve_type = "00:00:00.200", "linear"
    f.action_target, f._action_target_object = str(t.id), t
    return _Stage(f, t, n)


def _list(child):
    n = _cue("N")
    others = [child]
    if isinstance(child, ActionCue):
        others.append(child._action_target_object)
    box = _cue("list", CueList, post_go="go_at_end", target=n)
    box.contents = [child]
    return _Stage(box, *others, n)


def _chain():
    c, b = _cue("C"), None
    b = _cue("B", post_go="go", target=c)
    return _Stage(_cue("A", post_go="go", target=b), b, c)


SCENARIOS = {
    "audio": lambda: _follow(_cue("A")),
    "audio, postwait": lambda: _follow(_cue("A", post=60)),
    "audio, pause, postwait": lambda: _Stage(_cue("A", post=60)),
    "audio, three passes": lambda: _follow(_cue("A", loop=3)),
    "audio, Auto continue": _chain,
    "video, postwait": lambda: _follow(_cue("A", VideoCue, post=60)),
    "video, three passes": lambda: _follow(_cue("A", VideoCue, loop=3)),
    "endless, failed arm": lambda: _follow(
        _cue("A", fails=True, loop=0, _endless=True)
    ),
    "disabled": lambda: _follow(_cue("A", enabled=False, post=60)),
    "failed arm": lambda: _follow(_cue("A", fails=True, post=60)),
    "failed arm, three passes": lambda: _follow(_cue("A", fails=True, loop=3)),
    "two owners": lambda: _follow(_cue("A", several=True)),
    "two owners, failed arm": lambda: _follow(_cue("A", several=True, fails=True)),
    "two owners, off": lambda: _follow(_cue("A", several=True, enabled=False)),
    "into another box's cue": lambda: _Stage(
        *(lambda n: (_cue("A", post_go="go_at_end", target=n), n))(
            _cue("N", local=False)
        )
    ),
    "play": lambda: _acts("play", on_stage=False),
    "fade_in": lambda: _acts("fade_in", on_stage=False),
    "enable": lambda: _acts("enable", on_stage=False, enabled=False),
    "disable": lambda: _acts("disable", on_stage=False),
    "stop": lambda: _acts("stop"),
    "pause": lambda: _acts("pause"),
    "fade_out": lambda: _acts("fade_out"),
    "go_to": lambda: _acts("go_to", on_stage=False),
    "fade": _fades,
    "stop_project": lambda: _Stage(_action("stop_project", None)),
    "list of an audio": lambda: _list(_cue("child", pre=0)),
    "list of a play": lambda: _list(_action("play", _cue("T"), pre=0)),
}


def _check(name, go_again):
    wrong = _after_a_stop_at_every_line(SCENARIOS[name], go_again)
    assert not wrong, f"{len(wrong)} lines: " + "\n".join(map(str, wrong[:12]))


class TestAStopAtEveryLine:
    """With a new GO in every scenario, the harder of the two: it takes back
    the stop flag. Without one in a scenario of each kind."""

    @pytest.mark.parametrize("name", SCENARIOS)
    def test_and_a_new_go(self, name, quiet):
        _check(name, go_again=True)

    @pytest.mark.parametrize(
        "name", ("audio, postwait", "disabled", "two owners, failed arm", "stop")
    )
    def test_and_nothing_else(self, name, quiet):
        _check(name, go_again=False)


class TestTheStageItself:
    """The scenarios do what they are for when no STOP comes."""

    @pytest.mark.parametrize(
        "name, expected",
        (
            ("audio", ("start", "N")),
            ("audio, Auto continue", ("start", "B")),
            ("disabled", ("start", "N")),
            ("failed arm", ("start", "N")),
            ("two owners", ("announce", "A")),
            ("play", ("start", "T")),
            ("stop", ("released", "T")),
            ("stop_project", ("stop_project", "stop_project action")),
            ("list of a play", ("start", "T")),
        ),
    )
    def test_it_acts(self, name, expected):
        assert expected in SCENARIOS[name]().run().effects

    def test_a_fade_goes_out(self):
        assert any(e[0] == "fade" for e in _fades().run().effects)

    @pytest.mark.parametrize("kind", ("enable", "disable"))
    def test_a_flag_is_written(self, kind):
        stage = SCENARIOS[kind]().run()
        assert stage.cues[1].enabled is (kind == "enable")


# ---------------------------------------------------------------------------
# which cues a STOP marks
# ---------------------------------------------------------------------------


def test_a_stop_marks_this_nodes_cues_only():
    """A cue of another node keeps no mark: nothing here would clear it, and a
    `stop` action on it in the next run would find it stopped already and
    leave the cues behind it playing."""
    there = _cue("there", post_go="pause", local=False)
    here = _cue("here", post_go="go", target=there, enabled=False)
    stage = _Stage(here, there)
    with patch.object(CH, "Thread"):
        stage.ch.go(here, stage.mtc, START)
    gen = there._go_generation
    stage.ch.stop_all_cues()
    assert here._stop_requested and not here._playing
    assert (there._stop_requested, there._go_generation) == (False, gen)


def test_a_thread_that_runs_no_pass_is_never_over():
    """A command thread, a relayed follow, a test: no run to be over."""
    stage = _Stage(_cue("A"))
    stage.ch.stop_all_cues()
    with stage.ch._lock:
        assert stage.ch.run_over_locked() is False
        assert stage.ch.run_over_locked(stage.watched) is False
