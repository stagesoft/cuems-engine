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
GO. The STOP and the new GO run on a thread of their own, as in the engine: on
the old cue's they would belong to its run, and the new GO be refused. Nothing
the old thread does afterwards may show; after a new GO, it may not write any
attribute of a cue either (``_watched``).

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
from threading import Lock, Thread
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from cuemsutils.cues import ActionCue, AudioCue, CueList, DmxCue, VideoCue
from cuemsutils.cues.FadeCue import FadeCue
from cuemsutils.tools.CTimecode import CTimecode
from cuemsutils.tools.media_sidecars import Period

import cuemsengine.cues.ActionHandler  # noqa: F401
import cuemsengine.cues.CueHandler  # noqa: F401
import cuemsengine.cues.loop_cue  # noqa: F401
import cuemsengine.cues.run_cue  # noqa: F401
import cuemsengine.NodeEngine  # noqa: F401
from cuemsengine.cues import chain_pass, loop_mode
from tests.test_dispatch_reorder import _FakeMtc

# The package exports functions under the names of these modules.
AH = sys.modules["cuemsengine.cues.ActionHandler"]
CH = sys.modules["cuemsengine.cues.CueHandler"]
LC = sys.modules["cuemsengine.cues.loop_cue"]
RC = sys.modules["cuemsengine.cues.run_cue"]
NE = sys.modules["cuemsengine.NodeEngine"]

CUES_DIR = os.path.dirname(CH.__file__) + os.sep
START = 10_000.0
#: A pass of 200 ms its player wraps by itself.
LOOP = Period(
    num=8820,
    den=44100,
    rate=44100,
    real_frames=5,
    fps="25/1",
    rule="",
    frames_rule="",
    vfr=False,
    size=0,
    mtime=0,
    ffprobe="",
)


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

    def get_node(self, path):
        return SimpleNamespace(parameter=SimpleNamespace(value=0))


def _tc(ms):
    return CTimecode(start_seconds=ms / 1000)


#: What is told of each attribute written on a cue: the stage's, while the old
#: thread goes on after a new GO.
_on_write = [None]


@cache
def _watched(cls):
    """``cls`` telling every attribute written on it."""

    def __setattr__(self, name, value):
        cls.__setattr__(self, name, value)
        if _on_write[0] is not None:
            _on_write[0](self, name)

    return type(cls.__name__, (cls,), {"__setattr__": __setattr__})


def _cue(name, cls=AudioCue, pre=40, post=0, post_go="pause", target=None, **kw):
    c = _watched(cls)({"id": str(uuid.uuid4())})
    c.name, c.post_go = name, post_go
    c.enabled = kw.pop("enabled", True)
    c.prewait, c.postwait = _tc(pre), _tc(post)
    if cls in (AudioCue, VideoCue):
        c._layer_ids = ["layer"] if cls is VideoCue else []
        c.loop = kw.pop("loop", 1)
        c.media = {
            "file_name": "x",
            "id": "",
            "duration": kw.pop("body", "00:00:00.200"),
            "regions": [],
        }
        c._loop_period = kw.pop("period", None)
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
    c._raises = kw.pop("raises", False)
    c._by_itself = kw.pop("by_itself", False)
    c._switched_on = kw.pop("switched_on", False)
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


def _dmx(name, **kw):
    c = _cue(name, DmxCue, **kw)
    c.fadein_time, c.fadeout_time = 100, 0
    return c


def _unarmed(cue):
    """``cue`` as an arm missed by the load leaves it."""
    cue.loaded = False
    return cue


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
        comms.add_cue = lambda i, *a, **k: self.note("lit", i)
        ch._follow = relay = _Null()
        relay.stop_pending, relay.run_seq = False, 1
        relay.pending_instants = lambda: []
        relay.announce = lambda c, *a: self.note("announce", c.id)
        relay.cancel = lambda c, *a: self.note("cancel", c.id)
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
            """A thread that runs no pass, run to its end at once."""

            def start(self):
                ctx, RC._PASS.ctx = RC.current_pass(), None
                try:
                    self.call[0](*self.call[1], **self.call[2])
                finally:
                    RC._PASS.ctx = ctx

        # What NodeEngine does about an action, the real code.
        node = object.__new__(NE.NodeEngine)
        node._project_generation, node.mtc_listener = 0, self.mtc
        node._follow_relay = relay
        node._notify_cue_enabled = lambda *a, **k: None
        node.cm = SimpleNamespace(node_uuid="here")
        node._arm_stop_project_watchdog = lambda *a: None
        comms.send_operation_nowait = lambda op: self.note(
            f"{op.target} of run {op.data['run_seq']}", op.data["cue"]
        )
        home = chain_pass.FlagHome("load", {})
        for c in self.cues:
            c._flag_home = home

        def sleep(seconds):
            self.mtc.advance(seconds)
            on = watched._switched_on and self.stopped_at is None
            if on and self.mtc.now >= START + 100:
                # In time for its start, too late for its setup.
                watched._switched_on = False
                trace = sys.gettrace()  # not the cue's thread's doing
                sys.settrace(None)
                chain_pass.ui_toggle(watched, True, START - 10, self.mtc.now, 1)
                sys.settrace(trace)
            if watched._endless and self.mtc.now > START + 600:
                watched._stop_requested = True  # a pause ends an endless one

        player = AH.PLAYER_HANDLER
        gate = _Null()
        gate.commit_follow = lambda *a: True
        self.patches = [
            patch.object(CH, "sleep", sleep),
            patch.object(LC, "sleep", sleep),
            patch.object(AH, "time", SimpleNamespace(sleep=sleep)),
            patch.object(CH, "Thread", Started),
            patch.object(CH, "arm_cue", self.arm_cue),
            patch.object(CH, "CUE_HANDLER", ch),
            patch.object(AH.threading, "Thread", AtOnce),
            patch.object(player, "get_gradient_client", lambda: gradient),
            patch.object(player, "live_audio_players", lambda: []),
            patch.object(
                player,
                "audio_player",
                lambda c: SimpleNamespace(
                    caps=(loop_mode.CAPS_NEEDED if c._loop_period else frozenset())
                    | ({loop_mode.CAPS_SELFGATE} if c._by_itself else set()),
                    loop_ack=SimpleNamespace(mode="wrap", ver=1),
                ),
            ),
            patch.object(player, "_video_caps", frozenset({loop_mode.VC_LOOP_PERIOD})),
            patch.object(player, "get_audio_mixer", lambda *a: None),
            patch.object(RC, "_audio_ports_ok_at_go", self.ports_ok),
            patch.object(LC, "START_GATE", _Null()),
            patch.object(CH, "START_GATE", gate),
            patch.object(AH.ACTION_HANDLER, "_cue_handler", ch),
            patch.object(AH.ACTION_HANDLER, "_result_sink", node._action_result_sink),
            patch.object(NE, "CUE_HANDLER", ch),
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

    @staticmethod
    def ports_ok(cue, *a, **k):
        if cue._raises:
            raise RuntimeError("the setup fails")
        return True

    def arm_cue(self, cue):
        """What the real arm() builds a player with."""
        if cue._fails:
            raise RuntimeError("no player")
        self.note("armed", cue.id)

    def stop(self, go_again=False):
        """STOP and arm again, as NodeEngine.stop_playback does; then, if
        asked, a new GO. On a thread of its own, like the engine's."""
        went = []

        def run():
            self._stop(go_again)
            went.append(True)

        thread = Thread(target=run)
        thread.start()
        thread.join(20)
        assert went, "the STOP did not go through"

    def _stop(self, go_again):
        ch = self.ch
        ch._follow.run_seq = None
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
            ch._follow.run_seq = 2
            new = ch.go(self.watched, self.mtc, self.mtc.now + 1000.0)
            assert new is not None, "the new GO was refused"
            _on_write[0] = self._wrote
        self.effects.clear()
        self.queue.clear()
        self.stopped_at = self.state()

    def _wrote(self, cue, name):
        if name == "_toggle_records" and chain_pass._FLAG_LOCK._is_owned():
            return  # an empty list where there was none, in one hold
        if name == "loaded" and cue.id in self.ch._arming_registry():
            return  # under the old arm's claim: the new run's waits for it
        self.note(f"wrote {name}", cue.id)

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
                _on_write[0] = None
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
    "_light",
    "_report_finished",
    "_end_illumination",
    "cancel_pending_descendants",
    "_release_cue",
}


HARMLESS_WRITES = {
    # Always True, on a cue that is a list's child in every run.
    "wrote _in_cuelist",
}


def _after_a_stop_at_every_line(build, go_again):
    seen = {}
    stage = build()
    stage.run(_tracer(stage, lambda at: seen.setdefault(at, None)))
    assert len(seen) > 30, "the trace saw nothing"
    wrong = []
    for point in seen:
        chain_pass.forget()
        stage = build()

        def on_line(_):
            stage.stop(go_again)
            stage.claimed = set(stage.ch._arming_registry())

        stage.run(_tracer(stage, on_line, point))
        if stage.stopped_at is None:
            wrong.append((point[:2], "not reached"))
            continue
        claimed = {stage.name(i) for i in stage.claimed}
        effects = [
            e
            for e in stage.effects
            if not (e[0] in ("finished", "lit") and MESSAGES & {f for f, _ in point})
            # It names the run it ends: the controller drops it.
            and e[0] != "stop_project of run 1" and e[0] not in HARMLESS_WRITES
            # Begun before the STOP: a release the new arm waits for, or an arm
            # that is thrown away at its publish gate.
            and not (e[0] in ("released", "armed") and e[1] in claimed)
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
    "audio that starts by itself": lambda: _follow(
        _cue("A", loop=3, period=LOOP, by_itself=True)
    ),
    "audio, wrapped by its player": lambda: _follow(_cue("A", loop=3, period=LOOP)),
    "video, wrapped by the compositor": lambda: _follow(
        _cue("A", VideoCue, loop=3, period=LOOP)
    ),
    "video, three passes": lambda: _follow(_cue("A", VideoCue, loop=3)),
    "endless, failed arm": lambda: _follow(
        _cue("A", fails=True, loop=0, _endless=True)
    ),
    "disabled": lambda: _follow(_cue("A", enabled=False, post=60)),
    "DMX": lambda: _follow(_dmx("A")),
    "DMX, not armed": lambda: _follow(_unarmed(_dmx("A"))),
    "DMX, disabled": lambda: _follow(_dmx("A", enabled=False)),
    "failed arm": lambda: _follow(_cue("A", fails=True, post=60)),
    "failed arm, three passes": lambda: _follow(_cue("A", fails=True, loop=3)),
    "a setup that raises": lambda: _follow(_cue("A", raises=True)),
    "two owners": lambda: _follow(_cue("A", several=True)),
    "two owners, failed arm": lambda: _follow(_cue("A", several=True, fails=True)),
    "two owners, on after its setup": lambda: _follow(
        _cue("A", pre=1000, several=True, enabled=False, switched_on=True)
    ),
    "DMX, on after its scene was due": lambda: _follow(
        _dmx("A", pre=1000, enabled=False, switched_on=True)
    ),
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
    "list of an audio not armed": lambda: _list(_unarmed(_cue("child", pre=0))),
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
            ("two owners, on after its setup", ("armed", "A")),
            ("two owners, on after its setup", ("announce", "A")),
            ("a setup that raises", ("finished", "A")),
            ("play", ("start", "T")),
            ("stop", ("released", "T")),
            ("stop_project", ("stop_project of run 1", "stop_project action")),
            ("list of a play", ("start", "T")),
        ),
    )
    def test_it_acts(self, name, expected):
        assert expected in SCENARIOS[name]().run().effects

    @pytest.mark.parametrize(
        "name, mark",
        (
            ("audio", "_reveal_ready"),
            ("audio, wrapped by its player", "_player_wraps"),
            ("audio that starts by itself", "_follow_committed"),
            ("video, wrapped by the compositor", "_video_wrap"),
        ),
    )
    def test_its_player_is_set_up(self, name, mark):
        assert getattr(SCENARIOS[name]().run().watched, mark) is True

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


@pytest.mark.parametrize("cls", (AudioCue, VideoCue))
def test_an_old_loop_leaves_the_cue_to_a_newer_go(cls):
    """A cue started again while its loop runs, with no STOP: the old thread
    must not go on looping on the new pass's times."""
    cue = _cue("A", cls, loop=0)
    mtc = _FakeMtc(START)
    cue._start_mtc, cue._end_mtc = _tc(START), _tc(START + 200)
    cue._go_generation = 1
    new = _tc(START + 5000), _tc(START + 5200)

    def sleep(seconds):
        mtc.advance(seconds)
        assert mtc.now < START + 2000, "the old loop goes on"
        if mtc.now > START + 100 and cue._go_generation == 1:
            cue._go_generation = 2
            cue._start_mtc, cue._end_mtc = new

    with (
        patch.object(LC, "sleep", sleep),
        patch.object(LC, "START_GATE", _Null()),
        RC.installed_pass(1, cue),
    ):
        LC.loop_cue(cue, mtc)
    assert (cue._start_mtc, cue._end_mtc) == new
