"""Discord channel: DM Luna or @mention her in a server, she answers from the local model.

  python -m luna.tools.discord_bot

Needs DISCORD_BOT_TOKEN and DISCORD_ALLOWED_USER_ID in .env (same two values the
September build uses). Everyone except that user id is ignored silently and logged.
One memory per channel (session "discord:<channel_id>"), shared with nothing else, so a
DM thread and a server channel do not bleed into each other. The bot relays; it holds no
service credentials beyond its own token, and the only money-adjacent tool behind it is
quant_halt, same as every other channel.

Discord caps a message at 2,000 characters; replies are split on line breaks with code
fences re-opened. The model call runs in a worker thread so the gateway heartbeat keeps
going while a 3B model thinks for 15-60 s on CPU.
"""
from __future__ import annotations

import asyncio
import re
import sys

from ..core.config import ENV
from ..core.logging import Health, get_logger

log = get_logger("discord")
LIMIT = 1900
FENCE = "```"
HELP = ("Just type. I run on a local model on Andres's laptop; replies take 15-60 s.\n"
        "`/reset` clears this channel's memory. `/status` for services. \"stop trading\" halts the book.")


def split(text: str, limit: int = LIMIT) -> list[str]:
    """Discord-sized chunks on line boundaries; a cut code block is closed and re-opened."""
    room = limit - len(FENCE) - 1
    chunks, cur, in_fence = [], "", False
    for raw in text.splitlines() or [""]:
        pieces = [raw[i:i + limit // 2] for i in range(0, len(raw), limit // 2)] or [""]
        for line in pieces:
            if len(cur) + len(line) + 1 > room:
                chunks.append(cur + (f"\n{FENCE}" if in_fence else ""))
                cur = f"{FENCE}\n" if in_fence else ""
            cur += line + "\n"
            if line.strip().startswith(FENCE):
                in_fence = not in_fence
    if cur.strip() and cur.strip() != FENCE:
        chunks.append(cur)
    return [c.strip("\n") for c in chunks if c.strip()] or ["(empty reply)"]


def gate(author_id: int, author_is_bot: bool, is_dm: bool, mentions_bot: bool) -> str:
    """Empty string if the message gets an answer; otherwise why it is ignored."""
    if author_is_bot:
        return "author is a bot"
    allowed = ENV.get("DISCORD_ALLOWED_USER_ID")
    if not allowed or str(author_id) != allowed.strip():
        return "not the allowed user"
    if is_dm or mentions_bot:
        return ""
    return "server message without an @mention"


def strip_mentions(text: str) -> str:
    return re.sub(r"<@!?\d+>", "", text).strip()


def main() -> int:
    token = ENV.get("DISCORD_BOT_TOKEN")
    if not token:
        log.warning("DISCORD_BOT_TOKEN not set; discord channel idle")
        return 0
    try:
        import discord  # discord.py; lazy so the rest of Luna never needs it
    except ImportError:
        log.error("discord.py missing: pip install discord.py")
        return 1
    from .agent import Agent, reset

    agent = Agent()
    health = Health("discord")
    intents = discord.Intents.default()
    intents.message_content = True   # must also be switched on in the Developer Portal -> Bot
    intents.dm_messages = True
    client = discord.Client(intents=intents)

    @client.event
    async def on_ready():
        log.info(f"discord ready as {client.user}")
        health.ok()
        if not getattr(client, "_luna_hb", False):
            client._luna_hb = True
            health.start_heartbeat(10)

    @client.event
    async def on_message(message):
        is_dm = message.guild is None
        mentions_bot = client.user in message.mentions if client.user else False
        why = gate(message.author.id, message.author.bot, is_dm, mentions_bot)
        if why:
            if why != "author is a bot":
                log.info(f"ignored discord message from {message.author.id}: {why}")
            return
        text = strip_mentions(message.content)
        session = f"discord:{message.channel.id}"
        if not text or text in ("/help", "help"):
            await message.channel.send(HELP)
            return
        if text == "/reset":
            reset(session)
            await message.channel.send("Memory cleared for this channel.")
            return
        async with message.channel.typing():
            if text.startswith("/"):
                # Same slash commands as Telegram (one handler, two channels); /halt included.
                from .telegram import handle_command
                reply = await asyncio.to_thread(handle_command, text, str(message.author.id), agent, "", session)
            else:
                reply = await asyncio.to_thread(agent.chat, text, session)
        for chunk in split(reply):
            await message.channel.send(chunk)
        health.ok()

    try:
        client.run(token, log_handler=None)
    except Exception as e:  # noqa: BLE001
        health.fail(str(e))
        log.error(f"discord client stopped: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
