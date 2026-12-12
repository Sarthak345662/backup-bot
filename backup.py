"""Backup job: every Wings server (one archive per server) + optional panel -> Gofile.

* Servers are found from the Wings node itself (volume folders + Wings API for the names),
  so it works even when the panel database is not set up.
* Every server gets its own archive named after the server, and an index file in the same
  Gofile folder tells you which archive belongs to which server (name + UUID).
* The panel files / Wings config / database are optional extras.
"""
import datetime as dt
import errno
import fcntl
import fnmatch
import hashlib
import mimetypes
import os
import re
import secrets
import shutil
import socket
import stat as stat_mod
import subprocess
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

import config as C
import cpuguard
import wings

INDEX_NAME = "00-BACKUP-INDEX.txt"


# ---------- live progress state (written by the worker thread, read by Discord) ----------
class Cancelled(Exception):
    """The person pressed Stop (or ran /cancel)."""


# the steps of a single-ZIP backup, in order (the bot draws them as an animated stepper)
PHASES = [("scan", "🔎", "Scan"), ("zip", "🗜️", "Zip"), ("verify", "🧪", "Verify"),
          ("upload", "📤", "Upload"), ("lock", "🔐", "Lock")]
_PHASE_BASE = {"scan": (0.00, 0.02), "zip": (0.02, 0.50), "verify": (0.52, 0.05),
               "upload": (0.57, 0.40), "lock": (0.97, 0.03)}


class Progress:
    def __init__(self):
        self.steps: list[dict] = []   # {"name","status": pending|active|done|failed|skipped,"note",
                                      #  "fraction" 0..1, "phase": compress|upload, "sent": bytes}
        self.stage = "Starting..."
        self.started = time.time()
        self.first_upload: float | None = None   # when the first byte went out (for speed/ETA)
        self.uploaded = 0             # bytes of finished uploads
        self.up_sent = 0              # bytes of the upload that is running right now (single mode)
        self.complete = False         # backup finished successfully
        self.done = False             # worker finished (success or not)
        self.cancel = threading.Event()   # set by the Stop button / /cancel
        # ---- single ZIP mode ----
        self.single = False
        self.phase = "scan"           # scan | zip | verify | upload | lock
        self.phase_frac = 0.0         # 0..1 inside the current phase
        self.src_total = 0            # bytes to read (0 = unknown)
        self.src_read = 0             # source bytes read so far
        self.zip_bytes = 0            # size of the zip so far
        self.files = 0
        self.items_total = 0          # "one zip per server" mode: how many zips, and how many are finished
        self.items_done = 0
        self.rate = 0.0               # smoothed bytes/s of the current phase
        self.guard_state = "ok"       # ok | limited (CPU cap active) | paused (VPS overloaded)
        self.guard_note = ""
        self.guard_cpu = 0
        self.guard_ram = 100
        self.abort_reason = ""        # set when the guard stops the backup
        self._rate_t = 0.0
        self._rate_b = 0.0

    # --- single mode helpers ---
    def set_phase(self, name: str, stage: str | None = None) -> None:
        self.phase, self.phase_frac, self.rate = name, 0.0, 0.0
        self._rate_t, self._rate_b = 0.0, 0.0
        if stage:
            self.stage = stage

    def note_bytes(self, total_bytes: float) -> None:
        """Feed the running byte count of the current phase -> smoothed speed."""
        now = time.time()
        if not self._rate_t:
            self._rate_t, self._rate_b = now, total_bytes
            return
        dt_ = now - self._rate_t
        if dt_ >= 1.0:
            inst = max(0.0, (total_bytes - self._rate_b) / dt_)
            self.rate = inst if not self.rate else 0.6 * self.rate + 0.4 * inst
            self._rate_t, self._rate_b = now, total_bytes

    def percent(self) -> float:
        if self.complete:
            return 1.0
        if self.single and self.items_total:
            if self.phase == "lock":
                return 0.99
            f = max(0.0, min(1.0, self.phase_frac))
            inner = {"zip": 0.6 * f, "verify": 0.6 + 0.05 * f, "upload": 0.65 + 0.35 * f}.get(self.phase, 0.0)
            return min(0.99, 0.01 + 0.98 * (self.items_done + inner) / self.items_total)
        if self.single:
            base, span = _PHASE_BASE.get(self.phase, (0.0, 0.0))
            return min(0.995, base + span * max(0.0, min(1.0, self.phase_frac)))
        if not self.steps:
            return 0.0
        total = 0.0
        for s in self.steps:
            if s["status"] in ("done", "failed", "skipped"):
                total += 1.0
            elif s["status"] == "active":
                total += min(0.99, s.get("fraction", 0.0))
        return min(1.0, total / len(self.steps))

    def live_uploaded(self) -> int:
        return self.uploaded + self.up_sent + sum(s.get("sent", 0) for s in self.steps if s["status"] == "active")

    def speed(self) -> float:
        """Speed in bytes/second of what is happening now (0 until known)."""
        if self.single:
            return self.rate
        if not self.first_upload:
            return 0.0
        return self.live_uploaded() / max(1.0, time.time() - self.first_upload)

    def eta(self) -> int | None:
        if self.single and self.phase == "upload" and self.rate > 0 and self.zip_bytes:
            return int(max(0, self.zip_bytes - self.up_sent) / self.rate)
        if self.single and self.phase == "zip" and self.rate > 0 and self.src_total:
            zip_left = max(0, self.src_total - self.src_read) / self.rate
            return int(zip_left * 1.6)          # + a rough allowance for the upload that follows
        p = self.percent()
        if p < 0.03 or p >= 1.0:
            return None
        return int((time.time() - self.started) * (1 - p) / p)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def bar(p: float, width: int = 20) -> str:
    filled = int(round(max(0.0, min(1.0, p)) * width))
    return "█" * filled + "░" * (width - filled)


# ---------- helpers (blocking, run in a thread) ----------
def db_env() -> dict:
    return {**os.environ, "MYSQL_PWD": C.DB_PASS}


def dump_database(dest: Path) -> None:
    with open(dest, "wb") as out:
        subprocess.run(
            ["mysqldump", "-h", C.DB_HOST, "-u", C.DB_USER,
             "--single-transaction", "--routines", C.DB_NAME],
            stdout=out, stderr=subprocess.PIPE, env=db_env(), check=True, timeout=1800,
        )


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_.")[:80] or "server"


def _sed_escape(s: str) -> str:
    return re.sub(r"([\\|.\[\]*^$&/(){}+?])", r"\\\1", s)


_LEVEL_OVERRIDE: dict = {"v": None}      # set per run by /backup level:... (one backup runs at a time)


def _tar_cmd(out: str, items: list[tuple[str, str]], extra_files: list[tuple[Path, str]] | None) -> list[str]:
    """Build the `tar` command line. `out` is a file path, or "-" to write the archive to stdout."""
    if not shutil.which("tar"):
        raise RuntimeError("`tar` is not installed on this VPS")
    level = min(9, max(1, _LEVEL_OVERRIDE["v"] or C.BACKUP_LEVEL))
    if shutil.which("pigz"):   # parallel gzip: uses several CPU cores
        threads = max(1, (os.cpu_count() or 2) // max(1, C.BACKUP_PARALLEL))
        if C.GUARD_ENABLED and C.CPU_LIMIT < 100:
            threads = max(1, int((os.cpu_count() or 1) * C.CPU_LIMIT / 100))
        compressor = f"pigz -{level} -p {threads}"
    else:
        compressor = f"gzip -{level}"
    cmd = ["tar", "--use-compress-program", compressor, "-cf", out,
           "--numeric-owner", "--ignore-failed-read",
           "--warning=no-file-changed", "--warning=no-file-removed"]
    for path, arcname in items:
        real = os.path.realpath(path)
        rel = real.lstrip("/")
        if not rel or not os.path.exists(real):
            continue
        arc = arcname.strip("/").replace("\\", "/")
        cmd += ["--transform", f"s|^{_sed_escape(rel)}(/.*)?$|{_sed_escape(arc)}\\1|xS", "-C", "/", rel]
    for folder, name in extra_files or []:
        cmd += ["-C", str(folder), name]
    return cmd


def _tar_warnings(returncode: int, err: str) -> list[str]:
    # exit code 1 = "file changed while reading" -> fine on a live server
    if returncode not in (0, 1):
        raise RuntimeError(f"tar failed (code {returncode}): {err[-300:] or 'no details'}")
    return [l for l in err.splitlines() if l.strip()][-3:] if returncode == 1 else []


def stream_archive(dest_base: Path, items: list[tuple[str, str]], extra_files: list[tuple[Path, str]] | None,
                   on_part, slots: threading.Semaphore, abort: threading.Event,
                   on_read=None, on_produced=None) -> list[str]:
    """Create the .tar.gz as a STREAM and cut it into parts while it is being written.

    Every finished part is handed to `on_part(path, number, is_last)` immediately, so uploading starts
    long before the whole archive exists (compress + upload overlap). `slots` limits how many part
    files may exist on disk at once (backpressure: tar simply waits when the uploads are behind).
    If the whole archive fits in one part it is named `<base>.tar.gz`, otherwise `<base>.tar.gz.partNNN`.
    `on_read(bytes)` gets the number of source bytes tar has read so far (for the progress bar).
    Returns tar warnings. `on_part` must release one slot per part when it is done with the file.
    """
    part_bytes = C.BACKUP_PART_MB * 2**20
    cmd = _tar_cmd("-", items, extra_files)
    base = dest_base.name
    folder = dest_base.parent
    produced = 0
    idx = 0
    cur = None            # open part file object
    cur_path: Path | None = None
    pending: tuple[Path, int] | None = None   # a full part waiting to see if more data follows

    def final_name(i: int, last: bool) -> Path:
        return folder / (f"{base}.tar.gz" if (i == 1 and last) else f"{base}.tar.gz.part{i:03d}")

    def emit(path: Path, i: int, last: bool) -> None:
        target = final_name(i, last)
        os.replace(path, target)
        on_part(target, i, last)

    with tempfile.TemporaryFile() as errf:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, bufsize=0)
        try:
            fcntl.fcntl(proc.stdout.fileno(), 1031, 1 << 20)   # F_SETPIPE_SZ: bigger pipe = fewer syscalls
        except Exception:
            pass
        last_poll = 0.0
        try:
            while True:
                if abort.is_set():
                    raise RuntimeError("aborted")
                chunk = proc.stdout.read(1 << 20)
                now = time.time()
                if on_read and now - last_poll > 0.5:
                    last_poll = now
                    try:
                        with open(f"/proc/{proc.pid}/io") as fh:
                            for line in fh:
                                if line.startswith("rchar:"):
                                    on_read(int(line.split()[1]))
                                    break
                    except OSError:
                        pass
                if not chunk:
                    break
                if pending is not None:          # more data follows -> that full part is not the last one
                    emit(pending[0], pending[1], False)
                    pending = None
                if cur is None:
                    while not slots.acquire(timeout=1):
                        if abort.is_set():
                            raise RuntimeError("aborted")
                    idx += 1
                    cur_path = folder / f".{base}.writing{idx:03d}"
                    cur = open(cur_path, "wb")
                    cur_size = 0
                cur.write(chunk)
                cur_size += len(chunk)
                produced += len(chunk)
                if on_produced:
                    on_produced(produced)
                if cur_size >= part_bytes:
                    cur.close()
                    pending, cur = (cur_path, idx), None
            proc.stdout.close()
            proc.wait()
            errf.seek(0)
            err = errf.read().decode(errors="replace").strip()
            warnings = _tar_warnings(proc.returncode, err)
            if cur is not None:
                cur.close()
                pending, cur = (cur_path, idx), None
            if pending is None:
                raise RuntimeError("the archive is empty")
            emit(pending[0], pending[1], True)
            pending = None
            return warnings
        except BaseException:
            try:
                proc.kill()
            except Exception:
                pass
            proc.wait()
            for f in (cur, ):
                if f is not None:
                    f.close()
                    slots.release()
            if cur_path is not None:
                cur_path.unlink(missing_ok=True)
            if pending is not None:
                pending[0].unlink(missing_ok=True)
                slots.release()
            raise


def measure_sizes(paths: list[str], budget: float = 15.0) -> dict[str, int]:
    """Quick `du -sb` of several folders at once (max `budget` seconds). Used to start the biggest
    servers first and to draw an accurate progress bar. Folders that are too slow are left out."""
    out: dict[str, int] = {}
    if not paths or not shutil.which("du"):
        return out

    def one(path: str) -> None:
        try:
            r = subprocess.run(["du", "-sb", path], capture_output=True, text=True, timeout=budget)
            out[path] = int(r.stdout.split()[0])
        except Exception:
            pass

    pool = ThreadPoolExecutor(max_workers=8)
    futs = [pool.submit(one, p) for p in paths]
    wait(futs, timeout=budget)
    pool.shutdown(wait=False, cancel_futures=True)
    return dict(out)


# ---------- Gofile ----------
_UPLOAD_URL: str | None = None  # remembered once an endpoint works


class _BigBlockAdapter(requests.adapters.HTTPAdapter):
    """Send the request body in 1 MB blocks instead of 8-16 KB: far less Python overhead at 100 MB/s."""

    def init_poolmanager(self, *args, **kwargs):
        try:
            super().init_poolmanager(*args, blocksize=1 << 20, **kwargs)
        except TypeError:       # old urllib3 without `blocksize`
            super().init_poolmanager(*args, **kwargs)


_local = threading.local()


def _session() -> requests.Session:
    sess = getattr(_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.mount("https://", _BigBlockAdapter(pool_connections=2, pool_maxsize=2))
        _local.session = sess
    return sess


def _upload_candidates() -> list[str]:
    """Gofile has changed its upload URL several times, so try the known ones in order."""
    if _UPLOAD_URL:
        return [_UPLOAD_URL]
    cands = ["https://upload.gofile.io/uploadfile"]
    try:
        r = requests.get("https://api.gofile.io/servers", timeout=30)
        for srv in r.json().get("data", {}).get("servers", [])[:2]:
            cands.append(f"https://{srv['name']}.gofile.io/contents/uploadfile")
    except Exception:
        pass
    cands.append("https://store1.gofile.io/contents/uploadfile")
    return cands


def create_folder(token: str, name: str) -> tuple[str, str]:
    """Create a fresh folder in the ACCOUNT's root (so we never password-protect the whole root).
    Returns (folder_id, download_link)."""
    h = {"Authorization": f"Bearer {token}"}
    r = requests.get("https://api.gofile.io/accounts/getid", headers=h, timeout=30)
    r.raise_for_status()
    acc_id = r.json()["data"]["id"]
    r = requests.get(f"https://api.gofile.io/accounts/{acc_id}", headers=h, timeout=30)
    r.raise_for_status()
    root = r.json()["data"]["rootFolder"]
    r = requests.post("https://api.gofile.io/contents/createFolder", headers=h,
                      json={"parentFolderId": root, "folderName": name}, timeout=30)
    r.raise_for_status()
    j = r.json()
    if j.get("status") != "ok":
        raise RuntimeError(f"createFolder: {j.get('status')}")
    d = j["data"]
    return d["id"], f"https://gofile.io/d/{d['code']}"


def upload_file(path: Path, folder_id: str | None, token: str | None, on_fraction=None,
                read_timeout: int = 900) -> dict:
    global _UPLOAD_URL
    last_error: Exception | None = None
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if path.name.endswith(".gz"):
        mime = "application/gzip"

    for attempt in range(2):
        for url in _upload_candidates():
            with open(path, "rb") as fh:
                fields = {"file": (path.name, fh, mime)}
                if folder_id:
                    fields["folderId"] = folder_id
                encoder = MultipartEncoder(fields=fields)

                def callback(monitor):
                    if on_fraction:
                        on_fraction(monitor.bytes_read / max(monitor.len, 1))

                monitor = MultipartEncoderMonitor(encoder, callback)
                headers = {"Content-Type": monitor.content_type}
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                try:
                    r = _session().post(url, data=monitor, headers=headers, timeout=(30, read_timeout))
                except requests.RequestException as e:
                    last_error = e
                    _UPLOAD_URL = None
                    continue

            if r.status_code in (404, 405, 410) or r.status_code >= 500:
                last_error = RuntimeError(f"HTTP {r.status_code} at {url}")
                _UPLOAD_URL = None
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"Gofile refused the upload (HTTP {r.status_code}): {r.text[:150]}")
            try:
                j = r.json()
            except ValueError:
                last_error = RuntimeError(f"Gofile sent a non-JSON answer at {url}")
                _UPLOAD_URL = None
                continue
            if j.get("status") != "ok":
                last_error = RuntimeError(f"Gofile error: {j.get('status')}")
                _UPLOAD_URL = None
                continue
            _UPLOAD_URL = url
            return j["data"]
        time.sleep(5)

    raise RuntimeError(f"All Gofile upload endpoints failed ({last_error})")


def set_password(folder_id: str, token: str, password: str) -> None:
    r = requests.put(
        f"https://api.gofile.io/contents/{folder_id}/update",
        headers={"Authorization": f"Bearer {token}"},
        json={"token": token, "attribute": "password", "attributeValue": password},
        timeout=60,
    )
    r.raise_for_status()
    try:
        status = r.json().get("status")
    except ValueError:
        return
    if status not in (None, "ok"):
        raise RuntimeError(f"Could not set the Gofile password ({status})")


# ---------- index + info texts ----------
def _info_text(srv: dict, stamp: str, archive_name: str) -> str:
    return (
        "SERVER BACKUP INFO\n"
        "==================\n"
        f"Server name : {srv['name']}\n"
        f"Server UUID : {srv['uuid']}\n"
        f"State       : {srv['state']}\n"
        f"Original dir: {srv['path']}\n"
        f"Backup time : {stamp}\n"
        f"Archive     : {archive_name}\n\n"
        "The top-level folder in this archive holds the server's files.\n"
        "To restore into Wings (server stopped):\n"
        f"  mkdir -p {srv['path']}\n"
        f"  tar -xzpf {archive_name} --strip-components=1 -C {srv['path']}\n"
        "If the backup was uploaded in several parts (.part001, .part002, ...), join them while extracting:\n"
        f"  cat {archive_name}.part* | tar -xzp --strip-components=1 -C {srv['path']}\n"
    )


def _index_text(stamp: str, rows: list[dict], notes: list[str]) -> str:
    ok = sum(1 for r in rows if r["status"] == "OK")
    lines = [
        "BACKUP INDEX - which archive belongs to which server",
        "====================================================",
        f"Backup time : {stamp}",
        f"Servers     : {ok} of {len(rows)} backed up",
        "Every server has its OWN archive. The archive file name starts with the server name,",
        "the folder inside is the server name too, and the UUID is the original Wings folder.",
        "Big archives are split into parts (<name>.tar.gz.part001, .part002, ...). Download ALL parts of",
        "one server, then restore with:  cat <name>.tar.gz.part* | tar -xzp -C <target folder>",
        "",
    ]
    for i, r in enumerate(rows, 1):
        parts = r.get("parts") or 0
        lines += [
            f"{i}. {r['name']}",
            f"   UUID   : {r['uuid']}",
            f"   State  : {r['state']}",
            f"   Archive: {r.get('archive') or '-'}" + (f"  ({parts} parts)" if parts > 1 else ""),
            f"   Size   : {human(r['size']) if r.get('size') else '-'}",
            f"   Status : {r['status']}" + (f" ({r['note']})" if r.get("note") else ""),
            "",
        ]
    if notes:
        lines += ["Notes:"] + [f"  - {n}" for n in notes]
    return "\n".join(lines) + "\n"


# ---------- the backup job ----------
class StepAcct:
    """Thread-safe byte counters of ONE backup item. Feeds its progress bar and the speed display.

    An item is compressed and uploaded at the same time, so its progress is half "how much of the source
    tar has read" and half "how much of the (estimated) archive is already uploaded"."""

    def __init__(self, step: dict, total: int = 0):
        self.step = step
        self.total = total            # source bytes (0 = unknown)
        self.lock = threading.Lock()
        self.read = 0                 # source bytes tar has read
        self.produced = 0             # compressed bytes written to part files
        self.finished = 0             # compressed bytes fully uploaded
        self.inflight: dict[str, float] = {}   # part name -> bytes sent so far
        self.parts = 0
        self.tar_done = False

    def refresh(self) -> None:        # call with self.lock held
        sent = self.finished + sum(self.inflight.values())
        if self.tar_done:
            read_frac = 1.0
        elif self.total > 0:
            read_frac = min(0.99, self.read / self.total)
        else:
            read_frac = self.produced / (self.produced + 256 * 2**20)
        est_total = self.produced if self.tar_done else self.produced / max(read_frac, 0.02)
        up_frac = min(1.0, sent / est_total) if est_total > 0 else 0.0
        self.step["sent"] = int(sent)
        self.step["fraction"] = min(0.99, 0.5 * read_frac + 0.5 * up_frac)
        self.step["phase"] = "upload" if self.tar_done else "stream"


def filter_servers(servers: list[dict], only: str | None, notes: list[str]) -> list[dict]:
    """Keep only the server the person picked (UUID, UUID start or name). No match -> error."""
    if not only:
        return servers
    q = only.strip().lower()
    hit = [s_ for s_ in servers if s_["uuid"].lower() == q or s_["uuid"].lower().startswith(q)
           or s_["name"].lower() == q]
    if not hit:
        hit = [s_ for s_ in servers if q in s_["name"].lower()]
    if not hit:
        raise RuntimeError(f"No server matches `{only[:60]}`. Use /servers to see the names.")
    notes.append("Only these servers were selected: " + ", ".join(s_["name"] for s_ in hit[:5]))
    return hit


def run_backup(include_servers: bool, prog: Progress, include_panel: bool = True, mode: str | None = None,
               level: int | None = None, only: str | None = None) -> dict:
    """Entry point used by the bot. mode: "servers" (one zip PER SERVER, default), "single" (ONE zip with
    everything) or "per_server" (old .tar.gz parts)."""
    mode = mode or C.BACKUP_MODE
    with cpuguard.session(prog):
        if mode == "servers":
            return run_server_zips(include_servers, prog, include_panel, level, only)
        if mode == "single":
            return run_single(include_servers, prog, include_panel, level, only)
        _LEVEL_OVERRIDE["v"] = level or None
        try:
            return run_backup_parts(include_servers, prog, include_panel, only)
        finally:
            _LEVEL_OVERRIDE["v"] = None


def run_backup_parts(include_servers: bool, prog: Progress, include_panel: bool = True,
                     only: str | None = None) -> dict:
    """OLD MODE: one .tar.gz per server, cut into parts. Back up the panel and/or every Wings server.

    Speed design (what makes it fast):
      * every archive is streamed through tar+pigz and cut into parts (BACKUP_PART_MB); each part is
        uploaded the moment it is complete, so compressing and uploading overlap;
      * parts go out over UPLOAD_PARALLEL connections at once, so even ONE huge server uses the whole
        line, and a single slow TCP stream is no longer the limit;
      * the biggest servers start first, so nothing big is left running alone at the end;
      * part files are deleted right after their upload, so little disk space is needed.
    """
    if not include_servers and not include_panel:
        raise ValueError("Nothing selected: enable servers and/or panel.")
    if C.BACKUP_TMP_DIR:
        os.makedirs(C.BACKUP_TMP_DIR, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="vpsbackup-", dir=C.BACKUP_TMP_DIR))
    now = dt.datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S")
    pretty_stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    notes: list[str] = []
    try:
        servers: list[dict] = []
        if include_servers:
            prog.stage = "Finding the servers on this Wings node..."
            servers, found_notes = wings.discover_servers()
            notes += found_notes
            if not servers:
                notes.append("No servers were found on this node")
            servers = filter_servers(servers, only, notes)

        prog.steps = []
        if include_panel:
            prog.steps.append({"name": "Panel + Wings config", "status": "pending", "kind": "panel",
                               "fraction": 0.0, "sent": 0})
        for srv in servers:
            prog.steps.append({"name": srv["name"], "status": "pending", "kind": "server", "srv": srv,
                               "fraction": 0.0, "sent": 0})
        if not prog.steps:
            raise RuntimeError("Nothing to back up. " + "; ".join(notes))

        # ---- sizes: start the biggest first + accurate progress ----
        prog.stage = "Measuring sizes..."
        panel_paths = [p for p in (C.PANEL_DIR, C.WINGS_CONFIG_DIR, *C.EXTRA_PATHS) if os.path.exists(p)]
        sizes = measure_sizes([s_["path"] for s_ in servers] + panel_paths, budget=8.0)

        # ---- Gofile folder ----
        gf = {"folder": None, "token": C.GOFILE_TOKEN or None, "link": None}
        gf_lock = threading.Lock()
        if C.GOFILE_TOKEN:
            prog.stage = "Creating the Gofile folder..."
            try:
                gf["folder"], gf["link"] = create_folder(C.GOFILE_TOKEN, f"backup-{stamp}")
            except Exception as e:
                notes.append(f"Could not create a folder with your Gofile token ({str(e)[:80]}) - used a guest upload")
                gf["token"] = None
        if gf["folder"] is None:
            # A guest upload creates the folder. Do that with a tiny file FIRST, so every part can then
            # upload in parallel instead of waiting for one big first upload to finish.
            prog.stage = "Creating the Gofile folder..."
            try:
                starter = workdir / "00-backup-started.txt"
                starter.write_text(f"Backup started {pretty_stamp}. The archives and 00-BACKUP-INDEX.txt follow.\n")
                data = upload_file(starter, None, gf["token"])
                gf["folder"] = data["parentFolder"]
                gf["token"] = data.get("guestToken") or gf["token"]
                gf["link"] = data["downloadPage"]
                starter.unlink(missing_ok=True)
            except Exception as e:
                notes.append(f"Could not pre-create the Gofile folder ({str(e)[:80]})")

        def upload(path: Path, on_fraction=None) -> dict:
            if gf["folder"] is None:
                # fallback: the FIRST upload creates the folder, so it has to finish before the others start
                with gf_lock:
                    if gf["folder"] is None:
                        data = upload_file(path, None, gf["token"], on_fraction)
                        gf["folder"] = data["parentFolder"]
                        gf["token"] = data.get("guestToken") or gf["token"]
                        gf["link"] = data["downloadPage"]
                        return data
            data = upload_file(path, gf["folder"], gf["token"], on_fraction)
            if not gf["link"] and data.get("downloadPage"):
                gf["link"] = data["downloadPage"]
            return data

        rows: list[dict] = [
            {"name": s_["name"], "uuid": s_["uuid"], "state": s_["state"], "status": "FAILED"} for s_ in servers
        ]

        # part files on disk at once: enough to keep every upload connection busy
        slots = threading.Semaphore(C.UPLOAD_PARALLEL + C.BACKUP_PARALLEL)
        upload_pool = ThreadPoolExecutor(max_workers=C.UPLOAD_PARALLEL, thread_name_prefix="upload")

        def upload_part(path: Path, acct: StepAcct, abort: threading.Event) -> None:
            size = path.stat().st_size
            name = path.name

            def on_fraction(f: float) -> None:
                if prog.first_upload is None:
                    prog.first_upload = time.time()
                with acct.lock:
                    acct.inflight[name] = size * f
                    acct.refresh()

            try:
                for attempt in range(3):
                    if abort.is_set():
                        raise RuntimeError("aborted")
                    try:
                        upload(path, on_fraction)
                        break
                    except Exception:
                        with acct.lock:
                            acct.inflight.pop(name, None)
                            acct.refresh()
                        if attempt == 2:
                            raise
                        time.sleep(3 * (attempt + 1))
                with acct.lock:
                    acct.inflight.pop(name, None)
                    acct.finished += size
                    acct.refresh()
            except Exception:
                abort.set()       # stop tar for this item: the rest of the archive would be useless
                raise
            finally:
                path.unlink(missing_ok=True)
                slots.release()

        def archive_task(step: dict, items: list[tuple[str, str]], extra_files, base_name: str, total: int,
                         on_done=None) -> StepAcct:
            """Stream one archive (tar|gzip) into parts and upload them while it is still being made."""
            acct = StepAcct(step, total)
            abort = threading.Event()
            futures = []
            step["status"], step["phase"] = "active", "stream"

            def on_part(path: Path, number: int, last: bool) -> None:
                acct.parts = number
                futures.append(upload_pool.submit(upload_part, path, acct, abort))

            def on_read(n: int) -> None:
                with acct.lock:
                    acct.read = n
                    acct.refresh()

            def on_produced(n: int) -> None:
                acct.produced = n

            err: Exception | None = None
            try:
                warn = stream_archive(workdir / base_name, items, extra_files, on_part, slots, abort,
                                      on_read=on_read, on_produced=on_produced)
                with acct.lock:
                    acct.tar_done = True
                    acct.refresh()
                acct.warnings = warn            # type: ignore[attr-defined]
            except Exception as e:
                abort.set()
                err = e
            for fut in futures:                 # wait for every part (they release their own disk slots)
                try:
                    fut.result()
                except Exception as e:
                    err = err if (err and str(err) != "aborted") else e
            prog.uploaded += acct.finished
            step["sent"] = 0
            if err:
                raise err
            step["fraction"], step["status"] = 1.0, "done"
            return acct

        # ---- task: panel files + (optional) database + wings config + extra paths ----
        def panel_task(step: dict) -> None:
            step["status"], step["phase"] = "active", "compress"
            pdir = workdir / "panel"
            pdir.mkdir(exist_ok=True)
            try:
                db_dump = pdir / "panel-database.sql"
                extra_files = []
                if C.DB_ENABLED:
                    step["phase"] = "database"
                    try:
                        dump_database(db_dump)
                        extra_files.append((pdir, db_dump.name))
                    except Exception as e:
                        db_dump.unlink(missing_ok=True)
                        detail = getattr(e, "stderr", b"") or b""
                        notes.append("Panel database skipped (dump failed: "
                                     f"{(detail.decode(errors='replace') or str(e))[:100].strip()})")
                wanted = [(C.PANEL_DIR, "panel"), (C.WINGS_CONFIG_DIR, "wings-config"),
                          *[(p, f"extra/{Path(p).name}") for p in C.EXTRA_PATHS]]
                items = [(p, a) for p, a in wanted if os.path.exists(p)]
                missing = [a for p, a in wanted[:2] if not os.path.exists(p)]
                if missing:
                    notes.append("Not found, skipped: " + ", ".join(missing))
                if not items and not extra_files:
                    step["status"], step["note"] = "skipped", "no panel files found"
                    return
                total = sum(sizes.get(p, 0) for p, _ in items)
                archive_task(step, items, extra_files, f"panel-{stamp}", total)
            except Exception as e:
                step["status"], step["note"] = "failed", str(e)[:150]
            finally:
                shutil.rmtree(pdir, ignore_errors=True)

        # ---- task: one server (stream-compress -> upload parts -> delete parts) ----
        def server_task(step: dict, row: dict) -> None:
            srv = step["srv"]
            name = srv["name"]
            vol = Path(srv["path"])
            if not vol.exists():
                step["status"], step["note"] = "skipped", "folder missing"
                row.update(status="SKIPPED", note="folder missing")
                return
            short = srv["uuid"][:8]
            base = f"server-{safe_name(name)}-{short}" if srv.get("named", True) else f"server-{name}"
            base = f"{base}-{stamp}"
            info_dir = workdir / f"info-{short}"
            info = info_dir / "BACKUP-INFO.txt"
            try:
                info_dir.mkdir(exist_ok=True)
                info.write_text(_info_text(srv, pretty_stamp, f"{base}.tar.gz"))
                acct = archive_task(step, [(str(vol), safe_name(name))], [(info_dir, info.name)], base,
                                    sizes.get(str(vol), 0))
                row.update(status="OK", archive=f"{base}.tar.gz", size=acct.finished, parts=acct.parts)
                if getattr(acct, "warnings", None):
                    row["note"] = "some files changed while the server was running"
            except Exception as e:
                step["status"], step["note"] = "failed", str(e)[:150]
                row.update(status="FAILED", note=str(e)[:150])
            finally:
                shutil.rmtree(info_dir, ignore_errors=True)

        # ---- run them: biggest first ----
        jobs: list[tuple[int, object]] = []
        if include_panel:
            jobs.append((sum(sizes.get(p, 0) for p in panel_paths), lambda st=prog.steps[0]: panel_task(st)))
        server_steps = [st for st in prog.steps if st["kind"] == "server"]
        for st, row in zip(server_steps, rows):
            jobs.append((sizes.get(st["srv"]["path"], 0),
                         lambda st=st, row=row: server_task(st, row)))
        jobs.sort(key=lambda j: j[0], reverse=True)

        workers = max(1, C.BACKUP_PARALLEL)
        prog.stage = (f"Backing up {len(prog.steps)} item(s) - {min(workers, len(jobs))} compressing, "
                      f"up to {C.UPLOAD_PARALLEL} upload connections...")
        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(job) for _, job in jobs]
                for fut in futures:
                    try:
                        fut.result()
                    except Exception as e:     # a task must never take the whole backup down
                        notes.append(f"Internal error: {str(e)[:100]}")
        finally:
            upload_pool.shutdown(wait=True)
        for st in prog.steps:                  # anything left half-done counts as failed
            if st["status"] in ("pending", "active"):
                st["status"], st["note"] = "failed", st.get("note") or "did not finish"

        if not gf["folder"]:
            raise RuntimeError("Nothing could be uploaded. " +
                               "; ".join(f"{st['name']}: {st.get('note', '')}" for st in prog.steps[:3]))

        # ---- index file: which archive = which server ----
        if rows:
            prog.stage = "Uploading the backup index..."
            try:
                index = workdir / INDEX_NAME
                index.write_text(_index_text(pretty_stamp, rows, notes))
                upload(index)
            except Exception as e:
                notes.append(f"Index file not uploaded ({str(e)[:80]})")

        # ---- lock the folder ----
        prog.stage = "Locking the Gofile folder with a password..."
        password: str | None = secrets.token_urlsafe(12)
        try:
            set_password(gf["folder"], gf["token"], password)
        except Exception as e:
            notes.append(f"Could not set a password ({str(e)[:80]}) - ANYONE with the link can download it")
            password = None
        prog.complete = True
        prog.stage = "All done!"
        return {"link": gf["link"], "password": password, "notes": notes, "rows": rows}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)  # never leave backups on disk


# =====================================================================================================
#  SINGLE ZIP MODE (default): ONE .zip with every server + panel + wings config + database.
# =====================================================================================================
CHUNK = 1 << 20      # 1 MB read blocks

# already compressed -> stored as-is (saves CPU, the zip does not get smaller from compressing them again)
STORE_EXT = {".zip", ".gz", ".tgz", ".bz2", ".xz", ".zst", ".7z", ".rar", ".jar", ".png", ".jpg", ".jpeg",
             ".gif", ".webp", ".mp3", ".mp4", ".mkv", ".ogg", ".webm", ".woff2", ".br"}


class ZipWriter:
    """Writes ONE zip file, folder after folder, file after file (streaming - never loads a file in RAM).

    * zip64 is always on, so files and zips bigger than 4 GB work;
    * permissions, empty folders and symlinks are kept (`unzip` restores them);
    * unreadable / vanished files are skipped and counted - a live game server never stops the backup;
    * a full disk or a Stop press aborts at once.
    """

    def __init__(self, path: Path, level: int, prog: Progress, hook=None):
        self.path = path
        self.level = max(0, min(9, level))
        self.prog = prog
        self.hook = hook
        self.zf = zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED, allowZip64=True,
                                  compresslevel=self.level or None)
        self.read = 0                      # source bytes read
        self.files = 0
        self.skipped = 0
        self.skip_notes: list[str] = []
        self._last_hook = 0.0
        self._last_disk = 0
        self.min_free = 300 * 2**20        # abort when the disk has less than this left

    # ---- helpers ----
    def _excluded(self, name: str, arc: str) -> bool:
        return any(fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(arc, pat) for pat in C.BACKUP_EXCLUDE)

    def _skip(self, path: str, err: Exception) -> None:
        if getattr(err, "errno", None) in (errno.ENOSPC, errno.EDQUOT):
            raise RuntimeError("The disk is full - set BACKUP_TMP_DIR to a folder with more free space") from err
        self.skipped += 1
        if len(self.skip_notes) < 5:
            self.skip_notes.append(f"{path} ({str(err)[:60]})")

    def _tick(self, force: bool = False) -> None:
        cpuguard.checkpoint(self.prog)
        if self.prog.cancel.is_set():
            raise Cancelled("cancelled")
        now = time.time()
        if not force and now - self._last_hook < 0.4:
            return
        self._last_hook = now
        try:
            size = self.zf.fp.tell()
        except Exception:
            size = 0
        self.prog.zip_bytes = size
        self.prog.src_read = self.read
        self.prog.files = self.files
        self.prog.note_bytes(self.read)
        if size - self._last_disk > 128 * 2**20:        # check the free disk space every ~128 MB written
            self._last_disk = size
            try:
                free = shutil.disk_usage(self.path.parent).free
            except OSError:
                free = None
            if free is not None and free < self.min_free:
                raise RuntimeError(f"The disk is almost full ({human(free)} left) - set BACKUP_TMP_DIR to a "
                                   "folder with more free space")
        if self.hook:
            self.hook()

    # ---- entries ----
    def add_text(self, arc: str, text: str) -> None:
        self.zf.writestr(arc, text)

    def add_dir(self, path: str, arc: str) -> None:
        zi = zipfile.ZipInfo.from_file(path, arc, strict_timestamps=False)
        self.zf.writestr(zi, b"", compress_type=zipfile.ZIP_STORED)

    def add_symlink(self, path: str, arc: str) -> None:
        target = os.readlink(path)
        zi = zipfile.ZipInfo(arc, (1980, 1, 1, 0, 0, 0))
        zi.create_system = 3
        zi.external_attr = (stat_mod.S_IFLNK | 0o777) << 16
        self.zf.writestr(zi, target, compress_type=zipfile.ZIP_STORED)

    def add_file(self, path: str, arc: str) -> None:
        zi = zipfile.ZipInfo.from_file(path, arc, strict_timestamps=False)
        stored = self.level == 0 or Path(path).suffix.lower() in STORE_EXT
        zi.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
        if not stored:
            zi._compresslevel = self.level     # type: ignore[attr-defined]
        with open(path, "rb") as src:
            with self.zf.open(zi, "w", force_zip64=True) as dst:
                while True:
                    try:
                        chunk = src.read(CHUNK)
                    except OSError as e:       # file broke while it was read: keep what we have
                        self._skip(path, e)
                        break
                    if not chunk:
                        break
                    dst.write(chunk)
                    self.read += len(chunk)
                    self._tick()
        self.files += 1
        self._tick()

    def add_tree(self, root: str, arc_root: str) -> None:
        """Add a folder (recursively). Symlinks are stored as symlinks, never followed."""
        root = os.path.realpath(root)
        try:
            self.add_dir(root, arc_root)
        except OSError as e:
            self._skip(root, e)
        stack = [(root, arc_root)]
        while stack:
            folder, arc = stack.pop()
            try:
                entries = sorted(os.scandir(folder), key=lambda e: e.name)
            except OSError as e:
                self._skip(folder, e)
                continue
            for ent in entries:
                a = f"{arc}/{ent.name}"
                if self._excluded(ent.name, a):
                    continue
                self._tick()
                try:
                    if ent.is_symlink():
                        self.add_symlink(ent.path, a)
                    elif ent.is_dir(follow_symlinks=False):
                        self.add_dir(ent.path, a)
                        stack.append((ent.path, a))
                    elif ent.is_file(follow_symlinks=False):
                        self.add_file(ent.path, a)
                    # sockets, pipes, devices: skipped on purpose
                except (Cancelled, RuntimeError):
                    raise
                except OSError as e:
                    self._skip(ent.path, e)

    def close(self) -> int:
        entries = len(self.zf.infolist())
        self.zf.close()
        return entries


class GofileTarget:
    """ONE Gofile folder that receives the zip, the index and the checksum."""

    def __init__(self):
        self.folder: str | None = None
        self.token: str | None = C.GOFILE_TOKEN or None
        self.link: str | None = None

    def prepare(self, workdir: Path, stamp: str, pretty_stamp: str, notes: list[str]) -> None:
        if self.token:
            try:
                self.folder, self.link = create_folder(self.token, f"backup-{stamp}")
            except Exception as e:
                notes.append(f"Could not create a folder with your Gofile token ({str(e)[:80]}) - used a guest upload")
                self.token = None
        if self.folder is None:
            # a guest upload creates the folder: do that with a tiny file first
            starter = workdir / "00-backup-started.txt"
            starter.write_text(f"Backup started {pretty_stamp}. The zip and 00-BACKUP-INDEX.txt follow.\n")
            data = upload_file(starter, None, None)
            self.folder = data["parentFolder"]
            self.token = data.get("guestToken") or self.token
            self.link = data["downloadPage"]
            starter.unlink(missing_ok=True)

    def upload(self, path: Path, on_fraction=None, read_timeout: int = 900) -> dict:
        data = upload_file(path, self.folder, self.token, on_fraction, read_timeout)
        if not self.link and data.get("downloadPage"):
            self.link = data["downloadPage"]
        return data


def _srv_dir(srv: dict) -> str:
    """Folder name of a server inside the zip: <name>-<first 8 of UUID> (unnamed ones are already UUID-based)."""
    n = safe_name(srv["name"])
    return n if n.startswith("unnamed-") else f"{n}-{srv['uuid'][:8]}"


def _single_info(srv: dict, stamp: str, root: str, arc_dir: str) -> str:
    return (
        "SERVER BACKUP INFO\n"
        "==================\n"
        f"Server name : {srv['name']}\n"
        f"Server UUID : {srv['uuid']}\n"
        f"State       : {srv['state']}\n"
        f"Original dir: {srv['path']}\n"
        f"Backup time : {stamp}\n"
        f"In the zip  : {arc_dir}/\n\n"
        "To restore this one server (stop it first):\n"
        f"  unzip -q <backup>.zip '{arc_dir}/*' -d /tmp/restore\n"
        f"  mkdir -p {srv['path']}\n"
        f"  cp -a /tmp/restore/{arc_dir}/. {srv['path']}/\n"
        f"  chown -R pterodactyl:pterodactyl {srv['path']}\n"
    )


def _single_index(stamp: str, host: str, rows: list[dict], notes: list[str], root: str) -> str:
    ok = sum(1 for r in rows if r["status"] == "OK")
    lines = [
        "BACKUP INDEX - what is inside this zip",
        "======================================",
        f"Backup time : {stamp}",
        f"Host        : {host}",
        f"Servers     : {ok} of {len(rows)} backed up",
        "",
        "Everything is in ONE zip. Layout:",
        f"  {root}/servers/<server name>-<id>/   the files of each server",
        f"  {root}/panel/ , wings-config/ , extra/   panel files, Wings config, extra paths",
        f"  {root}/database/panel-database.sql       panel database (only if it was configured)",
        f"  {root}/_info/                            restore notes for every server",
        "",
        "Restore everything:  unzip <backup>.zip -d /tmp/restore",
        "Restore ONE server:  see the _info/<server>.txt file (it has the exact commands).",
        "After copying server files back run:  chown -R pterodactyl:pterodactyl <server folder>",
        "",
    ]
    for i, r in enumerate(rows, 1):
        lines += [
            f"{i}. {r['name']}",
            f"   UUID  : {r['uuid']}",
            f"   State : {r['state']}",
            f"   Folder: {r.get('folder') or '-'}",
            f"   Data  : {human(r['size']) if r.get('size') else '-'} (before compression)",
            f"   Status: {r['status']}" + (f" ({r['note']})" if r.get("note") else ""),
            "",
        ]
    if notes:
        lines += ["Notes:"] + [f"  - {n}" for n in notes]
    return "\n".join(lines) + "\n"


def _sha256(path: Path, prog: Progress) -> str:
    h = hashlib.sha256()
    total = max(1, path.stat().st_size)
    done = 0
    with open(path, "rb") as fh:
        while True:
            cpuguard.checkpoint(prog)
            if prog.cancel.is_set():
                raise Cancelled("cancelled")
            b = fh.read(CHUNK * 4)
            if not b:
                break
            h.update(b)
            done += len(b)
            prog.phase_frac = done / total
            prog.note_bytes(done)
    return h.hexdigest()


def run_single(include_servers: bool, prog: Progress, include_panel: bool = True, level: int | None = None,
               only: str | None = None) -> dict:
    """Back up everything into ONE zip file and upload it to a password-protected Gofile folder.

    Steps: scan -> zip (streaming, biggest care for live servers) -> verify (+ SHA-256) -> upload -> lock.
    """
    if not include_servers and not include_panel:
        raise ValueError("Nothing selected: enable servers and/or panel.")
    level = C.BACKUP_LEVEL if level is None else level
    if C.BACKUP_TMP_DIR:
        os.makedirs(C.BACKUP_TMP_DIR, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="vpsbackup-", dir=C.BACKUP_TMP_DIR))
    now = dt.datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S")
    pretty_stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    host = safe_name(socket.gethostname())
    zip_name = f"{host}-backup-{stamp}.zip"
    root = f"backup-{stamp}"
    zip_path = workdir / zip_name
    notes: list[str] = []
    prog.single = True
    prog.set_phase("scan", "Finding the servers on this Wings node...")
    writer: ZipWriter | None = None
    try:
        # ---------- scan ----------
        servers: list[dict] = []
        if include_servers:
            servers, found_notes = wings.discover_servers()
            notes += found_notes
            if not servers:
                notes.append("No servers were found on this node")
            servers = filter_servers(servers, only, notes)

        prog.steps = []
        if include_panel:
            prog.steps.append({"name": "Panel + Wings config", "status": "pending", "kind": "panel",
                               "fraction": 0.0, "sent": 0})
        for srv in servers:
            prog.steps.append({"name": srv["name"], "status": "pending", "kind": "server", "srv": srv,
                               "fraction": 0.0, "sent": 0})
        if not prog.steps:
            raise RuntimeError("Nothing to back up. " + "; ".join(notes))

        prog.stage = "Measuring sizes..."
        panel_paths = [p for p in (C.PANEL_DIR, C.WINGS_CONFIG_DIR, *C.EXTRA_PATHS) if os.path.exists(p)]
        sizes = measure_sizes([s_["path"] for s_ in servers] + panel_paths, budget=10.0)
        prog.src_total = sum(sizes.get(s_["path"], 0) for s_ in servers) + sum(sizes.get(p, 0) for p in panel_paths)

        try:
            free = shutil.disk_usage(workdir).free
        except OSError:
            free = None
        if free is not None:
            if free < 1 * 2**30:
                raise RuntimeError(f"Only {human(free)} free in {workdir.parent}. The zip is written there first - "
                                   "set BACKUP_TMP_DIR to a folder with more free space.")
            if prog.src_total and free < prog.src_total * 0.4:
                notes.append(f"Free disk space ({human(free)}) is small for {human(prog.src_total)} of data - "
                             "if the zip does not fit the backup stops with a clear message")

        # ---------- zip ----------
        prog.set_phase("zip", f"Zipping {len(prog.steps)} item(s) into one file...")
        weights = [sizes.get(st["srv"]["path"], 0) if st["kind"] == "server"
                   else sum(sizes.get(p, 0) for p in panel_paths) for st in prog.steps]
        known = [w for w in weights if w > 0]
        fallback = (sum(known) / len(known)) if known else 256 * 2**20
        weights = [w if w > 0 else fallback for w in weights]
        wsum = sum(weights) or 1.0
        cur = {"i": 0, "start": 0}

        def refresh() -> None:
            i = cur["i"]
            st = prog.steps[i]
            item_read = writer.read - cur["start"]            # type: ignore[union-attr]
            w = weights[i]
            st["fraction"] = min(0.99, item_read / w) if w else 0.0
            done_w = sum(weights[:i]) + min(item_read, w)
            prog.phase_frac = min(0.999, done_w / wsum)

        writer = ZipWriter(zip_path, level, prog, hook=refresh)
        rows: list[dict] = [{"name": s_["name"], "uuid": s_["uuid"], "state": s_["state"], "status": "FAILED"}
                            for s_ in servers]
        row_of = {st["srv"]["uuid"]: r for st, r in
                  zip([s_ for s_ in prog.steps if s_["kind"] == "server"], rows)}

        for i, st in enumerate(prog.steps):
            if prog.cancel.is_set():
                raise Cancelled("cancelled")
            cur["i"], cur["start"] = i, writer.read
            st["status"], st["phase"] = "active", "zip"
            try:
                if st["kind"] == "panel":
                    pdir = workdir / "database"
                    pdir.mkdir(exist_ok=True)
                    if C.DB_ENABLED:
                        st["phase"] = "database"
                        db_dump = pdir / "panel-database.sql"
                        try:
                            dump_database(db_dump)
                            writer.add_file(str(db_dump), f"{root}/database/panel-database.sql")
                        except (Cancelled, RuntimeError):
                            raise
                        except Exception as e:
                            detail = getattr(e, "stderr", b"") or b""
                            notes.append("Panel database skipped (dump failed: "
                                         f"{(detail.decode(errors='replace') or str(e))[:100].strip()})")
                        finally:
                            db_dump.unlink(missing_ok=True)
                        st["phase"] = "zip"
                    wanted = [(C.PANEL_DIR, "panel"), (C.WINGS_CONFIG_DIR, "wings-config"),
                              *[(p, f"extra/{Path(p).name}") for p in C.EXTRA_PATHS]]
                    missing = [a for p, a in wanted[:2] if not os.path.exists(p)]
                    if missing:
                        notes.append("Not found, skipped: " + ", ".join(missing))
                    found = [(p, a) for p, a in wanted if os.path.exists(p)]
                    if not found and not C.DB_ENABLED:
                        st["status"], st["note"] = "skipped", "no panel files found"
                        continue
                    for p, a in found:
                        writer.add_tree(p, f"{root}/{a}")
                else:
                    srv = st["srv"]
                    vol = Path(srv["path"])
                    row = row_of[srv["uuid"]]
                    if not vol.exists():
                        st["status"], st["note"] = "skipped", "folder missing"
                        row.update(status="SKIPPED", note="folder missing")
                        continue
                    arc_dir = f"servers/{_srv_dir(srv)}"
                    writer.add_text(f"{root}/_info/{_srv_dir(srv)}.txt",
                                    _single_info(srv, pretty_stamp, root, f"{root}/{arc_dir}"))
                    before_skipped = writer.skipped
                    writer.add_tree(srv["path"], f"{root}/{arc_dir}")
                    row.update(status="OK", folder=f"{root}/{arc_dir}", size=writer.read - cur["start"])
                    if writer.skipped > before_skipped:
                        row["note"] = f"{writer.skipped - before_skipped} file(s) could not be read and were skipped"
                st["fraction"], st["status"] = 1.0, "done"
            except (Cancelled, RuntimeError):
                raise
            except Exception as e:      # one broken item must never take the whole backup down
                st["status"], st["note"] = "failed", str(e)[:150]
                if st["kind"] == "server":
                    row_of[st["srv"]["uuid"]].update(status="FAILED", note=str(e)[:150])
        refresh()

        if writer.skipped:
            notes.append(f"{writer.skipped} file(s) could not be read (changed or locked while running) and were "
                         "skipped, e.g. " + "; ".join(writer.skip_notes[:2]))
        if not any(st["status"] == "done" for st in prog.steps):
            raise RuntimeError("Nothing could be backed up. " +
                               "; ".join(f"{st['name']}: {st.get('note', '')}" for st in prog.steps[:3]))

        writer.add_text(f"{root}/00-BACKUP-INDEX.txt", _single_index(pretty_stamp, host, rows, notes, root))
        src_bytes, n_files = writer.read, writer.files
        entries = writer.close()
        zip_size = zip_path.stat().st_size
        prog.zip_bytes = zip_size

        # ---------- verify ----------
        prog.set_phase("verify", "Checking the zip file...")
        with zipfile.ZipFile(zip_path) as z:
            if len(z.infolist()) != entries:
                raise RuntimeError("The zip file failed its self-check (entry count differs)")
        sha = None
        if C.BACKUP_CHECKSUM:
            prog.stage = "Calculating the SHA-256 checksum..."
            sha = _sha256(zip_path, prog)
        prog.phase_frac = 1.0

        # ---------- upload ----------
        prog.set_phase("upload", f"Uploading {human(zip_size)} to Gofile...")
        gf = GofileTarget()
        gf.prepare(workdir, stamp, pretty_stamp, notes)

        def on_frac(f: float) -> None:
            if prog.cancel.is_set():
                raise Cancelled("cancelled")
            if prog.first_upload is None:
                prog.first_upload = time.time()
            prog.up_sent = int(zip_size * f)
            prog.phase_frac = f
            prog.note_bytes(zip_size * f)

        for attempt in range(3):
            try:
                prog.up_sent, prog.phase_frac = 0, 0.0
                gf.upload(zip_path, on_frac, read_timeout=3600)
                break
            except Cancelled:
                raise
            except Exception:
                if attempt == 2:
                    raise
                prog.stage = f"Upload failed - trying again ({attempt + 2}/3)..."
                time.sleep(5 * (attempt + 1))
        prog.uploaded, prog.up_sent, prog.phase_frac = zip_size, 0, 1.0
        zip_path.unlink(missing_ok=True)            # free the disk before the small files

        # small extras next to the zip: index + checksum
        try:
            index = workdir / INDEX_NAME
            index.write_text(_single_index(pretty_stamp, host, rows, notes, root))
            gf.upload(index)
            if sha:
                (workdir / f"{zip_name}.sha256").write_text(f"{sha}  {zip_name}\n")
                gf.upload(workdir / f"{zip_name}.sha256")
        except Exception as e:
            notes.append(f"Index/checksum file not uploaded ({str(e)[:80]})")

        # ---------- lock ----------
        prog.set_phase("lock", "Locking the Gofile folder with a password...")
        password: str | None = secrets.token_urlsafe(12)
        try:
            set_password(gf.folder, gf.token, password)
        except Exception as e:
            notes.append(f"Could not set a password ({str(e)[:80]}) - ANYONE with the link can download it")
            password = None
        prog.complete = True
        prog.stage = "All done!"
        ratio = (1 - zip_size / src_bytes) * 100 if src_bytes else 0.0
        return {"link": gf.link, "password": password, "notes": notes, "rows": rows,
                "zip": {"name": zip_name, "size": zip_size, "src": src_bytes, "files": n_files, "sha256": sha,
                        "saved_pct": max(0.0, ratio), "level": level}}
    except BaseException:
        if writer is not None:
            try:
                writer.zf.close()
            except Exception:
                pass
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)      # never leave backups on disk


# =====================================================================================================
#  ONE ZIP PER SERVER (default): every server gets its own complete .zip (no parts), all in one Gofile folder.
#  Each zip is built, checked, uploaded and DELETED before the next one starts -> the disk only ever holds
#  the zip of ONE server.
# =====================================================================================================
def _zip_file_name(srv: dict | None, host: str, stamp: str) -> str:
    return f"panel-{host}-{stamp}.zip" if srv is None else f"{_srv_dir(srv)}-{stamp}.zip"


def run_server_zips(include_servers: bool, prog: Progress, include_panel: bool = True, level: int | None = None,
                    only: str | None = None) -> dict:
    if not include_servers and not include_panel:
        raise ValueError("Nothing selected: enable servers and/or panel.")
    level = C.BACKUP_LEVEL if level is None else level
    if C.BACKUP_TMP_DIR:
        os.makedirs(C.BACKUP_TMP_DIR, exist_ok=True)
    workdir = Path(tempfile.mkdtemp(prefix="vpsbackup-", dir=C.BACKUP_TMP_DIR))
    now = dt.datetime.now()
    stamp = now.strftime("%Y%m%d-%H%M%S")
    pretty_stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    host = safe_name(socket.gethostname())
    notes: list[str] = []
    prog.single = True
    prog.set_phase("scan", "Finding the servers on this Wings node...")
    writer: ZipWriter | None = None
    try:
        servers: list[dict] = []
        if include_servers:
            servers, found_notes = wings.discover_servers()
            notes += found_notes
            if not servers:
                notes.append("No servers were found on this node")
            servers = filter_servers(servers, only, notes)

        prog.steps = []
        if include_panel:
            prog.steps.append({"name": "Panel + Wings config", "status": "pending", "kind": "panel",
                               "fraction": 0.0, "sent": 0})
        for srv in servers:
            prog.steps.append({"name": srv["name"], "status": "pending", "kind": "server", "srv": srv,
                               "fraction": 0.0, "sent": 0})
        if not prog.steps:
            raise RuntimeError("Nothing to back up. " + "; ".join(notes))
        prog.items_total = len(prog.steps)

        prog.stage = "Measuring sizes..."
        panel_paths = [p for p in (C.PANEL_DIR, C.WINGS_CONFIG_DIR, *C.EXTRA_PATHS) if os.path.exists(p)]
        sizes = measure_sizes([s_["path"] for s_ in servers] + panel_paths, budget=10.0)
        biggest = max([sizes.get(s_["path"], 0) for s_ in servers] + [sum(sizes.get(p, 0) for p in panel_paths)] or [0])
        try:
            free = shutil.disk_usage(workdir).free
        except OSError:
            free = None
        if free is not None:
            if free < 1 * 2**30:
                raise RuntimeError(f"Only {human(free)} free in {workdir.parent}. Each zip is written there first - "
                                   "set BACKUP_TMP_DIR to a folder with more free space.")
            if biggest and free < biggest * 0.4:
                notes.append(f"Free disk space ({human(free)}) is small for your biggest server ({human(biggest)}) - "
                             "if its zip does not fit, the backup stops with a clear message")

        gf = GofileTarget()
        prog.stage = "Creating the Gofile folder..."
        gf.prepare(workdir, stamp, pretty_stamp, notes)

        rows: list[dict] = [{"name": s_["name"], "uuid": s_["uuid"], "state": s_["state"], "status": "FAILED"}
                            for s_ in servers]
        row_of = {st["srv"]["uuid"]: r for st, r in
                  zip([s_ for s_ in prog.steps if s_["kind"] == "server"], rows)}
        zips: list[dict] = []
        total_src = total_zip = total_files = 0

        for st in prog.steps:
            if prog.cancel.is_set():
                raise Cancelled("cancelled")
            is_panel = st["kind"] == "panel"
            srv = None if is_panel else st["srv"]
            row = None if is_panel else row_of[srv["uuid"]]
            size_known = (sum(sizes.get(p, 0) for p in panel_paths) if is_panel else sizes.get(srv["path"], 0))
            zip_name = _zip_file_name(srv, host, stamp)
            zip_path = workdir / zip_name
            n = prog.steps.index(st) + 1
            st["status"], st["phase"] = "active", "zip"
            prog.set_phase("zip", f"[{n}/{len(prog.steps)}] Zipping {'the panel' if is_panel else st['name'][:40]}...")
            prog.src_total, prog.src_read, prog.zip_bytes, prog.up_sent = size_known, 0, 0, 0
            try:
                def refresh() -> None:
                    st["fraction"] = prog.phase_frac = min(0.99, writer.read / size_known) if size_known else \
                        min(0.9, writer.read / (writer.read + 256 * 2**20))      # type: ignore[union-attr]

                writer = ZipWriter(zip_path, level, prog, hook=refresh)
                top = "panel" if is_panel else safe_name(srv["name"])
                skipped_before = writer.skipped
                if is_panel:
                    if C.DB_ENABLED:
                        st["phase"] = "database"
                        db_dump = workdir / "panel-database.sql"
                        try:
                            dump_database(db_dump)
                            writer.add_file(str(db_dump), "database/panel-database.sql")
                        except (Cancelled, RuntimeError):
                            raise
                        except Exception as e:
                            detail = getattr(e, "stderr", b"") or b""
                            notes.append("Panel database skipped (dump failed: "
                                         f"{(detail.decode(errors='replace') or str(e))[:100].strip()})")
                        finally:
                            db_dump.unlink(missing_ok=True)
                        st["phase"] = "zip"
                    wanted = [(C.PANEL_DIR, "panel"), (C.WINGS_CONFIG_DIR, "wings-config"),
                              *[(p, f"extra/{Path(p).name}") for p in C.EXTRA_PATHS]]
                    missing = [a for p, a in wanted[:2] if not os.path.exists(p)]
                    if missing:
                        notes.append("Not found, skipped: " + ", ".join(missing))
                    found = [(p, a) for p, a in wanted if os.path.exists(p)]
                    if not found and not C.DB_ENABLED:
                        writer.zf.close()
                        zip_path.unlink(missing_ok=True)
                        st["status"], st["note"] = "skipped", "no panel files found"
                        prog.items_done += 1
                        continue
                    for p, a in found:
                        writer.add_tree(p, a)
                else:
                    if not Path(srv["path"]).exists():
                        writer.zf.close()
                        zip_path.unlink(missing_ok=True)
                        st["status"], st["note"] = "skipped", "folder missing"
                        row.update(status="SKIPPED", note="folder missing")
                        prog.items_done += 1
                        continue
                    writer.add_text(f"{top}-BACKUP-INFO.txt", _server_zip_info(srv, pretty_stamp, zip_name, top))
                    writer.add_tree(srv["path"], top)
                src_bytes, n_files = writer.read, writer.files
                skipped = writer.skipped - skipped_before
                if skipped:
                    notes.append(f"{st['name'][:30]}: {skipped} file(s) changed/locked while running and were "
                                 "skipped, e.g. " + "; ".join(writer.skip_notes[:1]))
                entries = writer.close()
                zsize = zip_path.stat().st_size
                prog.zip_bytes = zsize

                # verify (+ checksum)
                prog.set_phase("verify", f"[{n}/{len(prog.steps)}] Checking the zip...")
                st["phase"] = "verify"
                with zipfile.ZipFile(zip_path) as z:
                    if len(z.infolist()) != entries:
                        raise RuntimeError("zip self-check failed (entry count differs)")
                sha = _sha256(zip_path, prog) if C.BACKUP_CHECKSUM else None

                # upload this zip (whole file, one piece), then delete it
                prog.set_phase("upload", f"[{n}/{len(prog.steps)}] Uploading {human(zsize)}...")
                st["phase"] = "upload"

                def on_frac(f: float, zsize=zsize) -> None:
                    if prog.cancel.is_set():
                        raise Cancelled("cancelled")
                    if prog.first_upload is None:
                        prog.first_upload = time.time()
                    prog.up_sent = int(zsize * f)
                    prog.phase_frac = f
                    st["fraction"] = f
                    prog.note_bytes(zsize * f)

                for attempt in range(3):
                    try:
                        prog.up_sent, prog.phase_frac = 0, 0.0
                        gf.upload(zip_path, on_frac, read_timeout=3600)
                        break
                    except Cancelled:
                        raise
                    except Exception:
                        if attempt == 2:
                            raise
                        prog.stage = f"Upload failed - trying again ({attempt + 2}/3)..."
                        time.sleep(5 * (attempt + 1))
                prog.uploaded += zsize
                prog.up_sent = 0
                zip_path.unlink(missing_ok=True)
                if sha:
                    try:
                        (workdir / f"{zip_name}.sha256").write_text(f"{sha}  {zip_name}\n")
                        gf.upload(workdir / f"{zip_name}.sha256")
                    except Exception as e:
                        notes.append(f"Checksum file not uploaded ({str(e)[:60]})")
                total_src += src_bytes
                total_zip += zsize
                total_files += n_files
                zips.append({"name": zip_name, "size": zsize, "files": n_files, "sha256": sha,
                             "server": "panel" if is_panel else st["name"]})
                if row is not None:
                    row.update(status="OK", archive=zip_name, size=src_bytes, zip_size=zsize)
                    if skipped:
                        row["note"] = f"{skipped} file(s) could not be read and were skipped"
                st["fraction"], st["status"] = 1.0, "done"
            except (Cancelled, RuntimeError):
                raise
            except Exception as e:      # one broken server must never stop the others
                st["status"], st["note"] = "failed", str(e)[:150]
                if row is not None:
                    row.update(status="FAILED", note=str(e)[:150])
                try:
                    if writer is not None:
                        writer.zf.close()
                except Exception:
                    pass
                zip_path.unlink(missing_ok=True)
            prog.items_done += 1

        if not zips:
            raise RuntimeError("Nothing could be backed up. " +
                               "; ".join(f"{s_['name']}: {s_.get('note', '')}" for s_ in prog.steps[:3]))

        try:
            index = workdir / INDEX_NAME
            index.write_text(_zips_index(pretty_stamp, host, rows, zips, notes))
            gf.upload(index)
        except Exception as e:
            notes.append(f"Index file not uploaded ({str(e)[:80]})")

        prog.set_phase("lock", "Locking the Gofile folder with a password...")
        password: str | None = secrets.token_urlsafe(12)
        try:
            set_password(gf.folder, gf.token, password)
        except Exception as e:
            notes.append(f"Could not set a password ({str(e)[:80]}) - ANYONE with the link can download it")
            password = None
        prog.complete = True
        prog.stage = "All done!"
        ratio = (1 - total_zip / total_src) * 100 if total_src else 0.0
        return {"link": gf.link, "password": password, "notes": notes, "rows": rows, "zips": zips,
                "zip": {"name": f"{len(zips)} zip file(s)", "size": total_zip, "src": total_src,
                        "files": total_files, "sha256": None, "saved_pct": max(0.0, ratio), "level": level}}
    except BaseException:
        if writer is not None:
            try:
                writer.zf.close()
            except Exception:
                pass
        raise
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def _server_zip_info(srv: dict, stamp: str, zip_name: str, top: str) -> str:
    return (
        "SERVER BACKUP INFO\n"
        "==================\n"
        f"Server name : {srv['name']}\n"
        f"Server UUID : {srv['uuid']}\n"
        f"State       : {srv['state']}\n"
        f"Original dir: {srv['path']}\n"
        f"Backup time : {stamp}\n"
        f"Zip file    : {zip_name}\n\n"
        "The folder inside this zip holds all files of the server.\n"
        "To restore (stop the server first):\n"
        f"  unzip -q {zip_name} -d /tmp/restore\n"
        f"  mkdir -p {srv['path']}\n"
        f"  cp -a /tmp/restore/{top}/. {srv['path']}/\n"
        f"  chown -R pterodactyl:pterodactyl {srv['path']}\n"
    )


def _zips_index(stamp: str, host: str, rows: list[dict], zips: list[dict], notes: list[str]) -> str:
    ok = sum(1 for r in rows if r["status"] == "OK")
    lines = [
        "BACKUP INDEX - which zip belongs to which server",
        "================================================",
        f"Backup time : {stamp}",
        f"Host        : {host}",
        f"Servers     : {ok} of {len(rows)} backed up",
        "Every server has its OWN complete .zip (no parts). Download only the ones you need and unzip them.",
        "Restore notes are inside every zip (<server>-BACKUP-INFO.txt). After copying files back run:",
        "  chown -R pterodactyl:pterodactyl <server folder>",
        "",
    ]
    for i, r in enumerate(rows, 1):
        lines += [
            f"{i}. {r['name']}",
            f"   UUID  : {r['uuid']}",
            f"   State : {r['state']}",
            f"   Zip   : {r.get('archive') or '-'}",
            f"   Size  : {human(r['zip_size']) if r.get('zip_size') else '-'} zipped ({human(r['size']) if r.get('size') else '-'} of data)",
            f"   Status: {r['status']}" + (f" ({r['note']})" if r.get("note") else ""),
            "",
        ]
    extra = [z for z in zips if z["server"] == "panel"]
    if extra:
        lines += [f"Panel zip: {extra[0]['name']} ({human(extra[0]['size'])})", ""]
    if notes:
        lines += ["Notes:"] + [f"  - {n}" for n in notes]
    return "\n".join(lines) + "\n"
