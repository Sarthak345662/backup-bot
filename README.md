# VPS Backup Bot

Discord bot that backs up your **Pterodactyl panel** (files + database), **Wings config**, extra VPS paths and **every server on the panel** to **Gofile** (one password-protected folder), shows a **live progress bar** (in the channel and in your DMs), runs **scheduled backups**, and can **copy a whole VPS to 1-2 other VPSes**.

The Gofile link and password are only ever sent by **DM**. The channel only sees a masked progress bar.

## Install (one command, opens a menu)

On your VPS, as root:

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/Sarthak345662/backup-bot/main/menu.sh)
```

Choose **1) Install the bot**. After install you can reopen the menu any time with `backup-bot`.
To update later: menu → **10) Update from GitHub**.

## Commands

| Command | Who | What |
|---|---|---|
| `/backup` | admins | Panel + Wings + every server, live progress bar |
| `/backup servers:False` | admins | Panel only |
| `/schedule set hours:2` | admins | Automatic backup every N hours (0.5 - 168) |
| `/schedule off` / `/schedule status` | admins | Turn off / show the schedule |
| `/status` | admins | Uptime, disk, schedule, last backup |
| `/admin add` / `/admin remove` / `/admin list` | owners (list: admins) | Manage admins |
| `/migrate start` | owners | Copy this VPS's data to 1-2 other VPSes |
| `/migrate status` / `/migrate cancel` | owners | Progress / close the session |
| `/help` | everyone | Command overview |

**Owners** are the IDs in `OWNER_IDS` (`.env`). **Admins** are added with `/admin add` and are stored in `data/state.json`.

### Instant commands (guild ID)

Global slash commands can take up to ~1 hour to appear. Set your server's **Guild ID** (installer question, or menu option 9) and they appear instantly.

### Auto backups

`/schedule set hours:3` runs a backup every 3 hours. The schedule survives restarts. Progress is posted in the channel where you set it; the link + password go to your DMs (if your DMs are closed, owners are tried; if nobody can be reached the run is skipped). Each run creates a new Gofile folder. Guest uploads expire after a while without downloads, so set `GOFILE_TOKEN` (account token) if you want them kept.

## VPS → VPS migration (`/migrate start`)

How it works - no SSH access or passwords needed:

1. The bot (on the **source** VPS) starts a small token-protected server and a temporary Cloudflare tunnel.
2. It DMs you **one command per destination** (up to 2).
3. Open each destination's terminal (e.g. its **sshx link** in your browser), paste the command as **root**, press Enter. The data streams straight from the source and is unpacked - nothing is stored in between.
4. The channel shows a progress bar for each destination. When done, the server and tunnel shut down.

Notes:

- The bot **cannot type into an sshx link** (it is a browser terminal protected by a key in the URL) - that's why you paste the command yourself. Never post an sshx link in a Discord command or channel: it gives a root shell.
- Default folders: `/home /root /opt /srv /var/www /etc/pterodactyl /var/lib/pterodactyl /etc/nginx /etc/letsencrypt` plus a fresh database dump (`/var/tmp/vps-migration/database.sql`) and the list of installed packages. Change them with `MIGRATE_PATHS` in `.env` or `/migrate start paths:/a,/b`.
- It does **not** clone the operating system itself (kernel, `/etc` as a whole, installed packages, running processes). Install the same software on the destination first (the package list helps), then import the database dump with `mysql < /var/tmp/vps-migration/database.sql`.
- Files with the same path on the destination are overwritten.
- Both VPSes need internet access. The source downloads `cloudflared` on first use.
- Anyone who gets a command can download the source's data while the session is open - keep the DM private. A command stops working once its restore is confirmed, and the session closes after the time limit (default 3 h).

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
