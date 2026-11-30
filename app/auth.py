"""Login gate for the whole app: one admin password and a signed session cookie.

Password source, checked at every start, in order:
  1. <PREFIX>_PASSWORD env var (always wins; changing it logs everyone out).
     While it is set, changing the password in Settings is disabled, because
     the env var would overwrite it again on the next restart.
  2. the hash already stored in DATA_DIR/auth.json (set by 1, 3 or Settings).
     Removing the env var after a reset therefore KEEPS that password.
  3. first start with neither: a random password is generated, stored hashed,
     and printed ONCE to the container log.

Everything is denied unless the request carries a valid session cookie, except
the login page/endpoint, /api/health (Docker healthcheck) and /static assets.
This file is shared verbatim by MediaPulse and MediaForge — keep them in sync.
"""
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

log = logging.getLogger("auth")

SESSION_TTL = 30 * 24 * 3600          # 30 days
PUBLIC_PATHS = {"/login", "/api/login", "/api/logout", "/api/health"}
PUBLIC_PREFIXES = ("/static/",)
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
MIN_PASSWORD_LEN = 12
MAX_FAILS = 5                         # failed logins per client IP ...
FAIL_WINDOW = 300                     # ... within this many seconds -> locked out


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${_b64(salt)}${_b64(dk)}"


def verify_password(pw: str, stored: str) -> bool:
    try:
        algo, salt, dk = stored.split("$")
        if algo != "scrypt":
            return False
        test = hashlib.scrypt(pw.encode(), salt=_unb64(salt), n=2**14, r=8, p=1, dklen=32)
        return hmac.compare_digest(test, _unb64(dk))
    except (ValueError, TypeError):
        return False


class Auth:
    def __init__(self, app_name: str, data_dir: Path, env_prefix: str):
        self.app_name = app_name
        # browsers don't separate cookies by port, so apps sharing a host
        # (e.g. :8181 and :8191) need distinct cookie names
        self.cookie = f"{app_name.lower()}_session"
        self.file = data_dir / "auth.json"
        self.env_password = os.environ.get(f"{env_prefix}_PASSWORD", "")
        self.env_name = f"{env_prefix}_PASSWORD"
        self._hash = ""
        self._secret = ""
        self._key = b""
        self._fails: dict[str, list[float]] = {}

    # ---------- setup ----------

    def load(self) -> None:
        """Call once at startup, after DATA_DIR exists."""
        data = {}
        if self.file.exists():
            try:
                data = json.loads(self.file.read_text())
            except (OSError, ValueError):
                log.warning("auth.json unreadable; regenerating")
        changed = False
        if not data.get("secret"):
            data["secret"] = secrets.token_urlsafe(32)
            changed = True
        if self.env_password:
            if not verify_password(self.env_password, data.get("hash", "")):
                data["hash"] = hash_password(self.env_password)
                changed = True
        elif not data.get("hash"):
            pw = secrets.token_urlsafe(12)
            data["hash"] = hash_password(pw)
            changed = True
            log.warning(
                "\n" + "=" * 64 +
                f"\n  {self.app_name} login password (generated, shown once): {pw}"
                f"\n  Set {self.env_name} to choose your own."
                "\n" + "=" * 64)
        self._secret = data["secret"]
        self._set_hash(data["hash"], save=changed)

    def _set_hash(self, new_hash: str, save: bool = True) -> None:
        self._hash = new_hash
        # signing key depends on the password hash: a new password logs everyone out
        self._key = hashlib.sha256((self._secret + self._hash).encode()).digest()
        if save:
            self.file.write_text(json.dumps({"secret": self._secret, "hash": self._hash}))
            os.chmod(self.file, 0o600)

    # ---------- sessions ----------

    def _sign(self, payload: str) -> str:
        return _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())

    def new_session(self) -> str:
        payload = f"{int(time.time()) + SESSION_TTL}.{secrets.token_urlsafe(12)}"
        return f"{payload}.{self._sign(payload)}"

    def valid(self, token: str | None) -> bool:
        if not token or not self._key:
            return False
        try:
            exp, nonce, sig = token.split(".")
        except ValueError:
            return False
        if not hmac.compare_digest(sig, self._sign(f"{exp}.{nonce}")):
            return False
        return exp.isdigit() and int(exp) > time.time()

    # ---------- request checks ----------

    @staticmethod
    def _client_ip(request: Request) -> str:
        return request.client.host if request.client else "?"

    @staticmethod
    def _same_origin(request: Request) -> bool:
        """Browsers send Origin on cross-site POSTs; reject ones from other sites.
        No Origin (curl, same-origin GET) is fine — the SameSite cookie covers it."""
        origin = request.headers.get("origin")
        if not origin:
            return True
        o = urlsplit(origin).netloc.lower()
        hosts = {request.headers.get("host", "").lower(),
                 request.headers.get("x-forwarded-host", "").lower()}
        return o in hosts

    def _fail(self, ip: str) -> None:
        self._fails.setdefault(ip, []).append(time.time())

    def _locked(self, ip: str) -> bool:
        now = time.time()
        recent = [t for t in self._fails.get(ip, []) if now - t < FAIL_WINDOW]
        self._fails[ip] = recent
        return len(recent) >= MAX_FAILS

    def _set_cookie(self, request: Request, resp) -> None:
        https = (request.url.scheme == "https"
                 or request.headers.get("x-forwarded-proto") == "https")
        resp.set_cookie(self.cookie, self.new_session(), max_age=SESSION_TTL,
                        httponly=True, samesite="strict", secure=https, path="/")

    # ---------- wiring ----------

    def install(self, app: FastAPI) -> None:
        auth = self

        @app.middleware("http")
        async def require_login(request: Request, call_next):
            path = request.url.path
            if request.method not in SAFE_METHODS and not auth._same_origin(request):
                return JSONResponse({"detail": "Cross-origin request blocked"}, 403)
            if path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES):
                return await call_next(request)
            if not auth.valid(request.cookies.get(auth.cookie)):
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "Not authenticated"}, 401)
                return RedirectResponse("/login", 303)
            return await call_next(request)

        @app.get("/api/health", include_in_schema=False)
        async def health():
            return {"ok": True}

        @app.get("/login", include_in_schema=False)
        async def login_page():
            return HTMLResponse(LOGIN_HTML.replace("{{APP}}", auth.app_name))

        @app.post("/api/login", include_in_schema=False)
        async def login(request: Request):
            ip = auth._client_ip(request)
            if auth._locked(ip):
                return JSONResponse({"detail": "Too many attempts — wait a few minutes."}, 429)
            try:
                pw = str((await request.json()).get("password", ""))
            except ValueError:
                pw = ""
            if not verify_password(pw, auth._hash):
                auth._fail(ip)
                log.warning("failed login from %s", ip)
                return JSONResponse({"detail": "Wrong password"}, 401)
            auth._fails.pop(ip, None)
            resp = JSONResponse({"ok": True})
            auth._set_cookie(request, resp)
            return resp

        @app.get("/api/auth/info", include_in_schema=False)
        async def auth_info():
            return {"env_managed": bool(auth.env_password), "env_var": auth.env_name,
                    "min_length": MIN_PASSWORD_LEN}

        @app.post("/api/auth/password", include_in_schema=False)
        async def change_password(request: Request):
            # 403 (not 401) for a wrong current password, so the UI doesn't treat
            # it as "signed out" and bounce to the login page
            if auth.env_password:
                return JSONResponse({"detail": f"The password is set by {auth.env_name}. "
                                     "Remove that variable from the app config to manage "
                                     "it here (your current password is kept)."}, 409)
            ip = auth._client_ip(request)
            if auth._locked(ip):
                return JSONResponse({"detail": "Too many attempts — wait a few minutes."}, 429)
            try:
                body = await request.json()
            except ValueError:
                body = {}
            current, new = str(body.get("current", "")), str(body.get("new", ""))
            if not verify_password(current, auth._hash):
                auth._fail(ip)
                log.warning("failed password change from %s (wrong current password)", ip)
                return JSONResponse({"detail": "Current password is wrong."}, 403)
            if len(new) < MIN_PASSWORD_LEN:
                return JSONResponse({"detail": f"New password must be at least "
                                     f"{MIN_PASSWORD_LEN} characters."}, 400)
            auth._set_hash(hash_password(new))      # every other session is now invalid
            log.info("password changed from %s", ip)
            resp = JSONResponse({"ok": True})
            auth._set_cookie(request, resp)         # ...but keep this browser signed in
            return resp

        @app.post("/api/logout", include_in_schema=False)
        async def logout():
            resp = JSONResponse({"ok": True})
            resp.delete_cookie(auth.cookie, path="/")
            return resp


LOGIN_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{{APP}} — sign in</title>
<style>
  body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0f1115;
       font:15px/1.4 system-ui,sans-serif;color:#e6e6e6}
  form{background:#1a1d24;padding:28px;border-radius:12px;width:300px;
       box-shadow:0 8px 30px rgba(0,0,0,.4)}
  h1{margin:0 0 18px;font-size:20px;color:#fff}
  input{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid #333;
        background:#0f1115;color:#fff;font-size:15px}
  button{margin-top:14px;width:100%;padding:10px;border:0;border-radius:8px;
         background:#e5a00d;color:#111;font-weight:700;font-size:15px;cursor:pointer}
  #err{color:#ff6b6b;min-height:1.4em;margin-top:10px;font-size:14px}
</style></head>
<body><form id="f">
  <h1>{{APP}}</h1>
  <input id="pw" type="password" placeholder="Password" autocomplete="current-password" autofocus required>
  <button>Sign in</button><div id="err"></div>
</form>
<script>
document.getElementById("f").addEventListener("submit", async (e) => {
  e.preventDefault();
  const r = await fetch("/api/login", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({password: document.getElementById("pw").value})});
  if (r.ok) { location.href = "/"; return; }
  document.getElementById("err").textContent =
    (await r.json().catch(() => ({}))).detail || "Sign-in failed";
});
</script></body></html>
"""
