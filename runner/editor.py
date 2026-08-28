"""The editor: an agent with tools iterates on the motion render.

Unlike the director's single blind critique, the editor SEES the actual
render: it pulls frames at any film time at full resolution, edits the
script, re-renders (HyperFrames, deterministic), and repeats until the
cut passes the grammar or the budget runs out (3 renders, 14 tool calls).

  .venv/bin/python -m runner.editor data/watch/<session>
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

from runner.director import MODEL, SCRIPT_SCHEMA, _api_key
from runner import hf

MAX_RENDERS = 3
MAX_CALLS = 22
FRAME_W = 1280

EDITOR_SYSTEM = """You are the editor of a short product motion video. The
composition was rendered from a shot script you can edit. Iterate until the
cut is right, then finish.

Judge against this grammar (measured from Linear, Raycast, Vercel, Arc,
Screen Studio, Stripe):
- No text over product UI; marketing lines live on separate paper cards.
- A card announces the NEXT beat, and that beat must show what the card
  claims. Cards make distinct claims; copy is factual, 6 words or fewer,
  no contrastive negation, no slogans, no em dashes.
- Camera: wide by default; zoom (1.5 or 2.0) only onto a motivated subject;
  never two tight beats back to back; every move settles before a cut.
- Motion: scroll beats must span a real scroll range (they render as smooth
  glides); a beat with no motion and no subject is dead weight, cut it.
- Rhythm: 2.5-5 s per beat, one breath before cuts, total 20-40 s.

Method: view frames where problems are likely (beat boundaries, card
moments, mid-scroll). Diagnose precisely, edit the script once with ALL
fixes, re-render, verify the fix landed. Budget: 3 renders total. Verify a fix
with at most 2 views, then call finish immediately; never spend calls on
extra confirmation. When the cut passes, call finish with approved=true and
2-3 sentences of notes."""

TOOLS = [
    {
        "name": "view",
        "description": "Frames from the CURRENT render at the given film times (seconds). Up to 5 per call.",
        "input_schema": {
            "type": "object",
            "properties": {"times": {"type": "array", "items": {"type": "number"}, "maxItems": 5}},
            "required": ["times"],
        },
    },
    {
        "name": "get_script",
        "description": "The current shot script JSON.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "edit_script",
        "description": "Replace the shot script with a revised full script (same schema as the director's).",
        "input_schema": {"type": "object", "properties": {"script": SCRIPT_SCHEMA}, "required": ["script"]},
    },
    {
        "name": "render",
        "description": "Re-render the current script. Returns the new film duration. Costs ~90s; budget 3 total.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "finish",
        "description": "End the edit session.",
        "input_schema": {
            "type": "object",
            "properties": {"approved": {"type": "boolean"}, "notes": {"type": "string"}},
            "required": ["approved", "notes"],
        },
    },
]


def _frame_at(video: Path, t: float) -> bytes | None:
    from runner.demo import _ffmpeg

    ff = _ffmpeg()
    with tempfile.TemporaryDirectory() as td:
        fp = Path(td) / "f.png"
        subprocess.run(
            [ff, "-y", "-ss", f"{max(t, 0):.2f}", "-i", str(video), "-frames:v", "1", str(fp)],
            capture_output=True, timeout=60,
        )
        if not fp.exists():
            return None
        img = Image.open(fp).convert("RGB")
        img = img.resize((FRAME_W, round(img.height * FRAME_W / img.width)))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=82)
        return buf.getvalue()


def edit(session_dir: str | Path) -> dict:
    import anthropic

    d = Path(session_dir)
    video = d / "demo.mp4"
    if not video.exists():
        hf.render_hf(d)
    client = anthropic.Anthropic(api_key=_api_key())

    renders = 1  # the baseline render exists
    dirty = False
    messages: list = [{
        "role": "user",
        "content": (
            f"Session: {json.loads((d / 'manifest.json').read_text()).get('title', '')}. "
            f"The baseline render exists. Script:\n"
            + (d / "script.json").read_text()
            + "\nStart by viewing the moments most likely to be wrong."
        ),
    }]

    for _ in range(MAX_CALLS):
        resp = client.messages.create(
            model=MODEL, max_tokens=4000, system=EDITOR_SYSTEM,
            tools=TOOLS, messages=messages,
        )
        messages.append({"role": "assistant", "content": resp.content})
        calls = [b for b in resp.content if b.type == "tool_use"]
        if not calls:
            break
        results = []
        outcome = None
        for call in calls:
            if call.name == "view":
                content = []
                for t in list(call.input.get("times", []))[:5]:
                    jpg = _frame_at(video, float(t))
                    if jpg:
                        content.append({"type": "text", "text": f"film t={t:.1f}s:"})
                        content.append({
                            "type": "image",
                            "source": {"type": "base64", "media_type": "image/jpeg",
                                       "data": base64.b64encode(jpg).decode()},
                        })
                results.append({"type": "tool_result", "tool_use_id": call.id,
                                "content": content or "no frame"})
            elif call.name == "get_script":
                results.append({"type": "tool_result", "tool_use_id": call.id,
                                "content": (d / "script.json").read_text()})
            elif call.name == "edit_script":
                script = call.input.get("script", {})
                if script.get("beats"):
                    (d / "script.json").write_text(json.dumps(script, indent=1))
                    dirty = True
                    results.append({"type": "tool_result", "tool_use_id": call.id,
                                    "content": "script saved"})
                else:
                    results.append({"type": "tool_result", "tool_use_id": call.id,
                                    "content": "rejected: no beats", "is_error": True})
            elif call.name == "render":
                if renders >= MAX_RENDERS:
                    results.append({"type": "tool_result", "tool_use_id": call.id,
                                    "content": "render budget exhausted; finish now",
                                    "is_error": True})
                elif not dirty:
                    results.append({"type": "tool_result", "tool_use_id": call.id,
                                    "content": "script unchanged since last render"})
                else:
                    hf.render_hf(d)
                    renders += 1
                    dirty = False
                    results.append({"type": "tool_result", "tool_use_id": call.id,
                                    "content": f"rendered ({renders}/{MAX_RENDERS})"})
            elif call.name == "finish":
                outcome = {"approved": bool(call.input.get("approved")),
                           "notes": str(call.input.get("notes", "")), "renders": renders}
                results.append({"type": "tool_result", "tool_use_id": call.id,
                                "content": "done"})
        messages.append({"role": "user", "content": results})
        if outcome:
            print(f"[editor] {'approved' if outcome['approved'] else 'NOT approved'} "
                  f"after {renders} render(s): {outcome['notes'][:200]}", flush=True)
            (d / "editor.json").write_text(json.dumps(outcome, indent=1))
            return outcome
    outcome = {"approved": False, "notes": "budget exhausted", "renders": renders}
    (d / "editor.json").write_text(json.dumps(outcome, indent=1))
    print("[editor] budget exhausted without finish", flush=True)
    return outcome


if __name__ == "__main__":
    print(json.dumps(edit(sys.argv[1]), indent=1))
