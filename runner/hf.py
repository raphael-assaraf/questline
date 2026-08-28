"""Compile a director script into a HyperFrames composition and render it.

HyperFrames (HeyGen, Apache-2.0) seeks a paused GSAP timeline in headless
Chrome frame by frame: deterministic MP4 from HTML. This compiler is the
dumb serializer: script.json beats become clips, camera regions become
transform-origin + scale tweens, scrolls become translateY tweens over the
full-page capture, the cursor track becomes a keyframe chain, clicks
become ripple tweens, lines become typed paper chips. GSAP is vendored;
ffmpeg/ffprobe come from tools/bin.

  .venv/bin/python -m runner.hf data/watch/<session>   # writes hf/, renders demo-hf.mp4
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image

from runner.film import SourceProvider
from runner.demo import readable_hold, TYPE_DELAY_S, TYPE_CHARS_S, ZOOM_STOPS

ROOT = Path(__file__).resolve().parent.parent
FPS = 30
W, H = 1920, 1080
FRAME_H = round(H * 0.86)
DISSOLVE_S = 0.35
BREATH_S = 0.9
CARD_S = 2.2
ZOOM_IN_S = 0.95
ZOOM_OUT_S = 1.25

CSS = """
* { margin: 0; padding: 0; box-sizing: border-box; }
html, body { width: 1920px; height: 1080px; overflow: hidden; }
body { font-family: -apple-system, "Helvetica Neue", Arial, sans-serif;
       background: linear-gradient(180deg, #f7f5f0 0%, #e4e0d6 100%); }
.clip { position: absolute; inset: 0; opacity: 0; }
.viewport { position: absolute; left: FRAME_X px; top: FRAME_Y px;
  width: FRAME_W px; height: FRAME_H px; border-radius: 18px; overflow: hidden;
  box-shadow: 0 30px 80px rgba(0,0,0,0.22); background: #fff; }
.cam { position: absolute; inset: 0; will-change: transform; }
.cam img { width: FRAME_W px; display: block; }
.cursor { position: absolute; width: 40px; height: 40px; will-change: transform;
  z-index: 40; }
.ripple { position: absolute; width: 90px; height: 90px; border: 3px solid #1a1a1a;
  border-radius: 50%; opacity: 0; margin: -45px 0 0 -45px; z-index: 30; }
.chip { position: absolute; left: 32px; bottom: 32px; background: rgba(251,250,246,0.96);
  border: 1px solid rgba(26,26,26,0.12); border-radius: 10px; padding: 14px 20px;
  font-size: 30px; color: #1a1a1a; z-index: 50; white-space: nowrap; }
.chip span { opacity: 0; }
.chip .caret { display: inline-block; width: 2px; height: 1em; background: #1a1a1a;
  vertical-align: -0.12em; margin-left: 3px; }
.card { position: absolute; inset: 0; display: flex; flex-direction: column;
  align-items: center; justify-content: center; gap: 22px;
  background: linear-gradient(180deg, #f7f5f0 0%, #e4e0d6 100%); }
.card img { width: 84px; }
.card .main { font-size: 52px; color: #1a1a1a; }
.card .meta { font-size: 22px; color: #787468; }
"""


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def compile_hf(session_dir: str | Path) -> Path:
    d = Path(session_dir)
    man = json.loads((d / "manifest.json").read_text())
    script = json.loads((d / "script.json").read_text())
    t0 = man["started_at"]
    events = man["events"]

    hf = d / "hf"
    assets = hf / "assets"
    if hf.exists():
        shutil.rmtree(hf)
    assets.mkdir(parents=True)
    shutil.copy(ROOT / "runner" / "assets" / "gsap.min.js", assets / "gsap.min.js")
    shutil.copy(ROOT / "runner" / "assets" / "cursor.png", assets / "cursor.png")
    shutil.copy(ROOT / "runner" / "assets" / "brand-eye-ink.png", assets / "eye.png")

    from runner.demo import _select_stills

    stills = _select_stills(d, man)
    provider = SourceProvider(d, man, stills)
    css_w = provider.vp_w2 / 2  # CSS px of the viewport
    css_h = provider.vp_h2 / 2
    frame_w = round(FRAME_H * css_w / css_h)
    frame_x, frame_y = (W - frame_w) // 2, (H - FRAME_H) // 2 - 8
    px_per_css = frame_w / css_w

    fulls = {e["file"]: e for e in events if e.get("kind") == "fullpage"}
    moves = [
        e for e in events
        if e.get("kind") == "input" and e.get("k") in ("m", "d", "c") and "x" in e
    ]
    clicks = [e for e in events if e.get("kind") == "input" and e.get("k") == "c" and "x" in e]

    def copy_asset(name: str) -> str:
        if not (assets / name).exists():
            shutil.copy(d / "frames" / name, assets / name)
        return f"assets/{name}"

    beats = list(script.get("beats", []))
    intro_line = (script.get("intro_line") or "").strip()
    if beats and intro_line and beats[0].get("camera", {}).get("mode") != "card":
        # Linear's measured opener: a brief full-bleed title card, then the
        # product. Text never sits on product UI.
        beats.insert(0, {
            "label": "open", "t_start": beats[0]["t_start"], "t_end": beats[0]["t_start"],
            "camera": {"mode": "card", "zoom": 1.0, "region": [0, 0, 1, 1]},
            "line": intro_line, "text_style": "fade", "speed": 1.0,
            "transition_in": "cut",
        })

    html_clips: list[str] = []
    js: list[str] = []
    out_t = 0.0

    for bi, beat in enumerate(beats):
        a = t0 + float(beat["t_start"])
        b = t0 + max(float(beat["t_end"]), float(beat["t_start"]) + 0.4)
        speed = min(max(float(beat.get("speed", 1.0)), 0.5), 2.0)
        line = (beat.get("line") or "").strip()
        style = beat.get("text_style", "none")
        camv = beat.get("camera", {})
        zoom = min(ZOOM_STOPS, key=lambda z: abs(z - float(camv.get("zoom", 1.0))))
        region = camv.get("region", [0, 0, 1, 1])
        kind = beat.get("transition_in", "cut")

        if camv.get("mode") == "card":
            dur = max(readable_hold(max(len(line.split()), 1)), 1.5)
            overlap = DISSOLVE_S if bi > 0 else 0.0
            start = max(out_t - overlap, 0.0)
            bid = f"beat{bi}"
            html_clips.append(
                f'<section class="clip" id="{bid}" data-start="{start:.2f}" '
                f'data-duration="{dur + overlap:.2f}" data-track-index="3">'
                f'<div class="card"><div class="main">{_esc(line[:60])}</div></div></section>'
            )
            js.append(f'tl.fromTo("#{bid}", {{opacity: 0}}, {{opacity: 1, duration: {DISSOLVE_S}}}, {start:.2f});')
            js.append(f'tl.to("#{bid}", {{opacity: 0, duration: {DISSOLVE_S}}}, {start + dur + overlap - DISSOLVE_S:.2f});')
            out_t = start + dur + overlap
            continue

        settle = max(readable_hold(max(len(line.split()), 1)),
                     TYPE_DELAY_S + len(line) / TYPE_CHARS_S + 0.4) if line else ZOOM_IN_S
        motion = max((b - a) / speed, 0.2)
        dur = settle + motion + BREATH_S

        overlap = DISSOLVE_S if (kind == "dissolve" and bi > 0) else 0.0
        start = max(out_t - overlap, 0.0)
        track = 1 + (bi % 2)
        bid = f"beat{bi}"

        # Source: scroll beat renders the full-page capture with translateY;
        # otherwise the still at the beat start (end still crossfaded on click).
        y_a, y_b = provider.scroll_y(a), provider.scroll_y(b)
        full_name = provider._full_for(a) if abs(y_b - y_a) > 24 else None
        if full_name and full_name in fulls:
            src_tag = f'<img id="{bid}-pg" src="{copy_asset(full_name)}">'
            off_a = -round(y_a * px_per_css)
            off_b = -round(max(y_b * px_per_css, 0))
            js.append(
                f'tl.fromTo("#{bid}-pg", {{y: {off_a}}}, '
                f'{{y: {off_b}, duration: {motion:.2f}, ease: "power2.inOut"}}, {start + settle:.2f});'
            )
        else:
            key_a, _ = provider.at(a)
            key_b, _ = provider.at(b)
            name_a = key_a.split("@")[0]
            src_tag = f'<img id="{bid}-a" src="{copy_asset(name_a)}">'
            if key_b.split("@")[0] != name_a:
                name_b = key_b.split("@")[0]
                click_in = next((c["at"] for c in clicks if a <= c["at"] <= b), (a + b) / 2)
                swap_t = start + settle + (click_in - a) / speed
                src_tag += (
                    f'<img id="{bid}-b" src="{copy_asset(name_b)}" '
                    f'style="position:absolute;top:0;left:0;opacity:0">'
                )
                js.append(
                    f'tl.to("#{bid}-b", {{opacity: 1, duration: 0.22}}, {swap_t:.2f});'
                )

        # Camera: transform-origin at the region center, scale to the stop.
        ox = min(max((region[0] + region[2] / 2) * 100, 8), 92)
        oy = min(max((region[1] + region[3] / 2) * 100, 8), 92)
        cam_dur = ZOOM_IN_S if zoom > 1.0 else ZOOM_OUT_S
        js.append(
            f'tl.fromTo("#{bid}-cam", {{scale: 1}}, {{scale: {zoom}, '
            f'duration: {cam_dur:.2f}, ease: "power2.inOut"}}, {start + 0.1:.2f});'
            if zoom > 1.0 else ""
        )

        # Cursor keyframes (frame coords), time-mapped through settle+speed.
        def map_t(ev_t: float) -> float:
            if ev_t <= a:
                return start + 0.05
            return start + settle + (min(ev_t, b) - a) / speed

        pts = [m for m in moves if a - 0.5 <= m["at"] <= b]
        cursor_js = []
        if pts:
            first = pts[0]
            cursor_js.append(
                f'gsap.set("#{bid}-cur", {{x: {first["x"] * px_per_css - 8:.0f}, '
                f'y: {first["y"] * px_per_css - 5:.0f}}});'
            )
            prev_t = map_t(first["at"])
            for m in pts[1:]:
                mt = map_t(m["at"])
                seg = max(mt - prev_t, 0.04)
                cursor_js.append(
                    f'tl.to("#{bid}-cur", {{x: {m["x"] * px_per_css - 8:.0f}, '
                    f'y: {m["y"] * px_per_css - 5:.0f}, duration: {seg:.2f}, '
                    f'ease: "power1.out"}}, {prev_t:.2f});'
                )
                prev_t = mt
        js.extend(cursor_js)

        ripples_html = []
        for ci, c in enumerate(c for c in clicks if a <= c["at"] <= b):
            rid = f"{bid}-r{ci}"
            ripples_html.append(
                f'<div class="ripple" id="{rid}" style="left:{c["x"] * px_per_css:.0f}px;'
                f'top:{c["y"] * px_per_css:.0f}px"></div>'
            )
            rt = map_t(c["at"])
            js.append(
                f'tl.fromTo("#{rid}", {{scale: 0.25, opacity: 0.85}}, '
                f'{{scale: 1.3, opacity: 0, duration: 0.6, ease: "power1.out"}}, {rt:.2f});'
            )

        chip_html = ""
        if line:
            spans = "".join(f"<span>{_esc(ch)}</span>" for ch in line)
            chip_html = (
                f'<div class="chip" id="{bid}-chip" style="opacity:0">{spans}'
                f'<span class="caret" id="{bid}-caret"></span></div>'
            )
            chip_t = start + TYPE_DELAY_S
            js.append(f'tl.to("#{bid}-chip", {{opacity: 1, duration: 0.15}}, {chip_t:.2f});')
            if style == "typed":
                js.append(
                    f'tl.to("#{bid}-chip span:not(.caret)", {{opacity: 1, duration: 0.02, '
                    f'stagger: {1 / TYPE_CHARS_S:.3f}}}, {chip_t:.2f});'
                )
                blink_reps = max(int((settle - TYPE_DELAY_S) / 0.5), 1)
                js.append(
                    f'tl.fromTo("#{bid}-caret", {{opacity: 1}}, {{opacity: 0, duration: 0.5, '
                    f'repeat: {blink_reps}, ease: "steps(1)"}}, {chip_t:.2f});'
                )
            else:
                js.append(
                    f'tl.to("#{bid}-chip span", {{opacity: 1, duration: 0.35}}, {chip_t:.2f});'
                )
                js.append(f'gsap.set("#{bid}-caret", {{opacity: 0}});')

        html_clips.append(f"""
<section class="clip" id="{bid}" data-start="{start:.2f}" data-duration="{dur + overlap:.2f}" data-track-index="{track}">
  <div class="viewport">
    <div class="cam" id="{bid}-cam" style="transform-origin: {ox:.1f}% {oy:.1f}%">{src_tag}</div>
    {"".join(ripples_html)}
    <img class="cursor" id="{bid}-cur" src="assets/cursor.png">
    {chip_html}
  </div>
</section>""")
        # Clip visibility: cut = hard on/off via opacity sets; dissolve = fade.
        if kind == "dissolve" and bi > 0:
            js.append(f'tl.fromTo("#{bid}", {{opacity: 0}}, {{opacity: 1, duration: {DISSOLVE_S}}}, {start:.2f});')
        else:
            js.append(f'tl.set("#{bid}", {{opacity: 1}}, {start:.2f});')
        out_t = start + dur + overlap

    outro = (script.get("outro_line") or man.get("url", "")).strip()
    html_clips.append(f"""
<section class="clip" id="outro" data-start="{out_t - DISSOLVE_S:.2f}" data-duration="{CARD_S + DISSOLVE_S:.2f}" data-track-index="3">
  <div class="card"><img src="assets/eye.png"><div class="main">{_esc(outro[:60])}</div>
  <div class="meta">{_esc(man.get("url", ""))}</div></div>
</section>""")
    js.append(f'tl.fromTo("#outro", {{opacity: 0}}, {{opacity: 1, duration: {DISSOLVE_S}}}, {out_t - DISSOLVE_S:.2f});')
    total = out_t + CARD_S

    css = (
        CSS.replace("FRAME_X px", f"{frame_x}px").replace("FRAME_Y px", f"{frame_y}px")
        .replace("FRAME_W px", f"{frame_w}px").replace("FRAME_H px", f"{FRAME_H}px")
    )
    (hf / "index.html").write_text(f"""<!doctype html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width={W}, height={H}">
<script src="assets/gsap.min.js"></script>
<style>{css}</style>
</head>
<body>
<div data-composition-id="main" data-start="0" data-duration="{total:.2f}" data-fps="{FPS}" data-width="{W}" data-height="{H}">
{"".join(html_clips)}
</div>
<script>
const tl = gsap.timeline({{paused: true}});
{chr(10).join(j for j in js if j)}
window.__timelines = {{main: tl}};
</script>
</body>
</html>""")
    (hf / "hyperframes.json").write_text(json.dumps({
        "paths": {"assets": "assets"},
        "media": {"autoProxy": False},
    }))
    (hf / "package.json").write_text('{"name":"hf-session","private":true}')
    print(f"[hf] compiled {len(beats)} beats, {total:.1f}s -> {hf}/index.html", flush=True)
    return hf


def render_hf(session_dir: str | Path) -> str:
    d = Path(session_dir)
    hf = compile_hf(d)
    env = dict(os.environ)
    env["PATH"] = f"{ROOT / 'tools' / 'bin'}:{env['PATH']}"
    started = time.time()
    out_file = hf / "renders" / "out.mp4"
    res = None
    for attempt in (1, 2):  # the capture step fails transiently under load
        res = subprocess.run(
            [str(ROOT / "tools" / "node_modules" / ".bin" / "hyperframes"),
             "render", "-o", "renders/out.mp4"],
            cwd=hf, env=env, capture_output=True, timeout=1200,
        )
        if res.returncode == 0 and out_file.exists():
            break
        print(f"[hf] render attempt {attempt} failed", flush=True)
    if res is None or res.returncode != 0 or not out_file.exists():
        raise RuntimeError(f"[hf] render failed:\n{res.stderr.decode()[-1500:]}")
    dest = d / "demo.mp4"
    shutil.copy(out_file, dest)
    print(
        f"[hf] rendered in {time.time() - started:.0f}s -> {dest} "
        f"({dest.stat().st_size // 1024} KB)",
        flush=True,
    )
    return str(dest)


if __name__ == "__main__":
    print(render_hf(sys.argv[1]))
