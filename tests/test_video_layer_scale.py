# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>

"""Size of a video layer on the canvas (1amfwm7pyft).

The videocomposer draws a layer at scale 1 as the media fitted inside the whole
canvas, aspect kept (OpenGLRenderer; computeOutputFit in cpp/layer/OutputFit.h).
``drawn`` does the same, so the tests check the pixels that reach the screen and
not the formula of get_layer_scale.
"""

import sys
from unittest.mock import Mock

import pytest

# Defend against the same problematic import that other engine tests guard.
sys.modules.setdefault("cuemsutils.tools.Osc_nodes_hub", Mock())

from cuemsengine.players.VideoPlayer import VideoOutput


def output(canvas, region):
    x, y, width, height = region
    return VideoOutput(
        name="0",
        canvas_width=canvas[0],
        canvas_height=canvas[1],
        canvas_region={"x": x, "y": y, "width": width, "height": height},
    )


def drawn(canvas, region, media):
    """(width, height) in canvas pixels of the picture the videocomposer draws."""
    sx, sy = output(canvas, region).get_layer_scale(*media)
    assert sx == sy
    fit = min(canvas[0] / media[0], canvas[1] / media[1])
    return round(media[0] * fit * sx, 3), round(media[1] * fit * sy, 3)


HD = (1920, 1080)


@pytest.mark.parametrize(
    "canvas, region, media, expected",
    [
        # Media wider than the canvas: drawn too small before the fix.
        ((1024, 768), (0, 0, 1024, 768), HD, (1024, 576)),  # test3, was 768x432
        ((1024, 768), (128, 432, 512, 288), HD, (512, 288)),  # custom area
        ((1920, 1200), (0, 0, 1920, 1200), HD, HD),  # was 1728x972
        (HD, (0, 0, 1920, 1080), (1920, 804), (1920, 804)),  # was 1429x599
        ((1920, 2160), (0, 1080, 1920, 1080), HD, HD),  # stacked, was 960x540
        # Canvas as wide as the media, or wider: as before.
        (HD, (0, 0, 1920, 1080), HD, HD),
        (HD, (0, 0, 1920, 1080), (3840, 2160), HD),
        ((3840, 1080), (1920, 0, 1920, 1080), HD, HD),
        ((3840, 1080), (1920, 0, 1920, 1080), (1920, 804), (1920, 804)),
        ((5760, 1080), (0, 0, 5760, 1080), (5760, 1080), (5760, 1080)),
        ((5760, 2160), (3840, 0, 1920, 1080), (3840, 2160), HD),
        # Media smaller than the region: native size, never enlarged.
        ((1024, 768), (0, 0, 1024, 768), (640, 360), (640, 360)),
        (HD, (0, 0, 1920, 1080), (1280, 720), (1280, 720)),
        # Portrait media.
        (HD, (0, 0, 1920, 1080), (1080, 1920), (607.5, 1080)),
        ((1080, 1920), (0, 0, 1080, 1920), HD, (1080, 607.5)),
    ],
)
def test_picture_is_native_size_or_fills_its_region(canvas, region, media, expected):
    assert drawn(canvas, region, media) == pytest.approx(expected, abs=0.01)


CANVASES = [(1024, 768), HD, (1920, 1200), (3840, 1080), (5760, 2160), (1920, 2160)]
MEDIA = [HD, (1920, 804), (3840, 2160), (5760, 1080), (1080, 1920), (640, 480)]


@pytest.mark.parametrize("canvas", CANVASES)
@pytest.mark.parametrize("media", MEDIA)
def test_picture_never_leaves_its_region(canvas, media):
    """869dk0r7c: a layer must not bleed onto the neighbouring output."""
    for region in (
        (0, 0, canvas[0] // 2, canvas[1]),
        (0, 0, canvas[0], canvas[1] // 2),
    ):
        width, height = drawn(canvas, region, media)
        assert width <= region[2] + 0.01
        assert height <= region[3] + 0.01


@pytest.mark.parametrize("canvas", [(3840, 1080), (5760, 1080), (5760, 2160)])
@pytest.mark.parametrize("media", [HD, (1920, 804), (1280, 720), (1366, 768)])
def test_scale_is_unchanged_on_a_canvas_as_wide_as_the_media(canvas, media):
    """Same float as before the fix, not just a close one: the engine sends it."""
    (w, h), ch = media, canvas[1]
    before = min(h / ch, (1920 * h) / (w * ch), 1080 / ch)
    region = (0, 0, 1920, 1080)
    assert output(canvas, region).get_layer_scale(w, h) == (before, before)


def test_unknown_media_dimensions_keep_the_region_height_ratio():
    out = output((1024, 768), (0, 0, 512, 384))
    assert out.get_layer_scale() == (0.5, 0.5)
