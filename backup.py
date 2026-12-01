"""Backup job: every Wings server (one archive per server) + optional panel -> Gofile.

* Servers are found from the Wings node itself (volume folders + Wings API for the names),
  so it works even when the panel database is not set up.
* Every server gets its own archive named after the server, and an index file in the same
  Gofile folder tells you which archive belongs to which server (name + UUID).
* The panel files / Wings config / database are optional extras.
"""
import datetime as dt
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

import config as C
import wings

INDEX_NAME = "00-BACKUP-INDEX.txt"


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
            stdout=out, stderr=subprocess.PIPE, env=db_env(), check=True, timeout=1800,
        )


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_.")[:80] or "server"


def _sed_escape(s: str) -> str:
    return re.sub(r"([\\|.\[\]*^$&/(){}+?])", r"\\\1", s)


def make_tar(dest: Path, items: list[tuple[str, str]], extra_files: list[tuple[Path, str]] | None = None,
             on_size=None) -> list[str]:
    """Create a .tar.gz with the system `tar`.

    items       -> [(absolute path on disk, name inside the archive)]
    extra_files -> [(folder, filename)] added as-is at the top of the archive
    Files that change or vanish while a server is running do NOT break the archive (GNU tar
    handles that safely, Python's tarfile does not). Returns a list of warnings.
    """
    if not shutil.which("tar"):
        raise RuntimeError("`tar` is not installed on this VPS")
    compressor = "pigz -1" if shutil.which("pigz") else "gzip -1"
    cmd = ["tar", "--use-compress-program", compressor, "-cf", str(dest),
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

    with tempfile.TemporaryFile() as errf:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errf)
        while proc.poll() is None:
            time.sleep(1)
            if on_size:
                try:
                    on_size(dest.stat().st_size)
                except OSError:
                    pass
        errf.seek(0)
        err = errf.read().decode(errors="replace").strip()
    if proc.returncode not in (0, 1):   # 1 = "file changed while reading" -> fine on a live server
        raise RuntimeError(f"tar failed (code {proc.returncode}): {err[-300:] or 'no details'}")
    if not dest.exists() or dest.stat().st_size == 0:
        raise RuntimeError("the archive is empty")
    return [l for l in err.splitlines() if l.strip()][-3:] if proc.returncode == 1 else []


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
                    r = requests.post(url, data=monitor, headers=headers, timeout=None)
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
        "",
    ]
    for i, r in enumerate(rows, 1):
        lines += [
            f"{i}. {r['name']}",
            f"   UUID   : {r['uuid']}",
            f"   State  : {r['state']}",
            f"   Archive: {r.get('archive') or '-'}",
            f"   Size   : {human(r['size']) if r.get('size') else '-'}",
            f"   Status : {r['status']}" + (f" ({r['note']})" if r.get("note") else ""),
            "",
        ]
    if notes:
        lines += ["Notes:"] + [f"  - {n}" for n in notes]
    return "\n".join(lines) + "\n"


# ---------- the backup job ----------
def run_backup(include_servers: bool, prog: Progress, include_panel: bool = True) -> dict:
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
            prog.steps.append({"name": "Panel + Wings config", "status": "pending", "kind": "panel"})
        for srv in servers:
            prog.steps.append({"name": srv["name"], "status": "pending", "kind": "server", "srv": srv})
        if not prog.steps:
            raise RuntimeError("Nothing to back up. " + "; ".join(notes))

        # ---- Gofile folder ----
        gf = {"folder": None, "token": C.GOFILE_TOKEN or None, "link": None}
        if C.GOFILE_TOKEN:
            prog.stage = "Creating the Gofile folder..."
            try:
                gf["folder"], gf["link"] = create_folder(C.GOFILE_TOKEN, f"backup-{stamp}")
            except Exception as e:
                notes.append(f"Could not create a folder with your Gofile token ({str(e)[:80]}) - used a guest upload")
                gf["token"] = None

        def upload(path: Path, on_fraction=None) -> dict:
            data = upload_file(path, gf["folder"], gf["token"], on_fraction)
            if not gf["folder"]:     # the first guest upload creates the folder
                gf["folder"] = data["parentFolder"]
                gf["token"] = data.get("guestToken") or gf["token"]
                gf["link"] = data["downloadPage"]
            if "downloadPage" in data and not gf["link"]:
                gf["link"] = data["downloadPage"]
            return data

        # ---- panel files + (optional) database + wings config + extra paths ----
        if include_panel:
            step = prog.steps[0]
            step["status"], prog.fraction = "active", 0.0
            try:
                db_dump = workdir / "panel-database.sql"
                extra_files = []
                if C.DB_ENABLED:
                    prog.stage = "Dumping the panel database..."
                    try:
                        dump_database(db_dump)
                        extra_files.append((workdir, db_dump.name))
                    except Exception as e:
                        db_dump.unlink(missing_ok=True)
                        detail = getattr(e, "stderr", b"") or b""
                        notes.append("Panel database skipped (dump failed: "
                                     f"{(detail.decode(errors='replace') or str(e))[:100].strip()})")
                prog.fraction = 0.1

                items = [(C.PANEL_DIR, "panel"), (C.WINGS_CONFIG_DIR, "wings-config"),
                         *[(p, f"extra/{Path(p).name}") for p in C.EXTRA_PATHS]]
                items = [(p, a) for p, a in items if os.path.exists(p)]
                missing = [a for p, a in [(C.PANEL_DIR, "panel"), (C.WINGS_CONFIG_DIR, "wings-config")]
                           if not os.path.exists(p)]
                if missing:
                    notes.append("Not found, skipped: " + ", ".join(missing))
                if not items and not extra_files:
                    step["status"], step["note"] = "skipped", "no panel files found"
                else:
                    prog.stage = "Compressing panel files and Wings config..."
                    panel_tar = workdir / f"panel-{stamp}.tar.gz"
                    make_tar(panel_tar, items, extra_files,
                             on_size=lambda n: setattr(prog, "fraction", 0.1 + 0.2 * n / (n + 256 * 2**20)))
                    prog.fraction = 0.3
                    size = panel_tar.stat().st_size
                    prog.stage = f"Uploading panel backup to Gofile ({human(size)})..."
                    upload(panel_tar, lambda f: setattr(prog, "fraction", 0.3 + 0.7 * f))
                    prog.uploaded += size
                    step["status"] = "done"
            except Exception as e:
                step["status"], step["note"] = "failed", str(e)[:150]
            finally:
                (workdir / "panel-database.sql").unlink(missing_ok=True)
                for f in workdir.glob("panel-*.tar.gz"):
                    f.unlink(missing_ok=True)
                prog.fraction = 0.0

        # ---- one archive per server (compress -> upload -> delete) ----
        rows: list[dict] = []
        for step in [s for s in prog.steps if s["kind"] == "server"]:
            srv = step["srv"]
            name = srv["name"]
            row = {"name": name, "uuid": srv["uuid"], "state": srv["state"], "status": "FAILED"}
            rows.append(row)
            vol = Path(srv["path"])
            if not vol.exists():
                step["status"], step["note"] = "skipped", "folder missing"
                row.update(status="SKIPPED", note="folder missing")
                continue

            step["status"], prog.fraction = "active", 0.0
            short = srv["uuid"][:8]
            base = f"server-{safe_name(name)}-{short}" if srv.get("named", True) else f"server-{name}"
            archive = workdir / f"{base}-{stamp}.tar.gz"
            info_dir = workdir / f"info-{short}"
            info = info_dir / "BACKUP-INFO.txt"
            try:
                info_dir.mkdir(exist_ok=True)
                info.write_text(_info_text(srv, pretty_stamp, archive.name))
                prog.stage = f"Compressing server: {name}..."
                warn = make_tar(
                    archive, [(str(vol), safe_name(name))], [(info_dir, info.name)],
                    on_size=lambda n, nm=name: (
                        setattr(prog, "fraction", 0.3 * n / (n + 256 * 2**20)),
                        setattr(prog, "stage", f"Compressing server: {nm} ({human(n)} so far)..."),
                    ))
                prog.fraction = 0.3
                size = archive.stat().st_size
                prog.stage = f"Uploading server: {name} ({human(size)})..."
                upload(archive, lambda f: setattr(prog, "fraction", 0.3 + 0.7 * f))
                prog.uploaded += size
                step["status"] = "done"
                row.update(status="OK", archive=archive.name, size=size)
                if warn:
                    row["note"] = "some files changed while the server was running"
            except Exception as e:
                step["status"], step["note"] = "failed", str(e)[:150]
                row.update(status="FAILED", note=str(e)[:150])
            finally:
                archive.unlink(missing_ok=True)
                shutil.rmtree(info_dir, ignore_errors=True)
                prog.fraction = 0.0

        if not gf["folder"]:
            raise RuntimeError("Nothing could be uploaded. " +
                               "; ".join(f"{s['name']}: {s.get('note', '')}" for s in prog.steps[:3]))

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
        return {"link": gf["link"], "password": password, "notes": notes}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)  # never leave backups on disk
