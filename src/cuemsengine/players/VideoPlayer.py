# SPDX-FileCopyrightText: 2026 Stagelab Coop SCCL
# SPDX-License-Identifier: GPL-3.0-or-later
# SPDX-FileContributor: Ion Reguera <ion@stagelab.coop>
# SPDX-FileContributor: Adrià Masip <adria@stagelab.coop>
from cuemsutils.log import Logger

from ..osc.endpoints import OSC_VIDEOPLAYER_CONF, OSC_VIDEOPLAYER_LAYER_CONF
from ..osc.OssiaClient import PlayerClient


class VideoClient(PlayerClient):
    def __init__(self, player_port: int, name: str = "videocomposer"):
        super().__init__(
            player_port=player_port, name=name, endpoints=OSC_VIDEOPLAYER_CONF
        )

    def create_layer_endpoints(self, layer_id: str) -> None:
        """Register per-layer OSC endpoints for the given layer_id."""
        layer_endpoints = {
            k.format(layer_id): v for k, v in OSC_VIDEOPLAYER_LAYER_CONF.items()
        }
        self.create_endpoints(layer_endpoints)

    def remove_layer_endpoints(self, layer_id: str) -> None:
        """Remove per-layer OSC endpoints for the given layer_id."""
        for template_path in OSC_VIDEOPLAYER_LAYER_CONF:
            path = template_path.format(layer_id)
            try:
                self.remove_node(path)
            except Exception as e:
                Logger.debug(f"Could not remove endpoint {path}: {e}")


class VideoOutput:
    def __init__(self, **kwargs):
        self.name = kwargs.get("name")
        self.mapped_to = kwargs.get("mapped_to", self.name)
        self.x = kwargs.get("x", 0)
        self.y = kwargs.get("y", 0)
        self.width = kwargs.get("width", 1920)
        self.height = kwargs.get("height", 1080)
        self.resolution = kwargs.get("resolution", "1080p")
        self.canvas_region = kwargs.get(
            "canvas_region",
            {
                "x": self.x,
                "y": self.y,
                "width": self.width,
                "height": self.height,
            },
        )
        self.canvas_width = kwargs.get("canvas_width", self.width)
        self.canvas_height = kwargs.get("canvas_height", self.height)

    def get_layer_placement(self) -> tuple[int, int]:
        """Returns (x, y) offset from canvas center to this output's center.

        The videocomposer uses center-relative coordinates: (0, 0) = canvas
        center.
        The renderer negates Y (glTranslatef(x, -y, 0)) because OpenGL Y points
        up while screen Y points down.  The canvas FBO also has Y=0 at the
        bottom, so we negate Y here to compensate — positive Y in the returned
        value means "below canvas center" in screen coords, which maps to the
        correct FBO position after the renderer's negation.
        """
        output_cx = self.canvas_region["x"] + self.canvas_region["width"] // 2
        output_cy = self.canvas_region["y"] + self.canvas_region["height"] // 2
        canvas_cx = self.canvas_width // 2
        canvas_cy = self.canvas_height // 2
        return (output_cx - canvas_cx, canvas_cy - output_cy)

    def get_layer_scale(
        self, media_w: int | None = None, media_h: int | None = None
    ) -> tuple[float, float]:
        """Returns a uniform (s, s) that renders the media at its NATIVE pixel
        size, clamped so the layer never exceeds this output's region.

        The videocomposer draws a layer at scale 1 fitted inside the whole
        canvas, aspect kept, and applies scale as quad geometry sampling the
        source texture. Its height at scale 1 is the canvas height, or less when
        the media is wider than the canvas and the canvas width limits it:
          base_h = min(canvas_h, canvas_w * media_h / media_w)
        Dividing by canvas_h in that second case reduces the picture twice: a
        16:9 clip on a 1024x768 canvas came out at 75 % (1amfwm7pyft).
        s = media_h/base_h reproduces the media 1:1 (no resample, no stretch).
        The two clamp terms keep an oversized / wider-aspect media
        inside this region instead of bleeding onto neighbouring outputs:
          - (region_w * media_h) / (media_w * base_h): clamp width to region
          - region_h / base_h: clamp height to region
        The min() is ESSENTIAL — for oversized media the media_h/base_h term
        alone could be > 1 and scale the layer UP, causing bleed. Do not remove it.
        Same arithmetic as computeOutputFit (Native) in the videocomposer.

        Falls back to the legacy region-height ratio when media dims are unknown
        (ffprobe failed / non-video media). NOTE: that fallback reproduces the
        original overflow for an output whose aspect != media aspect, so it is
        logged at WARNING to make a silent re-bleed visible.
        """
        ch = self.canvas_height
        if not ch or not self.canvas_width:
            return (1.0, 1.0)
        region_w = self.canvas_region["width"]
        region_h = self.canvas_region["height"]
        if media_w and media_h:
            base_h = min(ch, self.canvas_width * media_h / media_w)
            s = min(
                media_h / base_h,
                (region_w * media_h) / (media_w * base_h),
                region_h / base_h,
            )
        else:
            s = region_h / ch
            Logger.warning(
                f"VideoOutput {self.mapped_to}: media dims unknown, using legacy "
                f"region-height scale {s:.4f} (may overflow if media aspect != region)"
            )
        return (s, s)

    def apply_config(self, video_client: VideoClient) -> None:
        """
        No-op: videocomposer reads display config from display.conf at startup.

        /run/cuems/display.conf is the shared contract between engine and
        videocomposer for canvas geometry. cuems-generate-display-conf
        (videocomposer's ExecStartPre) writes it from default_mappings.xml;
        both VC and the engine (via cuemsengine.display_conf.read_display_conf)
        read it independently. The engine must NOT send /display/region or
        resolution_mode here because that caused the MultiOutputRenderer to
        reconfigure (and sometimes switch to native 4K resolution, corrupting
        the canvas layout). Phase 2 will gate runtime tweaks behind explicit
        edit-mode OSC handlers.
        """
        Logger.info(
            f"VideoOutput {self.mapped_to}: region ({self.x},{self.y}"
            f"{self.width}x{self.height})"
        )
