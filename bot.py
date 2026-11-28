import asyncio
import datetime as dt
import os
import re
import secrets
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

import discord
import requests
from discord import app_commands
from dotenv import load_dotenv
from requests_toolbelt.multipart.encoder import MultipartEncoder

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


def upload_file(path: Path, folder_id: str | None, token: str | None) -> dict:
    fields = {"file": (path.name, open(path, "rb"), "application/gzip")}
    if folder_id:
        fields["folderId"] = folder_id
    encoder = MultipartEncoder(fields=fields)
    headers = {"Content-Type": encoder.content_type}
    token = token or GOFILE_TOKEN
    if token:
        headers["Authorization"] = f"Bearer {token}"
    r = requests.post("https://upload.gofile.io/uploads", data=encoder,
                      headers=headers, timeout=None)
    r.raise_for_status()
    return r.json()["data"]


def set_password(folder_id: str, token: str, password: str) -> None:
    r = requests.put(
        f"https://api.gofile.io/contents/{folder_id}/update",
        headers={"Authorization": f"Bearer {token}"},
        json={"attribute": "password", "attributeValue": password},
        timeout=60,
    )
    r.raise_for_status()


def run_backup(include_servers: bool) -> dict:
    workdir = Path(tempfile.mkdtemp(prefix="vpsbackup-"))
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    done, failed = [], []
    try:
        # 1) panel: files + database + wings config + extra paths
        db_dump = workdir / "panel-database.sql"
        try:
            dump_database(db_dump)
        except Exception as e:
            db_dump.write_text(f"-- database dump failed: {e}\n")
            failed.append(f"panel database dump ({e})")

        panel_tar = workdir / f"panel-{stamp}.tar.gz"
        make_tar(panel_tar, [
            (str(db_dump), "panel-database.sql"),
            (PANEL_DIR, "panel"),
            (WINGS_CONFIG_DIR, "wings-config"),
            *[(p, f"extra/{Path(p).name}") for p in EXTRA_PATHS],
        ])
        data = upload_file(panel_tar, None, None)  # creates the folder
        folder_id = data["parentFolder"]
        token = GOFILE_TOKEN or data.get("guestToken", "")
        link = data["downloadPage"]
        done.append("panel")
        panel_tar.unlink(missing_ok=True)
        db_dump.unlink(missing_ok=True)

        # 2) every server on the panel, one archive each (archive -> upload -> delete)
        if include_servers:
            try:
                servers = get_servers()
            except Exception as e:
                servers = []
                failed.append(f"server list ({e})")
            for uuid, name in servers:
                vol = Path(WINGS_VOLUMES_DIR) / uuid
                if not vol.exists():
                    failed.append(f"{name} (not on this node)")
                    continue
                archive = workdir / f"server-{safe_name(name)}-{uuid[:8]}-{stamp}.tar.gz"
                try:
                    make_tar(archive, [(str(vol), safe_name(name))])
                    upload_file(archive, folder_id, token)
                    done.append(name)
                except Exception as e:
                    failed.append(f"{name} ({e})")
                finally:
                    archive.unlink(missing_ok=True)

        # 3) password-protect the whole folder
        password = secrets.token_urlsafe(12)
        set_password(folder_id, token, password)
        return {"link": link, "password": password, "done": done, "failed": failed}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)  # never leave backups on disk


# ---------- discord ----------
@tree.command(name="backup", description="Backup panel + all its servers, upload to Gofile, DM the password")
@app_commands.describe(servers="Also back up every server running on the panel (default: yes)")
async def backup(interaction: discord.Interaction, servers: bool = True):
    if interaction.user.id not in OWNER_IDS:
        await interaction.response.send_message("Not allowed.", ephemeral=True)
        return

    await interaction.response.send_message(
        "Backup start ho gaya. Complete hone pe DM karunga.", ephemeral=True)
    try:
        r = await asyncio.to_thread(run_backup, servers)
        msg = (f"✅ **Backup finished**\nLink: {r['link']}\nPassword: `{r['password']}`\n"
               f"Backed up ({len(r['done'])}): {', '.join(r['done'])}")
        if r["failed"]:
            msg += "\n⚠️ Failed/skipped:\n" + "\n".join(f"- {f}" for f in r["failed"])
        await interaction.user.send(msg[:1990])
    except Exception as e:
        await interaction.user.send(f"❌ Backup failed: `{e}`")


@tree.command(name="help", description="Show what this bot can do")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="VPS Backup Bot",
        description="Backs up your panel and servers, uploads to Gofile and DMs you the link + password.",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="/backup",
        value="Backup the panel (files + database), Wings config, extra paths and **every server** on the panel.",
        inline=False,
    )
    embed.add_field(
        name="/backup servers:False",
        value="Backup the panel only (skip game servers).",
        inline=False,
    )
    embed.add_field(name="/help", value="Show this message.", inline=False)
    embed.set_footer(text="Only authorised owners can run /backup. Make sure your DMs are open to receive the password.")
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
