"""Single-origin guest gate for the local-only synthetic CHAKRA application."""
import asyncio
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
import hmac
import json
import os
import re
import secrets
import time
from urllib.parse import parse_qs

from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse

if os.getenv("K_SERVICE") or os.getenv("ENV", "development").lower() != "development":
    raise RuntimeError("The synthetic guest reviewer cannot run in production")

from v2_isolated_app import main, media  # isolated cloud clients and test roles

COOKIE = "chakra_demo_session"
LIFETIME = 30 * 60
HOST = re.compile(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?\Z")
ROOM = re.compile(r"^/(?:api/v2/rooms|ws/v2)/(\d{6})(?:/|$)")
STATIC_ROOT = media.parent


@dataclass
class Session:
    expires: float
    rooms: set[str] = field(default_factory=set)


class GuestReviewer:
    def __init__(self):
        self.sessions: dict[str, Session] = {}

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in {"http", "websocket"}:
            return await main.app(scope, receive, send)
        headers = dict(scope["headers"])
        host = headers.get(b"host", b"").decode("ascii", errors="replace").lower()
        path = scope["path"]
        method = scope.get("method", "")
        real_origin = f"http://{host}".encode()

        async def secured_send(message):
            if message["type"] == "http.response.start":
                existing = [(k, v) for k, v in message.setdefault("headers", []) if k.lower() != b"cache-control"]
                message["headers"] = existing + [
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"same-origin"),
                    (b"x-chakra-mode", b"isolated-synthetic-guest"),
                    (b"content-security-policy",
                     (f"default-src 'self'; script-src 'self' 'unsafe-inline'; "
                      f"style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                      f"media-src 'self' data: blob:; connect-src 'self' ws://{host}; "
                      f"object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'").encode()),
                ]
            await send(message)

        async def respond(response):
            await response(scope, receive, secured_send)

        async def deny(status, detail):
            if kind == "websocket":
                return await send({"type": "websocket.close", "code": 1008})
            return await respond(JSONResponse({"detail": detail}, status_code=status))

        if not HOST.fullmatch(host):
            return await deny(403, "Loopback only")
        if kind == "websocket" or method not in {"GET", "HEAD", "OPTIONS"}:
            if headers.get(b"origin") != real_origin:
                return await deny(403, "Same-origin synthetic reviewer request required")

        cookie = SimpleCookie()
        try:
            cookie.load(headers.get(b"cookie", b"").decode("latin-1"))
            token = cookie[COOKIE].value if COOKIE in cookie else ""
        except CookieError:
            token = ""
        now = time.monotonic()
        for old, record in tuple(self.sessions.items()):
            if record.expires <= now:
                self.revoke(old)
        session = self.sessions.get(token)

        if kind == "http" and path == "/login":
            if method in {"GET", "HEAD"}:
                if session:
                    return await respond(RedirectResponse("/", status_code=303))
                return await respond(self.login_page())
            if method != "POST":
                return await deny(405, "Use the guest login form")
            request = Request(scope, receive)
            if request.headers.get("content-type", "").split(";")[0] != "application/x-www-form-urlencoded":
                return await deny(415, "Use the guest login form")
            body = bytearray()
            async for block in request.stream():
                if len(body) + len(block) > 2048:
                    return await deny(413, "Login form is too large")
                body.extend(block)
            values = parse_qs(body.decode("utf-8", errors="replace"), max_num_fields=4) if body.count(b"&") < 4 else {}
            id_bytes = values.get("guest_id", [""])[0].encode("utf-8")
            password = values.get("password", [""])[0].encode("utf-8")
            if not (hmac.compare_digest(id_bytes, b"guest") and hmac.compare_digest(password, b"chakra-demo")):
                return await respond(self.login_page("Guest ID or password does not match.", 401))
            if session:
                self.revoke(token)
            if len(self.sessions) >= 24:
                return await deny(429, "Synthetic reviewer session capacity reached")
            sid = secrets.token_urlsafe(32)
            self.sessions[sid] = Session(time.monotonic() + LIFETIME)
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(COOKIE, sid, max_age=LIFETIME, httponly=True, samesite="strict", path="/")
            return await respond(response)

        if kind == "http" and path == "/health" and method in {"GET", "HEAD"}:
            return await respond(JSONResponse({"status": "ok", "mode": "isolated-synthetic-guest"}))
        if session is None:
            if kind == "http" and method == "GET" and (path == "/" or path in {"/v2/admin", "/v2/phone", "/v2/doctor", "/v2/doctor/history"}):
                return await respond(RedirectResponse("/login", status_code=303))
            return await deny(401, "Sign in to the local synthetic reviewer")

        if kind == "http" and path == "/logout":
            if method != "POST":
                return await deny(405, "Use the sign-out button")
            self.revoke(token)
            response = RedirectResponse("/login", status_code=303)
            response.delete_cookie(COOKIE, path="/", httponly=True, samesite="strict")
            return await respond(response)
        if kind == "http" and path == "/" and method in {"GET", "HEAD"}:
            return await respond(FileResponse(STATIC_ROOT / "index.html", media_type="text/html"))
        if kind == "http" and path in {"/api/v2/demo-videos", f"/judge/{media.name}"} and method in {"GET", "HEAD"}:
            if path.startswith("/judge/"):
                return await respond(FileResponse(media, media_type="video/mp4"))
            return await respond(JSONResponse({"videos": [{"name": media.name, "stream_url": f"/judge/{media.name}",
                "format": "mp4", "size_bytes": media.stat().st_size}]}))

        matched_room = ROOM.match(path)
        if matched_room and matched_room[1] not in session.rooms:
            return await deny(404, "Synthetic room not found in this session")
        if kind == "websocket" and not matched_room:
            return await deny(404, "Synthetic room not found")
        if not (path.startswith(("/v2/", "/api/v2/", "/ws/v2/", "/api/voice/", "/api/demo/")) or path in {"/logo.png", "/api/warmup", "/health"}):
            return await deny(404, "Not provided in the synthetic reviewer")
        if path.endswith("/signoff") or "/export-fl-manifest" in path or (
            kind == "http" and method not in {"GET", "HEAD", "OPTIONS"} and not (
                path in {"/api/v2/rooms", "/api/voice/transcribe", "/api/voice/alert", "/api/voice/qa", "/api/demo/analyze"}
                or (matched_room and path.rsplit("/", 1)[-1] in {
                    "config", "patient-consent", "doctor-start", "voice-note", "finding-review",
                    "end-report", "admin-test-frame",
                })
            )
        ):
            return await deny(403, "This action is disabled in the local synthetic reviewer")
        if method == "POST" and path == "/api/v2/rooms" and len(session.rooms) >= 6:
            return await deny(429, "Synthetic session already contains six rooms")
        role = "operator" if path == "/api/v2/rooms" or path.endswith(("/config", "/admin-test-frame", "/admin", "/phone")) else "clinician"
        # After verifying the real same-origin request and the local session, use
        # only the existing isolated fictional roles. Caller assertions are discarded.
        parts = [(k, v) for k, v in scope["headers"] if k.lower() not in {b"x-goog-iap-jwt-assertion", b"origin"}]
        parts += [(b"x-goog-iap-jwt-assertion", role.encode()), (b"origin", f"https://{host}".encode())]
        local_scope = {**scope, "headers": parts}

        if kind == "websocket":
            task = asyncio.create_task(main.app(local_scope, receive, send))
            try:
                while not task.done():
                    await asyncio.wait({task}, timeout=1.0)
                    if not task.done() and (self.sessions.get(token) is not session or session.expires <= time.monotonic()):
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        return await send({"type": "websocket.close", "code": 1008})
                await task
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            return

        is_create = path == "/api/v2/rooms" and method == "POST"

        async def record_room(message):
            if is_create and message["type"] == "http.response.body":
                try:
                    got = json.loads(message.get("body", b"{}"))
                    code = got.get("code", "")
                    if isinstance(code, str) and re.fullmatch(r"\d{6}", code):
                        session.rooms.add(code)
                except (ValueError, TypeError, AttributeError):
                    pass
            await secured_send(message)

        return await main.app(local_scope, receive, record_room)

    def revoke(self, sid):
        session = self.sessions.pop(sid, None)
        if session:
            for room in session.rooms:
                main.ROOMS.pop(room, None)
                # Leave bucket for a moment so an in-flight WebSocket's
                # cleanup can remove its own connection before the timer.
                if not any(main.SOCKETS.get(room, {}).values()):
                    main.SOCKETS.pop(room, None)

    @staticmethod
    def login_page(error="", status=200):
        markup = (STATIC_ROOT / "login.html").read_text(encoding="utf-8")
        warning = f'<p class="error" role="alert">{error}</p>' if error else ""
        return HTMLResponse(markup.replace("{{LOGIN_ERROR}}", warning), status_code=status)


app = GuestReviewer()
