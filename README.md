# VPS Backup Bot

Discord bot that backs up **every server on your Wings node + the panel + the Wings config into ONE zip file** and uploads it to a password-protected **Gofile** folder. No panel database needed.

## CPU limit + overload protection (new)

- The backup uses **at most `CPU_LIMIT` % (default 20)** of the whole VPS CPU, on average: zip threads and `tar`/`pigz`/`gzip`/`mysqldump` are paused in tiny slices whenever they go over, and run at low CPU + disk priority.
- The VPS is watched every second. If CPU stays above `GUARD_CPU_MAX` (90 %) or free RAM is under `GUARD_RAM_MIN` (8 %), the backup is **paused** (nothing is lost). It **continues by itself** after the VPS was calm for `GUARD_RESUME_SECONDS` (20 s). After `GUARD_MAX_PAUSE_MIN` (120) minutes of overload it stops.
- You see it live in Discord and on the website ("Paused: the VPS is overloaded..."). Change the limit in the menu (option 15) or `.env`. `GUARD_LOAD_MAX` (load per core) is optional and off by default. On some container VPSes CPU/load numbers show the host - tune the values if it pauses too often.
- Uploading to Gofile is network, not CPU, so it is not paused.

## Website (new)

The bot also runs a website on **http://<vps-ip>:3000** (port: `WEB_PORT`). Its name, logo and tagline come from the Discord bot.

- Login: the admin is created in the terminal (installer, first `python bot.py`, or `./venv/bin/python webpanel.py create-admin`; menu option 13).
- Start / stop a backup with a live animated ring, see every backup with **Gofile link + password**, list servers and back up one server.
- **Appearance** page: colour presets or your own 3 colours, dark/light, animated background (aurora, particles, starfield, waves, gradient), background image (upload or URL), blur, darkness, card opacity, corner radius, font, tagline.
- Backups started from the site are also DMed to the owner(s). Links and passwords are stored in `data/web.json` (mode 600).
- `.env`: `WEB_ENABLED=true|false`, `WEB_HOST` (0.0.0.0, or 127.0.0.1 behind nginx), `WEB_PORT`. Open the port in your firewall (`ufw allow 3000/tcp`).
- The site is plain HTTP. For internet use put it behind nginx + HTTPS or restrict the port to your IP.

## What's new (v2)

- **One complete zip per server, no parts (default, `BACKUP_MODE=servers`).** Every server becomes its own `<server>-<id>-<time>.zip` (+ `panel-<host>-<time>.zip`), all in the same Gofile folder, each zip built → checked → uploaded → deleted before the next one, so the disk only holds ONE server's zip at a time. `mode:ONE zip with everything` (`BACKUP_MODE=single`) puts all servers together in a single `<host>-backup-<time>.zip`; it contains everything: `servers/<name>-<id>/`, `panel/`, `wings-config/`, `extra/`, `database/`, an index (`00-BACKUP-INDEX.txt`) and restore notes (`_info/`). Permissions, empty folders and symlinks are kept. Files bigger than 4 GB work (zip64).
- **Safe & checked:** the finished zip is self-checked and gets a **SHA-256** (`.sha256` file next to it in the Gofile folder).
- **Animated progress:** step bar `Scan ▸ Zip ▸ Verify ▸ Upload ▸ Lock`, moving bar + equalizer, speed, ETA, files counter, rotating tips, and a red **🛑 Stop** button (also `/cancel`).
- **New options:** `/backup only:<server>` (autocomplete), `level:` (no compression … maximum), `mode:` (One ZIP / old per-server .tar.gz).
- **New commands:** `/history` (last 10 backups), `/cancel`.
- **`BACKUP_EXCLUDE`** (`*.log,cache,node_modules`) leaves junk out of the zip.
- **Fix:** error `403 Forbidden (50001) Missing Access` while syncing commands no longer crashes the bot - it logs what to check and falls back to global commands.

### Restore from the zip

```bash
unzip backup.zip -d /tmp/restore                     # everything
# ONE server (exact commands are in _info/<server>.txt inside the zip):
cp -a /tmp/restore/backup-*/servers/<name>-<id>/. /var/lib/pterodactyl/volumes/<uuid>/
chown -R pterodactyl:pterodactyl /var/lib/pterodactyl/volumes/<uuid>
```

### Single-zip notes

- The zip is **built on the VPS disk first** (`BACKUP_TMP_DIR`, default `/tmp`) and uploaded afterwards, so you need free space roughly equal to the *compressed* size. The bot checks this and stops with a clear message instead of filling the disk. It is deleted right after the upload.
- One zip = one upload connection. If you prefer maximum upload speed for huge nodes, use `mode:One .tar.gz per server` (the old parallel, split-in-parts mode below).
- Speed tips: `BACKUP_LEVEL=0` (no compression) is the fastest; `6` gives smaller files. Already-compressed files (`.jar .zip .png .mp4 ...`) are stored as-is automatically.

New `.env` keys: `BACKUP_MODE` (`servers`|`single`|`per_server`), `BACKUP_LEVEL` (0-9), `BACKUP_CHECKSUM` (`true`|`false`), `BACKUP_EXCLUDE`.

---

## Old per-server mode (`BACKUP_MODE=per_server`)

Backs up **every server running on your Wings node - one separate archive per server, named after the server** - to **Gofile** (one password-protected folder). It does **not need the panel database**. Optionally it also backs up the **Pterodactyl panel** files, the **Wings config** and extra VPS paths. It shows a **live progress bar** (in the channel and in your DMs), runs **scheduled backups**, and can **copy a whole VPS to 1-2 other VPSes**.

## How the Wings server backup works

1. The bot lists the server folders in the Wings volumes folder (read from `WINGS_VOLUMES_DIR`, or from `system.data` in Wings' `config.yml`).
2. Server **names** come from Wings' own local API (the node token in `config.yml`). If the API is not reachable, the panel database is used when configured; if neither works the server is named `unnamed-<uuid>`.
3. Each server is compressed on its own (`server-<name>-<uuid8>-<time>.tar.gz`, split into `.partNNN` files when large) and uploaded into the Gofile folder.
4. A file `00-BACKUP-INDEX.txt` in the same folder lists *server name -> UUID -> archive file -> size -> status*. Every archive also contains a `BACKUP-INFO.txt` with the server name, UUID and restore command.

Running servers are archived live (files that change during the backup are handled safely).

## Speed

How a backup is made fast:

- **Compress and upload overlap.** Every archive is streamed through `tar` + `pigz` and cut into parts (`BACKUP_PART_MB`, default 256 MB). Each part starts uploading the moment it is complete, while the rest is still being compressed - nothing waits for a whole archive to finish.
- **Many upload connections.** Parts go out over `UPLOAD_PARALLEL` connections at once (default 8). One TCP connection rarely reaches 100 MB/s; several together can fill the line, and even a single huge server uses all of them.
- **Biggest servers first**, so nothing large is left running alone at the end.
- **Little disk space needed**: a part file is deleted right after it is uploaded (at most `UPLOAD_PARALLEL + BACKUP_PARALLEL` parts exist at once).
- Compression uses **pigz** (all CPU cores) when installed - the installer adds it - else `gzip -1`.
- Tunable in `.env`: `BACKUP_PARALLEL` (archives compressed at once), `UPLOAD_PARALLEL`, `BACKUP_PART_MB`, `BACKUP_LEVEL` (1 = fastest), `BACKUP_TMP_DIR` (use a fast disk).

**What limits the real speed.** The bot can only go as fast as the slowest part of the chain: the VPS network port (100 MB/s needs a 1 Gbit/s port or better), Gofile's own limits (a `GOFILE_TOKEN` account is usually faster and more stable than guest uploads), the disk read speed and the CPU. As a rule of thumb, 100 MB/s for 5 minutes is about 30 GB of *compressed* data. Run `python3 speedtest.py` on the VPS to measure what your line really delivers and to find the best `UPLOAD_PARALLEL`.

**Restoring a split archive.** Big archives are uploaded as `<name>.tar.gz.part001`, `.part002`, ... Download all parts of one server, then:

```bash
mkdir -p /var/lib/pterodactyl/volumes/<uuid>
cat <name>.tar.gz.part* | tar -xzp --strip-components=1 -C /var/lib/pterodactyl/volumes/<uuid>
```

A server that fits in one part is a plain `<name>.tar.gz`.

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
| `/backup` | admins | Everything in ONE zip (all servers + panel), live progress + 🛑 Stop. Options: `only`, `level`, `mode` |
| `/backup panel:False` | admins | Servers only - no panel or database needed |
| `/backup servers:False` | admins | Panel only |
| `/servers` | admins | Show the servers found on this node (name, state, UUID) |
| `/schedule set hours:2` | admins | Automatic backup every N hours (0.5 - 168); also takes `servers` / `panel` |
| `/schedule off` / `/schedule status` | admins | Turn off / show the schedule |
| `/status` | admins | Uptime, disk, schedule, last backup |
| `/history` | admins | Last 10 backups (when, size, who) |
| `/cancel` | admins | Stop the running backup |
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
