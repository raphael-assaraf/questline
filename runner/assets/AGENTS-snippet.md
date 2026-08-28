## Recording with questline

questline films a page from outside the agent process, so the driver
cannot edit the record. The film shows the cursor track and a strip of
the console and network events.

Film any page this project runs and get a link you can send. Film after
you change the UI, before you hand the work back.

1. If the `qa` command is missing, install it:
   `curl -fsSL https://app.questline.ai/install.sh | sh`
2. Film the page your change shipped to:
   `qa film <url> --brief "<one line on what changed>"`
   The url is whatever this project serves: a deployed address, a
   preview, or a local port like `localhost:3000`. The brief titles
   the film.
3. Name each thing you changed with its own `--show`. The film plays a
   beat for each: it goes to the page, puts the cursor on the thing,
   and holds long enough to read it. Write a path in the shot to send
   that beat to another page.
   `qa film <url> --brief "Drop 4: billing" --show "Bulk export button
   on /settings" --show "invoice total on /invoices"`
   Give one `--show` per change, up to 8. Changed one button? One
   `--show`. Touched five things? Five, and each becomes a chapter. A
   shot the page cannot match is named "(not found)" in the chapters,
   so check them before you reply. Without `--show` the recorder
   guesses from the brief, which is worse.
   A shot written as `drag <thing> to <thing>` plays a real drag:
   press, carry, drop, with real mouse events. Use it for boards,
   card tables, and reorder lists; you know the app's input model,
   the recorder does not.
   It fills no forms, and it drags only where a `--show` directs it.
4. Wait for the human on the first run. The command opens a browser
   once so they can approve this machine. That click is theirs, so wait
   for it rather than signing in yourself.
5. Reply with the image file the command saved and the watch link it
   printed, because chats embed images and not video.

Rules:

- questline is self-contained. Do not install other skills, extensions,
  or packages for it.
- Film the URL your change shipped to. A placeholder page proves
  nothing.
- Verify the flow works before you film. Re-film a failed take.
- Every subject gets a new film and a new session id.
- QA films are evidence. Do not stage the DOM in them.
- Do not submit forms that create, change, or delete server data
  unless the user grants it.
- Briefs and titles are noun phrases or changelog lines
  ("New: bulk export"). No slogans, no hype words.

## Films as an editor tool (MCP)

`qa mcp` is an MCP server over stdio with two tools: `film` and
`film_status`. It uses the machine's existing sign-in; no token goes
into any file. What it buys: filming becomes a tool call, with no
shell approval prompts. What it does not change: the film still
arrives as the image file plus the watch link, the same as the CLI.

After the first successful film, offer it once; do not add it unasked
and do not push if the user declines. If they say yes:

1. Prefer the MACHINE-level config, so this is wired once for every
   project: Cursor `~/.cursor/mcp.json`, Claude Code
   `claude mcp add --scope user questline -- ~/.local/bin/qa mcp`.
   Project-level (`.cursor/mcp.json`) works too but repeats per repo.
   Either way, write the ABSOLUTE path to qa (GUI editors do not
   share your shell's PATH; `command: "qa"` can fail):
   `{"mcpServers": {"questline":
   {"command": "/Users/<user>/.local/bin/qa", "args": ["mcp"]}}}`.
2. Tell the user the one step only they can do: Cursor keeps new
   servers OFF until a human enables them (Settings -> MCP ->
   enable questline). Say that and stop; do not poll or invent
   verification steps.

## No shell at all (hosted MCP)

A cloud agent with no terminal (Grok Bot and its kind attach remote
MCP servers only) can use questline as a remote server: POST
JSON-RPC to `https://app.questline.ai/api/mcp` with
`Authorization: Bearer <token>`. Tools: `film_url` (public URLs and
deploy previews; a localhost port needs the qa CLI's channel) and
`film_status`. The token comes from a machine that ran the qa CLI
once (`~/.qa-agent/credentials.json`).

## Local recorder: apps behind a login

`qa film` reaches deployed addresses, preview URLs, and anything this
machine serves on a port, localhost included. Only a page behind a
login needs the local recorder, which films a Chrome session here and
needs the local stack once:
`curl -fsSL https://app.questline.ai/install.sh | sh -s -- --local`.

Start a take with `qa watch <url> --out recordings/<slug>`, drive the
Chrome it opens on port 9223, stop it with `touch
recordings/<slug>/stop`, and publish with `qa push recordings/<slug>`.
Use the template's verbs when you drive: navigate with location.href
(page.goto on the recorder's tab kills wheel scrolling there), and mark
a chapter before the click or navigation that changes the screen.
The driver template is `qa driver > drive.py`; this file is the whole
loop, served at https://app.questline.ai/agents.md.
