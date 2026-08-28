"""Render a watch recording into film.webm, film.gif, poster.jpg, report.html.

Input: an out dir produced by runner.watch — frames/frame-<ms>.png stills
(2x device pixels of a 1x CSS viewport), plus manifest.json with the input
track ({k:'m'|'d'|'c', t, x, y} in CSS pixels) and the evidence events.

The film is a re-timing of stills, not a screencast: each still holds until
the next one (dead air capped), the cursor is drawn in post from the input
track, clicks get an expanding ring, and an evidence strip at the bottom
shows the console/network truth the UI never showed. Cursor coordinates are
CSS px; a still maps CSS -> pixels at 2x, so cursor_px = css * 2 * scale.

Encoders: WebM through the first ffmpeg that accepts raw rgb24 on stdin
(imageio-ffmpeg, then tools/bin), with Playwright's bundled build as the
mjpeg-pipe fallback. GIF through Pillow only.
"""

from __future__ import annotations

import glob
import hashlib
import io
import json
import os
import subprocess
import time
from bisect import bisect_right
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FPS = 24
OUT_WIDTH = 1664  # crisp at ~1000 CSS px on a 2x screen
CLICK_RING_S = 0.55
CALLOUT_S = 1.2  # clicked-control label chip
STRIP_H = 64
GIF_WIDTH = 880
GIF_EVERY = 4  # every Nth film frame -> ~6 fps
WEBP_WIDTH = 1280  # the chat copy: 1.45x the GIF for 14% more bytes
FADE_FRAMES = 5  # ~0.4 s cross-fade in and out of cards
LEAD_PAD_S = 1.2  # keep this much before the first input
TAIL_PAD_S = 2.5  # keep this much after the last activity

# Pacing (2026-08-19, after "the videos go really fast"): screen time follows
# MEANING, not capture cadence. Real time is kept around activity; only true
# idle compresses, and gently. A viewer must see the result of every click.
ACTIVE_WINDOW_S = 1.5  # a still this close after an input/nav counts as active
ACTIVE_CAP_S = 4.0  # active stills keep real time up to this
IDLE_COMPRESS = 2.5  # idle time divides by this
IDLE_MIN_S = 0.8
IDLE_CAP_S = 2.5
FINAL_HOLD_S = 3.0  # the last screen stays readable
# A scroll gets enough screen time that the page travels no faster than
# this. Above it the picture strobes: the driver can whip through 3000 px
# in two seconds, which is 127 px between frames at 24 fps.
MAX_SCROLL_PX_S = 850.0
SCROLL_STRETCH_CAP_S = 3.5
CARD_HOLD_S = 1.25  # chapter cards must be readable, not subliminal


def paced_dwell(
    start: float, end: float, activity_ts: list[float], is_last: bool,
    idle_compress: float | None = None,
    active_cap_s: float | None = None,
    final_hold_s: float | None = None,
) -> float:
    """Screen seconds for a still spanning [start, end) of real time.
    The optional overrides come from the style (presentation compresses
    idle harder and holds results longer); None means the constants."""
    real = max(end - start, 1.0 / FPS)
    active = any(start - ACTIVE_WINDOW_S <= a < end for a in activity_ts)
    if active:
        dwell = min(real, active_cap_s or ACTIVE_CAP_S)
    else:
        # The idle floor keeps sparse stills from flashing; a segment
        # already shorter than the floor (dense motion frames) plays at
        # real time, never stretched into slow motion.
        dwell = min(max(real / (idle_compress or IDLE_COMPRESS),
                        min(IDLE_MIN_S, real)), IDLE_CAP_S)
    if is_last:
        dwell = max(dwell, final_hold_s or FINAL_HOLD_S)
    return dwell

EVIDENCE_STRIP_KINDS = ("http_error", "pageerror", "requestfailed", "console")


def _ffmpeg() -> tuple[str, bool] | None:
    """The encoder binary and whether it accepts raw rgb24 on stdin.

    A full ffmpeg takes raw frames, which skips the per-frame JPEG encode
    that was 92 percent of render time. Playwright's bundled build ships
    only the image2pipe demuxer with an mjpeg decoder (verified
    2026-08-24), so it gets the JPEG path.
    """
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe(), True
    except Exception:
        pass
    full = Path(__file__).resolve().parent.parent / "tools" / "bin" / "ffmpeg"
    if full.exists():
        return str(full), True
    hits = glob.glob(
        os.path.expanduser("~/Library/Caches/ms-playwright/ffmpeg-*/ffmpeg-mac")
    )
    return (hits[-1], False) if hits else None


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    # macOS first, then the Linux containers the cloud runner uses. The
    # bitmap fallback would render cards in a 10 px face; the runner
    # image installs DejaVu so it never happens there.
    for cand in (
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Monaco.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ):
        try:
            return ImageFont.truetype(cand, size)
        except OSError:
            continue
    return ImageFont.load_default()


def _evidence_line(evt: dict) -> str | None:
    k = evt.get("kind")
    if k == "http_error":
        return f"HTTP {evt.get('status')}  {evt.get('url', '')[:90]}"
    if k == "pageerror":
        return f"uncaught: {evt.get('text', '')[:100]}"
    if k == "requestfailed":
        if evt.get("blocked_reason"):
            return None
        return f"request failed: {evt.get('error', '')[:40]} {evt.get('url', '')[:60]}"
    if k == "console":
        return f"console.{evt.get('level', 'error')}: {evt.get('text', '')[:100]}"
    return None


# A CDP driver dispatches one mousemove at the target, so a segment can
# jump hundreds of px with no samples between: drawn literally, the
# cursor teleports. A human hand never produces that shape (the input
# recorder samples every 50 ms, so any real move leaves a trail), which
# makes the jump safe to recognise and synthesize. Duration follows
# Fitts's law, clamped to what reads naturally on film; the path is a
# slightly bowed bezier with ease-in-out; the arrival lands about
# 200 ms before the next sample so the pointer settles before its
# click ring fires. Dense human tracks pass through untouched.
_SYNTH_DIST_PX = 120.0


def _fitts_ms(dist: float, width: float = 100.0) -> float:
    import math
    mt = 100.0 + 100.0 * math.log2(max(2 * dist / width, 1.001))
    return max(260.0, min(900.0, mt))


class _CursorTrack:
    """Interpolated CSS-px cursor position over time."""

    def __init__(self, events: list[dict]) -> None:
        pts = [
            (e["at"], e["x"], e["y"])
            for e in events
            if e.get("kind") == "input" and e.get("k") in ("m", "d", "c")
            and "x" in e and "y" in e
        ]
        pts.sort(key=lambda p: p[0])
        self.ts = [p[0] for p in pts]
        self.pts = pts

    def at(self, t: float) -> tuple[float, float] | None:
        if not self.pts:
            return None
        i = bisect_right(self.ts, t)
        if i == 0:
            return None  # cursor not seen yet — draw nothing
        if i >= len(self.pts):
            return self.pts[-1][1], self.pts[-1][2]
        t0, x0, y0 = self.pts[i - 1]
        t1, x1, y1 = self.pts[i]
        import math
        dist = math.hypot(x1 - x0, y1 - y0)
        if dist > _SYNTH_DIST_PX:
            # A teleport: synthesize the hand that was never recorded.
            mt = _fitts_ms(dist) / 1000.0
            arrive = t1 - min(0.2, max(0.0, (t1 - t0) - mt))
            start = max(t0, arrive - mt)
            if t <= start:
                return x0, y0
            if t >= arrive:
                return x1, y1
            s = _ease_smooth((t - start) / (arrive - start))
            bow = min(dist * 0.06, 36.0) * (1 if int(x0 + x1) % 2 else -1)
            px, py = -(y1 - y0) / dist * bow, (x1 - x0) / dist * bow
            mx, my = x0 + (x1 - x0) / 2 + px, y0 + (y1 - y0) / 2 + py
            u = 1 - s
            return (u * u * x0 + 2 * u * s * mx + s * s * x1,
                    u * u * y0 + 2 * u * s * my + s * s * y1)
        if t1 <= t0 or t1 - t0 > 1.5:  # gap: hold, do not glide across idle
            return x0, y0
        f = (t - t0) / (t1 - t0)
        return x0 + (x1 - x0) * f, y0 + (y1 - y0) * f


DEFAULT_SETTINGS = {
    "intro": True, "chapters": True, "cursor": "arrow", "camera": False,
    # evidence: the exact QA render. presentation: the watchable
    # overview (camera, no strip, tighter idle). One knob, so modes
    # never fork into hardcoded back-and-forth edits. Presentation is
    # the product default (owner, 2026-08-27); every proof register
    # pins evidence explicitly: the PR webhook, hybrid cloud renders,
    # and QA sessions (the record-demo skill sets QA_FILM_STYLE).
    "style": "presentation",
    "strip": True,
    "idle_compress": None,   # None = the module constants
    "active_cap_s": None,
    "final_hold_s": None,
    # Source-time multiplier (the demo grammar's speed). Evidence plays
    # real time; presentation tightens the whole take without touching
    # card holds.
    "speed": 1.0,
}


def _ease_smooth(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


class Camera:
    """Eased zoom toward clicks, plus scripted region beats (the __qaZoom
    verb in the record). While any envelope is up, the pan target locks to
    the click point or the beat's region center — a window that trails the
    wandering cursor mid-zoom reads as wobble, not as camera work."""

    # Region-beat easing: in a touch faster than out (the settled demo.py
    # grammar).
    BEAT_IN_S = 0.95
    BEAT_OUT_S = 1.25

    def __init__(
        self, clicks: list[dict], cursor: "._CursorTrack",
        zoom_max: float = 1.32, attack: float = 0.55, hold: float = 1.3, release: float = 0.8,
        beats: list[dict] | None = None,
    ) -> None:
        self.clicks = sorted(clicks, key=lambda c: c["at"])
        self.cursor = cursor
        self.zoom_max = zoom_max
        self.attack, self.hold, self.release = attack, hold, release
        # {at, until, cx, cy, z} in CSS px, built from 'z' events.
        self.beats = sorted(beats or [], key=lambda b: b["at"])
        self._pan: tuple[float, float] | None = None

    def _click_env(self, t: float) -> tuple[float, dict | None]:
        f_max, best = 0.0, None
        for c in self.clicks:
            dt = t - (c["at"] - self.attack)
            if dt < 0:
                continue
            total = self.attack + self.hold + self.release
            if dt > total:
                continue
            if dt < self.attack:
                f = _ease_smooth(dt / self.attack)
            elif dt < self.attack + self.hold:
                f = 1.0
            else:
                f = 1.0 - _ease_smooth((dt - self.attack - self.hold) / self.release)
            if f > f_max:
                f_max, best = f, c
        return f_max, best

    def _beat_env(self, t: float) -> tuple[float, dict | None]:
        f_max, best = 0.0, None
        for b in self.beats:
            if t < b["at"] or t > b["until"] + self.BEAT_OUT_S:
                continue
            if t < b["at"] + self.BEAT_IN_S:
                f = _ease_smooth((t - b["at"]) / self.BEAT_IN_S)
            elif t <= b["until"]:
                f = 1.0
            else:
                f = 1.0 - _ease_smooth((t - b["until"]) / self.BEAT_OUT_S)
            if f > f_max:
                f_max, best = f, b
        return f_max, best

    def zoom(self, t: float) -> float:
        fc, _ = self._click_env(t)
        fb, b = self._beat_env(t)
        z = 1.0 + (self.zoom_max - 1.0) * fc
        if b is not None:
            z = max(z, 1.0 + (b["z"] - 1.0) * fb)
        return z

    def pan(self, t: float) -> tuple[float, float] | None:
        tgt = self.cursor.at(t)
        fc, c = self._click_env(t)
        if c is not None and fc > 0:
            base = tgt or (c["x"], c["y"])
            tgt = (base[0] + (c["x"] - base[0]) * fc,
                   base[1] + (c["y"] - base[1]) * fc)
        fb, b = self._beat_env(t)
        if b is not None and fb > 0:
            base = tgt or (b["cx"], b["cy"])
            tgt = (base[0] + (b["cx"] - base[0]) * fb,
                   base[1] + (b["cy"] - base[1]) * fb)
        if tgt is None:
            return self._pan
        if self._pan is None:
            self._pan = tgt
        else:
            a = 0.12
            self._pan = (
                self._pan[0] + (tgt[0] - self._pan[0]) * a,
                self._pan[1] + (tgt[1] - self._pan[1]) * a,
            )
        return self._pan


def _settings() -> dict:
    """Film options: dashboard file, then the per-job style override.

    The fleet has no settings file, so a job's style rides the payload
    into QA_FILM_STYLE. presentation = watchable overview: camera on,
    evidence strip off, idle tighter, holds longer. evidence = the
    exact QA render, unchanged. Both come from the same record."""
    try:
        s = json.loads(Path("data/settings.json").read_text()).get("film", {})
        out = {**DEFAULT_SETTINGS, **s}
    except (OSError, ValueError):
        out = dict(DEFAULT_SETTINGS)
    env_style = os.environ.get("QA_FILM_STYLE", "").strip().lower()
    if env_style in ("evidence", "presentation"):
        out["style"] = env_style
    if out.get("style") == "presentation":
        out.setdefault("_style_applied", True)
        out["camera"] = True
        out["strip"] = False
        out["idle_compress"] = 3.5
        out["active_cap_s"] = 5.0
        out["final_hold_s"] = 4.5
        out["speed"] = 1.5
        # On-screen scroll speed cap, applied after the speed multiplier:
        # a 1.5x-paced glide can pass 1200 px/s, which reads as a whoosh.
        out["scroll_px_s_cap"] = 950.0
    return out


_ASSETS = Path(__file__).resolve().parent / "assets"
_asset_cache: dict[str, Image.Image | None] = {}


def _asset(name: str, width: int) -> Image.Image | None:
    key = f"{name}:{width}"
    if key not in _asset_cache:
        try:
            img = Image.open(_ASSETS / name).convert("RGBA")
            _asset_cache[key] = img.resize(
                (width, round(img.height * width / img.width))
            )
        except OSError:
            _asset_cache[key] = None
    return _asset_cache[key]


def _card(
    size: tuple[int, int], main: str, meta_lines: list[str], mark: bool = False
) -> Image.Image:
    """A dark interstitial card: one statement, meta lines under it."""
    img = Image.new("RGB", size, (17, 17, 17))
    d = ImageDraw.Draw(img)
    f_main = _font(34)
    f_meta = _font(16)
    y = size[1] // 2 - 40
    if mark:
        eye = _asset("brand-eye.png", 56)
        if eye:
            img.paste(eye, (size[0] // 2 - 28, y - 96), eye)
    d.text((size[0] // 2, y), main[:70], font=f_main, fill=(245, 245, 244), anchor="mm")
    y += 44
    for line in meta_lines:
        d.text((size[0] // 2, y), line[:90], font=f_meta, fill=(140, 140, 140), anchor="mm")
        y += 26
    return img


def _fade(a: Image.Image, b: Image.Image, n: int = FADE_FRAMES) -> list[Image.Image]:
    """Ease-in-out cross-fade (motion principles, applied to the cut)."""
    out = []
    for i in range(1, n + 1):
        t = i / (n + 1)
        alpha = t * t * (3 - 2 * t)  # smoothstep
        out.append(Image.blend(a, b, alpha))
    return out


def _luma_stats(img: Image.Image) -> tuple[float, float]:
    g = img.convert("L").resize((64, 40))
    hist = g.histogram()
    total = sum(hist)
    mean = sum(i * c for i, c in enumerate(hist)) / total
    var = sum(c * (i - mean) ** 2 for i, c in enumerate(hist)) / total
    return mean, var**0.5


def _thumb(img: Image.Image) -> Image.Image:
    return img.convert("L").resize((96, 60))


def _thumbs_differ(a: Image.Image, b: Image.Image, threshold: float = 1.2) -> bool:
    """Compare per-region, not whole-frame: a white card appearing on paper
    barely moves the global mean (this deduped away the settings card in the
    design-tour film). A localized change lights up its own cell."""
    from PIL import ImageChops

    diff = ImageChops.difference(a, b)
    w, h = diff.size
    cw, ch = w // 8, h // 5
    for gx in range(8):
        for gy in range(5):
            cell = diff.crop((gx * cw, gy * ch, (gx + 1) * cw, (gy + 1) * ch))
            hist = cell.histogram()
            total = sum(hist)
            if total == 0:
                continue
            mean = sum(i * c for i, c in enumerate(hist)) / total
            if mean > threshold:
                return True
    return False


# Fallback pointer polygon; the sunseal cursor PNG is preferred. Its SVG tip
# sits at (5,3) of a 24 box, so the hotspot offset is (0.208, 0.125).
_ARROW = [(0, 0), (0, 17), (4.5, 13), (7.5, 20), (10.5, 18.7), (7.5, 12), (13, 12)]


def _paste_cursor(frame: Image.Image, draw: ImageDraw.ImageDraw, x: float, y: float) -> None:
    png = _asset("cursor.png", 34)
    if png:
        frame.paste(png, (round(x - png.width * 0.208), round(y - png.height * 0.125)), png)
        return
    pts = [(x + px * 1.15, y + py * 1.15) for px, py in _ARROW]
    draw.polygon(pts, fill=(255, 255, 255, 245), outline=(17, 17, 17, 255), width=2)


def _heal_tiling(img: Image.Image) -> Image.Image:
    """Chrome's clip.scale=2 capture can tile the viewport 2x2 at 1x while a
    hardware-accelerated <video> plays (seen 2026-08-18 on Chrome 150). The
    signature is identical left and right half-quadrants. Heal by cropping
    the top-left quadrant and scaling it back up."""
    from PIL import ImageChops

    w, h = img.size
    if w < 200 or h < 200:
        return img
    tl = img.crop((0, 0, w // 2, h // 2)).convert("L")
    tr = img.crop((w // 2, 0, w, h // 2)).convert("L")
    diff = ImageChops.difference(tl, tr)
    if diff.getbbox() is None or diff.getextrema()[1] < 8:
        return img.crop((0, 0, w // 2, h // 2)).resize((w, h))
    return img


class SourceProvider:
    """The viewport at any session time. Real stills are ground truth at
    their capture moments; between them, when the page was scrolling, the
    viewport is synthesized by cropping the page-state's full-page capture
    at the interpolated scroll offset — smooth motion from static stills."""

    def __init__(self, session_dir: Path, man: dict, stills: list[dict]) -> None:
        self.dir = Path(session_dir)
        self.stills = stills
        self.ts = [s["at"] for s in stills]
        ev = man["events"]
        self.scrolls = sorted(
            (e["at"], float(e.get("y", 0)))
            for e in ev
            if e.get("kind") == "input" and e.get("k") == "s"
        )
        self.scroll_ts = [s[0] for s in self.scrolls]
        self.navs = sorted(e["at"] for e in ev if e.get("kind") == "navigated")
        self.fulls = sorted(
            (e["at"], e.get("file", ""))
            for e in ev
            if e.get("kind") == "fullpage" and e.get("file")
        )
        # Continuous scroll gestures: consecutive scroll samples with no
        # real pause between them. One gesture gets one source.
        self.scroll_windows: list[tuple[float, float]] = []
        for at, _y in self.scrolls:
            if self.scroll_windows and at - self.scroll_windows[-1][1] <= 0.6:
                self.scroll_windows[-1] = (self.scroll_windows[-1][0], at)
            else:
                self.scroll_windows.append((at, at))
        self.scroll_windows = [w for w in self.scroll_windows if w[1] > w[0]]

        self._img: dict[str, Image.Image] = {}
        self._full_valid: dict[str, bool] = {}
        self._band: dict[tuple[str, str], int] = {}
        # The viewport baseline comes from a PNG still (always captured at
        # 2x device px); motion JPEGs ride whatever density Chrome sent.
        first_still = next(
            (s for s in stills if s["file"].startswith("frame-")), stills[0]
        )
        first = self._still_img(first_still["file"])
        self.vp_w2, self.vp_h2 = first.size  # 2x device px of the viewport

    @staticmethod
    def frame_ok(path, max_px: int = 20_000_000, max_w: int = 3200) -> bool:
        # Reject implausibly large captures — corrupted-capture artifacts
        # (311 MP tiled frames crashed PIL; 5120-wide frames of an inflated
        # window poisoned a film). Stills are viewport-sized (2880x1686);
        # full-page captures are viewport-wide but legitimately tall, so
        # that path passes wider bounds.
        try:
            if str(path).endswith(".jpg"):
                with Image.open(path) as im:  # header read only, no decode
                    w, h = im.size
            else:
                with open(path, "rb") as f:
                    hdr = f.read(24)
                w = int.from_bytes(hdr[16:20], "big")
                h = int.from_bytes(hdr[20:24], "big")
            return 0 < w * h <= max_px and w <= max_w
        except OSError:
            return False

    def _still_img(self, name: str) -> Image.Image:
        if name not in self._img:
            self._img[name] = _heal_tiling(
                Image.open(self.dir / "frames" / name).convert("RGB")
            )
        return self._img[name]

    def _full_img(self, name: str) -> Image.Image | None:
        if name not in self._img:
            if not self.frame_ok(self.dir / "frames" / name, max_px=120_000_000, max_w=6000):
                return None
            try:
                self._img[name] = Image.open(self.dir / "frames" / name).convert("RGB")
            except OSError:
                return None
        return self._img[name]

    def _scroll_lin(self, t: float) -> float:
        if not self.scrolls:
            return 0.0
        i = bisect_right(self.scroll_ts, t)
        if i == 0:
            return 0.0
        t0, y0 = self.scrolls[i - 1]
        if i >= len(self.scrolls):
            return y0
        t1, y1 = self.scrolls[i]
        if t1 - t0 > 1.5:  # gap: hold, do not glide across idle
            return y0
        f = (t - t0) / max(t1 - t0, 1e-6)
        # Inside one continuous gesture the samples already describe the
        # real motion, so the segments join at constant velocity. Easing
        # each 0.2 s segment separately made the page accelerate and brake
        # twenty times in two seconds, which reads as a stutter.
        if t1 - t0 > 0.6:
            f = f * f * (3 - 2 * f)
        return y0 + (y1 - y0) * f

    def scroll_y(self, t: float) -> float:
        # A short centered average turns the piecewise-linear sample chain
        # into a C1 path: velocity ramps instead of stepping at every
        # sample. Averaging a monotone signal never overshoots, and at
        # sample times the deviation is curvature-bound (a few px), so
        # stitch registration holds.
        d = 0.06
        return (self._scroll_lin(t - d) + 2.0 * self._scroll_lin(t)
                + self._scroll_lin(t + d)) / 4.0

    def _full_ok(self, full_name: str) -> bool:
        cached = self._full_valid.get(full_name)
        if cached is not None:
            return cached
        ok = True
        full = self._full_img(full_name)
        at = next((a for a, n in self.fulls if n == full_name), None)
        if full is None or at is None:
            ok = full is not None
        else:
            # Validate at SEVERAL offsets, farthest from the capture
            # first. A page with scroll-driven transforms is
            # self-consistent near its capture offset and lies at the
            # others; one nearby check passed while the film doubled.
            import statistics
            same = [s for s in self.stills
                    if not any(min(s["at"], at) < n <= max(s["at"], at)
                               for n in self.navs)]
            cap_y = self.scroll_y(at)
            same.sort(key=lambda s: -abs(self.scroll_y(s["at"]) - cap_y))
            picked, seen_y = [], []
            for s in same:
                sy = self.scroll_y(s["at"])
                if all(abs(sy - v) > 150 for v in seen_y) or not picked:
                    picked.append(s)
                    seen_y.append(sy)
                if len(picked) >= 3:
                    break
            # Per-cell verdict on an 8x5 grid, decided across ALL picked
            # stills. A page-wide transform lie (the GSAP double) lights
            # most of the grid at EVERY offset; one still overlapping a
            # big animated widget lights cells at that offset only and
            # should not cost the page its smooth scroll. Differences
            # pinned to the top row are a sticky header the crop scrolled
            # away — a band-shaped lie, honest answer is real stills.
            fails = checked = 0
            for s in picked:
                y = round(min(max(self.scroll_y(s["at"]) * 2, 0),
                              max(full.height - self.vp_h2, 0)))
                crop = full.crop((0, y, min(self.vp_w2, full.width),
                                  y + self.vp_h2))
                ref = self._still_img(s["file"])
                a = crop.convert("L").resize((64, 40))
                b = ref.convert("L").resize((64, 40))
                ad, bd = list(a.getdata()), list(b.getdata())
                cells = []
                for cy in range(5):
                    for cx in range(8):
                        tot = 0
                        for py in range(cy * 8, cy * 8 + 8):
                            row = py * 64 + cx * 8
                            for px in range(8):
                                tot += abs(ad[row + px] - bd[row + px])
                        cells.append(tot / 64.0)
                bad = [i for i, d in enumerate(cells) if d >= 20.0]
                frac = len(bad) / len(cells)
                top_bad = sum(1 for i in bad if i < 8)
                sticky = top_bad >= 6 and (len(bad) - top_bad) <= 4
                checked += 1
                if sticky or frac >= 0.6:
                    why = ("sticky chrome suspected" if sticky and frac < 0.6
                           else f"{len(bad)}/40 cells disagree")
                    print(f"[film] fullpage {full_name} vs still at offset "
                          f"{self.scroll_y(s['at']):.0f}: {why}; scroll "
                          f"uses real stills", flush=True)
                    ok = False
                    break
                if frac >= 0.3:
                    fails += 1
            if ok and checked and fails > checked // 2:
                print(f"[film] fullpage {full_name} disagrees with "
                      f"{fails}/{checked} validation stills; scroll uses "
                      f"real stills", flush=True)
                ok = False
        self._full_valid[full_name] = ok
        return ok

    def _full_for(self, t: float) -> str | None:
        # Latest full-page capture for the same page state (no navigation in
        # between); one captured moments later in the same state also counts.
        best = None
        for at, name in self.fulls:
            if at <= t and not any(at < n <= t for n in self.navs):
                best = name
            elif at > t and best is None and not any(t < n <= at for n in self.navs) and at - t < 6:
                best = name
        return best

    def scrolling_at(self, t: float) -> bool:
        """True while the page is inside a continuous scroll gesture."""
        for t0, t1 in self.scroll_windows:
            if t0 - 0.15 <= t <= t1 + 0.35:
                return True
        return False

    def _pair_dy(self, a_name: str, b_name: str,
                 a_img: Image.Image, b_img: Image.Image,
                 hint_px: float, wide: bool = False) -> float | None:
        """Measured vertical travel (CSS px) between two real frames, by
        row-profile registration. Anchor stamps are ~±30 ms estimates —
        ~15 px of error at glide speed, which reads as a blip at every
        pair switch. The pixels themselves carry the true delta. wide
        searches ±half the viewport with no hint (inner scrolls, where
        the window offset is blind) and demands a stricter match."""
        key = ("dy", a_name, b_name, wide)
        if key in self._band:
            v = self._band[key]
            return None if v is None else float(v)
        h = 200
        pa = a_img.convert("L").resize((48, h))
        pb = b_img.convert("L").resize((48, h))
        ra = [sum(pa.crop((0, r, 48, r + 1)).getdata()) for r in range(h)]
        rb = [sum(pb.crop((0, r, 48, r + 1)).getdata()) for r in range(h)]
        # Search around the hint: content in B sits hint rows higher.
        hint_rows = hint_px * 2.0 * h / self.vp_h2
        span = h // 2 if wide else 24
        best = (1e18, None)
        for s in range(int(hint_rows) - span, int(hint_rows) + span + 1):
            n = 0
            tot = 0.0
            for r in range(h):
                r2 = r + s
                if 0 <= r2 < h:
                    tot += abs(ra[r2] - rb[r])
                    n += 1
            if n >= h // 3:
                d = tot / n
                if d < best[0]:
                    best = (d, s)
        out: float | None = None
        if best[1] is not None and best[0] < (320.0 if wide else 500.0):
            out = best[1] * self.vp_h2 / (2.0 * h)
        self._band[key] = out
        return out

    def _fixed_left(self, a_name: str, b_name: str,
                    a_img: Image.Image, b_img: Image.Image) -> int:
        """Device-px width of screen-fixed chrome on the left (an app
        shell's sidebar), measured like the top band: columns identical
        between two frames whose content moved are fixed."""
        key = ("lx", a_name, b_name)
        if key in self._band:
            return self._band[key]
        w = 96
        pa = a_img.convert("L").resize((w, 120))
        pb = b_img.convert("L").resize((w, 120))
        run = 0
        for c in range(w):
            diff = sum(
                abs(pa.getpixel((c, r)) - pb.getpixel((c, r)))
                for r in range(120)
            ) / 120.0
            if diff < 4.0:
                run += 1
            else:
                break
        px = 0
        if run >= 2:
            px = round(run / w * self.vp_w2)
        self._band[key] = px
        return px

    def _sticky_band(self, a_name: str, b_name: str,
                     a_img: Image.Image, b_img: Image.Image) -> int:
        """Device-px height of screen-fixed chrome at the top, measured by
        comparing two real frames at DIFFERENT scroll offsets: rows that
        match at the same screen position while the page moved under them
        are fixed. 0 when nothing is fixed."""
        key = (a_name, b_name)
        if key in self._band:
            return self._band[key]
        a = a_img.convert("L").resize((64, 160))
        b = b_img.convert("L").resize((64, 160))
        ad, bd = list(a.getdata()), list(b.getdata())
        run = 0
        for r in range(160):
            diff = sum(
                abs(ad[r * 64 + c] - bd[r * 64 + c]) for c in range(64)
            ) / 64.0
            if diff < 5.0:
                run += 1
            else:
                break
        h = 0
        if run >= 2:  # >= ~2% of the viewport actually fixed
            h = round(run / 160.0 * self.vp_h2)
        self._band[key] = h
        return h

    def travel_scale(self, start: float, end: float) -> float:
        """Measured-to-sampled travel ratio for the pair spanning this
        segment. Pacing works in sample space while the stitch renders
        measured geometry; when they disagree the on-screen speed beats
        the cap by exactly this ratio. Clamped so registration noise
        cannot stretch pacing wildly; 1.0 whenever no dense pair exists
        (sparse takes are untouched)."""
        mid = (start + end) / 2.0
        i = bisect_right(self.ts, mid) - 1
        if i < 0 or i + 1 >= len(self.stills):
            return 1.0
        a, b = self.stills[i], self.stills[i + 1]
        if b["at"] - a["at"] > 0.6 or any(a["at"] < n <= b["at"] for n in self.navs):
            return 1.0
        ya, yb = self.scroll_y(a["at"]), self.scroll_y(b["at"])
        dy_s = yb - ya
        if abs(dy_s) < 12.0:
            return 1.0
        ia, ib = self._still_img(a["file"]), self._still_img(b["file"])
        if ia.width != ib.width:
            return 1.0
        dy_m = self._pair_dy(a["file"], b["file"], ia, ib, dy_s)
        if dy_m is None:
            return 1.0
        return min(max(abs(dy_m) / abs(dy_s), 0.7), 1.7)

    def _stitch(self, t: float, y_t: float) -> tuple[str, Image.Image] | None:
        """The viewport at scroll y_t, stitched from the two real frames
        around t. Both anchors are truthful captures at known offsets, so
        the composite never inherits a fullpage's lies (scroll transforms,
        vh relayout, sticky chrome baked at one offset). Fixed top chrome
        is measured between the anchors and pinned."""
        i = bisect_right(self.ts, t) - 1
        if i < 0 or i + 1 >= len(self.stills):
            return None
        a, b = self.stills[i], self.stills[i + 1]
        if any(a["at"] < n <= b["at"] for n in self.navs):
            return None
        if t - a["at"] > 1.2 or b["at"] - t > 1.2:
            return None
        ya, yb = self.scroll_y(a["at"]), self.scroll_y(b["at"])
        lo, hi = min(ya, yb), max(ya, yb)
        vh_css = self.vp_h2 / 2.0
        # Inner scrolls record window y = 0, so the samples are blind;
        # the pixels still carry the travel. Registration-only mode: the
        # pair delta is measured wide, the sweep fraction comes from
        # time, and the shell's fixed chrome is pinned below.
        inner = abs(hi - lo) <= 8.0 and b["at"] - a["at"] <= 0.6
        if not inner:
            if not (8.0 < hi - lo <= vh_css * 0.8):
                return None
            if not (lo - 40 <= y_t <= hi + 40):
                return None
            y_t = min(max(y_t, lo), hi)
        ia, ib = self._still_img(a["file"]), self._still_img(b["file"])
        # Frame heights drift 1-2 device px mid-session (a 1684 among
        # 1686s); requiring exact equality dropped every pair touching a
        # drifted frame and the glide popped there instead of sweeping.
        if (ia.width != self.vp_w2 or ib.width != self.vp_w2
                or abs(ia.height - self.vp_h2) > 8
                or abs(ib.height - self.vp_h2) > 8):
            return None
        # Timing from the scroll samples, geometry from the pixels: the
        # window's position along the pair is the sample fraction, but the
        # pair's travel is measured by registration, so a stamp error
        # cannot blip the picture at pair switches.
        if inner:
            dy_m = self._pair_dy(a["file"], b["file"], ia, ib, 0.0, wide=True)
            if dy_m is None or abs(dy_m) <= 10 or abs(dy_m) > vh_css * 0.8:
                return None
            dy = dy_m
            f = min(max((t - a["at"]) / max(b["at"] - a["at"], 1e-6), 0.0), 1.0)
        else:
            dy = yb - ya
            dy_m = self._pair_dy(a["file"], b["file"], ia, ib, dy)
            if dy_m is not None and abs(dy_m - dy) <= 120:
                dy = dy_m
            f = min(max((y_t - ya) / (yb - ya), 0.0), 1.0)
        key = f"stitch:{a['file']}+{b['file']}@{round(f * dy / 2) * 2}"
        canvas = Image.new("RGB", (self.vp_w2, self.vp_h2), (255, 255, 255))
        # Far frame first, near frame on top: the nearer one carries any
        # animated region at the freshest state.
        near_a = abs(t - a["at"]) <= abs(b["at"] - t)
        pa = (0, round(-f * dy * 2))
        pb = (0, round((1.0 - f) * dy * 2))
        if near_a:
            canvas.paste(ib, pb)
            canvas.paste(ia, pa)
        else:
            canvas.paste(ia, pa)
            canvas.paste(ib, pb)
        src = ia if near_a else ib
        band = self._sticky_band(a["file"], b["file"], ia, ib)
        if band > 0:
            # On small shifts the far frame's copy of the fixed chrome
            # peeks out just below the measured band (a ghost toolbar
            # button); extend the pin over that margin. Large shifts put
            # the far frame's chrome nowhere near the band.
            pad = round(abs(dy) * 2)
            if pad > 90:
                pad = 0
            canvas.paste(src.crop((0, 0, self.vp_w2, band + pad)), (0, 0))
        if inner:
            # The app shell around an inner scroller does not move;
            # shifting whole frames would slide the sidebar with the
            # panel. Pin the measured fixed left band.
            left = self._fixed_left(a["file"], b["file"], ia, ib)
            if left > 0:
                canvas.paste(src.crop((0, 0, left, src.height)), (0, 0))
        return (key, canvas)

    def _closest_by_offset(self, y_t: float, t: float) -> dict:
        """The still whose own scroll offset is nearest the wanted one.

        Without a full-page source, the temporally nearest still can sit a
        whole screen away from where the page actually is, and the film
        cuts instead of gliding. Matching on offset keeps the motion
        monotonic; ties break on time.
        """
        same_state = [
            s for s in self.stills
            if not any(min(s["at"], t) < n <= max(s["at"], t) for n in self.navs)
        ] or self.stills
        return min(
            same_state,
            key=lambda s: (abs(self.scroll_y(s["at"]) - y_t), abs(s["at"] - t)),
        )

    def at(self, t: float, fallback_idx: int | None = None) -> tuple[str, Image.Image]:
        i = bisect_right(self.ts, t) - 1
        if i < 0:
            i = fallback_idx if fallback_idx is not None else 0
        i = max(0, min(i, len(self.stills) - 1))
        still = self.stills[i]
        y_t = self.scroll_y(t)
        y_still = self.scroll_y(still["at"])
        moving = self.scrolling_at(t)
        if moving or abs(y_t - y_still) > 24:
            # Two truthful anchors beat any single-capture reconstruction:
            # the stitch shows the page as it actually painted (sticky
            # chrome pinned, no fullpage relayout or transform lies) and
            # sweeps at 24 fps between the real motion frames.
            stitched = self._stitch(t, y_t)
            if stitched is not None:
                return stitched
        if moving:
            # Gesture head/tail on a densely covered take holds ONE real
            # frame: near the gesture's end offset, the frame ahead (the
            # rest state, identical frame to frame); before that, the one
            # behind. A hold that advanced with the segments popped the
            # residual creep ~100 px at a time, and falling through to a
            # fullpage crop can swap in a different layout. Sparse takes
            # (0.7 s stills only) keep the fullpage path — it is all
            # they have.
            j = min(i + 1, len(self.stills) - 1)
            if 0 < self.stills[j]["at"] - still["at"] <= 0.5:
                win = next((w for w in self.scroll_windows
                            if w[0] - 0.15 <= t <= w[1] + 0.35), None)
                y_end = self.scroll_y(win[1] + 0.4) if win else y_t
                near = self.stills[j] if abs(y_t - y_end) < 40 else still
                return (near["file"], self._still_img(near["file"]))
        # One source for a whole scroll gesture. Alternating between a
        # synthesized crop and a real still inside the same gesture is what
        # made the picture jiggle.
        if moving or abs(y_t - y_still) > 24:
            full_name = self._full_for(t)
            if full_name and not self._full_ok(full_name):
                full_name = None
            full = self._full_img(full_name) if full_name else None
            if full is not None:
                top = round(min(max(y_t * 2, 0), max(full.height - self.vp_h2, 0)))
                crop = full.crop((0, top, min(self.vp_w2, full.width), top + self.vp_h2))
                if crop.size != (self.vp_w2, self.vp_h2):
                    padded = Image.new("RGB", (self.vp_w2, self.vp_h2), (255, 255, 255))
                    padded.paste(crop, (0, 0))
                    crop = padded
                return (f"{full_name}@{top // 8}", crop)
            # No full-page source for this state: pick the still that sits
            # closest to where the page is, so the cut lands near the truth.
            if abs(y_t - y_still) > 24:
                still = self._closest_by_offset(y_t, t)
        return (still["file"], self._still_img(still["file"]))


def render(out_dir: str | Path) -> dict[str, str]:
    out = Path(out_dir)
    man = json.loads((out / "manifest.json").read_text())
    frames = man["frames"]
    events = man["events"]
    t0 = man["started_at"]
    if not frames:
        raise RuntimeError("no frames recorded")

    settings = _settings()
    cursor = _CursorTrack(events)
    clicks = [
        e for e in events
        if e.get("kind") == "input" and e.get("k") == "c" and "x" in e
    ]
    # Scripted camera beats from the record's zoom verb ('z' events). A
    # beat ends early if the page scrolls or navigates: the recorded box
    # is viewport-relative and stops matching pixels once the page moves.
    beats: list[dict] = []
    if settings.get("camera"):
        moved_ts = sorted(
            [e["at"] for e in events
             if e.get("kind") == "input" and e.get("k") == "s"]
            + [e["at"] for e in events if e.get("kind") == "navigated"]
        )
        css_vw = None
        for fr in frames:
            if fr["file"].startswith("frame-"):
                try:
                    with Image.open(out / "frames" / fr["file"]) as im0:
                        css_vw = im0.width / 2.0
                except OSError:
                    continue
                break
        for e in events:
            if e.get("kind") != "input" or e.get("k") != "z":
                continue
            bb = e.get("bb")
            if not (css_vw and isinstance(bb, list) and len(bb) == 4 and bb[2] > 0):
                continue
            until = e["at"] + (float(e.get("hold") or 0) or 2.6)
            nb = next((b for b in moved_ts if b > e["at"] + 0.15), None)
            if nb is not None:
                until = min(until, nb)
            if until <= e["at"] + 0.3:
                continue
            fit = css_vw * 0.62 / max(bb[2], 1)
            beats.append({
                "at": e["at"], "until": until,
                "z": 2.0 if fit >= 1.75 else 1.5,
                "cx": bb[0] + bb[2] / 2.0, "cy": bb[1] + bb[3] / 2.0,
            })
    cam = (
        Camera(clicks, cursor, zoom_max=1.22, hold=1.0, beats=beats)
        if settings.get("camera") else None
    )
    marks = [
        e for e in events
        if e.get("kind") == "input" and e.get("k") == "g" and e.get("label")
    ]
    strip_events = []
    for e in events:
        line = _evidence_line(e) if e.get("kind") in EVIDENCE_STRIP_KINDS else None
        if line:
            strip_events.append({"at": e["at"], "line": line})

    # ── frame selection: cut lead idle, tail idle, white flashes, duplicates.
    # The cuts are also a diagnostic: a session with heavy trimming was hard
    # to watch, which usually means the walkthrough itself has dead time.
    # Marks count: a named chapter is intent, and an authored take of
    # above-the-fold hovers has no click or scroll before it — the lead
    # trim ate half a take that way.
    input_ts = [
        e["at"] for e in events
        if e.get("kind") == "input" and e.get("k") in ("c", "d", "k", "s", "g")
    ]
    # Tail activity includes cursor moves: a driver lingering on a page while
    # moving the pointer is showing something, not idling.
    activity_ts = [
        e["at"] for e in events
        if e.get("kind") == "navigated"
        or (e.get("kind") == "input" and e.get("k") in ("c", "d", "k", "s", "m"))
    ]
    lead_cut = (min(input_ts) - LEAD_PAD_S) if input_ts else t0
    tail_cut = (max(activity_ts) + TAIL_PAD_S) if activity_ts else man["ended_at"]

    # Load thumbs first: paint-gap detection needs lookahead. A low-detail
    # still is a TRANSIENT paint gap only if the next still differs; a
    # low-detail still that repeats is a sparse page (the settings screen),
    # which is content. Pure white (std < 3) is always a gap.
    loaded: list[tuple[dict, Image.Image, float]] = []
    stats = {"lead": 0, "tail": 0, "dedup": 0}
    for i, fr in enumerate(frames):
        nxt = frames[i + 1]["at"] if i + 1 < len(frames) else None
        if fr["at"] < lead_cut and nxt is not None and nxt <= lead_cut:
            stats["lead"] += 1
            continue  # the last pre-input frame stays as the establishing shot
        if not SourceProvider.frame_ok(out / "frames" / fr["file"]):
            continue
        try:
            with Image.open(out / "frames" / fr["file"]) as im:
                thumb = _thumb(im)
        except OSError:
            continue
        hist = thumb.histogram()
        tot = sum(hist)
        mean = sum(v * c for v, c in enumerate(hist)) / tot
        std = (sum(c * (v - mean) ** 2 for v, c in enumerate(hist)) / tot) ** 0.5
        loaded.append((fr, thumb, std))

    kept: list[dict] = []
    prev_thumb = None
    prev_file: str | None = None
    for i, (fr, thumb, std) in enumerate(loaded):
        nxt_thumb = loaded[i + 1][1] if i + 1 < len(loaded) else None
        transient = nxt_thumb is not None and _thumbs_differ(thumb, nxt_thumb)
        if std < 3 or (std < 6 and transient):
            stats["blank"] = stats.get("blank", 0) + 1
            continue  # paint gap — the previous still holds through it
        # An unchanged page keeps its TIME (the drawn cursor animates across
        # it) but reuses the previous image, so identical stills decode once
        # and the encoder sees byte-identical frames instead of shimmer.
        if (
            prev_thumb is not None
            and prev_file is not None
            and not _thumbs_differ(prev_thumb, thumb)
        ):
            stats["dedup"] += 1
            kept.append({**fr, "file": prev_file, "dup": True})
            continue
        prev_thumb = thumb
        prev_file = fr["file"]
        kept.append(fr)
    # Tail: trim only trailing DUPLICATES past the activity window. A still
    # with new content is the OUTCOME of the last action (a page that painted
    # after the click) and must stay, or the film ends before the result
    # (this ate the settings page once).
    while len(kept) > 1 and kept[-1].get("dup") and kept[-1]["at"] > tail_cut:
        kept.pop()
        stats["tail"] += 1
    if kept:
        frames = kept
    if any(stats.values()):
        print(f"[film] stills: {stats}", flush=True)
    if stats.get("blank", 0) > max(2, len(frames) // 3):
        print(
            f"[film] WARNING: {stats['blank']} blank stills dropped — heavy "
            "paint gaps; review the contact sheet before publishing",
            flush=True,
        )

    font = _font(20)
    font_small = _font(15)

    # Real-time -> film-time map, so the report can seek the film from an
    # evidence timestamp. One entry per still segment, plus the chapters.
    tmap: list[list[float]] = []
    chapters_out: list[dict] = []

    # Build the output timeline. Screen time follows meaning (paced_dwell):
    # activity keeps real time, idle compresses gently, the last screen holds.
    activity_ts = sorted(
        [e["at"] for e in events if e.get("kind") == "navigated"]
        + [e["at"] for e in events
           if e.get("kind") == "input" and e.get("k") in ("c", "d", "k", "g")]
        # Dense real frames ARE visible motion — a scroll, a playing
        # video, a transition — and keep real time like any other
        # activity, or idle compression turns them into fast-forward.
        + [fr["at"] for i, fr in enumerate(frames)
           if i and fr["at"] - frames[i - 1]["at"] < 0.3]
    )
    film_frames: list[Image.Image] = []
    resized: dict[str, tuple[Image.Image, float]] = {}
    started = time.time()

    # One canvas for the whole film: the SMALLEST scaled still height.
    # Frame heights drift 1-2 device px mid-session (progress-2 mixed
    # 1686 and 1684), and pinning to the first frame painted a dark seam
    # row above the strip on every shorter still (measured: 13 of 72
    # sampled seconds). Cropping a couple of rows is invisible; filling
    # is not. A still shorter than the canvas by more than 8 px (a real
    # window resize) still letterboxes rather than losing content.
    heights = []
    for fr0 in frames:
        try:
            with Image.open(out / "frames" / fr0["file"]) as im0:
                heights.append(round(im0.height * OUT_WIDTH / im0.width))
        except OSError:
            continue
    canvas_h = {"v": min(heights) if heights else None}
    provider = SourceProvider(out, man, frames)

    def _resize_cached(key: str, img: Image.Image) -> tuple[Image.Image, float]:
        if key not in resized:
            scale = OUT_WIDTH / img.width
            rs = img.resize((OUT_WIDTH, round(img.height * scale)))
            if canvas_h["v"] is None:
                canvas_h["v"] = rs.height
            if rs.height > canvas_h["v"]:
                rs = rs.crop((0, 0, OUT_WIDTH, canvas_h["v"]))
            elif rs.height < canvas_h["v"]:
                fixed = Image.new("RGB", (OUT_WIDTH, canvas_h["v"]), (17, 17, 17))
                fixed.paste(rs, (0, 0))
                rs = fixed
            # CSS px -> output px. Sources differ in pixel density (2x PNG
            # stills, motion JPEGs at whatever Chrome streamed); every one
            # shows the same CSS viewport, so the map comes from the
            # viewport baseline, not from the source's own width.
            resized[key] = (rs, OUT_WIDTH / max(provider.vp_w2 / 2.0, 1.0))
            if len(resized) > 400:
                resized.pop(next(iter(resized)))
        return resized[key]

    def _load(idx: int) -> tuple[Image.Image, float]:
        name = frames[idx]["file"]
        return _resize_cached(name, provider._still_img(name))

    poster_path = out / "poster.jpg"
    poster_done = False
    first_click_at = clicks[0]["at"] if clicks else None

    first_frame, _ = _load(0)
    card_size = (first_frame.width,
                 first_frame.height + (STRIP_H if settings.get("strip", True) else 0))
    fade_from: Image.Image | None = None
    if settings["intro"] and (man.get("title") or man.get("url")):
        when = time.strftime("%b %d, %Y", time.localtime(t0))
        intro = _card(
            card_size,
            man.get("title") or man["url"],
            [man["url"], f"{when} · recorded by questline"],
            mark=True,
        )
        film_frames.extend([intro] * round(1.5 * FPS))
        fade_from = intro

    pending_marks = sorted(marks, key=lambda m: m["at"]) if settings["chapters"] else []
    # A card introduces its section; it never captions it afterwards.
    # Drivers often mark AFTER a navigation settles, which put the new
    # screen on film first and the card second ("you switch screens
    # before adding the slide"). A mark within a beat of a navigation
    # anchors its card to that navigation instead.
    nav_ts = sorted(e["at"] for e in events if e.get("kind") == "navigated")
    prev_anchor = 0.0
    for mk in pending_marks:
        anchor = mk["at"]
        last_nav = max((n for n in nav_ts if n <= mk["at"]), default=None)
        next_nav = min((n for n in nav_ts if n >= mk["at"]), default=None)
        # A mark with a navigation just AHEAD introduces the coming
        # screen: the card plays where the mark is, before the switch.
        # Only a mark that trails a navigation with nothing ahead is the
        # late-caption case that anchors back.
        if (next_nav is None or next_nav - mk["at"] > 2.8) and \
                last_nav is not None and mk["at"] - last_nav <= 2.8:
            anchor = last_nav
        anchor = max(anchor, prev_anchor + 0.05)
        mk["_anchor"] = anchor
        prev_anchor = anchor
    # The page the strip names follows navigation, so multi-origin films
    # stay honest about where each frame was taken.
    nav_urls = sorted(
        (e["at"], e["url"]) for e in events
        if e.get("kind") == "navigated" and e.get("url")
    )

    def _url_at(ts: float) -> str:
        cur = man["url"]
        for at, u in nav_urls:
            if at <= ts:
                cur = u
            else:
                break
        return cur

    # Coordinates recorded at click time stop matching pixels once the page
    # scrolls or navigates; rings never outlive that.
    ring_breaks = sorted(
        [e["at"] for e in events if e.get("kind") == "input" and e.get("k") == "s"]
        + [at for at, _ in nav_urls]
    )

    def _ring_valid(click_at: float, ts: float) -> bool:
        return not any(click_at < b <= ts for b in ring_breaks)

    frame_hashes: dict[str, str] = {}

    def _frame_hash(name: str) -> str:
        if name not in frame_hashes:
            try:
                frame_hashes[name] = hashlib.md5(
                    (out / "frames" / name).read_bytes()
                ).hexdigest()
            except OSError:
                frame_hashes[name] = name
        return frame_hashes[name]

    content_shown = False
    prev_hash: str | None = None
    static_run_s = 0.0
    for i, fr in enumerate(frames):
        start = fr["at"]
        is_last = i + 1 >= len(frames)
        end = frames[i + 1]["at"] if not is_last else start + 0.8
        dwell = paced_dwell(
            start, end, activity_ts, is_last,
            idle_compress=settings.get("idle_compress"),
            active_cap_s=settings.get("active_cap_s"),
            final_hold_s=settings.get("final_hold_s"),
        )
        # Identical pixels get about two seconds of screen time in total,
        # whatever the cursor was doing meanwhile ("the evidence chapter
        # holds a static screen for 14 s", tour-1).
        # A still that spans a scroll gets the screen time that scroll
        # needs, so the glide stays under MAX_SCROLL_PX_S.
        # Dense real frames (end - start under 0.3 s) play at real speed:
        # the stretch exists for sparse takes, where one still must carry
        # a whole glide without strobing.
        travel = abs(provider.scroll_y(end) - provider.scroll_y(start))
        if travel > 1:
            travel *= provider.travel_scale(start, end)
        if travel > 1 and (end - start) >= 0.3:
            dwell = min(max(dwell, travel / MAX_SCROLL_PX_S), SCROLL_STRETCH_CAP_S)
        dwell /= max(float(settings.get("speed") or 1.0), 0.1)
        px_cap = settings.get("scroll_px_s_cap")
        if px_cap and travel > 1 and travel / max(dwell, 1e-6) > px_cap:
            dwell = travel / px_cap

        h = _frame_hash(fr["file"])
        if h == prev_hash:
            static_run_s += end - start
            if static_run_s > 2.0 and not is_last:
                dwell = min(dwell, 0.25)
        else:
            static_run_s = 0.0
        prev_hash = h
        # A chapter card before the first frame that follows its mark. A
        # mark that lands before any product pixels registers as a chapter
        # without a card: the intro already holds the screen.
        while pending_marks and pending_marks[0]["_anchor"] <= start:
            mk = pending_marks.pop(0)
            if not content_shown:
                chapters_out.append(
                    {"label": str(mk["label"]), "film_t": round(len(film_frames) / FPS, 2)}
                )
                continue
            chapter = _card(card_size, str(mk["label"]), [])
            if film_frames:
                film_frames.extend(_fade(film_frames[-1], chapter))
            chapters_out.append(
                {"label": str(mk["label"]), "film_t": round(len(film_frames) / FPS, 2)}
            )
            film_frames.extend([chapter] * round(CARD_HOLD_S * FPS))
            fade_from = chapter
        tmap.append([round(len(film_frames) / FPS, 2), round(start, 3)])
        n_out = max(1, round(dwell * FPS))
        for j in range(n_out):
            # Midpoint sampling: with j/n_out, the step across a segment
            # boundary was up to double the step inside it, a 2-frame
            # lurch at every stitch pair switch mid-glide.
            t = start + (end - start) * ((j + 0.5) / n_out)
            src_key, src_img = provider.at(t, i)
            base, css_scale = _resize_cached(src_key, src_img)
            if cam is not None:
                z = cam.zoom(t)
                pan = cam.pan(t)
                vw, vh = base.width / z, base.height / z
                pcx = pan[0] * css_scale if pan else base.width / 2
                pcy = pan[1] * css_scale if pan else base.height / 2
                left = min(max(pcx - vw / 2, 0), base.width - vw)
                top = min(max(pcy - vh / 2, 0), base.height - vh)
                frame = base.crop(
                    (round(left), round(top), round(left + vw), round(top + vh))
                ).resize(base.size)
                # CSS px -> frame px under the camera window.
                fmap = lambda X, Y: (  # noqa: E731
                    (X * css_scale - left) * base.width / vw,
                    (Y * css_scale - top) * base.height / vh,
                )
            else:
                frame = base.copy()
                fmap = lambda X, Y: (X * css_scale, Y * css_scale)  # noqa: E731
            draw = ImageDraw.Draw(frame, "RGBA")

            pos = cursor.at(t)
            for c in clicks:
                dt = t - c["at"]
                if 0 <= dt <= CLICK_RING_S:
                    if not _ring_valid(c["at"], t):
                        continue
                    f = dt / CLICK_RING_S
                    r = 10 + 34 * f
                    cx, cy = fmap(c["x"], c["y"])
                    draw.ellipse(
                        (cx - r, cy - r, cx + r, cy + r),
                        outline=(37, 99, 235, round(230 * (1 - f))),
                        width=3,
                    )
                # Action callout: the clicked control's own label, held a
                # beat longer than the ring. Diegetic text only — the chip
                # quotes the UI, it never explains it.
                # A clicked element's text can span lines (workspace
                # switchers, cards); Pillow refuses to measure multiline
                # text, so the chip shows the lines joined.
                label = " · ".join(
                    s.strip() for s in (c.get("txt") or "").splitlines() if s.strip()
                )
                if label and 0 <= dt <= CALLOUT_S and _ring_valid(c["at"], t):
                    a = 1.0 if dt < CALLOUT_S - 0.3 else max((CALLOUT_S - dt) / 0.3, 0)
                    cx, cy = fmap(c["x"], c["y"])
                    text = label[:32]
                    tw = draw.textlength(text, font=font_small)
                    bx = min(max(cx + 20, 8), frame.width - tw - 26)
                    by = min(max(cy - 38, 8), frame.height - 36)
                    draw.rounded_rectangle(
                        (bx, by, bx + tw + 18, by + 27), radius=7,
                        fill=(17, 17, 17, round(216 * a)),
                    )
                    draw.text((bx + 9, by + 5), text, font=font_small,
                              fill=(255, 255, 255, round(255 * a)))
            if pos:
                cx, cy = fmap(pos[0], pos[1])
                if settings["cursor"] == "arrow":
                    _paste_cursor(frame, draw, cx, cy)
                else:
                    draw.ellipse((cx - 9, cy - 9, cx + 9, cy + 9), fill=(255, 255, 255, 230))
                    draw.ellipse((cx - 7, cy - 7, cx + 7, cy + 7), fill=(17, 17, 17, 235))

            # Evidence strip: black bar; red truth when evidence is fresh.
            # The clock is film time, the same clock the player scrubber
            # and the chapters show. presentation style drops the strip:
            # it is QA furniture, and the record underneath is identical.
            strip_h = STRIP_H if settings.get("strip", True) else 0
            full = Image.new("RGB", (frame.width, frame.height + strip_h), (17, 17, 17))
            full.paste(frame, (0, 0))
            if strip_h:
                strip = Image.new("RGB", (frame.width, STRIP_H), (17, 17, 17))
                sd = ImageDraw.Draw(strip)
                film_t = len(film_frames) / FPS
                sd.text((16, 8), f"{int(film_t // 60):02d}:{int(film_t % 60):02d}", font=font_small, fill=(163, 163, 163))
                sd.text((16, 28), _url_at(t)[:70], font=font_small, fill=(115, 115, 115))
                fresh = [s for s in strip_events if -0.2 <= t - s["at"] <= 3.0]
                if fresh:
                    sd.text((250, 16), fresh[-1]["line"][:80], font=font, fill=(248, 113, 113))
                full.paste(strip, (0, frame.height))
            if fade_from is not None:
                film_frames.extend(_fade(fade_from, full))
                fade_from = None
            film_frames.append(full)
            content_shown = True

            if not poster_done and first_click_at and t >= first_click_at:
                full.save(poster_path, "JPEG", quality=85)
                poster_done = True
    if not poster_done:
        film_frames[len(film_frames) // 2].save(poster_path, "JPEG", quality=85)

    # End card: the film closes on the same card it opened with instead of
    # stopping mid-scene.
    if settings["intro"] and (man.get("title") or man.get("url")) and film_frames:
        film_frames.extend(_fade(film_frames[-1], intro))
        film_frames.extend([intro] * round(1.0 * FPS))

    timeline = {
        "fps": FPS,
        "duration_s": round(len(film_frames) / FPS, 2),
        "started_at": t0,
        "chapters": chapters_out,
        "map": tmap,
    }
    (out / "timeline.json").write_text(json.dumps(timeline))

    vtt = _write_vtt(out, timeline, clicks, events)
    summary = _write_summary(out, man, timeline, clicks, strip_events)

    artifacts = {"poster": str(poster_path), "timeline": str(out / "timeline.json"),
                 "vtt": str(vtt), "summary": str(summary)}

    enc = _ffmpeg()
    if enc:
        ff, raw_ok = enc
        webm = out / "film.webm"
        fw, fh = film_frames[0].size
        if raw_ok:
            head = ["-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{fw}x{fh}"]
        else:
            head = ["-f", "image2pipe", "-vcodec", "mjpeg"]
        proc = subprocess.Popen(
            [
                ff, "-y", *head,
                "-framerate", str(FPS), "-i", "pipe:0",
                "-c:v", "libvpx", "-b:v", "2600k", "-crf", "21",
                "-pix_fmt", "yuv420p", "-deadline", "good", "-cpu-used", "5",
                "-threads", str(os.cpu_count() or 4), "-slices", "4",
                str(webm),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        assert proc.stdin is not None
        for fr_img in film_frames:
            if raw_ok:
                if fr_img.mode != "RGB":
                    fr_img = fr_img.convert("RGB")
                proc.stdin.write(fr_img.tobytes())
            else:
                fr_img.save(proc.stdin, "JPEG", quality=82)
        proc.stdin.close()
        proc.wait(timeout=300)
        if not (webm.exists() and webm.stat().st_size > 0):
            raise RuntimeError(
                f"film encode produced nothing (encoder {ff}); the take is "
                "rendered but unencoded — rerun after checking ffmpeg"
            )
        artifacts["webm"] = str(webm)

    # The GIF is a preview, not the record: cap it at 60 s of film. Encoding
    # a 10-minute session's every frame ran Pillow for over an hour.
    gif_frames = [
        f.resize((GIF_WIDTH, round(f.height * GIF_WIDTH / f.width))).quantize(colors=128)
        for f in film_frames[: 60 * FPS : GIF_EVERY]
    ]
    gif = out / "film.gif"
    gif_frames[0].save(
        gif, save_all=True, append_images=gif_frames[1:],
        duration=round(1000 * GIF_EVERY / FPS), loop=0, optimize=True,
    )
    artifacts["gif"] = str(gif)

    # The same film as an animated WebP, wider. A chat panel is about
    # 700 CSS px, which is 1400 device px on the screens people read
    # this on, so an 880 px GIF is upscaled 1.6x and the text softens.
    # Measured on shell-port: WebP at 1280 px is 2.18 MB against the
    # GIF's 1.90 MB, so 1.45x the width costs 14%. The same width as a
    # GIF costs 2.75x, which is why this is not just a wider GIF.
    #
    # The GIF stays. GitHub's image proxy is known to serve it, and a
    # pull request comment is not the place to find out about WebP.
    try:
        webp_frames = [
            f.resize((WEBP_WIDTH, round(f.height * WEBP_WIDTH / f.width)),
                     Image.LANCZOS)
            for f in film_frames[: 60 * FPS : GIF_EVERY]
        ]
        webp = out / "film.webp"
        webp_frames[0].save(
            webp, format="WEBP", save_all=True, append_images=webp_frames[1:],
            duration=round(1000 * GIF_EVERY / FPS), loop=0, quality=70, method=4,
        )
        artifacts["webp"] = str(webp)
    except (OSError, ValueError) as e:
        # An encoder without animated WebP is not a reason to lose a film.
        print(f"[film] no webp ({e}); the gif carries it", flush=True)

    html = _report_html(man, artifacts, strip_events, clicks)
    report = out / "report.html"
    report.write_text(html)
    artifacts["report"] = str(report)

    print(
        f"[film] {len(film_frames)} film frames from {len(frames)} stills "
        f"in {time.time() - started:.1f}s",
        flush=True,
    )
    return artifacts


def _vtt_time(t: float) -> str:
    t = max(t, 0)
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{t % 60:06.3f}"


def _film_time(tmap: list[list[float]], real_at: float, duration: float) -> float:
    """Real timestamp -> film time through the render map (same walk the
    dashboard player does for evidence seeks)."""
    film_t = tmap[0][0] if tmap else 0.0
    for i, (f, r) in enumerate(tmap):
        if r <= real_at:
            next_f = tmap[i + 1][0] if i + 1 < len(tmap) else duration
            film_t = min(f + (real_at - r), next_f)
        else:
            break
    return film_t


def _write_vtt(out: Path, timeline: dict, clicks: list[dict], events: list[dict]) -> Path:
    """Subtitles from the input log: chapters and the actions the driver
    took, quoted from the UI. Toggleable in any player; never burned in."""
    dur = timeline["duration_s"]
    tmap = timeline["map"]
    cues: list[tuple[float, float, str]] = []
    for i, ch in enumerate(timeline["chapters"]):
        end = timeline["chapters"][i + 1]["film_t"] if i + 1 < len(timeline["chapters"]) else ch["film_t"] + 3.0
        cues.append((ch["film_t"], min(ch["film_t"] + 3.0, end), ch["label"]))
    for c in clicks:
        label = (c.get("txt") or c.get("el") or "").strip()
        if not label:
            continue
        ft = _film_time(tmap, c["at"], dur)
        cues.append((ft, min(ft + 1.8, dur), f"Click: {label[:48]}"))
    for e in events:
        if e.get("kind") == "navigated" and e.get("url"):
            ft = _film_time(tmap, e["at"], dur)
            path = "/" + e["url"].split("//", 1)[-1].split("/", 1)[-1] if "/" in e["url"].split("//", 1)[-1] else "/"
            cues.append((ft, min(ft + 2.0, dur), f"Open {path[:48]}"))
    cues.sort(key=lambda c: c[0])
    lines = ["WEBVTT", ""]
    for i, (a, b, text) in enumerate(cues, 1):
        if b <= a:
            b = a + 0.5
        lines += [str(i), f"{_vtt_time(a)} --> {_vtt_time(b)}", text, ""]
    p = out / "film.vtt"
    p.write_text("\n".join(lines))
    return p


def _write_summary(out: Path, man: dict, timeline: dict, clicks: list[dict],
                   strip_events: list[dict]) -> Path:
    """SUMMARY.md: the session in plain text, for the agent that recorded
    it (and any other agent that finds the directory)."""
    t0 = man["started_at"]
    dur = man["ended_at"] - t0
    lines = [
        f"# {man.get('title') or man['url']}",
        "",
        f"- url: {man['url']}",
        f"- recorded: {time.strftime('%Y-%m-%d %H:%M', time.localtime(t0))}",
        f"- session: {dur:.0f} s real, {timeline['duration_s']:.0f} s film",
        f"- clicks: {len(clicks)}",
    ]
    if man.get("notes"):
        lines += ["", man["notes"]]
    if timeline["chapters"]:
        lines += ["", "## Chapters", ""]
        for ch in timeline["chapters"]:
            ft = ch["film_t"]
            lines.append(f"- {int(ft // 60):02d}:{int(ft % 60):02d} {ch['label']}")

    # Steps: the session in plain language, one line per action, with the
    # durable anchor so the next agent can find the element in code.
    # Film time, the same clock the chapters, the player, and the burned-in
    # strip use. A reader who sees 00:35 must find it at 00:35.
    tmap = timeline.get("map") or []

    def _rel(at: float) -> str:
        film_t = max(at - t0, 0)
        for i, (f, r) in enumerate(tmap):
            if r <= at:
                nxt = tmap[i + 1][0] if i + 1 < len(tmap) else timeline["duration_s"]
                film_t = min(f + (at - r), nxt)
            else:
                break
        return f"{int(film_t // 60):02d}:{int(film_t % 60):02d}"

    steps = []
    for e in man["events"]:
        if e.get("kind") == "navigated" and e.get("url"):
            tail = e["url"].split("//", 1)[-1]
            path = "/" + tail.split("/", 1)[-1] if "/" in tail else "/"
            steps.append(f"- {_rel(e['at'])} Open {path[:70]}")
        elif e.get("kind") == "input" and e.get("k") == "c":
            a = e.get("a") or {}
            label = e.get("txt") or a.get("name") or e.get("el") or "element"
            anchor = f" [{a['path']}]" if a.get("path") else ""
            steps.append(f"- {_rel(e['at'])} Click \"{label[:48]}\"{anchor}")
    if steps:
        lines += ["", "## Steps", ""] + steps[:40]
        if len(steps) > 40:
            lines.append(f"- and {len(steps) - 40} more in session.jsonl")

    frames_idx = man.get("frames", [])

    def _nearest_frame(at: float) -> str:
        best = min(frames_idx, key=lambda f: abs(f["at"] - at), default=None)
        return f"frames/{best['file']}" if best else ""

    # Reviewer focus: checks derived from the record, never invented.
    focus: list[str] = []
    untrusted = [e for e in man["events"]
                 if e.get("kind") == "input" and e.get("k") == "c" and not e.get("tr")]
    for e in untrusted[:3]:
        label = e.get("txt") or e.get("el") or "element"
        focus.append(f"- {_rel(e['at'])} A script-dispatched click on \"{label[:40]}\". "
                     "Confirm the driver's account of this step.")
    bodies = [e for e in man["events"] if e.get("kind") == "response_body"]
    for e in bodies[:4]:
        if e.get("status", 0) >= 400:
            focus.append(f"- {_rel(e['at'])} HTTP {e['status']} on {e['url'][:60]}. "
                         f"Payload: {e.get('file', '')}")
    err_kinds: dict[str, int] = {}
    for e in man["events"]:
        if e.get("kind") in ("pageerror", "console"):
            err_kinds[e["kind"]] = err_kinds.get(e["kind"], 0) + 1
    for k, n in err_kinds.items():
        focus.append(f"- {n} {k} event(s) in the record. Read them in session.jsonl.")
    if focus:
        lines += ["", "## Reviewer focus", ""] + focus

    lines += ["", "## Evidence", ""]
    if strip_events:
        for s in strip_events[:8]:
            nf = _nearest_frame(s["at"])
            lines.append(f"- {_rel(s['at'])} {s['line'][:100]}" + (f" ({nf})" if nf else ""))
        if len(strip_events) > 8:
            lines.append(f"- and {len(strip_events) - 8} more in session.jsonl")
    else:
        lines.append("- no console or network errors recorded")
    lines += [
        "",
        "## Artifacts",
        "",
        "- film.webm, film.gif, film.webp (1280px, for chats), poster.jpg,",
        "  film.vtt (action subtitles)",
        "- session.jsonl (unified timeline: inputs with anchors, console,",
        "  network, navigations, frames by path)",
        "- report.html (self-contained), manifest.json (full record)",
        f"- publish: qa push {out}",
        "",
    ]
    p = out / "SUMMARY.md"
    p.write_text("\n".join(lines))
    return p


def _b64(path: str) -> str:
    import base64

    return base64.b64encode(Path(path).read_bytes()).decode()


def _report_html(
    man: dict, artifacts: dict[str, str], strip_events: list[dict], clicks: list[dict]
) -> str:
    t0 = man["started_at"]
    dur = man["ended_at"] - t0

    def ts(at: float) -> str:
        rel = max(0.0, at - t0)
        return f"{int(rel // 60):02d}:{int(rel % 60):02d}"

    video_html = ""
    if "webm" in artifacts:
        video_html = (
            f'<video controls muted playsinline poster="data:image/jpeg;base64,{_b64(artifacts["poster"])}" '
            f'src="data:video/webm;base64,{_b64(artifacts["webm"])}"></video>'
        )
    else:
        video_html = f'<img src="data:image/gif;base64,{_b64(artifacts["gif"])}" alt="session film">'

    ev_rows = "\n".join(
        f'<div class="row"><span class="t">{ts(s["at"])}</span><span class="bad">{_esc(s["line"])}</span></div>'
        for s in strip_events
    ) or '<div class="row"><span class="ok">No console or network errors were recorded.</span></div>'

    click_rows = "\n".join(
        f'<div class="row"><span class="t">{ts(c["at"])}</span>'
        f'<span>click on <code>{_esc(c.get("el", "?"))}</code>'
        + (f' “{_esc(c["txt"])}”' if c.get("txt") else "")
        + (' <span class="unt">untrusted</span>' if not c.get("tr") else "")
        + "</span></div>"
        for c in clicks
    ) or '<div class="row">No clicks were recorded.</div>'

    return f"""<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Session film — {_esc(man["url"])}</title>
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ background: #fff; color: #262626; font: 15px/1.5 ui-sans-serif, system-ui, sans-serif; }}
  .col {{ max-width: 860px; margin: 0 auto; padding: 40px 16px 80px; }}
  h1 {{ font: 400 22px/30px ui-serif, Georgia, serif; padding-bottom: 4px; }}
  .meta {{ color: #737373; font-size: 13px; padding-bottom: 20px; }}
  video, img {{ width: 100%; border: 1px solid #e5e5e5; border-radius: 8px; }}
  h2 {{ font: 400 17px/26px ui-serif, Georgia, serif; padding: 28px 0 6px; }}
  .row {{ display: flex; gap: 14px; padding: 5px 0; border-bottom: 1px dotted #e5e5e5; font-size: 14px; }}
  .t {{ color: #a3a3a3; font-family: ui-monospace, Menlo, monospace; font-size: 12px; padding-top: 2px; min-width: 44px; }}
  .bad {{ color: #b91c1c; font-family: ui-monospace, Menlo, monospace; font-size: 13px; }}
  .ok {{ color: #737373; }}
  .unt {{ color: #b45309; font-size: 12px; }}
  code {{ font-family: ui-monospace, Menlo, monospace; font-size: 13px; background: #fafafa; padding: 1px 4px; border-radius: 4px; }}
  .foot {{ color: #a3a3a3; font-size: 12px; padding-top: 32px; }}
</style>
<div class="col">
  <h1>Session film</h1>
  <p class="meta">{_esc(man["url"])} · {dur:.0f}s · {len(man["frames"])} frames · {len(clicks)} clicks</p>
  {video_html}
  <h2>Console and network events</h2>
  {ev_rows}
  <h2>Clicks received by the page</h2>
  {click_rows}
  <p class="foot">The questline harness recorded this session through its own
  CDP tap. The driver cannot edit this record.</p>
</div>
"""


def _esc(s: str) -> str:
    return (
        str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


if __name__ == "__main__":
    import sys

    print(json.dumps(render(sys.argv[1]), indent=2))
