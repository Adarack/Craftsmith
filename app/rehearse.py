"""Rehearsal: try a change on a copy of a server before touching the real one.

The copy goes into a sandbox server, an ordinary Crafty server picked in Settings that Craftsmith
may overwrite. The real server keeps running. In the copy:
  - server-port / query.port become the sandbox's port, RCON is off
  - LuckPerms is switched to a local H2 database with no messaging, so a LuckPerms update can't
    migrate the shared database the real servers use
  - plugins that talk to the outside (Discord bots, vote listeners, web maps, ...) are left out,
    along with plugins that need them
  - other plugins' database connections that hang on an enable flag are switched off; ones it
    can't switch off safely (a type: mysql selector, ...) stop the rehearsal unless allowed
Then the change runs on the sandbox like a normal apply (no backup), the sandbox starts, its log is
read against the real server's last start, and the sandbox is stopped again."""
import os, re, shutil, time

import config, crafty, inventory, planner, settings, sources

SKIP_ALWAYS = {"session.lock"}
SKIP_TOP = {"logs", "crash-reports", "debug"}
NOISE = re.compile(r"address already in use|BindException|failed to bind|bind (?:to )?port|port \d+ (?:is )?(?:already )?in use|"
                   r"Failed to run voice chat at UDP port", re.I)
DB_WORD = re.compile(r"mysql|mariadb|postgres|sql|database|^db$|storage|data-?source", re.I)
DB_VALUE = re.compile(r"^(mysql|mariadb|postgres(ql)?|mongodb|redis)$", re.I)
JDBC = re.compile(r"jdbc:(mysql|mariadb|postgresql)", re.I)
FLAG_KEYS = {"enable", "enabled", "use", "active", "use-mysql", "use-sql", "mysql-enabled", "usemysql", "mysql"}
SELECTOR_KEYS = {"type", "storage-method", "storage-type", "database-type", "driver", "method", "backend", "storage", "database"}
ADDRESS_KEYS = {"host", "hostname", "address", "dsn", "url", "jdbc-url", "server", "ip"}
LOCAL = re.compile(r"^(localhost|127\.0\.0\.1|::1|)$", re.I)


def _yaml_pairs(text, with_lines=False):
    """(path tuple, value[, line index]) for every 'key: value' line of a YAML-ish file, by indentation."""
    stack, out = [], []
    for n, line in enumerate(text.splitlines()):
        if not line.strip() or line.lstrip().startswith(("#", "-")):
            continue
        m = re.match(r"^(\s*)([^:#]+?)\s*:(?:\s+(.*))?$", line)
        if not m:
            continue
        ind, key, val = len(m.group(1)), m.group(2).strip().strip("'\"").lower(), (m.group(3) or "").split(" #")[0].strip().strip("'\"")
        while stack and stack[-1][0] >= ind:
            stack.pop()
        path = tuple(k for _, k in stack) + (key,)
        out.append((path, val, n) if with_lines else (path, val))
        if not val:
            stack.append((ind, key))
    return out


def _uses_external_db(text):
    return _external_db(text) is not None


def _external_db(text):
    """Does a plugin's settings file switch on a connection to an external database? None, or
    {"how": "flag", "line": index of the true flag} (the copy can switch it off) or {"how": "selector"/"host"}."""
    pairs = _yaml_pairs(text, with_lines=True)
    vals = {p: v for p, v, _ in pairs}
    lines = {p: n for p, _, n in pairs}
    truthy = lambda v: v.lower() in ("true", "yes", "on")
    # a selector naming a database (storage-method: mysql, type: MARIADB, ...)
    for p, v, _ in pairs:
        if p[-1] in SELECTOR_KEYS and DB_VALUE.match(v):
            return {"how": "selector"}
    # flat switches (CoreProtect's use-mysql: true)
    for p, v, n in pairs:
        if len(p) == 1 and re.fullmatch(r"(use-?(my)?sql|mysql-?enabled|use-?database)", p[0]) and truthy(v):
            return {"how": "flag", "line": n}
    pairs = [(p, v) for p, v, _ in pairs]
    # a database block with an address: on when its flag is on; off when its flag is off; without a
    # flag, on when a selector elsewhere doesn't say otherwise and the address isn't the sample localhost
    for p, v in pairs:
        if not (JDBC.search(v) or (p[-1] in ADDRESS_KEYS and any(DB_WORD.search(k) for k in p[:-1]))):
            continue
        block = p[:-1]
        flag, flag_path = None, None
        for depth in range(len(block), 0, -1):  # the nearest enable/use flag, in this block or a parent
            for k in FLAG_KEYS:
                f = vals.get(block[:depth] + (k,))
                if f is not None and f.lower() in ("true", "false", "yes", "no", "on", "off"):
                    flag, flag_path = truthy(f), block[:depth] + (k,)
                    break
            if flag is not None:
                break
        if flag is True:
            return {"how": "flag", "line": lines[flag_path]}
        if flag is False:
            continue
        sel = [vv for pp, vv in pairs if pp[-1] in SELECTOR_KEYS and vv and len(pp) <= len(block)]
        if sel and not any(DB_VALUE.match(x) for x in sel):
            continue  # e.g. Type: SQLite next to an unused MySQL section
        host = JDBC.sub("", v).lstrip("/").split(":")[0].split("/")[0] if JDBC.search(v) else v.split(":")[0]
        if not LOCAL.match(host.strip()):
            return {"how": "host"}
    return None


def sandbox_server():
    sid = settings.get().get("sandbox_server") or ""
    if not sid:
        return None
    try:
        return crafty.server(sid)
    except crafty.CraftyError:
        return None


def _skip_names():
    return {n.strip().lower() for n in (settings.get().get("sandbox_skip") or "").split(",") if n.strip()}


def _size(path):
    total = 0
    for root, dirs, fs in os.walk(path):
        if root == path:
            dirs[:] = [d for d in dirs if d not in SKIP_TOP]
        for f in fs:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def external_db_plugins(sdir, details=False):
    """Plugins (other than LuckPerms, which the rehearsal switches to H2) whose settings point at an
    external database: a rehearsal of them would connect to the real one. With details:
    [(plugin folder, settings file, reason)]."""
    out = []
    pdir = os.path.join(sdir, "plugins")
    if not os.path.isdir(pdir):
        return out
    for d in sorted(os.listdir(pdir)):
        full = os.path.join(pdir, d)
        if not os.path.isdir(full) or d.lower() == "luckperms":
            continue
        for fn in os.listdir(full):
            if not fn.lower().endswith((".yml", ".yaml", ".conf")) or "example" in fn.lower():
                continue
            try:
                with open(os.path.join(full, fn), encoding="utf-8", errors="replace") as f:
                    why = _external_db(f.read(400000))
            except OSError:
                continue
            if why:
                out.append((d, fn, why) if details else d)
                if not details:
                    break
    return out


def _disconnect(sdir, found, log):
    """In the copy, switch off database connections that hang on an enable flag."""
    for d, fn, why in found:
        path = os.path.join(sdir, "plugins", d, fn)
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().split("\n")
        n = why["line"]
        lines[n] = re.sub(r":(\s*)['\"]?(true|yes|on)['\"]?", r":\1false", lines[n], count=1, flags=re.I)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        log(f"{d}'s database connection ({fn}: {lines[n].strip()}) is switched off in the copy")


def _copy(src, dst, total, progress):
    """Copy a server folder, leaving out logs/crash reports/locks, reporting bytes copied."""
    done = [0]

    def ignore(d, names):
        out = {n for n in names if n in SKIP_ALWAYS or n.endswith(".craftsmith-new")}
        if os.path.abspath(d) == os.path.abspath(src):
            out |= {n for n in names if n in SKIP_TOP}
        return out

    def copy(s, d):
        shutil.copy2(s, d)
        try:
            done[0] += os.path.getsize(d)
        except OSError:
            pass
        if progress and total:
            progress(min(1.0, done[0] / total))
    shutil.copytree(src, dst, ignore=ignore, copy_function=copy, symlinks=True, dirs_exist_ok=True)


def _set_props(path, values):
    lines, seen = [], set()
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError:
        pass
    for i, line in enumerate(lines):
        k = line.split("=", 1)[0].strip()
        if k in values and not line.lstrip().startswith("#"):
            lines[i] = f"{k}={values[k]}"
            seen.add(k)
    lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _luckperms_local(sdir, log):
    p = os.path.join(sdir, "plugins", "LuckPerms", "config.yml")
    if not os.path.isfile(p):
        return False
    with open(p, encoding="utf-8", errors="replace") as f:
        t = f.read()
    t2 = re.sub(r"(?m)^(storage-method:\s*).*$", r"\1h2", t)
    t2 = re.sub(r"(?m)^(messaging-service:\s*).*$", r"\1none", t2)
    if t2 != t:
        with open(p, "w", encoding="utf-8") as f:
            f.write(t2)
        log("LuckPerms in the copy uses a local H2 database (no messaging), not the shared one")
        return True
    return False


def _strip(sdir, names, log):
    """Move plugins named in `names`, and everything that needs them, out of the copy's plugins/."""
    plugs = inventory.plugins(sdir)
    out = {p["name"].lower() for p in plugs if p["name"].lower() in names}
    changed = True
    while changed:  # whatever needs a removed plugin can't load either
        changed = False
        for p in plugs:
            if p["name"].lower() not in out and any(d.lower() in out for d in p.get("depend") or []):
                out.add(p["name"].lower())
                changed = True
    park = os.path.join(sdir, ".craftsmith-left-out")
    removed = []
    for p in plugs:
        if p["name"].lower() in out:
            os.makedirs(park, exist_ok=True)
            shutil.move(os.path.join(sdir, "plugins", p["file"]), os.path.join(park, p["file"]))
            removed.append(p["name"])
    if removed:
        log("Left out of the copy (they'd talk to the outside world): " + ", ".join(sorted(removed)))
    return sorted(removed)


def run(jid, server, req, log, apply_fn, progress_cls, stop_fn):
    """The 'rehearse' job, registered on the real server. apply_fn/progress_cls/stop_fn come from jobs
    (kept there to avoid an import loop)."""
    src_dir = planner.server_dir(server)
    box = sandbox_server()
    if not box:
        raise RuntimeError("no sandbox server is set (Settings → Rehearsals)")
    if box["server_id"] == server["server_id"]:
        raise RuntimeError("a server can't rehearse on itself; pick another sandbox in Settings")
    if not str(box.get("type", "")).startswith("minecraft-java"):
        raise RuntimeError("the sandbox must be a Java server")
    if inventory.server_kind(inventory.identify_jar(os.path.join(src_dir, server.get("executable") or ""))) in sources.PROXIES:
        raise RuntimeError("proxies can't be rehearsed (only Paper-type servers)")
    box_dir = planner.server_dir(box)
    if os.path.abspath(box_dir) in (os.path.abspath(src_dir), "/", os.path.abspath(config.DATA_DIR)) or not os.path.isdir(box_dir):
        raise RuntimeError(f"the sandbox folder {box_dir} doesn't look right")

    skip = _skip_names()
    found = [x for x in external_db_plugins(src_dir, details=True) if x[0].lower() not in skip]
    switchable = [x for x in found if x[2]["how"] == "flag"]
    dbs = sorted({x[0] for x in found if x[2]["how"] != "flag"})
    if dbs and not req.get("allow_external_db"):
        raise RuntimeError("these plugins' settings point at an external database, and a rehearsal would connect to "
                           "the real one: " + ", ".join(dbs) + ". Add them to the left-out list in Settings, or "
                           "rehearse anyway with 'allow external databases'.")

    prog = progress_cls(jid, [("copy", "Copying the server", 45), ("change", "Rehearsing the change", 50),
                              ("stop", "Stopping the sandbox", 5)])
    total = _size(src_dir)
    free = shutil.disk_usage(box_dir).free + _size(box_dir)
    if total * 1.05 > free:
        raise RuntimeError(f"not enough space for the copy: needs {total / 2**30:.1f} GB, has {free / 2**30:.1f} GB")

    if crafty.is_running(box["server_id"]):
        log(f"Stopping the sandbox {box.get('server_name')}")
        crafty.stop(box["server_id"], log)

    if crafty.is_running(server["server_id"]):
        try:
            crafty.command(server["server_id"], "save-all flush")
            log("Asked the real server to save its world (save-all flush)")
            time.sleep(10)
        except Exception as e:
            log(f"Couldn't ask the real server to save ({e}); copying what's on disk")

    prog.set("copy", 0)
    log(f"Copying {server.get('server_name')} ({total / 2**30:.1f} GB) into the sandbox {box.get('server_name')}")
    for n in os.listdir(box_dir):
        full = os.path.join(box_dir, n)
        if os.path.isdir(full) and not os.path.islink(full):
            shutil.rmtree(full)
        else:
            os.remove(full)
    _copy(src_dir, box_dir, total, lambda f: prog.set("copy", f))
    os.makedirs(os.path.join(box_dir, "logs"), exist_ok=True)
    last = os.path.join(src_dir, "logs", "latest.log")
    if os.path.isfile(last):  # the real server's last start: errors already there aren't blamed on the change
        shutil.copy2(last, os.path.join(box_dir, "logs", "latest.log"))
    if server.get("executable") != box.get("executable") and box.get("executable"):
        os.replace(os.path.join(box_dir, server["executable"]), os.path.join(box_dir, box["executable"]))

    port = int(box.get("server_port") or 0)
    if port:
        _set_props(os.path.join(box_dir, "server.properties"),
                   {"server-port": port, "query.port": port, "enable-rcon": "false"})
        log(f"The copy listens on port {port} with RCON off")
    _luckperms_local(box_dir, log)
    _disconnect(box_dir, switchable, log)
    left_out = _strip(box_dir, skip, log)

    # the change itself, on the sandbox: no backup, always started so the log can be read
    sub = dict(req)
    sub.update({"backup": False, "start_after": True, "restart": True, "_progress": (45, 50),
                "_accept_sid": server["server_id"]})
    res = apply_fn(jid, box, sub, log)

    prog.set("stop", 0)
    try:
        if crafty.is_running(box["server_id"]):
            stop_fn(box, log)
    except Exception as e:
        log(f"Couldn't stop the sandbox ({e}); stop it in Crafty")

    new = res.get("new_issues") or []
    noise = [i for i in new if NOISE.search((i.get("line") or "") + " " + (i.get("subject") or "") + " " + (i.get("cause") or ""))]
    real = [i for i in new if i not in noise]
    if noise:
        log(f"{len(noise)} error(s) are from the copy sharing a port with the real server; not counted")
    status = "failed_start" if not res.get("started") else ("done_with_errors" if real else "done")
    log({"done": "Rehearsal passed: the change started cleanly on the copy",
         "done_with_errors": f"Rehearsal found {len(real)} new error(s); see below",
         "failed_start": "Rehearsal failed: the copy didn't start"}[status])
    return {"rehearsal": {"sandbox": box.get("server_name"), "sandbox_id": box["server_id"], "left_out": left_out,
                          "external_db": dbs, "disconnected": sorted({x[0] for x in switchable}), "size": total},
            "started": res.get("started"), "issues": res.get("issues") or [], "new_issues": real, "noise": noise,
            "manifest": res.get("manifest"), "_status": status}
