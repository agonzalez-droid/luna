from luna.tools import discord_bot as d


def test_split_keeps_code_fences():
    body = "```\n" + "\n".join("x" * 100 for _ in range(40)) + "\n```"
    chunks = d.split(body, limit=500)
    assert len(chunks) > 1
    for c in chunks:
        assert c.count("```") % 2 == 0, c   # every chunk opens and closes its fence
        assert len(c) <= 500


def test_gate(monkeypatch):
    monkeypatch.setenv("DISCORD_ALLOWED_USER_ID", "42")
    assert d.gate(42, False, True, False) == ""
    assert d.gate(42, False, False, True) == ""
    assert d.gate(42, False, False, False)      # server message, no mention
    assert d.gate(7, False, True, False)        # wrong user
    assert d.gate(42, True, True, False)        # bot
    monkeypatch.delenv("DISCORD_ALLOWED_USER_ID")
    assert d.gate(42, False, True, False)       # no allowlist means nobody


def test_strip_mentions():
    assert d.strip_mentions("<@123> <@!9> how's the book?") == "how's the book?"


def test_main_idle_without_token(monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    assert d.main() == 0
