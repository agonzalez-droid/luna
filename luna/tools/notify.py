"""Outbound pushes (brief, alerts, halt notices) to every channel that has a token.

Discord goes over the plain REST API with httpx, not the gateway client, so the scheduler
and any service can push without owning a Discord session. The DM channel id is looked up
once (POST /users/@me/channels) and cached on disk. Telegram stays as it was.

ntfy (https://ntfy.sh or a self-hosted server) is the "any device" channel: one POST per message,
the topic name is the only secret, and the phone app needs no account. Set NTFY_TOPIC (and NTFY_URL
for a private server). A failed push is logged, never raised: a notification is never worth a crash.

## Integration
- Nothing to wire: `send()` fans out to every channel with config. `GET /notify/test` on the hooks
  router (`luna/tools/hooks.py`) exercises all of them.
- Pick a long random topic name; anyone who knows it can read the pushes.
"""
from __future__ import annotations

import json

import httpx

from ..core.config import ENV, PATHS
from ..core.logging import get_logger

log = get_logger("notify")
DISCORD_API = "https://discord.com/api/v10"
DISCORD_LIMIT = 1900
NTFY_DEFAULT_URL = "https://ntfy.sh"
NTFY_LIMIT = 4000   # ntfy turns longer bodies into attachments; a truncated push beats a file
_CACHE = PATHS.data / "discord_dm.json"


def _discord_headers() -> dict:
    return {"Authorization": f"Bot {ENV.get('DISCORD_BOT_TOKEN')}", "Content-Type": "application/json"}


def discord_dm_channel() -> str:
    """The DM channel between the bot and the allowed user. Cached after the first lookup."""
    if _CACHE.exists():
        try:
            return json.loads(_CACHE.read_text())["channel_id"]
        except (KeyError, ValueError):
            pass
    r = httpx.post(f"{DISCORD_API}/users/@me/channels", headers=_discord_headers(),
                   json={"recipient_id": ENV.get("DISCORD_ALLOWED_USER_ID")}, timeout=15)
    r.raise_for_status()
    cid = str(r.json()["id"])
    _CACHE.write_text(json.dumps({"channel_id": cid}))
    return cid


def send_discord(text: str) -> bool:
    if not ENV.get("DISCORD_BOT_TOKEN") or not ENV.get("DISCORD_ALLOWED_USER_ID"):
        return False
    from .discord_bot import split
    try:
        cid = discord_dm_channel()
        ok = True
        for chunk in split(text, DISCORD_LIMIT):
            r = httpx.post(f"{DISCORD_API}/channels/{cid}/messages", headers=_discord_headers(),
                           json={"content": chunk}, timeout=15)
            ok &= r.status_code in (200, 201)
        return ok
    except Exception as e:  # noqa: BLE001
        log.warning(f"discord push failed: {e}")
        return False


def ntfy_topic() -> str:
    return ENV.get("NTFY_TOPIC").strip()


def ntfy_url() -> str:
    return (ENV.get("NTFY_URL") or NTFY_DEFAULT_URL).rstrip("/")


def send_ntfy(text: str, title: str = "Luna") -> bool:
    """One plain POST to <NTFY_URL>/<NTFY_TOPIC> with a Title header. False (and a log line) on any failure."""
    topic = ntfy_topic()
    if not topic:
        return False
    body = text if len(text) <= NTFY_LIMIT else text[:NTFY_LIMIT - 20] + "\n[truncated]"
    try:
        r = httpx.post(f"{ntfy_url()}/{topic}", content=body.encode("utf-8"),
                       headers={"Title": title.encode("ascii", "replace").decode("ascii")[:200]}, timeout=15)
        if r.status_code != 200:
            log.warning(f"ntfy push failed: HTTP {r.status_code}")
            return False
        return True
    except Exception as e:  # noqa: BLE001
        log.warning(f"ntfy push failed: {e}")
        return False


def send(text: str, title: str = "Luna") -> dict[str, bool]:
    """Push to every configured channel. Returns {channel: delivered}. Never raises."""
    out: dict[str, bool] = {}
    if ntfy_topic():
        out["ntfy"] = send_ntfy(text, title)
    if ENV.get("DISCORD_BOT_TOKEN"):
        out["discord"] = send_discord(text)
    if ENV.telegram_token:
        from . import telegram
        out["telegram"] = telegram.send(text)
    if not out:
        log.warning("notify: no channel configured; message dropped")
    return out
