#!/usr/bin/env bash
# Menu for the VPS Backup Bot (install / manage / update / uninstall).
REPO_URL="${REPO_URL:-https://github.com/Sarthak345662/backup-bot}"
APP_DIR="${APP_DIR:-/opt/vps-backup-bot}"
SERVICE="vps-backup-bot"

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run as root:  sudo bash menu.sh"
  exit 1
fi

pause() { echo; read -rp "Press Enter to go back to the menu..." _; }

is_installed() { [ -f "$APP_DIR/bot.py" ] && [ -f "$APP_DIR/.env" ]; }

need_installed() {
  if ! is_installed; then
    echo "Bot is not installed yet. Choose option 1 first."
    return 1
  fi
}

# Make the install folder identical to GitHub. Local edits to tracked files (for example an old
# hand-edited install.sh/menu.sh) are saved with `git stash` first, so "git pull" can never fail on them.
# .env, data/ and venv/ are not tracked, so they are never touched.
sync_repo() {
  [ -d "$APP_DIR/.git" ] || return 1
  # chmod +x on the scripts makes git think they were edited -> that is what blocked "git pull" before
  git -C "$APP_DIR" config core.fileMode false
  git -C "$APP_DIR" fetch --quiet origin || { echo "   (cannot reach GitHub)"; return 1; }
  local target=""
  if git -C "$APP_DIR" rev-parse --verify -q '@{u}' >/dev/null 2>&1; then
    target='@{u}'
  else
    for b in origin/main origin/master; do
      if git -C "$APP_DIR" rev-parse --verify -q "$b" >/dev/null 2>&1; then target="$b"; break; fi
    done
  fi
  [ -n "$target" ] || { echo "   (no GitHub branch found)"; return 1; }
  if [ -n "$(git -C "$APP_DIR" status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    git -C "$APP_DIR" stash push -q -m "auto-saved before update $(date +%F-%H%M)" >/dev/null 2>&1 \
      && echo "   (your local edits were saved with 'git stash')"
  fi
  git -C "$APP_DIR" reset -q --hard "$target" || { echo "   (could not update the files)"; return 1; }
}

install_bot() {
  if [ ! -f "$APP_DIR/install.sh" ]; then
    if ! command -v git >/dev/null 2>&1; then
      echo ">> Installing git..."
      apt-get update -y --allow-releaseinfo-change >/dev/null 2>&1 || true
      DEBIAN_FRONTEND=noninteractive apt-get install -y git || { echo "Could not install git."; return 1; }
    fi
    echo ">> Downloading bot from $REPO_URL ..."
    rm -rf "$APP_DIR"
    git clone "$REPO_URL" "$APP_DIR" || { echo "Clone failed. Check the repo URL / access."; return 1; }
  elif [ -d "$APP_DIR/.git" ]; then
    echo ">> Getting the latest files from GitHub..."
    sync_repo || echo "   (could not update from GitHub - using the files already here)"
  fi
  if [ ! -f "$APP_DIR/install.sh" ]; then
    echo "install.sh not found in $APP_DIR. Make sure all files are uploaded to the repo."
    return 1
  fi
  if ! bash "$APP_DIR/install.sh"; then
    echo
    echo "!! The installer stopped because of an error (see above). Nothing was installed."
    echo "   Fix the problem and choose option 1 again."
    return 1
  fi
  if [ -f "$APP_DIR/menu.sh" ]; then
    chmod +x "$APP_DIR/menu.sh"
    ln -sf "$APP_DIR/menu.sh" /usr/local/bin/backup-bot
    echo
    echo "Tip: next time just type  backup-bot  to open this menu."
  fi
}

show_status() { need_installed || return; systemctl status "$SERVICE" --no-pager; }

show_logs() {
  need_installed || return
  journalctl -u "$SERVICE" -n 50 --no-pager
}

live_logs() {
  need_installed || return
  echo "Live logs (press Ctrl+C to return to the menu)..."
  ( trap 'exit 0' INT; journalctl -u "$SERVICE" -f )
}

restart_bot() { need_installed || return; systemctl restart "$SERVICE" && echo "Restarted."; }

stop_bot() { need_installed || return; systemctl stop "$SERVICE" && echo "Stopped."; }

start_bot() { need_installed || return; systemctl start "$SERVICE" && echo "Started."; }

reconfigure() {
  need_installed || return
  echo "This will ask all questions again and rewrite .env."
  bash "$APP_DIR/install.sh" || echo "!! The installer stopped because of an error (see above)."
}

set_guild() {
  need_installed || return
  current="$(grep -E '^GUILD_ID=' "$APP_DIR/.env" | head -n1 | cut -d= -f2- | tr -d "'\"")"
  echo "Setting your server (guild) ID makes slash commands (/backup, /help) appear INSTANTLY."
  echo "Get it: Discord > Settings > Advanced > Developer Mode ON, then right-click your server > Copy Server ID."
  echo "Current value: ${current:-not set}"
  read -rp "New guild ID (leave empty to disable): " gid
  if [ -n "$gid" ] && ! [[ "$gid" =~ ^[0-9]+$ ]]; then
    echo "Guild ID must be numbers only."
    return
  fi
  if grep -q '^GUILD_ID=' "$APP_DIR/.env"; then
    sed -i "s|^GUILD_ID=.*|GUILD_ID='$gid'|" "$APP_DIR/.env"
  else
    echo "GUILD_ID='$gid'" >> "$APP_DIR/.env"
  fi
  systemctl restart "$SERVICE" && echo "Saved and bot restarted. Commands will sync in a few seconds."
}

set_mode() {
  need_installed || return
  current="$(grep -E '^BACKUP_MODE=' "$APP_DIR/.env" | head -n1 | cut -d= -f2- | tr -d "'\"")"
  echo "servers    = one zip PER SERVER, no parts (recommended)"
  echo "single     = ONE zip with every server together"
  echo "per_server = one .tar.gz per server, split into parts (old way)"
  echo "Current value: ${current:-servers}"
  read -rp "New mode (servers / single / per_server): " m
  case "$m" in servers|single|per_server) ;; *) echo "Please type servers, single or per_server."; return ;; esac
  if grep -q '^BACKUP_MODE=' "$APP_DIR/.env"; then
    sed -i "s|^BACKUP_MODE=.*|BACKUP_MODE='$m'|" "$APP_DIR/.env"
  else
    echo "BACKUP_MODE='$m'" >> "$APP_DIR/.env"
  fi
  systemctl restart "$SERVICE" && echo "Saved and bot restarted."
}

web_admin() {
  need_installed || return
  cd "$APP_DIR" || return
  echo "Website admins:"; ./venv/bin/python webpanel.py list
  echo
  echo "  1) Create a new admin    2) Reset a password    3) Delete an admin"
  read -rp "Choose: " w
  case "$w" in
    1) ./venv/bin/python webpanel.py create-admin ;;
    2) read -rp "Username: " u; ./venv/bin/python webpanel.py reset-password "$u" ;;
    3) read -rp "Username: " u; ./venv/bin/python webpanel.py delete "$u" ;;
    *) echo "Cancelled." ;;
  esac
}

set_cpu() {
  need_installed || return
  current="$(grep -E '^CPU_LIMIT=' "$APP_DIR/.env" | head -n1 | cut -d= -f2- | tr -d "'\"")"
  echo "The backup may use at most this % of the VPS CPU (it also pauses by itself when the VPS is overloaded)."
  echo "Current value: ${current:-20}"
  read -rp "New CPU limit 5-100: " c
  if ! [[ "$c" =~ ^[0-9]+$ ]] || [ "$c" -lt 5 ] || [ "$c" -gt 100 ]; then echo "Please type a number from 5 to 100."; return; fi
  if grep -q '^CPU_LIMIT=' "$APP_DIR/.env"; then sed -i "s|^CPU_LIMIT=.*|CPU_LIMIT='$c'|" "$APP_DIR/.env"; else echo "CPU_LIMIT='$c'" >> "$APP_DIR/.env"; fi
  systemctl restart "$SERVICE" && echo "Saved and bot restarted."
}

web_url() {
  need_installed || return
  port="$(grep -E '^WEB_PORT=' "$APP_DIR/.env" | head -n1 | cut -d= -f2- | tr -d "'\"")"; port="${port:-3000}"
  ip="$(curl -fsS --max-time 4 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
  echo "Website: http://$ip:$port"
  echo "(open port $port in your VPS / cloud firewall if it does not load)"
}

update_bot() {
  need_installed || return
  if [ ! -d "$APP_DIR/.git" ]; then
    echo "Not a git install, cannot update automatically."
    return
  fi
  echo ">> Getting the latest files from GitHub..."
  sync_repo || { echo "Update failed (see above)."; return; }
  cd "$APP_DIR" || return
  chmod +x menu.sh install.sh 2>/dev/null
  echo ">> Updating Python packages..."
  ./venv/bin/pip install -q -r requirements.txt
  if ! command -v pigz >/dev/null 2>&1; then   # optional: multi-core compression = faster backups
    DEBIAN_FRONTEND=noninteractive apt-get install -y pigz >/dev/null 2>&1 && echo ">> Installed pigz (faster backups)."
  fi
  systemctl restart "$SERVICE" && echo "Updated and restarted. Close this menu and open it again with:  backup-bot"
}

uninstall_bot() {
  read -rp "Really uninstall the bot and delete $APP_DIR (including .env)? [y/N]: " a
  case "$a" in
    y|Y)
      systemctl disable --now "$SERVICE" 2>/dev/null
      rm -f "/etc/systemd/system/$SERVICE.service"
      systemctl daemon-reload 2>/dev/null
      rm -f /usr/local/bin/backup-bot
      cd / && rm -rf "$APP_DIR"
      echo "Uninstalled."
      ;;
    *) echo "Cancelled." ;;
  esac
}

while true; do
  clear 2>/dev/null
  if is_installed; then
    if systemctl is-active --quiet "$SERVICE" 2>/dev/null; then state="installed, RUNNING"; else state="installed, STOPPED"; fi
  else
    state="not installed"
  fi
  echo "=========================================="
  echo "        VPS Backup Bot  ($state)"
  echo "=========================================="
  echo "  1) Install the bot"
  echo "  2) Status"
  echo "  3) Show last 50 log lines"
  echo "  4) Live logs"
  echo "  5) Start"
  echo "  6) Stop"
  echo "  7) Restart"
  echo "  8) Reconfigure (change token, paths, DB...)"
  echo "  9) Set server (guild) ID - instant commands"
  echo " 10) Update from GitHub"
  echo " 11) Uninstall"
  echo " 12) Backup mode (zip per server / one zip / parts)"
  echo " 13) Website admin (create / reset password)"
  echo " 14) Show website address"
  echo " 15) CPU limit for backups"
  echo "  0) Exit"
  echo "=========================================="
  read -rp "Choose an option: " choice
  echo
  case "$choice" in
    1) install_bot; pause ;;
    2) show_status; pause ;;
    3) show_logs; pause ;;
    4) live_logs; pause ;;
    5) start_bot; pause ;;
    6) stop_bot; pause ;;
    7) restart_bot; pause ;;
    8) reconfigure; pause ;;
    9) set_guild; pause ;;
    10) update_bot; pause ;;
    11) uninstall_bot; pause ;;
    12) set_mode; pause ;;
    13) web_admin; pause ;;
    14) web_url; pause ;;
    15) set_cpu; pause ;;
    0) exit 0 ;;
    *) echo "Invalid option."; sleep 1 ;;
  esac
done
