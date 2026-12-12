"""The website of the backup bot (runs INSIDE the bot process, default http://<vps-ip>:3000).

* The site is named after the Discord bot (name + avatar are read from the bot account).
* Admin accounts are created in the terminal (first start of `python bot.py`, the installer, or
  `python webpanel.py create-admin`). There is no public sign-up.
* From the site an admin can start / stop a backup, watch it live, see every backup with its Gofile
  link + password, and change colours, animation and background of the whole site.
* Backups started here are also DMed to the owner(s), exactly like `/backup`.

Everything is stored in <DATA_DIR>/web.json (permissions 600): users (PBKDF2 hashes), theme, backup list
(this file DOES hold the Gofile link + password - that is what the Backups page shows).
"""
from __future__ import annotations

import asyncio
import getpass
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

from aiohttp import web

import config as C

log = logging.getLogger("backup-bot.web")

WEB_DIR = C.BASE_DIR / "web"
DB_PATH = C.DATA_DIR / "web.json"
BG_DIR = C.DATA_DIR / "web-bg"

PBKDF_ITER = 260_000
SESSION_TTL = 7 * 24 * 3600
COOKIE = "bb_session"
MAX_BACKUPS = 300
MAX_UPLOAD = 8 * 1024 * 1024
USER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")

# ------------------------------------------------------------------ theme
DEFAULT_THEME = {
    "preset": "nebula",
    "mode": "dark",                 # dark | light
    "accent": "#8b5cf6",
    "accent2": "#22d3ee",
    "accent3": "#f472b6",
    "baseDark": "#0a0918",
    "baseLight": "#eef0fb",
    "anim": "aurora",               # aurora | particles | stars | waves | gradient | none
    "animSpeed": 1.0,               # 0.2 - 3
    "animDensity": 1.0,             # 0.3 - 2
    "bgImage": "",                  # "" | /bg/<file> | https://...
    "bgFit": "cover",               # cover | contain | tile
    "bgBlur": 0,                    # px 0 - 40
    "bgDim": 35,                    # % 0 - 90
    "glass": 62,                    # card opacity % 20 - 95
    "radius": 18,                   # px 0 - 30
    "font": "sans",                 # sans | rounded | mono | serif
    "tagline": "Backup console",
}
_HEX = re.compile(r"^#[0-9a-fA-F]{6}$")
_BG_LOCAL = re.compile(r"^/bg/bg-[0-9a-f]{12}\.(png|jpg|gif|webp)$")
_BG_URL = re.compile(r"^https?://[^\s\"'()<>\\]{3,480}$")
_ENUMS = {
    "mode": ("dark", "light"),
    "anim": ("aurora", "particles", "stars", "waves", "gradient", "none"),
    "bgFit": ("cover", "contain", "tile"),
    "font": ("sans", "rounded", "mono", "serif"),
}


def _num(v, lo, hi, default, integer=False):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    if x != x:  # NaN
        return default
    x = max(lo, min(hi, x))
    return int(round(x)) if integer else round(x, 2)


def clean_theme(raw: dict | None, base: dict | None = None) -> dict:
    """Keep only known keys and force every value into its allowed range."""
    out = dict(base or DEFAULT_THEME)
    raw = raw if isinstance(raw, dict) else {}
    for key in ("accent", "accent2", "accent3", "baseDark", "baseLight"):
        v = raw.get(key)
        if isinstance(v, str) and _HEX.match(v):
            out[key] = v.lower()
    for key, allowed in _ENUMS.items():
        if raw.get(key) in allowed:
            out[key] = raw[key]
    out["animSpeed"] = _num(raw.get("animSpeed", out["animSpeed"]), 0.2, 3, out["animSpeed"])
    out["animDensity"] = _num(raw.get("animDensity", out["animDensity"]), 0.3, 2, out["animDensity"])
    out["bgBlur"] = _num(raw.get("bgBlur", out["bgBlur"]), 0, 40, out["bgBlur"], True)
    out["bgDim"] = _num(raw.get("bgDim", out["bgDim"]), 0, 90, out["bgDim"], True)
    out["glass"] = _num(raw.get("glass", out["glass"]), 20, 95, out["glass"], True)
    out["radius"] = _num(raw.get("radius", out["radius"]), 0, 30, out["radius"], True)
    if isinstance(raw.get("preset"), str) and re.fullmatch(r"[a-z0-9_-]{1,20}", raw["preset"]):
        out["preset"] = raw["preset"]
    if "bgImage" in raw:
        v = raw["bgImage"]
        if v == "" or (isinstance(v, str) and (_BG_LOCAL.match(v) or _BG_URL.match(v))):
            out["bgImage"] = v
    if isinstance(raw.get("tagline"), str):
        out["tagline"] = re.sub(r"[\x00-\x1f<>]", "", raw["tagline"]).strip()[:48]
    return out


# ------------------------------------------------------------------ storage
def hash_pw(pw: str, salt: bytes | None = None, it: int = PBKDF_ITER) -> dict:
    salt = salt or secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), salt, it)
    return {"salt": salt.hex(), "hash": h.hex(), "iter": it}


def check_pw(pw: str, rec: dict) -> bool:
    try:
        h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(rec["salt"]), int(rec["iter"]))
        return hmac.compare_digest(h.hex(), rec["hash"])
    except (KeyError, ValueError, TypeError):
        return False


_DUMMY = hash_pw("dummy-password-for-timing")


class WebStore:
    """web.json - re-read automatically when another process (the CLI) changes it."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._mtime = -1
        self.data: dict = {}
        self._reset()
        self.refresh()

    def _reset(self) -> None:
        self.data = {"users": {}, "theme": dict(DEFAULT_THEME), "backups": []}

    def refresh(self) -> None:
        with self._lock:
            try:
                mt = self.path.stat().st_mtime_ns
            except OSError:
                return
            if mt == self._mtime:
                return
            try:
                loaded = json.loads(self.path.read_text())
            except (ValueError, OSError):
                return
            if isinstance(loaded, dict):
                self._reset()
                if isinstance(loaded.get("users"), dict):
                    self.data["users"] = loaded["users"]
                self.data["theme"] = clean_theme(loaded.get("theme"))
                if isinstance(loaded.get("backups"), list):
                    self.data["backups"] = loaded["backups"][:MAX_BACKUPS]
            self._mtime = mt

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(self.data, f, indent=1)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
                self._mtime = self.path.stat().st_mtime_ns
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # ---- users ----
    def users(self) -> dict:
        self.refresh()
        return self.data["users"]

    def has_users(self) -> bool:
        return bool(self.users())

    def create_user(self, name: str, password: str, role: str = "admin") -> None:
        name = name.strip()
        if not USER_RE.match(name):
            raise ValueError("Username: 3-32 characters, letters, numbers, . _ - only.")
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters.")
        if len(password) > 200:
            raise ValueError("Password is too long.")
        with self._lock:
            self.refresh()
            if name.lower() in self.data["users"]:
                raise ValueError("That username already exists.")
            self.data["users"][name.lower()] = {"name": name, "role": role, "created": time.time(),
                                                **hash_pw(password)}
            self.save()

    def set_password(self, name: str, password: str) -> None:
        if len(password) < 8:
            raise ValueError("Password must be at least 8 characters.")
        if len(password) > 200:
            raise ValueError("Password is too long.")
        with self._lock:
            self.refresh()
            u = self.data["users"].get(name.lower())
            if not u:
                raise ValueError("No such user.")
            u.update(hash_pw(password))
            self.save()

    def delete_user(self, name: str) -> bool:
        with self._lock:
            self.refresh()
            if self.data["users"].pop(name.lower(), None) is None:
                return False
            self.save()
            return True

    # ---- theme ----
    def theme(self) -> dict:
        self.refresh()
        return dict(self.data["theme"])

    def set_theme(self, raw: dict) -> dict:
        with self._lock:
            self.refresh()
            self.data["theme"] = clean_theme(raw, self.data["theme"])
            self.save()
            return dict(self.data["theme"])

    # ---- backups ----
    def backups(self) -> list[dict]:
        self.refresh()
        return list(self.data["backups"])

    def add_backup(self, rec: dict) -> str:
        with self._lock:
            self.refresh()
            rec = {**rec, "id": secrets.token_hex(5)}
            self.data["backups"].insert(0, rec)
            del self.data["backups"][MAX_BACKUPS:]
            self.save()
            return rec["id"]

    def delete_backup(self, bid: str) -> bool:
        with self._lock:
            self.refresh()
            before = len(self.data["backups"])
            self.data["backups"] = [b for b in self.data["backups"] if b.get("id") != bid]
            if len(self.data["backups"]) == before:
                return False
            self.save()
            return True


store = WebStore(DB_PATH)


def record_backup(result: dict | None, prog, title: str, by: str, ok: bool, error: str = "",
                  mode: str | None = None) -> str | None:
    """Called by bot.py when a backup run ends (Discord OR website). Keeps link + password for the site."""
    try:
        result = result or {}
        z = result.get("zip") or {}
        rec = {
            "time": time.time(),
            "ok": ok,
            "title": title,
            "by": by,
            "mode": mode or C.BACKUP_MODE,
            "link": result.get("link") or "",
            "password": result.get("password") or "",
            "size": z.get("size") or (getattr(prog, "uploaded", 0) if prog else 0),
            "src": z.get("src") or 0,
            "files": z.get("files") or 0,
            "name": z.get("name") or "",
            "sha256": z.get("sha256") or "",
            "took": int(time.time() - prog.started) if prog else 0,
            "zips": [{"name": x.get("name", ""), "size": x.get("size", 0)} for x in (result.get("zips") or [])][:200],
            "rows": [{"name": r.get("name", ""), "status": r.get("status", ""), "size": r.get("size") or 0}
                     for r in (result.get("rows") or [])][:300],
            "notes": [str(n)[:300] for n in (result.get("notes") or [])][:30],
            "error": error[:500],
        }
        return store.add_backup(rec)
    except Exception:
        log.exception("could not save the backup for the website")
        return None


# ------------------------------------------------------------------ sessions / security
SESS: dict[str, dict] = {}
_fails: dict[str, list[float]] = {}
LOCK_AFTER, LOCK_WINDOW = 5, 300


def _client_ip(request: web.Request) -> str:
    return request.remote or "?"


def _locked(ip: str) -> int:
    now = time.time()
    hits = [t for t in _fails.get(ip, []) if now - t < LOCK_WINDOW]
    _fails[ip] = hits
    if len(hits) >= LOCK_AFTER:
        return int(LOCK_WINDOW - (now - hits[0])) + 1
    return 0


def _new_session(user: str) -> str:
    now = time.time()
    for k in [k for k, v in SESS.items() if v["exp"] < now]:
        SESS.pop(k, None)
    tok = secrets.token_urlsafe(32)
    SESS[tok] = {"user": user.lower(), "exp": now + SESSION_TTL}
    return tok


def _session(request: web.Request) -> dict | None:
    tok = request.cookies.get(COOKIE)
    s = SESS.get(tok or "")
    if not s or s["exp"] < time.time() or s["user"] not in store.users():
        return None
    s["exp"] = time.time() + SESSION_TTL
    return s


def _drop_sessions(user: str, keep: str | None = None) -> None:
    for k in [k for k, v in SESS.items() if v["user"] == user.lower() and k != keep]:
        SESS.pop(k, None)


def _jr(data, status: int = 200) -> web.Response:
    return web.json_response(data, status=status, headers={"Cache-Control": "no-store"})


def _err(msg: str, status: int = 400) -> web.Response:
    return _jr({"error": msg}, status)


async def _json(request: web.Request) -> dict:
    if (request.content_length or 0) > 65536:
        raise web.HTTPRequestEntityTooLarge(max_size=65536, actual_size=request.content_length or 0)
    try:
        data = await request.json()
    except Exception:
        raise web.HTTPBadRequest(text='{"error":"Invalid request"}', content_type="application/json")
    if not isinstance(data, dict):
        raise web.HTTPBadRequest(text='{"error":"Invalid request"}', content_type="application/json")
    return data


PUBLIC_API = {"/api/public", "/api/login"}

CSP = ("default-src 'self'; img-src 'self' data: blob: https: http:; style-src 'self' 'unsafe-inline'; "
       "script-src 'self'; connect-src 'self'; font-src 'self' data:; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'")


@web.middleware
async def guard(request: web.Request, handler):
    path = request.path
    try:
        if path.startswith("/api/"):
            if request.method not in ("GET", "HEAD"):
                # same-origin only: custom header + Origin must match the Host we were called on
                if request.headers.get("X-Requested-With") != "bb":
                    return _err("Forbidden", 403)
                origin = request.headers.get("Origin")
                if origin and origin.split("://", 1)[-1] != request.host:
                    return _err("Forbidden", 403)
            if path not in PUBLIC_API:
                sess = _session(request)
                if not sess:
                    return _err("Please log in again.", 401)
                request["user"] = sess["user"]
        resp = await handler(request)
    except web.HTTPException as e:
        if path.startswith("/api/"):
            return _err(e.reason or "Error", e.status)
        raise
    except Exception:
        log.exception("web error on %s", path)
        return _err("Something went wrong on the server.", 500)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Content-Security-Policy", CSP)
    return resp


# ------------------------------------------------------------------ handlers
def _hooks(request: web.Request):
    return request.app["hooks"]


def _me(request: web.Request) -> dict:
    u = store.users().get(request["user"], {})
    return {"name": u.get("name", request["user"]), "role": u.get("role", "admin")}


async def h_index(request: web.Request) -> web.StreamResponse:
    resp = web.FileResponse(WEB_DIR / "index.html")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


async def h_public(request: web.Request) -> web.Response:
    info = _hooks(request).bot_info()
    sess = _session(request)
    return _jr({"bot": info, "theme": store.theme(), "needsSetup": not store.has_users(),
                "user": ({"name": store.users()[sess["user"]]["name"], "role": store.users()[sess["user"]]["role"]}
                         if sess else None)})


async def h_login(request: web.Request) -> web.Response:
    ip = _client_ip(request)
    wait = _locked(ip)
    if wait:
        return _err(f"Too many wrong attempts. Try again in {wait // 60 + 1} min.", 429)
    data = await _json(request)
    name = str(data.get("username", "")).strip().lower()[:64]
    pw = str(data.get("password", ""))[:200]
    rec = store.users().get(name)
    ok = await asyncio.to_thread(check_pw, pw, rec or _DUMMY)
    if not rec or not ok:
        _fails.setdefault(ip, []).append(time.time())
        log.warning("failed website login for %r from %s", name[:32], ip)
        await asyncio.sleep(0.6)
        return _err("Wrong username or password.", 401)
    _fails.pop(ip, None)
    tok = _new_session(name)
    resp = _jr({"ok": True, "user": {"name": rec["name"], "role": rec.get("role", "admin")}})
    secure = request.secure or request.headers.get("X-Forwarded-Proto") == "https"
    resp.set_cookie(COOKIE, tok, max_age=SESSION_TTL, httponly=True, samesite="Strict", secure=secure, path="/")
    log.info("website login: %s from %s", rec["name"], ip)
    return resp


async def h_logout(request: web.Request) -> web.Response:
    SESS.pop(request.cookies.get(COOKIE, ""), None)
    resp = _jr({"ok": True})
    resp.del_cookie(COOKIE, path="/")
    return resp


async def h_me(request: web.Request) -> web.Response:
    return _jr(_me(request))


async def h_overview(request: web.Request) -> web.Response:
    h = _hooks(request)
    ov = await h.overview()
    bks = store.backups()
    ov["backups"] = {"total": len(bks), "ok": sum(1 for b in bks if b.get("ok")),
                     "failed": sum(1 for b in bks if not b.get("ok"))}
    return _jr(ov)


async def h_servers(request: web.Request) -> web.Response:
    servers, notes = await _hooks(request).servers()
    return _jr({"servers": servers, "notes": notes})


async def h_backups(request: web.Request) -> web.Response:
    return _jr({"backups": store.backups()})


async def h_backup_delete(request: web.Request) -> web.Response:
    bid = request.match_info["id"]
    if not store.delete_backup(bid):
        return _err("Backup not found.", 404)
    return _jr({"ok": True})


async def h_backup_start(request: web.Request) -> web.Response:
    data = await _json(request)
    servers = bool(data.get("servers", True))
    panel = bool(data.get("panel", True))
    only = data.get("only") or None
    if only is not None:
        only = str(only).strip()[:100]
        if not re.fullmatch(r"[\w.\- ()\[\]]{1,100}", only):
            return _err("Invalid server.")
        servers = True
    mode = data.get("mode") or None
    if mode not in (None, "servers", "single", "per_server"):
        return _err("Invalid format.")
    level = data.get("level")
    if level is not None:
        try:
            level = int(level)
        except (TypeError, ValueError):
            return _err("Invalid compression level.")
        if not 0 <= level <= 9:
            return _err("Invalid compression level.")
    if not servers and not panel:
        return _err("Choose at least one: servers or panel.")
    who = _me(request)["name"]
    status = await _hooks(request).start_backup(
        {"servers": servers, "panel": panel, "only": only, "mode": mode, "level": level}, who)
    if status == "busy":
        return _err("A backup is already running.", 409)
    if status == "nodm":
        return _err("No owner could be reached by DM - the link and password would be lost.", 409)
    log.info("website backup started by %s", who)
    return _jr({"ok": True})


async def h_progress(request: web.Request) -> web.Response:
    return _jr(_hooks(request).snapshot())


async def h_cancel(request: web.Request) -> web.Response:
    return _jr({"ok": bool(_hooks(request).cancel())})


async def h_theme_get(request: web.Request) -> web.Response:
    return _jr(store.theme())


async def h_theme_set(request: web.Request) -> web.Response:
    data = await _json(request)
    if "reset" in data:
        BG_DIR.mkdir(parents=True, exist_ok=True)
        _wipe_backgrounds(keep=None)
        store.data["theme"] = dict(DEFAULT_THEME)
        store.save()
        return _jr(store.theme())
    img = data.get("bgImage")
    if isinstance(img, str) and img.startswith("/bg/") and not (BG_DIR / img[4:]).is_file():
        data["bgImage"] = ""
    return _jr(store.set_theme(data))


def _wipe_backgrounds(keep: str | None) -> None:
    if not BG_DIR.is_dir():
        return
    for p in BG_DIR.iterdir():
        if p.is_file() and p.name != keep:
            try:
                p.unlink()
            except OSError:
                pass


def _image_ext(head: bytes) -> str | None:
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


async def h_bg_upload(request: web.Request) -> web.Response:
    if (request.content_length or 0) > MAX_UPLOAD + 4096:
        return _err("Image is too big (max 8 MB).", 413)
    reader = await request.multipart()
    part = await reader.next()
    if part is None or part.name != "file":
        return _err("Choose an image first.")
    buf = bytearray()
    while True:
        chunk = await part.read_chunk(256 * 1024)
        if not chunk:
            break
        buf += chunk
        if len(buf) > MAX_UPLOAD:
            return _err("Image is too big (max 8 MB).", 413)
    ext = _image_ext(bytes(buf[:16]))
    if not ext:
        return _err("Only PNG, JPG, GIF or WEBP images are allowed.")
    BG_DIR.mkdir(parents=True, exist_ok=True)
    name = f"bg-{secrets.token_hex(6)}.{ext}"
    path = BG_DIR / name
    path.write_bytes(bytes(buf))
    os.chmod(path, 0o644)
    _wipe_backgrounds(keep=name)
    theme = store.set_theme({"bgImage": f"/bg/{name}"})
    return _jr(theme)


async def h_bg_file(request: web.Request) -> web.StreamResponse:
    name = request.match_info["name"]
    if not re.fullmatch(r"bg-[0-9a-f]{12}\.(png|jpg|gif|webp)", name):
        raise web.HTTPNotFound()
    path = BG_DIR / name
    if not path.is_file():
        raise web.HTTPNotFound()
    resp = web.FileResponse(path)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


async def h_users(request: web.Request) -> web.Response:
    me = _me(request)
    users = [{"name": u["name"], "role": u.get("role", "admin"), "created": u.get("created", 0)}
             for u in store.users().values()]
    return _jr({"users": sorted(users, key=lambda u: u["created"]), "can_manage": me["role"] == "owner"})


async def h_user_add(request: web.Request) -> web.Response:
    if _me(request)["role"] != "owner":
        return _err("Only the owner can add users.", 403)
    data = await _json(request)
    try:
        store.create_user(str(data.get("username", "")), str(data.get("password", "")), "admin")
    except ValueError as e:
        return _err(str(e))
    return _jr({"ok": True})


async def h_user_delete(request: web.Request) -> web.Response:
    if _me(request)["role"] != "owner":
        return _err("Only the owner can remove users.", 403)
    name = request.match_info["name"].lower()
    if name == request["user"]:
        return _err("You cannot remove yourself.")
    target = store.users().get(name)
    if target and target.get("role") == "owner":
        return _err("An owner can only be removed from the terminal.")
    if not store.delete_user(name):
        return _err("No such user.", 404)
    _drop_sessions(name)
    return _jr({"ok": True})


async def h_password(request: web.Request) -> web.Response:
    data = await _json(request)
    name = request["user"]
    rec = store.users().get(name)
    if not rec or not await asyncio.to_thread(check_pw, str(data.get("current", ""))[:200], rec):
        return _err("Your current password is wrong.", 403)
    try:
        store.set_password(name, str(data.get("new", "")))
    except ValueError as e:
        return _err(str(e))
    _drop_sessions(name, keep=request.cookies.get(COOKIE))
    return _jr({"ok": True})


# ------------------------------------------------------------------ app
def make_app(hooks) -> web.Application:
    app = web.Application(middlewares=[guard], client_max_size=MAX_UPLOAD + 65536)
    app["hooks"] = hooks
    r = app.router
    r.add_get("/", h_index)
    r.add_static("/static", WEB_DIR / "static", follow_symlinks=False)
    r.add_get("/bg/{name}", h_bg_file)
    r.add_get("/api/public", h_public)
    r.add_post("/api/login", h_login)
    r.add_post("/api/logout", h_logout)
    r.add_get("/api/me", h_me)
    r.add_get("/api/overview", h_overview)
    r.add_get("/api/servers", h_servers)
    r.add_get("/api/backups", h_backups)
    r.add_delete("/api/backups/{id}", h_backup_delete)
    r.add_post("/api/backup", h_backup_start)
    r.add_get("/api/progress", h_progress)
    r.add_post("/api/cancel", h_cancel)
    r.add_get("/api/theme", h_theme_get)
    r.add_post("/api/theme", h_theme_set)
    r.add_post("/api/background", h_bg_upload)
    r.add_get("/api/users", h_users)
    r.add_post("/api/users", h_user_add)
    r.add_delete("/api/users/{name}", h_user_delete)
    r.add_post("/api/password", h_password)
    return app


_runner: web.AppRunner | None = None


def _public_ip() -> str:
    try:
        import requests
        return requests.get("https://api.ipify.org", timeout=3).text.strip()
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "YOUR-VPS-IP"


async def start_web(hooks) -> None:
    """Start the website. Never raises: a busy port must not stop the Discord bot."""
    global _runner
    if not C.WEB_ENABLED:
        log.info("Website is disabled (WEB_ENABLED=false)")
        return
    try:
        _runner = web.AppRunner(make_app(hooks), access_log=None)
        await _runner.setup()
        await web.TCPSite(_runner, C.WEB_HOST, C.WEB_PORT).start()
    except OSError as e:
        log.error("Website could NOT start on %s:%s (%s). Is the port already used? Change WEB_PORT in .env.",
                  C.WEB_HOST, C.WEB_PORT, e)
        _runner = None
        return
    ip = await asyncio.to_thread(_public_ip)
    log.info("Website is running ->  http://%s:%s", ip, C.WEB_PORT)
    if not store.has_users():
        log.warning("No website admin exists yet. Create one:  cd %s && ./venv/bin/python webpanel.py create-admin",
                    C.BASE_DIR)


async def stop_web() -> None:
    global _runner
    if _runner is not None:
        try:
            await _runner.cleanup()
        finally:
            _runner = None


# ------------------------------------------------------------------ terminal (CLI)
def _ask_password(confirm: bool = True) -> str:
    while True:
        pw = getpass.getpass("  Password (min 8 characters): ")
        if len(pw) < 8:
            print("  ! Too short, try again.")
            continue
        if confirm and getpass.getpass("  Repeat password: ") != pw:
            print("  ! The passwords do not match, try again.")
            continue
        return pw


def create_admin_interactive(first: bool = False) -> bool:
    """Ask for username + password in the terminal. Returns True when an account was created."""
    print()
    print("=" * 56)
    print("  Website admin account" + ("  (first start)" if first else ""))
    print("  This login is for the backup website on port", C.WEB_PORT)
    print("=" * 56)
    try:
        while True:
            name = input("  Username: ").strip()
            if not USER_RE.match(name):
                print("  ! 3-32 characters: letters, numbers, . _ -")
                continue
            if name.lower() in store.users():
                print("  ! That username already exists.")
                continue
            break
        pw = _ask_password()
        store.create_user(name, pw, "owner")
    except (EOFError, KeyboardInterrupt):
        print("\n  Cancelled.")
        return False
    except ValueError as e:
        print("  !", e)
        return False
    print(f"\n  ✔ Admin '{name}' created. Open the website and log in.\n")
    return True


def ensure_admin_interactive() -> None:
    """Called when the bot starts: asks for the first admin if there is a terminal."""
    if not C.WEB_ENABLED or store.has_users():
        return
    if sys.stdin is not None and sys.stdin.isatty():
        while not store.has_users():
            if not create_admin_interactive(first=True):
                retry = input("  Try again? [Y/n]: ").strip().lower() if sys.stdin.isatty() else "n"
                if retry == "n":
                    break
    else:
        log.warning("No website admin yet and no terminal is attached. Run:  ./venv/bin/python webpanel.py create-admin")


def _cli() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "create-admin":
        sys.exit(0 if create_admin_interactive(first=not store.has_users()) else 1)
    elif cmd == "reset-password" and len(sys.argv) > 2:
        name = sys.argv[2]
        if name.lower() not in store.users():
            sys.exit(f"No such user: {name}")
        try:
            store.set_password(name, _ask_password())
        except ValueError as e:
            sys.exit(str(e))
        print("Password changed. (Restart the bot to log that user out everywhere.)")
    elif cmd == "list":
        for u in store.users().values():
            print(f"{u['name']:<24} {u.get('role', 'admin')}")
        if not store.users():
            print("(no website users yet)")
    elif cmd == "delete" and len(sys.argv) > 2:
        print("Deleted." if store.delete_user(sys.argv[2]) else "No such user.")
    else:
        print("Usage: python webpanel.py create-admin | list | reset-password <user> | delete <user>")


if __name__ == "__main__":
    _cli()
