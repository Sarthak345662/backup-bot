import asyncio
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

import discord
import requests
from discord import app_commands
from dotenv import load_dotenv
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

load_dotenv()

# ---------- config (from .env) ----------
TOKEN = os.environ["DISCORD_TOKEN"]
OWNER_IDS = {int(x) for x in os.environ["OWNER_IDS"].split(",") if x.strip()}
GOFILE_TOKEN = os.getenv("GOFILE_TOKEN", "")  # optional: your Gofile account token
# optional: your Discord server (guild) ID -> slash commands appear instantly
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0)

PANEL_DIR = os.getenv("PANEL_DIR", "/var/www/pterodactyl")
WINGS_CONFIG_DIR = os.getenv("WINGS_CONFIG_DIR", "/etc/pterodactyl")
WINGS_VOLUMES_DIR = os.getenv("WINGS_VOLUMES_DIR", "/var/lib/pterodactyl/volumes")
EXTRA_PATHS = [p.strip() for p in os.getenv("EXTRA_PATHS", "").split(",") if p.strip()]

DB_NAME = os.getenv("DB_NAME", "panel")
DB_USER = os.getenv("DB_USER", "pterodactyl")
DB_PASS = os.getenv("DB_PASS", "")
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)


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
    filled = int(round(p * width))
    return "█" * filled + "░" * (width - filled)


STATUS_EMOJI = {"pending": "⏳", "active": "🔄", "done": "✅", "failed": "❌", "skipped": "⚠️"}


def progress_embed(p: Progress, title: str = "📦 Backup in progress",
                   color: discord.Color | None = None) -> discord.Embed:
    pct = p.percent()
    embed = discord.Embed(
        title=title,
        description=f"`[{bar(pct)}]` **{pct * 100:.0f}%**\n{p.stage}",
        color=color or discord.Color.blurple(),
    )
    done = [s for s in p.steps if s["status"] == "done"]
    problems = [s for s in p.steps if s["status"] in ("failed", "skipped")]
    active = [s for s in p.steps if s["status"] == "active"]
    pending = [s for s in p.steps if s["status"] == "pending"]

    lines = []
    if done:
        lines.append(f"✅ {len(done)} completed")
    for s in problems[:5]:
        lines.append(f"{STATUS_EMOJI[s['status']]} {s['name'][:50]} — {s.get('note', '')[:60]}")
    if len(problems) > 5:
        lines.append(f"…and {len(problems) - 5} more skipped/failed")
    for s in active:
        lines.append(f"🔄 {s['name'][:60]}")
    for s in pending[:4]:
        lines.append(f"⏳ {s['name'][:60]}")
    if len(pending) > 4:
        lines.append(f"⏳ …and {len(pending) - 4} more waiting")

    finished = len(done) + len(problems)
    embed.add_field(name=f"Steps ({finished}/{len(p.steps)})",
                    value="\n".join(lines)[:1024] or "—", inline=False)
    elapsed = int(time.time() - p.started)
    embed.set_footer(text=f"Elapsed {elapsed // 60:02d}:{elapsed % 60:02d}  •  Uploaded {human(p.uploaded)}")
    return embed


# ---------- helpers (blocking, run in a thread) ----------
def db_env() -> dict:
    return {**os.environ, "MYSQL_PWD": DB_PASS}


def dump_database(dest: Path) -> None:
    with open(dest, "wb") as out:
        subprocess.run(
            ["mysqldump", "-h", DB_HOST, "-u", DB_USER,
             "--single-transaction", "--routines", DB_NAME],
            stdout=out, env=db_env(), check=True,
        )


def get_servers() -> list[tuple[str, str]]:
    """Return [(uuid, name)] of every server on the panel, read from the panel DB."""
    res = subprocess.run(
        ["mysql", "-h", DB_HOST, "-u", DB_USER, "-N", "-B", DB_NAME,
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
    token = token or GOFILE_TOKEN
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
            (PANEL_DIR, "panel"),
            (WINGS_CONFIG_DIR, "wings-config"),
            *[(p, f"extra/{Path(p).name}") for p in EXTRA_PATHS],
        ])
        prog.fraction = 0.3

        prog.stage = f"Uploading panel backup to Gofile ({human(panel_tar.stat().st_size)})..."
        data = upload_file(panel_tar, None, None,
                           lambda f: setattr(prog, "fraction", 0.3 + 0.7 * f))
        prog.uploaded += panel_tar.stat().st_size
        folder_id = data["parentFolder"]
        token = GOFILE_TOKEN or data.get("guestToken", "")
        link = data["downloadPage"]
        panel_tar.unlink(missing_ok=True)
        db_dump.unlink(missing_ok=True)
        step["status"], prog.fraction = "done", 0.0

        # ---- one step per server (compress -> upload -> delete) ----
        for step in prog.steps[1:]:
            name, uuid = step["name"], step["uuid"]
            vol = Path(WINGS_VOLUMES_DIR) / uuid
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


# ---------- discord ----------
_running = False


@tree.command(name="backup", description="Back up the panel and all its servers, upload to Gofile, DM the password")
@app_commands.describe(servers="Also back up every server running on the panel (default: yes)")
async def backup(interaction: discord.Interaction, servers: bool = True):
    global _running
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("You are not allowed to use this command.", ephemeral=True)
        return
    if _running:
        await interaction.response.send_message("A backup is already running. Please wait for it to finish.",
                                                ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    prog = Progress()
    try:
        msg = await interaction.user.send(embed=progress_embed(prog))
    except discord.Forbidden:
        await interaction.followup.send(
            "❌ I can't DM you. Enable *Direct Messages* from server members in this server's privacy settings, "
            "then try again.", ephemeral=True)
        return

    _running = True
    await interaction.followup.send("✅ Backup started! Follow the live progress in your DMs.", ephemeral=True)

    async def updater():
        while not prog.done:
            try:
                await msg.edit(embed=progress_embed(prog))
            except discord.HTTPException:
                pass
            await asyncio.sleep(3)

    task = asyncio.create_task(updater())
    try:
        result = await asyncio.to_thread(run_backup, servers, prog)
        prog.done = True
        await task
        await msg.edit(embed=progress_embed(prog, "✅ Backup complete", discord.Color.green()))

        steps = prog.steps
        ok = sum(1 for s in steps if s["status"] == "done")
        bad = [s for s in steps if s["status"] in ("failed", "skipped")]
        elapsed = int(time.time() - prog.started)
        embed = discord.Embed(title="🔐 Your backup is ready", color=discord.Color.green())
        embed.add_field(name="Link", value=result["link"], inline=False)
        embed.add_field(name="Password", value=f"||`{result['password']}`||", inline=False)
        embed.add_field(name="Summary",
                        value=f"{ok}/{len(steps)} backed up • {human(prog.uploaded)} • "
                              f"{elapsed // 60}m {elapsed % 60}s",
                        inline=False)
        issues = [f"• {s['name'][:50]}: {s.get('note', '')[:70]}" for s in bad[:8]] + \
                 [f"• {n[:100]}" for n in result["notes"]]
        if issues:
            embed.add_field(name="⚠️ Warnings", value="\n".join(issues)[:1024], inline=False)
        embed.set_footer(text="Keep this link and password private — the backup contains secrets.")
        await interaction.user.send(embed=embed)
    except Exception as e:
        prog.done = True
        await task
        prog.stage = "Failed"
        try:
            await msg.edit(embed=progress_embed(prog, "❌ Backup failed", discord.Color.red()))
        except discord.HTTPException:
            pass
        await interaction.user.send(f"❌ Backup failed: `{str(e)[:1500]}`")
    finally:
        _running = False


@tree.command(name="help", description="Show what this bot can do")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="VPS Backup Bot",
        description="Backs up your panel and servers, uploads to Gofile and DMs you the link + password.",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="/backup",
        value="Back up the panel (files + database), Wings config, extra paths and **every server** on the panel. "
              "You get a live progress bar in your DMs.",
        inline=False,
    )
    embed.add_field(name="/backup servers:False", value="Back up the panel only (skip game servers).", inline=False)
    embed.add_field(name="/help", value="Show this message.", inline=False)
    embed.set_footer(text="Only authorised owners can run /backup. Keep your DMs open to receive the password.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@client.event
async def on_ready():
    if GUILD_ID:
        guild = discord.Object(id=GUILD_ID)
        tree.copy_global_to(guild=guild)
        await tree.sync(guild=guild)       # instant
        tree.clear_commands(guild=None)    # remove old slow global copies (no duplicates)
        await tree.sync()
        print(f"Commands synced instantly to guild {GUILD_ID}")
    else:
        await tree.sync()                  # global: can take up to ~1 hour to appear
        print("Commands synced globally (set GUILD_ID for instant commands)")
    print(f"Logged in as {client.user}")


client.run(TOKEN)
