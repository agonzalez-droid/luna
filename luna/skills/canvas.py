"""Canvas LMS, read-only: courses, upcoming work, grades.

A Canvas token can do anything Andres can do in the browser. This file can't: it has one
HTTP verb (GET, in _get), sends the token only in the Authorization header, follows
pagination only to CANVAS_BASE_URL, and requires https. tests/test_canvas.py fails if
another verb appears here. Same rules as the September build's canvas_client.py.

.env: CANVAS_BASE_URL=https://<school>.instructure.com   CANVAS_TOKEN=...
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import httpx

from ..core.config import ENV, PATHS, TZ_LOCAL

NEXT = re.compile(r'<([^>]+)>;\s*rel="next"')
TIMEOUT = 20


def _base() -> str:
    return ENV.get("CANVAS_BASE_URL").strip().rstrip("/")


def not_ready() -> str:
    if not _base() or not ENV.get("CANVAS_TOKEN"):
        return "Canvas not connected: CANVAS_BASE_URL or CANVAS_TOKEN missing from .env"
    if not _base().startswith("https://"):
        return "CANVAS_BASE_URL must be https"
    return ""


def _get(path: str, params: dict | None = None, max_pages: int = 10) -> list | dict:
    """The only network call in this module. GET, paginated, pinned to the base host."""
    base = _base()
    url = f"{base}/api/v1/{path.lstrip('/')}"
    headers = {"Authorization": f"Bearer {ENV.get('CANVAS_TOKEN')}", "Accept": "application/json"}
    params = {"per_page": 100, **(params or {})}
    out: list = []
    for _ in range(max_pages):
        r = httpx.get(url, params=params, headers=headers, timeout=TIMEOUT)
        if r.status_code == 401:
            raise RuntimeError("Canvas rejected the token (401): make a new one in Canvas > Account > Settings")
        r.raise_for_status()
        data = r.json()
        if isinstance(data, dict):
            return data
        out.extend(data)
        m = NEXT.search(r.headers.get("Link", ""))
        if not m or not m.group(1).startswith(base):
            break
        url, params = m.group(1), None
    return out


def _local(iso: str | None) -> str:
    if not iso:
        return ""
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ_LOCAL).strftime("%Y-%m-%d %a %I:%M %p")
    except ValueError:
        return iso


def canvas_courses() -> list[dict] | dict:
    """Active Canvas courses: [{id, code, name}]."""
    if not_ready():
        return {"error": not_ready()}
    try:
        rows = _get("courses", {"enrollment_state": "active", "include[]": "term"})
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    return [{"id": c["id"], "code": c.get("course_code", ""), "name": c.get("name", "")}
            for c in rows if not c.get("access_restricted_by_date")]


def canvas_due(days: int = 7) -> list[dict] | dict:
    """Assignments due in the next N days across all courses, soonest first, with submission state. Use for 'what's due'."""
    if not_ready():
        return {"error": not_ready()}
    try:
        courses = canvas_courses()
        if isinstance(courses, dict):
            return courses
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(days=int(days))
        items = []
        for c in courses:
            for a in _get(f"courses/{c['id']}/assignments", {"include[]": "submission", "order_by": "due_at"}):
                due = a.get("due_at")
                if not due:
                    continue
                d = datetime.fromisoformat(due.replace("Z", "+00:00"))
                if d < now - timedelta(days=1) or d > horizon:
                    continue
                sub = a.get("submission") or {}
                items.append({"course": c["code"] or c["name"], "title": a.get("name"), "due": _local(due), "due_iso": due,
                              "points": a.get("points_possible"),
                              "state": "submitted" if sub.get("submitted_at") else ("graded" if sub.get("score") is not None else "not submitted"),
                              "score": sub.get("score"), "url": a.get("html_url")})
        items = sorted(items, key=lambda i: i["due_iso"])
        # Cache for the exam countdown and the brief: a later read must not need the Canvas token.
        try:
            import json
            cache = PATHS.data / "canvas"
            cache.mkdir(parents=True, exist_ok=True)
            (cache / "due_latest.json").write_text(json.dumps(items, default=str), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
        return items or [{"note": f"nothing due in the next {days} days"}]
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


def canvas_grades() -> list[dict] | dict:
    """Current grade in each course: [{course, score, grade}]."""
    if not_ready():
        return {"error": not_ready()}
    try:
        rows = _get("courses", {"enrollment_state": "active", "include[]": "total_scores"})
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    out = []
    for c in rows:
        enr = next((e for e in c.get("enrollments", []) if e.get("type") == "student"), {})
        out.append({"course": c.get("course_code") or c.get("name"), "score": enr.get("computed_current_score"),
                    "grade": enr.get("computed_current_grade")})
    return out


def canvas_missing() -> list[dict] | dict:
    """Past-due assignments with no submission, most overdue first."""
    if not_ready():
        return {"error": not_ready()}
    try:
        rows = _get("users/self/missing_submissions", {"include[]": "course"})
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}
    return [{"course": (a.get("course") or {}).get("course_code", ""), "title": a.get("name"), "due": _local(a.get("due_at")),
             "points": a.get("points_possible"), "url": a.get("html_url")} for a in rows] or [{"note": "nothing missing"}]
