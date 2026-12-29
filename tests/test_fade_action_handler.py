# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

"""Unit tests for the fade_action handler (US1) and related CueHandler methods.

Covers (per Phase 6 constraints):
- Single fade_action handler — no fade-up/fade-down distinction.
- _build_fade_payload returns list[dict]: 1 entry for AudioCue, N entries for
  - VideoCue
  (one per layer_id), each carrying its own layer-suffixed motion_id.
- Handler MUST NOT disarm target_cue, set _fade_initial_volume, or call ch.go.
- FadeCue is NOT registered in run_cue singledispatch — inherits ActionCue
  - branch via MRO.
- CueHandler pre-arms FadeCue.action_target unconditionally.
"""

from __future__ import annotations

from unittest.mock import MagicMock, call, patch

import pytest
from cuemsutils.cues import AudioCue, VideoCue
from cuemsutils.cues.FadeCue import FadeCue, FadeCurveType
from cuemsutils.tools.CTimecode import CTimecode

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_audio_cue(
    master_vol: int | None = None, client_live_value: float | None = None
) -> AudioCue:
    """master_vol=None leaves cuemsutils' own AudioCue REQ_ITEMS default (100)
    in place — i.e. "no volume predefined" at the CuemsScript level.

    client_live_value simulates AudioClient.get_value_if_set("/volmaster"):
    None (default) means nothing has been deployed to the client yet, so
    _build_fade_payload must fall back to master_vol; any other value means
    the client already holds a live value (e.g. deployed at run_audioCue
    time, or changed by an external actor) and it MUST win over master_vol.
    """
    cue = AudioCue()
    cue.enabled = True
    cue.loaded = True
    if master_vol is not None:
        cue.master_vol = master_vol
    cue._stop_requested = False
    cue._go_generation = 0
    osc = MagicMock()
    osc.remote_port = 12300
    osc.get_value_if_set = MagicMock(return_value=client_live_value)
    cue._osc = osc
    return cue


def _make_video_cue(
    opacity: int | None = None,
    layer_ids=None,
    client_live_value: float | None = None,
) -> VideoCue:
    """opacity=None leaves cuemsutils' own VideoCue REQ_ITEMS default (100)
    in place — i.e. "no opacity predefined" at the CuemsScript level.

    client_live_value simulates VideoClient.get_value_if_set(layer_opacity_path)
    — see _make_audio_cue's client_live_value docstring; same semantics.
    """
    cue = VideoCue()
    cue.enabled = True
    cue.loaded = True
    if opacity is not None:
        cue.opacity = opacity
    cue._stop_requested = False
    cue._go_generation = 0
    osc = MagicMock()
    osc.remote_port = 7000
    osc.get_value_if_set = MagicMock(return_value=client_live_value)
    cue._osc = osc
    cue._layer_ids = list(layer_ids) if layer_ids is not None else [2]
    return cue


def _make_fade_cue(
    target_cue, target_value: int = 80, curve_type=FadeCurveType.linear
) -> FadeCue:
    cue = FadeCue(
        {
            "action_target": str(target_cue.id),
            "target_value": target_value,
            "duration": "0:0:3:0",
            "curve_type": curve_type.value,
        }
    )
    cue._action_target_object = target_cue
    return cue


def _make_mtc(ms: int = 5000, framerate: float = 25.0):
    mtc = MagicMock()
    mtc.timecode = MagicMock()
    mtc.timecode.milliseconds_rounded = ms
    mtc.main_tc = MagicMock()
    mtc.main_tc.framerate = framerate
    mtc.main_tc.milliseconds_rounded = ms
    mtc.main_tc.milliseconds_exact = float(ms)
    # Real int frames so run_cue's live-MTC CTimecode construction (now used by
    # run_actionCue to stamp _start_mtc) doesn't choke on a MagicMock.
    mtc.main_tc.frames = int(round(ms / 1000 * framerate))
    return mtc


def _make_cue_handler(comms=None):
    """Minimal CueHandler-like object for handler injection."""
    ch = MagicMock()
    ch.communications_thread = comms or MagicMock()
    ch.arm = MagicMock(return_value=True)
    ch.go = MagicMock()
    ch.disarm = MagicMock()
    return ch


# ---------------------------------------------------------------------------
# fade_action in SUPPORTED_CUE_ACTIONS
# ---------------------------------------------------------------------------


def test_fade_action_in_supported_cue_actions():
    from cuemsengine.cues.ActionHandler import SUPPORTED_CUE_ACTIONS

    assert "fade_action" in SUPPORTED_CUE_ACTIONS


# ---------------------------------------------------------------------------
# _build_fade_payload — AudioCue (single-entry list)
# ---------------------------------------------------------------------------


class TestBuildFadePayloadAudio:
    def _build(self, master_vol=100, target_value=80, motion_id="fade-uuid"):
        from cuemsengine.cues.ActionHandler import _build_fade_payload

        target_cue = _make_audio_cue(master_vol=master_vol)
        fade_cue = _make_fade_cue(target_cue, target_value=target_value)
        payloads = _build_fade_payload(
            target_cue, fade_cue, start_mtc_ms=1234, motion_id=motion_id
        )
        return payloads, target_cue, fade_cue

    def test_audio_returns_single_entry_list(self):
        payloads, *_ = self._build()
        assert isinstance(payloads, list)
        assert len(payloads) == 1

    def test_audio_motion_id_is_base_motion_id(self):
        """
        AudioCue uses the base motion_id (no layer suffix — there's only one
        endpoint).
        """
        payloads, *_ = self._build(motion_id="my-fade-uuid")
        assert payloads[0]["motion_id"] == "my-fade-uuid"

    def test_audio_osc_port(self):
        payloads, target_cue, _ = self._build()
        assert payloads[0]["osc_port"] == target_cue._osc.remote_port

    def test_audio_osc_path(self):
        payloads, *_ = self._build()
        assert payloads[0]["osc_path"] == "/volmaster"

    def test_audio_start_value_from_stored_master_vol_when_client_unset(self):
        """
        When the client (AudioClient) hasn't had a value deployed to it yet
        (get_value_if_set returns None), start_value falls back to the
        CuemsScript-stored AudioCue.master_vol (0-100 int, normalised to
        OSC's 0.0-1.0 scale).
        """
        payloads, *_ = self._build(master_vol=60)
        assert payloads[0]["start_value"] == pytest.approx(0.6)

    def test_audio_start_value_defaults_to_100_when_no_master_vol_predefined(self):
        """
        When neither the client nor the script has a value (fresh AudioCue,
        nothing deployed yet), start_value must default to full volume
        (100 -> 1.0), matching AudioCue's own REQ_ITEMS default in
        cuemsutils.
        """
        payloads, *_ = self._build(master_vol=None)
        assert payloads[0]["start_value"] == pytest.approx(1.0)

    def test_audio_start_value_from_client_wins_over_stored_master_vol(self):
        """
        The client is the sole source of truth once a value has been
        deployed to it — an external actor (OSC UI, another cue) may have
        changed the live volume since the cue's master_vol was deployed at
        run_audioCue time, and that MUST be what a fade starts from, not
        the (now stale) CuemsScript value.
        """
        target_cue = _make_audio_cue(master_vol=60, client_live_value=0.35)
        fade_cue = _make_fade_cue(target_cue, target_value=80)
        from cuemsengine.cues.ActionHandler import _build_fade_payload

        payloads = _build_fade_payload(
            target_cue, fade_cue, start_mtc_ms=1234, motion_id="fade-uuid"
        )
        assert payloads[0]["start_value"] == pytest.approx(0.35)

    def test_audio_start_value_reads_via_get_value_if_set_not_get_value(self):
        """
        _build_fade_payload must consult get_value_if_set(osc_path) — not
        get_value(osc_path), which can't distinguish "never deployed" from
        "explicitly set to this value" on a fresh pyossia parameter.
        """
        target_cue = _make_audio_cue(master_vol=60)
        fade_cue = _make_fade_cue(target_cue, target_value=80)
        from cuemsengine.cues.ActionHandler import _build_fade_payload

        _build_fade_payload(
            target_cue, fade_cue, start_mtc_ms=1234, motion_id="fade-uuid"
        )
        target_cue._osc.get_value_if_set.assert_called_once_with("/volmaster")
        target_cue._osc.get_value.assert_not_called()

    def test_audio_end_value_normalised_to_unit_range(self):
        """
        FadeCue.target_value (UI scale 0-100) is sent as end_value (OSC scale
        0.0-1.0).
        """
        payloads, *_ = self._build(target_value=80)
        assert payloads[0]["end_value"] == pytest.approx(0.8)
        assert isinstance(payloads[0]["end_value"], float)

    def test_audio_start_time_passed_through(self):
        from cuemsengine.cues.ActionHandler import _build_fade_payload

        target_cue = _make_audio_cue()
        fade_cue = _make_fade_cue(target_cue)
        payloads = _build_fade_payload(
            target_cue, fade_cue, start_mtc_ms=7500, motion_id="fid"
        )
        assert payloads[0]["start_mtc_ms"] == 7500

    def test_audio_duration_ms_from_milliseconds_rounded(self):
        payloads, *_ = self._build()
        assert payloads[0]["duration_ms"] == 3000
        assert isinstance(payloads[0]["duration_ms"], int)

    def test_audio_curve_type_string(self):
        payloads, *_ = self._build()
        assert payloads[0]["curve_type"] == "linear"

    def test_audio_no_unwanted_envelope_fields(self):
        """
        Body MUST NOT contain NNG envelope fields (osc_host/curve_params
        injected by GradientClient).
        """
        payloads, *_ = self._build()
        for envelope_field in ("command", "osc_host", "curve_params"):
            assert envelope_field not in payloads[0]


# ---------------------------------------------------------------------------
# _build_fade_payload — VideoCue (one entry per layer_id)
# ---------------------------------------------------------------------------


class TestBuildFadePayloadVideoSingleLayer:
    def _build(
        self,
        opacity=100,
        target_value=100,
        layer_ids=(2,),
        motion_id="vid-fade",
    ):
        from cuemsengine.cues.ActionHandler import _build_fade_payload

        target_cue = _make_video_cue(opacity=opacity, layer_ids=layer_ids)
        fade_cue = _make_fade_cue(target_cue, target_value=target_value)
        payloads = _build_fade_payload(
            target_cue, fade_cue, start_mtc_ms=1234, motion_id=motion_id
        )
        return payloads, target_cue, fade_cue

    def test_video_single_layer_one_entry(self):
        payloads, *_ = self._build(layer_ids=(2,))
        assert len(payloads) == 1

    def test_video_single_layer_osc_port(self):
        payloads, *_ = self._build()
        assert payloads[0]["osc_port"] == 7000

    def test_video_single_layer_osc_path(self):
        payloads, *_ = self._build(layer_ids=(2,))
        assert payloads[0]["osc_path"] == "/videocomposer/layer/2/opacity"

    def test_video_single_layer_motion_id_suffixed(self):
        """
        VideoCue motion_id is suffixed with _{layer_id} even for a single
        layer.
        """
        payloads, *_ = self._build(layer_ids=(2,), motion_id="base-uuid")
        assert payloads[0]["motion_id"] == "base-uuid_2"

    def test_video_single_layer_start_value_from_stored_opacity_when_client_unset(
        self,
    ):
        """
        When the client (VideoClient) hasn't had a value deployed to this
        layer's opacity path yet (get_value_if_set returns None), start_value
        falls back to the CuemsScript-stored VideoCue.opacity (0-100 int,
        same UI scale as AudioCue.master_vol — NOT already a 0.0-1.0 float),
        normalised to OSC's 0.0-1.0 scale.
        """
        payloads, *_ = self._build(opacity=70)
        assert payloads[0]["start_value"] == pytest.approx(0.7)

    def test_video_single_layer_start_value_defaults_to_100_when_no_opacity_predefined(
        self,
    ):
        """
        When neither the client nor the script has a value (fresh VideoCue,
        nothing deployed yet), start_value must default to fully opaque
        (100 -> 1.0), matching VideoCue's own REQ_ITEMS default in
        cuemsutils.
        """
        payloads, *_ = self._build(opacity=None)
        assert payloads[0]["start_value"] == pytest.approx(1.0)

    def test_video_single_layer_start_value_from_client_wins_over_stored_opacity(self):
        """
        The client is the sole source of truth once a value has been
        deployed to this layer's opacity path — an external actor may have
        changed the live opacity since arm_videoCue deployed the cue's
        stored opacity, and that MUST be what a fade starts from.
        """
        target_cue = _make_video_cue(opacity=70, layer_ids=(2,), client_live_value=0.15)
        fade_cue = _make_fade_cue(target_cue, target_value=100)
        from cuemsengine.cues.ActionHandler import _build_fade_payload

        payloads = _build_fade_payload(
            target_cue, fade_cue, start_mtc_ms=1234, motion_id="vid-fade"
        )
        assert payloads[0]["start_value"] == pytest.approx(0.15)

    def test_video_single_layer_opacity_range_is_0_to_100_int_not_0_to_1_float(self):
        """
        opacity=60 (an int on the 0-100 UI scale) must produce start_value
        0.6 — not 60.0 (unnormalised) and not 0.006 (double-normalised, as
        would happen if opacity were mistakenly already treated as a 0.0-1.0
        float and divided by 100 again).
        """
        payloads, *_ = self._build(opacity=60)
        assert payloads[0]["start_value"] == pytest.approx(0.6)
        assert payloads[0]["start_value"] != pytest.approx(60.0)
        assert payloads[0]["start_value"] != pytest.approx(0.006)


class TestBuildFadePayloadVideoMultiLayer:
    def _build(self, layer_ids=(0, 2, 5), motion_id="multi-uuid"):
        from cuemsengine.cues.ActionHandler import _build_fade_payload

        target_cue = _make_video_cue(opacity=100, layer_ids=layer_ids)
        fade_cue = _make_fade_cue(target_cue, target_value=80)
        payloads = _build_fade_payload(
            target_cue, fade_cue, start_mtc_ms=1234, motion_id=motion_id
        )
        return payloads, target_cue, fade_cue

    def test_video_multi_layer_one_entry_per_layer(self):
        payloads, *_ = self._build(layer_ids=(0, 2, 5))
        assert len(payloads) == 3

    def test_video_multi_layer_osc_paths_per_layer(self):
        payloads, *_ = self._build(layer_ids=(0, 2, 5))
        paths = [p["osc_path"] for p in payloads]
        assert paths == [
            "/videocomposer/layer/0/opacity",
            "/videocomposer/layer/2/opacity",
            "/videocomposer/layer/5/opacity",
        ]

    def test_video_multi_layer_motion_ids_distinct_and_suffixed(self):
        payloads, *_ = self._build(layer_ids=(0, 2, 5), motion_id="base-uuid")
        motion_ids = [p["motion_id"] for p in payloads]
        assert motion_ids == ["base-uuid_0", "base-uuid_2", "base-uuid_5"]

    def test_video_multi_layer_shared_fields(self):
        """
        end_value, start_mtc_ms, duration_ms, curve_type, osc_port shared
        across layers.
        """
        payloads, *_ = self._build(layer_ids=(0, 2, 5))
        for p in payloads:
            assert p["end_value"] == pytest.approx(0.8)
            assert p["start_mtc_ms"] == 1234
            assert p["duration_ms"] == 3000
            assert p["curve_type"] == "linear"
            assert p["osc_port"] == 7000


def test_build_payload_unsupported_target_raises():
    from cuemsengine.cues.ActionHandler import _build_fade_payload

    fake_target = MagicMock(spec=[])  # not Audio/VideoCue
    # Real FadeCue (valid duration) so the failure exercised is specifically
    # the unsupported-target branch, not the duration guard.
    fade_cue = _make_fade_cue(_make_audio_cue())
    try:
        _build_fade_payload(fake_target, fade_cue, start_mtc_ms=0, motion_id="x")
    except ValueError as exc:
        assert "duration" not in str(exc)
        return
    raise AssertionError("Expected ValueError for unsupported target_cue type")


def test_build_payload_video_no_layer_ids_raises():
    from cuemsengine.cues.ActionHandler import _build_fade_payload

    target_cue = _make_video_cue(layer_ids=[])
    fade_cue = _make_fade_cue(target_cue)
    try:
        _build_fade_payload(target_cue, fade_cue, start_mtc_ms=0, motion_id="x")
    except ValueError:
        return
    raise AssertionError("Expected ValueError for VideoCue with no _layer_ids")


# ---------------------------------------------------------------------------
# _build_fade_payload — duration guard (parser-bypass shapes)
# ---------------------------------------------------------------------------


def _set_duration_bypassing_setter(fade_cue: FadeCue, value) -> None:
    """Simulate GenericParser: assign duration via dict.__setitem__, skipping
    FadeCue.set_duration (which would itself reject zero/None-invalid values —
    that is exactly why the engine-side guard exists)."""
    dict.__setitem__(fade_cue, "duration", value)


def test_build_payload_zero_duration_raises():
    from cuemsengine.cues.ActionHandler import _build_fade_payload

    target_cue = _make_audio_cue()
    fade_cue = _make_fade_cue(target_cue)
    _set_duration_bypassing_setter(fade_cue, CTimecode("00:00:00.000"))
    with pytest.raises(ValueError, match="duration must be greater than zero"):
        _build_fade_payload(target_cue, fade_cue, start_mtc_ms=0, motion_id="x")


def test_build_payload_none_duration_raises():
    """Regression pin: duration=None must raise ValueError, NOT AttributeError."""
    from cuemsengine.cues.ActionHandler import _build_fade_payload

    target_cue = _make_audio_cue()
    fade_cue = _make_fade_cue(target_cue)
    _set_duration_bypassing_setter(fade_cue, None)
    with pytest.raises(ValueError, match="duration must be greater than zero"):
        _build_fade_payload(target_cue, fade_cue, start_mtc_ms=0, motion_id="x")


def test_build_payload_300ms_duration_passes():
    from cuemsengine.cues.ActionHandler import _build_fade_payload

    target_cue = _make_audio_cue()
    fade_cue = _make_fade_cue(target_cue)
    _set_duration_bypassing_setter(fade_cue, CTimecode("00:00:00.300"))
    payloads = _build_fade_payload(target_cue, fade_cue, start_mtc_ms=0, motion_id="x")
    assert len(payloads) == 1
    assert payloads[0]["duration_ms"] == 300


# ---------------------------------------------------------------------------
# _handle_fade_action — main path (AudioCue, single dispatch)
# ---------------------------------------------------------------------------


def _mock_gradient_client():
    """
    Return a MagicMock acting as GradientClient with a call-tracking send_fade.
    """
    gc = MagicMock()
    gc.send_fade = MagicMock()
    return gc


class TestHandleFadeActionAudio:
    def _call(self, target_value=80, mtc_ms=5000, master_vol=100, mock_gc=None):
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue(master_vol=master_vol)
        cue = _make_fade_cue(target_cue, target_value=target_value)
        mtc = _make_mtc(mtc_ms)
        ch = _make_cue_handler()
        if mock_gc is None:
            mock_gc = _mock_gradient_client()
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            result = handler(ch, cue, target_cue, mtc)
        return result, ch, cue, target_cue, mock_gc

    def test_returns_applied(self):
        result, *_ = self._call()
        assert result["status"] == "applied"
        assert result["action_type"] == "fade_action"

    def test_send_fade_called_once(self):
        """
        GradientClient.send_fade called exactly once for a single-endpoint
        audio cue.
        """
        result, _, _, _, mock_gc = self._call()
        assert mock_gc.send_fade.call_count == 1

    def test_send_fade_passes_base_motion_id(self):
        """AudioCue motion_id is the base FadeCue.uuid (no layer suffix)."""
        result, _, cue, _, mock_gc = self._call()
        assert mock_gc.send_fade.call_args.kwargs.get("motion_id") == str(cue.id)

    def test_handler_does_not_disarm_target(self):
        result, ch, *_ = self._call()
        ch.disarm.assert_not_called()

    def test_handler_does_not_call_go_on_target(self):
        result, ch, _, target_cue, _ = self._call()
        for c in ch.go.call_args_list:
            assert c.args and c.args[0] is not target_cue

    def test_handler_does_not_set_fade_initial_volume(self):
        result, _, _, target_cue, _ = self._call()
        assert not hasattr(target_cue, "_fade_initial_volume")

    def test_handler_writes_no_time_on_fade_cue(self):
        """The start and the end are run_actionCue's, on every node
        (1amfwm7qc40): the handler runs on the target's node only."""
        target_cue = _make_audio_cue()
        cue = _make_fade_cue(target_cue)
        before = (cue._start_mtc, cue._end_mtc)
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        with patch.object(
            PLAYER_HANDLER, "get_gradient_client", return_value=_mock_gradient_client()
        ):
            result = _ACTION_HANDLERS["fade_action"](
                _make_cue_handler(), cue, target_cue, _make_mtc(5000)
            )
        assert result["status"] == "applied"
        assert cue._start_mtc is before[0]
        assert cue._end_mtc is before[1]

    def test_setup_sets_start_and_end_on_fade_cue(self):
        from cuemsengine.cues.run_cue import run_cue

        cue = _make_fade_cue(_make_audio_cue())
        run_cue(cue, _make_mtc(5000), 5000.0)
        assert cue._start_mtc.milliseconds_rounded == 5000
        assert cue._end_mtc.milliseconds_rounded == 8000

    def test_handler_records_end_value_on_client(self):
        """After a successful dispatch the fade's end_value must be recorded
        on the target's client (record_value: no OSC push) so the NEXT fade's
        start_value chains from it — gradient-motiond drives the player
        directly, so the client mirror never sees the fade itself."""
        result, _, _, target_cue, _ = self._call(target_value=80)
        target_cue._osc.record_value.assert_called_once_with("/volmaster", 0.8)


# ---------------------------------------------------------------------------
# _handle_fade_action — VideoCue multi-layer dispatch
# ---------------------------------------------------------------------------


class TestHandleFadeActionVideoMultiLayer:
    def _call(self, layer_ids=(0, 2, 5), mtc_ms=5000):
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_video_cue(layer_ids=layer_ids)
        cue = _make_fade_cue(target_cue, target_value=80)
        mtc = _make_mtc(mtc_ms)
        ch = _make_cue_handler()
        mock_gc = _mock_gradient_client()
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            result = handler(ch, cue, target_cue, mtc)
        return result, ch, cue, target_cue, mock_gc

    def test_returns_applied(self):
        result, *_ = self._call()
        assert result["status"] == "applied"

    def test_send_fade_called_per_layer(self):
        result, _, _, _, mock_gc = self._call(layer_ids=(0, 2, 5))
        assert mock_gc.send_fade.call_count == 3

    def test_send_fade_motion_ids_layer_suffixed(self):
        result, _, cue, _, mock_gc = self._call(layer_ids=(0, 2, 5))
        base = str(cue.id)
        observed = [c.kwargs.get("motion_id") for c in mock_gc.send_fade.call_args_list]
        assert observed == [f"{base}_0", f"{base}_2", f"{base}_5"]

    def test_send_fade_osc_paths_per_layer(self):
        result, _, _, _, mock_gc = self._call(layer_ids=(0, 2, 5))
        paths = [c.kwargs.get("osc_path") for c in mock_gc.send_fade.call_args_list]
        assert paths == [
            "/videocomposer/layer/0/opacity",
            "/videocomposer/layer/2/opacity",
            "/videocomposer/layer/5/opacity",
        ]

    def test_handler_records_end_value_per_layer(self):
        result, _, _, target_cue, _ = self._call(layer_ids=(0, 2, 5))
        assert target_cue._osc.record_value.call_args_list == [
            call("/videocomposer/layer/0/opacity", 0.8),
            call("/videocomposer/layer/2/opacity", 0.8),
            call("/videocomposer/layer/5/opacity", 0.8),
        ]


# ---------------------------------------------------------------------------
# _handle_fade_action — failure paths
# ---------------------------------------------------------------------------


class TestHandleFadeActionFailures:
    def test_arm_failure_returns_failed(self):
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue()
        target_cue.loaded = False
        cue = _make_fade_cue(target_cue, target_value=80)
        mtc = _make_mtc()
        ch = _make_cue_handler()
        ch.arm = MagicMock(return_value=False)
        mock_gc = _mock_gradient_client()
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            result = handler(ch, cue, target_cue, mtc)
        assert result["status"] == "failed"

    def test_arm_failure_no_osc_dispatch(self):
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue()
        target_cue.loaded = False
        cue = _make_fade_cue(target_cue, target_value=80)
        mtc = _make_mtc()
        ch = _make_cue_handler()
        ch.arm = MagicMock(return_value=False)
        mock_gc = _mock_gradient_client()
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            handler(ch, cue, target_cue, mtc)
        mock_gc.send_fade.assert_not_called()

    def test_zero_duration_returns_failed(self):
        """duration=0 (parser bypass) → clean failed result, zero side effects:
        no OSC dispatch and no record_value (the level mirror must not lie)."""
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue()
        cue = _make_fade_cue(target_cue, target_value=80)
        _set_duration_bypassing_setter(cue, CTimecode("00:00:00.000"))
        mtc = _make_mtc()
        ch = _make_cue_handler()
        mock_gc = _mock_gradient_client()
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            result = handler(ch, cue, target_cue, mtc)
        assert result["status"] == "failed"
        mock_gc.send_fade.assert_not_called()
        target_cue._osc.record_value.assert_not_called()

    def test_none_duration_returns_failed(self):
        """duration=None (absent in XML) → clean failed result, no crash,
        zero side effects."""
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue()
        cue = _make_fade_cue(target_cue, target_value=80)
        _set_duration_bypassing_setter(cue, None)
        mtc = _make_mtc()
        ch = _make_cue_handler()
        mock_gc = _mock_gradient_client()
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            result = handler(ch, cue, target_cue, mtc)
        assert result["status"] == "failed"
        mock_gc.send_fade.assert_not_called()
        target_cue._osc.record_value.assert_not_called()

    def test_osc_send_failure_returns_failed(self):
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue()
        cue = _make_fade_cue(target_cue, target_value=80)
        mtc = _make_mtc()
        ch = _make_cue_handler()
        mock_gc = _mock_gradient_client()
        mock_gc.send_fade.side_effect = RuntimeError("OSC send failed")
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            result = handler(ch, cue, target_cue, mtc)
        assert result["status"] == "failed"

    def test_osc_failure_target_cue_unchanged(self):
        """OSC failure must leave target_cue state unchanged."""
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue()
        cue = _make_fade_cue(target_cue, target_value=80)
        mtc = _make_mtc()
        ch = _make_cue_handler()
        mock_gc = _mock_gradient_client()
        mock_gc.send_fade.side_effect = RuntimeError("OSC send failed")
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            handler(ch, cue, target_cue, mtc)
        ch.disarm.assert_not_called()
        ch.go.assert_not_called()
        assert not hasattr(target_cue, "_fade_initial_volume")

    def test_gradient_client_none_returns_failed(self):
        """
        If GradientClient is not yet initialised, handler returns failed (no
        crash).
        """
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue()
        cue = _make_fade_cue(target_cue, target_value=80)
        mtc = _make_mtc()
        ch = _make_cue_handler()
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=None):
            result = handler(ch, cue, target_cue, mtc)
        assert result["status"] == "failed"

    def test_video_osc_failure_aborts_remaining_layers(self):
        """If layer 1 OSC send fails, layers 2..N must NOT be sent."""
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_video_cue(layer_ids=[0, 2, 5])
        cue = _make_fade_cue(target_cue, target_value=80)
        mtc = _make_mtc()
        ch = _make_cue_handler()
        mock_gc = _mock_gradient_client()

        call_count = {"n": 0}

        def flaky_send(**kwargs):
            call_count["n"] += 1
            if call_count["n"] == 2:  # fail on second layer
                raise RuntimeError("OSC send failed for layer 2")

        mock_gc.send_fade.side_effect = flaky_send
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            result = handler(ch, cue, target_cue, mtc)
        assert result["status"] == "failed"
        # Sent layer 0, failed on layer 2, did NOT attempt layer 5.
        assert mock_gc.send_fade.call_count == 2

    def test_osc_failure_no_end_value_recorded(self):
        """A failed dispatch must not record the end_value — the fade never
        started, so the next fade must chain from the pre-failure level."""
        from cuemsengine.cues.ActionHandler import _ACTION_HANDLERS
        from cuemsengine.players.PlayerHandler import PLAYER_HANDLER

        handler = _ACTION_HANDLERS["fade_action"]
        target_cue = _make_audio_cue()
        cue = _make_fade_cue(target_cue, target_value=80)
        mtc = _make_mtc()
        ch = _make_cue_handler()
        mock_gc = _mock_gradient_client()
        mock_gc.send_fade.side_effect = RuntimeError("OSC send failed")
        with patch.object(PLAYER_HANDLER, "get_gradient_client", return_value=mock_gc):
            handler(ch, cue, target_cue, mtc)
        target_cue._osc.record_value.assert_not_called()


# ---------------------------------------------------------------------------
# run_cue singledispatch — FadeCue MUST inherit ActionCue branch (no own
# branch)
# ---------------------------------------------------------------------------


def test_run_cue_has_no_explicit_fade_cue_branch():
    """
    Per constraint #1, FadeCue MUST NOT have its own run_cue registration.
    """
    from cuemsengine.cues.run_cue import run_cue

    registry = run_cue.registry
    assert FadeCue not in registry, (
        "FadeCue must not have an explicit run_cue branch — "
        "it MUST inherit run_actionCue via singledispatch MRO."
    )


def test_run_cue_fade_cue_prepare_only_reveal_executes():
    """FadeCue dispatches to the ActionCue branch (via MRO) for BOTH run_cue and
    reveal_cue. The action now EXECUTES at reveal_cue (start_mtc), not run_cue:
    run_cue is prepare-only; reveal_cue fires execute_action."""
    from cuemsengine.cues.run_cue import reveal_cue, run_cue

    target_cue = _make_audio_cue()
    cue = _make_fade_cue(target_cue)
    mtc = _make_mtc()
    with patch("cuemsengine.cues.ActionHandler.ACTION_HANDLER") as mock_ah:
        run_cue(cue, mtc)
        mock_ah.execute_action.assert_not_called()  # prepare-only
        reveal_cue(cue, mtc)
        # rc_1 threads frozen_mtc_ms through execute_action; default is None.
        mock_ah.execute_action.assert_called_once_with(cue, mtc, None)


# ---------------------------------------------------------------------------
# CueHandler.arm — pre-arm of FadeCue.action_target
# ---------------------------------------------------------------------------


class TestArmFadeCuePreArmsTarget:
    """
    arm(fade_cue, init=True) MUST also arm fade_cue._action_target_object.
    """

    def _make_local_fade_cue(self, target_cue, target_value=80):
        cue = _make_fade_cue(target_cue, target_value=target_value)
        cue._local = True
        return cue

    def _make_local_audio_cue(self):
        cue = _make_audio_cue()
        cue._local = True
        cue.post_go = "pause"
        cue._target_object = None
        return cue

    def _make_ch(self):
        from threading import Lock

        from cuemsengine.cues.CueHandler import CueHandler

        ch = object.__new__(CueHandler)
        ch._lock = Lock()
        ch._armed_cues = []
        ch._armed_cues_set = set()
        ch.communications_thread = MagicMock()
        return ch

    def test_arm_fade_action_arms_target(self):
        ch = self._make_ch()
        target_cue = self._make_local_audio_cue()
        fade_cue = self._make_local_fade_cue(target_cue, target_value=80)

        with patch("cuemsengine.cues.CueHandler.arm_cue"):
            target_cue.loaded = False
            fade_cue.loaded = False

            armed_ids = []
            real_arm = ch.arm

            def spy_arm(cue, init=False, **kwargs):
                armed_ids.append(getattr(cue, "id", None))
                return real_arm(cue, init, **kwargs)

            ch.arm = spy_arm
            ch.arm(fade_cue, init=True)

        assert (
            target_cue.id in armed_ids
        ), "arm(fade_cue) must recursively arm the target cue"

    def test_arm_fade_action_arms_target_when_target_value_zero(self):
        """
        Pre-arm MUST NOT depend on target_value > 0 (constraint #3
        unification).
        """
        ch = self._make_ch()
        target_cue = self._make_local_audio_cue()
        fade_cue = self._make_local_fade_cue(target_cue, target_value=0)

        with patch("cuemsengine.cues.CueHandler.arm_cue"):
            target_cue.loaded = False
            fade_cue.loaded = False

            armed_ids = []
            real_arm = ch.arm

            def spy_arm(cue, init=False, **kwargs):
                armed_ids.append(getattr(cue, "id", None))
                return real_arm(cue, init, **kwargs)

            ch.arm = spy_arm
            ch.arm(fade_cue, init=True)

        assert target_cue.id in armed_ids
