"""One-time VPS -> VPS data migration.

How it works (no SSH access or passwords needed):
  1. The source VPS (where the bot runs) starts a small token-protected HTTP server.
  2. A temporary Cloudflare "quick tunnel" makes it reachable from the internet.
  3. For every destination VPS the owner gets ONE command to paste into that VPS's terminal
     (e.g. in its sshx web terminal). It streams the data straight from the source and
     unpacks it - nothing is stored in between.
Each destination has its own secret token; a token stops working once its restore is confirmed.
"""
import http.server
import os
import platform
import re
import secrets
import shutil
import subprocess
import threading
import time
import urllib.request
import zlib
from pathlib import Path

DUMP_DIR = "/var/tmp/vps-migration"   # database dump + package list land here (and get copied)
BIN_DIR = Path(__file__).resolve().parent / "bin"

DEFAULT_PATHS = [
    "/home", "/root", "/opt", "/srv", "/var/www",
    "/etc/pterodactyl", "/var/lib/pterodactyl",
    "/etc/nginx", "/etc/letsencrypt",
]

TUNNEL_RE = re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com")


def parse_paths(text: str) -> list[str]:
    paths = []
    for p in re.split(r"[,\n ]+", text or ""):
        p = p.strip()
        if p.startswith("/") and p != "/" and ".." not in p.split("/"):
            paths.append(p.rstrip("/"))
    return paths


def estimate_size(paths: list[str], timeout: int = 180) -> int | None:
    existing = [p for p in paths if os.path.exists(p)]
    if not existing:
        return 0
    try:
        out = subprocess.run(["du", "-sb", *existing], capture_output=True, text=True, timeout=timeout)
        total = 0
        for line in out.stdout.splitlines():
            if line.strip():
                total += int(line.split()[0])
        return total
    except Exception:
        return None


# ---------- cloudflared tunnel ----------
def find_cloudflared() -> str:
    found = shutil.which("cloudflared")
    if found:
        return found
    local = BIN_DIR / "cloudflared"
    if local.exists():
        return str(local)
    arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64",
            "armv7l": "arm"}.get(platform.machine().lower())
    if not arch:
        raise RuntimeError(f"Unsupported CPU architecture for cloudflared: {platform.machine()}")
    BIN_DIR.mkdir(exist_ok=True)
    url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-{arch}"
    tmp = BIN_DIR / "cloudflared.part"
    urllib.request.urlretrieve(url, tmp)
    os.chmod(tmp, 0o755)
    os.replace(tmp, local)
    return str(local)


def extract_tunnel_url(line: str) -> str | None:
    m = TUNNEL_RE.search(line)
    if m and m.group(1) != "api":
        return m.group(0)
    return None


def start_tunnel(port: int, timeout: int = 90):
    binary = find_cloudflared()
    proc = subprocess.Popen(
        [binary, "tunnel", "--no-autoupdate", "--url", f"http://127.0.0.1:{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    holder: dict = {}
    ready = threading.Event()

    def reader():
        for line in proc.stdout:  # keep draining so the pipe never fills up
            url = extract_tunnel_url(line)
            if url and "url" not in holder:
                holder["url"] = url
                ready.set()

    threading.Thread(target=reader, daemon=True).start()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if ready.wait(0.5):
            return proc, holder["url"]
        if proc.poll() is not None:
            raise RuntimeError("cloudflared exited before the tunnel was ready")
    proc.terminate()
    raise RuntimeError("The secure tunnel did not start in time")


# ---------- session ----------
class Destination:
    def __init__(self, idx: int):
        self.idx = idx
        self.token = secrets.token_urlsafe(24)
        self.state = "waiting"      # waiting | downloading | sent | done | failed
        self.raw = 0                # bytes (uncompressed) streamed so far
        self.error = ""
        self.active = False
        self.sent_at = 0.0


class MigrationSession:
    def __init__(self, paths: list[str], destinations: int = 2, ttl_seconds: int = 3 * 3600, db: dict | None = None):
        self.paths = list(paths)
        self.dests = [Destination(i + 1) for i in range(destinations)]
        self.ttl = ttl_seconds
        self.db = db or {}
        self.total: int | None = None
        self.public_url: str | None = None
        self.port = 0
        self.stage = "Starting..."
        self.notes: list[str] = []
        self.started = time.time()
        self.ready_at = 0.0
        self.cancelled = False
        self.stopped = False
        self._httpd = None
        self._tunnel = None

    # ---- lifecycle (blocking; run in a thread) ----
    def start(self) -> None:
        self.stage = "Preparing database dump and package list..."
        self.notes += self._prepare_extras()
        self.stage = "Measuring how much data will be copied..."
        self.total = estimate_size(self.all_paths())
        self.stage = "Starting the local transfer server..."
        self._start_server()
        self.stage = "Starting the secure tunnel (first run downloads cloudflared)..."
        self._tunnel, self.public_url = start_tunnel(self.port)
        self.ready_at = time.time()
        self.stage = "Ready - waiting for the destination VPS(es) to run their command"

    def stop(self) -> None:
        self.stopped = True
        if self._httpd:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
        if self._tunnel and self._tunnel.poll() is None:
            self._tunnel.terminate()
            try:
                self._tunnel.wait(5)
            except subprocess.TimeoutExpired:
                self._tunnel.kill()
        shutil.rmtree(DUMP_DIR, ignore_errors=True)

    def cancel(self) -> None:
        self.cancelled = True

    # ---- state ----
    def all_paths(self) -> list[str]:
        return self.paths + [DUMP_DIR]

    def existing_rel_paths(self) -> list[str]:
        return [p.lstrip("/") for p in self.all_paths() if os.path.exists(p)]

    def find(self, token: str) -> Destination | None:
        for d in self.dests:
            if secrets.compare_digest(d.token, token):
                return d
        return None

    def expired(self) -> bool:
        return bool(self.ready_at) and time.time() - self.ready_at > self.ttl

    def finished(self) -> bool:
        if all(d.state == "done" for d in self.dests):
            return True
        # all streams finished but a destination never confirmed: stop waiting after 90s
        if all(d.state in ("sent", "done") for d in self.dests):
            return time.time() - max(d.sent_at for d in self.dests) > 90
        return False

    def commands(self) -> list[str]:
        return [f"curl -fsSL {self.public_url}/r/{d.token}/restore.sh | bash" for d in self.dests]

    def restore_script(self, d: Destination) -> str:
        return f'''#!/usr/bin/env bash
set -o pipefail
BASE="{self.public_url}"
TOKEN="{d.token}"
ROOT="${{RESTORE_ROOT:-/}}"
if [ "$(id -u)" -ne 0 ]; then echo "Please run this as root."; exit 1; fi
command -v curl >/dev/null 2>&1 || {{ echo "curl is required."; exit 1; }}
command -v tar >/dev/null 2>&1 || {{ echo "tar is required."; exit 1; }}
echo "=================================================="
echo " Copying data from the source VPS to this machine"
echo " Files with the same path will be overwritten."
echo " Keep this window open until it says Done."
echo "=================================================="
mkdir -p "$ROOT"
if curl -fL --progress-bar "$BASE/d/$TOKEN" | tar -xzpf - --numeric-owner -C "$ROOT"; then
  curl -fsS -X POST "$BASE/done/$TOKEN" >/dev/null 2>&1 || true
  echo
  echo "Done! All data was restored."
  if [ -f "$ROOT{DUMP_DIR}/database.sql" ]; then
    echo "Database dump: {DUMP_DIR}/database.sql  (import it with: mysql < {DUMP_DIR}/database.sql)"
  fi
  if [ -f "$ROOT{DUMP_DIR}/apt-manual-packages.txt" ]; then
    echo "Installed packages list: {DUMP_DIR}/apt-manual-packages.txt"
  fi
else
  echo
  echo "Transfer failed. You can run the same command again to retry."
  exit 1
fi
'''

    # ---- internals ----
    def _prepare_extras(self) -> list[str]:
        notes = []
        os.makedirs(DUMP_DIR, exist_ok=True)
        os.chmod(DUMP_DIR, 0o700)
        try:
            out = subprocess.run(["apt-mark", "showmanual"], capture_output=True, text=True, timeout=60)
            if out.returncode == 0 and out.stdout.strip():
                Path(DUMP_DIR, "apt-manual-packages.txt").write_text(out.stdout)
        except Exception:
            pass

        dump_path = Path(DUMP_DIR, "database.sql")
        attempts = [("all databases", ["mysqldump", "-u", "root", "--all-databases",
                                       "--single-transaction", "--routines", "--events"], {})]
        if self.db.get("name"):
            attempts.append(("panel database only", [
                "mysqldump", "-h", self.db.get("host", "127.0.0.1"), "-u", self.db.get("user", ""),
                "--single-transaction", "--routines", self.db["name"]],
                {"MYSQL_PWD": self.db.get("password", "")}))
        for label, cmd, extra_env in attempts:
            try:
                with open(dump_path, "wb") as out:
                    r = subprocess.run(cmd, stdout=out, stderr=subprocess.DEVNULL,
                                       env={**os.environ, **extra_env}, timeout=600)
                if r.returncode == 0 and dump_path.stat().st_size > 0:
                    notes.append(f"Database dump included ({label}).")
                    return notes
            except Exception:
                pass
            dump_path.unlink(missing_ok=True)
        notes.append("No database dump could be created (mysqldump failed) - databases were NOT included.")
        return notes

    def _start_server(self) -> None:
        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self))
        self._httpd.daemon_threads = True
        self.port = self._httpd.server_address[1]
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()


def make_handler(session: MigrationSession):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"   # connection close marks the end of the stream

        def log_message(self, fmt, *args):
            pass

        def _text(self, code: int, body: str, ctype: str = "text/plain; charset=utf-8"):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _refuse_script(self, why: str):
            # `curl | bash` hides HTTP errors, so answer with a script that explains the problem
            self._text(200, f'echo "{why}"\nexit 1\n')

        def do_GET(self):
            m = re.fullmatch(r"/r/([\w-]+)/restore\.sh", self.path, re.ASCII)
            if m:
                if session.cancelled or session.stopped:
                    return self._refuse_script("This migration session is closed. Start a new one with /migrate start.")
                d = session.find(m.group(1))
                if not d:
                    return self._refuse_script("Invalid or expired command. Use the one from your DM.")
                if d.state == "done":
                    return self._refuse_script("This command was already used successfully.")
                return self._text(200, session.restore_script(d))
            if session.cancelled or session.stopped:
                return self._text(410, "This migration session is closed.\n")
            m = re.fullmatch(r"/d/([\w-]+)", self.path, re.ASCII)
            if m:
                d = session.find(m.group(1))
                if not d or d.state == "done":
                    return self._text(404, "Not found.\n")
                return self._stream(d)
            self._text(404, "Not found.\n")

        def do_POST(self):
            m = re.fullmatch(r"/done/([\w-]+)", self.path, re.ASCII)
            d = session.find(m.group(1)) if m else None
            if d and d.state in ("sent", "downloading"):
                d.state = "done"
                return self._text(200, "ok\n")
            self._text(404, "Not found.\n")

        def _stream(self, d: Destination):
            if d.active:
                return self._text(409, "A transfer for this destination is already running.\n")
            paths = session.existing_rel_paths()
            if not paths:
                return self._text(500, "Nothing to send.\n")
            d.active, d.state, d.raw, d.error = True, "downloading", 0, ""
            proc = None
            try:
                proc = subprocess.Popen(
                    ["tar", "-cf", "-", "--numeric-owner", "--ignore-failed-read",
                     "--warning=no-file-changed", "--warning=no-file-removed", "-C", "/", *paths],
                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                self.send_response(200)
                self.send_header("Content-Type", "application/gzip")
                self.end_headers()
                comp = zlib.compressobj(1, zlib.DEFLATED, 31)   # gzip format, fast level
                while True:
                    if session.cancelled or session.stopped:
                        raise RuntimeError("session closed")
                    chunk = proc.stdout.read(1 << 20)
                    if not chunk:
                        break
                    d.raw += len(chunk)
                    out = comp.compress(chunk)
                    if out:
                        self.wfile.write(out)
                self.wfile.write(comp.flush())
                rc = proc.wait()
                if rc > 1:   # 1 = "some files changed while reading", fine on a live system
                    raise RuntimeError(f"tar exited with code {rc}")
                d.state, d.sent_at = "sent", time.time()
            except Exception as e:
                d.state = "failed"
                d.error = ("destination disconnected"
                           if isinstance(e, (BrokenPipeError, ConnectionResetError)) else str(e))
                if proc and proc.poll() is None:
                    proc.kill()
                    proc.wait()     # don't leave a zombie tar process behind
            finally:
                d.active = False
                if proc and proc.stdout:
                    try:
                        proc.stdout.close()
                    except Exception:
                        pass

    return Handler
