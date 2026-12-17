import httpx

from luna.tools import notify


def test_send_discord_uses_cached_dm_and_splits(monkeypatch, tmp_path):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "t")
    monkeypatch.setenv("DISCORD_ALLOWED_USER_ID", "42")
    monkeypatch.setattr(notify, "_CACHE", tmp_path / "dm.json")
    posts = []

    def fake(url, headers=None, json=None, timeout=None):
        posts.append((url, json))
        body = {"id": 777} if url.endswith("/users/@me/channels") else {}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake)
    assert notify.send("x" * 4000) == {"discord": True}
    assert posts[0][0].endswith("/users/@me/channels")
    assert all("/channels/777/messages" in u for u, _ in posts[1:]) and len(posts) >= 3
    posts.clear()
    notify.send("short")
    assert len(posts) == 1   # channel id came from the cache


def test_send_with_nothing_configured(monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    assert notify.send("hello") == {}


def test_desk_commands_answer_without_data(monkeypatch):
    """Every new slash command returns text on an empty data folder, never raises."""
    from luna.tools import telegram

    class A:
        def chat(self, t, session_id=""):
            return "chat"
    for cmd in ("/plan", "/plan tomorrow", "/week", "/bills", "/upkeep", "/training", "/email", "/backup",
                "/miles", "/log", "/ate", "/deal", "/deal flip 180000 35000 290000"):
        out = telegram.handle_command(cmd, "1", agent=A(), session="t:1")
        assert isinstance(out, str) and out, cmd
    assert "Usage" in telegram.handle_command("/miles", "1", agent=A())
    assert "Logged" in telegram.handle_command("/log bench 3x5 185", "1", agent=A())
    assert "/plan" in telegram.HELP and "/deal" in telegram.HELP


def test_ntfy_fans_out_alongside_telegram(monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "1")
    monkeypatch.setenv("NTFY_TOPIC", "luna-secret")
    monkeypatch.setenv("NTFY_URL", "https://ntfy.example.org/")
    posts = []

    def fake(url, content=None, headers=None, json=None, timeout=None):
        posts.append((url, content, headers, json))
        return httpx.Response(200, request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", fake)
    assert notify.send("Brief ready", title="Luna brief") == {"ntfy": True, "telegram": True}
    ntfy = next(p for p in posts if p[0].startswith("https://ntfy.example.org"))
    assert ntfy[0] == "https://ntfy.example.org/luna-secret" and ntfy[1] == b"Brief ready" and ntfy[2]["Title"] == "Luna brief"
    assert any("api.telegram.org" in p[0] for p in posts)


def test_ntfy_failures_are_logged_not_raised(monkeypatch):
    monkeypatch.delenv("DISCORD_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setenv("NTFY_TOPIC", "luna-secret")
    monkeypatch.delenv("NTFY_URL", raising=False)

    def boom(url, **kw):
        raise httpx.ConnectError("down", request=httpx.Request("POST", url))
    monkeypatch.setattr(httpx, "post", boom)
    assert notify.send("x") == {"ntfy": False}
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(403, request=httpx.Request("POST", url)))
    assert notify.send_ntfy("x") is False
    monkeypatch.delenv("NTFY_TOPIC")
    assert notify.send_ntfy("x") is False and notify.send("x") == {}
