# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

from functools import singledispatch
from time import sleep

from cuemsutils.cues import ActionCue, AudioCue, CueList, DmxCue, VideoCue
from cuemsutils.cues.Cue import Cue
from cuemsutils.cues.FadeCue import FadeCue
from cuemsutils.log import Logger

from ..players.PlayerHandler import PLAYER_HANDLER
from ..players.StartGate import START_GATE
from ..tools.MtcListener import CTimecode, MtcListener
from . import loop_mode
from .run_cue import current_pass, still_own

# Node-side throttle constant for future cue percentage updates sent to the
# Controller via NNG (Tier 1 of the two-tier throttle strategy).
# Each cue independently limits its update rate to this value.
# At 2 Hz with 5 concurrent cues across 2 remote nodes the Controller receives
# ~20 NNG msg/s (~4 KB/s over LAN) -- well within the NNG receiver budget.
# The Controller applies a second throttle (CUE_BROADCAST_MIN_INTERVAL in
# ControllerEngine) before forwarding updates to the UI via WebSocket (Tier 2).
# To enable percentage updates: uncomment the throttled block inside each
# loop_*Cue polling loop and increase this value if smoother UI is needed.
CUE_STATUS_UPDATE_HZ = 2


def _start_of_last_loop(cue, loop_counter: int, on_last_loop) -> None:
    """Call on_last_loop at the start of the last of several loops: the
    previous iteration has re-based _end_mtc to the final end by now."""
    if on_last_loop is not None and cue.loop > 1 and loop_counter == cue.loop - 1:
        try:
            on_last_loop()
        except Exception as e:
            Logger.error(f"Last-loop callback of cue {cue.id} failed: {e}")


@singledispatch
def loop_cue(cue: Cue, mtc: MtcListener):
    """
    Loop a cue based on its type
    """
    pass


@loop_cue.register
def loop_cueList(cue: CueList, mtc: MtcListener):
    """
    Loop a CueList
    """
    pass


@loop_cue.register
def loop_actionCue(cue: ActionCue, mtc: MtcListener):
    """
    Loop an ActionCue
    """
    pass


@loop_cue.register
def loop_fadeCue(cue: FadeCue, mtc: MtcListener):
    """Hold a FadeCue in the cue runner for its full duration.

    The actual fade is driven by gradient-motiond over OSC; this loop simply
    blocks until the FadeCue's _end_mtc is reached so general cue lifecycle
    (auto-disarm of the FadeCue itself in go_threaded's end-of-cue path) only
    fires after the fade has elapsed. run_actionCue sets _end_mtc on every
    node, whether or not the fade goes out here, so every node lights the cue
    for the same time and hands over at the same instant (1amfwm7qc40). No
    end (no duration, or its target is off): there is nothing to hold.
    """
    end_mtc = getattr(cue, "_end_mtc", None)
    if end_mtc is None:
        return
    end_ms = end_mtc.milliseconds_rounded

    while mtc.main_tc.milliseconds_rounded < end_ms:
        if getattr(cue, "_stop_requested", False):
            Logger.info(f"FadeCue {cue.id} loop cancelled by stop request")
            return
        sleep(0.02)


def _superseded(cue):
    """Tells whether a newer GO has the cue. Compared with the generation of
    the pass this thread runs (go_threaded's context), not with the cue's as
    read here, after the reveal: a GO landing in between (H3) makes that the
    NEW pass's (869feynrj, review fix 6; 1amfwm7pwmh)."""
    ctx = current_pass()
    pass_gen = (
        ctx.gen
        if ctx is not None and ctx.owner is cue
        else getattr(cue, "_go_generation", 0)
    )
    return lambda: getattr(cue, "_go_generation", 0) != pass_gen


def _next_pass(cue, base_ms, done, pass_ms, duration) -> bool:
    """The start and the end of the pass after ``done`` passes, written on the
    cue: from the absolute instant with a pass length in ms (G20), else one
    ``duration`` after the last end. False, and nothing written, when the cue
    is no longer this thread's (1amfwm7pwmh)."""
    with still_own(cue) as own:
        if not own:
            return False
        last = cue._end_mtc
        if pass_ms is not None:
            cue._start_mtc = loop_mode.tc_at(last.framerate, base_ms + done * pass_ms)
            cue._end_mtc = loop_mode.tc_at(
                last.framerate, base_ms + (done + 1) * pass_ms
            )
        else:
            cue._start_mtc = CTimecode(framerate=last.framerate, frames=last.frames)
            cue._end_mtc = cue._start_mtc + duration
        return True


@loop_cue.register
def loop_audioCue(cue: AudioCue, mtc: MtcListener, on_last_loop=None):
    """Handle the audio media playback loop.

    Two modes (869ejxng3 + 1amfwm7e6cw, plan §4.5; see ``loop_mode``):

    * **wrap**: the player wraps the passes itself on P, gaplessly. The engine
      only keeps the timeline (every pass k, k = 0 included, from the absolute
      instants base + k·P and base + (k+1)·P), re-sends ``/loop`` per pass and
      applies the ack rules; no offset, no final ``/mtcfollow 0`` (the player
      ends by itself). A finite loop returns at its ``_end_mtc``.
    * **legacy**: today's per-pass offset re-anchor and final ``/mtcfollow 0``,
      on P when P is known, on the stored media duration otherwise; the start
      goes as ``/start_tod`` to a dayalign player, as ``/offset`` otherwise.

    A newer GO of the cue (``_go_generation``) ends this loop at once.

    Args:
        cue: The audio cue.
        mtc: The MIDI Time Code interface.
        on_last_loop: called once, at the start of the last of several loops,
            when the cue's final end is known (cross-node Auto follow,
            869fc8ytz). Never for a single or an endless loop.
    """
    Logger.info(
        f"Running audio cue loop {cue.id}, cue.loop={cue.loop}"
        f"(type={type(cue.loop).__name__})"
    )
    period = loop_mode.period_of(cue)
    stale = _superseded(cue)

    try:
        loop_counter = 0
        duration = CTimecode(cue.media.duration).return_in_other_framerate(
            mtc.main_tc.framerate
        )
        base_ms = cue._start_mtc.milliseconds_exact
        Logger.info(
            f"Audio duration: {duration}"
            + (f", P = {period.ms:.3f} ms" if period is not None else "")
            + f", _end_mtc: {cue._end_mtc.milliseconds_rounded}ms, "
            f"current MTC: {mtc.main_tc.milliseconds_rounded}ms, "
            f"mode: {'wrap' if loop_mode.wrap_active(cue) else 'legacy'}"
        )

        while cue.loop < 1 or loop_counter < cue.loop:
            if cue._stop_requested:
                Logger.info(f"Audio loop {cue.id} cancelled by stop request")
                return
            if stale():
                Logger.info(f"Audio loop {cue.id} superseded by a newer GO")
                return
            _start_of_last_loop(cue, loop_counter, on_last_loop)
            Logger.info(
                f"Audio loop iteration starting: loop_counter={loop_counter},"
                f"cue.loop={cue.loop}"
            )

            while mtc.main_tc.milliseconds_rounded < cue._end_mtc.milliseconds_rounded:
                if cue._stop_requested:
                    Logger.info(
                        f"Audio loop {cue.id} cancelled by stop request" f"(inner)"
                    )
                    return
                if stale():
                    Logger.info(f"Audio loop {cue.id} superseded by a newer GO (inner)")
                    return
                if loop_mode.wrap_active(cue):
                    player = PLAYER_HANDLER.audio_player(cue)
                    with still_own(cue) as own:
                        if own:
                            loop_mode.check_wrap_ack(cue, player)
                sleep(0.02)

            Logger.info(
                f"Audio iteration {loop_counter + 1} finished "
                f"(MTC={mtc.main_tc.milliseconds_rounded}ms reached "
                f"_end_mtc={cue._end_mtc.milliseconds_rounded}ms)"
            )
            loop_counter += 1

            will_loop_again = cue.loop < 1 or loop_counter < cue.loop
            Logger.info(
                f"After increment: loop_counter={loop_counter},"
                f"will_loop_again={will_loop_again}"
            )

            if cue._local and will_loop_again:
                pass_ms = period.ms if period is not None else None
                if not _next_pass(cue, base_ms, loop_counter, pass_ms, duration):
                    Logger.info(f"Audio loop {cue.id}: its run is over")
                    return

                if loop_mode.wrap_active(cue):
                    # The player wraps by itself: re-send /loop (idempotent; a
                    # lost datagram is healed by the next pass), no offset.
                    try:
                        cue._osc.set_value("/loop", loop_mode.loop_args(cue, period))
                    except Exception as e:
                        Logger.warning(f"Audio /loop re-send failed: {e}")
                    continue

                # Drift-sensitive: use _exact (float) rather than _rounded
                # (int)
                # to preserve sub-ms precision at NTSC framerates
                # (29.97/23.976).
                key, offset_to_go = loop_mode.start_message(
                    cue, cue._start_mtc.milliseconds_exact
                )

                Logger.info(
                    f"Loop {loop_counter}: setting offset={offset_to_go}"
                    f" (MTC={mtc.main_tc.milliseconds_rounded}ms,"
                    f" _start_mtc={cue._start_mtc.milliseconds_rounded}ms,"
                    f" _end_mtc={cue._end_mtc.milliseconds_rounded}ms)"
                )

                try:
                    cue._osc.set_value(key, offset_to_go)
                    Logger.info(
                        f"Audio offset sent: {offset_to_go}",
                        extra={"caller": cue.__class__.__name__},
                    )
                except Exception as e:
                    Logger.error(
                        f"Audio offset send failed: {e}",
                        extra={"caller": cue.__class__.__name__},
                    )

        Logger.info(
            f"Audio loop FINISHED: loop_counter={loop_counter}, cue.loop={cue.loop}"
        )
        if loop_mode.wrap_active(cue):
            # The player ends by itself at the end of its last pass; the
            # disarm after this return waits 2 frames for it (CueHandler).
            Logger.info(
                "Audio loop ended in wrap mode: no /mtcfollow 0",
                extra={"caller": cue.__class__.__name__},
            )
        elif cue._local:
            try:
                # Through the start gate (869feynrj §4.2): may_follow is
                # cleared with it, and a pass superseded meanwhile sends
                # nothing -- its /mtcfollow 0 would undo the new pass's follow.
                if START_GATE.follow_off(
                    PLAYER_HANDLER.audio_player(cue),
                    cue._osc,
                    still_current=lambda: not stale(),
                ):
                    Logger.info(
                        "Audio mtcfollow disabled",
                        extra={"caller": cue.__class__.__name__},
                    )
                else:
                    Logger.info(
                        f"Audio loop {cue.id} superseded at its end: no /mtcfollow 0"
                    )
            except Exception as e:
                Logger.warning(
                    f"Error disabling mtcfollow: {e}",
                    extra={"caller": cue.__class__.__name__},
                )

    except AttributeError:
        pass


@loop_cue.register
def loop_dmxCue(cue: DmxCue, mtc: MtcListener):
    """Handle the DMX cue duration wait.

    DMX scenes are fire-and-forget (sent once in run_dmxCue), so we only wait
    for the cue duration to elapse to maintain proper script timing.
    The cue._local guard is maintained for potential future looping
    implementation.

    Args:
        cue: The DmxCue
        mtc: The MIDI Time Code interface
    """
    try:
        # Future: uncomment to enable percentage progress updates.
        # last_status_update = 0.0
        while mtc.main_tc.milliseconds_rounded < cue._end_mtc.milliseconds_rounded:
            if cue._stop_requested:
                Logger.info(f"DMX loop {cue.id} cancelled by stop request")
                return
            sleep(0.02)
            # Future: uncomment to enable percentage progress updates.
            # Throttled to CUE_STATUS_UPDATE_HZ (Tier 1 / node-side).
            # _now = time.monotonic()
            # if _now - last_status_update >= 1.0 / CUE_STATUS_UPDATE_HZ:
            #     last_status_update = _now
            # _elapsed = mtc.main_tc.milliseconds_rounded -
            # cue._start_mtc.milliseconds_rounded
            # _total = cue._end_mtc.milliseconds_rounded -
            # cue._start_mtc.milliseconds_rounded
            #     if _total > 0:
            #         _pct = max(1, min(99, int(100 * _elapsed / _total)))
            # CUE_HANDLER.communications_thread.update_cue(cue.id, _pct,
            # timeout=0.1)

        if cue._local:
            pass

        Logger.debug(f"DMX cue {cue.id} duration elapsed")

    except AttributeError:
        pass


@loop_cue.register
def loop_videoCue(cue: VideoCue, mtc: MtcListener, on_last_loop=None):
    """Handle the video media playback loop.

    Manages looping behavior for all layers in cue._layer_ids via the single
    VideoClient in cue._osc. Two modes (869ejxng3 + 1amfwm7e6cw, §4.5; the
    mode was fixed at GO by run_videoCue, ``cue._video_wrap``):

    * **wrap**: the videocomposer wraps the layer on P and counts the passes
      itself (/loop [1, passes] + /loop/period). The engine keeps the timeline
      (pass k from base + k·P to base + (k+1)·P, k = 0 included, rounded once
      from the absolute instant, G20) and re-sends both per pass (a lost
      datagram is healed by the next pass, H10); no offset, no /loop 0 before
      the last pass. The layer is hidden at _end_mtc as today (H17).
    * **legacy**: today's per-pass offset re-anchor and /loop [0] before the
      last pass, on min(P, V) with a period (an old videocomposer, R24), on the
      stored media duration otherwise.

    on_last_loop: as for loop_audioCue.
    """
    Logger.info(
        f"Running video cue loop {cue.id}, cue.loop={cue.loop}"
        f"(type={type(cue.loop).__name__})"
    )
    stale = _superseded(cue)

    try:
        loop_counter = 0
        wrap = getattr(cue, "_video_wrap", False) is True
        pass_ms = (
            loop_mode.period_of(cue).ms if wrap else loop_mode.video_legacy_pass_ms(cue)
        )
        duration = CTimecode(cue.media.duration).return_in_other_framerate(
            mtc.main_tc.framerate
        )
        base_ms = cue._start_mtc.milliseconds_exact
        Logger.info(
            f"Video duration: {duration}, duration in frames:"
            f"{duration.frame_number} {duration.framerate}"
            + (f", pass {pass_ms:.3f} ms" if pass_ms is not None else "")
            + f", mode: {'wrap' if wrap else 'legacy'}"
        )
        Logger.info(
            f"Initial _end_mtc: {cue._end_mtc.milliseconds_rounded}ms,"
            f"current MTC: {mtc.main_tc.milliseconds_rounded}ms"
        )

        layer_ids = getattr(cue, "_layer_ids", [])

        # Tell the videocomposer to wrap frames at the loop boundary (instead
        # of clamping to the last frame) ONLY for a cue that really repeats.
        # A play-once cue must clamp: the videocomposer runs its display
        # latency (33 ms) ahead of MTC, so with wraparound on it reaches end
        # of file before the engine hides the layer and shows frame 0 again
        # (869fa89uh).
        if cue.loop != 1:
            if wrap:
                loop_mode.send_video_wrap(cue, layer_ids)
            else:
                for layer_id in layer_ids:
                    try:
                        cue._osc.set_value(f"/videocomposer/layer/{layer_id}/loop", [1])
                    except Exception as e:
                        Logger.error(f"Loop enable failed for layer {layer_id}: {e}")

        while cue.loop < 1 or loop_counter < cue.loop:
            if cue._stop_requested:
                Logger.info(f"Video loop {cue.id} cancelled by stop request")
                return
            if stale():
                Logger.info(f"Video loop {cue.id} superseded by a newer GO")
                return
            _start_of_last_loop(cue, loop_counter, on_last_loop)
            # Future: uncomment to enable percentage progress updates.
            # last_status_update = 0.0
            while mtc.main_tc.milliseconds_rounded < cue._end_mtc.milliseconds_rounded:
                if cue._stop_requested:
                    Logger.info(
                        f"Video loop {cue.id} cancelled by stop request (inner)"
                    )
                    return
                if stale():
                    Logger.info(f"Video loop {cue.id} superseded by a newer GO (inner)")
                    return
                sleep(0.02)
                # Future: uncomment to enable percentage progress updates.
                # Throttled to CUE_STATUS_UPDATE_HZ (Tier 1 / node-side).
                # _now = time.monotonic()
                # if _now - last_status_update >= 1.0 / CUE_STATUS_UPDATE_HZ:
                #     last_status_update = _now
                # _elapsed = mtc.main_tc.milliseconds_rounded -
                # cue._start_mtc.milliseconds_rounded
                # _total = cue._end_mtc.milliseconds_rounded -
                # cue._start_mtc.milliseconds_rounded
                #     if _total > 0:
                #         _pct = max(1, min(99, int(100 * _elapsed / _total)))
                # CUE_HANDLER.communications_thread.update_cue(cue.id, _pct,
                # timeout=0.1)

            Logger.info(
                f"Video iteration {loop_counter + 1} finished "
                f"(MTC={mtc.main_tc.milliseconds_rounded}ms reached "
                f"_end_mtc={cue._end_mtc.milliseconds_rounded}ms)"
            )
            loop_counter += 1

            will_loop_again = cue.loop < 1 or loop_counter < cue.loop

            if cue._local and will_loop_again:
                if not _next_pass(cue, base_ms, loop_counter, pass_ms, duration):
                    Logger.info(f"Video loop {cue.id}: its run is over")
                    return

                if wrap:
                    # The layer wraps by itself: re-send /loop + /loop/period
                    # (idempotent), no offset, no /loop 0 before the last pass.
                    loop_mode.send_video_wrap(cue, layer_ids)
                    continue

                offset_change_frames = -cue._start_mtc.frame_number

                Logger.info(
                    f"Loop {loop_counter}: setting offset={offset_change_frames}"
                )

                for layer_id in layer_ids:
                    try:
                        cue._osc.set_value(
                            f"/videocomposer/layer/{layer_id}/offset",
                            int(offset_change_frames),
                        )
                    except Exception as e:
                        Logger.error(f"Offset send failed for layer {layer_id}: {e}")

                # Last pass of a counted loop: stop wrapping (after the new
                # offset, so the layer never clamps mid-boundary) so the end
                # of this pass holds the last frame like a play-once cue.
                if cue.loop >= 1 and loop_counter + 1 >= cue.loop:
                    for layer_id in layer_ids:
                        try:
                            cue._osc.set_value(
                                f"/videocomposer/layer/{layer_id}/loop", [0]
                            )
                        except Exception as e:
                            Logger.error(
                                f"Loop disable failed for layer {layer_id}: {e}"
                            )

        Logger.info(f"Loop FINISHED: loop_counter={loop_counter}, cue.loop={cue.loop}")

    except AttributeError:
        pass
