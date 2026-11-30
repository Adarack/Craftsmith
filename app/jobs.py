"""Background jobs: apply updates, roll back, and server power actions. One job at a time."""
import json, os, queue, re, shutil, threading, time, zipfile

import config, crafty, inventory, net, planner, store

_q = queue.Queue()


def rollback_dir(sid, jid):
    return os.path.join(config.DATA_DIR, "rollback", sid, str(jid))


def submit(server, kind, request):
    sid = server["server_id"]
    if store.active_job(sid):
        raise ValueError("this server already has a job queued or running")
    jid = store.job_create(sid, server.get("server_name"), kind, request)
    _q.put((jid, server, kind, request))
    return jid


def worker():
    while True:
        jid, server, kind, req = _q.get()
        store.job_set(jid, status="running")
        log = lambda m: store.job_log(jid, m)
        try:
            fn = {"apply": _apply, "rollback": _rollback, "restore_backup": _restore_backup,
                  "start": _power, "stop": _power, "restart": _power, "backup": _backup}[kind]
            result = fn(jid, server, req, log) or {}
            status = result.pop("_status", "done")
            store.job_set(jid, status=status, finished=time.time(), result=result)
        except Exception as e:
            log(f"FAILED: {e}")
            store.job_set(jid, status="failed", finished=time.time(), result={"error": str(e)})
        _q.task_done()


def start_worker():
    threading.Thread(target=worker, daemon=True, name="jobs").start()


# ---------------------------------------------------------------- helpers

def _chown_like(path, ref):
    try:
        st = os.stat(ref)
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def _watch_start(sdir, started_at, log, timeout=None):
    """Wait for logs/latest.log of this start to say Done or show a crash."""
    timeout = timeout or config.START_TIMEOUT
    path = os.path.join(sdir, "logs", "latest.log")
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(5)
        try:
            if os.stat(path).st_mtime < started_at:
                continue
        except OSError:
            continue
        h = inventory.log_health(sdir, since=started_at)
        if h["started"]:
            log("Server reported Done")
            return h
        if any(i["kind"] in ("crash", "exception") for i in h["issues"]) or h["stopped"]:
            log("Server stopped or crashed during start")
            return h
    log(f"No 'Done' in the log after {timeout}s")
    h = inventory.log_health(sdir, since=started_at)
    h["timeout"] = True
    return h


def _known_issues(sdir):
    """Issues the previous start already logged, so a job isn't blamed for them."""
    return {(i["kind"], (i.get("subject") or "").lower()) for i in inventory.log_health(sdir)["issues"]}


def _start_and_check(sid, sdir, log, changed_names=(), known=None):
    known = _known_issues(sdir) if known is None else known
    t = time.time()
    crafty.start(sid, log)
    h = _watch_start(sdir, t - 2, log)
    issues = h["issues"]
    for i in issues:
        log(f"  log: {i['kind']} {i['subject']}" + (f" — {i['cause']}" if i.get("cause") else ""))
    changed = {n.lower() for n in changed_names}
    ours = [i for i in issues if any(c and c in (i.get("subject") or "").lower() for c in changed)]
    new = [i for i in issues if (i["kind"], (i.get("subject") or "").lower()) not in known]
    if issues and not new:
        log("No new errors (the ones above were there before)")
    status = "done"
    if not h["started"]:
        status = "failed_start"
    elif new:
        status = "done_with_errors"
    return {"started": h["started"], "issues": issues, "new_issues": new, "issues_from_changes": ours, "_status": status}


def _plugin_name_in(path):
    d = inventory.read_descriptor(path)
    return (d or {}).get("name")


# ---------------------------------------------------------------- apply

def _apply(jid, server, req, log):
    """req: {target, server_build (bool), plugins: [file...], force: bool, backup: bool, start_after: 'auto'|bool}"""
    sid = server["server_id"]
    sdir = planner.server_dir(server)
    log(f"Planning against {req.get('target') or 'current version'}")
    p = planner.plan(server, req.get("target"))
    if p.get("error"):
        raise RuntimeError(p["error"])
    if p["hard_blockers"]:
        raise RuntimeError("; ".join(p["hard_blockers"]))
    if p["mc_change"] and p["blockers"] and not req.get("force"):
        raise RuntimeError("blocked: " + "; ".join(p["blockers"]))

    want = set(req.get("plugins") or [])
    swap = set(req.get("replace") or [])  # repackaged files to swap for the official file + name
    items = []  # (plugin, candidate, file name to install as)
    for x in p["plugins"]:
        if x["file"] in swap:
            c = x.get("replacement")
            if not c or not c.get("url"):
                raise RuntimeError(f"{x['name']}: no official download found to replace {x['file']} with")
            name = os.path.basename(c.get("filename") or "")
            if not name.lower().endswith(".jar"):
                name = re.sub(r"[^\w.+-]", "", x["name"]) + ".jar"
            items.append((x, c, name))
        elif x["file"] in want and x.get("status") == "update":
            c, name = x["candidate"], x["file"]
            # a file named after its version (Chunky-Paper-1.5.66.jar) takes the new file's name
            ver = re.split(r"[\s+(]", (x.get("version") or "").lstrip("vV"))[0]
            new = os.path.basename(c.get("filename") or "")
            if ver and len(ver) >= 3 and ver in name and new.lower().endswith(".jar"):
                name = new
            items.append((x, c, name))
    names = [n for _, _, n in items]
    if len(set(n.lower() for n in names)) != len(names):
        raise RuntimeError("two plugins would get the same file name: " + ", ".join(names))
    leaving = {x["file"].lower() for x, _, _ in items}
    present = {f.lower() for f in os.listdir(os.path.join(sdir, "plugins"))}
    for x, _, n in items:
        if n.lower() != x["file"].lower() and n.lower() in present and n.lower() not in leaving:
            raise RuntimeError(f"{x['name']}: plugins/{n} already exists (a duplicate copy?). Disable it first")
    srv = p.get("server_update") if req.get("server_build") else None
    if p["mc_change"] and not srv:
        raise RuntimeError("changing the Minecraft version needs the server jar update selected")
    if not items and not srv:
        return {"message": "nothing to do", "_status": "done"}

    # 1. download everything first, verify
    stage = os.path.join(config.DATA_DIR, "staging", str(jid))
    os.makedirs(stage, exist_ok=True)
    try:
        if srv:
            log(f"Downloading {srv['filename']}")
            net.download(srv["url"], os.path.join(stage, "server.jar"), srv["hashes"])
            if not zipfile.is_zipfile(os.path.join(stage, "server.jar")):
                raise RuntimeError("downloaded server jar isn't a jar")
        for x, c, _ in items:
            dest = os.path.join(stage, "p_" + x["file"])
            log(f"Downloading {x['name']} {c['version']}" + ("" if c.get("hashes") else " (source gives no checksum)"))
            net.download(c["url"], dest, c.get("hashes"))
            got = _plugin_name_in(dest)
            if not got:
                raise RuntimeError(f"{x['name']}: the download isn't a plugin jar")
            if got.lower() != x["name"].lower():
                raise RuntimeError(f"{x['name']}: the download is plugin '{got}', not '{x['name']}'")

        # 2. backup through Crafty
        backup = None
        if req.get("backup", True):
            bid, fname = crafty.run_backup(sid, log)
            backup = {"backup_id": bid, "file": fname}
        else:
            log("Skipping the Crafty backup (as asked)")

        # 3. stop
        known = _known_issues(sdir)
        was_running = crafty.stop(sid, log)

        # 4. swap, keeping the old files for rollback
        rb = rollback_dir(sid, jid)
        os.makedirs(os.path.join(rb, "plugins"), exist_ok=True)
        manifest = {"job": jid, "time": time.time(), "server_jar": None, "plugins": [],
                    "mc_from": p["jar"].get("mc"), "mc_to": p["target"] if srv else p["jar"].get("mc"),
                    "backup": backup}
        if srv:
            jar = os.path.join(sdir, server["executable"])
            shutil.copy2(jar, os.path.join(rb, "server.jar"))
            tmp = jar + ".craftsmith-new"
            shutil.copyfile(os.path.join(stage, "server.jar"), tmp)
            _chown_like(tmp, jar)
            os.replace(tmp, jar)
            manifest["server_jar"] = {"file": server["executable"],
                                      "from": f"{p['jar'].get('project')} {p['jar'].get('version')} build {p['jar'].get('build')}",
                                      "to": f"{srv['project']} {srv['version']} build {srv['build']}"}
            log(f"Server jar: {manifest['server_jar']['from']} -> {manifest['server_jar']['to']}")
        for x, c, new_name in items:
            path = os.path.join(sdir, "plugins", x["file"])
            new_path = os.path.join(sdir, "plugins", new_name)
            shutil.copy2(path, os.path.join(rb, "plugins", x["file"]))
            tmp = new_path + ".craftsmith-new"
            shutil.copyfile(os.path.join(stage, "p_" + x["file"]), tmp)
            _chown_like(tmp, path)
            os.replace(tmp, new_path)
            if new_name != x["file"]:
                os.remove(path)
            manifest["plugins"].append({"file": x["file"], "new_file": new_name, "name": x["name"],
                                        "from": x["version"], "to": c["version"]})
            log(f"{x['name']}: {x['version']} -> {c['version']}"
                + (f" ({x['file']} -> {new_name})" if new_name != x["file"] else ""))
        json.dump(manifest, open(os.path.join(rb, "manifest.json"), "w"), indent=1)
        _prune_rollbacks(sid)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    # 5. start and read the log
    start_after = req.get("start_after", "auto")
    if start_after is True or (start_after == "auto" and was_running):
        res = _start_and_check(sid, sdir, log, [x["name"] for x, _, _ in items], known)
    else:
        log("Server was stopped before; leaving it stopped")
        res = {"_status": "done"}
    res["manifest"] = manifest
    return res


def _prune_rollbacks(sid):
    base = os.path.join(config.DATA_DIR, "rollback", sid)
    jobs = sorted((d for d in os.listdir(base) if d.isdigit()), key=int)
    for d in jobs[:-config.KEEP_ROLLBACKS]:
        shutil.rmtree(os.path.join(base, d), ignore_errors=True)


def rollbacks(sid):
    base = os.path.join(config.DATA_DIR, "rollback", sid)
    out = []
    if os.path.isdir(base):
        for d in sorted((d for d in os.listdir(base) if d.isdigit()), key=int, reverse=True):
            try:
                m = json.load(open(os.path.join(base, d, "manifest.json")))
                m["undone"] = os.path.exists(os.path.join(base, d, "UNDONE"))
                out.append(m)
            except (OSError, ValueError):
                pass
    return out


def _rollback(jid, server, req, log):
    """Put back the files an apply job replaced. req: {job}"""
    sid = server["server_id"]
    sdir = planner.server_dir(server)
    rb = rollback_dir(sid, req["job"])
    m = json.load(open(os.path.join(rb, "manifest.json")))
    if m.get("mc_from") and m.get("mc_to") and m["mc_from"] != m["mc_to"] and not req.get("force"):
        raise RuntimeError(f"job {req['job']} moved Minecraft {m['mc_from']} -> {m['mc_to']}; the world has been "
                           "upgraded, so an older jar can't load it. Restore the Crafty backup instead "
                           "(or roll back with force if you know the world wasn't opened).")
    known = _known_issues(sdir)
    was_running = crafty.stop(sid, log)
    if m.get("server_jar"):
        jar = os.path.join(sdir, m["server_jar"]["file"])
        shutil.copy2(os.path.join(rb, "server.jar"), jar + ".craftsmith-new")
        _chown_like(jar + ".craftsmith-new", jar)
        os.replace(jar + ".craftsmith-new", jar)
        log(f"Server jar back to {m['server_jar']['from']}")
    for x in m["plugins"]:
        path = os.path.join(sdir, "plugins", x["file"])
        new = x.get("new_file")
        if new and new != x["file"] and os.path.exists(os.path.join(sdir, "plugins", new)):
            os.remove(os.path.join(sdir, "plugins", new))
        shutil.copy2(os.path.join(rb, "plugins", x["file"]), path + ".craftsmith-new")
        _chown_like(path + ".craftsmith-new", path if os.path.exists(path) else os.path.join(sdir, "plugins"))
        os.replace(path + ".craftsmith-new", path)
        log(f"{x['name']} back to {x['from']}")
    open(os.path.join(rb, "UNDONE"), "w").write(str(time.time()))
    if was_running or req.get("start_after"):
        return _start_and_check(sid, sdir, log, [x["name"] for x in m["plugins"]], known)
    return {"_status": "done"}


def _restore_backup(jid, server, req, log):
    """Restore a Crafty backup zip in place. req: {backup_id, file}"""
    sid = server["server_id"]
    was_running = crafty.stop(sid, log)
    log(f"Asking Crafty to restore {req['file']}")
    crafty.restore_backup(sid, req["backup_id"], req["file"])
    # Crafty restores in a thread; wait until its status settles
    time.sleep(10)
    t0 = time.time()
    while time.time() - t0 < config.BACKUP_TIMEOUT:
        s = crafty.server(sid) or {}
        if not (s.get("status") or {}).get("backing_up") and not (s.get("status") or {}).get("updating"):
            break
        time.sleep(5)
    log("Restore finished")
    if was_running:
        return _start_and_check(sid, planner.server_dir(server), log)
    return {"_status": "done"}


def _power(jid, server, req, log):
    sid = server["server_id"]
    sdir = planner.server_dir(server)
    kind = req["action"]
    known = _known_issues(sdir)
    if kind == "stop":
        crafty.stop(sid, log)
        return {"_status": "done"}
    if kind == "restart":
        crafty.stop(sid, log)
    return _start_and_check(sid, sdir, log, (), known)


def _backup(jid, server, req, log):
    bid, fname = crafty.run_backup(server["server_id"], log)
    return {"backup": {"backup_id": bid, "file": fname}}


# ---------------------------------------------------------------- immediate file actions (no restart)

def disable_plugin(server, fname):
    sdir = planner.server_dir(server)
    src = os.path.join(sdir, "plugins", os.path.basename(fname))
    if not os.path.isfile(src):
        raise ValueError("no such plugin file")
    dd = planner.disabled_dir(server["server_id"])
    os.makedirs(dd, exist_ok=True)
    shutil.move(src, os.path.join(dd, os.path.basename(fname)))


def enable_plugin(server, fname):
    sdir = planner.server_dir(server)
    src = os.path.join(planner.disabled_dir(server["server_id"]), os.path.basename(fname))
    dst = os.path.join(sdir, "plugins", os.path.basename(fname))
    if not os.path.isfile(src):
        raise ValueError("no such disabled plugin")
    if os.path.exists(dst):
        raise ValueError("a plugin file with that name is already installed")
    shutil.copyfile(src, dst)
    _chown_like(dst, os.path.join(sdir, "plugins"))
    os.remove(src)
