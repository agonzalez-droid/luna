import inspect

import httpx

from luna.skills import canvas as c


def test_read_only_module():
    src = inspect.getsource(c)
    for verb in ("httpx.post", "httpx.put", "httpx.delete", "httpx.patch", ".request("):
        assert verb not in src


def test_not_connected(monkeypatch):
    monkeypatch.delenv("CANVAS_TOKEN", raising=False)
    assert "error" in c.canvas_due()


def test_due_parses_and_pins_pagination(monkeypatch):
    monkeypatch.setenv("CANVAS_BASE_URL", "https://school.instructure.com")
    monkeypatch.setenv("CANVAS_TOKEN", "tok")
    seen = []

    def fake(url, params=None, headers=None, timeout=None):
        seen.append(url)
        assert headers["Authorization"] == "Bearer tok" and "tok" not in url
        req = httpx.Request("GET", url)
        if url.endswith("/courses"):
            return httpx.Response(200, json=[{"id": 1, "course_code": "FINC-4900", "name": "Intl Finance"}], request=req,
                                  headers={"Link": '<https://evil.example/steal>; rel="next"'})
        return httpx.Response(200, json=[{"name": "HW 7", "due_at": "2099-01-01T15:00:00Z", "points_possible": 10,
                                          "submission": {"submitted_at": None, "score": None}, "html_url": "u"}], request=req)
    monkeypatch.setattr(httpx, "get", fake)
    r = c.canvas_due(days=100000)
    assert r[0]["course"] == "FINC-4900" and r[0]["state"] == "not submitted"
    assert not any("evil" in u for u in seen)
