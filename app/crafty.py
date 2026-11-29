"""Crafty Controller 4 API client (v2 API)."""
import json, time

import config, net


class CraftyError(Exception):
    pass


def _ctx():
    return None if config.CRAFTY_VERIFY_TLS else net.insecure_context()


def _call(method, path, body=None):
    if not config.CRAFTY_URL or not config.CRAFTY_TOKEN:
        raise CraftyError("CRAFTY_URL and CRAFTY_TOKEN are not set")
    url = config.CRAFTY_URL + "/api/v2" + path
    try:
        r = net.request(url, method, body, {"Authorization": "Bearer " + config.CRAFTY_TOKEN},
                        timeout=30, context=_ctx())
    except net.HttpError as e:
        raise CraftyError(str(e)) from None
    # most endpoints wrap results in {"status", "data"}; the backup ones return bare JSON
    if isinstance(r, dict) and "status" in r:
        if r["status"] != "ok":
            raise CraftyError(f"{method} {path}: {r.get('error')} {r.get('error_data', '')}")
        return r.get("data")
    return r


def configured():
    return bool(config.CRAFTY_URL and config.CRAFTY_TOKEN)


def servers():
    return _call("GET", "/servers") or []


def server(sid):
    return _call("GET", f"/servers/{sid}")


def stats(sid):
    return _call("GET", f"/servers/{sid}/stats") or {}


def is_running(sid):
    return bool(stats(sid).get("running"))


def action(sid, name, action_id=None):
    path = f"/servers/{sid}/action/{name}" + (f"/{action_id}" if action_id else "")
    return _call("POST", path)


def backups(sid):
    r = _call("GET", f"/servers/{sid}/backups") or []
    return list(r.values()) if isinstance(r, dict) else r  # {backup_id: config}


def backup_files(sid, bid):
    r = _call("GET", f"/servers/{sid}/backups/backup/{bid}/files") or []
    return r.get("backups", []) if isinstance(r, dict) else r  # {"total", "backups": [paths]}


def restore_backup(sid, bid, filename):
    return _call("POST", f"/servers/{sid}/backups/backup/{bid}", {"filename": filename, "inPlace": True})


def pick_backup(sid):
    confs = backups(sid)
    if not confs:
        return None
    if config.CRAFTY_BACKUP_NAME:
        for c in confs:
            if c.get("backup_name") == config.CRAFTY_BACKUP_NAME:
                return c
    for c in confs:
        if c.get("default"):
            return c
    return confs[0]


def _backup_state(sid):
    s = server(sid) or {}
    return bool((s.get("status") or {}).get("backing_up")), (s.get("status") or {}).get("last_backup")


def run_backup(sid, log=print):
    """Run Crafty's backup and wait for it. Returns (backup_id, new zip file name or None)."""
    conf = pick_backup(sid)
    if not conf:
        raise CraftyError("this server has no backup configured in Crafty")
    bid = conf["backup_id"]
    if conf.get("shutdown"):
        # Crafty 4.11 crashes the backup thread on this path (self.was_running is never set)
        raise CraftyError(f"backup '{conf.get('backup_name')}' has 'shutdown during backup' on; "
                          "Crafty's backup thread crashes with it. Turn it off in Crafty")
    before = {str(f) for f in backup_files(sid, bid)}
    log(f"Running Crafty backup '{conf.get('backup_name')}'")
    action(sid, "backup_server", bid)
    t0 = time.time()
    started = False
    while time.time() - t0 < config.BACKUP_TIMEOUT:
        time.sleep(3)
        busy, _ = _backup_state(sid)
        if busy:
            started = True
            continue
        new = [str(f) for f in backup_files(sid, bid)]
        added = [f for f in new if f not in before]
        if added:
            name = sorted(added)[-1].rsplit("/", 1)[-1]
            log(f"Backup done: {name}")
            return bid, name
        if started or time.time() - t0 > 90:
            raise CraftyError("Crafty's backup finished without a new backup file (see Crafty's log)")
    raise CraftyError(f"backup did not finish within {config.BACKUP_TIMEOUT}s")


def wait_running(sid, want, timeout, log=print):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            if is_running(sid) == want:
                return True
        except CraftyError as e:
            log(f"stats: {e}")
        time.sleep(3)
    return False


def stop(sid, log=print):
    if not is_running(sid):
        return False
    log("Stopping the server")
    action(sid, "stop_server")
    if not wait_running(sid, False, config.STOP_TIMEOUT, log):
        raise CraftyError(f"server did not stop within {config.STOP_TIMEOUT}s")
    time.sleep(3)  # let the JVM let go of the files
    return True


def start(sid, log=print):
    log("Starting the server")
    action(sid, "start_server")
