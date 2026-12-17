"""Everyday tools: the things Claude does without thinking. All free, no keys.

web_search     DuckDuckGo HTML results (title, url, snippet)
fetch_page     a URL as readable text, trimmed
wikipedia      the summary paragraph for a topic
news           Google News RSS headlines for a query
weather        Open-Meteo forecast for a place (geocoded by name)
stock_price    last price and day change for a ticker (Yahoo chart feed)
calc           arithmetic and math functions, evaluated safely
convert        units (length, mass, temperature, volume, speed, data)
days_until     days between today and a date

The model reads and explains these; it does not get to improvise numbers. Every network
call has a short timeout and returns {"error": ...} instead of raising.
"""
from __future__ import annotations

import ast
import html
import math
import operator as op
import re
from datetime import date, datetime
from urllib.parse import quote_plus

import httpx

from ..core.config import TZ_LOCAL

UA = {"User-Agent": "Mozilla/5.0 (Luna personal assistant; local)"}
TIMEOUT = 12


def _strip_tags(s: str) -> str:
    s = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", s, flags=re.S | re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


# ---- web --------------------------------------------------------------------------

def web_search(query: str, n: int = 5) -> list[dict] | dict:
    """Search the web (DuckDuckGo). Returns [{title, url, snippet}] best first. Use for anything current or outside Luna's data."""
    try:
        r = httpx.post("https://html.duckduckgo.com/html/", data={"q": query}, headers=UA, timeout=TIMEOUT,
                       follow_redirects=True)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        return {"error": f"search failed: {e}"}
    out = []
    for m in re.finditer(r'<a rel="nofollow" class="result__a" href="([^"]+)"[^>]*>(.*?)</a>.*?'
                         r'class="result__snippet"[^>]*>(.*?)</a>', r.text, flags=re.S):
        url, title, snip = m.groups()
        url = html.unescape(url)
        um = re.search(r"uddg=([^&]+)", url)
        if um:
            from urllib.parse import unquote
            url = unquote(um.group(1))
        out.append({"title": _strip_tags(title), "url": url, "snippet": _strip_tags(snip)[:240]})
        if len(out) >= int(n):
            break
    return out or {"error": "no results"}


def fetch_page(url: str, max_chars: int = 3500) -> dict:
    """Fetch a web page and return its readable text (trimmed). Follow a web_search hit with this to read it."""
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    try:
        r = httpx.get(url, headers=UA, timeout=TIMEOUT, follow_redirects=True)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        return {"error": f"fetch failed: {e}", "url": url}
    title = re.search(r"<title[^>]*>(.*?)</title>", r.text, flags=re.S | re.I)
    body = re.search(r"<body[^>]*>(.*)</body>", r.text, flags=re.S | re.I)
    text = _strip_tags(body.group(1) if body else r.text)
    return {"url": str(r.url), "title": _strip_tags(title.group(1)) if title else "", "chars": len(text),
            "text": text[: int(max_chars)]}


def wikipedia(topic: str) -> dict:
    """Wikipedia summary for a topic: {title, summary, url}."""
    try:
        r = httpx.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote_plus(topic.strip().replace(' ', '_'))}",
                      headers=UA, timeout=TIMEOUT, follow_redirects=True)
        if r.status_code == 404:
            return {"error": f"no Wikipedia page for '{topic}'"}
        r.raise_for_status()
        j = r.json()
        return {"title": j.get("title"), "summary": j.get("extract"), "url": j.get("content_urls", {}).get("desktop", {}).get("page")}
    except Exception as e:  # noqa: BLE001
        return {"error": f"wikipedia failed: {e}"}


def news(query: str = "", n: int = 6) -> list[dict] | dict:
    """Latest headlines (Google News RSS). Empty query = top stories. Returns [{title, source, published, url}]."""
    url = (f"https://news.google.com/rss/search?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"
           if query.strip() else "https://news.google.com/rss?hl=en-US&gl=US&ceid=US:en")
    try:
        r = httpx.get(url, headers=UA, timeout=TIMEOUT, follow_redirects=True)
        r.raise_for_status()
    except Exception as e:  # noqa: BLE001
        return {"error": f"news failed: {e}"}
    items = []
    for m in re.finditer(r"<item>(.*?)</item>", r.text, flags=re.S):
        block = m.group(1)
        def tag(t):
            x = re.search(rf"<{t}[^>]*>(.*?)</{t}>", block, flags=re.S)
            return _strip_tags(x.group(1)) if x else ""
        items.append({"title": tag("title"), "source": tag("source"), "published": tag("pubDate"), "url": tag("link")})
        if len(items) >= int(n):
            break
    return items or {"error": "no headlines"}


# ---- weather --------------------------------------------------------------------

WMO = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog", 51: "drizzle",
       53: "drizzle", 55: "drizzle", 61: "light rain", 63: "rain", 65: "heavy rain", 71: "light snow", 73: "snow",
       75: "heavy snow", 80: "showers", 81: "showers", 82: "heavy showers", 95: "thunderstorm", 96: "thunderstorm", 99: "thunderstorm"}


def weather(place: str = "Atchison, Kansas", days: int = 3) -> dict:
    """Current conditions and a short forecast for a place (Open-Meteo, Fahrenheit). Default is Atchison, KS."""
    try:
        g = httpx.get("https://geocoding-api.open-meteo.com/v1/search", params={"name": place.split(",")[0], "count": 5},
                      headers=UA, timeout=TIMEOUT).json()
        hits = g.get("results") or []
        if not hits:
            return {"error": f"unknown place '{place}'"}
        want = place.split(",")[1].strip().lower() if "," in place else ""
        hit = next((h for h in hits if want and want in (h.get("admin1", "") + h.get("country", "")).lower()), hits[0])
        w = httpx.get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": hit["latitude"], "longitude": hit["longitude"], "timezone": "auto",
            "temperature_unit": "fahrenheit", "wind_speed_unit": "mph", "precipitation_unit": "inch",
            "current": "temperature_2m,apparent_temperature,weather_code,wind_speed_10m,relative_humidity_2m",
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "forecast_days": max(1, min(int(days), 7))}, headers=UA, timeout=TIMEOUT).json()
    except Exception as e:  # noqa: BLE001
        return {"error": f"weather failed: {e}"}
    c, d = w.get("current", {}), w.get("daily", {})
    return {"place": f"{hit.get('name')}, {hit.get('admin1', '')}".strip(", "),
            "now": {"temp_f": c.get("temperature_2m"), "feels_f": c.get("apparent_temperature"),
                    "sky": WMO.get(c.get("weather_code"), "?"), "wind_mph": c.get("wind_speed_10m"),
                    "humidity": c.get("relative_humidity_2m")},
            "forecast": [{"date": d["time"][i], "sky": WMO.get(d["weather_code"][i], "?"), "high_f": d["temperature_2m_max"][i],
                          "low_f": d["temperature_2m_min"][i], "rain_pct": d["precipitation_probability_max"][i]}
                         for i in range(len(d.get("time", [])))]}


# ---- markets --------------------------------------------------------------------

def stock_price(ticker: str) -> dict:
    """Last price, day change and 52-week range for a ticker (delayed public feed). Research only; Luna never trades."""
    t = ticker.strip().upper()
    try:
        r = httpx.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{quote_plus(t)}",
                      params={"range": "1y", "interval": "1d"}, headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
        res = r.json()["chart"]["result"][0]
        meta, closes = res["meta"], [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
    except Exception as e:  # noqa: BLE001
        return {"error": f"no quote for {t}: {e}"}
    last = meta.get("regularMarketPrice") or (closes[-1] if closes else None)
    prev = meta.get("chartPreviousClose") or (closes[-2] if len(closes) > 1 else None)
    chg = (last - prev) if last is not None and prev else None
    return {"ticker": t, "last": last, "change": round(chg, 2) if chg is not None else None,
            "change_pct": round(100 * chg / prev, 2) if chg is not None and prev else None,
            "week52_low": round(min(closes), 2) if closes else None, "week52_high": round(max(closes), 2) if closes else None,
            "currency": meta.get("currency"), "as_of": datetime.fromtimestamp(meta.get("regularMarketTime", 0), TZ_LOCAL).isoformat(timespec="minutes")
            if meta.get("regularMarketTime") else None}


# ---- math -------------------------------------------------------------------------

_OPS = {ast.Add: op.add, ast.Sub: op.sub, ast.Mult: op.mul, ast.Div: op.truediv, ast.Pow: op.pow,
        ast.Mod: op.mod, ast.FloorDiv: op.floordiv, ast.USub: op.neg, ast.UAdd: op.pos}
_FUNCS = {k: getattr(math, k) for k in ("sqrt", "log", "log10", "log2", "exp", "sin", "cos", "tan", "floor", "ceil", "fabs")}
_FUNCS.update({"abs": abs, "round": round, "min": min, "max": max, "sum": sum, "pow": pow})
_CONSTS = {"pi": math.pi, "e": math.e}


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
        return node.value
    if isinstance(node, ast.BinOp) and type(node.op) in _OPS:
        a, b = _eval(node.left), _eval(node.right)
        if isinstance(node.op, ast.Pow) and abs(b) > 10000:
            raise ValueError("exponent too large")
        return _OPS[type(node.op)](a, b)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _OPS:
        return _OPS[type(node.op)](_eval(node.operand))
    if isinstance(node, ast.Name) and node.id in _CONSTS:
        return _CONSTS[node.id]
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _FUNCS and not node.keywords:
        return _FUNCS[node.func.id](*[_eval(a) for a in node.args])
    if isinstance(node, (ast.Tuple, ast.List)):
        return [_eval(e) for e in node.elts]
    raise ValueError(f"unsupported: {ast.dump(node)[:40]}")


def calc(expression: str) -> dict:
    """Evaluate arithmetic exactly: + - * / ** % and sqrt, log, exp, sin, cos, round, min, max, pi, e. Use this for any number, never mental math."""
    expr = expression.strip().replace("^", "**").replace(",", "").replace("×", "*").replace("÷", "/")
    expr = re.sub(r"(\d)\s*%", r"\1/100", expr)
    try:
        val = _eval(ast.parse(expr, mode="eval"))
    except Exception as e:  # noqa: BLE001
        return {"expression": expression, "error": f"can't evaluate: {e}"}
    if isinstance(val, float) and val.is_integer() and abs(val) < 1e15:
        val = int(val)
    return {"expression": expression, "result": val}


_UNITS = {  # to a base unit per family
    "length": {"m": 1, "meter": 1, "meters": 1, "km": 1000, "cm": 0.01, "mm": 0.001, "mi": 1609.344, "mile": 1609.344, "miles": 1609.344,
               "ft": 0.3048, "foot": 0.3048, "feet": 0.3048, "in": 0.0254, "inch": 0.0254, "inches": 0.0254, "yd": 0.9144, "yard": 0.9144, "yards": 0.9144},
    "mass": {"kg": 1, "g": 0.001, "mg": 1e-6, "lb": 0.45359237, "lbs": 0.45359237, "pound": 0.45359237, "pounds": 0.45359237, "oz": 0.028349523, "ounce": 0.028349523, "ounces": 0.028349523},
    "volume": {"l": 1, "liter": 1, "liters": 1, "ml": 0.001, "gal": 3.785411784, "gallon": 3.785411784, "gallons": 3.785411784,
               "qt": 0.946352946, "quart": 0.946352946, "pt": 0.473176473, "pint": 0.473176473, "cup": 0.2365882365, "cups": 0.2365882365,
               "floz": 0.0295735296, "tbsp": 0.01478676, "tsp": 0.00492892},
    "speed": {"mph": 0.44704, "kph": 0.2777778, "km/h": 0.2777778, "m/s": 1, "knot": 0.514444, "knots": 0.514444},
    "data": {"b": 1, "byte": 1, "bytes": 1, "kb": 1e3, "mb": 1e6, "gb": 1e9, "tb": 1e12, "kib": 1024, "mib": 1024**2, "gib": 1024**3},
    "time": {"s": 1, "sec": 1, "second": 1, "seconds": 1, "min": 60, "minute": 60, "minutes": 60, "h": 3600, "hr": 3600, "hour": 3600, "hours": 3600,
             "day": 86400, "days": 86400, "week": 604800, "weeks": 604800},
}
_TEMP = {"c", "f", "k", "celsius", "fahrenheit", "kelvin"}


def convert(value: float, from_unit: str, to_unit: str) -> dict:
    """Convert between units: length, mass, volume, speed, data, time, temperature (c/f/k)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return {"error": f"not a number: {value}"}
    a, b = from_unit.strip().lower().replace("°", ""), to_unit.strip().lower().replace("°", "")
    if a in _TEMP and b in _TEMP:
        a, b = a[0], b[0]
        c = v if a == "c" else (v - 32) * 5 / 9 if a == "f" else v - 273.15
        out = c if b == "c" else c * 9 / 5 + 32 if b == "f" else c + 273.15
        return {"value": v, "from": from_unit, "to": to_unit, "result": round(out, 4)}
    for fam, table in _UNITS.items():
        if a in table and b in table:
            return {"value": v, "from": from_unit, "to": to_unit, "result": round(v * table[a] / table[b], 6), "family": fam}
    return {"error": f"can't convert {from_unit} to {to_unit}"}


def days_until(date_text: str) -> dict:
    """Days from today until a date (YYYY-MM-DD or 'Nov 3 2026'); negative if it's past. Also the weekday."""
    s = date_text.strip()
    d = None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%m/%d"):
        try:
            d = datetime.strptime(s, fmt).date()
            if fmt == "%m/%d":
                d = d.replace(year=date.today().year)
            break
        except ValueError:
            continue
    if d is None:
        return {"error": f"can't read date '{date_text}'; use YYYY-MM-DD"}
    today = datetime.now(TZ_LOCAL).date()
    return {"date": d.isoformat(), "weekday": d.strftime("%A"), "days": (d - today).days, "today": today.isoformat()}
