import httpx

from luna.skills import everyday as e


def test_calc():
    assert e.calc("17*23")["result"] == 391
    assert e.calc("2^10")["result"] == 1024
    assert abs(e.calc("sqrt(2)")["result"] - 1.41421356) < 1e-6
    assert e.calc("15% * 80")["result"] == 12
    assert "error" in e.calc("__import__('os')")
    assert "error" in e.calc("9**99999")


def test_convert():
    assert abs(e.convert(10, "km", "miles")["result"] - 6.213712) < 1e-4
    assert e.convert(100, "c", "f")["result"] == 212
    assert e.convert(1, "gb", "mb")["result"] == 1000
    assert "error" in e.convert(1, "kg", "miles")


def test_days_until():
    r = e.days_until("2030-01-01")
    assert r["weekday"] == "Tuesday" and r["days"] > 0
    assert "error" in e.days_until("someday")


def test_web_search_parses_ddg(monkeypatch):
    html = ('<a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fa&amp;rut=1">'
            'Example <b>A</b></a><a class="result__snippet" href="x">A snippet here</a>')
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(200, text=html, request=httpx.Request("POST", "https://x")))
    r = e.web_search("example")
    assert r == [{"title": "Example A", "url": "https://example.com/a", "snippet": "A snippet here"}]


def test_fetch_page_strips(monkeypatch):
    page = "<html><head><title>T</title><style>x{}</style></head><body><script>bad()</script><p>Hello <b>world</b></p></body></html>"
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, text=page, request=httpx.Request("GET", "https://x")))
    r = e.fetch_page("x.com")
    assert r["title"] == "T" and r["text"] == "Hello world"


def test_network_failure_is_data(monkeypatch):
    def boom(*a, **k):
        raise httpx.ConnectError("down")
    monkeypatch.setattr(httpx, "get", boom)
    monkeypatch.setattr(httpx, "post", boom)
    for fn, arg in ((e.web_search, "x"), (e.wikipedia, "x"), (e.news, "x"), (e.weather, "Atchison"), (e.stock_price, "AAPL")):
        assert "error" in fn(arg)
