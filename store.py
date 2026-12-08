"""Tiny JSON file that remembers admins, the auto-backup schedule and the last backup."""
import json
import os
import tempfile
import threading
import time
from pathlib import Path


class Store:
    def __init__(self, path, owners):
        self.path = Path(path)
        self.owners = set(owners)
        self._lock = threading.Lock()
        self.data = {"admins": [], "schedule": None, "last_backup": None, "history": []}
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text())
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (ValueError, OSError):
                pass

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent)
            try:
                with os.fdopen(fd, "w") as f:
                    json.dump(self.data, f, indent=2)
                os.chmod(tmp, 0o600)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise

    # ---- permissions ----
    def is_owner(self, uid: int) -> bool:
        return uid in self.owners

    def is_admin(self, uid: int) -> bool:
        return uid in self.owners or uid in self.data["admins"]

    def admins(self) -> list[int]:
        return list(self.data["admins"])

    def add_admin(self, uid: int) -> bool:
        if uid in self.owners or uid in self.data["admins"]:
            return False
        self.data["admins"].append(uid)
        self.save()
        return True

    def remove_admin(self, uid: int) -> bool:
        if uid not in self.data["admins"]:
            return False
        self.data["admins"].remove(uid)
        self.save()
        return True

    # ---- schedule ----
    def schedule(self):
        return self.data.get("schedule")

    def set_schedule(self, hours: float, channel_id: int, user_id: int, include_servers: bool,
                     include_panel: bool = True) -> dict:
        self.data["schedule"] = {
            "hours": hours,
            "channel_id": channel_id,
            "user_id": user_id,
            "include_servers": include_servers,
            "include_panel": include_panel,
            "next_run": time.time() + hours * 3600,
        }
        self.save()
        return self.data["schedule"]

    def clear_schedule(self) -> bool:
        had = self.data.get("schedule") is not None
        self.data["schedule"] = None
        self.save()
        return had

    def bump_schedule(self, now: float | None = None) -> None:
        """Move next_run forward by one interval (never into the past)."""
        s = self.data.get("schedule")
        if not s:
            return
        now = time.time() if now is None else now
        nxt = s["next_run"] + s["hours"] * 3600
        if nxt <= now:
            nxt = now + s["hours"] * 3600
        s["next_run"] = nxt
        self.save()

    # ---- last backup ----
    def record_backup(self, info: dict) -> None:
        self.data["last_backup"] = info
        hist = self.data.setdefault("history", [])
        hist.append(info)              # never holds links or passwords - only who/when/how big
        del hist[:-20]                 # keep the last 20 runs
        self.save()

    def history(self) -> list[dict]:
        return list(self.data.get("history") or [])
