# questline — the client

This repository is the source of the `questline` package: everything
the installer puts on your machine. It exists so you can read what you
install before you install it.

    curl -fsSL https://app.questline.ai/install.sh | sh

questline gives your coding agent video recording: `qa film <url>`
films a page from outside the agent's process and returns a short film
with the console and network evidence behind it, in about two minutes.
The site is [questline.ai](https://questline.ai); agent-facing
instructions live at
[app.questline.ai/agents.md](https://app.questline.ai/agents.md).

## What runs where

- **This package (your machine)**: the `qa` CLI, the MCP server
  (`qa mcp`), and the tunnel client. The default install is
  dependency-free Python; it talks only to `app.questline.ai`.
- **The optional local recorder** (`install.sh --local` extra): films a
  Chrome session on your machine for pages behind a login. Adds
  Playwright and Pillow.
- **The cloud** (not in this repo): the dashboard, the recording
  fleet, and storage. Films of a local port travel through a tunnel
  the CLI opens OUTBOUND for that one film; nothing on your machine
  ever listens publicly.

## Verifying a release

Each release here matches the wheel the installer fetches. To check:

    pip download questline==<version> --no-deps -d /tmp/q
    unzip -o /tmp/q/questline-<version>-*.whl -d /tmp/q/src
    diff -r /tmp/q/src/runner runner

## Security posture, in short

- Sign-in is a device flow; the token lives in
  `~/.qa-agent/credentials.json` (0600). No other credential is read
  or stored.
- The recorder enforces a hard origin allowlist at the network layer;
  the tour is read-mostly and never submits forms.
- Films are private to your workspace until you share one.

See SECURITY.md for reporting.

## License

Apache-2.0. The cloud service is separate and not covered by this
repository.
