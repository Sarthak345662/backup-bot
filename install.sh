#!/usr/bin/env bash
# One-command installer for the VPS backup bot.
# Asks for every .env value, installs dependencies, and runs the bot in the background.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root:  sudo bash install.sh"
  exit 1
fi

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SERVICE="vps-backup-bot"
cd "$APP_DIR"

echo "=== VPS Backup Bot installer ==="
echo "Install folder: $APP_DIR"
echo

# ---------- system packages ----------
apt_update() {
  # third-party repos (e.g. the ondrej PHP PPA) sometimes change their Label/Version -> apt refuses to
  # update until that is accepted. Accept it, and never let a broken repo stop the installer.
  apt-get update -y --allow-releaseinfo-change || apt-get update -y || \
    echo "!! apt-get update reported errors (a third-party repository?) - continuing with the package lists we have."
}

if command -v apt-get >/dev/null 2>&1; then
  need=()
  command -v python3 >/dev/null 2>&1 || need+=(python3)
  python3 -c "import venv, ensurepip" >/dev/null 2>&1 || need+=(python3-venv python3-pip)
  command -v tar >/dev/null 2>&1 || need+=(tar)
  if [ "${#need[@]}" -gt 0 ]; then
    echo ">> Installing system packages: ${need[*]}"
    apt_update
    DEBIAN_FRONTEND=noninteractive apt-get install -y "${need[@]}" || {
      echo
      echo "!! Could not install: ${need[*]}"
      echo "   Fix apt first (try:  apt-get update --allow-releaseinfo-change ), then run the installer again."
      exit 1
    }
  fi
  # optional extras (best effort, never fatal):
  #   pigz = multi-core compression (much faster backups), mariadb-client = only for the optional panel database
  extras=()
  command -v pigz >/dev/null 2>&1 || extras+=(pigz)
  command -v mysqldump >/dev/null 2>&1 || extras+=(mariadb-client)
  if [ "${#extras[@]}" -gt 0 ]; then
    echo ">> Installing optional packages: ${extras[*]}"
    for pkg in "${extras[@]}"; do
      DEBIAN_FRONTEND=noninteractive apt-get install -y "$pkg" >/dev/null 2>&1 \
        || echo "   ($pkg not installed - fine, the bot works without it)"
    done
  fi
else
  echo "!! apt-get not found. Make sure python3, python3-venv and tar are installed (pigz is optional but faster)."
fi

# ---------- helpers ----------
env_get() {  # env_get FILE KEY  -> value without quotes
  [ -f "$1" ] || return 0
  grep -E "^$2=" "$1" | head -n1 | cut -d= -f2- | sed -e "s/^['\"]//" -e "s/['\"]\$//" || true
}

ask() {  # ask VAR "Prompt" "default" [secret=1] [required=1]
  local var="$1" prompt="$2" default="${3:-}" secret="${4:-0}" required="${5:-0}" val shown p
  while true; do
    shown=""
    if [ -n "$default" ]; then
      if [ "$secret" = "1" ]; then shown=" [press Enter to keep detected value]"; else shown=" [$default]"; fi
    fi
    p="$prompt$shown: "
    if [ "$secret" = "1" ]; then
      read -rsp "$p" val </dev/tty; echo >/dev/tty
    else
      read -rp "$p" val </dev/tty
    fi
    val="${val:-$default}"
    if [ "$required" = "1" ] && [ -z "$val" ]; then
      echo "This value is required." >/dev/tty
      continue
    fi
    printf -v "$var" '%s' "$val"
    return 0
  done
}

quote() {  # single-quote a value for .env (python-dotenv compatible)
  local v="${1//\\/\\\\}"
  v="${v//\'/\\\'}"
  printf "'%s'" "$v"
}

# ---------- questions ----------
echo "Answer the questions below (this creates your .env file)."
echo

ask DISCORD_TOKEN "Discord bot token" "" 1 1
ask OWNER_IDS "Your Discord user ID(s) (comma separated; they can run /backup and get the DM)" "" 0 1
ask GOFILE_TOKEN "Gofile account token (optional, press Enter for guest uploads)" "" 1 0
ask GUILD_ID "Discord server (guild) ID for INSTANT slash commands (right-click server > Copy Server ID; Enter to skip)" "" 0 0

ask PANEL_DIR "Panel directory" "/var/www/pterodactyl"
ask WINGS_CONFIG_DIR "Wings config directory" "/etc/pterodactyl"
# detect the volumes folder from Wings' own config (system.data), else use the usual default
det_vol="$(awk '/^system:/{s=1;next} /^[^ #]/{s=0} s && /^[[:space:]]+data:/{print $2; exit}' \
  "$WINGS_CONFIG_DIR/config.yml" 2>/dev/null | tr -d "'\"" || true)"
ask WINGS_VOLUMES_DIR "Wings server volumes directory" "${det_vol:-/var/lib/pterodactyl/volumes}"
ask EXTRA_PATHS "Extra VPS paths to back up (comma separated, optional)" "/etc/nginx"
ask MIGRATE_PATHS "Folders copied by /migrate (comma separated; Enter = built-in defaults: /home,/root,/opt,/srv,/var/www,/etc/pterodactyl,/var/lib/pterodactyl,/etc/nginx,/etc/letsencrypt)" ""

# try to pre-fill DB details from the panel's own .env
PANEL_ENV="$PANEL_DIR/.env"
d_host="$(env_get "$PANEL_ENV" DB_HOST)"; d_host="${d_host:-127.0.0.1}"
d_name="$(env_get "$PANEL_ENV" DB_DATABASE)"; d_name="${d_name:-panel}"
d_user="$(env_get "$PANEL_ENV" DB_USERNAME)"; d_user="${d_user:-pterodactyl}"
d_pass="$(env_get "$PANEL_ENV" DB_PASSWORD)"
if [ -f "$PANEL_ENV" ]; then echo; echo "(Detected database settings from $PANEL_ENV)"; fi

echo
echo "Panel database is OPTIONAL. Server backups do NOT need it (names come from Wings)."
echo "Leave the password empty to skip the database completely."
ask DB_HOST "Database host" "$d_host"
ask DB_NAME "Database name" "$d_name"
ask DB_USER "Database user" "$d_user"
ask DB_PASS "Database password (optional)" "$d_pass" 1
echo
echo "Backup style:  servers = one zip PER SERVER (recommended) | single = ONE zip with everything | per_server = old .tar.gz parts"
ask BACKUP_MODE "Backup mode (servers / single / per_server)" "servers"
ask BACKUP_LEVEL "Compression (0 = none/fastest, 1 = fast, 6 = balanced, 9 = smallest)" "1"
ask BACKUP_EXCLUDE "Leave these out of the zip (comma separated patterns, e.g. *.log,cache; optional)" ""
ask BACKUP_TMP_DIR "Temp folder where the zip is built (needs free space for your whole backup; Enter = system /tmp)" ""
ask BACKUP_PARALLEL "per_server mode only: archives compressed at the same time (1-16)" "4"
ask UPLOAD_PARALLEL "per_server mode only: upload connections at the same time (1-32)" "8"
ask BACKUP_PART_MB "per_server mode only: size of each upload part in MB (32-4096)" "256"
echo
echo "Safety: the backup may use at most CPU_LIMIT % of the VPS CPU, and it PAUSES by itself when the VPS is"
echo "overloaded (CPU above 90% or free RAM under 8%) and continues when it is calm again."
ask CPU_LIMIT "Max CPU the backup may use, in percent (5-100, 100 = no limit)" "20"
ask GUARD_CPU_MAX "Pause the backup when the whole VPS CPU is above this percent" "90"
ask GUARD_RAM_MIN "Pause the backup when free RAM is below this percent" "8"
echo
echo "Website: opens at http://<your-vps-ip>:PORT and is named after your bot."
ask WEB_PORT "Website port" "3000"

# ---------- write .env ----------
umask 077
{
  echo "DISCORD_TOKEN=$(quote "$DISCORD_TOKEN")"
  echo "OWNER_IDS=$(quote "$OWNER_IDS")"
  echo "GOFILE_TOKEN=$(quote "$GOFILE_TOKEN")"
  echo "GUILD_ID=$(quote "$GUILD_ID")"
  echo "PANEL_DIR=$(quote "$PANEL_DIR")"
  echo "WINGS_CONFIG_DIR=$(quote "$WINGS_CONFIG_DIR")"
  echo "WINGS_VOLUMES_DIR=$(quote "$WINGS_VOLUMES_DIR")"
  echo "EXTRA_PATHS=$(quote "$EXTRA_PATHS")"
  echo "MIGRATE_PATHS=$(quote "$MIGRATE_PATHS")"
  echo "DB_HOST=$(quote "$DB_HOST")"
  echo "DB_NAME=$(quote "$DB_NAME")"
  echo "DB_USER=$(quote "$DB_USER")"
  echo "DB_PASS=$(quote "$DB_PASS")"
  echo "BACKUP_TMP_DIR=$(quote "$BACKUP_TMP_DIR")"
  echo "BACKUP_PARALLEL=$(quote "$BACKUP_PARALLEL")"
  echo "UPLOAD_PARALLEL=$(quote "$UPLOAD_PARALLEL")"
  echo "BACKUP_PART_MB=$(quote "$BACKUP_PART_MB")"
  echo "BACKUP_MODE=$(quote "$BACKUP_MODE")"
  echo "BACKUP_LEVEL=$(quote "$BACKUP_LEVEL")"
  echo "BACKUP_EXCLUDE=$(quote "$BACKUP_EXCLUDE")"
  echo "BACKUP_CHECKSUM='true'"
  echo "CPU_LIMIT=$(quote "$CPU_LIMIT")"
  echo "GUARD_ENABLED='true'"
  echo "GUARD_CPU_MAX=$(quote "$GUARD_CPU_MAX")"
  echo "GUARD_RAM_MIN=$(quote "$GUARD_RAM_MIN")"
  echo "WEB_ENABLED='true'"
  echo "WEB_HOST='0.0.0.0'"
  echo "WEB_PORT=$(quote "$WEB_PORT")"
} > .env
chmod 600 .env
echo
echo ">> .env saved (permissions 600)."

# ---------- python environment ----------
echo ">> Setting up Python virtual environment..."
python3 -m venv venv
./venv/bin/pip install --upgrade pip >/dev/null
./venv/bin/pip install -r requirements.txt

# ---------- website admin login (asked here, in the terminal) ----------
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
  ufw allow "${WEB_PORT:-3000}/tcp" >/dev/null 2>&1 && echo ">> Opened port ${WEB_PORT:-3000} in ufw."
fi
echo
echo ">> Website admin account"
if ! ./venv/bin/python webpanel.py list 2>/dev/null | grep -qE "owner|admin"; then
  until ./venv/bin/python webpanel.py create-admin; do echo "Let's try again."; done
else
  echo "   (an admin already exists - use menu option 13 to add or reset one)"
fi

# ---------- run in background ----------
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then
  echo ">> Creating systemd service ($SERVICE)..."
  cat > "/etc/systemd/system/$SERVICE.service" <<EOF
[Unit]
Description=VPS Backup Discord Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$APP_DIR
ExecStart=$APP_DIR/venv/bin/python $APP_DIR/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable "$SERVICE"
  systemctl restart "$SERVICE"
  sleep 2
  echo
  echo "=== Done! The bot is running in the background (auto-starts on reboot). ==="
  echo "  Status : systemctl status $SERVICE"
  echo "  Logs   : journalctl -u $SERVICE -f"
  echo "  Restart: systemctl restart $SERVICE"
  echo "  Stop   : systemctl disable --now $SERVICE"
else
  echo ">> systemd not available, starting with nohup..."
  nohup ./venv/bin/python bot.py > bot.log 2>&1 &
  echo $! > bot.pid
  echo
  echo "=== Done! The bot is running in the background (PID $(cat bot.pid)). ==="
  echo "  Logs: tail -f $APP_DIR/bot.log"
  echo "  Stop: kill \$(cat $APP_DIR/bot.pid)"
fi

echo
echo "Website:  http://$(curl -fsS --max-time 4 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}'):${WEB_PORT:-3000}   (open this port in your cloud firewall too)"
echo "Now open Discord and run  /backup  (the bot must share a server with you so it can DM you)."
