# VPS Backup Bot

Discord bot that backs up **every server running on your Wings node - one separate archive per server, named after the server** - to **Gofile** (one password-protected folder). It does **not need the panel database**. Optionally it also backs up the **Pterodactyl panel** files, the **Wings config** and extra VPS paths. It shows a **live progress bar** (in the channel and in your DMs), runs **scheduled backups**, and can **copy a whole VPS to 1-2 other VPSes**.

## How the Wings server backup works

1. The bot lists the server folders in the Wings volumes folder (read from `WINGS_VOLUMES_DIR`, or from `system.data` in Wings' `config.yml`).
2. Server **names** come from Wings' own local API (the node token in `config.yml`). If the API is not reachable, the panel database is used when configured; if neither works the server is named `unnamed-<uuid>`.
3. Each server is compressed on its own (`server-<name>-<uuid8>-<time>.tar.gz`) and uploaded into the Gofile folder.
4. A file `00-BACKUP-INDEX.txt` in the same folder lists *server name -> UUID -> archive file -> size -> status*. Every archive also contains a `BACKUP-INFO.txt` with the server name, UUID and restore command.

Running servers are archived live (files that change during the backup are handled safely).

## Speed

- Several archives are compressed **and** uploaded at the same time (`BACKUP_PARALLEL`, default 3).
- Compression uses **pigz** (all CPU cores) when installed - the installer adds it - else `gzip -1`.
- `BACKUP_LEVEL` (1 = fastest, default) and `BACKUP_TMP_DIR` (folder with free space) can be changed in `.env`.

## Who gets the backup details

An **admin** can run `/backup` (owners add admins with `/admin add`). The link + password are sent by DM to the person who started it **and to every owner**. Live progress goes to the channel (names hidden) and to the starter's DM.

## Look & feel

Animated progress cards (spinner, moving light in the bar, speed, ETA, per-server mini bars) for backups and migrations, animated loading cards for `/status` and `/servers`, and an interactive `/help` with a topic menu. The bot always shows as **Do Not Disturb** (its text changes to e.g. `backup 42%` while working).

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
| `/backup` | admins | Every Wings server (one archive each) + panel, live progress bar |
| `/backup panel:False` | admins | Servers only - no panel or database needed |
| `/backup servers:False` | admins | Panel only |
| `/servers` | admins | Show the servers found on this node (name, state, UUID) |
| `/schedule set hours:2` | admins | Automatic backup every N hours (0.5 - 168); also takes `servers` / `panel` |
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

Useful `.env` keys: `WINGS_CONFIG_DIR`, `WINGS_VOLUMES_DIR` (empty = auto from Wings config), `BACKUP_TMP_DIR` (folder with enough free space for the biggest server), `GOFILE_TOKEN`. The database keys (`DB_PASS` ...) are **optional** - leave `DB_PASS` empty to skip the database.

## Troubleshooting

- **Installer stops at `apt-get update` with "changed its 'Label' value" (e.g. the ondrej PHP PPA):** run `apt-get update --allow-releaseinfo-change` once, then choose *Install* again. The installer now does this automatically and continues even if a third-party repository is broken.

## Notes

- Only servers that live on the node where the bot runs are backed up - run the bot on every Wings node.
- With a `GOFILE_TOKEN` each backup gets its own new folder in your account (the password is set on that folder, not on your whole root).
- Backups contain secrets (panel `.env`, Wings token). Keep the Gofile link/password and the bot token private.
- Running servers are archived live; stop them first for fully consistent game saves.
