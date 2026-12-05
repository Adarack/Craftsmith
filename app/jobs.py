"""Background jobs: apply updates, roll back, and server power actions. One job at a time."""
import json, os, queue, re, shutil, threading, time, zipfile

import config, crafty, dlcache, inventory, net, planner, rehearse, settings, sources, store

_q = queue.Queue()
_who = threading.local()  # set per HTTP request by server.py: who is asking (for the job's record)


def set_user(user):
    _who.user = user
on_finished = None  # set by server.py: called with the server id after every job, in its own thread


def rollback_dir(sid, jid):
    return os.path.join(config.DATA_DIR, "rollback", sid, str(jid))


def submit(server, kind, request, user=None):
    sid = server["server_id"]
    if store.active_job(sid):
        raise ValueError("this server already has a job queued or running")
    jid = store.job_create(sid, server.get("server_name"), kind, request, user or getattr(_who, "user", None))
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
                  "rehearse": lambda j, sv, r, lg: rehearse.run(j, sv, r, lg, _apply, Progress, _stop),
                  "restore_backup": _restore_backup,
                  "start": _power, "stop": _power, "restart": _power, "backup": _backup}[kind]
            result = fn(jid, server, req, log) or {}
            status = result.pop("_status", "done")
            store.job_progress(jid, 100, "Finished")
            store.job_set(jid, status=status, finished=time.time(), result=result)
            if result.get("started") and kind != "rehearse":
                schedule_recheck(jid, server)
        except Exception as e:
            log(f"FAILED: {e}")
            store.job_progress(jid, 100, "Failed")
            store.job_set(jid, status="failed", finished=time.time(), result={"error": str(e)})
        try:
            _notify(jid)
        except Exception as e:
            print(f"discord notify failed: {e}", flush=True)
        if on_finished:
            threading.Thread(target=on_finished, args=(server["server_id"],), daemon=True).start()
        _q.task_done()


SPARK_TPS = re.compile(r"\[⚡\]\s+\*?([\d.]+),\s*\*?([\d.]+),\s*\*?([\d.]+),\s*\*?([\d.]+),\s*\*?([\d.]+)\s*$")
SPARK_MSPT = re.compile(r"\[⚡\]\s+([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+);\s+([\d.]+)/([\d.]+)/([\d.]+)/([\d.]+)\s*$")


def measure(sid, sdir, log=None, wait=8):
    """Ask spark (bundled with Paper) for TPS and tick times. {tps_1m, tps_5m, mspt_med_1m, mspt_95_1m,
    mspt_max_1m, at} or None when there's no spark answer."""
    path = os.path.join(sdir, "logs", "latest.log")
    try:
        start = os.path.getsize(path)
        crafty.command(sid, "spark tps")
    except Exception as e:
        if log:
            log(f"Couldn't measure performance ({e})")
        return None
    t0 = time.time()
    while time.time() - t0 < wait:
        time.sleep(2)
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                f.seek(start)
                text = f.read()
        except OSError:
            continue
        tps = mspt = None
        for line in text.splitlines():
            m = SPARK_TPS.search(line)
            if m:
                tps = [float(x) for x in m.groups()]
            m = SPARK_MSPT.search(line)
            if m:
                mspt = [float(x) for x in m.groups()]
        if tps and mspt:
            r = {"tps_1m": tps[2], "tps_5m": tps[3], "mspt_med_1m": mspt[5], "mspt_95_1m": mspt[6],
                 "mspt_max_1m": mspt[7], "at": time.time()}
            if log:
                log(f"Performance: {r['tps_1m']:.1f} TPS, ticks {r['mspt_med_1m']:.1f} ms median / {r['mspt_95_1m']:.1f} ms 95th percentile (1 min)")
            return r
    if log:
        log("spark didn't answer 'spark tps' (no spark?); no performance numbers")
    return None


def perf_regressed(before, after):
    """A slower server after a change: TPS dropping below 19 from above it, or the 95th-percentile tick
    time doubling and passing 25 ms (half a tick)."""
    if not before or not after:
        return None
    notes = []
    if after["tps_1m"] < 19 <= before["tps_1m"]:
        notes.append(f"TPS {before['tps_1m']:.1f} → {after['tps_1m']:.1f}")
    if after["mspt_95_1m"] > max(2 * before["mspt_95_1m"], 25):
        notes.append(f"95th-percentile tick {before['mspt_95_1m']:.1f} → {after['mspt_95_1m']:.1f} ms")
    return "; ".join(notes) or None


def _log_marker(sdir):
    """Identity of the current latest.log (its first line): changes when the server starts again."""
    try:
        with open(os.path.join(sdir, "logs", "latest.log"), encoding="utf-8", errors="replace") as f:
            return f.readline().strip()
    except OSError:
        return None


def schedule_recheck(jid, server):
    """Read the log again some minutes after a start, for errors that only show up once the server
    has been running a while (players joining, scheduled tasks)."""
    mins = settings.get().get("recheck_minutes") or 0
    if mins <= 0:
        return
    sdir = planner.server_dir(server)
    marker = _log_marker(sdir)
    t = threading.Timer(mins * 60, recheck, (jid, server, marker))
    t.daemon = True
    t.start()


def recheck(jid, server, marker):
    j = store.job(jid)
    if not j:
        return
    sdir = planner.server_dir(server)
    r = j.get("result") or {}
    if _log_marker(sdir) != marker:
        store.job_log(jid, "Second log check skipped: the server has started again since")
        return
    seen = {i.get("key") for i in r.get("issues") or []} | store.accepted_keys(server["server_id"])
    later = [i for i in inventory.log_health(sdir)["issues"] if i["key"] not in seen]
    r["recheck"] = {"time": time.time(), "new_issues": later}
    if (r.get("perf") or {}).get("before"):
        after = measure(server["server_id"], sdir, lambda m: store.job_log(jid, "Second check: " + m))
        r["perf"]["after"] = after
        slow = perf_regressed(r["perf"]["before"], after)
        r["perf"]["regressed"] = slow
        if slow:
            store.job_log(jid, f"Second check: the server is slower than before the change ({slow})")
            later = later + [{"kind": "performance", "subject": f"slower after the change: {slow}", "key": "performance|slower", "line": slow}]
            r["recheck"]["new_issues"] = later
    if later:
        store.job_log(jid, f"Second log check: {len(later)} new error(s) since the start")
        for i in later:
            store.job_log(jid, f"  log: {i['kind']} {i['subject']}" + (f" — {i['cause']}" if i.get("cause") else ""))
        r["new_issues"] = (r.get("new_issues") or []) + later
        store.job_set(jid, result=r, status="done_with_errors" if j["status"] == "done" else j["status"])
        try:
            _notify(jid)
        except Exception as e:
            print(f"discord notify failed: {e}", flush=True)
    else:
        store.job_log(jid, "Second log check: no new errors since the start")
        store.job_set(jid, result=r)


def recover():
    """At startup: jobs that were waiting or running when Craftsmith stopped can't continue (the
    waiting line lives in memory), so mark them interrupted instead of leaving their server blocked."""
    n = 0
    for j in store.jobs(limit=500):
        if j["status"] in ("queued", "running"):
            store.job_log(j["id"], "Craftsmith restarted before this job finished"
                          + ("; check the server, it may have been left stopped" if j["status"] == "running" else ""))
            store.job_progress(j["id"], 100, "Interrupted")
            store.job_set(j["id"], status="interrupted", finished=time.time())
            n += 1
    shutil.rmtree(os.path.join(config.DATA_DIR, "staging"), ignore_errors=True)
    return n


def retry(jid):
    """Run an interrupted, failed or cancelled job again with the same request."""
    j = store.job(jid)
    if not j:
        raise KeyError(jid)
    if j["status"] not in ("interrupted", "failed", "failed_start", "cancelled"):
        raise ValueError("only an interrupted, failed or cancelled job can be run again")
    server = crafty.server(j["server_id"])
    if not server:
        raise ValueError("that server isn't in Crafty any more")
    return submit(server, j["kind"], j["request"] or {})


def _notify(jid):
    """Post a job's result to Discord (DISCORD_WEBHOOK_URL), if that's set up and switched on."""
    if not config.DISCORD_WEBHOOK_URL or not settings.get()["notify_jobs"]:
        return
    j = store.job(jid)
    if not j:
        return
    ok = j["status"] in ("done", "cancelled")
    if j["kind"] in ("start", "stop", "restart", "backup") and ok:
        return  # only changes, and power actions that went wrong
    icon = {"done": "✅", "done_with_errors": "⚠️", "cancelled": "⏹️"}.get(j["status"], "❌")
    r = j.get("result") or {}
    m = r.get("manifest") or {}
    lines = []
    if m.get("server_jar"):
        lines.append(f"server jar {m['server_jar']['from']} → {m['server_jar']['to']}")
    lines += [f"{x['name']} {x['from']} → {x['to']}" for x in m.get("plugins") or []]
    lines += [f"added {x['name']} {x['version']}" for x in m.get("added") or []]
    lines += [f"removed {x['name']}" for x in m.get("removed") or []]
    text = f"{icon} **{j['server_name']}**: {j['kind']} {j['status'].replace('_', ' ')}" + (f" (by {j['user']})" if j.get("user") else "")
    if lines:
        text += "\n" + "\n".join("• " + l for l in lines[:12]) + (f"\n…and {len(lines) - 12} more" if len(lines) > 12 else "")
    if r.get("error"):
        text += f"\n{r['error'][:400]}"
    if r.get("new_issues"):
        text += f"\n{len(r['new_issues'])} new error(s) in the log: " + "; ".join(
            (i.get("subject") or i.get("kind") or "")[:80] for i in r["new_issues"][:3])
    net.post_json(config.DISCORD_WEBHOOK_URL, {"content": text[:1900]})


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

    def __init__(self, jid, phases, base=0.0, span=100.0):
        """base/span: report into a slice of the bar (a rehearsal runs an apply inside its own job)."""
        self.jid, self.phases = jid, [p for p in phases if p[2] > 0]
        self.total = sum(p[2] for p in self.phases) or 1
        self.base, self.span = float(base), float(span)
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
        pct = self.base + self.span * done / self.total
        last_pct, last_label, last_t = self._last
        if label != last_label or pct - last_pct >= 0.5 or time.time() - last_t > 5:
            store.job_progress(self.jid, pct, label)
            self._last = (pct, label, time.time())

    def label(self, text):
        store.job_progress(self.jid, max(0.0, self._last[0]), text)

    def finish(self, label="Finished"):
        store.job_progress(self.jid, self.base + self.span, label)


def _expected_start(sdir):
    """Seconds the previous start took (its 'Done (Xs)!'), plus JVM/plugin-loading slack."""
    secs = inventory.log_health(sdir).get("done_seconds")
    return (secs + 15) if secs else 90


# ---------------------------------------------------------------- helpers

def _write_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=1)


def _read_json(path):
    with open(path) as f:
        return json.load(f)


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


def _start_and_check(sid, sdir, log, changed_names=(), known=None, prog=None, expected=None, accept_sid=None):
    known = _known_issues(sdir) if known is None else known
    ok_keys = store.accepted_keys(accept_sid or sid)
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
    accepted = [i for i in issues if i["key"] in ok_keys]
    new = [i for i in issues if i["key"] not in known and i["key"] not in ok_keys]
    if accepted:
        log(f"{len(accepted)} error(s) you accepted as harmless aren't counted")
    if issues and not new:
        log("No new errors (the ones above were there before, or you accepted them)")
    status = "done"
    if not h["started"]:
        status = "failed_start"
    elif new:
        status = "done_with_errors"
    return {"started": h["started"], "issues": issues, "new_issues": new, "accepted": accepted,
            "issues_from_changes": ours, "_status": status}


def _fmt_secs(t):
    if t >= 60 and t % 60 == 0:
        return f"{t // 60} minute" + ("s" if t != 60 else "")
    return f"{t} second" + ("s" if t != 1 else "")


def _kind_of(server):
    try:
        return inventory.server_kind(inventory.identify_jar(os.path.join(planner.server_dir(server), server.get("executable") or "")))
    except Exception:
        return None


def warn_players(server, log, prog=None):
    """Count down in-game before a running server stops, when anyone is online. Proxies have no
    built-in broadcast, so their countdown goes to the backend servers with players (or the proxy
    command set in Settings)."""
    s = settings.get()
    total = int(s["warn_seconds"] or 0)
    sid = server["server_id"]
    if total <= 0:
        return
    try:
        online = crafty.players(sid)
    except crafty.CraftyError as e:
        log(f"Couldn't read the player count ({e}); not warning")
        return
    if not online:
        return
    targets = []
    if _kind_of(server) not in sources.PROXIES:
        targets = [(sid, "say {msg}")]
    elif s["warn_proxy_command"]:
        targets = [(sid, s["warn_proxy_command"])]
    else:
        for o in planner.list_servers():
            try:
                if o["server_id"] != sid and _kind_of(o) not in sources.PROXIES and crafty.players(o["server_id"]):
                    targets.append((o["server_id"], "say {msg}"))
            except Exception:
                pass
        if not targets:
            log(f"{online} player(s) on the proxy, but no backend server reports them and no proxy broadcast "
                "command is set in Settings; not warning")
            return
    marks = sorted({m for m in (600, 300, 120, 60, 30, 10, 5) if m < total} | {total}, reverse=True)
    log(f"{online} player(s) online; counting down {_fmt_secs(total)} in-game")
    for k, m in enumerate(marks):
        msg = s["warn_message"].replace("{time}", _fmt_secs(m))
        for tsid, tmpl in targets:
            try:
                crafty.command(tsid, tmpl.replace("{msg}", msg))
            except crafty.CraftyError as e:
                log(f"Couldn't send the in-game warning ({e}); stopping without it")
                return
        if prog:
            prog.label(f"Warning players ({_fmt_secs(m)})")
        t_end = time.time() + (m - (marks[k + 1] if k + 1 < len(marks) else 0))
        while time.time() < t_end:
            time.sleep(min(5, max(0.1, t_end - time.time())))
            try:
                if not crafty.players(sid):
                    log("Everyone has left; stopping now")
                    return
            except crafty.CraftyError:
                pass


def _stop(server, log, prog=None):
    """Warn players, then stop. Returns whether the server was running."""
    sid = server["server_id"]
    if not crafty.is_running(sid):
        return False
    warn_players(server, log, prog)
    if prog:
        prog.set("stop", 0)
    return crafty.stop(sid, log, (lambda f: prog.set("stop", f)) if prog else None)


def _created_since(sdir, names, t):
    """For jobs from before Craftsmith recorded new settings folders: a folder counts as created by
    the job only when every file in it is newer than the job (a folder that was there before would
    have older files)."""
    out = []
    for n in names:
        d = os.path.join(sdir, "plugins", n)
        if not n or not os.path.isdir(d) or os.path.islink(d):
            continue
        times = [os.path.getmtime(os.path.join(r, f)) for r, _, fs in os.walk(d) for f in fs]
        if all(ts >= t - 5 for ts in times):
            out.append(n)
    return out


def _data_dir(sdir, x):
    """A plugin's settings folder name under plugins/ (Paper: its name; Velocity: its id)."""
    for n in (x.get("name"), x.get("id")):
        if n:
            d = os.path.join(sdir, "plugins", n)
            if os.path.isdir(d) and not os.path.islink(d):
                return n
    return None


def _dir_size(path, cap=None):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
            if cap is not None and total > cap:
                return total
    return total


def _snapshot_configs(sdir, plugins, rb, manifest, log):
    """Copy each changed plugin's settings folder into the rollback: a newer version often rewrites
    its config on first start, and the older jar may not read that."""
    cap = int(settings.get()["config_snapshot_mb"]) * 1048576
    if cap <= 0:
        return
    for x in plugins:
        n = _data_dir(sdir, x)
        if not n:
            continue
        src = os.path.join(sdir, "plugins", n)
        size = _dir_size(src, cap)
        if size > cap:
            log(f"Not saving {x['name']}'s settings folder for rollback: it's over {cap // 1048576} MB")
            continue
        shutil.copytree(src, os.path.join(rb, "configs", n), symlinks=True)
        manifest.setdefault("configs", []).append({"dir": n, "name": x["name"]})
    if manifest.get("configs"):
        log("Saved settings folders for rollback: " + ", ".join(c["dir"] for c in manifest["configs"]))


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
    if p["mc_change"] and not req.get("_progress") and settings.get().get("require_rehearsal"):
        ok = passed_rehearsal(sid, p["target"])
        if not ok:
            raise RuntimeError(f"Settings ask for a passed rehearsal before moving to Minecraft {p['target']}, and "
                               f"{server.get('server_name')} has none from the last 14 days. Rehearse it first.")
        log(f"Rehearsal {ok['id']} passed for {p['target']}")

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

    # PlaceholderAPI add-ons (expansions): updates from eCloud, and removals
    exp_by_file = {e["file"]: e for e in p.get("expansions") or []}
    exp_rm = list(dict.fromkeys(req.get("expansion_removes") or []))
    exp_up = [f for f in dict.fromkeys(req.get("expansions") or []) if f not in exp_rm]
    missing = [f for f in exp_up + exp_rm if f not in exp_by_file]
    if missing:
        raise RuntimeError("PlaceholderAPI add-on not installed any more: " + ", ".join(missing))
    exp_items = []  # (expansion, eCloud entry, file name to install as)
    for f in exp_up:
        e = exp_by_file[f]
        c = e.get("latest")
        if not c:
            raise RuntimeError(f"{f}: eCloud has no download for it")
        new = os.path.basename(c["filename"])
        if not new.lower().endswith(".jar"):
            new = f
        exp_items.append((e, c, new))

    # new add-ons: resolve the exact versions now, plus the plugins they need (with_deps)
    kind, proxy = p["kind"], p["kind"] in sources.PROXIES
    stay = [x for x in p["plugins"] if x["file"] not in rm]
    adds = []  # [spec, candidate, descriptor, file name]
    pending = [dict(s) for s in req.get("installs") or []]
    seen = {(s["source"], s["ref"]) for s in pending}
    while pending:
        spec = pending.pop(0)
        opts = sources.versions(spec["source"], spec["ref"], kind, None if proxy else p["target"], None, 5)
        c = _pick_version(opts, spec.get("key"))
        label = spec.get("title") or spec["ref"]
        if not c:
            if spec.get("dep_of"):
                raise RuntimeError(f"{spec['dep_of']} needs {label}, but {sources.STORE_NAMES.get(spec['source'], spec['source'])} "
                                   "has no version Craftsmith can download for this server")
            raise RuntimeError(f"{label}: version {spec['key']} isn't offered for download any more")
        adds.append([spec, c, None, None])
        if spec.get("with_deps"):
            for dep in c.get("requires") or []:
                k = (dep["source"], dep["ref"])
                if k in seen or _dep_installed(dep, stay):
                    continue
                seen.add(k)
                title = dep.get("title") or (sources.modrinth_project(dep["ref"]) or {}).get("title") if dep["source"] == "modrinth" else dep["ref"]
                log(f"{label} needs {title or dep['ref']}; adding it to this job")
                pending.append({"source": dep["source"], "ref": dep["ref"], "key": None, "title": title or dep["ref"],
                                "dep_of": label, "with_deps": True})
        if len(adds) > 25:
            raise RuntimeError("more than 25 add-ons with their dependencies; install them in smaller batches")

    if not items and not srv and not adds and not rm and not exp_items and not exp_rm:
        return {"message": "nothing to do", "_status": "done"}

    # what stays installed, to check dependencies both ways
    have = {}
    for x in stay:
        for n in (x.get("name"), x.get("id")):
            if n:
                have[n.lower()] = x["file"]
    removed_names = {by_file[f]["name"].lower() for f in rm}

    running_now = crafty.is_running(sid)
    start_after = req.get("start_after", "auto")
    need_stop = bool(items or srv) or (bool(req.get("restart")) and (bool(running_now) or start_after is True))
    will_start = need_stop and (start_after is True or (start_after == "auto" and running_now))
    prog = Progress(jid, [("download", "Downloading", 10 if (items or srv or adds or exp_items) else 0),
                          ("backup", "Backing up", 35 if req.get("backup", True) else 0),
                          ("stop", "Stopping", 10 if need_stop and running_now else 0), ("swap", "Swapping files", 5),
                          ("start", "Starting", 40 if will_start else 0)], *(req.get("_progress") or (0, 100)))
    n_dl = len(items) + len(adds) + len(exp_items) + (1 if srv else 0)
    done_dl = 0

    # 1. download everything first, verify
    stage = os.path.join(config.DATA_DIR, "staging", str(jid))
    os.makedirs(stage, exist_ok=True)
    try:
        prog.set("download", 0)
        if srv:
            hit = dlcache.fetch(srv["url"], os.path.join(stage, "server.jar"), srv["hashes"],
                                f"{srv['project']} {srv['version']} b{srv['build']}")
            log(f"{'Reused' if hit else 'Downloaded'} {srv['filename']}" + (" from the download cache" if hit else ""))
            if not zipfile.is_zipfile(os.path.join(stage, "server.jar")):
                raise RuntimeError("downloaded server jar isn't a jar")
            done_dl += 1
        for x, c, _ in items:
            prog.set("download", done_dl / n_dl)
            dest = os.path.join(stage, "p_" + x["file"])
            hit = dlcache.fetch(c["url"], dest, c.get("hashes"), c.get("version"))
            log(f"{'Reused' if hit else 'Downloaded'} {x['name']} {c['version']}" + (" from the download cache" if hit else "")
                + ("" if c.get("hashes") else " (source gives no checksum)"))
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
            a.append(dest)
            hit = dlcache.fetch(c["url"], dest, c.get("hashes"), c.get("version"))
            log(f"{'Reused' if hit else 'Downloaded'} {spec.get('title') or spec['ref']} {c['version']} (new)"
                + (" from the download cache" if hit else "") + ("" if c.get("hashes") else " (source gives no checksum)"))
            d = inventory.read_descriptor(dest)
            if not d or not d.get("name"):
                raise RuntimeError(f"{spec.get('title') or spec['ref']}: the download isn't a plugin jar")
            name = d["name"]
            if spec.get("dep_of") and (name.lower() in have or (d.get("id") or "").lower() in have or name.lower() in new_names):
                log(f"{name} is already there; not adding it again")
                a[3] = ""  # skip
                done_dl += 1
                continue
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
        for e, c, _ in exp_items:
            prog.set("download", done_dl / n_dl)
            dest = os.path.join(stage, "e_" + e["file"])
            hit = dlcache.fetch(c["url"], dest, {}, c["version"])
            log(f"{'Reused' if hit else 'Downloaded'} PlaceholderAPI add-on {c['name']} {c['version']}"
                + (" from the download cache" if hit else ""))
            try:
                with zipfile.ZipFile(dest) as z:
                    if not any(n.endswith(".class") for n in z.namelist()):
                        raise RuntimeError(f"{c['name']}: the eCloud download has no classes in it")
            except zipfile.BadZipFile:
                raise RuntimeError(f"{c['name']}: the eCloud download isn't a jar") from None
            done_dl += 1
        adds = [a for a in adds if a[3] != ""]
        for spec, c, d, fname, _ in adds:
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
        perf_before = None
        if need_stop and running_now and not proxy and not req.get("_progress"):
            perf_before = measure(sid, sdir, log)
        known = _known_issues(sdir)
        expected = _expected_start(sdir)
        was_running = running_now
        if need_stop:
            prog.set("stop", 0)
            was_running = _stop(server, log, prog)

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
            if (settings.get().get("pin_update_url") or config.PANEL == "amp") and not req.get("_progress"):
                try:
                    crafty.set_update_url(sid, srv["url"])
                    log(f"Pointed {config.PANEL_NAME}'s Update button at this {'version' if config.PANEL == 'amp' else 'exact build'}")
                except Exception as e:
                    log(f"Couldn't point {config.PANEL_NAME}'s Update button at the new build: {e}")
        _snapshot_configs(sdir, [x for x, _, _ in items], rb, manifest, log)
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
        for spec, c, d, fname, staged in adds:
            target = os.path.join(sdir, "plugins", fname)
            tmp = target + ".craftsmith-new"
            shutil.copyfile(staged, tmp)
            _chown_like(tmp, os.path.join(sdir, "plugins"))
            os.replace(tmp, target)
            # settings folders that don't exist yet are the add-on's own: Roll back takes them away too
            new_dirs = [n for n in dict.fromkeys(x for x in (d.get("name"), d.get("id")) if x)
                        if not os.path.exists(os.path.join(sdir, "plugins", n))]
            manifest["added"].append({"file": fname, "name": d["name"], "version": c["version"], "new_dirs": new_dirs})
            log(f"Installed {d['name']} {c['version']} as plugins/{fname}")
            # keep updating it from where it came from (built-in sources already know their plugins)
            if d["name"].lower() not in sources.KNOWN and d["name"].lower() not in store.links():
                ref = spec["ref"]
                # installed from a pre-release channel: keep following it, or updates would find nothing
                if c.get("channel") not in (None, "release") and "@" not in ref and spec["source"] in sources.PRE_CAPABLE:
                    ref = f"{ref}@{c['channel']}"
                store.set_link(d["name"], spec["source"], ref)
        if exp_items or exp_rm:
            ed = _exp_dir(sdir)
            manifest["expansions"], manifest["expansions_removed"] = [], []
            os.makedirs(os.path.join(rb, "expansions"), exist_ok=True)
            for e, c, new in exp_items:
                old_path, new_path = os.path.join(ed, e["file"]), os.path.join(ed, new)
                shutil.copy2(old_path, os.path.join(rb, "expansions", e["file"]))
                tmp = new_path + ".craftsmith-new"
                shutil.copyfile(os.path.join(stage, "e_" + e["file"]), tmp)
                _chown_like(tmp, old_path)
                os.replace(tmp, new_path)
                if new != e["file"]:
                    os.remove(old_path)
                manifest["expansions"].append({"file": e["file"], "new_file": new, "name": c["name"],
                                               "from": e.get("version") or "?", "to": c["version"]})
                log(f"PlaceholderAPI add-on {c['name']}: {e.get('version') or '?'} -> {c['version']}"
                    + (f" ({e['file']} -> {new})" if new != e["file"] else ""))
            if exp_rm:
                park = _exp_dir(sdir, disabled=True)
                if not os.path.isdir(park):
                    os.makedirs(park)
                    try:  # same owner as expansions/ (not _chown_like: that sets a file's mode)
                        st = os.stat(ed)
                        os.chown(park, st.st_uid, st.st_gid)
                    except OSError:
                        pass
                for f in exp_rm:
                    shutil.copy2(os.path.join(ed, f), os.path.join(rb, "expansions", f))
                    shutil.move(os.path.join(ed, f), os.path.join(park, f))
                    manifest["expansions_removed"].append({"file": f, "name": exp_by_file[f]["name"]})
                    log(f"Removed PlaceholderAPI add-on {f} (kept in plugins/PlaceholderAPI/expansions-disabled)")
        _write_json(os.path.join(rb, "manifest.json"), manifest)
        _prune_rollbacks(sid)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    # 5. start and read the log
    changed = [x["name"] for x, _, _ in items] + [a["name"] for a in manifest["added"]]
    if need_stop and (start_after is True or (start_after == "auto" and was_running)):
        prog.set("start", 0)
        res = _start_and_check(sid, sdir, log, changed, known, prog, expected, req.get("_accept_sid"))
    elif need_stop:
        log("Server was stopped before; leaving it stopped")
        res = {"_status": "done"}
    else:
        res = {"_status": "done"}
        if running_now and (exp_items or exp_rm) and not (adds or rm):
            try:
                crafty.command(sid, "papi reload")
                log("Ran /papi reload, so the PlaceholderAPI add-on changes are live now")
            except Exception as e:
                log(f"Couldn't run /papi reload ({e}); the add-on changes load at the next restart")
        else:
            log("Changes load at the next restart" if running_now else "The server is stopped; changes load when it starts")
    res["manifest"] = manifest
    if perf_before:
        res["perf"] = {"before": perf_before}
    return res


def _exp_dir(sdir, disabled=False):
    return os.path.join(sdir, "plugins", "PlaceholderAPI", "expansions-disabled" if disabled else "expansions")


def passed_rehearsal(sid, target, days=14):
    """The newest rehearsal of this server for `target` that started cleanly (errors you accepted
    don't count against it), from the last `days` days."""
    for j in store.jobs(sid, limit=200):
        if j["kind"] == "rehearse" and j["status"] == "done" and (j.get("request") or {}).get("target") == target \
                and (j.get("finished") or 0) > time.time() - days * 86400:
            return j
    return None


def _pick_version(opts, key):
    """An exact version by key, or (key None, for a dependency) the newest that declares this
    Minecraft version, else the newest."""
    ok = [v for v in opts if v.get("url")]
    if key:
        return next((v for v in ok if v.get("key") == key), None)
    return next((v for v in ok if v.get("mc_ok") is not False), ok[0] if ok else None)


def _dep_installed(dep, plugins):
    norm = lambda s: re.sub(r"[^a-z0-9]", "", (s or "").lower())
    ref = (dep.get("ref") or "").lower()
    for x in plugins:
        if dep["source"] == "modrinth" and (x.get("modrinth_project") or "").lower() == ref:
            return True
        if x.get("source") == dep["source"] and (x.get("ref") or "").split("@")[0].lower() == ref:
            return True
        if norm(x.get("name")) and norm(x.get("name")) in (norm(dep.get("ref")), norm(dep.get("title"))):
            return True
    return False


def _install(jid, server, req, log):
    """The Add-ons tab's Install: req {source, ref, key, restart, backup}."""
    specs = req.get("installs") or [{"source": req["source"], "ref": req["ref"], "key": req["key"],
                                      "with_deps": bool(req.get("with_deps", True))}]
    return _apply(jid, server, {"installs": specs,
                                "backup": bool(req.get("backup")), "restart": bool(req.get("restart"))}, log)


def _remove(jid, server, req, log):
    """The Add-ons tab's Remove: req {files, restart, backup}."""
    return _apply(jid, server, {"removes": list(req.get("files") or []),
                                "backup": bool(req.get("backup")), "restart": bool(req.get("restart"))}, log)


def _prune_rollbacks(sid):
    base = os.path.join(config.DATA_DIR, "rollback", sid)
    jobs = sorted((d for d in os.listdir(base) if d.isdigit()), key=int)
    for d in jobs[:-int(settings.get()["keep_rollbacks"])]:
        shutil.rmtree(os.path.join(base, d), ignore_errors=True)


def rollbacks(sid):
    base = os.path.join(config.DATA_DIR, "rollback", sid)
    out = []
    if os.path.isdir(base):
        for d in sorted((d for d in os.listdir(base) if d.isdigit()), key=int, reverse=True):
            try:
                m = _read_json(os.path.join(base, d, "manifest.json"))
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
    m = _read_json(os.path.join(rb, "manifest.json"))
    if m.get("mc_from") and m.get("mc_to") and m["mc_from"] != m["mc_to"] and not req.get("force"):
        raise RuntimeError(f"job {req['job']} moved Minecraft {m['mc_from']} -> {m['mc_to']}; the world has been "
                           "upgraded, so an older jar can't load it. Restore the Crafty backup instead "
                           "(or roll back with force if you know the world wasn't opened).")
    known = _known_issues(sdir)
    expected = _expected_start(sdir)
    prog = Progress(jid, [("stop", "Stopping", 20), ("swap", "Restoring files", 10), ("start", "Starting", 70)])
    prog.set("stop", 0)
    was_running = _stop(server, log, prog)
    prog.set("swap", 0)
    for c in m.get("configs") or []:
        cur = os.path.join(sdir, "plugins", c["dir"])
        if os.path.isdir(cur):
            keep = os.path.join(rb, "configs-before-rollback", c["dir"])
            shutil.rmtree(keep, ignore_errors=True)
            os.makedirs(os.path.dirname(keep), exist_ok=True)
            shutil.move(cur, keep)
        shutil.copytree(os.path.join(rb, "configs", c["dir"]), cur, symlinks=True)
        log(f"{c['name']}'s settings folder back to how it was before job {req['job']}")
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
        dirs = x["new_dirs"] if "new_dirs" in x else _created_since(sdir, [x["name"]], m.get("time") or 0)
        for n in dirs:
            src = os.path.join(sdir, "plugins", n)
            if not os.path.isdir(src) or os.path.islink(src):
                continue
            dest = os.path.join(rb, "created-folders", n)
            shutil.rmtree(dest, ignore_errors=True)
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            shutil.move(src, dest)
            log(f"Moved {x['name']}'s settings folder plugins/{n} into job {req['job']}'s rollback copy")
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
    ed = _exp_dir(sdir)
    for x in m.get("expansions") or []:
        new = os.path.join(ed, x.get("new_file") or x["file"])
        if x.get("new_file") and x["new_file"] != x["file"] and os.path.exists(new):
            os.remove(new)
        dest = os.path.join(ed, x["file"])
        shutil.copy2(os.path.join(rb, "expansions", x["file"]), dest + ".craftsmith-new")
        _chown_like(dest + ".craftsmith-new", ed)
        os.replace(dest + ".craftsmith-new", dest)
        log(f"PlaceholderAPI add-on {x['name']} back to {x['from']}")
    for x in m.get("expansions_removed") or []:
        dest = os.path.join(ed, x["file"])
        if not os.path.exists(dest):
            shutil.copy2(os.path.join(rb, "expansions", x["file"]), dest + ".craftsmith-new")
            _chown_like(dest + ".craftsmith-new", ed)
            os.replace(dest + ".craftsmith-new", dest)
        parked = os.path.join(_exp_dir(sdir, disabled=True), x["file"])
        if os.path.exists(parked):
            os.remove(parked)
        log(f"Put back PlaceholderAPI add-on {x['file']}")
    with open(os.path.join(rb, "UNDONE"), "w") as f:
        f.write(str(time.time()))
    if was_running or req.get("start_after"):
        prog.set("start", 0)
        return _start_and_check(sid, sdir, log, [x["name"] for x in m["plugins"] + (m.get("added") or [])], known, prog, expected)
    return {"_status": "done"}


def _restore_backup(jid, server, req, log):
    """Restore a Crafty backup zip in place. req: {backup_id, file}"""
    sid = server["server_id"]
    prog = Progress(jid, [("stop", "Stopping", 10), ("restore", "Restoring backup", 60), ("start", "Starting", 30)])
    prog.set("stop", 0)
    was_running = _stop(server, log, prog)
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
        _stop(server, log, prog)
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
