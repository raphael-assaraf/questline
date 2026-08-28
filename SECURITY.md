# Security

Report vulnerabilities to raphaelassaraf@gmail.com. You get an answer
within 48 hours. Findings in the cloud service (app.questline.ai) are
in scope for reporting here too, even though its code is not in this
repository.

The posture that matters for what this package does on your machine:

- The default install talks only to app.questline.ai over TLS.
- Sign-in is a device flow; the token is written to
  ~/.qa-agent/credentials.json with mode 0600 and sent only as a
  Bearer header to app.questline.ai.
- Tunnel films: the CLI connects OUTBOUND over wss with a random
  per-film key and relays bytes to the one local port you named.
  The relay dies with the film. The CLI refuses database ports and
  LAN hosts that are not this machine.
- The local recorder (optional extra) drives a dedicated Chrome
  profile it creates; it does not read your browser profiles.
