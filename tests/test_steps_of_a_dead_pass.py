# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""The steps of the cues a pass never dispatches (1amfwm7k6dv).

A pass announces the steps of all its cues at once and each cue's thread
gives back only its own. A second GO into the same chain, or a toggle, before
the first cue's thread has dispatched the rest left those steps pending until
a STOP: every later ActionCue, FadeCue, DMX cue and CueList then waited up to
STEP_GIVE_UP_S for them. It takes two GOs less than 10 ms apart, which a node
can run now that its receiver no longer pauses 10 ms after each message.
"""

import threading
import time
import uuid
from unittest.mock import MagicMock, patch

import pytest
from cuemsutils.cues import ActionCue, AudioCue
from cuemsutils.tools.CTimecode import CTimecode

from cuemsengine.cues import chain_pass
from cuemsengine.cues.CueHandler import CueHandler

MODULE = "cuemsengine.cues.CueHandler"


class _Tc:
    @property
    def milliseconds_exact(self):
        return time.monotonic() * 1000

    milliseconds_rounded = milliseconds_exact


class _Mtc:
    main_tc = _Tc()

    def interpolated_ms(self, *a):
        return self.main_tc.milliseconds_exact

    def is_receiving(self, *a, **k):
        return True


MTC = _Mtc()


def _cue(name, pre=0.05, post_go="go", cls=ActionCue):
    c = cls({"id": str(uuid.uuid4())})
    c.name, c.post_go, c.enabled = name, post_go, True
    c._local = c.loaded = True
    c.prewait = CTimecode(start_seconds=pre)
    c.postwait = CTimecode(start_seconds=0)
    c._target_object = None
    return c


def _chain(*cues):
    for a, b in zip(cues, cues[1:]):
        a._target_object = b
    return cues


def _go(ch, cue):
    ch.go(cue, MTC, MTC.main_tc.milliseconds_exact)


class _Stage:
    """A CueHandler whose first thread of ``held`` waits before it
    dispatches the cues behind; ``started`` are the names revealed."""

    def __init__(self, held):
        self.held, self.gate, self.reached = held, threading.Event(), threading.Event()
        self.started = []
        ch = self.ch = object.__new__(CueHandler)
        ch._lock = threading.RLock()
        ch._armed_cues, ch._armed_cues_set = [], set()
        ch._disarm_epoch, ch._last_stop_chain_epoch, ch._chain_epoch = 1, 0, 0
        ch.communications_thread = MagicMock()
        ch.disarm = ch.arm = ch._arm_ahead = MagicMock()
        ch._follow = None
        ch.wait_for_cue = lambda *a, **k: None
        real, first = CueHandler._warn_if_late, [True]

        def late(handler, cue, mtc, start_ms):
            if cue is held and first[0]:
                first[0] = False
                self.reached.set()
                assert self.gate.wait(5)
            return real(handler, cue, mtc, start_ms)

        self._patches = [
            patch.object(CueHandler, "_warn_if_late", late),
            patch(f"{MODULE}.run_cue", return_value=True),
            patch(
                f"{MODULE}.reveal_cue", lambda c, *a, **k: self.started.append(c.name)
            ),
            patch(f"{MODULE}.loop_cue"),
        ]

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        self.gate.set()
        self.settle()
        for p in self._patches:
            p.stop()

    def settle(self):
        end = time.monotonic() + 8
        while time.monotonic() < end and any(
            t.name.startswith("GO:") for t in threading.enumerate()
        ):
            time.sleep(0.01)

    @property
    def pending(self):
        return list(self.ch._step_order()._pending.values())


@pytest.mark.parametrize("entry", [0, 1], ids=["same-cue", "a-cue-behind"])
def test_a_second_go_before_the_first_dispatched_its_chain_leaves_no_steps(entry):
    cues = _chain(_cue("H", 0), _cue("X"), _cue("Y"), _cue("Z", post_go="pause"))
    with patch.object(chain_pass, "STEP_GIVE_UP_S", 0.5), _Stage(cues[0]) as st:
        _go(st.ch, cues[0])
        assert st.reached.wait(2)
        _go(st.ch, cues[entry])
        st.gate.set()
        st.settle()
        assert st.pending == []
        # The rest of the chain plays once: the second GO's.
        assert [n for n in st.started if n != "H"] == ["X", "Y", "Z"]


def test_a_toggle_before_the_chain_is_dispatched_does_not_lose_it():
    cues = _chain(_cue("V", 0.3, cls=AudioCue), _cue("X"), _cue("Y", post_go="pause"))
    cues[0]._several = 0
    with _Stage(cues[0]) as st:
        _go(st.ch, cues[0])
        assert st.reached.wait(2)
        cues[0].enabled = False
        assert st.ch.retake(cues[0], MTC) is not None
        st.gate.set()
        st.settle()
        assert st.started == ["X", "Y"]
        assert st.pending == []


def test_one_go_dispatches_and_gives_back_everything():
    cues = _chain(_cue("H", 0), _cue("X"), _cue("Z", post_go="pause"))
    with _Stage(cues[0]) as st:
        st.gate.set()
        _go(st.ch, cues[0])
        st.settle()
        assert st.started == ["H", "X", "Z"] and st.pending == []
