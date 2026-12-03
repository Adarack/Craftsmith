"""Settings you can change in the UI (kept in Craftsmith's database), with defaults from the environment."""
import copy, re, threading

import config, store

_lock = threading.Lock()

DEFAULTS = {
    # "own": Craftsmith uses a backup config of its own (named backup_name, created once per server in
    # Crafty's web UI by an admin), so its backups don't push out your scheduled ones; servers without
    # one use the default. "default": Crafty's default backup config (or CRAFTY_BACKUP_NAME when set)
    "backup_mode": "default" if config.CRAFTY_BACKUP_NAME else "own",
    "backup_name": "Craftsmith",
    "backup_keep": 3,
    # in-game countdown before a running server stops (0 = off). {time} becomes "1 minute" etc.
    "warn_seconds": 60,
    "warn_message": "Restarting in {time} for updates",
    # proxies have no built-in broadcast command; when this is empty the countdown goes to the
    # backend servers instead. Use {msg} for the message, e.g. "alert {msg}".
    "warn_proxy_command": "",
    "notify_jobs": True,  # post job results to DISCORD_WEBHOOK_URL
    "keep_rollbacks": config.KEEP_ROLLBACKS,
    "config_snapshot_mb": 50,
    "download_cache_hours": 24,  # reuse a downloaded jar for this long (0 = no cache)  # copy a plugin's settings folder into the rollback when it's at most this big
    # rehearsals: a Crafty server Craftsmith may overwrite with a copy of another (empty = off)
    "sandbox_server": "",
    # plugins left out of a rehearsal copy (they'd reach the outside world), plus whatever needs them
    "sandbox_skip": "DiscordSRV, EssentialsDiscord, EssentialsDiscordLink, Votifier, NuVotifier, Plan, BlueMap, dynmap, squaremap, Pl3xMap",
    "require_rehearsal": False,  # a Minecraft version change needs a passed rehearsal (last 14 days) first
    "recheck_minutes": 10,  # read the log again this long after a start (0 = off)
    "pin_update_url": False,  # point Crafty's Update button at each new build Craftsmith installs
    "schedule": {"enabled": False, "time": "04:00", "when_empty": True, "window_minutes": 120},
}


def get():
    s = copy.deepcopy(DEFAULTS)
    saved = store.kv_get("settings", {}) or {}
    for k, v in saved.items():
        if k == "schedule" and isinstance(v, dict):
            s["schedule"].update({kk: vv for kk, vv in v.items() if kk in s["schedule"]})
        elif k in s:
            s[k] = v
    return s


def _check(k, v):
    d = DEFAULTS[k]
    if isinstance(d, bool):
        return bool(v)
    if isinstance(d, int):
        v = int(v)
        lo, hi = {"backup_keep": (1, 100), "warn_seconds": (0, 900), "keep_rollbacks": (1, 100),
                  "config_snapshot_mb": (0, 2048), "download_cache_hours": (0, 720),
                  "recheck_minutes": (0, 1440)}.get(k, (0, 10 ** 6))
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be between {lo} and {hi}")
        return v
    if k == "backup_mode":
        if v not in ("own", "default"):
            raise ValueError("backup_mode must be own or default")
        return v
    v = str(v)
    if k == "backup_name" and len(v.strip()) < 3:
        raise ValueError("the backup name needs at least 3 characters (Crafty's rule)")
    if k == "sandbox_server" and v and not re.fullmatch(r"[a-z0-9-]{8,64}", v):
        raise ValueError("sandbox_server must be a Crafty server id")
    if k == "warn_proxy_command" and v and "{msg}" not in v:
        raise ValueError("the proxy command needs {msg} where the message goes")
    return v.strip() if k != "warn_message" else v


def update(patch):
    if not isinstance(patch, dict):
        raise ValueError("settings must be an object")
    with _lock:
        saved = store.kv_get("settings", {}) or {}
        for k, v in patch.items():
            if k == "schedule":
                sch = dict(get()["schedule"])
                for kk, vv in (v or {}).items():
                    if kk == "enabled" or kk == "when_empty":
                        sch[kk] = bool(vv)
                    elif kk == "time":
                        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(vv)):
                            raise ValueError("time must be HH:MM (24-hour)")
                        sch[kk] = str(vv)
                    elif kk == "window_minutes":
                        vv = int(vv)
                        if not 5 <= vv <= 1440:
                            raise ValueError("the window must be 5 to 1440 minutes")
                        sch[kk] = vv
                saved["schedule"] = sch
            elif k in DEFAULTS:
                saved[k] = _check(k, v)
            else:
                raise ValueError(f"unknown setting {k}")
        store.kv_set("settings", saved)
    return get()
