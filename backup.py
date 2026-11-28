"""Backup job: panel + Wings config + every server -> Gofile (one password-protected folder)."""
import datetime as dt
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

import config as C


# ---------- live progress state (written by the worker thread, read by Discord) ----------
class Progress:
    def __init__(self):
        self.steps: list[dict] = []   # {"name", "status": pending|active|done|failed|skipped, "note"}
        self.fraction = 0.0           # progress inside the active step (0..1)
        self.stage = "Starting..."
        self.started = time.time()
        self.uploaded = 0             # bytes uploaded so far
        self.complete = False         # backup finished successfully
        self.done = False             # worker finished (success or not)

    def percent(self) -> float:
        if self.complete:
            return 1.0
        if not self.steps:
            return 0.0
        finished = sum(1 for s in self.steps if s["status"] in ("done", "failed", "skipped"))
        return min(1.0, (finished + self.fraction) / len(self.steps))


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
            stdout=out, env=db_env(), check=True,
        )


def get_servers() -> list[tuple[str, str]]:
    """Return [(uuid, name)] of every server on the panel, read from the panel DB."""
    res = subprocess.run(
        ["mysql", "-h", C.DB_HOST, "-u", C.DB_USER, "-N", "-B", C.DB_NAME,
         "-e", "SELECT uuid, name FROM servers"],
        capture_output=True, text=True, env=db_env(), check=True,
    )
    servers = []
    for line in res.stdout.splitlines():
        uuid, _, name = line.partition("\t")
        if uuid:
            servers.append((uuid, name or uuid))
    return servers


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_") or "server"


def make_tar(dest: Path, sources: list[tuple[str, str]]) -> None:
    with tarfile.open(dest, "w:gz") as tar:
        for path, arcname in sources:
            if os.path.exists(path):
                tar.add(path, arcname=arcname)


# ---------- Gofile ----------
_UPLOAD_URL: str | None = None  # remembered once an endpoint works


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


def upload_file(path: Path, folder_id: str | None, token: str | None, on_fraction=None) -> dict:
    global _UPLOAD_URL
    token = token or C.GOFILE_TOKEN
    last_error: Exception | None = None

    for url in _upload_candidates():
        with open(path, "rb") as fh:
            fields = {"file": (path.name, fh, "application/gzip")}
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
                r = requests.post(url, data=monitor, headers=headers, timeout=None)
            except requests.RequestException as e:
                last_error = e
                continue

        if r.status_code in (404, 405, 410):
            last_error = RuntimeError(f"{r.status_code} at {url}")
            continue
        r.raise_for_status()
        j = r.json()
        if j.get("status") != "ok":
            raise RuntimeError(f"Gofile error: {j.get('status')}")
        _UPLOAD_URL = url
        return j["data"]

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


# ---------- the backup job ----------
def run_backup(include_servers: bool, prog: Progress) -> dict:
    workdir = Path(tempfile.mkdtemp(prefix="vpsbackup-"))
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    notes: list[str] = []
    try:
        servers: list[tuple[str, str]] = []
        if include_servers:
            prog.stage = "Reading the server list from the panel database..."
            try:
                servers = get_servers()
            except Exception as e:
                notes.append(f"Could not read the server list ({e})")

        prog.steps = [{"name": "Panel + Wings config", "status": "pending"}] + [
            {"name": name, "status": "pending", "uuid": uuid} for uuid, name in servers
        ]

        # ---- step 0: panel files + database + wings config + extra paths ----
        step = prog.steps[0]
        step["status"], prog.fraction = "active", 0.0

        prog.stage = "Dumping the panel database..."
        db_dump = workdir / "panel-database.sql"
        try:
            dump_database(db_dump)
        except Exception as e:
            db_dump.write_text(f"-- database dump failed: {e}\n")
            notes.append(f"Panel database dump failed ({e})")
        prog.fraction = 0.1

        prog.stage = "Compressing panel files and Wings config..."
        panel_tar = workdir / f"panel-{stamp}.tar.gz"
        make_tar(panel_tar, [
            (str(db_dump), "panel-database.sql"),
            (C.PANEL_DIR, "panel"),
            (C.WINGS_CONFIG_DIR, "wings-config"),
            *[(p, f"extra/{Path(p).name}") for p in C.EXTRA_PATHS],
        ])
        prog.fraction = 0.3

        prog.stage = f"Uploading panel backup to Gofile ({human(panel_tar.stat().st_size)})..."
        data = upload_file(panel_tar, None, None,
                           lambda f: setattr(prog, "fraction", 0.3 + 0.7 * f))
        prog.uploaded += panel_tar.stat().st_size
        folder_id = data["parentFolder"]
        token = C.GOFILE_TOKEN or data.get("guestToken", "")
        link = data["downloadPage"]
        panel_tar.unlink(missing_ok=True)
        db_dump.unlink(missing_ok=True)
        step["status"], prog.fraction = "done", 0.0

        # ---- one step per server (compress -> upload -> delete) ----
        for step in prog.steps[1:]:
            name, uuid = step["name"], step["uuid"]
            vol = Path(C.WINGS_VOLUMES_DIR) / uuid
            if not vol.exists():
                step["status"], step["note"] = "skipped", "not on this node"
                continue

            step["status"], prog.fraction = "active", 0.0
            archive = workdir / f"server-{safe_name(name)}-{uuid[:8]}-{stamp}.tar.gz"
            try:
                prog.stage = f"Compressing server: {name}..."
                make_tar(archive, [(str(vol), safe_name(name))])
                prog.fraction = 0.3
                size = archive.stat().st_size
                prog.stage = f"Uploading server: {name} ({human(size)})..."
                upload_file(archive, folder_id, token,
                            lambda f: setattr(prog, "fraction", 0.3 + 0.7 * f))
                prog.uploaded += size
                step["status"] = "done"
            except Exception as e:
                step["status"], step["note"] = "failed", str(e)
            finally:
                archive.unlink(missing_ok=True)
                prog.fraction = 0.0

        # ---- lock the folder ----
        prog.stage = "Locking the Gofile folder with a password..."
        password = secrets.token_urlsafe(12)
        set_password(folder_id, token, password)
        prog.complete = True
        prog.stage = "All done!"
        return {"link": link, "password": password, "notes": notes}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)  # never leave backups on disk
