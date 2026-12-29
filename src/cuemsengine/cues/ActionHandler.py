# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

"""
Dedicated action-cue execution, extension hooks, and optional result sink.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from threading import Thread
from typing import Any, Callable, Literal, NamedTuple, Protocol

from cuemsutils.cues import ActionCue
from cuemsutils.cues.Cue import Cue
from cuemsutils.log import Logger

from ..comms.NodeCommunications import NodeCommunications
from ..comms.NodesHub import ActionType, NodeOperation, OperationType
from ..players.PlayerHandler import PLAYER_HANDLER
from ..tools.MtcListener import MtcListener
from . import chain_pass
from .run_cue import current_pass

# Actions supported by the engine runtime.
# The XSD schema (script.xsd ActionType) also defines these not-yet-implemented
# actions: load, unload, wait, pause_project, resume_project.
SUPPORTED_CUE_ACTIONS = frozenset(
    {
        "play",
        "pause",
        "stop",
        "enable",
        "disable",
        "fade_action",
        "fade_in",
        "fade_out",
        "go_to",
        "stop_project",
    }
)

# Project-scope actions act on the whole loaded project and carry no target
# (action_target is empty in the XML and None after parse). stop_project is
# the authored end of an unattended show (ClickUp 869fhjdq5): the handler is
# pure, NodeEngine._action_result_sink reports it to the controller, and the
# controller runs its own STOP path.
PROJECT_SCOPE_ACTIONS = frozenset({"stop_project"})

HookPhase = Literal["before_dispatch", "after_dispatch", "wrap_dispatch"]
RegistrationLayer = Literal["cue_layer", "node_layer"]

_ALL_ACTIONS: frozenset[str] = frozenset()


class CueOrchestrator(Protocol):
    """Subset of CueHandler needed by action dispatch (avoids circular import)."""

    def arm(self, cue: Cue, init: bool = False) -> bool: ...

    def disarm(self, cue: Cue) -> bool: ...

    def hide_if_started_later(self, cue: Cue, mark: Any, mtc: MtcListener) -> None: ...

    def go_from(
        self,
        start_cue: Cue,
        mtc: MtcListener,
        seed_ms: float | None = None,
    ) -> Thread | None: ...

    def cancel_pending_descendants(self, cue: Cue) -> int: ...

    def cancel_start_locked(self, cue: Cue, kind: str) -> bool: ...

    def fade_target_on(
        self, fade: Cue, start_ms: float | None, mtc: MtcListener
    ) -> bool: ...

    def run_over_locked(self, cue: Cue | None = None) -> bool: ...


def _filter_matches(action_type: str, filter_key: frozenset[str]) -> bool:
    if not filter_key:
        return True
    return action_type in filter_key


@dataclass
class ActionHookContext:
    """
    Context passed to extension hooks (stable field names for integrators).
    """

    cue: ActionCue
    target: Cue | None
    mtc: MtcListener
    action_type: str
    target_id: str | None
    outcome: dict | None = None
    cue_handler: CueOrchestrator | None = None
    frozen_mtc_ms: float | None = None


class ActionHandler:
    """
    Owns ActionCue validation, default handlers, hooks, and result delivery.
    """

    def __init__(self) -> None:
        self._cue_handler: CueOrchestrator | None = None
        self._lock = threading.Lock()
        self._hooks: dict[
            tuple[str, str, frozenset[str]], Callable[[ActionHookContext], Any]
        ] = {}
        self._result_sink: Callable[[dict], None] | None = None
        self._emit_enabled: bool = True

    # ---- binding ----

    def bind_cue_handler(self, cue_handler: CueOrchestrator) -> None:
        """Bind the singleton cue orchestrator (arm, go, armed lookups)."""
        self._cue_handler = cue_handler

    def set_result_sink(self, sink: Callable[[dict], None] | None) -> None:
        """
        Replace result delivery; None restores default (NNG via comms thread).
        """
        with self._lock:
            self._result_sink = sink

    def set_emit_enabled(self, enabled: bool) -> None:
        """When False, suppress outcome emission (useful in tests)."""
        with self._lock:
            self._emit_enabled = enabled

    def clear_action_extensions(self) -> None:
        """Remove all hooks and custom sink (for isolated tests)."""
        with self._lock:
            self._hooks.clear()
            self._result_sink = None
            self._emit_enabled = True

    # ---- registration ----

    def register_action_hook(
        self,
        phase: HookPhase,
        fn: Callable[[ActionHookContext], Any],
        *,
        source: RegistrationLayer = "cue_layer",
        action_types: frozenset[str] | None = None,
    ) -> None:
        """
        Register a hook; last registration wins for the same (phase, source,
        filter).
        """
        filter_key = action_types if action_types is not None else _ALL_ACTIONS
        key = (phase, source, filter_key)
        with self._lock:
            self._hooks[key] = fn

    def unregister_action_hook(
        self,
        phase: HookPhase,
        *,
        source: RegistrationLayer,
        action_types: frozenset[str] | None = None,
    ) -> None:
        filter_key = action_types if action_types is not None else _ALL_ACTIONS
        key = (phase, source, filter_key)
        with self._lock:
            self._hooks.pop(key, None)

    def finalize_node_layer_bindings(self) -> None:
        """
        Call from NodeEngine after comms are ready (extension point; default
        no-op).
        """
        return

    # ---- hook resolution ----

    def _matching_hooks(
        self, phase: HookPhase, action_type: str
    ) -> list[tuple[str, Callable[[ActionHookContext], Any]]]:
        """Return (layer, fn) pairs: cue_layer first, then node_layer."""
        with self._lock:
            items = list(self._hooks.items())
        cue_hooks: list[tuple[str, Callable[[ActionHookContext], Any]]] = []
        node_hooks: list[tuple[str, Callable[[ActionHookContext], Any]]] = []
        for (ph, layer, filter_key), fn in items:
            if ph != phase or not _filter_matches(action_type, filter_key):
                continue
            if layer == "cue_layer":
                cue_hooks.append((layer, fn))
            else:
                node_hooks.append((layer, fn))
        return cue_hooks + node_hooks

    def _wrap_for_action(
        self, layer: RegistrationLayer, action_type: str
    ) -> Callable[..., Any] | None:
        with self._lock:
            best_specific: Callable[..., Any] | None = None
            best_all: Callable[..., Any] | None = None
            for (ph, src, filter_key), fn in self._hooks.items():
                if ph != "wrap_dispatch" or src != layer:
                    continue
                if not filter_key:
                    best_all = fn
                elif action_type in filter_key:
                    best_specific = fn
            return best_specific if best_specific is not None else best_all

    # ---- result delivery ----

    def _emit_outcome(self, outcome: dict) -> None:
        with self._lock:
            sink = self._result_sink
            emit = self._emit_enabled
        if not emit:
            return
        if sink is not None:
            try:
                sink(outcome)
            except Exception as exc:
                Logger.error(f"Custom action result sink raised: {exc}")
            return
        self._default_result_sink(outcome)

    def _default_result_sink(self, outcome: dict) -> None:
        ch = self._cue_handler
        if ch is None:
            return
        ct: NodeCommunications | None = getattr(ch, "communications_thread", None)
        if ct is None:
            return
        try:
            op = NodeOperation(
                type=OperationType.STATUS,
                action=ActionType.UPDATE,
                sender=ct.node_id,
                target="action_cue_outcome",
                data=public_outcome(outcome),
            )
            ct.send_operation(op, timeout=0.1)
        except Exception as exc:
            Logger.debug(f"Default action outcome emit skipped: {exc}")

    # ---- main dispatch ----

    def execute_action(
        self,
        cue: ActionCue,
        mtc: MtcListener,
        frozen_mtc_ms: float | None = None,
    ) -> dict:
        action_type = cue.action_type
        target = cue._action_target_object

        if action_type not in SUPPORTED_CUE_ACTIONS:
            reason = f"Unsupported action_type: {action_type!r}"
            Logger.warning(reason)
            out = self._action_result("rejected", action_type, None, reason)
            self._emit_outcome(out)
            return out

        if target is None and action_type not in PROJECT_SCOPE_ACTIONS:
            reason = (
                f"Missing target for {action_type} "
                f"(action_target={cue.action_target!r})"
            )
            Logger.warning(reason)
            out = self._action_result("rejected", action_type, None, reason)
            self._emit_outcome(out)
            return out

        target_id = getattr(target, "id", None)
        ctx = ActionHookContext(
            cue=cue,
            target=target,
            mtc=mtc,
            action_type=action_type,
            target_id=target_id,
            outcome=None,
            cue_handler=self._cue_handler,
            frozen_mtc_ms=frozen_mtc_ms,
        )

        # before_dispatch hooks
        for _layer, hook_fn in self._matching_hooks("before_dispatch", action_type):
            try:
                hook_fn(ctx)
            except Exception as exc:
                reason = f"before_dispatch hook raised {type(exc).__name__}: {exc}"
                Logger.error(reason)
                out = self._action_result("failed", action_type, target_id, reason)
                self._emit_outcome(out)
                return out

        handler = _ACTION_HANDLERS.get(action_type)
        if handler is None:
            reason = f"No handler registered for {action_type}"
            Logger.error(reason)
            out = self._action_result("failed", action_type, target_id, reason)
            self._emit_outcome(out)
            return out

        ch = self._cue_handler

        def run_default() -> dict:
            return handler(ch, cue, target, mtc, frozen_mtc_ms)

        def apply_wraps() -> dict:
            inner: Callable[[], dict] = run_default
            for layer in ("node_layer", "cue_layer"):
                wfn = self._wrap_for_action(layer, action_type)
                if wfn is None:
                    continue
                prev = inner

                def make_wrapped(
                    w: Callable[..., Any] = wfn, p: Callable[[], dict] = prev
                ) -> Callable[[], dict]:
                    def _w() -> dict:
                        return w(ctx, p)

                    return _w

                inner = make_wrapped()
            return inner()

        dispatch_exc: bool
        try:
            has_wrap = any(
                self._wrap_for_action(layer, action_type) is not None
                for layer in ("cue_layer", "node_layer")
            )
            if has_wrap:
                result = apply_wraps()
            else:
                result = run_default()
            dispatch_exc = False
        except Exception as exc:
            dispatch_exc = True
            reason = f"{action_type} on {target_id} raised {type(exc).__name__}: {exc}"
            Logger.error(reason)
            result = self._action_result("failed", action_type, target_id, reason)

        ctx.outcome = result

        # after_dispatch hooks (skipped if default handler raised)
        if not dispatch_exc:
            for _layer, hook_fn in self._matching_hooks("after_dispatch", action_type):
                try:
                    hook_fn(ctx)
                except Exception as exc:
                    reason = f"after_dispatch hook raised {type(exc).__name__}: {exc}"
                    Logger.error(reason)
                    result = self._action_result(
                        "failed", action_type, target_id, reason
                    )
                    ctx.outcome = result
                    break
            scope = target_id if target_id is not None else "project"
            Logger.info(
                f'Action {action_type} on {scope}: {result["status"]}'
                + (f' ({result["reason"]})' if result.get("reason") else "")
            )

        self._emit_outcome(result)
        return result

    @staticmethod
    def _action_result(
        status: str,
        action_type: str,
        target_id: str | None,
        reason: str | None = None,
        origin_cue_id: str | None = None,
    ) -> dict:
        out = {
            "status": status,
            "action_type": action_type,
            "target_id": target_id,
            "reason": reason,
        }
        if origin_cue_id is not None:
            # Project-scope actions have no target; the sink needs to know
            # WHICH cue fired (the controller names it in its journal line).
            out["origin_cue_id"] = origin_cue_id
        return out


def public_outcome(outcome: dict) -> dict:
    """An outcome as it goes on the bus: without the keys that are private
    to this process (they start with "_" and hold objects)."""
    return {k: v for k, v in outcome.items() if not str(k).startswith("_")}


# ---------------------------------------------------------------------------
# Per-action helpers
# ---------------------------------------------------------------------------


def _ready_action_target(action: str, target: Cue, ch: CueOrchestrator) -> dict | None:
    """The target of a go_to must be enabled (1amfwm7jnqf, D34): no
    arm runs inside an action's step, so a slow or failing arm never holds
    the actions behind it. Returns a failure result dict, or None.

    A fade asks fade_target_on instead (1amfwm7qc40).

    play / fade_in do not call this: they enter the target's chain whatever
    its flag (a disabled target passes silent with its waits, D28) and the
    target's own thread arms it (D34)."""
    target_id = getattr(target, "id", None)
    if not chain_pass.cue_enabled(target):
        return ActionHandler._action_result(
            "failed", action, target_id, "Target is disabled"
        )
    return None


@contextmanager
def _live_run(ch: CueOrchestrator):
    """Holds the cue handler's lock; yields False when a STOP or a load has
    ended the run the action belongs to (CueHandler.run_over_locked, the
    rule): the action does nothing then. Not reentrant."""
    lock = getattr(ch, "_lock", None)
    over = getattr(ch, "run_over_locked", None)
    with lock if lock is not None else nullcontext():
        yield not (callable(over) and over() is True)


def _run_is_over(action: str, target_id: str | None) -> dict:
    return ActionHandler._action_result(
        "rejected", action, target_id, "A STOP or a load ended its run"
    )


def _arm_in_background(target: Cue, ch: CueOrchestrator, action: str) -> None:
    """go_to's arm, off the action's step (D34). Never raises."""
    # The run it is asked in: a STOP on the way wins.
    epoch = getattr(current_pass(), "arm_epoch", None)
    guard = {} if epoch is None else {"epoch": epoch}

    def run():
        try:
            ch.arm(target, init=True, **guard)
        except Exception as exc:
            Logger.error(f"{action}: arming {target.id} failed: {exc}")

    threading.Thread(target=run, daemon=True, name=f"ActionArm:{target.id}").start()


# ---------------------------------------------------------------------------
# Per-action handlers (module-level; signature: (cue_handler, action_cue,
# target, mtc, frozen_mtc_ms))
#
# action_cue is the originating ActionCue/FadeCue (cue.action_type drives
# dispatch);
# target is the resolved cue._action_target_object. Most handlers only need
# target;
# fade_action needs both (action_cue carries fade params, target is what gets
# faded).
# ---------------------------------------------------------------------------


def _handle_play(
    ch: CueOrchestrator,
    _action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    target_id = target.id
    # D28 (S17), D34: the play enters the target's chain whatever its flag (a
    # disabled target passes silent with its waits) and arms nothing: the
    # target's own thread arms it, late if the arm is slow.
    # No `target._stop_requested = False` here (869feynrj S0-9): unlocked, it
    # could un-pause a pass paused < 20 ms earlier; go()'s commit section
    # clears it under the lock for the pass it starts.
    try:
        # go_from (not go): walk the target's post_go='go' chain to THIS node's
        # first local+enabled cue. A plain go() bails when `target` is local to
        # another node, dropping this node's own cues on a cross-node loop-back
        # (circular project). See CueHandler.go_from.
        with chain_pass.entry(why="play"):
            ch.go_from(target, mtc, frozen_mtc_ms)
    except Exception as exc:
        return ActionHandler._action_result("failed", "play", target_id, str(exc))
    return ActionHandler._action_result("applied", "play", target_id)


class _StopMark(NamedTuple):
    """What a stop / pause / fade_out action left on its target, read in the
    hold that set the flags (1amfwm7qc43): the run it found. What the action
    does afterwards it does to that run only; a start of the target that came
    in between owns the target and the cues behind it."""

    generation: int
    run: Any  # the target's chain_pass.Pass, None if it never ran
    child: Cue | None = None  # a CueList's child it had on stage


def _cancel_chain_behind(
    ch: CueOrchestrator, target: Cue, action: str, mark: _StopMark, until: Any = None
) -> None:
    """Take the target's scheduled Auto-continue descendants down with it.

    Auto continue dispatches the whole chain at the trigger, so the cues after
    the target are already parked on their own anchors by the time an action
    stops it. They must not fire — a chained cue only exists because its
    predecessor ran. Cues that are already playing are left alone, and all of
    them if the target was started again since ``mark``.
    """
    try:
        # D9 (1amfwm7jnqf): up to the stop action itself.
        ch.cancel_pending_descendants(target, until=until, mark=mark)
    except Exception as exc:
        # The stop itself already applied; losing the sweep must not turn a
        # successful stop into a failed action.
        Logger.error(
            f"{action}: could not cancel cues chained after {target.id}: {exc}"
        )


def _flag_stop(
    ch: CueOrchestrator, target: Cue, action: str
) -> _StopMark | bool | None:
    """Set a stop / pause / fade_out action's flags on its target (869feynrj
    S0-8): under the cue handler's lock, with the ``/cancelstart`` its player
    needs in the same section (§4.3); the lock is released before the caller
    cascades, since cancel_pending_descendants takes it again (non-reentrant).

    stop / pause of a target on stage (D12): ``stop_of_playing``, the player
    fades and the disarm's disconnect waits for it. A pending start:
    ``cancel``. fade_out never disarms and leaves a playing target sounding
    (today's behaviour), so only a pending start is cancelled. Returns the mark
    it left; False, changing nothing, when stop / pause find the target already
    stopped; None when the action's own run is over."""
    with _live_run(ch) as alive:
        if not alive:
            return None
        if action != "fade_out" and getattr(target, "_stop_requested", False):
            return False
        revealed = getattr(target, "_revealed", False)
        child = getattr(target, "_marked_child", None)
        if getattr(child, "_revealed", False) is not True:
            child = None
        target._stop_requested = True
        if action != "pause":
            # Deliberately no generation bump for a pause: the postwait tail
            # relies on that.
            target._go_generation = getattr(target, "_go_generation", 0) + 1
        cancel = getattr(ch, "cancel_start_locked", None)
        if callable(cancel) and (action != "fade_out" or not revealed):
            cancel(target, "stop_of_playing" if revealed else "cancel")
        return _StopMark(
            getattr(target, "_go_generation", 0),
            getattr(target, "_pass", None),
            child,
        )


def _handle_pause(
    ch: CueOrchestrator,
    _action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    target_id = target.id
    flagged = _flag_stop(ch, target, "pause")
    if flagged is None:
        return _run_is_over("pause", target_id)
    if not flagged:
        return ActionHandler._action_result(
            "applied_no_change", "pause", target_id, "Already stopped/paused"
        )
    # The target's chain: those cues were dispatched only because this one
    # was going to run.
    _cancel_chain_behind(ch, target, "pause", flagged, until=_action_cue)
    # Design §5: a stop decides here; what waits for it may go (stops due
    # together still fall together, before the sleep and the disarm).
    chain_pass.release_step()
    return ActionHandler._action_result("applied", "pause", target_id)


def _handle_stop(
    ch: CueOrchestrator,
    _action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    target_id = target.id
    flagged = _flag_stop(ch, target, "stop")
    if flagged is None:
        return _run_is_over("stop", target_id)
    if not flagged:
        return ActionHandler._action_result(
            "applied_no_change", "stop", target_id, "Already stopped"
        )
    _cancel_chain_behind(ch, target, "stop", flagged, until=_action_cue)
    # Design §5: a stop decides here; what waits for it may go (stops due
    # together still fall together, before the sleep and the disarm).
    chain_pass.release_step()
    # Allow loop_cue to see _stop_requested and exit (polls every 20ms); also
    # covers a selfgate player's fade (D12), which the disconnect waits for.
    time.sleep(0.1)
    try:
        if not ch.disarm(target, reason="stop_action", mark=flagged):
            # A play at the same instant has it (1amfwm7qc43).
            ch.hide_if_started_later(target, flagged, mtc)
    except Exception as exc:
        return ActionHandler._action_result("failed", "stop", target_id, str(exc))
    return ActionHandler._action_result("applied", "stop", target_id)


def _action_instant(action_cue: Any, mtc: MtcListener, frozen_mtc_ms) -> float:
    """The instant an action acts at: its start (the frozen anchor), else the
    MTC now."""
    if frozen_mtc_ms is not None:
        return float(frozen_mtc_ms)
    try:
        return float(mtc.main_tc.milliseconds_exact)
    except Exception:
        return 0.0


def _toggle(
    action: str, action_cue: Any, target: Cue, mtc, frozen_mtc_ms, ch=None
) -> dict:
    """An enable / disable ActionCue (1amfwm7jnqf, D31 d, S72): it writes the
    flag at its start on every node, after the UI toggles that count there
    and before the others, which keep the last word
    (chain_pass.action_toggle). Its "already enabled / disabled" guard then
    only decides whether the side effects run (NodeEngine._action_result_sink
    reacts to 'applied')."""
    target_id = target.id
    value = action == "enable"
    p = getattr(action_cue, "_pass", None)
    root = getattr(p, "root_seq", 0) or 0
    place = p.place_of(action_cue) if p is not None else None
    instant = _action_instant(action_cue, mtc, frozen_mtc_ms)
    # 1amfwm7k6dv (F4): the flag before, the write and the report are one
    # hold of the flag lock, so a UI toggle is wholly before this action or
    # wholly after it, and the report says what THIS write left. Nothing
    # waits in the hold: chain_pass code and a log line only.
    # CueHandler._lock first, then the flag lock, as stop_all_cues takes them.
    with _live_run(ch) as alive, chain_pass._FLAG_LOCK:
        if not alive:
            return _run_is_over(action, target_id)
        before = chain_pass.cue_enabled(target)
        live = chain_pass.action_toggle(target, value, instant, root, place)
        report = (
            chain_pass.action_report(target, live) if bool(live) != before else None
        )
    if bool(live) == before:
        return ActionHandler._action_result(
            "applied_no_change",
            action,
            target_id,
            "Already enabled" if value else "Already disabled",
        )
    out = ActionHandler._action_result("applied", action, target_id)
    if report is not None:
        # Private to this process (keys starting with "_" never go on the
        # bus): the target OBJECT and the report made in the hold, for
        # NodeEngine._action_result_sink.
        out["_flag"] = (target, report)
    return out


def _handle_enable(
    ch: CueOrchestrator,
    action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    # A flag write. The arm/pre-load side effect for the newly enabled cue
    # (async ReArm, retake) lives in NodeEngine._action_result_sink, which
    # reacts to this handler's 'applied' outcome.
    return _toggle("enable", action_cue, target, mtc, frozen_mtc_ms, ch)


def _handle_disable(
    ch: CueOrchestrator,
    action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    # A flag write. The disarm-if-idle / retake side effect lives in
    # NodeEngine._action_result_sink (guarded by the cue's _playing flag).
    return _toggle("disable", action_cue, target, mtc, frozen_mtc_ms, ch)


def _handle_fade_in(
    ch: CueOrchestrator,
    _action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    # TODO: implement fade envelope; currently identical to play
    Logger.info("fade_in treated as play (fade envelope not yet implemented)")
    target_id = target.id
    # As play (D28, D34): enters the target's chain, arms nothing.
    # S0-9: no unlocked `target._stop_requested = False` (see _handle_play).
    try:
        # go_from (not go): same cross-node walk as play — a plain go() would
        # drop other nodes' cues on a chain owned by the target's node.
        with chain_pass.entry(why="fade_in"):
            ch.go_from(target, mtc, frozen_mtc_ms)
    except Exception as exc:
        return ActionHandler._action_result("failed", "fade_in", target_id, str(exc))
    return ActionHandler._action_result("applied", "fade_in", target_id)


def _handle_fade_out(
    ch: CueOrchestrator,
    _action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    # TODO: implement fade envelope; currently identical to stop.
    # Also has the same zombie-process bug as the old stop handler:
    # bumps _go_generation but does not call disarm(), so player processes
    # are not cleaned up. Fix when implementing real fade behavior.
    Logger.info("fade_out treated as stop (fade envelope not yet implemented)")
    target_id = target.id
    flagged = _flag_stop(ch, target, "fade_out")
    if flagged is None:
        return _run_is_over("fade_out", target_id)
    _cancel_chain_behind(ch, target, "fade_out", flagged, until=_action_cue)
    # Design §5: a stop decides here; what waits for it may go (stops due
    # together still fall together, before the sleep and the disarm).
    chain_pass.release_step()
    return ActionHandler._action_result("applied", "fade_out", target_id)


def _handle_go_to(
    ch: CueOrchestrator,
    _action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    # TODO: implement seek/position navigation; currently only arms the target
    Logger.info("go_to only arms target (seek not yet implemented)")
    target_id = target.id
    fail = _ready_action_target("go_to", target, ch)
    if fail is not None:
        return fail
    if getattr(target, "_local", False) and not getattr(target, "loaded", False):
        _arm_in_background(target, ch, "go_to")
    return ActionHandler._action_result("applied", "go_to", target_id)


def _handle_stop_project(
    ch: CueOrchestrator,
    action_cue: Any,
    _target: Cue | None,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    """The authored end of the show (ClickUp 869fhjdq5). Project scope: no
    target.

    Pure on purpose: nothing is stopped here and nothing is sent. The node
    must not stop itself, or two stop paths would race (its own, and the
    controller's STOP that follows). NodeEngine._action_result_sink reacts to
    this 'applied' outcome by sending the controller a STATUS op; the
    controller validates it (adopted sender, cue in project, current run) and
    runs stop_script, which is the operator STOP: running=no, every cue reset,
    nodes re-armed. The origin cue id travels in the outcome so the sink and
    the controller can name the cue.
    """
    with _live_run(ch) as alive:
        if not alive:
            return _run_is_over("stop_project", None)
        out = ActionHandler._action_result(
            "applied", "stop_project", None, origin_cue_id=str(action_cue.id)
        )
        # The run it ends, private to this process: the message leaves after
        # this hold, and must not name a run begun since (1amfwm7pwmh).
        out["_run_seq"] = getattr(getattr(ch, "_follow", None), "run_seq", None)
        return out


def _handle_fade_action(
    ch: CueOrchestrator,
    action_cue: Any,
    target: Cue,
    mtc: MtcListener,
    frozen_mtc_ms: float | None = None,
) -> dict:
    """
    Execute a FadeCue: dispatch its FadeCommand. Its _start_mtc and _end_mtc
    are run_actionCue's, the same on every node, done or not.

    action_cue is the FadeCue (curve_type, target_value, duration). target is
    the
    resolved AudioCue/VideoCue that will be faded. The handler MUST NOT disarm
    target, set _fade_initial_volume, or call ch.go(target, mtc) — target is
    expected to be already playing. The FadeCue itself is held in the cue
    runner
    by loop_fadeCue until _end_mtc.
    """
    target_id = getattr(target, "id", None)
    motion_id = str(action_cue.id)

    # Decided at the fade's start, with its hand-over (CueHandler). A CueList's
    # child runs in its parent's pass and asks here.
    ctx = current_pass()
    if ctx is not None and ctx.owner is action_cue and ctx.fade_here is not None:
        here = ctx.fade_here
    else:
        here = ch.fade_target_on(action_cue, frozen_mtc_ms, mtc)
    if not here:
        return ActionHandler._action_result(
            "failed", "fade_action", target_id, "Target is disabled"
        )
    if not getattr(target, "loaded", False):
        # D34: no arm in the action's step. A target that is not loaded is
        # not playing: there is nothing to fade.
        return ActionHandler._action_result(
            "failed", "fade_action", target_id, "Target is not loaded"
        )

    gradient_client = PLAYER_HANDLER.get_gradient_client()
    if gradient_client is None:
        Logger.error(f"FadeCue {motion_id}: GradientClient not initialised")
        return ActionHandler._action_result(
            "failed",
            "fade_action",
            target_id,
            "GradientClient not initialised",
        )

    if frozen_mtc_ms is not None:
        start_mtc_ms = int(frozen_mtc_ms)
    else:
        start_mtc_ms = mtc.main_tc.milliseconds_rounded

    try:
        payloads = _build_fade_payload(target, action_cue, start_mtc_ms, motion_id)
    except (ValueError, TypeError) as exc:
        return ActionHandler._action_result(
            "failed", "fade_action", target_id, str(exc)
        )

    # In one hold of the cue handler's lock: a STOP cancels every fade once it
    # has ended the run, so a fade leaves before that or not at all.
    with _live_run(ch) as alive:
        if not alive:
            return _run_is_over("fade_action", target_id)
        # Dispatch ALL entries before mutating anything. If any OSC send fails the
        # target / FadeCue state must remain unchanged. Failure of one layer aborts
        # the rest — the partial dispatch will be cleared by the next cancel_all
        # (project stop or load).
        for entry in payloads:
            entry_motion_id = entry.pop("motion_id")
            try:
                gradient_client.send_fade(
                    motion_id=entry_motion_id,
                    osc_host="127.0.0.1",
                    osc_port=entry["osc_port"],
                    osc_path=entry["osc_path"],
                    start_value=entry["start_value"],
                    end_value=entry["end_value"],
                    start_mtc_ms=entry["start_mtc_ms"],
                    duration_ms=entry["duration_ms"],
                    curve_type=entry["curve_type"],
                    curve_params_json="{}",
                )
            except Exception as exc:
                Logger.error(
                    f"FadeCue {motion_id}: OSC dispatch to gradient-motiond"
                    f"failed "
                    f"(target={target_id} motion_id={entry_motion_id} "
                    f"osc={entry['osc_path']}): {exc}"
                )
                return ActionHandler._action_result(
                    "failed",
                    "fade_action",
                    target_id,
                    f"OSC dispatch failed: {exc}",
                )

        # Record each fade's end_value engine-side (NO OSC push — set_value would
        # jump the player to the final level instantly): gradient-motiond drives
        # the player directly, so the client mirror never sees the fade. Without
        # this, the next fade's start_value reads the pre-fade level.
        for entry in payloads:
            target._osc.record_value(entry["osc_path"], entry["end_value"])

    Logger.info(
        f"FadeCue {motion_id}: dispatched {len(payloads)} start_fade(s) "
        f"target={target_id} target_value={action_cue.target_value} "
        f"duration={action_cue.duration.milliseconds_rounded}ms"
    )
    return ActionHandler._action_result("applied", "fade_action", target_id)


def _build_fade_payload(
    target_cue: Cue, fade_cue: Any, start_mtc_ms: int, motion_id: str
) -> list[dict]:
    """Build FadeCommand body dicts from target_cue + fade_cue.

    Returns a list of dicts (one per OSC endpoint). For AudioCue this is a
    single-element list; for VideoCue, one entry per layer in `_layer_ids`,
    each with its own osc_path and a layer-suffixed `motion_id` so
    gradient-motiond
    can track per-layer completion.

    Field names mirror the C++ parser at gradient-motion-engine
    src/signal/FadeCommand.cpp parseStartFade: end_value (not target_value),
    start_mtc_ms (not start_time). end_value is normalised to OSC scale
    0.0-1.0 from FadeCue.target_value's UI scale 0-100; gradient-motiond
    forwards end_value directly to OSC without further unit conversion.

    start_value's source of truth is target_cue._osc (an AudioClient /
    VideoClient — a PlayerClient subclass): whatever level is currently live
    on the player, since external actors (OSC UI controls, other cues) can
    change it after the cue was armed. The CuemsScript-stored level
    (AudioCue.master_vol / VideoCue.opacity, both 0-100 int, same UI scale as
    target_value) is deployed to the client as its initial value when the
    cue is armed (arm_videoCue) / run (run_audioCue) — it is only consulted
    here as a fallback, via get_value_if_set(), for the case where nothing
    has been deployed to the client yet. Falls back further to 100 (full
    volume/opacity) when even the script field is absent, matching each
    field's own REQ_ITEMS default in cuemsutils.
    """
    from cuemsutils.cues import AudioCue, VideoCue

    # Parser-built FadeCues bypass the utils setter (GenericParser assigns via
    # dict.__setitem__), so duration can arrive as None or zero. gradient-motiond
    # drops dur <= 0 over fire-and-forget UDP — without this guard the fade
    # would report "applied" and record_value a level that never happened.
    duration = fade_cue.duration
    duration_ms = getattr(duration, "milliseconds_rounded", None)
    if not isinstance(duration_ms, (int, float)) or duration_ms <= 0:
        raise ValueError(
            f"FadeCue {motion_id}: duration must be greater than zero "
            f"(got {duration!r}); fix the fade duration in the project"
        )

    curve_type = fade_cue.curve_type
    curve_type_str = (
        curve_type.value if hasattr(curve_type, "value") else str(curve_type)
    )
    end_value = float(fade_cue.target_value) / 100.0

    def _entry(osc_path: str, entry_motion_id: str, script_default: float) -> dict:
        live_value = target_cue._osc.get_value_if_set(osc_path)
        start_value = live_value if live_value is not None else script_default
        return {
            "motion_id": entry_motion_id,
            "osc_port": target_cue._osc.remote_port,
            "osc_path": osc_path,
            "start_value": start_value,
            "end_value": end_value,
            "start_mtc_ms": start_mtc_ms,
            "duration_ms": duration_ms,
            "curve_type": curve_type_str,
        }

    if isinstance(target_cue, AudioCue):
        master_vol = getattr(target_cue, "master_vol", 100)
        ratio_value = float(master_vol) / 100.0
        return [_entry("/volmaster", motion_id, ratio_value)]

    if isinstance(target_cue, VideoCue):
        layer_ids = getattr(target_cue, "_layer_ids", []) or []
        if not layer_ids:
            raise ValueError(
                f"VideoCue {getattr(target_cue, 'id', None)} has no _layer_ids"
            )
        opacity = getattr(target_cue, "opacity", 100)
        ratio_value = float(opacity) / 100.0
        return [
            _entry(
                f"/videocomposer/layer/{layer_id}/opacity",
                f"{motion_id}_{layer_id}",
                ratio_value,
            )
            for layer_id in layer_ids
        ]

    raise ValueError(
        f"FadeCue target is not an AudioCue or VideoCue: "
        f"{type(target_cue).__name__}"
    )


_ACTION_HANDLERS: dict[
    str, Callable[[Any, Any, Cue, MtcListener, "float | None"], dict]
] = {
    "play": _handle_play,
    "pause": _handle_pause,
    "stop": _handle_stop,
    "enable": _handle_enable,
    "disable": _handle_disable,
    "fade_action": _handle_fade_action,
    "fade_in": _handle_fade_in,
    "fade_out": _handle_fade_out,
    "go_to": _handle_go_to,
    "stop_project": _handle_stop_project,
}

ACTION_HANDLER = ActionHandler()
