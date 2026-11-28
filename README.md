# VPS Backup Bot

Discord bot that backs up your **Pterodactyl panel** (files + database), **Wings config**, extra VPS paths and **every server on the panel**, uploads everything to **Gofile** in one password-protected folder, and DMs you the link + password.

## Install (one command)

On your VPS, as root:

```bash
git clone https://github.com/YOUR_USERNAME/vps-backup-bot /opt/vps-backup-bot && sudo bash /opt/vps-backup-bot/install.sh
```

The installer asks for everything it needs (bot token, your Discord ID, Gofile token, paths, DB details), writes `.env`, installs dependencies in a virtualenv and starts the bot as a background service (`systemd`, auto-restart, starts on reboot).

DB details are auto-detected from the panel's own `.env` when possible.

## Usage

In Discord: `/backup` — panel + all servers.
`/backup servers:False` — panel only.

Only the Discord IDs in `OWNER_IDS` can use it.

## Manage

```bash
systemctl status vps-backup-bot
journalctl -u vps-backup-bot -f
systemctl restart vps-backup-bot
```

Change settings: edit `/opt/vps-backup-bot/.env`, then `systemctl restart vps-backup-bot`.

## Notes

- Servers whose data lives on another Wings node are skipped ("not on this node"); run the bot on that node too.
- Backups contain secrets (panel `.env`, Wings token). Keep the Gofile link/password and the bot token private.
- Running servers are archived live; stop them first for fully consistent game saves.
