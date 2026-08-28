"""Authored takes: brief in, demo film out, iterated until it passes.

The authoring flow inverts the salvage flow: the storyboard comes FIRST.
An agent scouts the target (page text + a full-page screenshot), writes a
storyboard of takes, a performer executes it on the recorder's Chrome
with the film vocabulary (glides, hovers, zoom beats, in-page paths,
marks before switches), and the presentation renderer cuts the film.
Then the loop that makes it good: a critic reads frames of the render
against the storyboard and the grammar bar, approves or returns a
revised storyboard, and the performer takes again — up to three takes,
publish only what passed. Frames are the exchange medium; no round
trips a whole video.

  .venv/bin/python -m runner.author <url> --brief "..." [--id slug]
  --motion keeps the parked pipeline (director + HyperFrames render).
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

STORYBOARD_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["title", "notes", "intro_line", "outro_line", "takes"],
    "properties": {
        "title": {"type": "string", "description": "changelog-register session title"},
        "notes": {"type": "string", "description": "3 factual sentences max"},
        "intro_line": {"type": "string", "description": "opening card line, <= 8 words"},
        "outro_line": {"type": "string", "description": "closing card line, <= 8 words"},
        "takes": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "selector", "action", "dwell_s", "line"],
                "properties": {
                    "label": {"type": "string", "description": "chapter mark for this take"},
                    "selector": {"type": "string", "description": "CSS selector of the section to show; prefer ids and stable tags from the page HTML"},
                    "action": {"type": "string", "enum": ["view", "hover", "zoom", "click"]},
                    "path": {"type": "string", "description": "same-origin path to open first (/settings); omit to stay on the current page"},
                    "dwell_s": {"type": "number", "description": "seconds to hold on it, 2-5 (zoom holds at least 4)"},
                    "line": {"type": "string", "description": "planned card line for this take, <= 6 words, factual; empty if the UI speaks for itself"},
                },
            },
        },
    },
}

AUTHOR_SYSTEM = """You are storyboarding a 25-45 second demo film BEFORE it is
recorded. You get the brief, the page text, and a full-page screenshot of
the target. Plan 4-7 takes; a performer executes them in order on a live
recording (scrolls render as smooth glides in the film).

- Each take: one section that delivers on the brief, a stable CSS selector
  from the actual HTML (ids and semantic tags; never invented classes), a
  dwell of 2-5 s, and a label that becomes its chapter card.
- action: "view" scrolls the section into frame and rests the cursor on
  it. "hover" adds a slow pass over it. "zoom" pushes the camera onto it
  for about three seconds — use zoom for the one or two takes whose
  detail carries the brief, not more. "click" clicks it and dwells on
  the result — for filters, tabs, and rows that reveal the subject; the
  performer refuses controls whose words say they change or delete
  server data.
- path: a same-origin path to open first ("/settings"). Use it when the
  brief spans pages; the film cuts a chapter card at the switch.
- Labels and lines: 6 words or fewer, factual, present tense. No hype
  adjectives, no contrastive negation, no em dashes, no slogans. An empty
  line is right when the section's own heading says it.
- intro_line: the brief's promise in value terms. outro_line: the close.
- The film must breathe: not every take needs a line.
Return ONLY the JSON."""

CRITIQUE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["approve", "notes"],
    "properties": {
        "approve": {"type": "boolean"},
        "notes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "what passed and what failed, one observation each",
        },
        "takes": STORYBOARD_SCHEMA["properties"]["takes"],
    },
}

CRITIC_SYSTEM = """You are reviewing a rendered demo film against its storyboard,
from frames sampled across it. Judge like a viewer who was promised the
brief, not like the author. The bar:

- Every chapter card introduces its section; a card after the switch, a
  section without its promised subject, or a subject cut off-frame fails.
- A full-frame dark card with a short label IS a chapter card — expected
  furniture between sections, not a dead screen.
- Zoomed takes must frame their subject centered and readable.
- No dead screen: a hold past ~4 s with nothing to read fails the take.
- A loading skeleton on screen when the chapter's subject should show
  fails the take (the fix is usually a longer dwell or a later take).
- 25-45 s total. Shorter beats longer when takes repeat themselves.
- Labels in the frames must be factual and 6 words or fewer.

Approve only a film you would send as is. When you do not approve,
return the FULL revised takes list. Selectors MUST come from the
element inventory you are given for each page — a selector you invent
gets skipped by the performer and wastes the round. Keep what worked;
fix what failed with better selectors from the inventory, tighter
dwells, a click where a hover cannot show the subject, a zoom moved to
the take that needs it, a page path added or dropped.
Return ONLY the JSON."""


def _scout(url: str, port: int = 9223) -> tuple[str, bytes]:
    """Page text + full-page JPEG for the storyboard call. Scouts through
    the recorder's Chrome when it is up — that profile holds the app's
    sign-in, and a fresh browser would storyboard the login page."""
    from playwright.sync_api import sync_playwright
    from PIL import Image
    import io

    with sync_playwright() as p:
        b = None
        try:
            b = p.chromium.connect_over_cdp(f"http://localhost:{port}")
            pg = b.contexts[0].new_page()
        except Exception:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1440, "height": 930})
        pg.goto(url, wait_until="load")  # scout's own tab: goto is safe
        pg.wait_for_timeout(1600)
        text = pg.inner_text("body")[:6000]
        html_ids = re.findall(r'id="([^"]{1,40})"', pg.content())[:40]
        shot = pg.screenshot(full_page=True)
        pg.close()
        b.close()
    img = Image.open(io.BytesIO(shot)).convert("RGB")
    img = img.resize((900, round(img.height * 900 / img.width)))
    if img.height > 6000:
        img = img.crop((0, 0, img.width, 6000))
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=78)
    return text + "\n\nElement ids on the page: " + ", ".join(html_ids), buf.getvalue()


def _inventory(url: str, paths: list[str], port: int = 9223) -> dict[str, str]:
    """Element menu per page: ids, landmarks, clickable text. The critic
    may only pick selectors that exist; this is what exists."""
    from playwright.sync_api import sync_playwright

    origin = re.match(r"https?://[^/]+", url)
    origin = origin.group(0) if origin else url.rstrip("/")
    js = """() => {
      const ids = [...document.querySelectorAll('[id]')]
        .map(e => '#' + e.id).slice(0, 30);
      const lands = [...document.querySelectorAll('main,aside,nav,header,section')]
        .map(e => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '')).slice(0, 15);
      const btns = [...document.querySelectorAll('button,[role=\"button\"],a')]
        .map(e => (e.innerText || '').trim().split('\\n')[0])
        .filter(t => t && t.length < 30).slice(0, 25);
      return 'ids: ' + ids.join(' ') + '\\nlandmarks: ' + lands.join(' ')
        + '\\nclickable text: ' + btns.join(' | ');
    }"""
    inv: dict[str, str] = {}
    with sync_playwright() as p:
        try:
            b = p.chromium.connect_over_cdp(f"http://localhost:{port}")
            pg = b.contexts[0].new_page()
        except Exception:
            return inv
        for path in ["/"] + [x for x in paths if x]:
            target = url if path == "/" else origin + path
            try:
                pg.goto(target, wait_until="load")
                try:
                    pg.wait_for_load_state("networkidle", timeout=4000)
                except Exception:
                    pass
                pg.wait_for_timeout(600)
                inv[path] = str(pg.evaluate(js))[:1500]
            except Exception:
                continue
        pg.close()
        b.close()
    return inv


def storyboard(url: str, brief: str, out_dir: Path) -> dict:
    from runner.director import MODEL, _api_key
    import anthropic

    text, jpg = _scout(url)
    client = anthropic.Anthropic(api_key=_api_key())
    resp = client.messages.create(
        model=MODEL,
        max_tokens=4000,
        output_config={"effort": "high", "format": {"type": "json_schema", "schema": STORYBOARD_SCHEMA}},
        system=AUTHOR_SYSTEM,
        messages=[{"role": "user", "content": [
            {"type": "text", "text": f"Brief: {brief}\nURL: {url}\n\nPage text:\n{text}\n\nFull-page screenshot:"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.b64encode(jpg).decode()}},
        ]}],
    )
    body = next((b.text for b in resp.content if b.type == "text"), "{}")
    sb = json.loads(body[body.find("{"):])
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "storyboard.json").write_text(json.dumps(sb, indent=1))
    print(f"[author] storyboard: {len(sb['takes'])} takes — {sb['title']}", flush=True)
    return sb


def perform(url: str, sb: dict, out_dir: Path, port: int = 9223) -> None:
    """Execute the storyboard on the recorder's Chrome, filmed for camera."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(f"http://localhost:{port}")
        ctx = browser.contexts[0]
        found = next((pg for pg in ctx.pages if url.rstrip("/") in pg.url), None)
        page = found or ctx.new_page()
        if found is None:
            page.goto(url, wait_until="load")  # own tab: goto is safe here
        else:
            # The recorder already opened it. Re-navigating with goto from
            # a second client kills wheel scrolling for the tab (CLAUDE.md,
            # motion forensics 2026-08-26); navigate in-page instead. A
            # later round can find the tab parked on a take's path, so go
            # back to the start URL, not just reload.
            try:
                if page.url.rstrip("/") != url.rstrip("/"):
                    page.evaluate("u => { location.href = u }", url)
                else:
                    page.evaluate("location.reload()")
            except Exception:
                pass
            try:
                page.wait_for_load_state("load")
            except Exception:
                pass
        try:
            page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:
            pass  # a chatty dev server never idles; the timeout is the settle
        page.wait_for_timeout(1500)

        from runner.preview_tour import _glide_wheel, _human_move

        origin = re.match(r"https?://[^/]+", url)
        origin = origin.group(0) if origin else url.rstrip("/")

        def mark(label: str) -> None:
            page.evaluate("l => window.__qaMark && window.__qaMark(l)", label)

        def glide_to_y(target: float) -> None:
            cur = page.evaluate("window.scrollY")
            delta = target - cur
            if abs(delta) < 60:
                return
            # 450-700 px/s reads as a hand; _glide_wheel eases the deltas.
            _glide_wheel(page, delta, over_ms=round(min(max(abs(delta) / 0.55, 700), 3200)))

        def open_path(path: str) -> None:
            # In-page navigation, never goto on the recorder's tab
            # (CLAUDE.md, motion forensics 2026-08-26). Same origin only.
            target = origin + (path if path.startswith("/") else "/" + path)
            try:
                page.evaluate("u => { location.href = u }", target)
            except Exception:
                pass
            try:
                page.wait_for_load_state("load")
            except Exception:
                pass
            try:
                page.wait_for_load_state("networkidle", timeout=4000)
            except Exception:
                pass
            page.wait_for_timeout(1600)

        # Words that say a control changes server data; the performer
        # refuses these clicks whatever the storyboard asked.
        unsafe = ("delete", "remove", "pay", "send", "submit", "sign out",
                  "disconnect", "cancel plan", "revoke")

        for take in sb["takes"]:
            path = (take.get("path") or "").strip()
            # The card comes first: it introduces the section, including
            # the page switch that brings it on screen.
            mark(take["label"])
            if path and not page.url.rstrip("/").endswith(path.rstrip("/")):
                open_path(path)
            sel = take["selector"]
            try:
                loc = page.locator(sel).first
                loc.wait_for(state="attached", timeout=4000)
                box = loc.bounding_box()
            except Exception:
                print(f"[author] selector missing, skipping take: {sel}", flush=True)
                continue
            if not box:
                continue
            page_y = page.evaluate("window.scrollY")
            # bounding_box is viewport-relative; convert to document y.
            doc_y = box["y"] + page_y
            glide_to_y(max(doc_y - 160, 0))
            page.wait_for_timeout(500)
            vb = loc.bounding_box() or box
            cx = vb["x"] + min(vb["width"] / 2, 600)
            cy = max(min(vb["y"] + vb["height"] / 2, 860), 80)
            _human_move(page, cx, cy)
            dwell = min(max(take["dwell_s"], 2.0), 5.0)
            if take["action"] == "zoom":
                try:
                    # Walk up only while the node is a sliver; stop before
                    # jumping to the page shell (a rail is a legit target —
                    # climbing past it framed the whole page, and the zoom
                    # read as none at all).
                    loc.evaluate(
                        "(el, l) => { let n = el;"
                        " while (n && n.parentElement) {"
                        "   const w = n.getBoundingClientRect().width;"
                        "   if (w >= 300) break;"
                        "   const pw = n.parentElement.getBoundingClientRect().width;"
                        "   if (pw > Math.max(w * 3, 900)) break;"
                        "   n = n.parentElement; }"
                        " const r = n.getBoundingClientRect();"
                        " window.__qaZoom && window.__qaZoom(l, r.x, r.y, r.width, r.height); }",
                        take["label"],
                    )
                    dwell = max(dwell, 4.2)  # hold + release, no scroll under the beat
                except Exception:
                    pass
            elif take["action"] == "hover":
                _human_move(page, cx + min(vb["width"] / 3, 220), cy)
            elif take["action"] == "click":
                words = ""
                try:
                    words = (loc.inner_text(timeout=1000) or "").lower()
                except Exception:
                    pass
                if any(w in words for w in unsafe):
                    print(f"[author] refusing click, control says it changes data: {sel}", flush=True)
                else:
                    page.wait_for_timeout(400)
                    try:
                        loc.click(timeout=3000)
                    except Exception:
                        page.mouse.click(cx, cy)
                    page.wait_for_timeout(1200)
            page.wait_for_timeout(round(dwell * 1000))
        page.wait_for_timeout(1200)
        browser.close()
    (out_dir / "stop").touch()
    print("[author] take performed", flush=True)


def _contact_sheet(out: Path) -> list[tuple[float, bytes]]:
    """8-10 downscaled frames sampled at chapters and between them — the
    exchange medium of the critique loop; no round trips a whole video."""
    import io
    from PIL import Image

    tl = json.loads((out / "timeline.json").read_text())
    dur = float(tl.get("duration_s") or 0)
    # Two frames per chapter (arrival + settled), and one frame INSIDE
    # each zoom beat's hold — sampled off the chapter clock, the critic
    # kept judging zooms it never saw.
    times: list[float] = []
    for c in tl.get("chapters", []):
        times.append(min(c["film_t"] + 1.2, max(dur - 0.2, 0.0)))
        times.append(min(c["film_t"] + 3.4, max(dur - 0.2, 0.0)))
    try:
        man = json.loads((out / "manifest.json").read_text())
        tmap = tl.get("map", [])
        for e in man.get("events", []):
            if e.get("k") != "z":
                continue
            peak = e["at"] + 1.5  # attack done, hold on
            ft = None
            for f, s in tmap:
                if s <= peak:
                    ft = f + min(peak - s, 1.2)
                else:
                    break
            if ft is not None:
                times.append(min(ft, max(dur - 0.2, 0.0)))
    except (OSError, ValueError):
        pass
    k = 0.0
    while len(times) < 9 and dur > 2:
        k += dur / 9
        times.append(min(k, dur - 0.2))
    ff = str(ROOT / "tools" / "bin" / "ffmpeg")
    frames: list[tuple[float, bytes]] = []
    for t in sorted(set(round(t, 2) for t in times))[:12]:
        pr = subprocess.run(
            [ff, "-loglevel", "error", "-ss", str(t), "-i", str(out / "film.webm"),
             "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "6", "-"],
            capture_output=True,
        )
        if pr.stdout:
            img = Image.open(io.BytesIO(pr.stdout)).convert("RGB")
            img = img.resize((768, round(img.height * 768 / img.width)))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=72)
            frames.append((t, buf.getvalue()))
    return frames


def critique(out: Path, sb: dict, brief: str, inv: dict[str, str] | None = None) -> dict:
    """One critic pass over the rendered film's frames. Returns approve,
    notes, and — when not approved — the full revised takes list."""
    from runner.director import MODEL, _api_key
    import anthropic

    tl = json.loads((out / "timeline.json").read_text())
    inv_text = ""
    if inv:
        inv_text = "\n\nElement inventory per page (selectors must come from here; text=<clickable text> works for click and hover targets):\n" + \
            "\n".join(f"--- {k}\n{v}" for k, v in inv.items())
    content: list[dict] = [{"type": "text", "text":
        f"Brief: {brief}\n\nStoryboard takes:\n{json.dumps(sb['takes'], indent=1)}\n\n"
        f"Film: {tl.get('duration_s')} s. Chapters: "
        f"{[(c['film_t'], c['label']) for c in tl.get('chapters', [])]}"
        f"{inv_text}\n\n"
        "Frames in order, with film seconds:"}]
    for t, jpg in _contact_sheet(out):
        content.append({"type": "text", "text": f"t={t} s:"})
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/jpeg",
            "data": base64.b64encode(jpg).decode()}})
    client = anthropic.Anthropic(api_key=_api_key())
    resp = client.messages.create(
        model=MODEL,
        max_tokens=4000,
        output_config={"effort": "high", "format": {"type": "json_schema", "schema": CRITIQUE_SCHEMA}},
        system=CRITIC_SYSTEM,
        messages=[{"role": "user", "content": content}],
    )
    body = next((b.text for b in resp.content if b.type == "text"), "{}")
    return json.loads(body[body.find("{"):])


def authored(url: str, brief: str, session_id: str, takes_max: int = 3) -> str:
    """The default flow: storyboard, perform, presentation render,
    critique, revise, re-take. Publish only what passed (or the best
    take when the budget runs out)."""
    import os
    import shutil

    out = ROOT / "data" / "watch" / session_id
    sb = storyboard(url, brief, out)
    py = str(ROOT / ".venv" / "bin" / "python")
    log: list[dict] = []
    inv = _inventory(url, [t.get("path") or "" for t in sb["takes"]])

    for round_n in range(1, takes_max + 1):
        if (out / "manifest.json").exists():
            prev = ROOT / "data" / "watch" / f"{session_id}-r{round_n - 1}"
            shutil.rmtree(prev, ignore_errors=True)
            out.rename(prev)
        out.mkdir(parents=True, exist_ok=True)
        (out / "storyboard.json").write_text(json.dumps(sb, indent=1))
        watch = subprocess.Popen(
            [py, "-m", "runner.watch", url, "--out", str(out), "--duration", "240",
             "--no-render", "--title", sb["title"], "--notes", sb["notes"]],
            cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        time.sleep(7)
        perform(url, sb, out)
        watch.wait(timeout=300)

        os.environ["QA_FILM_STYLE"] = "presentation"
        from runner import film

        film.render(out)
        verdict = critique(out, sb, brief, inv)
        log.append({"round": round_n, "approve": bool(verdict.get("approve")),
                    "notes": verdict.get("notes", [])})
        (out / "author-log.json").write_text(json.dumps(log, indent=1))
        state = "approved" if verdict.get("approve") else "revise"
        print(f"[author] round {round_n}: {state} — "
              + "; ".join(str(n) for n in verdict.get("notes", [])[:3]), flush=True)
        if verdict.get("approve"):
            break
        takes = verdict.get("takes")
        if not takes or round_n == takes_max:
            break  # no revision to act on, or the budget is spent
        sb = {**sb, "takes": takes}
        new_paths = [t.get("path") or "" for t in takes
                     if (t.get("path") or "") and (t.get("path") or "") not in inv]
        if new_paths:
            inv.update(_inventory(url, new_paths))

    subprocess.run([str(ROOT / "bin" / "qa"), "push", str(out)], cwd=ROOT, timeout=600)
    print(f"[author] done: https://app.questline.ai/watch/{session_id}", flush=True)
    return session_id


def one_shot(url: str, brief: str, session_id: str) -> str:
    out = ROOT / "data" / "watch" / session_id
    sb = storyboard(url, brief, out)

    py = str(ROOT / ".venv" / "bin" / "python")
    watch = subprocess.Popen(
        [py, "-m", "runner.watch", url, "--out", str(out), "--duration", "300",
         "--title", sb["title"], "--notes", sb["notes"]],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(7)
    perform(url, sb, out)
    watch.wait(timeout=300)

    from runner import director, editor

    script = director.direct(out)
    # The storyboard's card copy is the author's intent; carry the intro and
    # outro even if the director drifted.
    script["intro_line"] = sb.get("intro_line") or script.get("intro_line", "")
    script["outro_line"] = sb.get("outro_line") or script.get("outro_line", "")
    (out / "script.json").write_text(json.dumps(script, indent=1))
    editor.edit(out)  # renders (via hf), views, revises, re-renders

    subprocess.run([str(ROOT / "bin" / "qa"), "push", str(out)], cwd=ROOT, timeout=600)
    print(f"[author] one shot done: https://app.questline.ai/watch/{session_id}", flush=True)
    return session_id


def main() -> None:
    ap = argparse.ArgumentParser(prog="qa author")
    ap.add_argument("url")
    ap.add_argument("--brief", required=True)
    ap.add_argument("--id", default=None)
    ap.add_argument("--takes", type=int, default=3,
                    help="critique-loop budget: perform at most this many takes")
    ap.add_argument("--motion", action="store_true",
                    help="the parked motion pipeline (director + HyperFrames)")
    args = ap.parse_args()
    sid = args.id or re.sub(r"[^a-z0-9]+", "-", args.brief.lower())[:24].strip("-")
    if args.motion:
        one_shot(args.url, args.brief, sid)
    else:
        authored(args.url, args.brief, sid, takes_max=max(1, args.takes))


if __name__ == "__main__":
    main()
