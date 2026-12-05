"""The server panel: Crafty Controller 4 (v2 API) here, or AMP when PANEL=amp (see the end of this file)."""
import json, os, random, shutil, time, zipfile

import config, net, settings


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
    # most endpoints wrap results in {"status": "ok"|"error", "data"}; the backup ones return
    # bare JSON, and a backup config has its own "status" field (a JSON string)
    if isinstance(r, dict) and r.get("status") in ("ok", "error"):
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


def players(sid):
    """Players online (0 when the server is stopped)."""
    st = stats(sid)
    return int(st.get("online") or 0) if st.get("running") else 0


def command(sid, text):
    """Type a command into the server's console (needs the Commands permission)."""
    return _call("POST", f"/servers/{sid}/stdin", text)


def set_update_url(sid, url):
    """Point Crafty's Update button for a server at a URL (needs the Config permission)."""
    try:
        return _call("PATCH", f"/servers/{sid}", {"executable_update_url": url})
    except CraftyError as e:
        if "403" in str(e) or "NOT_AUTHORIZED" in str(e):
            raise CraftyError("Craftsmith's Crafty account needs the Config permission on this server "
                              "(Crafty → Roles → the Craftsmith role) to change the Update button") from None
        raise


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


def own_backup_status(sid):
    """Craftsmith's own backup config on this server: (config or None, problem or None)."""
    name = settings.get()["backup_name"]
    mine = next((c for c in backups(sid) if c.get("backup_name") == name), None)
    if not mine:
        return None, f"no backup config named '{name}' yet"
    if not (mine.get("backup_location") or "").strip():
        # Crafty only sets a folder when an admin creates the config; without one it writes the
        # zips inside its own container, where they're lost when the container is recreated
        return None, f"'{name}' has no backup folder; delete it and create it again in Crafty as an admin"
    return mine, None


def _own_backup(sid, log, sync=True):
    """Craftsmith's own backup config, so its backups only replace each other and never push out your
    scheduled ones. Crafty only gives a config a proper folder when an admin creates it in Crafty's web
    UI (an API key without superuser rights gets an empty folder), so Craftsmith uses it but doesn't
    create it. It keeps its "max backups" at the number set in Settings."""
    mine, problem = own_backup_status(sid)
    if problem:
        raise CraftyError(problem)
    keep = int(settings.get()["backup_keep"])
    if sync and int(mine.get("max_backups") or 0) != keep:
        try:
            _call("PATCH", f"/servers/{sid}/backups/backup/{mine['backup_id']}", {"max_backups": keep})
            mine["max_backups"] = keep
            log(f"Backup config '{mine['backup_name']}' now keeps {keep}")
        except CraftyError as e:
            log(f"Couldn't change how many backups '{mine['backup_name']}' keeps: {e}")
    return mine


def pick_backup(sid, log=print, create=True):
    """The backup config Craftsmith uses. create=False only looks (changes nothing in Crafty)."""
    if settings.get()["backup_mode"] == "own":
        try:
            return _own_backup(sid, log, sync=create)
        except CraftyError as e:
            if create:
                log(f"Not using Craftsmith's own backup config ({e}); using Crafty's default backup instead")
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


def backup_status(sid, bid):
    """Crafty's own status for a backup config: "Standby" or "Failed" (it never says "running")."""
    try:
        r = _call("GET", f"/servers/{sid}/backups/backup/{bid}") or {}
        return json.loads(r.get("status") or "{}")
    except (CraftyError, ValueError):
        return {}


def _zip_complete(path):
    """A zip is finished once its central directory is written."""
    try:
        with zipfile.ZipFile(path) as z:
            return len(z.namelist()) > 0
    except (OSError, zipfile.BadZipFile):
        return False


def _visible(path):
    """Whether Craftsmith can see this folder: it exists, or (a config's first backup) it would be
    created inside a mounted folder."""
    if not os.path.isabs(path):
        return False
    if os.path.isdir(path):
        return True
    p = path
    while p not in ("/", "") and not os.path.isdir(p):
        p = os.path.dirname(p)
    while p not in ("/", ""):
        if os.path.ismount(p):
            return True
        p = os.path.dirname(p)
    return False


def _zip_path(conf, f):
    """A backup file as Crafty lists it (absolute, or relative to the config's folder) -> path here."""
    f = str(f)
    if not os.path.isabs(f):
        f = os.path.join(conf.get("backup_location") or "", f)
    return config.map_path(f)


def _newest_size(conf, files):
    for f in sorted((str(x) for x in files), key=os.path.basename, reverse=True):
        try:
            return os.path.getsize(_zip_path(conf, f))
        except OSError:
            continue
    return 0


def _expected_size(sid, conf, before):
    """Estimated size of the new zip, for the progress bar: this config's newest earlier backup, or
    on its first run the newest backup from the server's other configs (the same world, so a
    similar size)."""
    size = _newest_size(conf, before)
    if size:
        return size
    try:
        for other in backups(sid):
            if other.get("backup_id") != conf["backup_id"]:
                size = _newest_size(other, backup_files(sid, other["backup_id"]))
                if size:
                    return size
    except CraftyError:
        pass
    return 0


def run_backup(sid, log=print, progress=None):
    """Run Crafty's backup and wait until the new zip is complete. Returns (backup_id, file name).

    Crafty 4.11 doesn't flag zip backups as running (status.backing_up stays false) and writes the
    zip under its final name, so completion is judged from the file itself. That needs Crafty's
    backups folder mounted here (read-only is enough) at the path Crafty reports."""
    conf = pick_backup(sid, log)
    if not conf:
        raise CraftyError("this server has no backup configured in Crafty")
    bid = conf["backup_id"]
    if conf.get("backup_type", "zip_vault") != "zip_vault":
        raise CraftyError(f"backup '{conf.get('backup_name')}' is a {conf.get('backup_type')} backup; "
                          "Craftsmith can only wait for zip backups")
    if conf.get("shutdown"):
        # Crafty 4.11 crashes the backup thread on this path (self.was_running is never set)
        raise CraftyError(f"backup '{conf.get('backup_name')}' has 'shutdown during backup' on; "
                          "Crafty's backup thread crashes with it. Turn it off in Crafty")
    loc = config.map_path(os.path.join(conf.get("backup_location") or "", bid))
    if not _visible(loc):
        raise CraftyError(f"Crafty's backup folder {loc} isn't mounted in this container, so Craftsmith "
                          "can't tell when the backup has finished. Mount Crafty's backups folder there (read-only)")
    before = {str(f) for f in backup_files(sid, bid)}
    expected = _expected_size(sid, conf, before)
    try:
        free = shutil.disk_usage(loc).free
    except OSError:
        free = None
    if expected and free is not None and expected * 1.1 > free:
        raise CraftyError(f"not enough room for the backup: it should be about {expected / 2**30:.1f} GB and "
                          f"the backup disk has {free / 2**30:.1f} GB free")
    # Crafty keeps a config's last status ("Failed" + message) until its next failure, so only a
    # status that changed after this backup started counts
    stale = backup_status(sid, bid)
    log(f"Running Crafty backup '{conf.get('backup_name')}'")
    action(sid, "backup_server", bid)
    t0 = time.time()
    last_size, stable = -1, 0
    while time.time() - t0 < config.BACKUP_TIMEOUT:
        time.sleep(5)
        st = backup_status(sid, bid)
        if st.get("status") == "Failed" and st != stale:
            raise CraftyError(f"Crafty's backup failed: {st.get('message', '')}")
        added = sorted(str(f) for f in backup_files(sid, bid) if str(f) not in before)
        if not added:
            if time.time() - t0 > 120:
                raise CraftyError("Crafty didn't start writing a backup within 2 minutes (see Crafty's log)")
            continue
        path = _zip_path(conf, added[-1])
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        stable = stable + 1 if size == last_size else 0
        last_size = size
        if progress and expected:
            progress(min(0.98, size / expected))
        if stable >= 1 and _zip_complete(path):
            log(f"Backup done: {os.path.basename(path)} ({size / 1048576:.0f} MB)")
            log(verify_zip(path))
            return bid, os.path.basename(path)
    raise CraftyError(f"backup did not finish within {config.BACKUP_TIMEOUT}s")


def verify_zip(path, sample=25, max_member=64 * 2**20):
    """Check a finished backup can be read back: the file list, then a CRC check of every level.dat and
    of a random sample of other files. Raises CraftyError when something doesn't read back."""
    try:
        with zipfile.ZipFile(path) as z:
            infos = [i for i in z.infolist() if not i.is_dir()]
            if not infos:
                raise CraftyError(f"the backup {os.path.basename(path)} is empty")
            levels = [i for i in infos if i.filename.endswith("level.dat")]
            pool = [i for i in infos if i.file_size <= max_member and i not in levels]
            picks = levels + random.sample(pool, min(sample, len(pool)))
            for i in picks:
                with z.open(i) as f:  # reading to the end checks the CRC
                    while f.read(1 << 20):
                        pass
    except (zipfile.BadZipFile, OSError, RuntimeError, zipfile.LargeZipFile) as e:
        raise CraftyError(f"the backup {os.path.basename(path)} doesn't read back: {e}") from None
    world = f"{len(levels)} level.dat" if levels else "no level.dat (no world in it?)"
    return f"Backup checked: {len(infos)} files listed, {world} and {len(picks) - len(levels)} other files read back OK"


def wait_running(sid, want, timeout, log=print, tick=None):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if tick:
            tick(time.time() - t0)
        try:
            if is_running(sid) == want:
                return True
        except CraftyError as e:
            log(f"stats: {e}")
        time.sleep(3)
    return False


def stop(sid, log=print, progress=None):
    """progress(fraction) is called while waiting (estimated: a stop usually takes ~20s)."""
    if not is_running(sid):
        return False
    log("Stopping the server")
    action(sid, "stop_server")
    tick = (lambda t: progress(min(0.95, t / 20))) if progress else None
    if not wait_running(sid, False, config.STOP_TIMEOUT, log, tick):
        raise CraftyError(f"server did not stop within {config.STOP_TIMEOUT}s")
    time.sleep(3)  # let the JVM let go of the files
    return True


def start(sid, log=print):
    log("Starting the server")
    action(sid, "start_server")


# With PANEL=amp the functions above are replaced by AMP's (amp.py), so every caller of crafty.* works
# with either panel. CraftyError stays the one error type.
def _use(mod):
    for n in mod.EXPORTS:
        globals()[n] = getattr(mod, n)


if config.PANEL == "amp":
    import amp  # noqa: F401  amp.py calls _use() once it has loaded, whichever module was imported first
