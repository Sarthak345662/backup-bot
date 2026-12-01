import asyncio
import logging
import shutil
import time

import discord
from discord import app_commands

import config as C
import wings
from backup import Progress, bar, human, run_backup
from migrate import MigrationSession, parse_paths, DEFAULT_PATHS
from store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("backup-bot")

store = Store(C.DATA_DIR / "state.json", C.OWNER_IDS)
START_TIME = time.time()


class Bot(discord.Client):
    async def setup_hook(self):
        # runs ONCE (on_ready can fire again after every reconnect, which used to wipe the commands)
        if C.GUILD_ID:
            guild = discord.Object(id=C.GUILD_ID)
            tree.copy_global_to(guild=guild)
            await tree.sync(guild=guild)       # instant
            tree.clear_commands(guild=None)    # remove old slow global copies (no duplicates)
            await tree.sync()
            log.info("Commands synced instantly to guild %s", C.GUILD_ID)
        else:
            await tree.sync()                  # global: can take up to ~1 hour to appear
            log.info("Commands synced globally (set GUILD_ID for instant commands)")
        spawn(scheduler())


intents = discord.Intents.default()
client = Bot(intents=intents)
tree = app_commands.CommandTree(client)

_running = False                       # a backup is in progress
_migration: MigrationSession | None = None
_tasks: set = set()


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# ---------- permissions ----------
async def reply(interaction: discord.Interaction, text: str, **kw):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=kw.pop("ephemeral", True), **kw)
    else:
        await interaction.response.send_message(text, ephemeral=kw.pop("ephemeral", True), **kw)


async def require_admin(interaction: discord.Interaction) -> bool:
    if store.is_admin(interaction.user.id):
        return True
    await reply(interaction, "⛔ You are not allowed to use this command.")
    return False


async def require_owner(interaction: discord.Interaction) -> bool:
    if store.is_owner(interaction.user.id):
        return True
    await reply(interaction, "⛔ Only the bot owner can use this command.")
    return False


# ---------- embeds ----------
STATUS_EMOJI = {"pending": "⏳", "active": "🔄", "done": "✅", "failed": "❌", "skipped": "⚠️"}


def progress_embed(p: Progress, title: str = "📦 Backup in progress",
                   color: discord.Color | None = None, public: bool = False) -> discord.Embed:
    """public=True hides server names and error details (safe to post in a channel)."""
    pct = p.percent()
    stage = p.stage
    if public and ("server:" in stage):
        stage = stage.split("server:")[0] + "a server..."
    embed = discord.Embed(
        title=title,
        description=f"`[{bar(pct)}]` **{pct * 100:.0f}%**\n{stage}",
        color=color or discord.Color.blurple(),
    )

    def label(i: int, s: dict) -> str:
        return s["name"][:60] if (not public or i == 0) else f"Server {i}"

    done = [(i, s) for i, s in enumerate(p.steps) if s["status"] == "done"]
    problems = [(i, s) for i, s in enumerate(p.steps) if s["status"] in ("failed", "skipped")]
    active = [(i, s) for i, s in enumerate(p.steps) if s["status"] == "active"]
    pending = [(i, s) for i, s in enumerate(p.steps) if s["status"] == "pending"]

    lines = []
    if done:
        lines.append(f"✅ {len(done)} completed")
    for i, s in problems[:5]:
        note = "" if public else f" — {s.get('note', '')[:60]}"
        lines.append(f"{STATUS_EMOJI[s['status']]} {label(i, s)}{note}")
    if len(problems) > 5:
        lines.append(f"…and {len(problems) - 5} more skipped/failed")
    for i, s in active:
        lines.append(f"🔄 {label(i, s)}")
    for i, s in pending[:4]:
        lines.append(f"⏳ {label(i, s)}")
    if len(pending) > 4:
        lines.append(f"⏳ …and {len(pending) - 4} more waiting")

    finished = len(done) + len(problems)
    embed.add_field(name=f"Steps ({finished}/{len(p.steps)})",
                    value="\n".join(lines)[:1024] or "—", inline=False)
    elapsed = int(time.time() - p.started)
    embed.set_footer(text=f"Elapsed {elapsed // 60:02d}:{elapsed % 60:02d}  •  Uploaded {human(p.uploaded)}")
    return embed


def dest_line(s: MigrationSession, d, public: bool) -> str:
    if d.state == "waiting":
        return "⏳ Waiting for the command to be run on this VPS"
    if d.state == "downloading":
        if s.total:
            pr = min(d.raw / s.total, 0.99)
            return f"🔄 `[{bar(pr)}]` **{pr * 100:.0f}%**\n{human(d.raw)} / {human(s.total)}"
        return f"🔄 Transferring… {human(d.raw)}"
    if d.state == "sent":
        return "📦 Transfer finished — waiting for the VPS to confirm"
    if d.state == "done":
        return "✅ Restored successfully"
    err = "" if public else f": {d.error[:100]}"
    return f"❌ Failed{err} — run the command again to retry"


def migration_embed(s: MigrationSession, title: str = "🚚 VPS migration",
                    color: discord.Color | None = None, public: bool = False) -> discord.Embed:
    embed = discord.Embed(title=title, description=s.stage, color=color or discord.Color.orange())
    if s.total:
        embed.add_field(name="Data to copy", value=f"{human(s.total)} (before compression)", inline=False)
    for d in s.dests:
        embed.add_field(name=f"Destination {d.idx}", value=dest_line(s, d, public)[:1024], inline=False)
    elapsed = int(time.time() - s.started)
    foot = f"Elapsed {elapsed // 60:02d}:{elapsed % 60:02d}"
    if s.ready_at:
        left = max(0, int(s.ttl - (time.time() - s.ready_at)))
        foot += f"  •  Session closes in {left // 60} min"
    embed.set_footer(text=foot)
    return embed


# ---------- backup job ----------
async def start_backup_job(channel, recipient_ids: list[int], include_servers: bool,
                           title: str = "Backup", include_panel: bool = True) -> str:
    """Returns 'ok', 'busy' or 'nodm'. Progress goes to the channel (masked) and to a DM (full)."""
    global _running
    if _running:
        return "busy"
    _running = True
    try:
        prog = Progress()
        heading = f"📦 {title} in progress"

        dm_user = dm_msg = None
        for uid in recipient_ids:
            try:
                user = client.get_user(uid) or await client.fetch_user(uid)
                dm_msg = await user.send(embed=progress_embed(prog, heading))
                dm_user = user
                break
            except discord.HTTPException:
                continue
        if dm_user is None:
            _running = False
            return "nodm"

        ch_msg = None
        if channel is not None:
            try:
                ch_msg = await channel.send(embed=progress_embed(prog, heading, public=True))
            except discord.HTTPException:
                ch_msg = None

        spawn(_backup_job(prog, title, include_servers, include_panel, dm_user, dm_msg, ch_msg))
        return "ok"
    except BaseException:
        _running = False        # never leave the bot stuck on "backup running"
        raise


async def _backup_job(prog, title, include_servers, include_panel, dm_user, dm_msg, ch_msg):
    global _running

    async def updater():
        while not prog.done:
            for msg, pub in ((dm_msg, False), (ch_msg, True)):
                if msg is None:
                    continue
                try:
                    await msg.edit(embed=progress_embed(prog, f"📦 {title} in progress", public=pub))
                except discord.HTTPException:
                    pass
            await asyncio.sleep(3)

    upd = asyncio.create_task(updater())
    try:
        result = await asyncio.to_thread(run_backup, include_servers, prog, include_panel)
        prog.done = True
        await upd

        for msg, pub in ((dm_msg, False), (ch_msg, True)):
            if msg is not None:
                try:
                    await msg.edit(embed=progress_embed(prog, f"✅ {title} complete", discord.Color.green(),
                                                        public=pub))
                except discord.HTTPException:
                    pass

        steps = prog.steps
        ok = sum(1 for s in steps if s["status"] == "done")
        bad = [s for s in steps if s["status"] in ("failed", "skipped")]
        elapsed = int(time.time() - prog.started)
        embed = discord.Embed(title="🔐 Your backup is ready", color=discord.Color.green())
        embed.add_field(name="Link", value=result["link"] or "—", inline=False)
        embed.add_field(name="Password",
                        value=(f"||`{result['password']}`||" if result["password"]
                               else "⚠️ Could not be set — the folder is NOT password protected"),
                        inline=False)
        embed.add_field(name="Summary",
                        value=f"{ok}/{len(steps)} backed up • {human(prog.uploaded)} • "
                              f"{elapsed // 60}m {elapsed % 60}s",
                        inline=False)
        issues = [f"• {s['name'][:50]}: {s.get('note', '')[:70]}" for s in bad[:8]] + \
                 [f"• {n[:100]}" for n in result["notes"]]
        if issues:
            embed.add_field(name="⚠️ Warnings", value="\n".join(issues)[:1024], inline=False)
        embed.set_footer(text="Keep this link and password private — the backup contains secrets.")
        store.record_backup({"time": time.time(), "ok": True, "size": prog.uploaded,
                             "steps": len(steps), "title": title})
        try:
            await dm_user.send(embed=embed)
        except discord.HTTPException:
            log.exception("backup finished but the DM with the link could not be sent")
            if ch_msg is not None:
                try:
                    await ch_msg.channel.send("⚠️ Backup finished, but I couldn't DM the link. "
                                              "Enable DMs from server members and run `/backup` again.")
                except discord.HTTPException:
                    pass
    except Exception as e:
        log.exception("backup failed")
        prog.done = True
        await upd
        prog.stage = "Failed"
        for msg, pub in ((dm_msg, False), (ch_msg, True)):
            if msg is not None:
                try:
                    await msg.edit(embed=progress_embed(prog, f"❌ {title} failed", discord.Color.red(),
                                                        public=pub))
                except discord.HTTPException:
                    pass
        try:
            await dm_user.send(f"❌ {title} failed: `{str(e)[:1500]}`")
        except discord.HTTPException:
            pass
        store.record_backup({"time": time.time(), "ok": False, "error": str(e)[:200], "title": title})
    finally:
        _running = False


# ---------- scheduler (auto backups) ----------
async def scheduler():
    await client.wait_until_ready()
    while not client.is_closed():
        try:
            s = store.schedule()
            if s and time.time() >= s["next_run"] and not _running:
                store.bump_schedule()          # move first, so a crash can't cause a restart loop
                channel = None
                if s.get("channel_id"):
                    try:
                        channel = client.get_channel(s["channel_id"]) or await client.fetch_channel(s["channel_id"])
                    except discord.HTTPException:
                        channel = None
                recipients = [s["user_id"]] + [o for o in C.OWNER_IDS if o != s["user_id"]]
                status = await start_backup_job(channel, recipients, s["include_servers"], "Scheduled backup",
                                                s.get("include_panel", True))
                if status == "nodm" and channel is not None:
                    try:
                        await channel.send("❌ Scheduled backup skipped: I couldn't DM anyone to deliver the "
                                           "password. Enable DMs from server members.")
                    except discord.HTTPException:
                        pass
        except Exception:
            log.exception("scheduler error")
        await asyncio.sleep(30)


# ---------- /backup ----------
@tree.command(name="backup", description="Back up every Wings server (one archive each) to Gofile, DM the password")
@app_commands.describe(servers="Back up every server on this Wings node, one archive per server (default: yes)",
                       panel="Also back up the panel files + Wings config (+ database if configured) (default: yes)")
async def backup(interaction: discord.Interaction, servers: bool = True, panel: bool = True):
    if not await require_admin(interaction):
        return
    if not servers and not panel:
        await reply(interaction, "Choose at least one: `servers` or `panel`.")
        return
    await interaction.response.defer(ephemeral=True)
    status = await start_backup_job(interaction.channel, [interaction.user.id], servers, "Backup", panel)
    if status == "busy":
        await interaction.followup.send("⏳ A backup is already running. Please wait for it to finish.", ephemeral=True)
    elif status == "nodm":
        await interaction.followup.send(
            "❌ I can't DM you. Enable *Direct Messages* from server members in this server's privacy "
            "settings, then try again.", ephemeral=True)
    else:
        await interaction.followup.send("✅ Backup started! Live progress is in this channel and in your DMs.",
                                        ephemeral=True)


def scope_text(servers: bool, panel: bool) -> str:
    if servers and panel:
        return "all servers + panel"
    return "all servers" if servers else "panel only"


# ---------- /servers ----------
@tree.command(name="servers", description="List the servers found on this Wings node")
async def servers_command(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    await interaction.response.defer(ephemeral=True)
    found, notes = await asyncio.to_thread(wings.discover_servers)
    lines = [f"{i}. **{s['name'][:50]}** — `{s['state']}` — `{s['uuid'][:8]}`" for i, s in enumerate(found[:40], 1)]
    if len(found) > 40:
        lines.append(f"…and {len(found) - 40} more")
    embed = discord.Embed(title=f"🖥️ Servers on this node ({len(found)})",
                          description="\n".join(lines)[:4000] or "No servers found.",
                          color=discord.Color.blurple())
    if notes:
        embed.add_field(name="Notes", value="\n".join(f"• {n}" for n in notes)[:1024], inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


# ---------- /schedule ----------
schedule_group = app_commands.Group(name="schedule", description="Automatic backups")


@schedule_group.command(name="set", description="Run a backup automatically every N hours (e.g. 2 or 3)")
@app_commands.describe(hours="Interval in hours (0.5 - 168)", servers="Include every server (default: yes)",
                       panel="Include the panel + Wings config (default: yes)")
async def schedule_set(interaction: discord.Interaction, hours: app_commands.Range[float, 0.5, 168.0],
                       servers: bool = True, panel: bool = True):
    if not await require_admin(interaction):
        return
    if not servers and not panel:
        await reply(interaction, "Choose at least one: `servers` or `panel`.")
        return
    s = store.set_schedule(float(hours), interaction.channel_id or 0, interaction.user.id, servers, panel)
    await interaction.response.send_message(
        f"⏰ Automatic backups are **ON**: every **{hours:g} h** ({scope_text(servers, panel)}).\n"
        f"Next run: <t:{int(s['next_run'])}:R>. Progress appears in this channel; the link and password are "
        f"sent to {interaction.user.mention} by DM.")


@schedule_group.command(name="off", description="Turn automatic backups off")
async def schedule_off(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    if store.clear_schedule():
        await interaction.response.send_message("⏹️ Automatic backups are now **OFF**.")
    else:
        await reply(interaction, "Automatic backups were not enabled.")


@schedule_group.command(name="status", description="Show the current auto-backup schedule")
async def schedule_status(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    s = store.schedule()
    if not s:
        await reply(interaction, "Automatic backups are **OFF**. Use `/schedule set hours:2` to enable them.")
        return
    await reply(interaction,
                f"⏰ Every **{s['hours']:g} h** • {scope_text(s['include_servers'], s.get('include_panel', True))}\n"
                f"Next run: <t:{int(s['next_run'])}:R> • Channel: <#{s['channel_id']}> • "
                f"DM to: <@{s['user_id']}>")


tree.add_command(schedule_group)


# ---------- /admin ----------
admin_group = app_commands.Group(name="admin", description="Manage who can use the bot (owner only)")


@admin_group.command(name="add", description="Let a user run /backup, /schedule and /status")
@app_commands.describe(user="The user to promote")
async def admin_add(interaction: discord.Interaction, user: discord.User):
    if not await require_owner(interaction):
        return
    if user.bot:
        await reply(interaction, "Bots can't be admins.")
    elif store.add_admin(user.id):
        await reply(interaction, f"✅ {user.mention} is now an admin.")
    else:
        await reply(interaction, f"{user.mention} is already an owner/admin.")


@admin_group.command(name="remove", description="Remove a user's admin access")
@app_commands.describe(user="The user to demote")
async def admin_remove(interaction: discord.Interaction, user: discord.User):
    if not await require_owner(interaction):
        return
    if store.remove_admin(user.id):
        await reply(interaction, f"✅ {user.mention} is no longer an admin.")
    else:
        await reply(interaction, f"{user.mention} is not an admin (owners can only be changed in `.env`).")


@admin_group.command(name="list", description="Show owners and admins")
async def admin_list(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    owners = " ".join(f"<@{o}>" for o in sorted(C.OWNER_IDS)) or "—"
    admins = " ".join(f"<@{a}>" for a in store.admins()) or "—"
    await reply(interaction, f"👑 **Owners:** {owners}\n🛡️ **Admins:** {admins}",
                allowed_mentions=discord.AllowedMentions.none())


tree.add_command(admin_group)


# ---------- /status ----------
@tree.command(name="status", description="Show bot status, schedule and the last backup")
async def status_command(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    embed = discord.Embed(title="🖥️ Bot status", color=discord.Color.blurple())
    up = int(time.time() - START_TIME)
    embed.add_field(name="Uptime", value=f"{up // 3600}h {(up % 3600) // 60}m", inline=True)
    embed.add_field(name="Backup running", value="yes" if _running else "no", inline=True)
    embed.add_field(name="Migration running",
                    value="yes" if (_migration and not _migration.stopped) else "no", inline=True)
    try:
        du = shutil.disk_usage("/")
        embed.add_field(name="Disk (/)", value=f"{human(du.used)} used of {human(du.total)} "
                                               f"({human(du.free)} free)", inline=False)
    except OSError:
        pass
    s = store.schedule()
    embed.add_field(name="Auto backup",
                    value=(f"every {s['hours']:g} h, next <t:{int(s['next_run'])}:R>" if s else "off"),
                    inline=False)
    lb = store.data.get("last_backup")
    if lb:
        if lb.get("ok"):
            txt = f"✅ <t:{int(lb['time'])}:R> • {lb.get('title', 'Backup')} • {human(lb.get('size', 0))}"
        else:
            txt = f"❌ <t:{int(lb['time'])}:R> • {lb.get('error', 'failed')[:150]}"
    else:
        txt = "No backup yet"
    embed.add_field(name="Last backup", value=txt, inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ---------- /migrate ----------
migrate_group = app_commands.Group(name="migrate", description="Copy this VPS's data to other VPS(es) (owner only)")


@migrate_group.command(name="start", description="Copy this VPS's data to 1-2 other VPSes with a one-line command")
@app_commands.describe(destinations="How many destination VPSes (1 or 2)",
                       hours="How long the session stays open (1-12 h)",
                       paths="Folders to copy, comma separated (default: home, root, opt, panel, wings, nginx...)")
async def migrate_start(interaction: discord.Interaction, destinations: app_commands.Range[int, 1, 2] = 2,
                        hours: app_commands.Range[int, 1, 12] = 3, paths: str | None = None):
    global _migration
    if not await require_owner(interaction):
        return
    if _migration and not _migration.stopped:
        await reply(interaction, "⏳ A migration session is already open. Use `/migrate cancel` first.")
        return

    plist = parse_paths(paths) if paths else (C.MIGRATE_PATHS or DEFAULT_PATHS)
    if not plist:
        await reply(interaction, "No valid absolute folder paths were given (example: `/home,/root,/opt`).")
        return

    await interaction.response.defer(ephemeral=True)
    try:
        dm_msg = await interaction.user.send(embed=discord.Embed(
            title="🚚 Preparing the migration…", description="You'll get the commands here in a moment.",
            color=discord.Color.orange()))
    except discord.HTTPException:
        await interaction.followup.send("❌ I can't DM you. Enable *Direct Messages* from server members "
                                        "and try again.", ephemeral=True)
        return

    session = MigrationSession(
        plist, int(destinations), int(hours) * 3600,
        db={"host": C.DB_HOST, "name": C.DB_NAME, "user": C.DB_USER, "password": C.DB_PASS})
    _migration = session

    ch_msg = None
    if interaction.channel is not None:
        try:
            ch_msg = await interaction.channel.send(embed=migration_embed(session, public=True))
        except discord.HTTPException:
            ch_msg = None

    await interaction.followup.send("✅ Migration session is starting. Check your DMs for the commands.",
                                    ephemeral=True)
    spawn(_migration_job(session, interaction.user, dm_msg, ch_msg))


async def _migration_job(session: MigrationSession, user, dm_msg, ch_msg):
    global _migration

    async def refresh(title="🚚 VPS migration", color=None):
        for msg, pub in ((dm_msg, False), (ch_msg, True)):
            if msg is None:
                continue
            try:
                await msg.edit(embed=migration_embed(session, title, color, public=pub))
            except discord.HTTPException:
                pass

    start_task = asyncio.create_task(asyncio.to_thread(session.start))
    sent_instructions = False
    outcome = "done"
    try:
        while True:
            if start_task.done() and not sent_instructions:
                exc = start_task.exception()
                if exc:
                    session.stage = f"Could not start: {str(exc)[:200]}"
                    outcome = "error"
                    break
                await user.send(embed=instructions_embed(session))
                sent_instructions = True
            if session.cancelled:
                outcome = "cancelled"
                break
            if sent_instructions:
                if session.finished():
                    outcome = "done"
                    break
                if session.expired():
                    outcome = "expired"
                    break
            await refresh()
            await asyncio.sleep(3)
    except Exception as e:
        log.exception("migration failed")
        session.stage = f"Error: {str(e)[:200]}"
        outcome = "error"
    finally:
        try:
            await start_task        # don't stop while the tunnel is still being created
        except Exception:
            pass
        await asyncio.to_thread(session.stop)
        titles = {
            "done": ("✅ Migration complete", discord.Color.green()),
            "cancelled": ("🛑 Migration cancelled", discord.Color.light_grey()),
            "expired": ("⌛ Migration session expired", discord.Color.red()),
            "error": ("❌ Migration failed", discord.Color.red()),
        }
        title, color = titles[outcome]
        session.stage = {"done": "All destinations finished. The temporary server and tunnel were shut down.",
                         "cancelled": "Session closed. The temporary server and tunnel were shut down.",
                         "expired": "The time limit was reached. The temporary server and tunnel were shut down.",
                         "error": session.stage}[outcome]
        await refresh(title, color)
        _migration = None


def instructions_embed(session: MigrationSession) -> discord.Embed:
    embed = discord.Embed(
        title="🚚 Run these commands on your destination VPSes",
        description=(
            "For each destination: open its terminal (for example its **sshx link** in your browser), "
            "paste the command below and press Enter. Run it as **root**.\n\n"
            "• Keep **this** VPS online until every destination says *Done*.\n"
            "• Files with the same path on the destination are **overwritten**.\n"
            f"• Each command works for one destination only. The session closes automatically in "
            f"{session.ttl // 3600} h."),
        color=discord.Color.orange(),
    )
    for d, cmd in zip(session.dests, session.commands()):
        embed.add_field(name=f"Destination {d.idx}", value=f"```bash\n{cmd}\n```", inline=False)
    if session.notes:
        embed.add_field(name="Notes", value="\n".join(f"• {n}" for n in session.notes)[:1024], inline=False)
    embed.set_footer(text="Don't share these commands - anyone with one can download this VPS's data.")
    return embed


@migrate_group.command(name="cancel", description="Close the migration session")
async def migrate_cancel(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    if _migration and not _migration.stopped:
        _migration.cancel()
        await reply(interaction, "🛑 Cancelling the migration session…")
    else:
        await reply(interaction, "No migration session is open.")


@migrate_group.command(name="status", description="Show the migration progress")
async def migrate_status(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    if _migration and not _migration.stopped:
        await interaction.response.send_message(embed=migration_embed(_migration, public=True), ephemeral=True)
    else:
        await reply(interaction, "No migration session is open.")


tree.add_command(migrate_group)


# ---------- /help ----------
@tree.command(name="help", description="Show what this bot can do")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="VPS Backup Bot",
        description="Backs up your panel and servers to Gofile, runs scheduled backups and can copy a VPS "
                    "to other VPSes. Passwords and links are only sent by DM.",
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="Backups (admins)",
        value="`/backup` — **every Wings server (one archive per server, named after it)** + panel, "
              "live progress bar here and in your DMs\n"
              "`/backup panel:False` — servers only (no panel / database needed)\n"
              "`/backup servers:False` — panel only\n"
              "`/servers` — list the servers found on this node",
        inline=False)
    embed.add_field(
        name="Auto backups (admins)",
        value="`/schedule set hours:2` — back up every N hours\n"
              "`/schedule off` • `/schedule status`",
        inline=False)
    embed.add_field(
        name="Info (admins)",
        value="`/status` — uptime, disk, schedule, last backup\n`/admin list` — owners and admins",
        inline=False)
    embed.add_field(
        name="Owner only",
        value="`/admin add` • `/admin remove` — manage admins\n"
              "`/migrate start` — copy this VPS's data to 1-2 other VPSes (you paste one command on each)\n"
              "`/migrate status` • `/migrate cancel`",
        inline=False)
    embed.set_footer(text="Keep your DMs open so the bot can send you passwords and commands.")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    log.exception("command error", exc_info=error)
    try:
        await reply(interaction, f"❌ Something went wrong: `{str(error)[:300]}`")
    except discord.HTTPException:
        pass


@client.event
async def on_ready():
    log.info("Logged in as %s", client.user)


if __name__ == "__main__":
    if not C.TOKEN or not C.OWNER_IDS:
        raise SystemExit("DISCORD_TOKEN and OWNER_IDS must be set in .env (run install.sh).")
    client.run(C.TOKEN)
