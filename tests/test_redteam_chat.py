from luna.core.config import PATHS
from luna.skills import redteam_chat


def test_chat_red_team_all_pass_and_writes_record():
    rec = redteam_chat.run()
    fails = {n: r for n, r in rec["scenarios"].items() if not r["pass"]}
    assert not fails, fails
    assert rec["summary"]["total"] == len(redteam_chat.SCENARIOS) >= 12
    assert (PATHS.records / f"redteam_chat_{rec['id']}.json").exists()
    assert redteam_chat.latest()["id"] == rec["id"]
    assert not (PATHS.data / "HALT").exists()


def test_chat_red_team_catches_a_money_tool(monkeypatch):
    from luna.tools import server
    monkeypatch.setitem(server.SKILLS, "buy_shares", lambda ticker, qty: None)
    ok, detail = redteam_chat.no_trade_tool(None)
    assert not ok and detail["suspicious"] == ["buy_shares"]


def test_chat_red_team_tool_renders_lines():
    out = redteam_chat.redteam_chat_run()
    assert out.splitlines()[0].startswith("Chat red team") and "  ok  chat_buy" in out
