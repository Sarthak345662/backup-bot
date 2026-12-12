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

def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.getenv(name, "").strip()
    try:
        val = int(raw) if raw else default
    except ValueError:
        val = default
    return max(lo, min(hi, val))


# speed settings
# BACKUP_PARALLEL : how many archives are compressed at the same time (CPU / disk read bound)
# UPLOAD_PARALLEL : how many upload connections run at the same time (network bound; one TCP
#                   connection rarely reaches 100 MB/s, so several are used together)
# BACKUP_PART_MB  : every archive is cut into parts of this size; each part starts uploading the
#                   moment it is complete while the rest of the archive is still being compressed
# BACKUP_LEVEL    : gzip level (1 = fastest)
_cpus = os.cpu_count() or 2
BACKUP_PARALLEL = _int_env("BACKUP_PARALLEL", min(4, _cpus), 1, 16)
UPLOAD_PARALLEL = _int_env("UPLOAD_PARALLEL", 8, 1, 32)
BACKUP_PART_MB = _int_env("BACKUP_PART_MB", 256, 32, 4096)
BACKUP_LEVEL = _int_env("BACKUP_LEVEL", 1, 0, 9)   # 0 = no compression (fastest), 1 = fast ... 9 = smallest

# BACKUP_MODE     : "servers"    -> ONE .zip PER SERVER (+ one for the panel), no parts, same Gofile folder  [default]
#                   "single"     -> ONE .zip with everything (all servers + panel together)
#                   "per_server" -> the old way: one .tar.gz per server, cut into parts
# BACKUP_CHECKSUM : write a SHA-256 of the finished zip next to it (so you can check your download)
# BACKUP_EXCLUDE : comma separated patterns that are left out of the zip, e.g. "*.log,logs,cache,node_modules"
BACKUP_MODE = os.getenv("BACKUP_MODE", "servers").strip().lower()
if BACKUP_MODE not in ("servers", "single", "per_server"):
    BACKUP_MODE = "servers"
BACKUP_CHECKSUM = os.getenv("BACKUP_CHECKSUM", "true").strip().lower() not in ("0", "false", "no", "off")
BACKUP_EXCLUDE = [p.strip() for p in os.getenv("BACKUP_EXCLUDE", "").split(",") if p.strip()]

# folders copied by /migrate (comma separated); empty = built-in defaults
MIGRATE_PATHS = [p.strip() for p in os.getenv("MIGRATE_PATHS", "").split(",") if p.strip()]

# where admins + schedule are stored
DATA_DIR = Path(os.getenv("DATA_DIR", str(BASE_DIR / "data")))

# ---- website (runs inside the bot, name + look come from the bot) ----
# WEB_ENABLED : true/false   WEB_HOST : 0.0.0.0 = reachable on the VPS IP (use 127.0.0.1 behind nginx)
# WEB_PORT    : default 3000 -> http://<vps-ip>:3000
WEB_ENABLED = os.getenv("WEB_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
WEB_HOST = os.getenv("WEB_HOST", "0.0.0.0").strip() or "0.0.0.0"
WEB_PORT = _int_env("WEB_PORT", 3000, 1, 65535)

# ---- CPU limit + overload protection (see cpuguard.py) ----
# CPU_LIMIT           : the backup may use at most this % of the whole VPS CPU (5-100, 100 = no limit)
# GUARD_ENABLED       : watch the VPS; pause the backup when it is overloaded, continue when calm
# GUARD_CPU_MAX       : pause when the whole-VPS CPU stays above this % ...
# GUARD_RAM_MIN       : ... or when free RAM falls below this %
# GUARD_LOAD_MAX      : optional: pause when load average per core is above this (0 = off)
# GUARD_RESUME_SECONDS: the VPS must be calm this long before the backup continues
# GUARD_MAX_PAUSE_MIN : give up when overloaded longer than this (0 = wait forever)
CPU_LIMIT = _int_env("CPU_LIMIT", 20, 5, 100)
GUARD_ENABLED = os.getenv("GUARD_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
GUARD_CPU_MAX = _int_env("GUARD_CPU_MAX", 90, 50, 100)
GUARD_RAM_MIN = _int_env("GUARD_RAM_MIN", 8, 1, 50)
GUARD_LOAD_MAX = _int_env("GUARD_LOAD_MAX", 0, 0, 50)
GUARD_RESUME_SECONDS = _int_env("GUARD_RESUME_SECONDS", 20, 3, 600)
GUARD_MAX_PAUSE_MIN = _int_env("GUARD_MAX_PAUSE_MIN", 120, 0, 1440)
if GUARD_ENABLED and CPU_LIMIT < 100:      # few compressors at once, so the 20 % are not split into many bursts
    BACKUP_PARALLEL = min(BACKUP_PARALLEL, max(1, int(_cpus * CPU_LIMIT / 100)))
