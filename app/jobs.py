"""Background jobs: apply updates, roll back, and server power actions. One job at a time."""
import json, os, queue, re, shutil, threading, time, zipfile

import config, crafty, inventory, net, planner, sources, store

_q = queue.Queue()
on_finished = None  # set by server.py: called with the server id after every job, in its own thread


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
        if (store.job(jid) or {}).get("status") == "cancelled":
            _q.task_done()
            continue
        store.job_set(jid, status="running")
        log = lambda m: store.job_log(jid, m)
        try:
            fn = {"apply": _apply, "batch": _apply, "install": _install, "remove": _remove, "rollback": _rollback,
                  "restore_backup": _restore_backup,
                  "start": _power, "stop": _power, "restart": _power, "backup": _backup}[kind]
            result = fn(jid, server, req, log) or {}
            status = result.pop("_status", "done")
            store.job_progress(jid, 100, "Finished")
            store.job_set(jid, status=status, finished=time.time(), result=result)
        except Exception as e:
            log(f"FAILED: {e}")
            store.job_progress(jid, 100, "Failed")
            store.job_set(jid, status="failed", finished=time.time(), result={"error": str(e)})
        if on_finished:
            threading.Thread(target=on_finished, args=(server["server_id"],), daemon=True).start()
        _q.task_done()


def cancel(jid):
    """Cancel a job that's still waiting its turn."""
    j = store.job(jid)
    if not j:
        raise KeyError(jid)
    if j["status"] != "queued":
        raise ValueError("only a job that hasn't started yet can be cancelled")
    store.job_set(jid, status="cancelled", finished=time.time())
    store.job_log(jid, "Cancelled before it started")


def start_worker():
    threading.Thread(target=worker, daemon=True, name="jobs").start()


# ---------------------------------------------------------------- progress

class Progress:
    """Estimated percent complete across weighted phases, e.g. [("backup", "Backing up", 35), ...]."""

    def __init__(self, jid, phases):
        self.jid, self.phases = jid, [p for p in phases if p[2] > 0]
        self.total = sum(p[2] for p in self.phases) or 1
        self._last = (-1.0, None, 0.0)

    def set(self, key, frac=0.0):
        done, label = 0, key
        for k, lbl, w in self.phases:
            if k == key:
                label = lbl
                done += w * max(0.0, min(1.0, frac))
                break
            done += w
        else:
            return
        pct = 100.0 * done / self.total
        last_pct, last_label, last_t = self._last
        if label != last_label or pct - last_pct >= 0.5 or time.time() - last_t > 5:
            store.job_progress(self.jid, pct, label)
            self._last = (pct, label, time.time())

    def finish(self, label="Finished"):
        store.job_progress(self.jid, 100, label)


def _expected_start(sdir):
    """Seconds the previous start took (its 'Done (Xs)!'), plus JVM/plugin-loading slack."""
    secs = inventory.log_health(sdir).get("done_seconds")
    return (secs + 15) if secs else 90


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


def _watch_start(sdir, started_at, log, timeout=None, tick=None):
    """Wait for logs/latest.log of this start to say Done or show a crash."""
    timeout = timeout or config.START_TIMEOUT
    path = os.path.join(sdir, "logs", "latest.log")
    t0 = time.time()
    while time.time() - t0 < timeout:
        time.sleep(5)
        if tick:
            tick(time.time() - t0)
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
    return {i["key"] for i in inventory.log_health(sdir)["issues"]}


def _start_and_check(sid, sdir, log, changed_names=(), known=None, prog=None, expected=None):
    known = _known_issues(sdir) if known is None else known
    expected = expected or _expected_start(sdir)
    t = time.time()
    crafty.start(sid, log)
    tick = (lambda e: prog.set("start", min(0.97, e / expected))) if prog else None
    h = _watch_start(sdir, t - 2, log, tick=tick)
    issues = h["issues"]
    for i in issues:
        log(f"  log: {i['kind']} {i['subject']}" + (f" — {i['cause']}" if i.get("cause") else ""))
    changed = {n.lower() for n in changed_names}
    ours = [i for i in issues if any(c and c in (i.get("subject") or "").lower() for c in changed)]
    new = [i for i in issues if i["key"] not in known]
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

def _install_name(x, c):
    """File name to install candidate c of plugin x under."""
    new = os.path.basename(c.get("filename") or "")
    if x.get("repackaged"):
        # swap PluginPortal's "[PP] Name (SOURCE).jar" for the official file name
        return new if new.lower().endswith(".jar") else re.sub(r"[^\w.+-]", "", x["name"]) + ".jar"
    # a file named after its version (Chunky-Paper-1.5.66.jar) takes the new file's name
    name = x["file"]
    ver = re.split(r"[\s+(]", (x.get("version") or "").lstrip("vV"))[0]
    if ver and len(ver) >= 3 and ver in name and new.lower().endswith(".jar"):
        name = new
    return name


def _apply(jid, server, req, log):
    """One job for any mix of changes to one server, with at most one stop/start:
    req: {target, server_build (bool), plugins: [file], replace: [file], pins: {file: key},
          installs: [{source, ref, key}], removes: [file], force, backup (default true),
          start_after: 'auto'|bool, restart: bool}
    Updates and the server jar need the server stopped. Installs and removes alone only restart it
    when restart is set; otherwise they load / unload at the next restart."""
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

    by_file = {x["file"]: x for x in p["plugins"]}
    removes = list(dict.fromkeys(req.get("removes") or []))
    gone = [f for f in removes if f not in by_file]
    if gone:
        raise RuntimeError("not installed any more: " + ", ".join(gone))
    rm = set(removes)  # a remove wins over an update of the same file
    want = set(req.get("plugins") or []) - rm
    swap = set(req.get("replace") or []) - rm
    pins = {f: k for f, k in (req.get("pins") or {}).items() if f not in rm}
    missing = set(pins) - set(by_file)
    if missing:
        raise RuntimeError("not installed any more: " + ", ".join(sorted(missing)))
    items = []  # (plugin, candidate, file name to install as)
    for x in p["plugins"]:
        if x["file"] in pins:
            key = pins[x["file"]]
            c = next((o for o in x.get("options") or [] if o.get("key") == key), None)
            if not c or not c.get("url"):
                raise RuntimeError(f"{x['name']}: version {key} isn't offered for download any more")
            items.append((x, c, _install_name(x, c)))
        elif x["file"] in swap:
            c = x.get("replacement")
            if not c or not c.get("url"):
                raise RuntimeError(f"{x['name']}: no official download found to replace {x['file']} with")
            items.append((x, c, _install_name(x, c)))
        elif x["file"] in want and x.get("status") == "update":
            items.append((x, x["candidate"], _install_name(x, x["candidate"])))
    names = [n for _, _, n in items]
    if len(set(n.lower() for n in names)) != len(names):
        raise RuntimeError("two plugins would get the same file name: " + ", ".join(names))
    leaving = {x["file"].lower() for x, _, _ in items} | {f.lower() for f in rm}
    present = {f.lower() for f in os.listdir(os.path.join(sdir, "plugins"))}
    for x, _, n in items:
        if n.lower() != x["file"].lower() and n.lower() in present and n.lower() not in leaving:
            raise RuntimeError(f"{x['name']}: plugins/{n} already exists (a duplicate copy?). Disable it first")
    srv = p.get("server_update") if req.get("server_build") else None
    if p["mc_change"] and not srv:
        raise RuntimeError("changing the Minecraft version needs the server jar update selected")

    # new add-ons: resolve the exact versions now
    kind, proxy = p["kind"], p["kind"] in sources.PROXIES
    adds = []  # [spec, candidate, descriptor, file name]
    for spec in req.get("installs") or []:
        opts = sources.versions(spec["source"], spec["ref"], kind, None if proxy else p["target"], None, 5)
        c = next((v for v in opts if v.get("key") == spec["key"] and v.get("url")), None)
        if not c:
            raise RuntimeError(f"{spec.get('title') or spec['ref']}: version {spec['key']} isn't offered for download any more")
        adds.append([spec, c, None, None])

    if not items and not srv and not adds and not rm:
        return {"message": "nothing to do", "_status": "done"}

    # what stays installed, to check dependencies both ways
    stay = [x for x in p["plugins"] if x["file"] not in rm]
    have = {}
    for x in stay:
        for n in (x.get("name"), x.get("id")):
            if n:
                have[n.lower()] = x["file"]
    removed_names = {by_file[f]["name"].lower() for f in rm}

    running_now = crafty.is_running(sid)
    start_after = req.get("start_after", "auto")
    need_stop = bool(items or srv) or (bool(req.get("restart")) and bool(running_now))
    will_start = need_stop and (start_after is True or (start_after == "auto" and running_now))
    prog = Progress(jid, [("download", "Downloading", 10 if (items or srv or adds) else 0),
                          ("backup", "Backing up", 35 if req.get("backup", True) else 0),
                          ("stop", "Stopping", 10 if need_stop and running_now else 0), ("swap", "Swapping files", 5),
                          ("start", "Starting", 40 if will_start else 0)])
    n_dl = len(items) + len(adds) + (1 if srv else 0)
    done_dl = 0

    # 1. download everything first, verify
    stage = os.path.join(config.DATA_DIR, "staging", str(jid))
    os.makedirs(stage, exist_ok=True)
    try:
        prog.set("download", 0)
        if srv:
            log(f"Downloading {srv['filename']}")
            net.download(srv["url"], os.path.join(stage, "server.jar"), srv["hashes"])
            if not zipfile.is_zipfile(os.path.join(stage, "server.jar")):
                raise RuntimeError("downloaded server jar isn't a jar")
            done_dl += 1
        for x, c, _ in items:
            prog.set("download", done_dl / n_dl)
            dest = os.path.join(stage, "p_" + x["file"])
            log(f"Downloading {x['name']} {c['version']}" + ("" if c.get("hashes") else " (source gives no checksum)"))
            net.download(c["url"], dest, c.get("hashes"))
            got = _plugin_name_in(dest)
            if not got:
                raise RuntimeError(f"{x['name']}: the download isn't a plugin jar")
            if got.lower() != x["name"].lower():
                raise RuntimeError(f"{x['name']}: the download is plugin '{got}', not '{x['name']}'")
            done_dl += 1
        new_names = {}
        for k, a in enumerate(adds):
            spec, c = a[0], a[1]
            prog.set("download", done_dl / n_dl)
            dest = os.path.join(stage, f"a_{k}.jar")
            log(f"Downloading {spec.get('title') or spec['ref']} {c['version']} (new)" + ("" if c.get("hashes") else " (source gives no checksum)"))
            net.download(c["url"], dest, c.get("hashes"))
            d = inventory.read_descriptor(dest)
            if not d or not d.get("name"):
                raise RuntimeError(f"{spec.get('title') or spec['ref']}: the download isn't a plugin jar")
            name = d["name"]
            if name.lower() in have or (d.get("id") or "").lower() in have:
                raise RuntimeError(f"{name} is already installed ({have.get(name.lower()) or have.get(d['id'].lower())}). "
                                   "Use Updates & versions to change its version.")
            if name.lower() in new_names:
                raise RuntimeError(f"{name} is in this batch twice")
            fname = os.path.basename(c.get("filename") or "")
            if not fname.lower().endswith(".jar"):
                fname = re.sub(r"[^\w.+-]", "", name) + ".jar"
            if fname.lower() in present and fname.lower() not in leaving:
                raise RuntimeError(f"plugins/{fname} already exists")
            if fname.lower() in {b[3].lower() for b in adds if b[3]}:
                raise RuntimeError(f"two new add-ons would both be plugins/{fname}")
            a[2], a[3] = d, fname
            for n in (name, d.get("id")):
                if n:
                    new_names[n.lower()] = fname
            done_dl += 1
        for spec, c, d, fname in adds:
            need = [x for x in d.get("depend") or [] if x.lower() not in have and x.lower() not in new_names]
            if need:
                raise RuntimeError(f"{d['name']} needs {', '.join(need)}, which isn't installed. Add it to the batch or install it first.")
        for x in stay:
            broken = [dep for dep in x.get("depend") or [] if dep.lower() in removed_names and dep.lower() not in new_names]
            if broken:
                raise RuntimeError(f"{x['name']} needs {', '.join(broken)}, so it can't be removed while {x['name']} stays")

        # 2. backup through Crafty
        backup = None
        if req.get("backup", True):
            prog.set("backup", 0)
            bid, fname = crafty.run_backup(sid, log, lambda f: prog.set("backup", f))
            backup = {"backup_id": bid, "file": fname}
        else:
            log("Skipping the Crafty backup (as asked)")

        # 3. stop (only when something needs it)
        known = _known_issues(sdir)
        expected = _expected_start(sdir)
        was_running = running_now
        if need_stop:
            prog.set("stop", 0)
            was_running = crafty.stop(sid, log, lambda f: prog.set("stop", f))

        # 4. swap, keeping the old files for rollback
        prog.set("swap", 0)
        rb = rollback_dir(sid, jid)
        os.makedirs(os.path.join(rb, "plugins"), exist_ok=True)
        manifest = {"job": jid, "time": time.time(), "server_jar": None, "plugins": [], "added": [], "removed": [],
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
        if rm:
            dd = planner.disabled_dir(sid)
            os.makedirs(dd, exist_ok=True)
            os.makedirs(os.path.join(rb, "removed"), exist_ok=True)
            for f in removes:
                x = by_file[f]
                path = os.path.join(sdir, "plugins", f)
                shutil.copy2(path, os.path.join(rb, "removed", f))
                shutil.move(path, os.path.join(dd, f))
                manifest["removed"].append({"file": f, "name": x["name"], "version": x.get("version")})
                log(f"Removed {x['name']} ({f}); it's kept under Removed add-ons")
        for k, (spec, c, d, fname) in enumerate(adds):
            target = os.path.join(sdir, "plugins", fname)
            tmp = target + ".craftsmith-new"
            shutil.copyfile(os.path.join(stage, f"a_{k}.jar"), tmp)
            _chown_like(tmp, os.path.join(sdir, "plugins"))
            os.replace(tmp, target)
            manifest["added"].append({"file": fname, "name": d["name"], "version": c["version"]})
            log(f"Installed {d['name']} {c['version']} as plugins/{fname}")
            # keep updating it from where it came from (built-in sources already know their plugins)
            if d["name"].lower() not in sources.KNOWN and d["name"].lower() not in store.links():
                store.set_link(d["name"], spec["source"], spec["ref"])
        json.dump(manifest, open(os.path.join(rb, "manifest.json"), "w"), indent=1)
        _prune_rollbacks(sid)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    # 5. start and read the log
    changed = [x["name"] for x, _, _ in items] + [a["name"] for a in manifest["added"]]
    if need_stop and (start_after is True or (start_after == "auto" and was_running)):
        prog.set("start", 0)
        res = _start_and_check(sid, sdir, log, changed, known, prog, expected)
    elif need_stop:
        log("Server was stopped before; leaving it stopped")
        res = {"_status": "done"}
    else:
        log("Changes load at the next restart" if running_now else "The server is stopped; changes load when it starts")
        res = {"_status": "done"}
    res["manifest"] = manifest
    return res


def _install(jid, server, req, log):
    """The Add-ons tab's Install: req {source, ref, key, restart, backup}."""
    return _apply(jid, server, {"installs": [{"source": req["source"], "ref": req["ref"], "key": req["key"]}],
                                "backup": bool(req.get("backup")), "restart": bool(req.get("restart"))}, log)


def _remove(jid, server, req, log):
    """The Add-ons tab's Remove: req {files, restart, backup}."""
    return _apply(jid, server, {"removes": list(req.get("files") or []),
                                "backup": bool(req.get("backup")), "restart": bool(req.get("restart"))}, log)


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
    expected = _expected_start(sdir)
    prog = Progress(jid, [("stop", "Stopping", 20), ("swap", "Restoring files", 10), ("start", "Starting", 70)])
    prog.set("stop", 0)
    was_running = crafty.stop(sid, log, lambda f: prog.set("stop", f))
    prog.set("swap", 0)
    if m.get("server_jar"):
        jar = os.path.join(sdir, m["server_jar"]["file"])
        shutil.copy2(os.path.join(rb, "server.jar"), jar + ".craftsmith-new")
        _chown_like(jar + ".craftsmith-new", jar)
        os.replace(jar + ".craftsmith-new", jar)
        log(f"Server jar back to {m['server_jar']['from']}")
    for x in m.get("added") or []:
        path = os.path.join(sdir, "plugins", x["file"])
        if os.path.exists(path):
            os.remove(path)
        log(f"Removed {x['name']} (added by job {req['job']})")
    for x in m.get("removed") or []:
        path = os.path.join(sdir, "plugins", x["file"])
        if not os.path.exists(path):
            shutil.copy2(os.path.join(rb, "removed", x["file"]), path + ".craftsmith-new")
            _chown_like(path + ".craftsmith-new", os.path.join(sdir, "plugins"))
            os.replace(path + ".craftsmith-new", path)
        parked = os.path.join(planner.disabled_dir(sid), x["file"])
        if os.path.exists(parked):
            os.remove(parked)
        log(f"Put back {x['name']} (removed by job {req['job']})")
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
        prog.set("start", 0)
        return _start_and_check(sid, sdir, log, [x["name"] for x in m["plugins"] + (m.get("added") or [])], known, prog, expected)
    return {"_status": "done"}


def _restore_backup(jid, server, req, log):
    """Restore a Crafty backup zip in place. req: {backup_id, file}"""
    sid = server["server_id"]
    prog = Progress(jid, [("stop", "Stopping", 10), ("restore", "Restoring backup", 60), ("start", "Starting", 30)])
    prog.set("stop", 0)
    was_running = crafty.stop(sid, log, lambda f: prog.set("stop", f))
    prog.set("restore", 0)
    t_restore = time.time()
    log(f"Asking Crafty to restore {req['file']}")
    crafty.restore_backup(sid, req["backup_id"], req["file"])
    # Crafty restores in a thread; wait until its status settles
    time.sleep(10)
    t0 = time.time()
    while time.time() - t0 < config.BACKUP_TIMEOUT:
        s = crafty.server(sid) or {}
        if not (s.get("status") or {}).get("backing_up") and not (s.get("status") or {}).get("updating"):
            break
        prog.set("restore", min(0.95, (time.time() - t_restore) / 120))
        time.sleep(5)
    log("Restore finished")
    if was_running:
        prog.set("start", 0)
        return _start_and_check(sid, planner.server_dir(server), log, prog=prog)
    return {"_status": "done"}


def _power(jid, server, req, log):
    sid = server["server_id"]
    sdir = planner.server_dir(server)
    kind = req["action"]
    known = _known_issues(sdir)
    expected = _expected_start(sdir)
    prog = Progress(jid, [("stop", "Stopping", 100 if kind == "stop" else 20 if kind == "restart" else 0),
                          ("start", "Starting", 0 if kind == "stop" else 80)])
    if kind in ("stop", "restart"):
        prog.set("stop", 0)
        crafty.stop(sid, log, lambda f: prog.set("stop", f))
    if kind == "stop":
        return {"_status": "done"}
    prog.set("start", 0)
    return _start_and_check(sid, sdir, log, (), known, prog, expected)


def _backup(jid, server, req, log):
    prog = Progress(jid, [("backup", "Backing up", 100)])
    prog.set("backup", 0)
    bid, fname = crafty.run_backup(server["server_id"], log, lambda f: prog.set("backup", f))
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


def purge_plugin(server, fname):
    """Delete a removed (disabled) add-on for good."""
    path = os.path.join(planner.disabled_dir(server["server_id"]), os.path.basename(fname))
    if not os.path.isfile(path):
        raise ValueError("no such removed add-on")
    os.remove(path)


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
