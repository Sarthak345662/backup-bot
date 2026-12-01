"""Find the servers running on this Wings node - WITHOUT needing the panel database.

Where the information comes from (best first):
  1. Wings' own local API (`GET /api/servers`, authenticated with the node token from
     config.yml) -> gives the real server NAME and its state (running/offline...).
  2. The panel database (only if DB_PASS is configured) -> fills in names the API could not.
  3. The volume folders on disk (one folder per server UUID) -> the authoritative list of
     servers that really live on this node. If no name source works, the UUID is used.
"""
import re
import subprocess
from pathlib import Path

import requests

import config as C

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


# ---------- Wings config.yml ----------
def read_wings_config() -> dict:
    """Parse <WINGS_CONFIG_DIR>/config.yml. Returns {} if it is missing or unreadable."""
    path = Path(C.WINGS_CONFIG_DIR) / "config.yml"
    try:
        text = path.read_text()
    except OSError:
        return {}
    try:
        import yaml
        data = yaml.safe_load(text)
        return data if isinstance(data, dict) else {}
    except Exception:
        pass
    # tiny fallback parser (only the keys we need) in case PyYAML is not installed
    cfg: dict = {"api": {}, "system": {}}
    section = None
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        key, _, val = raw.strip().partition(":")
        val = val.strip().strip("'\"")
        if indent == 0:
            section = key if key in ("api", "system") else None
            if key == "token":
                cfg["token"] = val
        elif section == "api" and indent == 2 and key in ("host", "port"):
            cfg["api"][key] = val
        elif section == "api" and key == "enabled":
            cfg["api"].setdefault("ssl", {})["enabled"] = val.lower() == "true"
        elif section == "system" and indent == 2 and key == "data":
            cfg["system"]["data"] = val
    return cfg


def volumes_dir() -> Path:
    """Folder that holds one directory per server (WINGS_VOLUMES_DIR, else system.data)."""
    if C.WINGS_VOLUMES_DIR_SET:
        return Path(C.WINGS_VOLUMES_DIR)
    data = (read_wings_config().get("system") or {}).get("data")
    return Path(data) if data else Path(C.WINGS_VOLUMES_DIR)


# ---------- name sources ----------
def names_from_wings_api(timeout: int = 15) -> dict[str, dict]:
    """{uuid: {"name": str, "state": str}} from Wings' local API. Raises on failure."""
    cfg = read_wings_config()
    token = cfg.get("token")
    if not token:
        raise RuntimeError(f"no node token found in {C.WINGS_CONFIG_DIR}/config.yml")
    api = cfg.get("api") or {}
    ssl_on = bool((api.get("ssl") or {}).get("enabled"))
    port = int(api.get("port") or 8080)
    url = f"{'https' if ssl_on else 'http'}://127.0.0.1:{port}/api/servers"

    if ssl_on:  # certificate is issued for a domain, not 127.0.0.1
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    r = requests.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                     timeout=timeout, verify=not ssl_on)
    r.raise_for_status()
    items = r.json()
    if isinstance(items, dict):  # some versions wrap the list
        items = items.get("data", [])
    out: dict[str, dict] = {}
    for it in items:
        conf = it.get("configuration") or {}
        uuid = conf.get("uuid") or it.get("uuid")
        if not uuid:
            continue
        name = ((conf.get("meta") or {}).get("name") or it.get("name") or "").strip()
        out[uuid.lower()] = {"name": name, "state": str(it.get("state") or "unknown")}
    return out


def names_from_db() -> dict[str, dict]:
    """{uuid: {"name": str}} from the panel database. Raises on failure / when DB is not configured."""
    if not C.DB_ENABLED:
        raise RuntimeError("panel database not configured")
    res = subprocess.run(
        ["mysql", "-h", C.DB_HOST, "-u", C.DB_USER, "-N", "-B", C.DB_NAME,
         "-e", "SELECT uuid, name FROM servers"],
        capture_output=True, text=True, env={**__import__("os").environ, "MYSQL_PWD": C.DB_PASS},
        check=True, timeout=60,
    )
    out = {}
    for line in res.stdout.splitlines():
        uuid, _, name = line.partition("\t")
        if uuid:
            out[uuid.strip().lower()] = {"name": name.strip()}
    return out


# ---------- the combined list ----------
def discover_servers() -> tuple[list[dict], list[str]]:
    """Return ([{"uuid", "name", "named", "state", "path"}], notes) for every server folder on this node."""
    notes: list[str] = []
    vol = volumes_dir()
    if not vol.is_dir():
        return [], [f"Wings volumes folder not found: {vol}"]

    try:
        found = sorted(d for d in vol.iterdir() if d.is_dir() and UUID_RE.fullmatch(d.name))
    except OSError as e:
        return [], [f"Could not read {vol} ({e})"]

    api: dict[str, dict] = {}
    db: dict[str, dict] = {}
    try:
        api = names_from_wings_api()
    except Exception as e:
        notes.append(f"Wings API not reachable ({str(e)[:80]})")
    if C.DB_ENABLED and (not api or any(not api.get(d.name.lower(), {}).get("name") for d in found)):
        try:
            db = names_from_db()
        except Exception as e:
            notes.append(f"Panel database not used ({str(e)[:80]})")

    servers = []
    unnamed = 0
    for d in found:
        key = d.name.lower()
        name = (api.get(key, {}).get("name") or db.get(key, {}).get("name") or "").strip()
        named = bool(name)
        if not named:
            unnamed += 1
            name = f"unnamed-{d.name[:8]}"
        servers.append({
            "uuid": d.name,
            "name": name,
            "named": named,
            "state": api.get(key, {}).get("state", "unknown"),
            "path": str(d),
        })
    if unnamed:
        notes.append(f"{unnamed} server(s) have no readable name - they are named by UUID")
    return servers, notes
