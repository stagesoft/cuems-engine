# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
"""A cue disarmed without a STOP comes back armed in the background (1amfwm7mn29).

Up to 0.1.0rc6-11 only a load or a STOP armed a whole segment. A cue disarmed at
the end of its pass (``cue_end``) or by an ActionCue ``stop`` (``stop_action``)
stayed unarmed while the project stayed loaded, and the next GO armed 7-8 of
them at once at dispatch (jaen 2026-12-04 and 12-05).

The restore set is what the last load or STOP armed, by position (a dry run of
the load's walk with every cue treated as enabled, plus what the lookahead
really armed). A member disarmed for one of those two reasons is queued and a
``Restore`` thread arms it again, one cue at a time. Plan:
cuems-RELATIONS Plans/2026-12-09-engine-restore-after-disarm-1amfwm7mn29.md,
scope 5 (tests a-q).

The helpers below call the new API only when it exists, so on 93b696c every
test fails for the reason it names (the cue is not armed again, or the old
teardown removes the new player) rather than for a missing attribute.
"""

from __future__ import annotations

import re
import sys
import time
import uuid
from threading import Event, Lock, Thread, current_thread
from unittest.mock import MagicMock, Mock, patch

sys.modules.setdefault("cuemsutils.tools.Osc_nodes_hub", Mock())

import pytest  # noqa: E402
from cuemsutils.cues import ActionCue, CueList  # noqa: E402

from cuemsengine.cues.CueHandler import CueHandler, _ArmClaim, _ArmWalk  # noqa: E402

ARM_CUE = "cuemsengine.cues.CueHandler.arm_cue"
PLAYERS = "cuemsengine.cues.CueHandler.PLAYER_HANDLER"
LOGGER = "cuemsengine.cues.CueHandler.Logger"
RESTORE_S = 2.0  # a restore of fake cues takes milliseconds


# --------------------------------------------------------------------------
# Building blocks
# --------------------------------------------------------------------------


def _handler() -> CueHandler:
    """A real CueHandler with only the state arm()/disarm()/go() touch, built
    with object.__new__ as the other arm tests do: every new attribute must
    be lazy."""
    ch = object.__new__(CueHandler)
    ch._lock = Lock()
    ch._armed_cues = []
    ch._armed_cues_set = set()
    ch.communications_thread = MagicMock()
    return ch


def _cue(name, post_go="go", enabled=True, local=True, action="enable", target=None):
    """ActionCue: arm_cue() is patched, so its type only decides the recursion
    (a `play` target is armed with it)."""
    cue = ActionCue()
    cue.id = str(uuid.uuid4())
    cue.name = name
    cue.enabled = enabled
    cue.loaded = False
    cue._local = local
    cue.action_type = action
    cue._action_target_object = target
    cue._target_object = None
    cue.post_go = post_go
    return cue


def _list(*items) -> CueList:
    """A CueList whose items are chained in order, as initial_cuelist_process
    sets _target_object (each item's target is the next item)."""
    cl = CueList()
    cl.id = str(uuid.uuid4())
    cl.enabled = True
    cl.loaded = False
    cl._local = True
    cl.post_go = "pause"
    cl._target_object = None
    cl.contents = list(items)
    for a, b in zip(items, items[1:]):
        a._target_object = b
    return cl


class Players:
    """Fake players keyed by cue id, like PlayerHandler / JACK client names:
    arm_cue builds one, the release tears down whatever holds that id."""

    def __init__(self):
        self.lock = Lock()
        self.live = {}  # cue id -> serial of the live player
        self.serial = 0
        self.arms = []  # (cue id, thread name)
        self.inside = 0
        self.max_inside = 0
        self.gates = {}  # cue id -> Event an arm_cue of that cue waits on
        self.fail = set()  # cue ids whose arm_cue raises

    def arm_cue(self, cue):
        with self.lock:
            self.inside += 1
            self.max_inside = max(self.max_inside, self.inside)
            self.arms.append((cue.id, current_thread().name))
        try:
            gate = self.gates.get(cue.id)
            if gate is not None:
                assert gate.wait(5.0), "test gate never opened"
            if cue.id in self.fail:
                raise RuntimeError("player would not start")
            with self.lock:
                self.serial += 1
                self.live[cue.id] = self.serial
        finally:
            with self.lock:
                self.inside -= 1

    def remove(self, cue):
        with self.lock:
            self.live.pop(cue.id, None)

    def arms_of(self, cue, restore_only=False):
        return [
            t
            for i, t in self.arms
            if i == cue.id and (not restore_only or t.startswith("Restore"))
        ]


def _patches(players, logger=None):
    """arm_cue and the player teardown faked; Logger captured if asked."""
    ps = [
        patch(ARM_CUE, side_effect=players.arm_cue),
        patch(PLAYERS, **{"remove_cue_player.side_effect": players.remove}),
        patch.object(
            CueHandler, "_effective_duration_ms", staticmethod(lambda c: 2000)
        ),
    ]
    if logger is not None:
        ps.append(patch(LOGGER, logger))
    return ps


class _Ctx:
    def __init__(self, ps):
        self.ps = ps

    def __enter__(self):
        for p in self.ps:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.ps):
            p.stop()


def _mark(ch, cuelist, reason="load"):
    """ready_script's new last step; absent on 93b696c."""
    mark = getattr(ch, "mark_standing", None)
    if mark is not None:
        mark(cuelist, reason)


def _standing(ch) -> set:
    ids = getattr(ch, "standing_ids", None)
    return set(ids()) if ids is not None else set()


def _first_local_enabled(start):
    cue = start
    while cue is not None and not (cue._local and cue.enabled):
        if cue.post_go != "go":
            return None
        cue = cue._target_object
    return cue


def _load(ch, cuelist, reason="load"):
    """What ready_script does for one CueList (initial_cuelist_process), then
    mark_standing."""
    ch.arm(cuelist, True)
    first = next((c for c in cuelist.contents if c.enabled), None)
    first_local = _first_local_enabled(first)
    if first_local is not None:
        ch.arm(first_local, True)
        ch._arm_ahead(first_local)
    _mark(ch, cuelist, reason)


def _until(predicate, timeout=RESTORE_S, what="condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    raise AssertionError(f"{what} not reached in {timeout} s")


def _never(predicate, during=0.4):
    deadline = time.monotonic() + during
    while time.monotonic() < deadline:
        assert not predicate()
        time.sleep(0.005)


def _messages(logger) -> list[str]:
    return [str(c.args[0]) for c in logger.method_calls if c.args]


def _spawn(fn, *args, **kwargs):
    out = {}

    def run():
        out["result"] = fn(*args, **kwargs)

    t = Thread(target=run, daemon=True)
    t.start()
    out["thread"] = t
    return out


def _restored(cue):
    return lambda: getattr(cue, "loaded", False)


# --------------------------------------------------------------------------
# a, b: the two reasons restore; the worker arms one cue at a time
# --------------------------------------------------------------------------


class TestRestoreReasons:
    def test_a_cue_end_restores_and_one_arm_at_a_time(self):
        players = Players()
        ch = _handler()
        a, b, c = _cue("A"), _cue("B"), _cue("C", post_go="pause")
        root = _list(a, b, c)
        with _Ctx(_patches(players)):
            _load(ch, root)
            assert a.loaded and b.loaded and c.loaded
            for cue in (a, b, c):
                assert ch.disarm(cue, reason="cue_end") is True
            _until(
                lambda: a.loaded and b.loaded and c.loaded, what="the chain restored"
            )
        assert players.max_inside == 1, "the Restore worker ran two arms at once"
        assert players.live.keys() >= {a.id, b.id, c.id}

    def test_b_stop_action_restores_disabled_does_not(self):
        players = Players()
        ch = _handler()
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(a, b)
        with _Ctx(_patches(players)):
            _load(ch, root)
            ch.disarm(b, reason="stop_action")
            _until(_restored(b), what="B restored after stop_action")
            b.enabled = False
            ch.disarm(b, reason="disabled")
            _never(_restored(b))

    def test_b_a_cue_disabled_while_queued_is_not_armed(self):
        players = Players()
        logger = MagicMock()
        ch = _handler()
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(a, b)
        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            players.gates[a.id] = Event()  # the worker blocks on A
            ch.disarm(a, reason="cue_end")
            ch.disarm(b, reason="cue_end")
            _until(
                lambda: players.arms_of(a, restore_only=True),
                what="A's restore started",
            )
            b.enabled = False
            players.gates[a.id].set()
            _until(_restored(a), what="A restored")
            _never(_restored(b))
        assert any(
            m.startswith(f"Not restoring ActionCue {b.id}") and "disabled" in m
            for m in _messages(logger)
        )


class TestADisarmBecauseItIsDisabled:
    """1amfwm7k6dv: ``flagged``'s flag is read again in the lock section that
    unpublishes the cue."""

    @pytest.mark.parametrize("by_list", [False, True])
    def test_a_cue_enabled_meanwhile_stays_armed(self, by_list):
        players = Players()
        ch = _handler()
        b = _cue("B", post_go="pause")
        root = _list(_cue("A"), b)
        flagged = _list(b) if by_list else b
        with _Ctx(_patches(players)):
            _load(ch, root)
            flagged.enabled = False
            flagged.enabled = True  # after the caller's look
            assert ch.disarm(b, reason="disabled", flagged=flagged) is False
            assert b.loaded and ch.find_armed_cue(b) and b.id in players.live
            flagged.enabled = False
            assert ch.disarm(b, reason="disabled", flagged=flagged) is True
            assert not b.loaded and not ch.find_armed_cue(b)

    def test_enabled_while_the_disarm_waits_for_the_lock(self):
        """The writer has the lock when the disarm is asked for."""
        players = Players()
        ch = _handler()
        b = _cue("B", post_go="pause")
        with _Ctx(_patches(players)):
            _load(ch, _list(_cue("A"), b))
            b.enabled = False
            with ch._lock:
                out = _spawn(ch.disarm, b, reason="disabled", flagged=b)
                time.sleep(0.05)
                b.enabled = True
            out["thread"].join(RESTORE_S)
            assert b.loaded and ch.find_armed_cue(b)

    def test_an_arm_of_a_loaded_cue_enabled_meanwhile_finds_it_armed(self):
        """arm() of a disabled, loaded cue disarms it, unless it has been
        enabled between its look and that disarm."""
        players = Players()
        ch = _handler()
        b = _cue("B", post_go="pause")
        with _Ctx(_patches(players)):
            _load(ch, _list(_cue("A"), b))
            b.enabled = False
            real = ch.disarm

            def disarm(cue, **kwargs):
                b.enabled = True
                return real(cue, **kwargs)

            ch.disarm = disarm
            assert ch.arm(b) is True
            assert b.loaded and ch.find_armed_cue(b)

    def test_that_arm_says_no_to_a_run_a_stop_has_ended(self):
        """The cue is armed, but by the STOP: the asker's epoch is over."""
        players = Players()
        ch = _handler()
        b = _cue("B", post_go="pause")
        with _Ctx(_patches(players)):
            _load(ch, _list(_cue("A"), b))
            b.enabled = False
            real = ch.disarm

            def disarm(cue, **kwargs):
                b.enabled = True
                with ch._lock:
                    ch._disarm_epoch += 1
                return real(cue, **kwargs)

            ch.disarm = disarm
            assert ch.arm(b) is False
            assert b.loaded and ch.find_armed_cue(b)


# --------------------------------------------------------------------------
# c, j: a STOP or a load moves the epoch; nothing is armed for the old one
# --------------------------------------------------------------------------


class TestEpoch:
    def test_c_stop_between_queue_and_worker_drops_the_queue(self):
        players = Players()
        ch = _handler()
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(a, b)
        with _Ctx(_patches(players)):
            _load(ch, root)
            players.gates[a.id] = Event()
            ch.disarm(a, reason="cue_end")
            ch.disarm(b, reason="cue_end")
            _until(
                lambda: players.arms_of(a, restore_only=True),
                what="A's restore started",
            )
            ch.disarm_all(reason="stop")
            players.gates[a.id].set()
            _never(lambda: a.loaded or b.loaded)
        assert players.arms_of(b, restore_only=True) == []

    def test_j_a_load_between_unpublish_and_put_spares_the_new_player(self):
        """B's end-disarm is still releasing (old object) when a load arms
        the new project's object of the same id. The old teardown must not
        remove the new player, and the old item arms nothing."""
        players = Players()
        ch = _handler()
        a_old, b_old = _cue("A"), _cue("B", post_go="pause")
        root = _list(a_old, b_old)
        gate = Event()
        release = CueHandler._release_cue_resources

        def slow_release(self, cue, reason, what="Disarmed"):
            if cue is b_old:
                assert gate.wait(5.0)
            return release(self, cue, reason, what)

        with (
            _Ctx(_patches(players)),
            patch.object(CueHandler, "_release_cue_resources", slow_release),
        ):
            _load(ch, root)
            t = _spawn(ch.disarm, b_old, reason="cue_end")
            _until(lambda: not b_old.loaded, what="B unpublished")
            ch.disarm_all(reason="load")  # the new load
            b_new = _cue("B", post_go="pause")
            b_new.id = b_old.id
            new = _spawn(ch.arm, b_new, True)
            time.sleep(0.1)
            gate.set()
            t["thread"].join(2)
            new["thread"].join(2)
            _until(_restored(b_new), what="the new object armed")
            time.sleep(0.3)
        assert (
            players.live.get(b_old.id) is not None
        ), "the old teardown removed the new project's player"
        assert players.arms_of(b_old, restore_only=True) == []


# --------------------------------------------------------------------------
# d, l: only the restore set comes back
# --------------------------------------------------------------------------


class TestBound:
    def _project(self):
        a, b = _cue("A"), _cue("B", post_go="pause")
        f1, f2 = _cue("F1", post_go="pause"), _cue("F2", post_go="pause")
        seg2 = _cue("Seg2", post_go="pause")
        return a, b, f1, f2, seg2, _list(a, b, f1, f2, seg2)

    def test_d_a_cue_outside_the_set_is_not_restored(self):
        players = Players()
        ch = _handler()
        a, b, f1, f2, seg2, root = self._project()
        with _Ctx(_patches(players)):
            _load(ch, root)
            assert not seg2.loaded
            ch.arm(seg2, True)  # armed by its own selection
            ch.disarm(seg2, reason="cue_end")
            _never(_restored(seg2))

    def test_l_the_walk_restores_exactly_the_members(self):
        players = Players()
        logger = MagicMock()
        ch = _handler()
        a, b, f1, f2, seg2, root = self._project()
        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            ch.arm(seg2, True)
            for cue in (a, b, seg2):
                ch.disarm(cue, reason="cue_end")
            _until(lambda: a.loaded and b.loaded, what="A and B restored")
            _never(_restored(seg2))
        restored = {
            m.split()[2] for m in _messages(logger) if m.startswith("Restored ")
        }
        assert restored == {a.id, b.id}

    def test_l_admit_stops_the_recursion(self):
        players = Players()
        ch = _handler()
        d = _cue("D", post_go="pause")
        a = _cue("A")
        a._target_object = d
        with _Ctx(_patches(players)):
            walk = _ArmWalk(epoch=ch._disarm_epoch, admit=lambda c: c is not d)
            ch.arm(a, True, walk=walk)
        assert a.loaded and not d.loaded
        assert walk.armed == [a]


# --------------------------------------------------------------------------
# e, i, n, q: the claim; one player per cue
# --------------------------------------------------------------------------


class TestClaim:
    def test_e_restore_and_dispatch_arm_the_cue_once(self):
        players = Players()
        ch = _handler()
        a = _cue("A", post_go="pause")
        root = _list(a)
        with _Ctx(_patches(players)):
            _load(ch, root)
            n0 = len(players.arms_of(a))
            players.gates[a.id] = Event()
            ch.disarm(a, reason="cue_end")
            dispatch = _spawn(ch.arm, a, True)
            time.sleep(0.2)
            players.gates[a.id].set()
            dispatch["thread"].join(2)
            _until(_restored(a))
            time.sleep(0.2)
        assert len(players.arms_of(a)) - n0 == 1
        assert a.id in players.live

    def test_i_old_teardown_never_removes_the_new_player(self):
        """B's end-disarm is paused inside its release while A's arm recurses
        into B. B's arm waits for the release, then builds the new player,
        which survives."""
        players = Players()
        ch = _handler()
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(a, b)
        gate = Event()
        release = CueHandler._release_cue_resources

        def slow_release(self, cue, reason, what="Disarmed"):
            if cue is b and reason == "cue_end":
                assert gate.wait(5.0)
            return release(self, cue, reason, what)

        with (
            _Ctx(_patches(players)),
            patch.object(CueHandler, "_release_cue_resources", slow_release),
        ):
            _load(ch, root)
            serial_before = players.live[b.id]
            t = _spawn(ch.disarm, b, reason="cue_end")
            _until(lambda: not b.loaded, what="B unpublished")
            a.loaded = False  # A's own pass ended earlier
            ch.remove_armed_cue(a)
            arm_a = _spawn(ch.arm, a, True)
            time.sleep(0.2)
            gate.set()
            t["thread"].join(2)
            arm_a["thread"].join(2)
            _until(_restored(b))
            time.sleep(0.3)
        assert b.loaded
        assert players.live.get(b.id) is not None, "B is loaded with no player"
        assert players.live[b.id] != serial_before

    def test_n_a_release_in_flight_is_named_and_waited_for(self):
        players = Players()
        ch = _handler()
        b = _cue("B", post_go="pause")
        root = _list(b)
        gate = Event()
        release = CueHandler._release_cue_resources

        def slow_release(self, cue, reason, what="Disarmed"):
            if reason == "cue_end":
                assert gate.wait(5.0)
            return release(self, cue, reason, what)

        with (
            _Ctx(_patches(players)),
            patch.object(CueHandler, "_release_cue_resources", slow_release),
        ):
            _load(ch, root)
            n0 = len(players.arms_of(b))
            t = _spawn(ch.disarm, b, reason="cue_end")
            _until(lambda: not b.loaded, what="B unpublished")
            text = ch.describe_arm_in_flight(b)
            dispatch = _spawn(ch.arm, b, True)
            time.sleep(0.1)
            gate.set()
            t["thread"].join(2)
            dispatch["thread"].join(2)
            _until(_restored(b))
            time.sleep(0.2)
        assert text is not None and "released" in text, text
        assert len(players.arms_of(b)) - n0 == 1
        assert b.id in players.live

    def test_q_a_disarm_that_cannot_get_the_claim_leaves_the_cue_armed(self):
        players = Players()
        logger = MagicMock()
        ch = _handler()
        b = _cue("B", post_go="pause")
        root = _list(b)
        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            ch._ARM_WAIT_TIMEOUT_S = 0.2
            with ch._lock:
                ch._arming_registry()[b.id] = _ArmClaim(
                    holder="stuck", started=time.monotonic()
                )
            try:
                assert ch.disarm(b, reason="cue_end") is False
                assert b.loaded and b.id in ch._armed_cues_set
            finally:
                with ch._lock:
                    ch._arming_registry().pop(b.id, None)
        assert any(
            c[0] == "warning" and str(b.id) in str(c) for c in logger.method_calls
        )


# --------------------------------------------------------------------------
# f, g, h, k: pins, duplicates, failures, the guarded disarm
# --------------------------------------------------------------------------


class TestPathsAndQueue:
    def test_f_fade_out_leaves_its_target_loaded_and_queues_nothing(self):
        from cuemsengine.cues import ActionHandler as AH

        players = Players()
        ch = _handler()
        b = _cue("B", post_go="pause")
        fade = _cue("Fade", post_go="pause", action="fade_out", target=b)
        root = _list(b, fade)
        with _Ctx(_patches(players)), patch.object(AH, "_cancel_chain_behind"):
            _load(ch, root)
            AH._handle_fade_out(ch, fade, b, MagicMock())
            time.sleep(0.2)
        assert b.loaded
        assert players.arms_of(b, restore_only=True) == []

    def test_g_queued_twice_armed_once_and_requeued_during_its_restore(self):
        players = Players()
        ch = _handler()
        a, b, c = _cue("A"), _cue("B"), _cue("C", post_go="pause")
        root = _list(a, b, c)
        with _Ctx(_patches(players)):
            _load(ch, root)
            # B queued twice before the worker takes it
            players.gates[a.id] = Event()
            ch.disarm(a, reason="cue_end")
            _until(
                lambda: players.arms_of(a, restore_only=True),
                what="A's restore started",
            )
            ch.disarm(b, reason="cue_end")
            ch.arm(b, True)  # armed by someone else (a selection)
            ch.disarm(b, reason="cue_end")
            players.gates[a.id].set()
            _until(lambda: a.loaded and b.loaded)
            time.sleep(0.3)
            assert len(players.arms_of(b, restore_only=True)) == 1
            # B disarmed again while its own restore's recursion (C) runs:
            # the key was freed when the worker took B's item
            players.gates[c.id] = Event()
            ch.disarm(b, reason="cue_end")
            ch.disarm(c, reason="cue_end")
            _until(lambda: b.loaded, what="B restored")
            _until(
                lambda: players.arms_of(c, restore_only=True),
                what="the recursion into C started",
            )
            ch.disarm(b, reason="cue_end")
            players.gates[c.id].set()
            _until(lambda: b.loaded and c.loaded, what="B restored again")
        assert len(players.arms_of(b, restore_only=True)) >= 3

    def test_h_a_failed_restore_is_logged_and_the_next_item_runs(self):
        players = Players()
        logger = MagicMock()
        ch = _handler()
        a, b = _cue("A", post_go="pause"), _cue("B", post_go="pause")
        root = _list(a, b)
        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            players.fail.add(a.id)
            ch.disarm(a, reason="cue_end")
            ch.disarm(b, reason="cue_end")
            _until(_restored(b), what="B restored after A failed")
        assert not a.loaded
        assert any(
            m.startswith(f"Restore failed: ActionCue {a.id}") for m in _messages(logger)
        )

    def test_h_an_exception_outside_arm_does_not_stop_the_worker(self):
        players = Players()
        logger = MagicMock()
        ch = _handler()
        a, b = _cue("A", post_go="pause"), _cue("B", post_go="pause")
        root = _list(a, b)
        real_arm = CueHandler.arm

        def arm(self, cue, *args, **kwargs):
            if cue is a and current_is_restore():
                raise KeyError("boom outside arm_cue")
            return real_arm(self, cue, *args, **kwargs)

        def current_is_restore():
            return current_thread().name.startswith("Restore")

        with _Ctx(_patches(players, logger)), patch.object(CueHandler, "arm", arm):
            _load(ch, root)
            ch.disarm(a, reason="cue_end")
            ch.disarm(b, reason="cue_end")
            _until(_restored(b), what="B restored after the worker's error")
        assert any(c[0] == "error" for c in logger.method_calls)

    def test_k_guarded_cue_end_restores_follow_cancelled_does_not(self):
        players = Players()
        ch = _handler()
        a, b = _cue("A", post_go="pause"), _cue("B", post_go="pause")
        root = _list(a, b)
        with _Ctx(_patches(players)):
            _load(ch, root)
            for cue, reason in ((a, "cue_end"), (b, "follow_cancelled")):
                assert ch.disarm_if_unchanged(
                    cue,
                    getattr(cue, "_go_generation", 0),
                    ch._disarm_epoch,
                    cue._armed_at,
                    reason,
                )
            _until(_restored(a), what="A restored after a guarded cue_end")
            _never(_restored(b))


# --------------------------------------------------------------------------
# m, o, p: the set, by position
# --------------------------------------------------------------------------


class TestSet:
    def test_m_a_disabled_chain_cue_is_a_member_and_comes_back_when_enabled(self):
        players = Players()
        logger = MagicMock()
        ch = _handler()
        v = _cue("Video")
        lang = _cue("Lang", enabled=False)
        amb = _cue("Ambient", post_go="pause")
        root = _list(v, lang, amb)
        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            assert not lang.loaded
            assert lang.id in _standing(ch)
            assert any(
                re.match(r"Restore set after load: \d+ cues \(1 disabled\)", m)
                for m in _messages(logger)
            )
            lang.enabled = True  # an enable action, the UI toggle, a relayed enable
            ch.arm(lang, True)  # what the enable side effect's ReArm does
            for cue in (v, lang):
                ch.disarm(cue, reason="stop_action")
            _until(
                lambda: v.loaded and lang.loaded,
                what="the video's restore walks through the language",
            )
            lang.enabled = False
            ch.disarm(lang, reason="disabled")  # the disable side effect
            ch.disarm(v, reason="stop_action")
            _until(_restored(v))
            time.sleep(0.2)
            assert not lang.loaded

    def test_o_a_member_whose_load_arm_failed_is_queued_by_mark_standing(self):
        players = Players()
        logger = MagicMock()
        ch = _handler()
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(a, b)
        players.fail.add(b.id)
        with _Ctx(_patches(players, logger)):
            ch.arm(root, True)
            ch.arm(a, True)
            ch._arm_ahead(a)
            assert not b.loaded
            players.fail.discard(b.id)
            _mark(ch, root, "load")
            _until(_restored(b), what="B queued by mark_standing and restored")
            assert b.id in _standing(ch)
            ch.disarm_all(reason="unload")
            assert _standing(ch) == set()
            ch.arm(b, True)
            ch.disarm(b, reason="cue_end")
            _never(_restored(b))
        assert any(
            c[0] == "warning" and str(b.id) in str(c) for c in logger.method_calls
        )

    def _armed_ids(self, players):
        return {i for i, _t in players.arms}

    def test_p_a_play_target_and_its_chain(self):
        players = Players()
        ch = _handler()
        x, y = _cue("X"), _cue("Y", post_go="pause")
        play = _cue("Play X", post_go="pause", action="play", target=x)
        root = _list(play, x, y)
        with _Ctx(_patches(players)):
            _load(ch, root)
            assert _standing(ch) >= {play.id, x.id, y.id} | self._armed_ids(players)

    def test_p_b_disabled_heads(self):
        players = Players()
        ch = _handler()
        d1 = _cue("D1", enabled=False)
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(d1, a, b)
        with _Ctx(_patches(players)):
            _load(ch, root)
            assert _standing(ch) >= {d1.id, a.id, b.id} | self._armed_ids(players)

    def test_p_c_the_target_of_a_disabled_play(self):
        players = Players()
        ch = _handler()
        x, y = _cue("X"), _cue("Y", post_go="pause")
        play = _cue("Play X", post_go="pause", action="play", target=x, enabled=False)
        root = _list(play, x, y)
        with _Ctx(_patches(players)):
            _load(ch, root)
            assert _standing(ch) >= {play.id, x.id, y.id}

    def test_p_d_where_the_walk_stops(self):
        players = Players()
        ch = _handler()
        a = _cue("A")
        remote = _cue("Remote", local=False)
        after_remote = _cue("After remote", post_go="pause")
        f1, f2, f3 = (_cue(n, post_go="pause") for n in ("F1", "F2", "F3"))
        nested_a = _cue("Nested A", post_go="pause")
        nested = _list(nested_a)
        root = _list(a, remote, after_remote, f1, f2, f3, nested)
        with _Ctx(_patches(players)):
            ch.arm(nested, True)
            ch.arm(nested_a, True)
            _load(ch, root)
            members = _standing(ch)
            assert a.id in members and root.id in members
            assert remote.id not in members  # the first non-local cue cuts it
            assert f3.id not in members
            assert {
                nested.id,
                nested_a.id,
            } <= members  # walked as the load walks nested lists
            assert members >= self._armed_ids(players)

    def test_p_d_a_cycle_terminates(self):
        players = Players()
        ch = _handler()
        a, b = _cue("A"), _cue("B")
        root = _list(a, b)
        b._target_object = a  # A -> B -> A
        with _Ctx(_patches(players)):
            done = _spawn(_load, ch, root)
            done["thread"].join(3)
            assert not done["thread"].is_alive(), "the dry run looped"
            assert _standing(ch) >= {a.id, b.id}

    def test_p_e_what_the_lookahead_really_armed(self):
        players = Players()
        ch = _handler()
        a = _cue("A", post_go="pause")
        b = _cue("B", post_go="pause")  # behind a pause: only the lookahead arms it
        root = _list(a, b)
        with _Ctx(_patches(players)):
            _load(ch, root)
            assert b.loaded, "precondition: the lookahead armed B"
            assert _standing(ch) >= {a.id, b.id} | self._armed_ids(players)


# --------------------------------------------------------------------------
# r, s, t: the change review of 5d472b5 (external, 2026-12-10), findings 1-3
# --------------------------------------------------------------------------


class TestChangeReview:
    def test_r_concurrent_puts_start_one_worker(self):
        """Two puts while the first worker is still starting: one worker.
        Its start is slowed down so the second put lands in that gap."""
        import threading

        created = []

        class SlowStart(threading.Thread):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

            def start(self):
                time.sleep(0.2)
                super().start()

        players = Players()
        ch = _handler()
        a, b = _cue("A", post_go="pause"), _cue("B", post_go="pause")
        with (
            _Ctx(_patches(players)),
            patch("cuemsengine.cues.CueHandler.Thread", SlowStart),
        ):
            epoch = ch._disarm_epoch
            t1 = _spawn(ch._restore_put, (a, epoch, 0, "cue_end"))
            time.sleep(0.05)
            t2 = _spawn(ch._restore_put, (b, epoch, 0, "cue_end"))
            t1["thread"].join(2)
            t2["thread"].join(2)
        assert len([t for t in created if t.name == "Restore"]) == 1

    def test_s_a_disarm_that_waited_spares_a_cue_armed_again_meanwhile(self):
        """The disarm waits on a claim; meanwhile a STOP moves the epoch and
        arms the cue again. Waking, it must leave that new arm alone."""
        players = Players()
        ch = _handler()
        b = _cue("B", post_go="pause")
        root = _list(b)
        with _Ctx(_patches(players)):
            _load(ch, root)
            serial = players.live[b.id]
            stuck = _ArmClaim(holder="publishing", started=time.monotonic())
            with ch._lock:
                ch._arming_registry()[b.id] = stuck
            t = _spawn(ch.disarm, b, reason="cue_end")
            _until(lambda: stuck.waiters == 1, what="the disarm waits")
            with ch._lock:  # a STOP and its re-arm, while the disarm sleeps
                ch._disarm_epoch = ch._disarm_epoch + 1
                b._armed_at = time.monotonic()
                ch._arming_registry().pop(b.id)
            stuck.event.set()
            t["thread"].join(2)
        assert t["result"] is False
        assert b.loaded and players.live.get(b.id) == serial

    def test_t_disarm_all_releases_a_cue_whose_claim_never_frees(self):
        """disarm_all has already taken the cue out of the armed list: after
        the claim wait times out it takes the claim over and releases the
        cue, instead of leaving it loaded and untracked."""
        players = Players()
        logger = MagicMock()
        ch = _handler()
        b = _cue("B", post_go="pause")
        root = _list(b)
        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            ch._ARM_WAIT_TIMEOUT_S = 0.2
            stuck = _ArmClaim(holder="stuck", started=time.monotonic())
            with ch._lock:
                ch._arming_registry()[b.id] = stuck
            ch.disarm_all(reason="stop")
            assert not b.loaded and b.id not in players.live
            with ch._lock:
                assert ch._arming_registry().get(b.id) is None
            assert ch.arm(b, True) and b.loaded  # a new arm is not blocked
        assert any(
            c[0] == "warning" and "taking over" in str(c) for c in logger.method_calls
        )

    def test_u_a_stop_during_the_chain_undoes_the_restore_and_says_so(self):
        """test3 AC5 a (2026-12-10): the walk published A, then a STOP came
        while it armed A's chain. The STOP released A, yet the walk returned
        later and logged "Restored A". The line must say the restore was
        undone, never that A is restored."""
        players = Players()
        logger = MagicMock()
        ch = _handler()
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(a, b)
        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            players.gates[a.id] = Event()
            players.gates[b.id] = Event()
            ch.disarm(a, reason="cue_end")
            _until(
                lambda: players.arms_of(a, restore_only=True),
                what="the worker arms A",
            )
            ch.disarm(b, reason="cue_end")  # unloaded when A's chain reaches it
            players.gates[a.id].set()
            _until(
                lambda: players.arms_of(b, restore_only=True),
                what="the walk published A and arms B",
            )
            assert a.loaded
            ch.disarm_all(reason="stop")
            players.gates[b.id].set()
            _until(
                lambda: any(
                    m.startswith("Restored ") or "undone" in m
                    for m in _messages(logger)
                ),
                what="the walk returned",
            )
            assert not a.loaded and not b.loaded
        msgs = _messages(logger)
        assert not [m for m in msgs if m.startswith("Restored ")], msgs
        assert any(
            m.startswith(f"Restore of ActionCue {a.id} undone") for m in msgs
        ), msgs

    def test_v_a_stop_between_the_check_and_the_line_waits_for_it(self):
        """Review of b91dcd6: the epoch and the loaded flags were read under
        the lock, but the lines were written after it was released, so a STOP
        in between still got "Restored" for a cue it had just released. A STOP
        is started from inside the first Restored line, the only place where
        that gap can be hit every time: at each Restored line the epoch must not
        have moved and the cue must still be loaded. Which thread has the lock
        next is free: B's line is then either Restored or undone, both true."""
        players = Players()
        logger = MagicMock()
        ch = _handler()
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(a, b)
        at_line = []  # (cue id, epoch moved?, cue loaded?) at each Restored line
        stop = {}

        def info(msg, *args, **kwargs):
            if not str(msg).startswith("Restored "):
                return
            if not stop:
                stop.update(_spawn(ch.disarm_all, reason="stop"))
                # Long enough for a STOP that the lock does not hold back.
                time.sleep(0.2)
            cue = a if str(msg).split()[2] == str(a.id) else b
            at_line.append((cue.id, ch._disarm_epoch != epoch, cue.loaded))

        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            epoch = ch._disarm_epoch
            # B unloaded first and held, so that one walk publishes both.
            players.gates[a.id] = Event()
            ch.disarm(a, reason="cue_end")
            _until(
                lambda: players.arms_of(a, restore_only=True),
                what="the worker arms A",
            )
            ch.disarm(b, reason="cue_end")
            logger.info.side_effect = info
            players.gates[a.id].set()
            _until(lambda: stop, what="a Restored line")
            stop["thread"].join(5.0)
            assert not stop["thread"].is_alive(), "the STOP never finished"
            _until(
                lambda: sum(
                    m.startswith("Restored ") or "undone" in m
                    for m in _messages(logger)
                )
                >= 2,
                what="one line per cue of the walk",
            )
        assert at_line and all(
            not moved and loaded for _id, moved, loaded in at_line
        ), at_line
        assert not a.loaded and not b.loaded

    def test_w_a_cue_released_again_before_the_walk_returns_says_so(self):
        """No STOP here: A, published by the walk, is released for another
        reason while its chain is still arming. The epoch is the same, so only
        the cue's own state can tell; B, still armed, is Restored."""
        players = Players()
        logger = MagicMock()
        ch = _handler()
        a, b = _cue("A"), _cue("B", post_go="pause")
        root = _list(a, b)
        with _Ctx(_patches(players, logger)):
            _load(ch, root)
            players.gates[a.id] = Event()
            players.gates[b.id] = Event()
            ch.disarm(a, reason="cue_end")
            _until(
                lambda: players.arms_of(a, restore_only=True),
                what="the worker arms A",
            )
            ch.disarm(b, reason="cue_end")
            players.gates[a.id].set()
            _until(
                lambda: players.arms_of(b, restore_only=True),
                what="the walk published A and arms B",
            )
            assert a.loaded
            ch.disarm(a, reason="error")  # not a reason that restores
            players.gates[b.id].set()
            _until(
                lambda: any(
                    m.startswith(f"Restored ActionCue {b.id} ")
                    for m in _messages(logger)
                ),
                what="the walk returned",
            )
            assert not a.loaded and b.loaded
        msgs = _messages(logger)
        assert not [
            m for m in msgs if m.startswith(f"Restored ActionCue {a.id} ")
        ], msgs
        assert any(
            m.startswith(f"Restore of ActionCue {a.id} undone: released again")
            for m in msgs
        ), msgs
