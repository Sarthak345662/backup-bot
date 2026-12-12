import asyncio
import logging
import shutil
import socket
import time
from types import SimpleNamespace
from typing import Optional

import discord
from discord import app_commands

import config as C
import webpanel
import wings
from backup import PHASES, Cancelled, Progress, human, run_backup
from migrate import MigrationSession, parse_paths, DEFAULT_PATHS
from store import Store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("backup-bot")

store = Store(C.DATA_DIR / "state.json", C.OWNER_IDS)
START_TIME = time.time()

IDLE_TEXT = "your servers • /help"


def activity(text: str = IDLE_TEXT) -> discord.Activity:
    return discord.Activity(type=discord.ActivityType.watching, name=text)


async def set_presence(text: str = IDLE_TEXT) -> None:
    """The bot is always on 'Do Not Disturb'; only the text changes (e.g. 'backup 42%')."""
    try:
        await client.change_presence(status=discord.Status.dnd, activity=activity(text))
    except Exception:
        log.debug("could not change presence", exc_info=True)


class Bot(discord.Client):
    async def setup_hook(self):
        # runs ONCE (on_ready can fire again after every reconnect, which used to wipe the commands)
        synced_guild = False
        if C.GUILD_ID:
            guild = discord.Object(id=C.GUILD_ID)
            try:
                tree.copy_global_to(guild=guild)
                await tree.sync(guild=guild)       # instant
                synced_guild = True
            except discord.Forbidden:
                # error 50001 "Missing Access": the bot is not in that server, the GUILD_ID is wrong, or the bot was
                # invited without the `applications.commands` scope. Never crash because of it.
                log.error("Cannot sync commands to guild %s (403 Missing Access). Check that GUILD_ID is correct and "
                          "the bot is in that server, and re-invite it with the `bot` + `applications.commands` scopes. "
                          "Falling back to global commands (they can take up to ~1 hour to appear).", C.GUILD_ID)
            except discord.HTTPException:
                log.exception("Guild sync failed - falling back to global commands")
        if synced_guild:
            try:
                tree.clear_commands(guild=None)    # remove old slow global copies (no duplicates)
                await tree.sync()
                log.info("Commands synced instantly to guild %s", C.GUILD_ID)
            except discord.HTTPException:
                log.exception("Could not remove the old global commands (not a problem)")
        else:
            try:
                await tree.sync()                  # global: can take up to ~1 hour to appear
                log.info("Commands synced globally (set a correct GUILD_ID for instant commands)")
            except discord.HTTPException:
                log.exception("Global command sync failed")
        spawn(scheduler())
        await webpanel.start_web(web_hooks())

    async def close(self):
        await webpanel.stop_web()
        await super().close()


intents = discord.Intents.default()
# status=dnd -> the bot shows the red "Do Not Disturb" dot
client = Bot(intents=intents, status=discord.Status.dnd, activity=activity())
tree = app_commands.CommandTree(client)

_running = False                       # a backup is in progress
_current: Progress | None = None       # progress of the running backup (for /cancel)
_migration: MigrationSession | None = None
_tasks: set = set()


def spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


# ---------- animation helpers ----------
SPIN = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
PULSE = [0x5865F2, 0x6A5BF5, 0x8B5CF6, 0x6A5BF5]
PHASE = {"compress": ("🗜️", "Compressing"), "stream": ("🚀", "Compressing + uploading"), "upload": ("📤", "Uploading"),
         "database": ("🗄️", "Dumping database"), "zip": ("🗜️", "Zipping")}
TIPS = [
    "💡 Everything goes into ONE zip - download it and unzip, that's all.",
    "💡 Press 🛑 Stop any time - nothing is left on the disk.",
    "💡 Set BACKUP_EXCLUDE=*.log,cache to skip junk and make the zip smaller.",
    "💡 /schedule set hours:6 makes backups run by themselves.",
    "💡 The link and password only come by DM - this channel never sees them.",
    "💡 Check your download with the SHA-256 file that sits next to the zip.",
    "💡 /backup only:<server> backs up just ONE server.",
]
WAVE = "▁▂▃▄▅▆▇█▇▆▅▄▃▂"


def wave(tick: int, width: int = 10) -> str:
    """A little equalizer that moves while the bot is busy."""
    return "".join(WAVE[(tick * 2 + i * 3) % len(WAVE)] for i in range(width))


def stepper(p: Progress, tick: int, live: bool) -> str:
    """🔎 Scan ▸ 🗜️ Zip ▸ 🧪 Verify ▸ 📤 Upload ▸ 🔐 Lock - done steps get a tick, the current one blinks."""
    keys = [k for k, _, _ in PHASES]
    cur = keys.index(p.phase) if p.phase in keys else 0
    out = []
    for i, (key, emoji, label) in enumerate(PHASES):
        if p.complete or i < cur:
            out.append(f"✅ {label}")
        elif i == cur:
            out.append(f"{emoji if (tick % 2 == 0 or not live) else '🔸'} **{label}**")
        else:
            out.append(f"▫️ {label}")
    return "  ▸  ".join(out)


def spin(t: int) -> str:
    return SPIN[t % len(SPIN)]


def pulse(t: int) -> discord.Color:
    return discord.Color(PULSE[t % len(PULSE)])


def anim_bar(p: float, tick: int = 0, width: int = 20, live: bool = True) -> str:
    """Progress bar with a blinking head and a light sweeping through the filled part."""
    p = max(0.0, min(1.0, p))
    filled = int(round(p * width))
    cells = ["█"] * filled + ["░"] * (width - filled)
    if live and 0 < filled:
        cells[(tick * 2) % filled] = "▓"
        if filled < width and tick % 2:
            cells[filled] = "▒"
    return "".join(cells)


def scan_bar(tick: int, width: int = 20, size: int = 4) -> str:
    """Knight-rider style bar for jobs without a known percentage."""
    span = width - size
    pos = tick % (span * 2) if span > 0 else 0
    pos = pos if pos <= span else span * 2 - pos
    return "░" * pos + "█" * size + "░" * (width - size - pos)


def fmt_dur(sec: float) -> str:
    sec = int(sec)
    if sec >= 3600:
        return f"{sec // 3600}h {(sec % 3600) // 60:02d}m"
    if sec >= 60:
        return f"{sec // 60}m {sec % 60:02d}s"
    return f"{sec}s"


def loading_embed(label: str, tick: int) -> discord.Embed:
    return discord.Embed(title=f"{spin(tick)} {label}", description=f"`[{scan_bar(tick)}]`", color=pulse(tick))


async def run_with_spinner(interaction: discord.Interaction, label: str, fn, *args):
    """Show an animated loading card while a blocking function runs in a thread."""
    await interaction.response.send_message(embed=loading_embed(label, 0), ephemeral=True)
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    tick = 0
    while not task.done():
        await asyncio.sleep(1.0)
        tick += 1
        if task.done():
            break
        try:
            await interaction.edit_original_response(embed=loading_embed(label, tick))
        except discord.HTTPException:
            pass
    return await task


# ---------- permissions ----------
async def reply(interaction: discord.Interaction, text: str, **kw):
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=kw.pop("ephemeral", True), **kw)
    else:
        await interaction.response.send_message(text, ephemeral=kw.pop("ephemeral", True), **kw)


async def reply_embed(interaction: discord.Interaction, embed: discord.Embed, ephemeral: bool = True, **kw):
    if interaction.response.is_done():
        await interaction.followup.send(embed=embed, ephemeral=ephemeral, **kw)
    else:
        await interaction.response.send_message(embed=embed, ephemeral=ephemeral, **kw)


def note_embed(title: str, text: str, color: discord.Color | None = None) -> discord.Embed:
    return discord.Embed(title=title, description=text, color=color or discord.Color.blurple())


async def require_admin(interaction: discord.Interaction) -> bool:
    if store.is_admin(interaction.user.id):
        return True
    await reply_embed(interaction, note_embed(
        "⛔ Not allowed", "Only **admins** can use this command.\nAsk an owner to run `/admin add`.",
        discord.Color.red()))
    return False


async def require_owner(interaction: discord.Interaction) -> bool:
    if store.is_owner(interaction.user.id):
        return True
    await reply_embed(interaction, note_embed(
        "⛔ Owner only", "Only the bot **owner** can use this command.", discord.Color.red()))
    return False


def access_level(uid: int) -> str:
    return "owner" if store.is_owner(uid) else ("admin" if store.is_admin(uid) else "member")


# ---------- embeds ----------
STATUS_EMOJI = {"pending": "⏳", "active": "🔄", "done": "✅", "failed": "❌", "skipped": "⚠️"}


def progress_embed(p: Progress, title: str = "📦 Backup in progress", color: discord.Color | None = None,
                   public: bool = False, tick: int = 0, state: str = "run") -> discord.Embed:
    """Animated progress card. public=True hides server names and error details (safe for a channel).
    state: run (animated) | ok | fail | stop (frozen)."""
    live = state == "run"
    pct = p.percent()
    head = f"{spin(tick)} " if live else ""
    desc = ""
    if p.single:
        desc += stepper(p, tick, live) + "\n\n"
    desc += f"{head}**{p.stage}**\n`[{anim_bar(pct, tick, 20, live)}]` **{pct * 100:.0f}%**"
    if live:
        desc += f"  `{wave(tick)}`"
    stats = []
    if p.speed():
        stats.append(f"⚡ {human(p.speed())}/s")
    eta = p.eta()
    if live and eta is not None:
        stats.append(f"⏱️ ~{fmt_dur(eta)} left")
    if p.single and p.src_total and p.phase == "zip":
        stats.append(f"📂 {human(p.src_read)} / {human(p.src_total)}")
    elif p.single and p.phase == "upload" and p.zip_bytes:
        stats.append(f"📤 {human(p.up_sent)} / {human(p.zip_bytes)}")
    if p.single and p.files:
        stats.append(f"📄 {p.files:,} files")
    if live and C.GUARD_ENABLED and C.CPU_LIMIT < 100:
        stats.append(f"🐢 CPU ≤ {C.CPU_LIMIT}%")
    if stats:
        desc += "\n" + "  •  ".join(stats)
    if live and p.guard_state == "paused":
        desc += f"\n⏸️ **{p.guard_note}**"
    embed = discord.Embed(title=title, description=desc,
                          color=color or (pulse(tick) if live else discord.Color.blurple()))

    def label(i: int, s: dict) -> str:
        return s["name"][:50] if (not public or s.get("kind") == "panel") else f"Server {i}"

    idx = list(enumerate(p.steps))
    done = [(i, s) for i, s in idx if s["status"] == "done"]
    problems = [(i, s) for i, s in idx if s["status"] in ("failed", "skipped")]
    active = [(i, s) for i, s in idx if s["status"] == "active"]
    pending = [(i, s) for i, s in idx if s["status"] == "pending"]

    lines = []
    if done:
        lines.append(f"✅ {len(done)} completed")
    for i, s in problems[:5]:
        note = "" if public else f" — {s.get('note', '')[:60]}"
        lines.append(f"{STATUS_EMOJI[s['status']]} {label(i, s)}{note}")
    if len(problems) > 5:
        lines.append(f"…and {len(problems) - 5} more skipped/failed")
    for i, s in active[:6]:
        icon, word = PHASE.get(s.get("phase", "compress"), ("🔄", "Working"))
        f = s.get("fraction", 0.0)
        lines.append(f"{icon} {label(i, s)}  `{anim_bar(f, tick, 8, live)}` {f * 100:.0f}%")
    if len(active) > 6:
        lines.append(f"🔄 …and {len(active) - 6} more running")
    for i, s in pending[:3]:
        lines.append(f"⏳ {label(i, s)}")
    if len(pending) > 3:
        lines.append(f"⏳ …and {len(pending) - 3} more waiting")

    finished = len(done) + len(problems)
    embed.add_field(name=f"Items ({finished}/{len(p.steps)})",
                    value="\n".join(lines)[:1024] or "—", inline=False)
    elapsed = int(time.time() - p.started)
    if p.single:
        foot = f"⏱️ {elapsed // 60:02d}:{elapsed % 60:02d}  •  🗜️ zip {human(p.zip_bytes)}"
        if live:
            foot += "  •  " + TIPS[(tick // 6) % len(TIPS)]
    else:
        foot = f"⏱️ {elapsed // 60:02d}:{elapsed % 60:02d}  •  📤 {human(p.live_uploaded())} uploaded"
    embed.set_footer(text=foot[:2000])
    return embed


def dest_line(s: MigrationSession, d, public: bool, tick: int = 0, live: bool = True) -> str:
    if d.state == "waiting":
        return f"{spin(tick) if live else '⏳'} Waiting for the command to be run on this VPS"
    if d.state == "downloading":
        if s.total:
            pr = min(d.raw / s.total, 0.99)
            return f"🔄 `[{anim_bar(pr, tick, 20, live)}]` **{pr * 100:.0f}%**\n{human(d.raw)} / {human(s.total)}"
        return f"🔄 Transferring… {human(d.raw)}"
    if d.state == "sent":
        return f"{spin(tick) if live else '📦'} Transfer finished — waiting for the VPS to confirm"
    if d.state == "done":
        return "✅ Restored successfully"
    err = "" if public else f": {d.error[:100]}"
    return f"❌ Failed{err} — run the command again to retry"


def migration_embed(s: MigrationSession, title: str = "🚚 VPS migration",
                    color: discord.Color | None = None, public: bool = False,
                    tick: int = 0, live: bool = True) -> discord.Embed:
    head = f"{spin(tick)} " if live else ""
    embed = discord.Embed(title=title, description=f"{head}{s.stage}",
                          color=color or (pulse(tick) if live else discord.Color.orange()))
    if s.total:
        embed.add_field(name="Data to copy", value=f"{human(s.total)} (before compression)", inline=False)
    for d in s.dests:
        embed.add_field(name=f"Destination {d.idx}", value=dest_line(s, d, public, tick, live)[:1024], inline=False)
    elapsed = int(time.time() - s.started)
    foot = f"⏱️ {elapsed // 60:02d}:{elapsed % 60:02d}"
    if s.ready_at:
        left = max(0, int(s.ttl - (time.time() - s.ready_at)))
        foot += f"  •  Session closes in {left // 60} min"
    embed.set_footer(text=foot)
    return embed


# ---------- backup job ----------
def owner_ids() -> list[int]:
    return sorted(C.OWNER_IDS)


class StopView(discord.ui.View):
    """The red 🛑 Stop button under the live progress card (in the DM)."""

    def __init__(self, prog: Progress):
        super().__init__(timeout=None)
        self.prog = prog

    @discord.ui.button(label="Stop backup", emoji="🛑", style=discord.ButtonStyle.danger)
    async def stop(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not store.is_admin(interaction.user.id):
            await interaction.response.send_message("⛔ Only admins can stop a backup.", ephemeral=True)
            return
        self.prog.cancel.set()
        button.disabled = True
        button.label = "Stopping…"
        await interaction.response.edit_message(view=self)


async def start_backup_job(channel, requester_id: int, include_servers: bool, title: str = "Backup",
                           include_panel: bool = True, strict: bool = True, mode: str | None = None,
                           level: int | None = None, only: str | None = None) -> str:
    """Returns 'ok', 'busy' or 'nodm'.

    Live progress goes to the channel (masked) and to ONE DM (the requester; for scheduled backups the
    first person who can be reached). The final link + password go by DM to the requester AND every owner.
    """
    global _running, _current
    if _running:
        return "busy"
    _running = True
    try:
        prog = Progress()
        heading = f"📦 {title} in progress"
        candidates = [requester_id] if strict else [requester_id] + [o for o in owner_ids() if o != requester_id]

        dm_user = dm_msg = None
        stop_view = StopView(prog)
        for uid in candidates:
            try:
                user = client.get_user(uid) or await client.fetch_user(uid)
                dm_msg = await user.send(embed=progress_embed(prog, heading), view=stop_view)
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

        notify = [requester_id] + [o for o in owner_ids() if o != requester_id]
        _current = prog
        spawn(_backup_job(prog, title, include_servers, include_panel, dm_user, dm_msg, ch_msg,
                          notify, requester_id, mode, level, only))
        return "ok"
    except BaseException:
        _running = False        # never leave the bot stuck on "backup running"
        raise


def result_embed(result: dict, prog: Progress, title: str, requester_id: int,
                 by_label: str | None = None) -> discord.Embed:
    steps = prog.steps
    ok = sum(1 for s in steps if s["status"] == "done")
    bad = [s for s in steps if s["status"] in ("failed", "skipped")]
    elapsed = int(time.time() - prog.started)
    z = result.get("zip")
    embed = discord.Embed(title="🔐 Your backup is ready", color=discord.Color.green())
    embed.add_field(name="🔗 Link", value=result["link"] or "—", inline=False)
    embed.add_field(name="🔑 Password",
                    value=(f"||`{result['password']}`||" if result["password"]
                           else "⚠️ Could not be set — the folder is NOT password protected"),
                    inline=False)
    if z:
        embed.add_field(name="📦 Backup", value=f"`{z['name']}`\n**{human(z['size'])}** • {z['files']:,} files • "
                        f"{human(z['src'])} of data" + (f" • {z['saved_pct']:.0f}% smaller" if z["saved_pct"] >= 1 else ""),
                        inline=False)
        if z.get("sha256"):
            embed.add_field(name="🧪 SHA-256", value=f"`{z['sha256']}`", inline=False)
        zl = result.get("zips") or []
        if zl:
            lines = [f"📦 `{x['name'][:55]}` — {human(x['size'])}" for x in zl[:10]]
            if len(zl) > 10:
                lines.append(f"…and {len(zl) - 10} more (see 00-BACKUP-INDEX.txt)")
            embed.add_field(name="🗂️ Zip files in the folder", value="\n".join(lines)[:1024], inline=False)
        embed.add_field(name="📊 Summary", value=f"{ok}/{len(steps)} items • {fmt_dur(elapsed)}", inline=False)
    else:
        embed.add_field(name="📊 Summary",
                        value=f"{ok}/{len(steps)} backed up • {human(prog.uploaded)} • {fmt_dur(elapsed)}",
                        inline=False)
    embed.add_field(name="👤 Started by", value=f"{by_label or f'<@{requester_id}>'} • {title}", inline=False)
    icons = {"OK": "✅", "SKIPPED": "⚠️", "FAILED": "❌"}
    rows = result.get("rows") or []
    if rows:
        lines = [f"{icons.get(r['status'], '❔')} {r['name'][:40]}" +
                 (f" — {human(r['size'])}" if r.get("size") else "") for r in rows[:12]]
        if len(rows) > 12:
            lines.append(f"…and {len(rows) - 12} more (see 00-BACKUP-INDEX.txt)")
        embed.add_field(name="🖥️ Servers", value="\n".join(lines)[:1024], inline=False)
    issues = [f"• {s['name'][:50]}: {s.get('note', '')[:70]}" for s in bad[:8]] + \
             [f"• {n[:100]}" for n in result["notes"]]
    if issues:
        embed.add_field(name="⚠️ Warnings", value="\n".join(issues)[:1024], inline=False)
    embed.set_footer(text="Keep this link and password private — the backup contains secrets.")
    return embed


def result_view(result: dict) -> discord.ui.View | None:
    link = result.get("link") or ""
    if not link.startswith("http"):
        return None
    view = discord.ui.View()
    view.add_item(discord.ui.Button(label="Open backup", emoji="🔗", url=link))
    return view


async def dm_many(user_ids: list[int], **kw) -> int:
    """DM every id (duplicates removed). Returns how many people were reached."""
    reached = 0
    for uid in dict.fromkeys(user_ids):
        try:
            user = client.get_user(uid) or await client.fetch_user(uid)
            await user.send(**kw)
            reached += 1
        except discord.HTTPException:
            log.warning("could not DM %s", uid)
    return reached


async def _backup_job(prog, title, include_servers, include_panel, dm_user, dm_msg, ch_msg,
                      notify_ids, requester_id, mode=None, level=None, only=None, by_label=None):
    global _running, _current
    tick = 0
    by_text = by_label or f"<@{requester_id}>"
    by_plain = by_label or _user_label(requester_id)

    async def push(state: str = "run", heading: str | None = None, color=None):
        for msg, pub in ((dm_msg, False), (ch_msg, True)):
            if msg is None:
                continue
            kw = {} if state == "run" else {"view": None}      # the Stop button goes away at the end
            try:
                await msg.edit(embed=progress_embed(prog, heading or f"📦 {title} in progress", color,
                                                    public=pub, tick=tick, state=state), **kw)
            except discord.HTTPException:
                pass

    async def updater():
        nonlocal tick
        last_presence = 0.0
        while not prog.done:
            tick += 1
            await push()
            if time.time() - last_presence > 20:       # Discord allows only a few presence updates
                last_presence = time.time()
                await set_presence(f"backup {prog.percent() * 100:.0f}% • /help")
            await asyncio.sleep(2)

    upd = asyncio.create_task(updater())
    try:
        result = await asyncio.to_thread(run_backup, include_servers, prog, include_panel, mode, level, only)
        prog.done = True
        await upd
        await push("ok", f"✅ {title} complete", discord.Color.green())

        z = result.get("zip") or {}
        store.record_backup({"time": time.time(), "ok": True, "size": z.get("size") or prog.uploaded,
                             "steps": len(prog.steps), "title": title, "by": requester_id,
                             "files": z.get("files"), "name": z.get("name"),
                             "took": int(time.time() - prog.started)})
        bid = webpanel.record_backup(result, prog, title, by_plain, True, mode=mode)
        _last_run.update(finished=time.time(), ok=True, title=title, backup_id=bid, error="")
        reached = await dm_many(notify_ids, embed=result_embed(result, prog, title, requester_id, by_label),
                                view=result_view(result))
        if reached == 0:
            log.error("backup finished but nobody could be DMed")
            if ch_msg is not None:
                try:
                    await ch_msg.channel.send("⚠️ Backup finished, but I couldn't DM the link to anyone. "
                                              "Enable DMs from server members and run `/backup` again.")
                except discord.HTTPException:
                    pass
    except Cancelled:
        log.info("backup cancelled")
        prog.done = True
        await upd
        prog.stage = "Cancelled"
        await push("stop", f"🛑 {title} cancelled", discord.Color.orange())
        _last_run.update(finished=time.time(), ok=False, title=title, backup_id=None,
                         error=("Stopped: " + prog.abort_reason) if prog.abort_reason else "Stopped")
        webpanel.record_backup(None, prog, title, by_plain, False,
                               ("Stopped: " + prog.abort_reason) if prog.abort_reason else "Stopped", mode)
        why = f" because {prog.abort_reason}" if prog.abort_reason else ""
        await dm_many(notify_ids, content=f"🛑 {title} (started by {by_text}) was stopped{why}. "
                                          "Nothing was uploaded or left on the disk.",
                      allowed_mentions=discord.AllowedMentions.none())
        store.record_backup({"time": time.time(), "ok": False, "error": "stopped", "title": title,
                             "by": requester_id})
    except Exception as e:
        log.exception("backup failed")
        prog.done = True
        await upd
        prog.stage = "Failed"
        await push("fail", f"❌ {title} failed", discord.Color.red())
        _last_run.update(finished=time.time(), ok=False, title=title, backup_id=None, error=str(e)[:300])
        webpanel.record_backup(None, prog, title, by_plain, False, str(e), mode)
        await dm_many(notify_ids, content=f"❌ {title} (started by {by_text}) failed: `{str(e)[:1500]}`",
                      allowed_mentions=discord.AllowedMentions.none())
        store.record_backup({"time": time.time(), "ok": False, "error": str(e)[:200], "title": title,
                             "by": requester_id})
    finally:
        _running = False
        _current = None
        await set_presence()


# ---------- website hooks (used by webpanel.py) ----------
_last_run: dict = {}                  # how the last backup ended (the website shows it)
_web_servers: dict = {"t": 0.0, "servers": [], "notes": []}


def _user_label(uid: int) -> str:
    u = client.get_user(uid)
    return f"{u.name} (Discord)" if u else f"Discord {uid}"


def web_bot_info() -> dict:
    u = client.user
    if u is None:
        return {"name": "Backup Bot", "avatar": "", "id": ""}
    return {"name": u.name, "avatar": str(u.display_avatar.with_size(128).url), "id": str(u.id)}


async def web_servers() -> tuple[list[dict], list[str]]:
    """Servers on this node for the website (cached 20 s)."""
    if time.time() - _web_servers["t"] < 20:
        return _web_servers["servers"], _web_servers["notes"]
    try:
        found, notes = await asyncio.wait_for(asyncio.to_thread(wings.discover_servers), timeout=12)
    except Exception as e:
        return _web_servers["servers"], _web_servers["notes"] + [f"Could not read the servers ({str(e)[:60]})"]
    slim = [{"uuid": x["uuid"], "name": x["name"], "state": x["state"]} for x in found]
    _web_servers.update(t=time.time(), servers=slim, notes=notes)
    return slim, notes


def _snapshot_prog(p: Progress) -> dict:
    steps = [{"name": s["name"][:80], "status": s["status"], "note": str(s.get("note", ""))[:90],
              "fraction": round(float(s.get("fraction", 0.0)), 3), "kind": s.get("kind", "server")}
             for s in p.steps[:300]]
    return {"percent": round(p.percent(), 4), "stage": p.stage, "single": p.single, "phase": p.phase,
            "phaseFrac": round(p.phase_frac, 3), "speed": p.speed(), "eta": p.eta(),
            "elapsed": int(time.time() - p.started), "files": p.files, "srcTotal": p.src_total,
            "srcRead": p.src_read, "zipBytes": p.zip_bytes, "upSent": p.up_sent, "uploaded": p.live_uploaded(),
            "itemsTotal": p.items_total, "itemsDone": p.items_done, "steps": steps,
            "cancelling": p.cancel.is_set(),
            "guard": {"state": p.guard_state, "note": p.guard_note, "cpu": p.guard_cpu, "ram": p.guard_ram,
                      "limit": C.CPU_LIMIT if C.GUARD_ENABLED else 100}}


def web_snapshot() -> dict:
    prog = _current
    return {"running": _running, "live": _snapshot_prog(prog) if (_running and prog) else None,
            "last": dict(_last_run) or None}


async def web_overview() -> dict:
    found, notes = await web_servers()
    try:
        du = shutil.disk_usage(C.BACKUP_TMP_DIR or "/tmp")
        disk = {"free": du.free, "total": du.total}
    except OSError:
        disk = None
    s = store.schedule()
    lat = client.latency
    return {
        "uptime": int(time.time() - START_TIME), "running": _running, "host": socket.gethostname(),
        "servers": len(found), "wingsApi": not any("Wings API" in n for n in notes), "notes": notes[:5],
        "disk": disk, "latency": round(lat * 1000) if lat == lat else None, "guilds": len(client.guilds),
        "owners": len(C.OWNER_IDS),
        "schedule": ({"hours": s["hours"], "next": s["next_run"]} if s else None),
        "defaults": {"mode": C.BACKUP_MODE, "level": C.BACKUP_LEVEL},
        "cpuLimit": C.CPU_LIMIT if C.GUARD_ENABLED else 100,
    }


async def web_start_backup(opts: dict, who: str) -> str:
    """Start a backup from the website. The link + password are saved on the site AND DMed to every owner."""
    global _running, _current
    if _running:
        return "busy"
    _running = True
    try:
        prog = Progress()
        _current = prog
        _last_run.clear()
        owners = owner_ids()
        spawn(_backup_job(prog, "Website backup", opts["servers"], opts["panel"], None, None, None,
                          owners, owners[0] if owners else 0, opts["mode"], opts["level"], opts["only"],
                          by_label=f"website \u2022 {who}"))
        return "ok"
    except BaseException:
        _running = False
        _current = None
        raise


def web_cancel() -> bool:
    if _running and _current is not None:
        _current.cancel.set()
        return True
    return False


def web_hooks() -> SimpleNamespace:
    return SimpleNamespace(bot_info=web_bot_info, overview=web_overview, servers=web_servers,
                           snapshot=web_snapshot, start_backup=web_start_backup, cancel=web_cancel)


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
                status = await start_backup_job(channel, s["user_id"], s["include_servers"], "Scheduled backup",
                                                s.get("include_panel", True), strict=False)
                if status == "nodm" and channel is not None:
                    try:
                        await channel.send("❌ Scheduled backup skipped: I couldn't DM anyone to deliver the "
                                           "password. Enable DMs from server members.")
                    except discord.HTTPException:
                        pass
        except Exception:
            log.exception("scheduler error")
        await asyncio.sleep(30)


def scope_text(servers: bool, panel: bool) -> str:
    if servers and panel:
        return "all servers + panel"
    return "all servers" if servers else "panel only"


# ---------- /backup ----------
_server_cache: dict = {"t": 0.0, "list": []}


async def cached_servers() -> list[dict]:
    """Servers on this node (for the autocomplete). Cached for 30 s."""
    if time.time() - _server_cache["t"] < 30 and _server_cache["list"]:
        return _server_cache["list"]
    try:
        found, _ = await asyncio.wait_for(asyncio.to_thread(wings.discover_servers), timeout=2.5)
    except Exception:
        return _server_cache["list"]
    _server_cache.update(t=time.time(), list=found)
    return found


@tree.command(name="backup", description="Back up every Wings server into ONE zip file and upload it to Gofile")
@app_commands.describe(servers="Back up the servers on this Wings node (default: yes)",
                       panel="Also back up the panel files + Wings config (+ database if configured). "
                             "Default: yes (no when you pick one server)",
                       only="Back up just ONE server (start typing its name)",
                       mode="One zip per server (default), one zip with everything, or the old split .tar.gz parts",
                       level="How hard to compress: faster = bigger file")
@app_commands.choices(
    mode=[app_commands.Choice(name="📦 One ZIP per server (recommended)", value="servers"),
          app_commands.Choice(name="🧳 ONE zip with everything together", value="single"),
          app_commands.Choice(name="🗂️ .tar.gz per server in parts (old way)", value="per_server")],
    level=[app_commands.Choice(name="⚡ No compression - fastest", value=0),
           app_commands.Choice(name="🚀 Fast (default)", value=1),
           app_commands.Choice(name="⚖️ Balanced", value=6),
           app_commands.Choice(name="🗜️ Maximum - smallest file", value=9)])
async def backup(interaction: discord.Interaction, servers: bool = True, panel: bool | None = None,
                 only: str | None = None, mode: str | None = None, level: int | None = None):
    if not await require_admin(interaction):
        return
    if panel is None:
        panel = only is None
    if only:
        servers = True
    if not servers and not panel:
        await reply_embed(interaction, note_embed("Nothing selected", "Choose at least one: `servers` or `panel`.",
                                                  discord.Color.orange()))
        return
    await interaction.response.defer(ephemeral=True)
    status = await start_backup_job(interaction.channel, interaction.user.id, servers, "Backup", panel,
                                    mode=mode, level=level, only=only)
    if status == "busy":
        embed = note_embed("⏳ A backup is already running", "Please wait for it to finish (or use `/cancel`).",
                           discord.Color.orange())
    elif status == "nodm":
        embed = note_embed("❌ I can't DM you",
                           "Enable *Direct Messages* from server members in this server's privacy settings, "
                           "then try again.", discord.Color.red())
    else:
        owners = [o for o in owner_ids() if o != interaction.user.id]
        extra = f" and **{len(owners)} owner(s)**" if owners else ""
        eff_mode = mode or C.BACKUP_MODE
        what = {"servers": "📦 **one ZIP per server**", "single": "🧳 **one ZIP with everything**"}.get(
            eff_mode, f"🗂️ .tar.gz parts • {C.UPLOAD_PARALLEL} uploads at once")
        embed = note_embed(
            "🚀 Backup started",
            f"**{scope_text(servers, panel)}**" + (f" • only `{only[:40]}`" if only else "") + f" • {what}\n"
            f"Live progress: this channel + your DMs (with a 🛑 Stop button).\n"
            f"The link and password will be DMed to you{extra}.",
            discord.Color.green())
    await interaction.followup.send(embed=embed, ephemeral=True)


@backup.autocomplete("only")
async def backup_only_autocomplete(interaction: discord.Interaction, current: str):
    if not store.is_admin(interaction.user.id):
        return []
    q = current.lower().strip()
    out = []
    for srv in await cached_servers():
        if q and q not in srv["name"].lower() and q not in srv["uuid"].lower():
            continue
        out.append(app_commands.Choice(name=f"{srv['name'][:70]} ({srv['uuid'][:8]})", value=srv["uuid"]))
        if len(out) >= 25:
            break
    return out


# ---------- /cancel ----------
@tree.command(name="cancel", description="Stop the backup that is running right now")
async def cancel_command(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    if _running and _current is not None:
        _current.cancel.set()
        await reply_embed(interaction, note_embed("🛑 Stopping the backup…",
                                                  "It stops within a few seconds and cleans up after itself.",
                                                  discord.Color.orange()))
    else:
        await reply_embed(interaction, note_embed("Nothing to stop", "No backup is running right now."))


# ---------- /history ----------
@tree.command(name="history", description="Show the last backups (who, when, how big)")
async def history_command(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    items = store.history()[-10:][::-1]
    if not items:
        await reply_embed(interaction, note_embed("🗂️ Backup history", "No backups yet. Run `/backup`."))
        return
    lines = []
    for h in items:
        who = f" • <@{h['by']}>" if h.get("by") else ""
        if h.get("ok"):
            extra = f" • {h['files']:,} files" if h.get("files") else ""
            took = f" • {fmt_dur(h['took'])}" if h.get("took") else ""
            lines.append(f"✅ <t:{int(h['time'])}:f> (<t:{int(h['time'])}:R>) • **{human(h.get('size', 0))}**"
                         f"{extra}{took} • {h.get('title', 'Backup')}{who}")
        else:
            lines.append(f"❌ <t:{int(h['time'])}:f> • {str(h.get('error', 'failed'))[:80]}{who}")
    embed = discord.Embed(title="🗂️ Backup history", description="\n".join(lines)[:4000], color=discord.Color.blurple())
    embed.set_footer(text="Links and passwords are never stored - they were only sent by DM.")
    await reply_embed(interaction, embed, allowed_mentions=discord.AllowedMentions.none())


# ---------- /servers ----------
@tree.command(name="servers", description="List the servers found on this Wings node")
async def servers_command(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    found, notes = await run_with_spinner(interaction, "Scanning this Wings node…", wings.discover_servers)
    lines = [f"`{i:>2}.` **{s['name'][:50]}** — `{s['state']}` — `{s['uuid'][:8]}`"
             for i, s in enumerate(found[:40], 1)]
    if len(found) > 40:
        lines.append(f"…and {len(found) - 40} more")
    embed = discord.Embed(title=f"🖥️ Servers on this node ({len(found)})",
                          description="\n".join(lines)[:4000] or "No servers found.",
                          color=discord.Color.blurple())
    if notes:
        embed.add_field(name="Notes", value="\n".join(f"• {n}" for n in notes)[:1024], inline=False)
    await interaction.edit_original_response(embed=embed)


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
        await reply_embed(interaction, note_embed("Nothing selected", "Choose at least one: `servers` or `panel`.",
                                                  discord.Color.orange()))
        return
    s = store.set_schedule(float(hours), interaction.channel_id or 0, interaction.user.id, servers, panel)
    embed = note_embed(
        "⏰ Automatic backups: ON",
        f"Every **{hours:g} h** • {scope_text(servers, panel)}\n"
        f"Next run: <t:{int(s['next_run'])}:R>\n"
        f"Progress appears in this channel. The link and password are DMed to {interaction.user.mention} "
        f"and to the owners.", discord.Color.green())
    await interaction.response.send_message(embed=embed)


@schedule_group.command(name="off", description="Turn automatic backups off")
async def schedule_off(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    if store.clear_schedule():
        await interaction.response.send_message(embed=note_embed("⏹️ Automatic backups: OFF",
                                                                 "No more scheduled backups.", discord.Color.red()))
    else:
        await reply_embed(interaction, note_embed("Automatic backups were not enabled", "Nothing to turn off."))


@schedule_group.command(name="status", description="Show the current auto-backup schedule")
async def schedule_status(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    s = store.schedule()
    if not s:
        await reply_embed(interaction, note_embed(
            "⏰ Automatic backups: OFF", "Use `/schedule set hours:2` to enable them.", discord.Color.light_grey()))
        return
    await reply_embed(interaction, note_embed(
        "⏰ Automatic backups: ON",
        f"Every **{s['hours']:g} h** • {scope_text(s['include_servers'], s.get('include_panel', True))}\n"
        f"Next run: <t:{int(s['next_run'])}:R>\nChannel: <#{s['channel_id']}> • DM to: <@{s['user_id']}> + owners",
        discord.Color.green()))


tree.add_command(schedule_group)


# ---------- /admin ----------
admin_group = app_commands.Group(name="admin", description="Manage who can use the bot (owner only)")


@admin_group.command(name="add", description="Let a user run /backup, /schedule, /servers and /status")
@app_commands.describe(user="The user to promote")
async def admin_add(interaction: discord.Interaction, user: discord.User):
    if not await require_owner(interaction):
        return
    if user.bot:
        await reply_embed(interaction, note_embed("Not possible", "Bots can't be admins.", discord.Color.orange()))
    elif store.add_admin(user.id):
        await reply_embed(interaction, note_embed(
            "✅ Admin added", f"{user.mention} can now run backups. Their backup details are DMed to them "
                             f"and to the owners.", discord.Color.green()))
    else:
        await reply_embed(interaction, note_embed("Already allowed", f"{user.mention} is already an owner/admin."))


@admin_group.command(name="remove", description="Remove a user's admin access")
@app_commands.describe(user="The user to demote")
async def admin_remove(interaction: discord.Interaction, user: discord.User):
    if not await require_owner(interaction):
        return
    if store.remove_admin(user.id):
        await reply_embed(interaction, note_embed("✅ Admin removed", f"{user.mention} is no longer an admin.",
                                                  discord.Color.green()))
    else:
        await reply_embed(interaction, note_embed(
            "Not an admin", f"{user.mention} is not an admin (owners can only be changed in `.env`)."))


@admin_group.command(name="list", description="Show owners and admins")
async def admin_list(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    owners = " ".join(f"<@{o}>" for o in sorted(C.OWNER_IDS)) or "—"
    admins = " ".join(f"<@{a}>" for a in store.admins()) or "—"
    await reply_embed(interaction, note_embed("👥 Access list", f"👑 **Owners:** {owners}\n🛡️ **Admins:** {admins}"),
                      allowed_mentions=discord.AllowedMentions.none())


tree.add_command(admin_group)


# ---------- /status ----------
def _gather_status():
    found, notes = wings.discover_servers()
    try:
        du = shutil.disk_usage("/")
    except OSError:
        du = None
    return found, notes, du


@tree.command(name="status", description="Show bot status, schedule, servers and the last backup")
async def status_command(interaction: discord.Interaction):
    if not await require_admin(interaction):
        return
    found, notes, du = await run_with_spinner(interaction, "Checking everything…", _gather_status)
    embed = discord.Embed(title="🖥️ Bot status", color=discord.Color.blurple())
    up = int(time.time() - START_TIME)
    embed.add_field(name="🟥 Presence", value="Do Not Disturb", inline=True)
    embed.add_field(name="⏱️ Uptime", value=f"{up // 3600}h {(up % 3600) // 60}m", inline=True)
    embed.add_field(name="📦 Backup running", value="yes" if _running else "no", inline=True)
    embed.add_field(name="🚚 Migration running",
                    value="yes" if (_migration and not _migration.stopped) else "no", inline=True)
    api_ok = not any("Wings API" in n for n in notes)
    embed.add_field(name="🎮 Wings servers",
                    value=f"{len(found)} found • names {'✅ from Wings' if api_ok else '⚠️ API not reachable'}",
                    inline=True)
    if C.BACKUP_MODE in ("servers", "single"):
        embed.add_field(name="📦 Mode", value=f"{'One ZIP per server' if C.BACKUP_MODE == 'servers' else 'One ZIP total'} • level {C.BACKUP_LEVEL}"
                        f"{' • SHA-256' if C.BACKUP_CHECKSUM else ''}", inline=True)
    else:
        embed.add_field(name="⚡ Mode", value=f"Per server • {C.BACKUP_PARALLEL} compressing • {C.UPLOAD_PARALLEL} uploads "
                                             f"• {C.BACKUP_PART_MB} MB parts", inline=True)
    if du:
        embed.add_field(name="💾 Disk (/)", value=f"{human(du.used)} used of {human(du.total)} "
                                                  f"({human(du.free)} free)", inline=False)
    s = store.schedule()
    embed.add_field(name="⏰ Auto backup",
                    value=(f"every {s['hours']:g} h, next <t:{int(s['next_run'])}:R>" if s else "off"),
                    inline=False)
    lb = store.data.get("last_backup")
    if lb:
        who = f" • by <@{lb['by']}>" if lb.get("by") else ""
        if lb.get("ok"):
            txt = f"✅ <t:{int(lb['time'])}:R> • {lb.get('title', 'Backup')} • {human(lb.get('size', 0))}{who}"
        else:
            txt = f"❌ <t:{int(lb['time'])}:R> • {lb.get('error', 'failed')[:150]}{who}"
    else:
        txt = "No backup yet"
    embed.add_field(name="🗂️ Last backup", value=txt, inline=False)
    await interaction.edit_original_response(embed=embed)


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
    tick = 0

    async def refresh(title="🚚 VPS migration", color=None, live=True):
        for msg, pub in ((dm_msg, False), (ch_msg, True)):
            if msg is None:
                continue
            try:
                await msg.edit(embed=migration_embed(session, title, color, public=pub, tick=tick, live=live))
            except discord.HTTPException:
                pass

    start_task = asyncio.create_task(asyncio.to_thread(session.start))
    sent_instructions = False
    outcome = "done"
    try:
        while True:
            tick += 1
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
            await asyncio.sleep(2)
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
        await refresh(title, color, live=False)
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
        await interaction.response.send_message(embed=migration_embed(_migration, public=True, tick=int(time.time())),
                                                ephemeral=True)
    else:
        await reply(interaction, "No migration session is open.")


tree.add_command(migrate_group)


# ---------- /help (interactive) ----------
HELP_TOPICS = [
    ("home", "🏠", "Overview", "What this bot does"),
    ("backup", "📦", "Backups", "/backup - everything in ONE zip file"),
    ("schedule", "⏰", "Auto backups", "/schedule - backup every N hours"),
    ("info", "🖥️", "Servers, status & history", "/servers, /status, /history, /cancel"),
    ("admin", "🛡️", "Admins & access", "Who can do what"),
    ("migrate", "🚚", "VPS migration", "Copy this VPS to another one"),
    ("tips", "💡", "Tips & safety", "Good to know"),
]

LEVEL_BADGE = {"owner": "👑 Owner", "admin": "🛡️ Admin", "member": "👤 Member"}


def help_page(key: str, level: str) -> discord.Embed:
    e = discord.Embed(color=discord.Color.blurple())
    if key == "backup":
        e.title = "📦 Backups"
        e.description = (
            "`/backup` — makes **one complete zip for every server** on this Wings node (named after the server, "
            "no parts) plus one zip for the panel files + Wings config (and the database if set up). "
            "All zips land in the same Gofile folder — download only the ones you need.\n\n"
            "**Options**\n"
            "`only:<server>` — back up just one server (type its name)\n"
            "`servers:False` — panel only • `panel:False` — servers only\n"
            "`level:` — ⚡ no compression (fastest) … 🗜️ maximum (smallest)\n"
            "`mode:` — one zip per server (default) • one zip with everything • old split .tar.gz parts\n\n"
            "**How it works**\n"
            "🗜️ Files are streamed into the zip (permissions, empty folders and symlinks are kept)\n"
            "🧪 The zip is checked and gets a **SHA-256** checksum\n"
            "📁 Uploaded to one password-protected Gofile folder with an **index file**\n"
            "🎞️ Live animated progress in the channel (names hidden) and in your DMs — with a 🛑 **Stop** button\n\n"
            "**Who gets the link + password?** The admin who started it **and every owner**, by DM.")
    elif key == "schedule":
        e.title = "⏰ Auto backups"
        e.description = (
            "`/schedule set hours:2` — backup every N hours (0.5 – 168)\n"
            "`/schedule set hours:6 panel:False` — servers only\n"
            "`/schedule status` — when the next run is\n"
            "`/schedule off` — stop\n\n"
            "The schedule survives restarts. Progress is posted in the channel where you set it; the link and "
            "password go to the admin who set it **and the owners**. If nobody can be reached by DM the run is "
            "skipped.")
    elif key == "info":
        e.title = "🖥️ Servers & status"
        e.description = (
            "`/servers` — lists the servers found on this node (name, state, UUID). Use it to check that the "
            "names are detected.\n"
            "`/status` — uptime, disk, Wings servers, mode, schedule and the last backup (with who "
            "started it).\n"
            "`/history` — the last 10 backups: when, how big, how long, who.\n"
            "`/cancel` — stop the running backup (same as the 🛑 button).\n\n"
            "All of these are for **admins**.")
    elif key == "admin":
        e.title = "🛡️ Admins & access"
        e.description = (
            "**👑 Owners** (IDs in `.env`) — everything, including `/admin add`, `/admin remove` and `/migrate`\n"
            "**🛡️ Admins** — `/backup`, `/cancel`, `/schedule`, `/servers`, `/status`, `/history`, `/admin list`\n"
            "**👤 Members** — `/help`\n\n"
            "`/admin add @user` • `/admin remove @user` (owners) • `/admin list`\n\n"
            "When an admin runs a backup, the details go to **their DM and to every owner's DM**, so owners "
            "always know who made a backup.")
    elif key == "migrate":
        e.title = "🚚 VPS migration (owners)"
        e.description = (
            "`/migrate start` — copy this VPS's data to 1–2 other VPSes\n"
            "`/migrate status` • `/migrate cancel`\n\n"
            "**How it works** (no SSH or passwords)\n"
            "1️⃣ The bot opens a small token-protected server + a temporary Cloudflare tunnel\n"
            "2️⃣ You get **one command per destination** by DM\n"
            "3️⃣ Paste it as **root** on each destination (for example in its sshx terminal)\n"
            "4️⃣ Watch the animated progress bar — everything shuts down when it's done\n\n"
            "Files with the same path on the destination are overwritten.")
    elif key == "tips":
        e.title = "💡 Tips & safety"
        e.description = (
            "🔓 Keep **Direct Messages** open — links and passwords are only sent by DM.\n"
            "🔐 Backups contain secrets (panel `.env`, Wings token). Keep the link and password private.\n"
            "💾 Set `BACKUP_TMP_DIR` to a folder with free space for your biggest server.\n"
            "⚡ Faster zips: `BACKUP_LEVEL=0` (no compression). Smaller zips: `BACKUP_LEVEL=6`.\n"
            "🧹 `BACKUP_EXCLUDE=*.log,cache,node_modules` leaves junk out of the zip.\n"
            "🧪 Check your download: compare its SHA-256 with the `.sha256` file in the Gofile folder.\n"
            "🟥 The bot stays on **Do Not Disturb** — that's normal.\n"
            "🗄️ The panel database is optional; server backups never need it.")
    else:
        e.title = "✨ VPS Backup Bot"
        e.description = (
            "Backs up every **Wings server** into its **own zip** (plus the panel and Wings config) and uploads them "
            "to one password-protected **Gofile** folder — with live animated progress and a Stop button.\n\n"
            "**Quick start**\n"
            "▫️ `/backup` — back everything up now (one zip per server)\n"
            "▫️ `/backup only:<server>` — just one server\n"
            "▫️ `/schedule set hours:3` — do it automatically\n"
            "▫️ `/servers` — see what the bot found\n\n"
            "👇 **Pick a topic from the menu below.**")
    e.set_footer(text=f"Your access: {LEVEL_BADGE.get(level, level)}")
    return e


class HelpSelect(discord.ui.Select):
    def __init__(self, level: str, current: str = "home"):
        self.level = level
        super().__init__(
            placeholder="📖 Choose a topic…",
            options=[discord.SelectOption(label=label, value=key, emoji=emoji, description=desc,
                                          default=(key == current))
                     for key, emoji, label, desc in HELP_TOPICS])

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        for opt in self.options:
            opt.default = opt.value == key
        await interaction.response.edit_message(embed=help_page(key, self.level), view=self.view)


class HelpView(discord.ui.View):
    def __init__(self, level: str):
        super().__init__(timeout=180)
        self.message: discord.Message | None = None
        self.add_item(HelpSelect(level))

    async def on_timeout(self):
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


@tree.command(name="help", description="Show what this bot can do")
async def help_command(interaction: discord.Interaction):
    level = access_level(interaction.user.id)
    frames = ["✨ Opening help", "✨ Opening help .", "✨ Opening help . .", "✨ Opening help . . ."]
    await interaction.response.send_message(embed=discord.Embed(title=frames[0], color=pulse(0)), ephemeral=True)
    for i, f in enumerate(frames[1:], 1):
        await asyncio.sleep(0.4)
        try:
            await interaction.edit_original_response(embed=discord.Embed(title=f, color=pulse(i)))
        except discord.HTTPException:
            break
    view = HelpView(level)
    view.message = await interaction.edit_original_response(embed=help_page("home", level), view=view)


@tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    log.exception("command error", exc_info=error)
    try:
        await reply(interaction, f"❌ Something went wrong: `{str(error)[:300]}`")
    except discord.HTTPException:
        pass


@client.event
async def on_ready():
    await set_presence()
    log.info("Logged in as %s (status: Do Not Disturb)", client.user)


if __name__ == "__main__":
    if not C.TOKEN or not C.OWNER_IDS:
        raise SystemExit("DISCORD_TOKEN and OWNER_IDS must be set in .env (run install.sh).")
    webpanel.ensure_admin_interactive()      # first start in a terminal: asks for the website admin login
    client.run(C.TOKEN)
