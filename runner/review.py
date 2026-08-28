"""Contact sheets for a session's rendered videos.

One JPEG per artifact, 12 frames sampled evenly, so a human or an agent
reviews the whole video at a glance. Publishing without looking at these
is how a blank film shipped once; do not repeat that.

  .venv/bin/python -m runner.review data/watch/<session>
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw

from runner.film import _font

COLS, ROWS = 4, 3
CELL_W = 480


def _ffmpeg() -> str:
    p = Path(__file__).resolve().parent.parent / "tools" / "node_modules" / "ffmpeg-static" / "ffmpeg"
    if p.exists():
        return str(p)
    import glob
    hits = glob.glob(str(Path.home() / "Library/Caches/ms-playwright/ffmpeg-*/ffmpeg-mac"))
    if hits:
        return hits[-1]
    sys.exit("review: no ffmpeg found")


def _duration_s(video: Path) -> float:
    # The bundled binaries lack ffprobe; parse duration from ffmpeg -i.
    res = subprocess.run([_ffmpeg(), "-i", str(video)], capture_output=True, timeout=60)
    for line in res.stderr.decode().splitlines():
        if "Duration:" in line:
            hms = line.split("Duration:")[1].split(",")[0].strip()
            h, m, s = hms.split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
    return 0.0


def contact_sheet(video: Path, out_path: Path) -> dict:
    dur = _duration_s(video)
    if dur <= 0:
        return {"error": f"no duration for {video.name}"}
    n = COLS * ROWS
    cells: list[Image.Image] = []
    blank = 0
    with tempfile.TemporaryDirectory() as td:
        for i in range(n):
            t = dur * (i + 0.5) / n
            fp = Path(td) / f"f{i}.png"
            subprocess.run(
                [_ffmpeg(), "-y", "-ss", f"{t:.2f}", "-i", str(video),
                 "-frames:v", "1", str(fp)],
                capture_output=True, timeout=60,
            )
            if not fp.exists():
                continue
            img = Image.open(fp).convert("RGB")
            g = img.convert("L").resize((64, 40))
            h = g.histogram()
            tot = sum(h)
            mean = sum(v * c for v, c in enumerate(h)) / tot
            std = (sum(c * (v - mean) ** 2 for v, c in enumerate(h)) / tot) ** 0.5
            is_blank = std < 6
            blank += is_blank
            cell = img.resize((CELL_W, round(img.height * CELL_W / img.width)))
            d = ImageDraw.Draw(cell)
            label = f"{int(t // 60):02d}:{int(t % 60):02d}" + ("  BLANK" if is_blank else "")
            d.rectangle((0, 0, 150 if not is_blank else 230, 26), fill=(17, 17, 17))
            d.text((8, 4), label, font=_font(15), fill=(248, 113, 113) if is_blank else (245, 245, 244))
            cells.append(cell)
    if not cells:
        return {"error": "no frames extracted"}
    ch = cells[0].height
    sheet = Image.new("RGB", (COLS * CELL_W, ROWS * ch), (17, 17, 17))
    for i, c in enumerate(cells):
        sheet.paste(c, ((i % COLS) * CELL_W, (i // COLS) * ch))
    sheet.save(out_path, "JPEG", quality=82)
    return {"sheet": str(out_path), "frames": len(cells), "blank": blank, "duration_s": round(dur, 1)}


def review(session_dir: str | Path) -> dict:
    d = Path(session_dir)
    out: dict = {}
    for name in ("film.webm", "demo.mp4"):
        v = d / name
        if v.exists():
            out[name] = contact_sheet(v, d / f"contact-{v.stem}.jpg")
    return out


if __name__ == "__main__":
    print(json.dumps(review(sys.argv[1]), indent=1))
