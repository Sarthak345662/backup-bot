"""CPU limit + overload protection for backups.

1. CPU LIMIT  (CPU_LIMIT, default 20): the whole backup (zip threads + tar/pigz/gzip/mysqldump children)
   may use at most that many percent of the VPS CPU on average. It is enforced with a duty cycle: when the
   backup used more than its share, everything is paused for a moment (threads wait, child processes get
   SIGSTOP) and continues (SIGCONT) as soon as it is back under the limit. The backup also runs at a low
   "nice" priority and idle disk priority, so game servers always win.

2. OVERLOAD PROTECTION (GUARD_*): the VPS is watched every second. If the CPU stays above GUARD_CPU_MAX %
   or free RAM falls below GUARD_RAM_MIN %, the backup is PAUSED (nothing is lost) and it CONTINUES by
   itself after the VPS has been calm for GUARD_RESUME_SECONDS. If the VPS stays overloaded longer than
   GUARD_MAX_PAUSE_MIN minutes the backup is stopped.
"""
from __future__ import annotations

import contextlib
import logging
import os
import threading
import time

import config as C

try:
    import psutil
except ImportError:           # the installer adds it; without it the backup still runs, just unguarded
    psutil = None

log = logging.getLogger("backup-bot.guard")

BACKUP_PROCS = {"tar", "pigz", "gzip", "du", "mysql", "mysqldump", "mariadb-dump", "mariadb", "sha256sum",
                "zip", "xz", "bzip2", "zstd"}
TICK = 0.1

_active: "Guard | None" = None
_tl = threading.local()


def checkpoint(prog=None) -> None:
    """Call this often from CPU-heavy loops. Blocks while the guard says 'wait'."""
    g = _active
    if g is None:
        return
    if not getattr(_tl, "niced", False):
        _tl.niced = True
        try:
            os.setpriority(os.PRIO_PROCESS, threading.get_native_id(), 10)
        except (OSError, AttributeError):
            pass
    while not g.run_ok.wait(0.2):
        if prog is not None and prog.cancel.is_set():
            return


class Guard:
    def __init__(self, prog):
        self.prog = prog
        self.ncpu = os.cpu_count() or 1
        self.allowed = max(0.03, self.ncpu * C.CPU_LIMIT / 100.0)        # cores the backup may use
        self.run_ok = threading.Event()
        self.run_ok.set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stopped: dict[int, "psutil.Process"] = {}
        self.cpu = 0.0
        self.ram_free = 100.0
        self.load = 0.0
        self._bad = 0
        self._calm_since: float | None = None
        self.danger = False
        self.danger_since = 0.0
        self.reason = ""
        self._niced: set[int] = set()

    # ---------- lifecycle ----------
    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="cpu-guard", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=3)
        self._release()
        self.prog.guard_state, self.prog.guard_note = "ok", ""

    # ---------- measuring ----------
    def _kids(self, me) -> list:
        out = []
        try:
            for ch in me.children(recursive=True):
                try:
                    if ch.name() in BACKUP_PROCS:
                        out.append(ch)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        return out

    def _total(self, me, kids) -> float:
        t = me.cpu_times()
        total = t.user + t.system + getattr(t, "children_user", 0.0) + getattr(t, "children_system", 0.0)
        for k in kids:
            try:
                kt = k.cpu_times()
                total += kt.user + kt.system
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return total

    def _lower_priority(self, kids) -> None:
        for k in kids:
            if k.pid in self._niced:
                continue
            self._niced.add(k.pid)
            try:
                k.nice(10)
                if hasattr(psutil, "IOPRIO_CLASS_IDLE"):
                    k.ionice(psutil.IOPRIO_CLASS_IDLE)
            except Exception:
                pass

    def _sample(self) -> None:
        self.cpu = psutil.cpu_percent(interval=None)
        vm = psutil.virtual_memory()
        self.ram_free = vm.available * 100.0 / max(1, vm.total)
        try:
            self.load = os.getloadavg()[0] / self.ncpu
        except OSError:
            self.load = 0.0
        now = time.monotonic()
        bad = []
        if self.cpu >= C.GUARD_CPU_MAX:
            bad.append(f"CPU {self.cpu:.0f}%")
        if self.ram_free <= C.GUARD_RAM_MIN:
            bad.append(f"free RAM {self.ram_free:.0f}%")
        if C.GUARD_LOAD_MAX and self.load >= C.GUARD_LOAD_MAX:
            bad.append(f"load {self.load:.1f}/core")
        calm = (self.cpu < C.GUARD_CPU_MAX - 10 and self.ram_free > C.GUARD_RAM_MIN + 5
                and not (C.GUARD_LOAD_MAX and self.load >= C.GUARD_LOAD_MAX * 0.8))
        if not self.danger:
            self._bad = self._bad + 1 if bad else 0
            if self._bad >= 3:                       # 3 seconds in a row = real overload, not a blip
                self.danger, self.danger_since, self.reason = True, now, ", ".join(bad)
                self._calm_since = None
                log.warning("VPS overloaded (%s) - backup PAUSED", self.reason)
        else:
            if bad:
                self.reason = ", ".join(bad)
            if calm:
                self._calm_since = self._calm_since or now
                if now - self._calm_since >= C.GUARD_RESUME_SECONDS:
                    self.danger, self._bad = False, 0
                    log.info("VPS calm again - backup RESUMED (paused %d s)", now - self.danger_since)
            else:
                self._calm_since = None
            limit = C.GUARD_MAX_PAUSE_MIN * 60
            if limit and now - self.danger_since > limit and not self.prog.cancel.is_set():
                self.prog.abort_reason = (f"the VPS stayed overloaded ({self.reason}) for more than "
                                          f"{C.GUARD_MAX_PAUSE_MIN} minutes")
                self.prog.cancel.set()

    # ---------- pause / continue ----------
    def _apply(self, paused: bool, kids=()) -> None:
        if paused:
            self.run_ok.clear()
            for k in kids:
                if k.pid not in self.stopped:
                    try:
                        k.suspend()
                        self.stopped[k.pid] = k
                    except Exception:
                        pass
        else:
            self.run_ok.set()
            self._release()

    def _release(self) -> None:
        self.run_ok.set()
        for pid, k in list(self.stopped.items()):
            try:
                k.resume()
            except Exception:
                pass
            self.stopped.pop(pid, None)

    def _publish(self, throttled: bool) -> None:
        p = self.prog
        if self.danger:
            mins = int((time.monotonic() - self.danger_since) // 60)
            p.guard_state = "paused"
            p.guard_note = (f"Paused: the VPS is overloaded ({self.reason}). The backup continues by itself "
                            f"when it is calm" + (f" (waiting {mins} min)" if mins else "") + ".")
        else:
            p.guard_state = "limited" if C.CPU_LIMIT < 100 else "ok"
            p.guard_note = f"CPU limit {C.CPU_LIMIT}%" if C.CPU_LIMIT < 100 else ""
        p.guard_cpu, p.guard_ram = round(self.cpu), round(self.ram_free)

    def _loop(self) -> None:
        me = psutil.Process()
        kids: list = []
        psutil.cpu_percent(interval=None)
        last_total, last_t = self._total(me, kids), time.monotonic()
        debt = 0.0
        next_kids = next_sys = 0.0
        while not self._stop.wait(TICK):
            try:
                now = time.monotonic()
                if self.prog.cancel.is_set():            # Stop pressed: let everything run so it can end
                    self._apply(False)
                    self.prog.guard_state, self.prog.guard_note = "ok", ""
                    continue
                if now >= next_kids:
                    kids, next_kids = self._kids(me), now + 1.0
                    self._lower_priority(kids)
                total, dt = self._total(me, kids), now - last_t
                delta = max(0.0, total - last_total)
                last_total, last_t = total, now
                if C.CPU_LIMIT < 100:
                    debt = min(self.allowed * 2, max(0.0, debt + delta - self.allowed * dt))
                if now >= next_sys:
                    self._sample()
                    next_sys = now + 1.0
                    self._publish(debt > 0)
                self._apply(self.danger or debt > 0, kids)
            except Exception:
                log.exception("cpu guard error")


@contextlib.contextmanager
def session(prog):
    """Wrap a whole backup run:  with cpuguard.session(prog): ..."""
    global _active
    if psutil is None or not C.GUARD_ENABLED:
        if psutil is None:
            log.warning("psutil is not installed - CPU limit and overload protection are OFF "
                        "(run: ./venv/bin/pip install psutil)")
        yield None
        return
    g = Guard(prog)
    _active = g
    g.start()
    try:
        yield g
    finally:
        _active = None
        g.stop()
