"""Inventory + update lookups -> a per-server plan for a target Minecraft version."""
import os, re, time
from concurrent.futures import ThreadPoolExecutor

import config, crafty, inventory, sources, store

_mr_ident = {}  # sha1 -> modrinth identity (or None), kept for the process lifetime


def disabled_dir(sid):
    return os.path.join(config.DATA_DIR, "disabled", sid)


def list_servers():
    out = []
    for s in crafty.servers():
        if not str(s.get("type", "")).startswith("minecraft-java"):
            continue
        out.append(s)
    return out


def server_dir(s):
    return config.map_path(s.get("path") or "")


def _jar_path(s):
    return os.path.join(server_dir(s), s.get("executable") or "")


def _norm(v):
    v = (v or "").strip().lower()
    v = re.sub(r"^v", "", v)
    return re.split(r"[\s+(]", v)[0]


def _identify(sid, sdir, plugs):
    links = store.links()
    pp_hash, pp_name = inventory.pluginportal_map(sdir)
    unknown = [p["hashes"]["sha1"] for p in plugs if p["hashes"]["sha1"] not in _mr_ident]
    if unknown:
        try:
            found = sources.modrinth_identify(unknown)
            for h in unknown:
                _mr_ident[h] = found.get(h)
        except Exception:
            pass
    for p in plugs:
        n = p["name"].lower()
        mr = _mr_ident.get(p["hashes"]["sha1"])
        p["repackaged"] = p["file"].startswith("[PP]")  # PluginPortal's renamed copy
        if mr:
            p["modrinth_project"], p["modrinth_version_id"] = mr["project"], mr["version_id"]
        if n in links:
            p["source"], p["ref"], p["how"] = links[n][0], links[n][1], "set by you"
        elif n in sources.KNOWN:
            p["source"], p["ref"], p["how"] = sources.KNOWN[n][0], sources.KNOWN[n][1], "official (built-in)"
        elif mr:
            p["source"], p["ref"], p["how"] = "modrinth", mr["project"], "file hash"
        elif p["hashes"]["sha256"] in pp_hash:
            p["source"], p["ref"], p["how"] = pp_hash[p["hashes"]["sha256"]] + ("PluginPortal",)
        elif n in pp_name:
            p["source"], p["ref"], p["how"] = pp_name[n] + ("PluginPortal (by name)",)
        else:
            p["source"], p["ref"], p["how"] = None, None, None
        p["store"] = sources.store_page(p["source"], p["ref"])
        p["store_name"] = sources.STORE_NAMES.get(p["source"])
        site = (p.get("website") or "").strip()
        if not p["store"] and site:
            p["store"] = site if re.match(r"https?://", site, re.I) else "https://" + site
            p["store_name"] = "Website"
    return plugs


def overview(s):
    """Everything about one server that doesn't need update lookups (cheap except hashing)."""
    sid = s["server_id"]
    sdir = server_dir(s)
    o = {"id": sid, "name": s.get("server_name"), "dir": sdir, "port": s.get("server_port"),
         "executable": s.get("executable"), "update_url": s.get("executable_update_url") or "",
         "update_watcher": bool(s.get("update_watcher")), "auto_start": bool(s.get("auto_start")),
         "dir_ok": os.path.isdir(sdir)}
    try:
        o["running"] = crafty.is_running(sid)
    except Exception as e:
        o["running"], o["crafty_error"] = None, str(e)
    if not o["dir_ok"]:
        o["error"] = f"server folder {sdir} isn't mounted in this container"
        return o
    o["jar"] = inventory.identify_jar(_jar_path(s))
    o["kind"] = inventory.server_kind(o["jar"])
    plugs = inventory.plugins(sdir)
    o["plugins"] = _identify(sid, sdir, plugs)
    o["duplicates"] = inventory.duplicates(plugs)
    o["health"] = inventory.log_health(sdir)
    dd = disabled_dir(sid)
    o["disabled"] = sorted(f for f in os.listdir(dd) if f.endswith(".jar")) if os.path.isdir(dd) else []
    o["holds"] = store.holds(sid)
    o["job"] = store.active_job(sid)
    o["accepted"] = sorted(store.accepted_keys(sid))
    return o


VERSION_CHOICES = 5


def _lookup(p, kind, mc):
    """(newest candidate, error, the newest few versions to pick from)."""
    cur = p.get("modrinth_version_id") if p["source"] == "modrinth" and sources.split_channel(p["ref"])[0] == p.get("modrinth_project") else None
    try:
        cand = sources.latest(p["source"], p["ref"], kind, mc, cur)
    except Exception as e:
        return None, str(e), []
    try:
        opts = sources.versions(p["source"], p["ref"], kind, mc, cur, VERSION_CHOICES)
    except Exception:
        opts = [dict(cand, key=cand.get("key") or cand["version"], mc_ok=None)] if cand else []
    return cand, None, opts


def _is_current(p, cand):
    if not cand:
        return False
    if p.get("modrinth_version_id") and cand.get("version_id") == p["modrinth_version_id"]:
        return True
    hashes = {k: v for k, v in (cand.get("hashes") or {}).items() if v}
    if any(p["hashes"].get(k) == v.lower() for k, v in hashes.items()):
        return True
    if hashes:
        # the source says exactly which file it serves and this isn't it: only the same full
        # version string counts (snapshots reuse "5.12.4-SNAPSHOT" across builds)
        return (cand.get("version") or "").lower().lstrip("v") == (p.get("version") or "").lower().lstrip("v")
    if cand.get("build") and re.search(r"\bb%s\b" % cand["build"], p.get("version") or ""):
        return True
    cv, iv = _norm(cand.get("version")), _norm(p.get("version"))
    # "1.7.3" (source) vs "1.7.3-b131" (plugin.yml): same release with a build suffix
    return bool(cv and (cv == iv or iv.startswith(cv + "-")))


def mc_options(o):
    j = o.get("jar") or {}
    proj = j.get("project")
    if proj not in sources.FILL_PROJECTS:
        return []
    vs = sources.fill_versions(proj)
    cur = j.get("mc") or j.get("version")
    if proj in sources.PROXIES or not cur:
        return vs
    return [v for v in vs if sources.mc_tuple(v) >= sources.mc_tuple(cur)]


def _plan_expansions(o, proxy):
    """PlaceholderAPI add-ons: eCloud's newest version for each, and a warning when the plugin an
    add-on hooks into is about to change (a Chunky update broke Chunky's add-on once)."""
    o["expansions"] = []
    if proxy:
        return
    exps = inventory.papi_expansions(o["dir"])
    if not exps:
        return
    try:
        cat = sources.ecloud_catalog()
    except Exception as e:
        cat = {}
        o["warnings"].append(f"Couldn't read PlaceholderAPI's eCloud: {e}")
    changing = {p["name"].lower(): p for p in o["plugins"]
                if p.get("status") == "update" or p.get("replacement") and p.get("status") != "held"}
    for e in exps:
        c = cat.get(e["name"])
        e["latest"] = c
        if e["loaded"] is False:
            e["status"] = "failed"
        elif not c:
            e["status"] = "unknown"  # not on eCloud (or a name Craftsmith couldn't match)
        elif not e["version"]:
            e["status"] = "not_loaded"  # PlaceholderAPI didn't list it at the last start
        elif _norm(e["version"]) == _norm(c["version"]):
            e["status"] = "current"
        else:
            e["status"] = "update"
        hook = changing.get(e["name"])
        if hook:
            to = (hook.get("candidate") or hook.get("replacement") or {}).get("version") or "a new version"
            e["hooks"] = f"{hook['name']} {hook['version']} → {to}"
            o["warnings"].append(f"PlaceholderAPI add-on {e['file']} hooks into {hook['name']}. If you update "
                                 f"{hook['name']}, check the add-on still loads afterwards (Craftsmith's log check will flag it).")
    o["expansions"] = exps


PROXY_TRANSLATORS = ("viaversion",)  # translate other client versions; must know the target too


def proxy_checks(o, target):
    """Can this proxy carry players to backends on Minecraft `target`? Reads the version lists inside
    the jars (Velocity's protocol table, ViaVersion's ProtocolVersion, Geyser's codec)."""
    out = []
    j = o.get("jar") or {}
    jar = os.path.join(o["dir"], o.get("executable") or "")
    knows = inventory.jar_knows_version(jar, target) if j.get("project") == "velocity" else None
    out.append({"what": f"{j.get('project') or 'proxy'} {j.get('version') or ''}".strip(), "ok": knows,
                "note": None if knows else (f"doesn't list {target} yet; a newer build is needed" if knows is False
                                            else "couldn't read its version list")})
    for p in o.get("plugins") or []:
        n = p["name"].lower()
        path = os.path.join(o["dir"], "plugins", p["file"])
        if n in PROXY_TRANSLATORS:
            k = inventory.jar_knows_version(path, target)
            out.append({"what": f"{p['name']} {p['version']}", "ok": k, "plugin": p["name"],
                        "note": None if k else f"doesn't know {target}; players on other versions couldn't join"})
        elif n.startswith("geyser"):
            k = inventory.jar_knows_version(path, target, r"Protocol|Codec|Version")
            out.append({"what": f"{p['name']} {p['version']}", "ok": True if k else None, "plugin": p["name"],
                        "note": None if k else f"speaks an older Java version than {target}; Bedrock players then rely on ViaVersion"})
    return out


def _pin_info(o, j):
    """The download URL of the exact build installed, and whether Crafty's Update button points at it."""
    if j.get("project") not in sources.FILL_PROJECTS or not j.get("build") or not j.get("version"):
        return
    try:
        b = next((b for b in sources._all_builds(j["project"], j["version"]) if b["id"] == j["build"]), None)
        if b:
            o["build_url"] = sources.fill_build_info(j["project"], j["version"], b)["url"]
            o["update_url_pinned"] = bool(o["build_url"]) and o.get("update_url") == o["build_url"]
    except Exception:
        pass


def plan(s, target=None):
    """Overview + server-jar candidate + per-plugin status for a target MC version."""
    o = overview(s)
    if o.get("error"):
        return o
    j, kind = o["jar"], o["kind"]
    proxy = kind in sources.PROXIES
    cur_mc = j.get("mc")
    target = target or (j.get("version") if proxy else cur_mc)
    o["target"] = target
    o["mc_change"] = bool(not proxy and cur_mc and target and target != cur_mc)
    o["blockers"], o["hard_blockers"], o["warnings"] = [], [], []

    if not proxy and cur_mc and target and sources.mc_tuple(target) < sources.mc_tuple(cur_mc):
        o["hard_blockers"].append(f"{target} is older than {cur_mc}. Minecraft can't load a world in an older version.")

    try:
        o["mc_options"] = mc_options(o)
    except Exception as e:
        o["mc_options"], o["warnings"] = [], o["warnings"] + [f"Couldn't list versions: {e}"]

    # server jar
    o["server_update"] = None
    if j.get("project") in sources.FILL_PROJECTS and target:
        try:
            cand = sources.fill_latest(j["project"], target)
            if cand and not (cand["build"] == j.get("build") and not o["mc_change"]):
                o["server_update"] = cand
            if not cand:
                o["hard_blockers"].append(f"No {j['project']} build exists for {target}.")
        except Exception as e:
            o["warnings"].append(f"Couldn't look up {j['project']} builds: {e}")
    elif j.get("project"):
        o["warnings"].append(f"{j['project']} jars aren't updated by Craftsmith (only Paper, Folia, Velocity, Waterfall).")

    # plugins
    mc = None if proxy else target
    holds = o["holds"]
    todo = [p for p in o["plugins"] if p.get("source")]  # held ones too, for their version list
    with ThreadPoolExecutor(8) as ex:
        results = dict(zip([p["file"] for p in todo], ex.map(lambda p: _lookup(p, kind, mc), todo)))
    for p in o["plugins"]:
        cand, err, opts = results.get(p["file"], (None, None, []))
        p["options"] = [dict(v, installed=_is_current(p, v)) for v in opts if v.get("url")]
        if p["name"].lower() in holds:
            p["status"] = "held"
            continue
        if not p.get("source"):
            p["status"] = "unknown"
            continue
        p["candidate"] = cand
        if err:
            p["status"], p["error"] = "error", err
        elif not cand:
            p["status"] = "no_compatible"
        elif _is_current(p, cand):
            p["status"] = "current"
        elif not cand.get("url"):
            p["status"] = "manual"  # newer version exists but can't be downloaded automatically
        else:
            p["status"] = "update"

    # the official file to swap a repackaged ([PP]) copy for: the update if there is one,
    # otherwise the same version straight from Modrinth
    for p in o["plugins"]:
        if not p.get("repackaged") or p.get("status") == "held":
            continue
        c = p.get("candidate")
        if c and c.get("url") and p["status"] in ("update", "current"):
            p["replacement"] = c
        elif p.get("modrinth_version_id"):
            try:
                p["replacement"] = sources.modrinth_version_file(p["modrinth_version_id"])
            except Exception:
                pass

    _plan_expansions(o, proxy)

    if o["mc_change"]:
        for p in o["plugins"]:
            if p["status"] == "no_compatible":
                users = [q["name"] for q in o["plugins"] if p["name"].lower() in [d.lower() for d in q.get("depend", [])]]
                o["blockers"].append(f"{p['name']}: no version declares support for {target}"
                                     + (f" (needed by {', '.join(users)})" if users else ""))
            elif p["status"] in ("unknown", "error"):
                o["warnings"].append(f"{p['name']}: can't check {target} support ({p.get('error') or 'source unknown'}).")
            elif p["status"] == "held":
                o["warnings"].append(f"{p['name']} is held, so it stays at {p['version']} on {target}.")
            elif p.get("candidate", {}) and p["candidate"].get("compat") == "unknown":
                o["warnings"].append(f"{p['name']}: its source doesn't say which Minecraft versions it supports.")
    _pin_info(o, j)
    if o["update_url"] and not proxy and not o.get("update_url_pinned"):
        m = re.search(r"/(\d+(?:\.\d+)+)/?", o["update_url"])
        if "latest" in o["update_url"].lower() or not m:
            o["warnings"].append("Crafty's own Update button for this server downloads the newest Paper "
                                 "(it may jump Minecraft versions). Pin it to this build below, or use Craftsmith to update.")
    o["counts"] = {k: sum(1 for p in o["plugins"] if p.get("status") == k)
                   for k in ("update", "current", "no_compatible", "unknown", "held", "error", "manual")}
    o["counts"]["repackaged"] = sum(1 for p in o["plugins"] if p.get("repackaged"))
    o["checked"] = time.time()
    return o
