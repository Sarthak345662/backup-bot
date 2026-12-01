"""Settings read from .env (written by install.sh)."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

TOKEN = os.environ.get("DISCORD_TOKEN", "")
OWNER_IDS = {int(x) for x in os.environ.get("OWNER_IDS", "").split(",") if x.strip().isdigit()}
GOFILE_TOKEN = os.getenv("GOFILE_TOKEN", "")  # optional: your Gofile account token
# optional: your Discord server (guild) ID -> slash commands appear instantly
GUILD_ID = int(os.getenv("GUILD_ID", "0") or 0) if os.getenv("GUILD_ID", "0").strip().isdigit() else 0

PANEL_DIR = os.getenv("PANEL_DIR", "/var/www/pterodactyl")
WINGS_CONFIG_DIR = os.getenv("WINGS_CONFIG_DIR", "/etc/pterodactyl")
# if empty, the folder is read from Wings' config.yml (system.data), else this default
WINGS_VOLUMES_DIR_SET = bool(os.getenv("WINGS_VOLUMES_DIR", "").strip())
WINGS_VOLUMES_DIR = os.getenv("WINGS_VOLUMES_DIR", "").strip() or "/var/lib/pterodactyl/volumes"
EXTRA_PATHS = [p.strip() for p in os.getenv("EXTRA_PATHS", "").split(",") if p.strip()]

DB_NAME = os.getenv("DB_NAME", "panel")
DB_USER = os.getenv("DB_USER", "pterodactyl")
DB_PASS = os.getenv("DB_PASS", "")
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
# The panel database is OPTIONAL. It is only used when a password is set (or DB_ENABLED=true).
# Server backups never need it: server names come from the Wings API.
_db_flag = os.getenv("DB_ENABLED", "").strip().lower()
DB_ENABLED = (_db_flag in ("1", "true", "yes", "on")) if _db_flag else bool(DB_PASS)

# where temporary archives are written before upload (needs room for the biggest server)
BACKUP_TMP_DIR = os.getenv("BACKUP_TMP_DIR", "").strip() or None

# speed: how many archives are compressed + uploaded at the same time, and gzip level (1 = fastest)
BACKUP_PARALLEL = max(1, min(8, int(os.getenv("BACKUP_PARALLEL", "3") or 3))) \
    if os.getenv("BACKUP_PARALLEL", "3").strip().isdigit() else 3
BACKUP_LEVEL = max(1, min(9, int(os.getenv("BACKUP_LEVEL", "1") or 1))) \
    if os.getenv("BACKUP_LEVEL", "1").strip().isdigit() else 1

# folders copied by /migrate (comma separated); empty = built-in defaults
MIGRATE_PATHS = [p.strip() for p in os.getenv("MIGRATE_PATHS", "").split(",") if p.strip()]

# where admins + schedule are stored
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
