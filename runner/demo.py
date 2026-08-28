"""Motion-video renderer: demo.mp4 from a recording plus a shot script.

The director (runner/director.py) writes script.json: beats with source
time ranges, camera regions, overlay lines, pacing, transitions. This
renderer executes it: region camera with eased glides, typed-on lower
thirds with a legibility scrim, settle-while-reading (the source freezes
while text types), dissolve/dip/push transitions, paper cards. The QA
film (film.py) stays the evidence register; this is the marketing one.

  .venv/bin/python -m runner.demo data/watch/<session>            # render
  .venv/bin/python -m runner.demo data/watch/<session> --review   # + one critique pass
"""

from __future__ import annotations

import json
import subprocess
import time
from bisect import bisect_right
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

from runner.film import (
    SourceProvider,
    _CursorTrack,
    _asset,
    _fade,
    _font,
    _heal_tiling,
    _thumb,
    _thumbs_differ,
)

FPS = 24
CANVAS = (1920, 1080)
CONTENT_SCALE = 0.86
CORNER_R = 18
RIPPLE_S = 0.6

# Grammar defaults (docs/MOTION.md): 3 zoom stops, slow eases, readable holds.
ZOOM_STOPS = (1.0, 1.5, 2.0)
ZOOM_IN_S = 0.95
ZOOM_OUT_S = 1.25
TYPE_CHARS_S = 20.0  # typed-on speed (50 ms/char)
TYPE_DELAY_S = 0.4  # text starts after the shot lands
MIN_BEAT_S = 1.2
BREATH_S = 0.9  # stillness at rest before every cut
CARD_S = 2.2  # outro card
FADE_N = 8  # cross-dissolve ~0.35 s

INK = (26, 26, 26)
PAPER = (251, 250, 246)


def readable_hold(words: int) -> float:
    """Screen seconds a line needs: 0.9 + 0.32 x words, clamped [1.5, 4.5]."""
    return min(max(0.9 + 0.32 * words, 1.5), 4.5)


def _bezier(p1x: float, p1y: float, p2x: float, p2y: float):
    """CSS cubic-bezier easing: returns f(x) for x in [0,1]."""

    def bez(t: float, a: float, b: float) -> float:
        return 3 * a * t * (1 - t) ** 2 + 3 * b * t * t * (1 - t) + t**3

    def f(x: float) -> float:
        lo, hi = 0.0, 1.0
        for _ in range(18):
            mid = (lo + hi) / 2
            if bez(mid, p1x, p2x) < x:
                lo = mid
            else:
                hi = mid
        return bez((lo + hi) / 2, p1y, p2y)

    return f


EASE_ZOOM_IN = _bezier(0.30, 0.0, 0.15, 1.0)
EASE_ZOOM_OUT = _bezier(0.35, 0.0, 0.25, 1.0)


def _ffmpeg() -> str | None:
    p = Path(__file__).resolve().parent.parent / "tools" / "node_modules" / "ffmpeg-static" / "ffmpeg"
    return str(p) if p.exists() else None


def _backdrop() -> Image.Image:
    top, bottom = (247, 245, 240), (228, 224, 214)
    img = Image.new("RGB", CANVAS)
    px = img.load()
    w, h = CANVAS
    for y in range(h):
        t = y / h
        row = tuple(round(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        for x in range(w):
            px[x, y] = row
    return img


def _rounded_shadow(size: tuple[int, int]) -> Image.Image:
    pad = 60
    base = Image.new("L", (size[0] + pad * 2, size[1] + pad * 2), 0)
    d = ImageDraw.Draw(base)
    d.rounded_rectangle((pad, pad + 10, pad + size[0], pad + size[1] + 10), CORNER_R, fill=90)
    return base.filter(ImageFilter.GaussianBlur(22))


def _corner_mask(size: tuple[int, int]) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, *size), CORNER_R, fill=255)
    return m


def _ease(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return t * t * (3 - 2 * t)


def _card(main: str, meta_lines: list[str], mark: bool) -> Image.Image:
    img = _backdrop().copy()
    d = ImageDraw.Draw(img)
    f_main = _font(52)
    f_meta = _font(22)
    y = CANVAS[1] // 2 - 46
    if mark:
        eye = _asset("brand-eye-ink.png", 84) or _asset("brand-eye.png", 84)
        if eye:
            img.paste(eye, (CANVAS[0] // 2 - 42, y - 150), eye)
    d.text((CANVAS[0] // 2, y), main[:60], font=f_main, fill=INK, anchor="mm")
    y += 64
    for line in meta_lines:
        d.text((CANVAS[0] // 2, y), line[:80], font=f_meta, fill=(120, 116, 108), anchor="mm")
        y += 34
    return img


class _CameraState:
    """Fractional window (cx, cy, scale) over the source. Three zoom stops
    only; zoom-in and zoom-out use their own duration and bezier."""

    def __init__(self) -> None:
        self.cx, self.cy, self.scale = 0.5, 0.5, 1.0
        self._from = (0.5, 0.5, 1.0)
        self._target = (0.5, 0.5, 1.0)
        self._glide_left = 0
        self._glide_total = 1
        self._ease = EASE_ZOOM_IN

    @staticmethod
    def target_for(region: list[float], zoom: float) -> tuple[float, float, float]:
        zoom = min(ZOOM_STOPS, key=lambda z: abs(z - max(zoom, 1.0)))
        scale = 1.0 / zoom
        rx, ry, rw, rh = region
        # The window must contain the region with padding; widen if needed.
        scale = max(scale, min(rw * 1.30, 1.0), min(rh * 1.30, 1.0))
        cx = min(max(rx + rw / 2, scale / 2), 1 - scale / 2)
        cy = min(max(ry + rh / 2, scale / 2), 1 - scale / 2)
        return cx, cy, scale

    def set_target(self, region: list[float], zoom: float, jump: bool) -> None:
        self._target = self.target_for(region, zoom)
        if jump:
            self.cx, self.cy, self.scale = self._target
            self._glide_left = 0
            return
        zoom_in = self._target[2] < self.scale - 1e-6
        dur = ZOOM_IN_S if zoom_in else ZOOM_OUT_S
        self._ease = EASE_ZOOM_IN if zoom_in else EASE_ZOOM_OUT
        self._from = (self.cx, self.cy, self.scale)
        self._glide_left = round(dur * FPS)
        self._glide_total = max(self._glide_left, 1)

    def step(self) -> tuple[float, float, float]:
        if self._glide_left > 0:
            f = self._ease(1 - self._glide_left / self._glide_total)
            self.cx = self._from[0] + (self._target[0] - self._from[0]) * f
            self.cy = self._from[1] + (self._target[1] - self._from[1]) * f
            self.scale = self._from[2] + (self._target[2] - self._from[2]) * f
            self._glide_left -= 1
        else:
            self.cx, self.cy, self.scale = self._target
        return self.cx, self.cy, self.scale


def _draw_overlay(
    frame: Image.Image, text: str, visible_chars: int, caret: bool, blink_on: bool
) -> None:
    """Lower-third paper chip: paper at 96%, ink text, hairline border. Sized
    to the full line so the chip never grows while text types on."""
    if visible_chars <= 0 or not text:
        return
    shown = text[:visible_chars]
    font = _font(30)
    d = ImageDraw.Draw(frame, "RGBA")
    bbox = d.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = 20, 14
    x, y = 32, frame.height - th - 2 * pad_y - 32
    d.rounded_rectangle(
        (x, y, x + tw + 2 * pad_x + (10 if caret else 0), y + th + 2 * pad_y),
        10, fill=(*PAPER, 245), outline=(26, 26, 26, 31), width=1,
    )
    d.text((x + pad_x, y + pad_y - bbox[1]), shown, font=font, fill=(*INK, 255))
    if caret and blink_on:
        cw = d.textlength(shown, font=font)
        d.rectangle(
            (x + pad_x + cw + 3, y + pad_y, x + pad_x + cw + 5, y + pad_y + th),
            fill=(*INK, 235),
        )


def _select_stills(out: Path, man: dict) -> list[dict]:
    """Same selection discipline as the film: drop paint gaps, dedup decodes."""
    frames = man["frames"]
    loaded = []
    for fr in frames:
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
    prev_thumb, prev_file = None, None
    for i, (fr, thumb, std) in enumerate(loaded):
        nxt = loaded[i + 1][1] if i + 1 < len(loaded) else None
        transient = nxt is not None and _thumbs_differ(thumb, nxt)
        if std < 3 or (std < 6 and transient):
            continue
        if prev_thumb is not None and not _thumbs_differ(prev_thumb, thumb):
            kept.append({**fr, "file": prev_file})
            continue
        prev_thumb, prev_file = thumb, fr["file"]
        kept.append(fr)
    return kept or frames


def render_demo(out_dir: str | Path) -> dict[str, str]:
    out = Path(out_dir)
    man = json.loads((out / "manifest.json").read_text())
    t0 = man["started_at"]
    ff = _ffmpeg()
    if not ff:
        raise RuntimeError("tools/ ffmpeg-static missing (npm i in tools/)")

    script_path = out / "script.json"
    if not script_path.exists():
        from runner import director

        director.direct(out)
    script = json.loads(script_path.read_text())

    started = time.time()
    events = man["events"]
    cursor = _CursorTrack(events)
    clicks = [e for e in events if e.get("kind") == "input" and e.get("k") == "c" and "x" in e]
    stills = _select_stills(out, man)
    still_ts = [s["at"] for s in stills]

    provider = SourceProvider(out, man, stills)

    def still_at(t_abs: float) -> Image.Image:
        return provider.at(t_abs)[1]

    first = still_at(t0)
    frame_h = round(CANVAS[1] * CONTENT_SCALE)
    frame_w = round(frame_h * first.width / first.height)
    if frame_w > CANVAS[0] - 120:
        frame_w = CANVAS[0] - 120
        frame_h = round(frame_w * first.height / first.width)
    fx, fy = (CANVAS[0] - frame_w) // 2, (CANVAS[1] - frame_h) // 2 - 8
    shadow = _rounded_shadow((frame_w, frame_h))
    mask = _corner_mask((frame_w, frame_h))
    cursor_png = _asset("cursor.png", 40)
    backdrop = _backdrop()
    cam = _CameraState()

    film: list[Image.Image] = []

    def compose(t_abs: float, line: str, chars: int, caret: bool, blink: bool = True) -> Image.Image:
        src = still_at(t_abs)
        cx, cy, scale = cam.step()
        vw, vh = src.width * scale, src.height * scale
        left = min(max(cx * src.width - vw / 2, 0), src.width - vw)
        top = min(max(cy * src.height - vh / 2, 0), src.height - vh)
        content = src.crop(
            (round(left), round(top), round(left + vw), round(top + vh))
        ).resize((frame_w, frame_h))
        cd = ImageDraw.Draw(content, "RGBA")

        def to_frame(X: float, Y: float) -> tuple[float, float]:
            return ((X * 2 - left) * frame_w / vw, (Y * 2 - top) * frame_h / vh)

        for c in clicks:
            dt = t_abs - c["at"]
            if 0 <= dt <= RIPPLE_S:
                f = dt / RIPPLE_S
                px, py = to_frame(c["x"], c["y"])
                r = (12 + 46 * f) * (frame_w / vw) * 2.0
                cd.ellipse(
                    (px - r, py - r, px + r, py + r),
                    outline=(26, 26, 26, round(190 * (1 - f))), width=3,
                )
        pos = cursor.at(t_abs)
        if pos:
            px, py = to_frame(pos[0], pos[1])
            cd.ellipse((px - 30, py - 30, px + 30, py + 30), fill=(255, 255, 255, 46))
            if cursor_png:
                content.paste(
                    cursor_png,
                    (round(px - cursor_png.width * 0.208), round(py - cursor_png.height * 0.125)),
                    cursor_png,
                )
        _draw_overlay(content, line, chars, caret, blink)
        canvas = backdrop.copy()
        canvas.paste((0, 0, 0), (fx - 60, fy - 60), shadow)
        canvas.paste(content, (fx, fy), mask)
        return canvas

    def transition(kind: str, into_frame: Image.Image) -> None:
        # Two transitions only: hard cut (default between UI shots) and
        # cross-dissolve (register changes and time skips). Anything else
        # the script asks for degrades to a dissolve.
        if not film or kind == "cut":
            return
        film.extend(_fade(film[-1], into_frame, FADE_N))

    # Cold open: no intro card. The value line types over the opening shot.
    beats = list(script.get("beats", []))
    intro_line = (script.get("intro_line") or "").strip()
    if beats and intro_line and not (beats[0].get("line") or "").strip():
        beats[0]["line"] = intro_line
        beats[0]["text_style"] = "typed"

    for beat in beats:
        span_a = t0 + float(beat["t_start"])
        span_b = t0 + max(float(beat["t_end"]), float(beat["t_start"]) + 0.4)
        speed = min(max(float(beat.get("speed", 1.0)), 0.5), 2.0)
        line = (beat.get("line") or "").strip()
        style = beat.get("text_style", "none")
        camv = beat.get("camera", {})
        kind = beat.get("transition_in", "cut")
        cam.set_target(
            camv.get("region", [0, 0, 1, 1]), float(camv.get("zoom", 1.0)),
            jump=kind == "cut" and not film,
        )

        # Settle: the source freezes at the beat start while the camera glides
        # and the line types on; motion resumes once the line is readable.
        if line:
            words = max(len(line.split()), 1)
            type_s = TYPE_DELAY_S + (len(line) / TYPE_CHARS_S if style == "typed" else 0.35)
            settle_s = max(readable_hold(words), type_s + 0.4)
        else:
            settle_s = ZOOM_IN_S
        motion_s = max((span_b - span_a) / speed, 0.2)
        total_s = max(settle_s + motion_s, MIN_BEAT_S)

        first_done = False

        def emit(fr: Image.Image) -> None:
            nonlocal first_done
            if not first_done:
                transition(kind, fr)
                first_done = True
            film.append(fr)

        for j in range(round(settle_s * FPS)):
            ts = j / FPS
            if style == "typed":
                chars = min(len(line), max(0, int((ts - TYPE_DELAY_S) * TYPE_CHARS_S)))
            else:
                chars = len(line) if ts >= TYPE_DELAY_S else 0
            caret = style == "typed" and ts >= TYPE_DELAY_S and (
                chars < len(line) or ts < type_s + 0.4
            )
            blink = (j % FPS) < FPS // 2  # 500 ms on, 500 ms off
            emit(compose(span_a, line, chars if line else 0, caret, blink))
        n_motion = max(1, round((total_s - settle_s) * FPS))
        for j in range(n_motion):
            t_abs = span_a + (span_b - span_a) * (j / n_motion)
            emit(compose(t_abs, line, len(line) if line else 0, False))
        # Breath: stillness at rest before the next cut.
        rest = compose(span_b, line, len(line) if line else 0, False)
        film.extend([rest] * round(BREATH_S * FPS))

    outro_main = script.get("outro_line") or man.get("url", "")
    outro = _card(outro_main, [man.get("url", "")], mark=True)
    film.extend(_fade(film[-1], outro, FADE_N))
    film.extend([outro] * round(CARD_S * FPS))

    mp4 = out / "demo.mp4"
    proc = subprocess.Popen(
        [ff, "-y", "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(FPS),
         "-i", "pipe:0", "-c:v", "libx264", "-preset", "medium", "-crf", "19",
         "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    assert proc.stdin is not None
    for fr_img in film:
        fr_img.save(proc.stdin, "JPEG", quality=88)
    proc.stdin.close()
    proc.wait(timeout=900)
    if not mp4.exists() or mp4.stat().st_size == 0:
        raise RuntimeError("mp4 encode failed")
    print(
        f"[demo] {len(film)} frames ({len(film) / FPS:.1f}s) in {time.time() - started:.1f}s "
        f"-> {mp4} ({mp4.stat().st_size // 1024} KB)",
        flush=True,
    )
    return {"demo": str(mp4)}


def render_with_review(out_dir: str | Path) -> dict[str, str]:
    """Render, contact-sheet, one director critique, re-render if revised."""
    from runner import director, review

    out = Path(out_dir)
    result = render_demo(out)
    review.contact_sheet(out / "demo.mp4", out / "contact-demo.jpg")
    if director.critique(out):
        result = render_demo(out)
        review.contact_sheet(out / "demo.mp4", out / "contact-demo.jpg")
    return result


if __name__ == "__main__":
    import sys

    if "--review" in sys.argv:
        print(json.dumps(render_with_review(sys.argv[1]), indent=2))
    else:
        print(json.dumps(render_demo(sys.argv[1]), indent=2))
