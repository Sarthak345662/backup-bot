"""Settings read from .env (written by install.sh)."""
import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

TOKEN = os.environ.get("DISCORD_TOKEN", "")
OWNER_IDS = {int(x) for x in os.environ.get("OWNER_IDS", "").split(",") if x.strip()}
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

# folders copied by /migrate (comma separated); empty = built-in defaults
MIGRATE_PATHS = [p.strip() for p in os.getenv("MIGRATE_PATHS", "").split(",") if p.strip()]

# where admins + schedule are stored
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))
