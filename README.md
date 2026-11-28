# VPS Backup Bot

Discord bot that backs up your **Pterodactyl panel** (files + database), **Wings config**, extra VPS paths and **every server on the panel**, uploads everything to **Gofile** in one password-protected folder, and DMs you the link + password.

## Install (one command, opens a menu)

On your VPS, as root:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Sarthak345662/backup-bot/main/menu.sh)
```

Choose **1) Install the bot**. After install you can reopen the menu any time with `backup-bot`.

Direct install without the menu:

```bash
git clone https://github.com/Sarthak345662/backup-bot /opt/vps-backup-bot && sudo bash /opt/vps-backup-bot/install.sh
```

The installer asks for everything it needs (bot token, your Discord ID, Gofile token, paths, DB details), writes `.env`, installs dependencies in a virtualenv and starts the bot as a background service (`systemd`, auto-restart, starts on reboot).

DB details are auto-detected from the panel's own `.env` when possible.

## Usage

In Discord: `/backup` — panel + all servers.
`/backup servers:False` — panel only.
`/help` — shows what the bot can do.

### Instant commands (guild ID)

Global slash commands can take up to ~1 hour to appear. Set your server's **Guild ID** (installer question, or menu option 9) and they appear instantly. Get it with Discord Developer Mode → right-click your server → Copy Server ID.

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
