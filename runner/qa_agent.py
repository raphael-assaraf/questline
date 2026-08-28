"""QA session v2: a Claude agent tests an app in the recorder's browser.

The agent gets browser tools (look, click, type, scroll, goto) and a
file_finding tool. It drives the same headless Chrome the watch films, so
the whole session is recorded, and every finding automatically freezes
the last 45 s of tap evidence (console, network, page errors) — the
things the UI never shows. Findings language follows WRITING.md: never
assert beyond the evidence.

  .venv/bin/python -m runner.qa_agent <url> --charter "..." [--id slug]
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import re
import subprocess
import sys
import time
from pathlib import Path

from PIL import Image

from runner.director import MODEL, _api_key

ROOT = Path(__file__).resolve().parent.parent
MAX_CALLS = 40
SHOT_W = 1280

QA_SYSTEM = """You are a senior QA engineer exploring a web app as a real
user. You have browser tools and a finding tool. The session is filmed and
instrumented: console and network evidence is captured outside you and will
be attached to every finding you file automatically.

Method:
- Work the charter. Explore like a skeptical user: click what a user would
  click, try edge inputs where allowed, read what the page claims and check
  it against what actually happens.
- After every action, look. Judge the result: did the UI do what its labels
  promise? HICCUPPS-lite oracles: consistent with itself, its claims, and
  user expectations.
- File findings the moment you confirm them; do not hoard for the end.

Finding discipline (non-negotiable):
- Never assert beyond what you saw. "The click produced no visible change
  within 2 s" is fileable; "the button is broken" is not, unless the page
  itself shows an error.
- If YOUR action might have missed (wrong element, covered control), retry
  once before filing.
- severity: blocker (cannot proceed / data loss), major (feature wrong),
  minor (annoyance), nit (polish). expected/actual: one factual sentence
  each. repro: numbered steps a stranger can follow.

Side effects: read-mostly. You may post comments in threads (granted).
Never submit anything else that creates, changes, or deletes data.

When the charter is covered or the call budget nears its end, call finish
with a verdict: what you covered, what you could not, and your read on the
app's state. An empty findings list with proven coverage is a valid
outcome."""

TOOLS = [
    {"name": "look", "description": "Screenshot of the current viewport plus url and title.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "goto", "description": "Navigate to a URL (same origin as the target).",
     "input_schema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "click", "description": "Click an element by CSS selector or exact visible text.",
     "input_schema": {"type": "object", "properties": {
         "selector": {"type": "string", "description": "CSS selector, or text=Exact label"}},
         "required": ["selector"]}},
    {"name": "type_text", "description": "Click a field and type into it.",
     "input_schema": {"type": "object", "properties": {
         "selector": {"type": "string"}, "text": {"type": "string"}},
         "required": ["selector", "text"]}},
    {"name": "press", "description": "Press a key (Enter, Escape, Tab).",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}},
    {"name": "scroll", "description": "Scroll the page by dy pixels (negative scrolls up).",
     "input_schema": {"type": "object", "properties": {"dy": {"type": "number"}}, "required": ["dy"]}},
    {"name": "file_finding", "description": "File a confirmed finding. Tap evidence attaches automatically.",
     "input_schema": {"type": "object", "properties": {
         "severity": {"type": "string", "enum": ["blocker", "major", "minor", "nit"]},
         "title": {"type": "string"},
         "expected": {"type": "string"},
         "actual": {"type": "string"},
         "repro": {"type": "array", "items": {"type": "string"}}},
         "required": ["severity", "title", "expected", "actual", "repro"]}},
    {"name": "finish", "description": "End the session with a verdict.",
     "input_schema": {"type": "object", "properties": {
         "verdict": {"type": "string"},
         "covered": {"type": "array", "items": {"type": "string"}},
         "not_covered": {"type": "array", "items": {"type": "string"}}},
         "required": ["verdict", "covered"]}},
]


def _evidence_tail(out_dir: Path, seconds: float = 45.0) -> list[dict]:
    """Recent tap evidence from the live events stream."""
    p = out_dir / "events.jsonl"
    if not p.exists():
        return []
    cutoff = time.time() - seconds
    out = []
    for line in p.read_text().splitlines()[-200:]:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("at", 0) >= cutoff and e.get("kind") != "navigated":
            out.append(e)
    return out[-12:]


def run_qa(url: str, charter: str, session_id: str) -> dict:
    import anthropic
    from playwright.sync_api import sync_playwright

    out = ROOT / "data" / "watch" / session_id
    py = str(ROOT / ".venv" / "bin" / "python")
    watch = subprocess.Popen(
        [py, "-m", "runner.watch", url, "--out", str(out), "--duration", "900",
         "--title", f"QA session: {re.sub('https?://', '', url)[:40]}",
         "--notes", charter[:280]],
        cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    time.sleep(7)

    client = anthropic.Anthropic(api_key=_api_key())
    findings: list[dict] = []
    outcome: dict = {}

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp("http://localhost:9223")
        ctx = browser.contexts[0]
        page = next((pg for pg in ctx.pages if url.rstrip("/") in pg.url), None) or ctx.new_page()
        page.goto(url, wait_until="load")
        page.wait_for_timeout(1500)

        def shot() -> list:
            img = Image.open(io.BytesIO(page.screenshot())).convert("RGB")
            img = img.resize((SHOT_W, round(img.height * SHOT_W / img.width)))
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=80)
            return [
                {"type": "text", "text": f"url: {page.url}\ntitle: {page.title()}"},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(buf.getvalue()).decode()}},
            ]

        def glide_click(sel: str) -> str:
            loc = (page.get_by_text(sel[5:], exact=True).first
                   if sel.startswith("text=") else page.locator(sel).first)
            loc.wait_for(state="visible", timeout=5000)
            box = loc.bounding_box()
            if not box:
                return "element has no box"
            page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, steps=14)
            page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            page.wait_for_timeout(900)
            return "clicked"

        messages: list = [{"role": "user", "content": [
            {"type": "text", "text": f"Charter: {charter}\nTarget: {url}\nThe opening screen:"},
            *shot(),
        ]}]
        agent_log = (out / "agent.jsonl").open("a")

        def prune_images(keep: int = 2) -> None:
            # Every call re-sends the whole history; without pruning a 40-call
            # session re-uploads 30+ screenshots per call (quadratic tokens —
            # this burned most of one day's credit budget). Keep the newest
            # `keep` images; older ones become a stub.
            seen = 0

            def visit(lst: list) -> None:
                nonlocal seen
                for i, part in enumerate(lst):
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "image":
                        seen += 1
                        if seen > keep:
                            lst[i] = {"type": "text",
                                      "text": "[earlier screenshot removed]"}
                    elif isinstance(part.get("content"), list):
                        visit(part["content"])

            for msg in reversed(messages):
                if isinstance(msg.get("content"), list):
                    visit(msg["content"])

        done = False
        for _ in range(MAX_CALLS):
            prune_images()
            try:
                resp = client.messages.create(
                    model=MODEL, max_tokens=3000, system=QA_SYSTEM,
                    tools=TOOLS, messages=messages,
                )
            except Exception as exc:  # noqa: BLE001 — API died; save what we have
                outcome.setdefault(
                    "verdict",
                    f"Session aborted early: API error ({str(exc)[:160]}). "
                    "Findings above were filed before the abort.",
                )
                print(f"[qa] aborted: {str(exc)[:200]}", flush=True)
                break
            messages.append({"role": "assistant", "content": resp.content})
            calls = [b for b in resp.content if b.type == "tool_use"]
            if not calls:
                break
            results = []
            for call in calls:
                agent_log.write(json.dumps({"at": time.time(), "tool": call.name,
                                            "input": call.input}) + "\n")
                agent_log.flush()
                try:
                    if call.name == "look":
                        content = shot()
                    elif call.name == "goto":
                        page.goto(call.input["url"], wait_until="load")
                        page.wait_for_timeout(1000)
                        content = shot()
                    elif call.name == "click":
                        note = glide_click(call.input["selector"])
                        content = [{"type": "text", "text": note}, *shot()]
                    elif call.name == "type_text":
                        glide_click(call.input["selector"])
                        page.keyboard.type(call.input["text"], delay=35)
                        page.wait_for_timeout(400)
                        content = shot()
                    elif call.name == "press":
                        page.keyboard.press(call.input["key"])
                        page.wait_for_timeout(700)
                        content = shot()
                    elif call.name == "scroll":
                        dy = float(call.input["dy"])
                        steps = max(int(abs(dy) // 160), 1)
                        for _ in range(steps):
                            page.mouse.wheel(0, dy / steps)
                            page.wait_for_timeout(80)
                        content = shot()
                    elif call.name == "file_finding":
                        f = dict(call.input)
                        f["at"] = time.time()
                        f["url"] = page.url
                        f["evidence"] = _evidence_tail(out)
                        findings.append(f)
                        print(f"[qa] finding ({f['severity']}): {f['title']}", flush=True)
                        content = f"finding #{len(findings)} filed with {len(f['evidence'])} evidence items"
                    elif call.name == "finish":
                        outcome = {"verdict": call.input.get("verdict", ""),
                                   "covered": call.input.get("covered", []),
                                   "not_covered": call.input.get("not_covered", [])}
                        done = True
                        content = "session ended"
                    else:
                        content = f"unknown tool {call.name}"
                except Exception as exc:  # noqa: BLE001 — report to the agent, keep going
                    content = f"tool error: {str(exc)[:300]}"
                results.append({"type": "tool_result", "tool_use_id": call.id, "content": content})
            messages.append({"role": "user", "content": results})
            if done:
                break
        browser.close()

    # Findings first: the film render of a long session can take minutes,
    # and a render problem must never cost the report (qa-dashboard-2 lost
    # its verdict to a 300 s wait).
    report = {"charter": charter, "findings": findings, **outcome}
    (out / "findings.json").write_text(json.dumps(report, indent=1))
    print(f"[qa] {len(findings)} finding(s); verdict: {outcome.get('verdict', '')[:160]}", flush=True)
    (out / "stop").touch()
    try:
        watch.wait(timeout=1200)
    except subprocess.TimeoutExpired:
        print("[qa] watch render did not finish in 1200 s — killed", flush=True)
        watch.kill()
        watch.wait(timeout=30)
    subprocess.run([str(ROOT / "bin" / "qa"), "push", str(out)], cwd=ROOT, timeout=600)
    return report


def main() -> None:
    ap = argparse.ArgumentParser(prog="qa agent")
    ap.add_argument("url")
    ap.add_argument("--charter", required=True)
    ap.add_argument("--id", default=None)
    args = ap.parse_args()
    sid = args.id or "qa-" + re.sub(r"[^a-z0-9]+", "-", args.url.split("//")[-1].lower())[:20].strip("-")
    run_qa(args.url, args.charter, sid)


if __name__ == "__main__":
    main()
