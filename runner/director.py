"""The director: turns a recording into a motion-video shot script.

Claude reads the session (event log summary + keyframe images) and writes
the script the demo renderer executes: beats with camera regions, short
marketing lines in the de-slop register, pacing, and transitions. After a
render, `critique` reviews the contact sheet once and either approves or
returns a revised script. No API key → heuristic fallback from marks.

  .venv/bin/python -m runner.director data/watch/<session>   # writes script.json
"""

from __future__ import annotations

import base64
import io
import json
import sys
from pathlib import Path

from PIL import Image

MODEL = "claude-opus-4-8"
MAX_KEYFRAMES = 8
KEYFRAME_W = 1120

SCRIPT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["audience", "intro_line", "outro_line", "beats"],
    "properties": {
        "audience": {"type": "string", "description": "who this speaks to, generic (no role names)"},
        "intro_line": {"type": "string", "description": "value line for the intro card, <= 8 words"},
        "outro_line": {"type": "string", "description": "closing line for the outro card, <= 8 words"},
        "beats": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["label", "t_start", "t_end", "camera", "line", "text_style", "speed", "transition_in"],
                "properties": {
                    "label": {"type": "string"},
                    "t_start": {"type": "number", "description": "seconds from session start"},
                    "t_end": {"type": "number"},
                    "camera": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["mode", "zoom", "region"],
                        "properties": {
                            "mode": {"type": "string", "enum": ["wide", "region", "card"]},
                            "zoom": {"type": "number", "description": "1.0 wide .. 1.8 tight"},
                            "region": {
                                "type": "array",
                                "items": {"type": "number"},
                                "description": "exactly four numbers, fractional [x, y, w, h] of the frame to feature; [0,0,1,1] when wide",
                            },
                        },
                    },
                    "line": {"type": "string", "description": "overlay text <= 6 words, factual, no hype; empty for none"},
                    "text_style": {"type": "string", "enum": ["typed", "fade", "none"]},
                    "speed": {"type": "number", "description": "source-time multiplier; 1.0 real, up to 2.0 over travel"},
                    "transition_in": {"type": "string", "enum": ["cut", "dissolve"]},
                },
            },
        },
    },
}

DIRECTOR_SYSTEM = """You are directing a 20-40 second marketing motion video cut
from a real screen recording. You receive the session's event log and keyframe
images with their timestamps.

Shot structure (the grammar):
- 4-7 beats: HOOK (the most compelling moment or the opening screen, wide),
  ESTABLISH (wide, where we are), 1-3 ACTION beats (one user intention each:
  a click chain ending in one visible result), PAYOFF (the outcome), and the
  outro is a card handled by the renderer. COLD OPEN: the first beat is the
  product itself; the intro_line types over it. No title card at the start.
- Beat durations come from your t_start/t_end choices: 2.5-5 s of source per
  beat. Skip dead time, half-painted screens, and janky moments you can see
  in the frames. One beat = one intention; never two results in one beat.

Camera:
- Exactly three zoom levels: 1.0 (wide), 1.5 (a panel or form with context),
  2.0 (one control, row, or value). Nothing in between.
- Mode "region" with a fractional box around what the line names; the box
  must include the whole element plus margin. Mode "wide" = region [0,0,1,1],
  zoom 1.0 for HOOK, ESTABLISH, PAYOFF, and any navigation.
- The video must breathe: at least two wide beats, never two tight (2.0)
  beats back to back.

Transitions: "cut" between UI shots (the default). "dissolve" only for a
register change or a time skip. Never dissolve between two similar UI views.

Text (the playbook rule, measured across Linear, Raycast, Vercel, Screen
Studio, Arc, Stripe: 6 of 6 films do this): NO text over product UI. UI
beats carry line "" and let the product's own labels name things; when a
beat needs a name, choose a source moment where the UI shows it (a heading,
a tooltip, a button). Marketing lines live on SEPARATE card beats: mode
"card", where the line renders on a solid paper card between UI shots.
Use 1-3 card beats (they replace chapter announcements; 1.5-2.5 s each,
t_start = t_end = the boundary moment). Lines: 6 words or fewer, factual,
present tense. No hype adjectives, no exclamation marks, no em dashes.

Motivated camera (Linear's rule): the camera zooms only when the beat's
subject gives it a reason, onto exactly that subject; otherwise it stays
wide and lets the cursor act.

Sequencing rules:
- A card announces the NEXT beat; the very next beat must SHOW what the
  card claims. Never place a card before a beat that lacks the motion or
  the subject the card names.
- Beats that show movement must span a whole SCROLL range from the event
  log, never the gap between two of them.
- Each card makes a distinct claim; no two cards near the same theme.
- Card copy bans, on top of the register rules: contrastive negation
  ("X, not Y", "not X"), rhymes, and slogans. State the fact.

Pacing: speed 1.0 where the viewer reads or watches an action land; up to
2.0 across travel and repetitive typing; never fast over a fresh paint.

Audience: generic (people who ship software, teams that demo products).
Never invent role names. intro_line and outro_line state the capability in
value terms, 8 words or fewer, same register.
Return ONLY the JSON."""

CRITIQUE_SYSTEM = """You directed a motion video; this contact sheet samples the
final render evenly. Review it as a viewer:
- Is every overlay line readable and placed over a frame that shows what it names?
- Does any cell show a half-painted page, a blank region, or a camera framing
  that cuts off the subject?
- Does the pacing read (no beat that flashes, no beat that drags)?
If the render is good, return {"approved": true, "notes": "..."}.
If not, return {"approved": false, "notes": "...", "script": <full revised script
in the same schema, adjusting only what the sheet shows to be wrong>}."""


def _keyframes(session_dir: Path, man: dict) -> list[tuple[float, bytes]]:
    """Up to MAX_KEYFRAMES distinct stills spread across the session, as JPEG."""
    frames = man["frames"]
    if not frames:
        return []
    step = max(1, len(frames) // MAX_KEYFRAMES)
    picked = frames[::step][:MAX_KEYFRAMES]
    out = []
    for fr in picked:
        p = session_dir / "frames" / fr["file"]
        try:
            img = Image.open(p).convert("RGB")
        except OSError:
            continue
        img = img.resize((KEYFRAME_W, round(img.height * KEYFRAME_W / img.width)))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        out.append((fr["at"] - man["started_at"], buf.getvalue()))
    return out


def _event_summary(man: dict) -> str:
    t0 = man["started_at"]
    lines = [
        f"title: {man.get('title', '')}",
        f"notes: {man.get('notes', '')}",
        f"url: {man.get('url', '')}",
        f"duration: {man['ended_at'] - t0:.1f}s",
        "events:",
    ]
    scroll_burst: list[tuple[float, float]] = []
    for e in man["events"]:
        rel = e["at"] - t0
        if e.get("kind") == "input" and e.get("k") == "s":
            if scroll_burst and rel - scroll_burst[-1][0] > 1.2:
                a, b = scroll_burst[0], scroll_burst[-1]
                lines.append(
                    f"  {a[0]:5.1f}-{b[0]:.1f}s SCROLL y {a[1]:.0f} -> {b[1]:.0f}"
                    " (motion happens HERE; a beat showing scrolling must span this)"
                )
                scroll_burst = []
            scroll_burst.append((rel, float(e.get("y", 0))))
            continue
        if e.get("kind") == "navigated":
            lines.append(f"  {rel:5.1f}s nav {e.get('url', '')[:80]}")
        elif e.get("kind") == "input" and e.get("k") == "c":
            lines.append(f"  {rel:5.1f}s click {e.get('el', '')} {e.get('txt', '')[:30]}")
        elif e.get("kind") == "input" and e.get("k") == "g":
            lines.append(f"  {rel:5.1f}s mark  {e.get('label', '')}")
    if scroll_burst:
        a, b = scroll_burst[0], scroll_burst[-1]
        lines.append(
            f"  {a[0]:5.1f}-{b[0]:.1f}s SCROLL y {a[1]:.0f} -> {b[1]:.0f}"
            " (motion happens HERE; a beat showing scrolling must span this)"
        )
    return "\n".join(lines[:90])


def _fallback_script(man: dict) -> dict:
    """No API: beats from marks (or thirds), wide camera, no overlay lines."""
    t0 = man["started_at"]
    dur = man["ended_at"] - t0
    marks = [
        (e["at"] - t0, e.get("label", ""))
        for e in man["events"]
        if e.get("kind") == "input" and e.get("k") == "g"
    ]
    cuts = [m[0] for m in marks] or [dur / 3, 2 * dur / 3]
    bounds = [0.0] + cuts + [dur]
    beats = []
    for i in range(len(bounds) - 1):
        beats.append({
            "label": marks[i - 1][1] if 0 < i <= len(marks) else "open",
            "t_start": bounds[i],
            "t_end": bounds[i + 1],
            "camera": {"mode": "wide", "zoom": 1.0, "region": [0, 0, 1, 1]},
            "line": "",
            "text_style": "none",
            "speed": 1.2,
            "transition_in": "dissolve" if i else "cut",
        })
    return {
        "audience": "",
        "intro_line": man.get("title", ""),
        "outro_line": man.get("url", ""),
        "beats": beats,
    }


def _api_key() -> str | None:
    import os

    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        env = Path(__file__).resolve().parent.parent / ".env"
        if env.exists():
            for line in env.read_text().splitlines():
                if line.startswith("ANTHROPIC_API_KEY="):
                    key = line.split("=", 1)[1].strip()
    return key


def _call(system: str, content: list) -> dict | None:
    try:
        import anthropic

        client = anthropic.Anthropic(api_key=_api_key())
        resp = client.messages.create(
            model=MODEL,
            max_tokens=6000,
            output_config={
                "effort": "high",
                "format": {"type": "json_schema", "schema": SCRIPT_SCHEMA},
            } if system is DIRECTOR_SYSTEM else {"effort": "high"},
            system=system,
            messages=[{"role": "user", "content": content}],
        )
        if resp.stop_reason == "refusal":
            return None
        text = next((b.text for b in resp.content if b.type == "text"), "")
        start = text.find("{")
        if start < 0:
            return None
        obj, _ = json.JSONDecoder().raw_decode(text[start:])
        return obj
    except Exception as exc:  # noqa: BLE001 — the fallback script still renders
        print(f"[director] error: {str(exc)[:200]}", file=sys.stderr, flush=True)
        return None


def direct(session_dir: str | Path) -> dict:
    d = Path(session_dir)
    man = json.loads((d / "manifest.json").read_text())
    content: list = [{"type": "text", "text": _event_summary(man)}]
    sb_path = d / "storyboard.json"
    if sb_path.exists():
        content.append({"type": "text", "text": (
            "This take was PERFORMED for the following storyboard. Use its "
            "planned card lines and take order as the intent; refine beat "
            "timings and camera from the actual events and frames:\n"
            + sb_path.read_text()
        )})
    for rel, jpg in _keyframes(d, man):
        content.append({"type": "text", "text": f"keyframe at {rel:.1f}s:"})
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg",
                       "data": base64.b64encode(jpg).decode()},
        })
    script = _call(DIRECTOR_SYSTEM, content)
    if not script or not script.get("beats"):
        print("[director] fallback script (no API or refusal)", flush=True)
        script = _fallback_script(man)
    else:
        print(
            f"[director] {len(script['beats'])} beats for '{script.get('audience', '')[:40]}'",
            flush=True,
        )
    (d / "script.json").write_text(json.dumps(script, indent=1))
    return script


def critique(session_dir: str | Path) -> dict | None:
    """One review pass over the rendered contact sheet. Returns a revised
    script when the director rejects the render, else None."""
    d = Path(session_dir)
    sheet = d / "contact-demo.jpg"
    script = d / "script.json"
    if not sheet.exists() or not script.exists():
        return None
    content = [
        {"type": "text", "text": "The script you wrote:\n" + script.read_text()},
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg",
                       "data": base64.b64encode(sheet.read_bytes()).decode()},
        },
    ]
    verdict = _call(CRITIQUE_SYSTEM, content)
    if not verdict:
        return None
    if verdict.get("approved"):
        print(f"[director] approved: {str(verdict.get('notes', ''))[:100]}", flush=True)
        return None
    revised = verdict.get("script")
    if revised and revised.get("beats"):
        print(f"[director] revision: {str(verdict.get('notes', ''))[:120]}", flush=True)
        (d / "script.json").write_text(json.dumps(revised, indent=1))
        return revised
    return None


if __name__ == "__main__":
    print(json.dumps(direct(sys.argv[1]), indent=1))
