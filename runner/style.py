"""De-slop lint for user-facing strings (docs/WRITING.md, mechanical subset).

The driver that writes titles, notes, and chapter labels is usually the
USER'S coding agent, running any model. The skill carries the writing
rules, but instructions degrade with the host model; these checks are the
deterministic floor. Warnings, not rejections: the film still renders,
the driver sees what to fix and can re-run.
"""

from __future__ import annotations

import re

_PATTERNS: list[tuple[str, str]] = [
    (r"—", "em dash as connector; use a period or a comma"),
    (r"(?i)\bnot just\b", '"not just X, Y" framing; state the positive directly'),
    (r"(?i), not (a |an |the |your |for )?[a-z]", '"X, not Y" contrastive negation; state the positive'),
    (r"(?i), never (a |an |the )?[a-z]", '"X, never Y" contrastive; say what it does instead'),
    (r"(?i)\bmore than (just )?a\b", '"more than just" framing; say what it is'),
    (r"(?i)\bwhether you'?re\b", '"whether you\'re" opener; name the actual case'),
    (r"(?i)that'?s where \w+ comes in", "cut the '[X] comes in' pivot"),
    (r"(?i)\bisn'?t [^.!?]{1,40}[.!?] +it'?s\b", "setup/reversal punchline; one plain sentence"),
    (r"(?i)\b(genuinely|truly|effortless(ly)?|seamless(ly)?|supercharge[ds]?|game.chang\w+|blazing(ly)? fast)\b",
     "hype/filler word; state what it does"),
    (r"\.\.\.|…", "triple-dot drama; end the sentence"),
    (r"!", "exclamation mark; the fact carries the emphasis"),
    # Comparison scaffolding: defending the product against an
    # alternative nobody raised (owner's content pass, 2026-08-22).
    (r"(?i)\binstead of\b", '"instead of X" scaffolding; state the positive'),
    (r"(?i)\brather than\b", '"rather than" scaffolding; state the positive'),
    (r"(?i)\bwithout having to\b", '"without having to" scaffolding; say what happens'),
    (r"(?i)\bno more \w+ing\b", '"no more X" framing; say what it does'),
    # Reader-agency flattery: handing the reader a steering wheel as
    # synthetic warmth ("your feedback decides what ships next").
    (r"(?i)\byour (feedback|input|voice|ideas?) (decides?|shapes?|drives?|guides?|powers?)\b",
     "reader-agency flattery; state what the company does"),
    (r"(?i)\byou'?re in (control|the driver'?s seat)\b",
     "reader-agency flattery; state what the company does"),
    # Status words assert a quality in place of showing one.
    (r"(?i)\b(at the frontier|world.class|best.in.class|cutting.edge|state of the art)\b",
     "status claim; show the quality or drop it"),
    (r"(?i)\bmaximum (context|speed|clarity|value)\b", "vague superlative; give the number or the fact"),
]


def warnings(text: str, *, what: str = "text") -> list[str]:
    out = []
    for pat, why in _PATTERNS:
        m = re.search(pat, text)
        if m:
            out.append(f"[style] {what}: {why} ({m.group(0)[:30]!r})")
    if what == "title" and len(text) > 70:
        out.append(f"[style] title: {len(text)} chars; changelog lines fit in 70")
    if what == "notes" and len(re.findall(r"[.!?](?: |$)", text)) > 3:
        out.append("[style] notes: more than 3 sentences; keep 3 factual ones")
    return out


def check(text: str, *, what: str = "text") -> None:
    """Print warnings to stderr; never blocks."""
    import sys

    for w in warnings(text, what=what):
        print(w, file=sys.stderr, flush=True)
