"""Planner — the smart pass that runs before the browser agent.

One fetch of the target, one Claude call, two products (docs/SESSIONS.md):
  1. static_findings — issues provable from fetched text (dead links, typos,
     wrong MIME types, missing pages). Born verified; the browser agent and
     verifier skip them.
  2. missions — a risk-ordered mission list that becomes the browser charter,
     so browser steps go where browsers matter.

The fetch is hard-restricted in code to the run's allowlist (GET only, no
credentials) — the StaticDriver blast-radius guard from VISION.md. Degrades
gracefully: no ANTHROPIC_API_KEY, an SDK error, or a fetch failure returns an
empty plan and the run proceeds as a plain browser session.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

MODEL = "claude-opus-4-8"
UA = "qa-agent-planner/0.1 (+https://qa-agent.local)"

# One fetch of each page, bounded so a huge asset can't blow up the prompt.
MAX_PAGE_BYTES = 400_000
MAX_PAGES = 6
FETCH_TIMEOUT = 15

PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "static_findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string"},
                    "severity": {"type": "string", "enum": ["blocker", "major", "minor", "nit"]},
                    "category": {"type": "string", "enum": ["functional", "visual", "copy", "ux", "perf", "a11y", "console"]},
                    "expected": {"type": "string"},
                    "actual": {"type": "string"},
                    "url": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["title", "severity", "category", "expected", "actual", "url", "evidence"],
            },
        },
        "missions": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "name": {"type": "string"},
                    "why": {"type": "string"},
                    "tours": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["name", "why", "tours"],
            },
        },
        "surface_notes": {"type": "string"},
    },
    "required": ["static_findings", "missions", "surface_notes"],
}

PLANNER_SYSTEM = """You are the planning stage of an exploratory QA system. You
are given a product owner's charter and the fetched HTML/text of a target site.
You do TWO jobs and nothing else.

1. static_findings — issues you can PROVE from the fetched text alone, with the
   exact evidence quoted. Only what the text proves: dead/misspelled links,
   typos and grammar in visible copy, wrong MIME types, malformed values,
   missing pages (a link whose target you were told 404s), placeholder/TODO
   text, stale years or versions, contradictory claims. Do NOT guess about
   rendering, behavior, or anything requiring a browser — that is the browser
   agent's job. Every finding's `evidence` must quote the exact offending
   string or state the exact status code. If you cannot prove it from the
   text, do not file it.

2. missions — a short, risk-ORDERED list (max 6) of bounded testing missions
   for the browser agent, covering what static analysis cannot: forms,
   interactive widgets, rendering, auth flows, multi-step journeys. Each
   mission: a one-line name, a one-line `why` (the risk), and at most two
   tours from this set: money (walk a paid/primary flow end to end),
   garbage-collector (click every control on a screen once), saboteur (deny
   the app what it needs: offline, refresh mid-action, double-submit),
   fedex (follow one piece of data across create/list/search/delete), state
   (empty/loading/error/ideal states, viewport extremes), keyboard (tab through
   the primary flow). Do not assign missions for things static analysis already
   covered.

surface_notes MUST OPEN WITH THE PRODUCT'S OBJECT MODEL — the core nouns the
user works with and how they relate ("You create Applications; each Application
has its own feedback inbox and install widget"). Name any CONFUSABLE surfaces
so the browser agent tests the right one and does not mistake correct behavior
for a bug: e.g. a product's OWN dogfood feedback/support widget vs. the feedback
the user's own object collects; a demo/sandbox account vs. a real one; a preview
vs. the live artifact. Getting the object model wrong is a top failure mode —
the agent exercises the wrong feature, then reports correct behavior as broken.

Write plainly. No preamble."""


def _origin(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url)
        return f"{p.scheme}://{p.netloc}".lower()
    except ValueError:
        return ""


def _fetch(url: str, allowed: set[str]) -> tuple[str, str] | None:
    """GET one page if its origin is allowlisted. Returns (final_url, text)."""
    if _origin(url) not in allowed:
        return None
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA}, method="GET")
        with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as r:
            raw = r.read(MAX_PAGE_BYTES)
            return (r.geturl(), raw.decode("utf-8", "replace"))
    except (urllib.error.URLError, ValueError, TimeoutError) as e:
        return (url, f"[fetch failed: {e}]")


def _discover(base_url: str, html: str, allowed: set[str], limit: int) -> list[str]:
    """Same-allowlist hrefs found in the landing HTML, deduped, capped."""
    import re

    out: list[str] = []
    seen = {base_url}
    for m in re.finditer(r'href=["\']([^"\'#]+)', html):
        href = m.group(1).strip()
        full = urllib.parse.urljoin(base_url, href)
        if full in seen or _origin(full) not in allowed:
            continue
        if full.rsplit(".", 1)[-1].lower() in ("png", "jpg", "jpeg", "gif", "svg", "css", "js", "ico", "woff", "woff2"):
            continue
        seen.add(full)
        out.append(full)
        if len(out) >= limit:
            break
    return out


def plan(target_url: str, charter: str, allowed_origins: list[str]) -> dict:
    """Run the static pass. Returns {static_findings, missions, surface_notes}
    or an empty plan on any failure (the run then proceeds browser-only)."""
    import os

    if not os.environ.get("ANTHROPIC_API_KEY"):
        return {"static_findings": [], "missions": [], "surface_notes": ""}

    allowed = {o.lower().rstrip("/") for o in ([_origin(target_url)] + list(allowed_origins)) if o}

    landing = _fetch(target_url, allowed)
    if not landing:
        return {"static_findings": [], "missions": [], "surface_notes": ""}
    pages = [landing]
    for u in _discover(landing[0], landing[1], allowed, MAX_PAGES - 1):
        got = _fetch(u, allowed)
        if got:
            pages.append(got)

    corpus = "\n\n".join(
        f"===== PAGE: {u} =====\n{text[:MAX_PAGE_BYTES // MAX_PAGES]}" for (u, text) in pages
    )
    user = (
        f"Charter from the product owner:\n{charter}\n\n"
        f"Fetched pages ({len(pages)}):\n{corpus}\n\n"
        "Produce static_findings, missions, and surface_notes."
    )

    try:
        import anthropic

        client = anthropic.Anthropic()
        resp = client.messages.create(
            model=MODEL,
            max_tokens=8000,
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": PLAN_SCHEMA}},
            system=PLANNER_SYSTEM,
            messages=[{"role": "user", "content": user}],
        )
        if resp.stop_reason == "refusal":
            print("[planner] refused — proceeding browser-only", file=sys.stderr, flush=True)
            return {"static_findings": [], "missions": [], "surface_notes": ""}
        text = next((b.text for b in resp.content if b.type == "text"), "")
        out = json.loads(text)
        print(
            f"[planner] {len(pages)} pages, {len(out.get('static_findings', []))} static findings, "
            f"{len(out.get('missions', []))} missions, {resp.usage.input_tokens}+{resp.usage.output_tokens} tok",
            file=sys.stderr, flush=True,
        )
        out.setdefault("static_findings", [])
        out.setdefault("missions", [])
        out.setdefault("surface_notes", "")
        return out
    except Exception as exc:  # noqa: BLE001 — degrade to browser-only, never crash the run
        print(f"[planner] error, proceeding browser-only: {str(exc)[:160]}", file=sys.stderr, flush=True)
        return {"static_findings": [], "missions": [], "surface_notes": ""}


def missions_to_charter(charter: str, missions: list[dict], surface_notes: str) -> str:
    """Fold the mission list into the browser charter as numbered missions."""
    if not missions:
        return charter
    lines = [charter.strip(), "", "Missions (work in order; call mission_update as you start and finish each):"]
    for i, m in enumerate(missions, 1):
        tours = ", ".join(m.get("tours", []))
        why = m.get("why", "")
        lines.append(f"{i}. {m.get('name', 'mission')}" + (f" — {why}" if why else "") + (f" [tours: {tours}]" if tours else ""))
    if surface_notes:
        lines += ["", f"Surface notes from a static pass: {surface_notes}"]
    lines += [
        "",
        "A separate static pass already filed the text-only issues (typos, dead links, wrong values). "
        "Do NOT re-file those — spend your steps on behavior, rendering, forms, and flows.",
    ]
    return "\n".join(lines)
