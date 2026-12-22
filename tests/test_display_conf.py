# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
"""Coverage for cuemsengine.tools.display_conf.read_display_conf."""

import pytest

from cuemsengine.tools.display_conf import (
    DisplayConfNotFoundError,
    DisplayConfValueError,
    read_display_conf,
)


def _write(tmp_path, content):
    p = tmp_path / "display.conf"
    p.write_text(content)
    return str(p)


def test_single_output_canvas(tmp_path):
    path = _write(
        tmp_path,
        """\
canvas_layout=custom

[output:HDMI-A-1]
canvas_region=0,0,1920,1080
""",
    )
    regions, canvas = read_display_conf(path)
    assert regions == {"HDMI-A-1": {"x": 0, "y": 0, "width": 1920, "height": 1080}}
    assert canvas == (1920, 1080)


def test_three_outputs_side_by_side(tmp_path):
    path = _write(
        tmp_path,
        """\
canvas_layout=custom

[output:HDMI-A-1]
canvas_region=0,0,1920,1080

[output:DP-2]
canvas_region=1920,0,1920,1080

[output:DP-1]
canvas_region=3840,0,1920,1080
""",
    )
    regions, canvas = read_display_conf(path)
    assert set(regions) == {"HDMI-A-1", "DP-2", "DP-1"}
    assert regions["DP-2"] == {
        "x": 1920,
        "y": 0,
        "width": 1920,
        "height": 1080,
    }
    assert canvas == (5760, 1080)


def test_non_rectangular_layout_canvas_is_bbox(tmp_path):
    """T-shape: top monitor centered, two below — canvas is the bbox."""
    path = _write(
        tmp_path,
        """\
canvas_layout=custom

[output:HDMI-A-1]
canvas_region=960,0,1920,1080

[output:DP-1]
canvas_region=0,1080,1920,1080

[output:DP-2]
canvas_region=1920,1080,1920,1080
""",
    )
    _regions, canvas = read_display_conf(path)
    assert canvas == (3840, 2160)


def test_section_name_case_preserved(tmp_path):
    """
    Connector names like HDMI-A-1 must round-trip with their original case.
    """
    path = _write(
        tmp_path,
        """\
[output:HDMI-A-1]
canvas_region=0,0,1920,1080
""",
    )
    regions, _canvas = read_display_conf(path)
    assert "HDMI-A-1" in regions
    assert "hdmi-a-1" not in regions


def test_ignores_non_output_sections(tmp_path):
    """
    Global keys (other than canvas_size) and unknown sections are tolerated.
    """
    path = _write(
        tmp_path,
        """\
canvas_layout=custom
name=test-config

[output:HDMI-A-1]
canvas_region=0,0,1920,1080

[some_other_section]
key=value
""",
    )
    regions, canvas = read_display_conf(path)
    assert list(regions) == ["HDMI-A-1"]
    assert canvas == (1920, 1080)


def test_ignores_malformed_canvas_region(tmp_path):
    """An output without a valid 4-int canvas_region is skipped."""
    path = _write(
        tmp_path,
        """\
[output:HDMI-A-1]
canvas_region=0,0,1920,1080

[output:DP-1]
canvas_region=not-a-region

[output:DP-2]
canvas_region=0,0,1920
""",
    )
    regions, _canvas = read_display_conf(path)
    assert set(regions) == {"HDMI-A-1"}


def test_missing_file_raises(tmp_path):
    path = str(tmp_path / "does_not_exist.conf")
    with pytest.raises(DisplayConfNotFoundError, match="not found"):
        read_display_conf(path)


def test_file_without_output_sections_raises(tmp_path):
    """Treat file-present-but-empty same as missing — same operator action."""
    path = _write(tmp_path, "canvas_layout=custom\n")
    with pytest.raises(DisplayConfNotFoundError, match="no \\[output:\\*\\] sections"):
        read_display_conf(path)


def test_extra_keys_ignored(tmp_path):
    """
    resolution + refresh + blend + enabled are VC-side keys; reader ignores.
    """
    path = _write(
        tmp_path,
        """\
[output:HDMI-A-1]
canvas_region=0,0,3840,2160
resolution=3840x2160
refresh=60.0
enabled=true
""",
    )
    regions, canvas = read_display_conf(path)
    assert regions["HDMI-A-1"]["width"] == 3840
    assert canvas == (3840, 2160)


# ---------------------------------------------------------------------------
# canvas_size override (oversized canvas / letterbox margin)
# ---------------------------------------------------------------------------


def test_canvas_size_override_larger_than_bbox(tmp_path):
    """Operator-set canvas_size larger than monitor bbox is honored."""
    path = _write(
        tmp_path,
        """\
canvas_layout=custom
canvas_size=7680x2160

[output:HDMI-A-1]
canvas_region=1920,540,1920,1080
""",
    )
    regions, canvas = read_display_conf(path)
    assert regions["HDMI-A-1"]["x"] == 1920
    assert canvas == (7680, 2160)


def test_canvas_size_equal_to_bbox_accepted(tmp_path):
    """canvas_size exactly matching bbox is fine."""
    path = _write(
        tmp_path,
        """\
canvas_size=5760x1080

[output:HDMI-A-1]
canvas_region=0,0,1920,1080

[output:DP-2]
canvas_region=1920,0,1920,1080

[output:DP-1]
canvas_region=3840,0,1920,1080
""",
    )
    _regions, canvas = read_display_conf(path)
    assert canvas == (5760, 1080)


def test_canvas_size_smaller_than_bbox_raises(tmp_path):
    """canvas_size smaller than bbox would crop monitors — reject."""
    path = _write(
        tmp_path,
        """\
canvas_size=1000x500

[output:HDMI-A-1]
canvas_region=0,0,1920,1080
""",
    )
    with pytest.raises(DisplayConfValueError, match="smaller than"):
        read_display_conf(path)


def test_canvas_size_zero_raises(tmp_path):
    path = _write(
        tmp_path,
        """\
canvas_size=0x0

[output:HDMI-A-1]
canvas_region=0,0,1920,1080
""",
    )
    with pytest.raises(DisplayConfValueError, match="positive"):
        read_display_conf(path)


def test_canvas_size_negative_raises(tmp_path):
    path = _write(
        tmp_path,
        """\
canvas_size=-1920x-1080

[output:HDMI-A-1]
canvas_region=0,0,1920,1080
""",
    )
    with pytest.raises(DisplayConfValueError):
        read_display_conf(path)


def test_canvas_size_malformed_raises(tmp_path):
    path = _write(
        tmp_path,
        """\
canvas_size=not_a_size

[output:HDMI-A-1]
canvas_region=0,0,1920,1080
""",
    )
    with pytest.raises(DisplayConfValueError, match="malformed|non-integer"):
        read_display_conf(path)


def test_canvas_size_absent_falls_back_to_bbox(tmp_path):
    """No canvas_size key → bbox is used (default behaviour)."""
    path = _write(
        tmp_path,
        """\
canvas_layout=custom

[output:HDMI-A-1]
canvas_region=0,0,1920,1080

[output:DP-1]
canvas_region=1920,0,1920,1080
""",
    )
    _regions, canvas = read_display_conf(path)
    assert canvas == (3840, 1080)


# ---------------------------------------------------------------------------
# enabled=false (869fgq3xv). The videocomposer leaves a disabled output out of
# its canvas even when the section keeps its canvas_region
# (DisplayConfigurationManager::generateOutputRegions), so the engine must too,
# or it routes cues to a dead output and computes a wider canvas than the VC's.
# The VC's reader is literal: a line that starts with exactly "enabled=", and
# only "true" or "1" keeps the output on (DisplayConfigurationManager.cpp
# loadFromFile). These tests pin the engine to the same reading.
# ---------------------------------------------------------------------------

_THREE = """\
canvas_layout=custom

[output:HDMI-A-1]
canvas_region=0,0,1920,1080

[output:HDMI-A-2]
canvas_region=1920,0,1920,1080
{line}

[output:HDMI-A-3]
canvas_region=3840,0,1920,1080
"""


def test_disabled_output_with_a_region_is_left_out(tmp_path):
    path = _write(tmp_path, _THREE.format(line="enabled=false"))
    regions, canvas = read_display_conf(path)
    assert sorted(regions) == ["HDMI-A-1", "HDMI-A-3"]
    assert canvas == (5760, 1080)


def test_disabled_last_output_shrinks_the_bbox_canvas_like_the_vc(tmp_path):
    path = _write(
        tmp_path,
        """\
[output:HDMI-A-1]
canvas_region=0,0,1920,1080

[output:HDMI-A-2]
canvas_region=1920,0,1920,1080
enabled=false
""",
    )
    regions, canvas = read_display_conf(path)
    assert sorted(regions) == ["HDMI-A-1"]
    assert canvas == (1920, 1080)


@pytest.mark.parametrize("value", ["true", "1"])
def test_enabled_true_or_1_keeps_the_output(tmp_path, value):
    path = _write(tmp_path, _THREE.format(line=f"enabled={value}"))
    regions, _ = read_display_conf(path)
    assert "HDMI-A-2" in regions


@pytest.mark.parametrize("value", ["false", "0", "no", "off", "True", "TRUE", ""])
def test_any_other_value_disables_the_output_like_the_vc(tmp_path, value):
    path = _write(tmp_path, _THREE.format(line=f"enabled={value}"))
    regions, _ = read_display_conf(path)
    assert "HDMI-A-2" not in regions


def test_spaced_enabled_key_is_ignored_like_the_vc(tmp_path):
    """The VC splits on the first '=' without trimming: "enabled " is not
    "enabled", so the key is ignored and the output stays on."""
    path = _write(tmp_path, _THREE.format(line="enabled = false"))
    regions, _ = read_display_conf(path)
    assert "HDMI-A-2" in regions


def test_last_enabled_line_wins(tmp_path):
    path = _write(tmp_path, _THREE.format(line="enabled=false\nenabled=true"))
    regions, _ = read_display_conf(path)
    assert "HDMI-A-2" in regions


def test_enabled_in_another_section_does_not_leak(tmp_path):
    path = _write(
        tmp_path,
        """\
[output:HDMI-A-1]
canvas_region=0,0,1920,1080
enabled=false

[output:HDMI-A-2]
canvas_region=1920,0,1920,1080
""",
    )
    regions, _ = read_display_conf(path)
    assert sorted(regions) == ["HDMI-A-2"]


def test_disabled_without_a_region_is_still_absent(tmp_path):
    """The shape on the taller rigs (2026-10-13): enabled=false, no region."""
    path = _write(
        tmp_path,
        """\
[output:HDMI-A-1]
canvas_region=0,0,1920,1080

[output:HDMI-A-2]
enabled=false
""",
    )
    regions, _ = read_display_conf(path)
    assert sorted(regions) == ["HDMI-A-1"]


def test_every_output_disabled_raises_like_an_empty_file(tmp_path):
    path = _write(
        tmp_path,
        """\
[output:HDMI-A-1]
canvas_region=0,0,1920,1080
enabled=false
""",
    )
    with pytest.raises(DisplayConfNotFoundError):
        read_display_conf(path)


# ---------------------------------------------------------------------------
# is_unplugged
# ---------------------------------------------------------------------------


def _drm(root, **states):
    for name, state in states.items():
        d = root / name.replace("_", "-")
        d.mkdir()
        (d / "status").write_text(state + "\n")
    return str(root)


def test_is_unplugged_only_when_the_kernel_says_disconnected(tmp_path):
    from cuemsengine.tools.display_conf import is_unplugged

    drm = _drm(
        tmp_path,
        card0_HDMI_A_1="connected",
        card0_HDMI_A_3="disconnected",
        card0_DP_1="unknown",
    )
    assert is_unplugged("HDMI-A-3", drm) is True
    assert is_unplugged("HDMI-A-1", drm) is False
    assert is_unplugged("DP-1", drm) is False
    assert is_unplugged("DP-9", drm) is False  # not a connector of this machine
    assert is_unplugged("HDMI-A-3", str(tmp_path / "nowhere")) is False


def test_is_unplugged_with_the_same_name_on_two_cards(tmp_path):
    from cuemsengine.tools.display_conf import is_unplugged

    drm = _drm(tmp_path, card0_DP_1="disconnected", card1_DP_1="connected")
    assert is_unplugged("DP-1", drm) is False


def test_is_unplugged_matches_the_whole_connector_name(tmp_path):
    """1amfwm7peg5 M1: ``A-1`` is the tail of ``HDMI-A-1`` and must not match it."""
    from cuemsengine.tools.display_conf import is_unplugged

    drm = _drm(tmp_path, card0_HDMI_A_1="disconnected", card0_eDP_1="disconnected")
    assert is_unplugged("A-1", drm) is False
    assert is_unplugged("DP-1", drm) is False  # eDP-1 is another connector
    assert is_unplugged("HDMI-A-1", drm) is True
    assert is_unplugged("eDP-1", drm) is True


def test_is_unplugged_never_raises_on_an_unreadable_status(tmp_path):
    """1amfwm7peg5 M3: a status that cannot be read counts as plugged in, so
    the warning never cries wolf, and the function never raises."""
    from cuemsengine.tools.display_conf import is_unplugged

    drm = _drm(tmp_path, card0_HDMI_A_1="disconnected", card0_HDMI_A_2="connected")
    # status is a directory: open() raises IsADirectoryError (an OSError)
    (tmp_path / "card0-HDMI-A-1" / "status").unlink()
    (tmp_path / "card0-HDMI-A-1" / "status").mkdir()
    assert is_unplugged("HDMI-A-1", drm) is False
    # status is not text: read() raises UnicodeDecodeError (a ValueError)
    (tmp_path / "card0-HDMI-A-2" / "status").write_bytes(b"\xff\xfe\x00\x80")
    assert is_unplugged("HDMI-A-2", drm) is False
    # the drm root is missing, or is a file and not a directory
    assert is_unplugged("HDMI-A-1", str(tmp_path / "nowhere")) is False
    assert (
        is_unplugged("HDMI-A-1", str(tmp_path / "card0-HDMI-A-2" / "status")) is False
    )
