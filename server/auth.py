"""Admin login: scrypt password hash, per-IP lockout, persistent expiring sessions,
and constant-time bearer-token checks for the machine endpoints."""

import asyncio
import hashlib
import hmac
import os
import secrets
import time

from aiohttp import web

from server import identity_store as store

SESSION_COOKIE = "gs_session"
KNOWN_DEFAULT_PASSWORDS = ("adminpass", "admin", "change-me")

SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1

MAX_FAILURES = 10
LOCKOUT_SECONDS = 15 * 60
MAX_BACKOFF_SECONDS = 300


def hash_password(password, salt=None):
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(password, stored):
    try:
        scheme, n, r, p, salt_hex, digest_hex = stored.split("$")
        if scheme != "scrypt":
            return False
        digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex),
                                n=int(n), r=int(r), p=int(p), dklen=len(digest_hex) // 2)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def validate_admin_hash(stored):
    """Startup check: refuse a missing/garbled hash or one of a known default password."""
    if not stored:
        raise RuntimeError("ADMIN_PASSWORD_HASH is not set. Create one with: python -m tools.hash_password")
    if stored.count("$") != 5 or not stored.startswith("scrypt$"):
        raise RuntimeError("ADMIN_PASSWORD_HASH is malformed. Create one with: python -m tools.hash_password")
    for default in KNOWN_DEFAULT_PASSWORDS:
        if verify_password(default, stored):
            raise RuntimeError(f"ADMIN_PASSWORD_HASH is the hash of the default password {default!r}; pick another")


def check_bearer(request, expected):
    """True if the request carries `Authorization: Bearer <expected>` (constant-time compare)."""
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not expected:
        return False
    return hmac.compare_digest(token.encode(), expected.encode())


def require_bearer(request, expected, what="token"):
    if not check_bearer(request, expected):
        raise web.HTTPUnauthorized(text=f"bad {what}")


def client_ip(request, trust_proxy=False):
    # X-Forwarded-For is client-controlled unless a trusted proxy sets it
    if trust_proxy:
        forwarded = request.headers.get("X-Forwarded-For", "")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.remote or "?"


def lockout_status(ip, now=None):
    """(allowed, retry_after_seconds). Exponential backoff after each failure,
    hard lock for 15 minutes once MAX_FAILURES consecutive failures are reached."""
    now = now if now is not None else time.time()
    conn = store.connect()
    try:
        last_ok = conn.execute("SELECT MAX(ts) FROM login_attempts WHERE ip = ? AND success = 1", (ip,)).fetchone()[0]
        fails = [r[0] for r in conn.execute(
            "SELECT ts FROM login_attempts WHERE ip = ? AND success = 0 AND ts > ? ORDER BY ts DESC",
            (ip, max(last_ok or 0, now - LOCKOUT_SECONDS)))]
    finally:
        conn.close()

    if not fails:
        return True, 0
    if len(fails) >= MAX_FAILURES:
        return False, max(0, int(fails[0] + LOCKOUT_SECONDS - now) + 1)
    wait = min(2 ** (len(fails) - 1), MAX_BACKOFF_SECONDS)
    retry = fails[0] + wait - now
    return (retry <= 0), max(0, int(retry) + 1)


def record_attempt(ip, success, now=None):
    conn = store.connect()
    try:
        conn.execute("INSERT INTO login_attempts (ip, ts, success) VALUES (?, ?, ?)",
                     (ip, now if now is not None else time.time(), int(success)))
        conn.execute("DELETE FROM login_attempts WHERE ts < ?", ((now or time.time()) - 7 * 86400,))
        conn.commit()
    finally:
        conn.close()


def _hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(ttl_seconds, now=None):
    now = now if now is not None else time.time()
    token = secrets.token_urlsafe(32)
    conn = store.connect()
    try:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        conn.execute("INSERT INTO sessions (token_hash, created_at, last_seen_at, expires_at) VALUES (?, ?, ?, ?)",
                     (_hash_token(token), now, now, now + ttl_seconds))
        conn.commit()
    finally:
        conn.close()
    return token


def validate_session(token, idle_seconds, now=None):
    if not token:
        return False
    now = now if now is not None else time.time()
    conn = store.connect()
    try:
        row = conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (_hash_token(token),)).fetchone()
        if row is None:
            return False
        if row["expires_at"] < now or now - row["last_seen_at"] > idle_seconds:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (row["token_hash"],))
            conn.commit()
            return False
        if now - row["last_seen_at"] > 30:  # don't write on every request
            conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (now, row["token_hash"]))
            conn.commit()
        return True
    finally:
        conn.close()


def delete_session(token):
    conn = store.connect()
    try:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(token or ""),))
        conn.commit()
    finally:
        conn.close()


class Auth:
    def __init__(self, settings, login_template, exempt_paths=()):
        self.settings = settings
        self.login_template = login_template
        # paths with their own auth (ingest token, internal token) or intentionally public
        self.exempt_paths = {"/login", "/healthz", *exempt_paths}
        self.exempt_prefixes = ("/static/", "/internal/")   # /internal has its own bearer token

    @web.middleware
    async def middleware(self, request, handler):
        if request.path in self.exempt_paths or request.path.startswith(self.exempt_prefixes):
            return await handler(request)

        token = request.cookies.get(SESSION_COOKIE)
        ok = await asyncio.to_thread(validate_session, token, self.settings.session_idle_minutes * 60)
        if not ok:
            if request.path.startswith("/api/") or request.path.startswith(("/stream/", "/snapshot/")):
                raise web.HTTPUnauthorized(text="login required")
            raise web.HTTPFound("/login")
        return await handler(request)

    def _page(self, error="", status=200):
        from html import escape
        return web.Response(text=self.login_template.replace("{{error}}", escape(error)),
                            content_type="text/html", status=status)

    async def login_page(self, request):
        return self._page()

    async def login_submit(self, request):
        ip = client_ip(request, self.settings.trust_proxy)
        allowed, retry = await asyncio.to_thread(lockout_status, ip)
        if not allowed:
            resp = self._page(f"Too many attempts. Try again in {retry} s.", 429)
            resp.headers["Retry-After"] = str(retry)
            return resp

        form = await request.post()
        password = str(form.get("password", ""))
        ok = await asyncio.to_thread(verify_password, password, self.settings.admin_password_hash)
        await asyncio.to_thread(record_attempt, ip, ok)
        if not ok:
            return self._page("Wrong password", 401)

        token = await asyncio.to_thread(create_session, self.settings.session_ttl_hours * 3600)
        response = web.HTTPFound("/")
        response.set_cookie(
            SESSION_COOKIE, token, httponly=True, samesite="Strict",
            secure=self.settings.cookie_secure, max_age=int(self.settings.session_ttl_hours * 3600),
        )
        return response

    async def logout(self, request):
        await asyncio.to_thread(delete_session, request.cookies.get(SESSION_COOKIE))
        response = web.HTTPFound("/login")
        response.del_cookie(SESSION_COOKIE)
        return response
