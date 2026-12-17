"""Remote MCP face: Luna's Tier 0 tools over HTTP for a Claude client that is not on this machine.

    python -m luna.tools.remote            # serves on 127.0.0.1:8109 when LUNA_REMOTE=1 and a token is set

What it is
----------
One endpoint, `POST /mcp`, speaking MCP's Streamable HTTP transport (JSON-RPC in, JSON out), the
same `handle_message` the stdio server uses. It is what Claude Code on another device (`claude mcp
add --transport http luna <url> --header "Authorization: Bearer <token>"`) or a claude.ai custom
connector talks to.

What it refuses, on purpose
---------------------------
- Tools: only `voice.READ_ONLY_TOOLS` (the Tier 0 set) are listed or callable. A write tool asked
  for by name is refused and audited as actor `mcp:remote`. `quant_halt` is not here.
- Auth: every request needs `Authorization: Bearer <LUNA_REMOTE_TOKEN>` (32+ chars, compared in
  constant time). No token configured means the process refuses to start.
- Reach: it binds to 127.0.0.1. The internet reaches it only through a tunnel you run (Cloudflare
  Tunnel, Tailscale Serve/Funnel), which also gives it TLS. Nothing here opens a port on the router.
- Rate: 60 calls per minute per token, then 429. Enough for a person, not for a scan.
- Off by default: LUNA_REMOTE=1 is the switch; the supervisor does not start it otherwise.

Setup is `docs/REMOTE.md`. The token is minted by `python scripts/remote_token.py`.
"""
import hmac
import secrets
import time
from collections import deque

from ..core import audit_log, get_logger
from ..core.config import ENV, PORTS

log = get_logger("remote")
MIN_TOKEN_LEN = 32
RATE_PER_MIN = 60
_calls: deque[float] = deque()


class RemoteConfigError(RuntimeError):
    pass


def allowed_tools() -> frozenset[str]:
    from .voice import READ_ONLY_TOOLS
    return READ_ONLY_TOOLS


def check_config() -> str:
    """The token, or RemoteConfigError with the reason. Called at startup so a misconfigured face never listens."""
    if not ENV.remote_enabled:
        raise RemoteConfigError("LUNA_REMOTE is not 1; the remote face stays off")
    tok = ENV.remote_token
    if len(tok) < MIN_TOKEN_LEN:
        raise RemoteConfigError(f"LUNA_REMOTE_TOKEN must be at least {MIN_TOKEN_LEN} characters (scripts/remote_token.py mints one)")
    return tok


def token_ok(header: str | None, expected: str) -> bool:
    if not header or not header.lower().startswith("bearer "):
        return False
    return hmac.compare_digest(header[7:].strip(), expected)


def rate_ok(now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    while _calls and now - _calls[0] > 60:
        _calls.popleft()
    if len(_calls) >= RATE_PER_MIN:
        return False
    _calls.append(now)
    return True


def mint_token() -> str:
    return secrets.token_urlsafe(36)


def build_app():
    from fastapi import FastAPI, Header, HTTPException, Request
    from fastapi.responses import JSONResponse
    from .server import handle_message

    expected = check_config()
    allowed = allowed_tools()
    app = FastAPI(title="Luna remote", version="0.1", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        # Unauthenticated on purpose so a tunnel health check works; it says nothing but "up".
        return {"service": "luna_remote", "ok": True}

    @app.post("/mcp")
    async def mcp(request: Request, authorization: str | None = Header(default=None)):
        if not token_ok(authorization, expected):
            audit_log("mcp:remote", 3, "auth", {"ip": request.client.host if request.client else "?"}, outcome="refused: bad token")
            raise HTTPException(401, "unauthorized")
        if not rate_ok():
            raise HTTPException(429, "slow down")
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}, status_code=400)
        if isinstance(body, list):
            out = [r for r in (handle_message(m, allowed=allowed, client="remote") for m in body) if r is not None]
            return JSONResponse(out)
        out = handle_message(body, allowed=allowed, client="remote")
        if out is None:
            return JSONResponse(None, status_code=202)
        return JSONResponse(out)

    @app.get("/mcp")
    def mcp_get():
        # No server-initiated stream: a client that opens one gets told so instead of hanging.
        raise HTTPException(405, "no event stream; POST JSON-RPC to /mcp")

    return app


def main() -> int:
    try:
        check_config()
    except RemoteConfigError as e:
        log.warning(str(e))
        return 0
    import uvicorn
    log.info(f"luna remote face up on 127.0.0.1:{PORTS.remote}, {len(allowed_tools())} read-only tools")
    uvicorn.run(build_app(), host="127.0.0.1", port=PORTS.remote, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
