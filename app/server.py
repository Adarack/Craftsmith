"""Craftsmith web UI + JSON API (stdlib http.server)."""
import datetime, json, os, re, threading, time, traceback, urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import addons, checks, config, crafty, dlcache, files, housekeeping, inventory, jobs, net, planner, settings, sources, store

HERE = os.path.dirname(os.path.abspath(__file__))
_plans = {}  # (sid, target) -> (time, plan)
_plans_lock = threading.Lock()
_summary_lock = threading.Lock()
_queue_lock = threading.Lock()
_pending_lock = threading.Lock()
QUEUE_KINDS = ("apply", "install", "remove")
PLAN_TTL = 600


def get_server(sid):
    if not re.fullmatch(r"[a-z0-9-]+", sid or ""):
        raise KeyError(sid)
    s = crafty.server(sid)
    if not s:
        raise KeyError(sid)
    return s


def cached_plan(sid, target=None, refresh=False):
    key = (sid, target or "")
    with _plans_lock:
        hit = _plans.get(key)
    if hit and not refresh and time.time() - hit[0] < PLAN_TTL and not store.active_job(sid):
        return hit[1]
    busy = store.active_job(sid)
    p = planner.plan(get_server(sid), target)
    if not busy:  # a plan made mid-job (before the swap) would be stale once the job ends
        with _plans_lock:
            _plans[key] = (time.time(), p)
        if not target:
            save_summary(sid, summarize(p))
    return p


def forget(sid):
    with _plans_lock:
        for k in [k for k in _plans if k[0] == sid]:
            _plans.pop(k, None)


def save_summary(sid, entry):
    """Update one server's row in the server list."""
    with _summary_lock:
        s = store.kv_get("summary", {})
        s[sid] = entry
        store.kv_set("summary", s)


def refresh_server(sid):
    """Recheck one server after something changed it, so the list and detail aren't stale."""
    forget(sid)
    try:
        cached_plan(sid, None, refresh=True)
    except Exception:
        traceback.print_exc()


def refresh_later(sid):
    threading.Thread(target=refresh_server, args=(sid,), daemon=True).start()


def _ids(v):
    ids = [x for x in (v or "").split(",") if x]
    if any(not re.fullmatch(r"[a-z0-9-]+", x) for x in ids):
        raise ValueError("bad server id")
    return ids


def _addon_overview(sid):
    """What the Add-ons tab needs about one server (no update lookups)."""
    try:
        o = planner.overview(get_server(sid))
    except Exception as e:
        return {"id": sid, "error": str(e)}
    j = o.get("jar") or {}
    keep = ("name", "id", "file", "version", "store", "store_name", "source", "ref", "modrinth_project")
    return {"id": o["id"], "name": o["name"], "running": o.get("running"), "error": o.get("error"),
            "kind": o.get("kind"), "project": j.get("project"), "mc": j.get("mc"), "version": j.get("version"),
            "plugins": [{k: p.get(k) for k in keep} for p in o.get("plugins") or []],
            "disabled": o.get("disabled") or [], "removed": _removed(sid), "job": o.get("job")}


def _removed(sid):
    try:
        return housekeeping.removed(get_server(sid))
    except Exception:
        return []


# ---------------------------------------------------------------- the queue: changes saved to run later

def queue_items():
    return store.kv_get("queue", [])


def queue_add(sid, kind, request, summary):
    if kind not in QUEUE_KINDS or not isinstance(request, dict):
        raise ValueError("bad queue item")
    server = get_server(sid)
    with _queue_lock:
        q = queue_items()
        nid = int(store.kv_get("queue_seq", 0)) + 1
        store.kv_set("queue_seq", nid)
        item = {"id": nid, "server_id": sid, "server_name": server.get("server_name"), "kind": kind,
                "request": request, "summary": [str(x)[:300] for x in (summary or [])][:60], "created": time.time(),
                "user": getattr(jobs._who, "user", None)}
        q.append(item)
        store.kv_set("queue", q)
    return item


def queue_edit(fn):
    with _queue_lock:
        q = fn(queue_items())
        store.kv_set("queue", q)
        return q


def merge(items):
    """A server's queued items -> one apply request (one backup, one stop/start). Later items win
    for the same plugin; a remove wins over an update of the same file."""
    m = {"target": None, "server_build": False, "plugins": [], "replace": [], "pins": {}, "installs": [],
         "removes": [], "force": False, "backup": False, "restart": False, "start_after": "auto"}
    for it in items:
        r = it["request"]
        if it["kind"] == "apply":
            m["target"] = r.get("target") or m["target"]
            m["server_build"] = m["server_build"] or bool(r.get("server_build"))
            for f in r.get("plugins") or []:
                m["plugins"].append(f)
            for f in r.get("replace") or []:
                m["replace"].append(f)
            for f, k in (r.get("pins") or {}).items():
                m["pins"][f] = k
                m["plugins"] = [x for x in m["plugins"] if x != f]
                m["replace"] = [x for x in m["replace"] if x != f]
            m["force"] = m["force"] or bool(r.get("force"))
            m["backup"] = m["backup"] or r.get("backup", True) is not False
            m["restart"] = True
        elif it["kind"] == "install":
            for spec in r.get("installs") or []:
                m["installs"] = [s for s in m["installs"] if (s["source"], s["ref"]) != (spec["source"], spec["ref"])] + [spec]
            m["backup"] = m["backup"] or bool(r.get("backup"))
            m["restart"] = m["restart"] or bool(r.get("restart"))
        elif it["kind"] == "remove":
            m["removes"] += [f for f in r.get("files") or [] if f not in m["removes"]]
            m["backup"] = m["backup"] or bool(r.get("backup"))
            m["restart"] = m["restart"] or bool(r.get("restart"))
    m["plugins"] = list(dict.fromkeys(m["plugins"]))
    m["replace"] = list(dict.fromkeys(m["replace"]))
    return m


def queue_run(sid=None):
    """Start the queued items (all, or one server's) as one batch job per server, in queue order."""
    out = []
    with _queue_lock:
        q = queue_items()
        groups = {}
        for it in q:
            if not sid or it["server_id"] == sid:
                groups.setdefault(it["server_id"], []).append(it)
        started = set()
        for s, its in groups.items():
            try:
                server = get_server(s)
                req = merge(its)
                req["batch"] = [{"kind": it["kind"], "summary": it["summary"]} for it in its]
                forget(s)
                by = getattr(jobs._who, "user", None) or "the schedule"
                who = sorted({it.get("user") for it in its if it.get("user")})
                user = by + (f" (queued by {', '.join(who)})" if who and who != [by] else "")
                out.append({"id": s, "name": server.get("server_name"), "job": jobs.submit(server, "batch", req, user), "items": len(its)})
                started |= {it["id"] for it in its}
            except Exception as e:
                out.append({"id": s, "name": its[0].get("server_name"), "error": str(e), "items": len(its)})
        store.kv_set("queue", [it for it in q if it["id"] not in started])
    return out


# ---------------------------------------------------------------- running the queue later

def schedule_due(sched, now, last_day):
    """(window start, window end) when the daily run should begin at `now`, else None."""
    if not sched.get("enabled"):
        return None
    h, m = (int(x) for x in sched["time"].split(":"))
    at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    end = at + datetime.timedelta(minutes=int(sched.get("window_minutes", 120)))
    if at <= now < end and last_day != at.date().isoformat():
        return at, end
    return None


def next_scheduled(sched, now):
    if not sched.get("enabled"):
        return None
    h, m = (int(x) for x in sched["time"].split(":"))
    at = now.replace(hour=h, minute=m, second=0, microsecond=0)
    return at if at > now else at + datetime.timedelta(days=1)


def queue_note(text):
    notes = store.kv_get("queue_notes", []) or []
    store.kv_set("queue_notes", ([{"time": time.time(), "text": text}] + notes)[:12])


def set_pending(sids, when_empty=True, until=None, why="manual"):
    with _pending_lock:
        pend = store.kv_get("queue_pending", {}) or {}
        for s in sids:
            pend[s] = {"when_empty": when_empty, "until": until, "why": why, "since": time.time()}
        store.kv_set("queue_pending", pend)


def cancel_pending(sid=None):
    with _pending_lock:
        pend = store.kv_get("queue_pending", {}) or {}
        pend = {k: v for k, v in pend.items() if sid and k != sid}
        store.kv_set("queue_pending", pend)


def queue_tick(now=None):
    """Once a minute: start the daily scheduled run, and run servers that are waiting to be empty."""
    now = now or datetime.datetime.now()
    q = queue_items()
    sched = settings.get()["schedule"]
    due = schedule_due(sched, now, store.kv_get("queue_sched_day"))
    if due:
        store.kv_set("queue_sched_day", due[0].date().isoformat())
        sids = sorted({it["server_id"] for it in q})
        if sids:
            set_pending(sids, bool(sched.get("when_empty")), due[1].timestamp(), "schedule")
            queue_note(f"Scheduled run started for {len(sids)} server(s)"
                       + (" (each waits until nobody is online)" if sched.get("when_empty") else ""))
    with _pending_lock:
        pend = store.kv_get("queue_pending", {}) or {}
    ready, drop = [], []
    for sid, pd in pend.items():
        its = [it for it in q if it["server_id"] == sid]
        if not its:
            drop.append(sid)
            continue
        if store.active_job(sid):
            continue
        if pd.get("until") and now.timestamp() > pd["until"]:
            drop.append(sid)
            queue_note(f"{its[0]['server_name']}: players were online the whole window, so its changes stay queued")
            continue
        if pd.get("when_empty"):
            try:
                if crafty.players(sid):
                    continue
            except Exception:
                continue
        ready.append(sid)
    for sid in ready:
        for r in queue_run(sid):
            queue_note(f"{r['name']}: " + (f"started job {r['job']} ({r['items']} change(s))" if r.get("job") else f"couldn't start: {r['error']}"))
        drop.append(sid)
    if drop:
        with _pending_lock:
            pend = store.kv_get("queue_pending", {}) or {}
            for sid in drop:
                pend.pop(sid, None)
            store.kv_set("queue_pending", pend)


def queue_scheduler():
    time.sleep(15)
    pruned = 0
    while True:
        try:
            if crafty.configured():
                queue_tick()
            if time.time() - pruned > 3600:
                dlcache.prune()
                pruned = time.time()
        except Exception:
            traceback.print_exc()
        time.sleep(30)


def summarize(p):
    j = p.get("jar") or {}
    return {"id": p["id"], "name": p["name"], "running": p.get("running"), "error": p.get("error"),
            "project": j.get("project"), "mc": j.get("mc"), "version": j.get("version"), "build": j.get("build"),
            "server_update": ({k: p["server_update"][k] for k in ("version", "build")} if p.get("server_update") else None),
            "counts": p.get("counts", {}), "plugins": len(p.get("plugins") or []),
            "issues": len((p.get("health") or {}).get("issues") or []), "duplicates": len(p.get("duplicates") or {}),
            "warnings": len(p.get("warnings") or []), "checked": p.get("checked"), "job": p.get("job")}


def check_all(notify=False):
    # Discord compares with what the last scheduled check announced, not the live summary: single-server
    # refreshes keep that current, so an update first seen in the UI would never be announced.
    # (Before 0.4.1 there was no "notified" record; the summary as it stood is the closest thing.)
    prev = store.kv_get("notified")
    if prev is None:
        prev = store.kv_get("summary", {})
    out = {}
    for s in planner.list_servers():
        try:
            out[s["server_id"]] = summarize(cached_plan(s["server_id"], None, refresh=True))
        except Exception as e:
            out[s["server_id"]] = {"id": s["server_id"], "name": s.get("server_name"), "error": str(e)}
    with _summary_lock:
        store.kv_set("summary", out)
    store.kv_set("last_check", time.time())
    if notify:
        store.kv_set("notified", {k: {"counts": v.get("counts"), "server_update": v.get("server_update")}
                                  for k, v in out.items()})
    if notify and config.DISCORD_WEBHOOK_URL:
        lines = []
        for sid, v in out.items():
            n = (v.get("counts") or {}).get("update", 0)
            old = ((prev.get(sid) or {}).get("counts") or {}).get("update", 0)
            su = v.get("server_update")
            if n > old or (su and su != (prev.get(sid) or {}).get("server_update")):
                lines.append(f"**{v['name']}**: {n} plugin update(s)" + (f", {v['project']} build {su['build']}" if su else ""))
        if lines:
            try:
                net.post_json(config.DISCORD_WEBHOOK_URL, {"content": "Craftsmith found updates:\n" + "\n".join(lines)})
            except Exception:
                pass
    return out


def scheduler():
    time.sleep(20)
    while True:
        try:
            if crafty.configured():
                net.clear_cache()
                check_all(notify=True)
        except Exception:
            traceback.print_exc()
        time.sleep(max(1, config.CHECK_INTERVAL_HOURS) * 3600)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        raw = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _user(self):
        """Who is asking: the Authentik username when the request came through the trusted proxy,
        otherwise 'direct (<ip>)' (a header from anywhere else could be made up)."""
        ip = self.client_address[0]
        name = (self.headers.get("X-authentik-username") or "").strip()
        if name and ip in config.TRUSTED_PROXIES:
            return name[:64]
        return f"direct ({ip})"

    def _route(self, method):
        jobs.set_user(self._user())
        u = urllib.parse.urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        a = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
        try:
            return self._dispatch(method, path, a)
        except KeyError as e:
            return self._send(404, {"error": f"not found: {e}"})
        except (ValueError, crafty.CraftyError) as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:
            traceback.print_exc()
            return self._send(500, {"error": str(e)})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def _dispatch(self, method, path, a):
        if method == "GET" and path in ("/", "/index.html"):
            return self._send(200, open(os.path.join(HERE, "ui.html"), "rb").read(), "text/html; charset=utf-8")
        if path == "/healthz":
            return self._send(200, {"ok": True})
        if method == "GET" and path == "/api/status":
            st = {"version": config.VERSION, "panel": config.PANEL_NAME, "crafty": crafty.configured(), "last_check": store.kv_get("last_check"),
                  "interval_hours": config.CHECK_INTERVAL_HOURS, "prerelease": config.ALLOW_PRERELEASE}
            if crafty.configured():
                try:
                    crafty.servers()
                    st["crafty_ok"] = True
                except Exception as e:
                    st["crafty_ok"], st["crafty_error"] = False, str(e)
            return self._send(200, st)
        if method == "GET" and path == "/api/servers":
            summary = store.kv_get("summary") or {}
            live = []
            for s in planner.list_servers():
                v = dict(summary.get(s["server_id"]) or {"id": s["server_id"], "name": s.get("server_name")})
                v["name"] = s.get("server_name")
                try:
                    v["running"] = crafty.is_running(s["server_id"])
                except Exception:
                    v["running"] = None
                v["job"] = store.active_job(s["server_id"])
                live.append(v)
            return self._send(200, {"servers": live, "last_check": store.kv_get("last_check")})
        if method == "POST" and path == "/api/check":
            net.clear_cache()
            return self._send(200, {"summary": check_all()})
        if method == "GET" and path == "/api/readiness":
            target = a.get("target")
            if not target:
                raise ValueError("target is required")
            rows, proxies = [], []
            for s in planner.list_servers():
                try:
                    p = cached_plan(s["server_id"], None)
                    if p.get("kind") not in sources.PROXIES:
                        p = cached_plan(s["server_id"], target)
                    else:
                        pchecks = planner.proxy_checks(p, target)
                        by_name = {x["name"]: x for x in p.get("plugins") or []}
                        for c in pchecks:
                            x = by_name.get(c.get("plugin"))
                            if c["ok"] is False and x and x.get("status") == "update":
                                c["note"] += f" (an update to {x['candidate']['version']} is available)"
                        if pchecks[0]["ok"] is False and p.get("server_update"):
                            pchecks[0]["note"] += f" (build {p['server_update']['build']} is available)"
                        proxies.append({"id": p["id"], "name": p["name"], "checks": pchecks,
                                        "blockers": [f"{c['what']}: {c['note']}" for c in pchecks if c["ok"] is False]})
                        continue
                    reh = next((j for j in store.jobs(p["id"], limit=200) if j["kind"] == "rehearse"
                                and (j.get("request") or {}).get("target") == target), None)
                    rows.append({"id": p["id"], "name": p["name"], "mc": (p.get("jar") or {}).get("mc"),
                                 "rehearsal": {"job": reh["id"], "status": reh["status"], "finished": reh.get("finished")} if reh else None,
                                 "blockers": p.get("blockers", []), "hard_blockers": p.get("hard_blockers", []),
                                 "warnings": p.get("warnings", []), "updates": (p.get("counts") or {}).get("update", 0)})
                except Exception as e:
                    rows.append({"id": s["server_id"], "name": s.get("server_name"), "error": str(e)})
            return self._send(200, {"target": target, "servers": rows, "proxies": proxies})
        if method == "GET" and path == "/api/mc-versions":
            return self._send(200, {"paper": sources.fill_versions("paper")[:30]})
        if method == "POST" and path == "/api/links":
            b = self._body()
            src = b.get("source") or ""
            if src and src not in sources.SOURCES:
                raise ValueError("unknown source")
            store.set_link(b["name"], src, (b.get("ref") or "").strip())
            with _plans_lock:
                _plans.clear()
            return self._send(200, {"ok": True})
        if method == "GET" and path == "/api/addons/installed":
            return self._send(200, {"servers": [_addon_overview(sid) for sid in _ids(a.get("servers"))]})
        if method == "GET" and path in ("/api/addons/search", "/api/addons/versions"):
            o = planner.overview(get_server(a.get("server") or ""))
            if o.get("error"):
                raise ValueError(o["error"])
            kind, mc = o["kind"], (o.get("jar") or {}).get("mc")
            if path.endswith("/search"):
                r = addons.search(a.get("q"), a.get("source") or "all", kind, mc)
                others = [_addon_overview(x) for x in _ids(a.get("targets")) if x != o["id"]]
                targets = [(o["id"], o["name"], o["plugins"])] + [(x["id"], x["name"], x["plugins"]) for x in others if not x.get("error")]
                for g in r["groups"]:
                    addons.mark_installed(g["results"], o["plugins"])
                    addons.installed_on(g["results"], targets)
                return self._send(200, dict(r, kind=kind, mc=mc))
            src, ref = a.get("source"), a.get("ref")
            if src not in sources.SOURCES or not ref:
                raise ValueError("source and ref are required")
            proxy = kind in sources.PROXIES
            vs = [v for v in sources.versions(src, ref, kind, None if proxy else mc, None, 5) if v.get("url")]
            ids = sorted({d["ref"] for v in vs for d in v.get("requires") or [] if d["source"] == "modrinth" and not d.get("title")})
            if ids:
                try:
                    titles = {x["id"]: x["title"] for x in net.get_json(f"{sources.MODRINTH}/projects?" + net.qs(ids=ids), 3600) or []}
                    for v in vs:
                        for d in v.get("requires") or []:
                            d.setdefault("title", titles.get(d["ref"]))
                except Exception:
                    pass
            only_pre = bool(vs) and all(v.get("channel") not in (None, "release") for v in vs)
            return self._send(200, {"versions": vs, "kind": kind, "mc": mc, "running": o.get("running"), "only_pre": only_pre})
        if path == "/api/queue" and method == "GET":
            sched = settings.get()["schedule"]
            nxt = next_scheduled(sched, datetime.datetime.now())
            return self._send(200, {"items": queue_items(), "jobs": store.jobs(limit=40),
                                    "pending": store.kv_get("queue_pending", {}) or {},
                                    "notes": store.kv_get("queue_notes", []) or [], "schedule": sched,
                                    "next_run": nxt.timestamp() if nxt else None})
        if path == "/api/settings":
            if method == "POST":
                settings.update(self._body())
            own = []
            if settings.get()["backup_mode"] == "own" and crafty.configured():
                for s in planner.list_servers():
                    try:
                        conf, problem = crafty.own_backup_status(s["server_id"])
                    except Exception as e:
                        conf, problem = None, str(e)
                    own.append({"id": s["server_id"], "name": s.get("server_name"), "ok": bool(conf), "problem": problem,
                                "keeps": (conf or {}).get("max_backups")})
            return self._send(200, {"settings": settings.get(), "discord": bool(config.DISCORD_WEBHOOK_URL),
                                    "env_backup_name": config.CRAFTY_BACKUP_NAME, "own_backups": own})
        if path == "/api/storage" and method == "GET":
            names = {s["server_id"]: s.get("server_name") for s in planner.list_servers()}
            return self._send(200, housekeeping.usage(names))
        if path == "/api/storage/clean" and method == "POST":
            b = self._body()
            keep = b.get("keep")
            return self._send(200, {"freed": housekeeping.clean(b.get("area"), None if keep is None else int(keep), b.get("server"))})
        if path.startswith("/api/queue/") and method == "POST":
            b, act = self._body(), path.rsplit("/", 1)[1]
            if act == "add":
                return self._send(200, {"item": queue_add(b.get("server") or "", b.get("kind"), b.get("request"), b.get("summary"))})
            if act == "delete":
                return self._send(200, {"items": queue_edit(lambda q: [x for x in q if x["id"] != int(b["id"])])})
            if act == "clear":
                return self._send(200, {"items": queue_edit(lambda q: [x for x in q if b.get("server") and x["server_id"] != b["server"]])})
            if act == "move":
                def mv(q):
                    i = next((k for k, x in enumerate(q) if x["id"] == int(b["id"])), None)
                    j = None if i is None else i + (1 if int(b.get("dir", 1)) > 0 else -1)
                    if i is not None and 0 <= j < len(q):
                        q[i], q[j] = q[j], q[i]
                    return q
                return self._send(200, {"items": queue_edit(mv)})
            if act == "when-empty":
                q = queue_items()
                sids = [b["server"]] if b.get("server") else sorted({it["server_id"] for it in q})
                if b.get("cancel"):
                    cancel_pending(b.get("server"))
                else:
                    set_pending([s for s in sids if any(it["server_id"] == s for it in q)])
                return self._send(200, {"pending": store.kv_get("queue_pending", {}) or {}})
            if act == "run":
                return self._send(200, {"started": queue_run(b.get("server") or None), "items": queue_items()})
            raise KeyError(path)
        m = re.fullmatch(r"/api/jobs/(\d+)/(cancel|retry)", path)
        if method == "POST" and m:
            if m.group(2) == "cancel":
                jobs.cancel(int(m.group(1)))
                return self._send(200, {"ok": True})
            return self._send(200, {"job": jobs.retry(int(m.group(1)))})
        m = re.fullmatch(r"/api/jobs/(\d+)", path)
        if method == "GET" and m:
            j = store.job(int(m.group(1)))
            if not j:
                raise KeyError(m.group(1))
            return self._send(200, j)
        if method == "GET" and path == "/api/jobs":
            return self._send(200, {"jobs": store.jobs(limit=50)})

        if path == "/api/accepted":
            if method == "POST":
                b = self._body()
                scope = b.get("scope") or "*"
                if scope != "*" and not re.fullmatch(r"[a-z0-9-]+", scope):
                    raise ValueError("bad scope")
                if not b.get("key"):
                    raise ValueError("key is required")
                if b.get("remove"):
                    store.unaccept(scope, b["key"])
                else:
                    store.accept(scope, b["key"], (b.get("subject") or "")[:300], getattr(jobs._who, "user", None))
            return self._send(200, {"accepted": store.accepted()})
        if method == "POST" and path == "/api/rehearse-all":
            target = (self._body() or {}).get("target")
            if not target:
                raise ValueError("target is required")
            box = settings.get().get("sandbox_server")
            if not box:
                raise ValueError("set a sandbox server in Settings first")
            out = []
            for s in planner.list_servers():
                if s["server_id"] == box:
                    continue
                try:
                    p = cached_plan(s["server_id"], target, refresh=True)
                    if p.get("kind") in sources.PROXIES or p.get("error"):
                        continue
                    if p.get("hard_blockers"):
                        out.append({"id": s["server_id"], "name": s.get("server_name"), "error": "; ".join(p["hard_blockers"])})
                        continue
                    req = {"target": target, "server_build": bool(p.get("server_update")), "force": True,
                           "plugins": [x["file"] for x in p["plugins"] if x.get("status") == "update"]}
                    out.append({"id": s["server_id"], "name": s.get("server_name"), "job": jobs.submit(s, "rehearse", req)})
                except Exception as e:
                    out.append({"id": s["server_id"], "name": s.get("server_name"), "error": str(e)})
            return self._send(200, {"target": target, "started": out})
        if method == "GET" and path == "/api/checks/forwarding":
            return self._send(200, {"servers": checks.forwarding()})
        if method == "GET" and path == "/api/bedrock":
            return self._send(200, {"servers": checks.bedrock()})
        if method == "GET" and path == "/api/compare":
            ids = _ids(a.get("servers"))
            srv = []
            for i in ids:
                s = get_server(i)
                srv.append((i, s.get("server_name"), planner.server_dir(s)))
            return self._send(200, checks.compare(a.get("folder") or "", srv))

        m = re.fullmatch(r"/api/servers/([a-z0-9-]+)(?:/([a-z-]+))?", path)
        if not m:
            raise KeyError(path)
        sid, sub = m.group(1), m.group(2)
        if method == "GET" and sub is None:
            if a.get("refresh") == "1":
                net.fresh()  # Refresh is a check for updates: ask the sources again
            return self._send(200, cached_plan(sid, a.get("target") or None, refresh=a.get("refresh") == "1"))
        if method == "GET" and sub == "plugin-log":
            sdir = planner.server_dir(get_server(sid))
            fname = os.path.basename(a.get("file") or "")
            jar = os.path.join(sdir, "plugins", fname)
            if not fname.lower().endswith(".jar") or not os.path.isfile(jar):
                raise ValueError("no such plugin file")
            try:
                logs = max(1, min(30, int(a.get("logs") or 1)))
            except ValueError:
                logs = 1
            desc = inventory.read_descriptor(jar) or {}
            r = inventory.plugin_log(sdir, desc, fname, logs)
            return self._send(200, dict(r, plugin=desc.get("name") or fname, file=fname))
        if method == "GET" and sub in ("files", "file", "file-history"):
            server = get_server(sid)
            if sub == "files":
                return self._send(200, files.listing(server, a.get("path", "")))
            if sub == "file":
                return self._send(200, files.read(server, a.get("path", "")))
            if a.get("version"):
                return self._send(200, files.old_version(server, a.get("path", ""), a["version"]))
            return self._send(200, {"versions": files.history(server, a.get("path", ""))})
        if method == "GET" and sub == "jobs":
            return self._send(200, {"jobs": store.jobs(sid), "rollbacks": jobs.rollbacks(sid)})
        if method == "GET" and sub == "backups":
            conf = crafty.pick_backup(sid, lambda m: None, create=False)
            zips = sorted((str(f).rsplit("/", 1)[-1] for f in crafty.backup_files(sid, conf["backup_id"])), reverse=True) if conf else []
            return self._send(200, {"config": conf, "files": zips[:30]})
        if method != "POST":
            raise KeyError(path)
        b = self._body()
        server = get_server(sid)
        if sub == "rehearse":
            pins = b.get("pins") or {}
            if not isinstance(pins, dict):
                raise ValueError("pins must map plugin file -> version key")
            jid = jobs.submit(server, "rehearse", {"target": b.get("target"), "server_build": bool(b.get("server_build")),
                                                   "plugins": list(b.get("plugins") or []), "replace": list(b.get("replace") or []),
                                                   "pins": pins, "installs": list(b.get("installs") or []),
                                                   "removes": list(b.get("removes") or []),
                                                   "expansions": list(b.get("expansions") or []),
                                                   "expansion_removes": list(b.get("expansion_removes") or []),
                                                   "force": bool(b.get("force")),
                                                   "allow_external_db": bool(b.get("allow_external_db"))})
            return self._send(200, {"job": jid})
        if sub == "pin-update":
            p = cached_plan(sid, None, refresh=True)
            url = p.get("build_url")
            if not url:
                raise ValueError("Craftsmith doesn't know the download address of the installed build")
            crafty.set_update_url(sid, url)
            forget(sid)
            return self._send(200, {"ok": True, "url": url})
        if sub == "apply":
            pins = b.get("pins") or {}
            if not isinstance(pins, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in pins.items()):
                raise ValueError("pins must map plugin file -> version key")
            forget(sid)
            jid = jobs.submit(server, "apply", {"target": b.get("target"), "server_build": bool(b.get("server_build")),
                                                "plugins": list(b.get("plugins") or []), "replace": list(b.get("replace") or []),
                                                "pins": pins,
                                                "expansions": list(b.get("expansions") or []),
                                                "expansion_removes": list(b.get("expansion_removes") or []),
                                                "force": bool(b.get("force")),
                                                "backup": b.get("backup", True) is not False,
                                                "start_after": b.get("start_after", "auto")})
            return self._send(200, {"job": jid})
        if sub == "file":
            if not isinstance(b.get("text"), str):
                raise ValueError("text is required")
            return self._send(200, files.save(server, b.get("path", ""), b["text"], b.get("base_sha") or "", bool(b.get("force"))))
        if sub == "install":
            if b.get("source") not in sources.SOURCES or not b.get("ref") or not b.get("key"):
                raise ValueError("source, ref and key are required")
            forget(sid)
            return self._send(200, {"job": jobs.submit(server, "install", {
                "source": b["source"], "ref": str(b["ref"]), "key": str(b["key"]),
                "restart": bool(b.get("restart")), "backup": bool(b.get("backup"))})})
        if sub == "remove":
            names = [str(f) for f in b.get("files") or []]
            if not names:
                raise ValueError("files is required")
            forget(sid)
            return self._send(200, {"job": jobs.submit(server, "remove", {
                "files": names, "restart": bool(b.get("restart")), "backup": bool(b.get("backup"))})})
        if sub == "purge":
            r = housekeeping.purge(server, b["file"], b.get("folder") or "keep")
            refresh_later(sid)
            return self._send(200, r)
        if sub == "rollback":
            forget(sid)
            return self._send(200, {"job": jobs.submit(server, "rollback", {"job": int(b["job"]), "force": bool(b.get("force"))})})
        if sub == "restore":
            forget(sid)
            return self._send(200, {"job": jobs.submit(server, "restore_backup", {"backup_id": b["backup_id"], "file": b["file"]})})
        if sub == "power":
            act = b.get("action")
            if act not in ("start", "stop", "restart", "backup"):
                raise ValueError("bad action")
            forget(sid)
            return self._send(200, {"job": jobs.submit(server, act if act != "backup" else "backup", {"action": act})})
        if sub == "hold":
            store.set_hold(sid, b["name"], bool(b.get("on")), b.get("note", ""))
            refresh_later(sid)
            return self._send(200, {"ok": True})
        if sub == "disable":
            jobs.disable_plugin(server, b["file"])
            refresh_later(sid)
            return self._send(200, {"ok": True, "note": "takes effect at the next restart"})
        if sub == "enable":
            jobs.enable_plugin(server, b["file"])
            refresh_later(sid)
            return self._send(200, {"ok": True, "note": "takes effect at the next restart"})
        raise KeyError(path)


def main():
    store.db()
    n = jobs.recover()
    if n:
        print(f"Marked {n} unfinished job(s) from before the restart as interrupted", flush=True)
    jobs.on_finished = refresh_server
    jobs.start_worker()
    threading.Thread(target=queue_scheduler, daemon=True, name="queue-scheduler").start()
    threading.Thread(target=scheduler, daemon=True, name="scheduler").start()
    panel_url = config.AMP_URL if config.PANEL == "amp" else config.CRAFTY_URL
    print(f"Craftsmith {config.VERSION} on :{config.PORT} ({config.PANEL_NAME}: {panel_url or 'not set'})", flush=True)
    ThreadingHTTPServer(("0.0.0.0", config.PORT), H).serve_forever()


if __name__ == "__main__":
    main()
