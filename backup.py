"""Backup job: every Wings server (one archive per server) + optional panel -> Gofile.

* Servers are found from the Wings node itself (volume folders + Wings API for the names),
  so it works even when the panel database is not set up.
* Every server gets its own archive named after the server, and an index file in the same
  Gofile folder tells you which archive belongs to which server (name + UUID).
* The panel files / Wings config / database are optional extras.
"""
import datetime as dt
import fcntl
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

import config as C
import wings

INDEX_NAME = "00-BACKUP-INDEX.txt"


# ---------- live progress state (written by the worker thread, read by Discord) ----------
class Progress:
    def __init__(self):
        self.steps: list[dict] = []   # {"name","status": pending|active|done|failed|skipped,"note",
                                      #  "fraction" 0..1, "phase": compress|upload, "sent": bytes}
        self.stage = "Starting..."
        self.started = time.time()
        self.first_upload: float | None = None   # when the first byte went out (for speed/ETA)
        self.uploaded = 0             # bytes of finished uploads
        self.complete = False         # backup finished successfully
        self.done = False             # worker finished (success or not)

    def percent(self) -> float:
        if self.complete:
            return 1.0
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
        return self.uploaded + sum(s.get("sent", 0) for s in self.steps if s["status"] == "active")

    def speed(self) -> float:
        """Average upload speed in bytes/second (0 until something was uploaded)."""
        if not self.first_upload:
            return 0.0
        return self.live_uploaded() / max(1.0, time.time() - self.first_upload)

    def eta(self) -> int | None:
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


def _tar_cmd(out: str, items: list[tuple[str, str]], extra_files: list[tuple[Path, str]] | None) -> list[str]:
    """Build the `tar` command line. `out` is a file path, or "-" to write the archive to stdout."""
    if not shutil.which("tar"):
        raise RuntimeError("`tar` is not installed on this VPS")
    level = min(9, max(1, C.BACKUP_LEVEL))
    if shutil.which("pigz"):   # parallel gzip: uses several CPU cores
        threads = max(1, (os.cpu_count() or 2) // max(1, C.BACKUP_PARALLEL))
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


def upload_file(path: Path, folder_id: str | None, token: str | None, on_fraction=None) -> dict:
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
                    r = _session().post(url, data=monitor, headers=headers, timeout=(30, 900))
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


def run_backup(include_servers: bool, prog: Progress, include_panel: bool = True) -> dict:
    """Back up the panel and/or every Wings server.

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
