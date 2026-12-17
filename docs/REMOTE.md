# Reaching Luna from outside the laptop

Luna's services bind to 127.0.0.1. Nothing on the network can reach them, and that is the
default worth keeping. This page is the one sanctioned exception: a read-only MCP face that a
Claude client on another device can call, through a tunnel you control.

## What is exposed

`luna/tools/remote.py`, port 8109, `POST /mcp`. Only the Tier 0 tools (the same set voice may
use: status, brief, calendar, quotes, weather, journal reads, deal and code *reads*). No writes,
no `quant_halt`, no gate. Every call carries a bearer token, is rate-limited, and is audited as
`mcp:remote`.

## Turn it on

1. `python scripts/remote_token.py` and paste the two lines it prints into `.env`.
2. Restart Luna. The supervisor adds the `remote` process; `/health` on 8109 answers.
3. Put a tunnel in front of it. Two good options:

**Tailscale (your own devices).** Install Tailscale on the laptop and the phone/Pi/mini PC.
`tailscale serve --bg 8109` publishes it on the tailnet over HTTPS at
`https://<laptop>.<tailnet>.ts.net`. Nothing is public. Best for "all my devices."

**Cloudflare Tunnel (claude.ai or Claude Code anywhere).** `cloudflared tunnel --url
http://127.0.0.1:8109` gives a public HTTPS URL; a named tunnel gives a stable one. Public, so
the token is the only lock: keep it in `.env` and the client config, nowhere else.

## Point a client at it

Claude Code, on any machine:

    claude mcp add --transport http luna https://<url>/mcp --header "Authorization: Bearer <token>"

claude.ai custom connectors expect OAuth; a bearer-only server may not be accepted there. If it
is not, Claude Code (which can reach Luna) is the path, and a session like this one linked to the
laptop is the other.

## Rules

- Rotate the token by running the script again and restarting. Old token stops at once.
- Never raise the surface past Tier 0 here. A write from the internet needs a human at the gate,
  and the gate lives on Telegram, not on this face.
- If the laptop is the host, expect gaps: it sleeps and roams. This face is meant for the
  always-on mini PC.
