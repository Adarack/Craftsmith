"""What Craftsmith keeps on disk (rollback copies, removed add-ons, archives, leftovers) and cleaning it up,
plus deleting a removed add-on for good, with or without its settings folder."""
import calendar, datetime, os, shutil, time, zipfile

import config, crafty, dlcache, inventory, planner, settings, store

AREAS = ("rollback", "disabled", "archive", "file-history", "staging")


def _size(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def usage(names):
    """{area: {"bytes", "servers": [{id, name, bytes, count}]}} for Craftsmith's data folder."""
    out = {}
    for area in AREAS:
        base = os.path.join(config.DATA_DIR, area)
        rows, total = [], 0
        if os.path.isdir(base):
            if area == "staging":
                total = _size(base)
            else:
                for sid in sorted(os.listdir(base)):
                    p = os.path.join(base, sid)
                    if not os.path.isdir(p):
                        continue
                    b = _size(p)
                    total += b
                    rows.append({"id": sid, "name": names.get(sid, sid), "bytes": b, "count": len(os.listdir(p))})
        out[area] = {"bytes": total, "servers": rows}
    b, n = dlcache.size()
    out["cache"] = {"bytes": b, "servers": [], "count": n, "hours": settings.get()["download_cache_hours"]}
    return out


def clean(area, keep=None, sid=None):
    """Free space. rollback: keep the newest `keep` per server (0 = none); staging: all leftovers;
    archive: all (or one server's) archived settings folders. Removed add-ons are deleted one by one."""
    freed = 0
    base = os.path.join(config.DATA_DIR, area)
    if area == "staging":
        if any(j["status"] in ("queued", "running") for j in store.jobs(limit=20)):
            raise ValueError("a job is running; leftovers are cleaned once it's done")
        freed = _size(base)
        shutil.rmtree(base, ignore_errors=True)
    elif area == "rollback":
        keep = int(keep if keep is not None else settings.get()["keep_rollbacks"])
        if keep < 0:
            raise ValueError("keep must be 0 or more")
        for s in (os.listdir(base) if os.path.isdir(base) else []):
            if sid and s != sid:
                continue
            d = os.path.join(base, s)
            runs = sorted((x for x in os.listdir(d) if x.isdigit()), key=int)
            for x in runs[:len(runs) - keep] if keep else runs:
                freed += _size(os.path.join(d, x))
                shutil.rmtree(os.path.join(d, x), ignore_errors=True)
    elif area == "cache":
        freed = dlcache.size()[0]
        shutil.rmtree(dlcache.folder(), ignore_errors=True)
    elif area == "file-history":
        for s in (os.listdir(base) if os.path.isdir(base) else []):
            if sid and s != sid:
                continue
            freed += _size(os.path.join(base, s))
            shutil.rmtree(os.path.join(base, s), ignore_errors=True)
    elif area == "archive":
        for s in (os.listdir(base) if os.path.isdir(base) else []):
            if sid and s != sid:
                continue
            freed += _size(os.path.join(base, s))
            shutil.rmtree(os.path.join(base, s), ignore_errors=True)
    else:
        raise ValueError("unknown area")
    return freed


# ---------------------------------------------------------------- removed add-ons

def removed(server):
    """The server's removed add-ons with their plugin name and settings folder (if any)."""
    sid = server["server_id"]
    sdir = planner.server_dir(server)
    dd = planner.disabled_dir(sid)
    out = []
    for f in sorted(os.listdir(dd)) if os.path.isdir(dd) else []:
        if not f.endswith(".jar"):
            continue
        d = inventory.read_descriptor(os.path.join(dd, f)) or {}
        folder = None
        for n in (d.get("name"), d.get("id")):
            if n and os.path.isdir(os.path.join(sdir, "plugins", n)) and not os.path.islink(os.path.join(sdir, "plugins", n)):
                folder = n
                break
        out.append({"file": f, "name": d.get("name") or f[:-4], "version": d.get("version"), "folder": folder,
                    "folder_bytes": _size(os.path.join(sdir, "plugins", folder)) if folder else 0,
                    "removed": os.stat(os.path.join(dd, f)).st_ctime})
    return out


def _started_at(sid):
    """When the server last started (epoch), or None if unknown."""
    st = crafty.stats(sid) or {}
    v = st.get("started")
    if not v or v == "False":
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            # Crafty records the start time in UTC (its other timestamps are local)
            return calendar.timegm(datetime.datetime.strptime(str(v)[:19], fmt).timetuple())
        except ValueError:
            continue
    return None


def purge(server, fname, folder="keep"):
    """Delete a removed add-on's jar; folder = keep | archive (zip it into Craftsmith's data) | delete."""
    if folder not in ("keep", "archive", "delete"):
        raise ValueError("folder must be keep, archive or delete")
    sid = server["server_id"]
    item = next((x for x in removed(server) if x["file"] == os.path.basename(fname)), None)
    if not item:
        raise ValueError("no such removed add-on")
    note = ""
    if folder != "keep" and item["folder"]:
        if crafty.is_running(sid):
            started = _started_at(sid)
            if started is None or started < item["removed"]:
                raise ValueError(f"{server.get('server_name')} hasn't restarted since {item['name']} was removed, so it may "
                                 "still be using that folder. Restart it first, or keep the folder.")
        plugins = os.path.realpath(os.path.join(planner.server_dir(server), "plugins"))
        src = os.path.realpath(os.path.join(plugins, item["folder"]))
        if os.path.dirname(src) != plugins or os.path.islink(os.path.join(plugins, item["folder"])):
            raise ValueError("that settings folder isn't a plain folder inside plugins/")
        if folder == "archive":
            dest = os.path.join(config.DATA_DIR, "archive", sid)
            os.makedirs(dest, exist_ok=True)
            zpath = os.path.join(dest, f"{item['folder']}-{time.strftime('%Y%m%d-%H%M%S')}.zip")
            with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
                for root, _, files in os.walk(src):
                    for f in files:
                        full = os.path.join(root, f)
                        z.write(full, os.path.relpath(full, os.path.dirname(src)))
            note = f"settings folder archived to {os.path.relpath(zpath, config.DATA_DIR)}"
        shutil.rmtree(src)
        note = note or "settings folder deleted"
    os.remove(os.path.join(planner.disabled_dir(sid), item["file"]))
    return {"ok": True, "note": note}
