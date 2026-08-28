---
name: record-demo
description: Record a filmed demo or QA session of a web app with the questline recorder. Use after building or changing a UI feature, when the user asks for a demo video, a product tour, a session film, or a PR with proof. The harness films from outside; the driver cannot edit the record.
---

# Recording with questline

Film any page the project runs and get a link your workspace can open:

    qa film <url> --brief "<one line on what changed>"

The questline fleet loads the page, films a read-through, and returns a
watch link in about 2 minutes. The first run opens a browser once so the
human can approve this machine; that click is theirs, so wait for it
rather than signing in yourself. The command prints the watch link and
saves the film as an animated image.

Name every thing you changed with its own `--show`, up to 8. The film
plays a beat for each: it goes to the page, puts the cursor on the
thing, and holds long enough to read it. A path inside a shot sends
that beat to another page.

    qa film <url> --brief "Drop 4: billing" \
      --show "Bulk export button on /settings" \
      --show "invoice total on /invoices"

Changed one button? One `--show`. Touched five things? Five, and each
becomes a chapter. A shot the page cannot match is named "(not found)"
in the chapters, so check them before you reply. Without `--show` the
recorder guesses from the brief, which is worse.

Film after you change the UI, before you hand the work back. Put the
image file and the watch link in your reply. Chat surfaces embed a
local image and will not embed a video.

## Local mode: apps behind a login

`qa film` reaches deployed addresses, preview URLs, and anything this
machine serves on a port, localhost included. Only a page behind a
login uses the local recorder, which films an invisible headless
Chrome on port 9223 on this machine. You drive that Chrome; the
harness captures frames, inputs, console, and network. It needs
`curl -fsSL https://app.questline.ai/install.sh | sh -s -- --local`
once.

1. Start the recorder:
   `qa watch <url> --out data/watch/<slug> --title "<changelog title>" --notes "<3 factual sentences max>"`
2. Wait 6 s, then drive Chrome on port 9223 with Playwright:
   `connect_over_cdp("http://localhost:9223")`. Move the mouse with
   `steps=20+` so the cursor track is smooth. Name sections for chapter
   cards: `page.evaluate("__qaMark && __qaMark('Sessions list')")`.
   Mark BEFORE the click or navigation that changes the screen: the
   card introduces the section; a mark after the switch captions it
   late.
   Navigate with `page.evaluate("location.href = '<url>'")`, never
   `page.goto`: a second client's goto on this Chrome kills wheel
   scrolling for that tab (CLAUDE.md, motion forensics 2026-08-26).
   The recorder already opened the start URL; do not re-open it.
   Direct the camera at a region (presentation films only):
   `page.evaluate("__qaZoom('label', x, y, w, h)")` with the element's
   getBoundingClientRect — the camera eases onto it for ~2.6 s.
3. Pace the film: pause 2 to 3 s after each navigation and click so the
   result is on screen, and hold 4 s or more on the final screen. The
   renderer keeps real time around activity and compresses idle time.
4. Stop: `touch data/watch/<slug>/stop`. The film renders on stop.
5. Publish: `qa push data/watch/<slug>` → https://app.questline.ai/watch/<slug>
   The session opens for the workspace only.
6. PR comment with the film inline: `qa pr data/watch/<slug>`.
   This shares the session. Anyone with the link can then watch the
   film and read its evidence, including console and network events.
   Ask the user before you post one from a private app.

## Writing rules (briefs, titles, notes, chapter labels)

Text you pass to the recorder appears on the film and the session page.
Follow these regardless of which model you are:

- Brief or title: a noun phrase or changelog line, 70 chars or fewer.
  "New: bulk export". Never a slogan, never a punchline.
- Notes: at most 3 factual sentences. What changed, where, what to look at.
- Chapter labels: 2-4 plain words naming what is on screen ("Sessions
  list"), not what it means ("A cleaner way to browse").
- Banned: em dashes as connectors, "not just X, Y", "more than just",
  "whether you're", hype words (seamless, powerful, effortless,
  supercharged, blazing), exclamation marks, triple dots.
- The recorder lints these and prints [style] warnings. Fix and re-run;
  a warned title ships only if the user says so.

## Rules

- Film the URL the change shipped to. A placeholder page proves nothing.
- Every video subject gets a NEW recording and a new session id. Never
  re-edit an existing session's video for a new purpose.
- Demo staging (temporary DOM edits for nicer data) is allowed only in the
  demo register, through page.evaluate, and it never persists.
- QA films are evidence: no staging, ever, and the exact render — set
  QA_FILM_STYLE=evidence for the take (presentation is the default
  style for demos).
- Do not submit forms that create, change, or delete server data unless
  the user granted it.
