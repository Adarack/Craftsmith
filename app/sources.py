"""Where server jars and plugins come from, and what versions exist.

Every plugin lookup returns a dict:
  {"version": str, "url": str, "filename": str, "hashes": {...}, "compat": "declared"|"unknown",
   "channel": "release"|"beta"|"alpha", "page": str, "note": str}
or None when the source has no version for that Minecraft version / loader.

versions() lists the newest few versions of a plugin (to install a specific one). Each entry is the
same dict plus "key" (what identifies it in an apply request), "date" and "mc_ok" (True/False whether
it declares the target Minecraft version, None when the source doesn't say).
"""
import base64, html, re, urllib.parse

import config, net

TTL = 3600
FILL = "https://fill.papermc.io/v3/projects"
MODRINTH = "https://api.modrinth.com/v2"
HANGAR = "https://hangar.papermc.io/api/v1"
SPIGET = "https://api.spiget.org/v2"
GEYSER = "https://download.geysermc.org/v2/projects"

STABLE_MC = re.compile(r"^\d+(\.\d+)+$")


def clip(text, n=3000):
    """Changelog text: HTML tags dropped, blank runs squeezed, at most n characters."""
    t = re.sub(r"<br\s*/?>|</p>|</li>", "\n", text or "", flags=re.I)
    t = html.unescape(re.sub(r"<[^>]+>", "", t))
    t = re.sub(r"\n{3,}", "\n\n", t.replace("\r", "")).strip()
    return t if len(t) <= n else t[:n].rstrip() + " …"


def split_channel(ref):
    """'ViaVersion@snapshot' -> ('ViaVersion', 'snapshot'). The suffix lets one plugin follow a
    pre-release channel (Modrinth beta/alpha, Hangar Snapshot/Beta/...) without ALLOW_PRERELEASE."""
    ref = (ref or "").strip()
    if "@" in ref:
        r, ch = ref.rsplit("@", 1)
        return r.strip(), ch.strip().lower()
    return ref, None


def mc_tuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", (v or "").split("-")[0]))


# ---------------------------------------------------------------- server software (Fill)

FILL_PROJECTS = ("paper", "folia", "velocity", "waterfall")


def fill_versions(project):
    """All versions, newest first; stable-only unless ALLOW_PRERELEASE."""
    d = net.get_json(f"{FILL}/{project}", TTL)
    out = []
    for fam in (d.get("versions") or {}).values():
        for v in fam:
            if config.ALLOW_PRERELEASE or STABLE_MC.match(v) or project in ("velocity", "waterfall"):
                out.append(v)
    return out


def fill_builds(project, version):
    """Builds of a version, newest first."""
    try:
        bs = net.get_json(f"{FILL}/{project}/versions/{version}/builds", TTL) or []
    except net.HttpError as e:
        if e.code == 404:
            return []
        raise
    bs = sorted(bs, key=lambda b: b["id"], reverse=True)
    return [b for b in bs if config.ALLOW_PRERELEASE or b.get("channel") in ("STABLE", "RECOMMENDED")] or bs[:1]


def fill_build_info(project, version, build):
    dl = (build.get("downloads") or {}).get("server:default") or {}
    return {"project": project, "version": version, "build": build["id"], "channel": build.get("channel"),
            "time": build.get("time"), "url": dl.get("url"), "filename": dl.get("name"),
            "hashes": {"sha256": (dl.get("checksums") or {}).get("sha256")},
            "changes": [c.get("message", "").strip().splitlines()[0] for c in build.get("commits", [])[:5] if c.get("message")]}


def fill_find_build(project, version, sha256):
    for b in fill_builds(project, version) + _all_builds(project, version):
        dl = (b.get("downloads") or {}).get("server:default") or {}
        if (dl.get("checksums") or {}).get("sha256") == sha256:
            return b["id"]
    return None


def _all_builds(project, version):
    try:
        return net.get_json(f"{FILL}/{project}/versions/{version}/builds", TTL) or []
    except net.HttpError:
        return []


def fill_latest(project, version):
    bs = fill_builds(project, version)
    return fill_build_info(project, version, bs[0]) if bs else None


# ---------------------------------------------------------------- Modrinth

LOADERS = {
    "paper": ["paper", "spigot", "bukkit"],
    "purpur": ["purpur", "paper", "spigot", "bukkit"],
    "folia": ["folia"],
    "spigot": ["spigot", "bukkit"],
    "velocity": ["velocity"],
    "waterfall": ["waterfall", "bungeecord"],
    "bungeecord": ["bungeecord"],
}
PROXIES = ("velocity", "waterfall", "bungeecord")


def modrinth_identify(sha1s):
    """{sha1: {"project": id, "version_id": id, "version": number}} for files Modrinth knows."""
    if not sha1s:
        return {}
    r = net.post_json(f"{MODRINTH}/version_files", {"hashes": list(sha1s), "algorithm": "sha1"}) or {}
    return {h: {"project": v["project_id"], "version_id": v["id"], "version": v["version_number"]} for h, v in r.items()}


def modrinth_project(pid):
    try:
        p = net.get_json(f"{MODRINTH}/project/{pid}", TTL * 24)
        return {"id": p["id"], "slug": p["slug"], "title": p["title"]}
    except net.HttpError:
        return None


RANK = {"release": 0, "beta": 1, "alpha": 2}


def _modrinth_allowed(current=None, channel=None):
    """Highest channel rank to offer. Betas are allowed when ALLOW_PRERELEASE is on, the ref asks
    for them (id@beta), or the installed version is a beta."""
    allowed = 2 if config.ALLOW_PRERELEASE else RANK.get(channel or "release", 2)
    if current:
        allowed = max(allowed, RANK.get(current.get("version_type"), 0))
    return allowed


def _modrinth_pick(versions, current=None, channel=None):
    """Newest acceptable version, never older than the installed one."""
    allowed = _modrinth_allowed(current, channel)
    floor = (current or {}).get("date_published") or ""
    for v in versions:  # API returns newest first
        if RANK.get(v.get("version_type"), 2) <= allowed and (v.get("date_published") or "") >= floor:
            return v
    return None


def modrinth_version(vid):
    try:
        return net.get_json(f"{MODRINTH}/version/{vid}", TTL * 24)
    except net.HttpError:
        return None


def _modrinth_info(pid, v):
    f = next((f for f in v["files"] if f.get("primary")), v["files"][0])
    return {"version": v["version_number"], "version_id": v["id"], "url": f["url"], "filename": f["filename"],
            "hashes": {k: f["hashes"][k] for k in ("sha1", "sha512") if k in f["hashes"]},
            "compat": "declared", "channel": v.get("version_type"),
            "page": f"https://modrinth.com/plugin/{pid}/version/{v['id']}",
            "game_versions": v.get("game_versions", []), "key": v["id"], "date": v.get("date_published"),
            "changelog": clip(v.get("changelog")),
            "requires": [{"source": "modrinth", "ref": d["project_id"]} for d in v.get("dependencies") or []
                         if d.get("dependency_type") == "required" and d.get("project_id")]}


def modrinth_version_file(vid):
    """The file of one exact Modrinth version (to swap a repackaged copy for the official one)."""
    v = modrinth_version(vid)
    return _modrinth_info(v["project_id"], v) if v else None


def modrinth_latest(ref, kind, mc=None, current_id=None):
    pid, channel = split_channel(ref)
    params = {"loaders": LOADERS.get(kind, LOADERS["paper"])}
    if mc and kind not in PROXIES:
        params["game_versions"] = [mc]
    vs = net.get_json(f"{MODRINTH}/project/{pid}/version?" + net.qs(**params), TTL) or []
    v = _modrinth_pick(vs, modrinth_version(current_id) if current_id else None, channel)
    return _modrinth_info(pid, v) if v else None


def modrinth_versions(ref, kind, mc=None, current_id=None, n=5, pre=False):
    """The newest n versions for this loader, whatever Minecraft versions they declare.
    pre: include beta/alpha builds too (for projects that publish nothing else)."""
    pid, channel = split_channel(ref)
    vs = net.get_json(f"{MODRINTH}/project/{pid}/version?" + net.qs(loaders=LOADERS.get(kind, LOADERS["paper"])), TTL) or []
    allowed = 2 if pre else _modrinth_allowed(modrinth_version(current_id) if current_id else None, channel)
    prefs = LOADERS.get(kind, LOADERS["paper"])
    lrank = lambda v: min((prefs.index(l) for l in v.get("loaders", []) if l in prefs), default=len(prefs))
    best, order = {}, []  # some projects publish one version per loader under the same number
    for v in vs:
        if RANK.get(v.get("version_type"), 2) > allowed:
            continue
        num = v["version_number"]
        if num not in best:
            if len(order) >= n:
                break
            best[num] = v
            order.append(num)
        elif lrank(v) < lrank(best[num]):
            best[num] = v
    out = []
    for num in order:
        i = _modrinth_info(pid, best[num])
        i["mc_ok"] = None if (not mc or kind in PROXIES) else mc in best[num].get("game_versions", [])
        out.append(i)
    return out


# ---------------------------------------------------------------- Hangar

HANGAR_PLATFORM = {"velocity": "VELOCITY", "waterfall": "WATERFALL", "bungeecord": "WATERFALL"}


def _hangar_matches(mc, declared):
    for d in declared:
        d = d.strip()
        if d == mc or (d.endswith(".x") and mc.startswith(d[:-2])):
            return True
        if "-" in d:
            lo, hi = d.split("-", 1)
            if mc_tuple(lo) <= mc_tuple(mc) <= mc_tuple(hi):
                return True
    return False


def _hangar_list(ref, kind, mc=None, pre=False):
    """Downloadable versions on the allowed channels, newest first, with mc_ok set."""
    slug, channel = split_channel(ref)
    ok_channels = {"release"} | ({channel} if channel else set())
    plat = HANGAR_PLATFORM.get(kind, "PAPER")
    d = net.get_json(f"{HANGAR}/projects/{slug}/versions?" + net.qs(limit=25, offset=0, platform=plat), TTL) or {}
    out = []
    for v in sorted(d.get("result", []), key=lambda v: v.get("createdAt") or "", reverse=True):
        chan = ((v.get("channel") or {}).get("name") or "Release").lower()
        if not (config.ALLOW_PRERELEASE or pre) and chan not in ok_channels:
            continue
        declared = (v.get("platformDependencies") or {}).get(plat, [])
        dl = (v.get("downloads") or {}).get(plat) or {}
        url = dl.get("downloadUrl") or dl.get("externalUrl")
        if not url:
            continue
        fi = dl.get("fileInfo") or {}
        deps = (v.get("pluginDependencies") or {}).get(plat) or []
        out.append({"changelog": clip(v.get("description")),
                    "requires": [{"source": "hangar", "ref": d["name"], "title": d["name"]} for d in deps
                                 if d.get("required") and d.get("name") and not d.get("externalUrl")],
                    "version": v["name"], "url": url, "filename": fi.get("name") or f"{slug}-{v['name']}.jar",
                    "hashes": {"sha256": fi.get("sha256Hash")} if fi.get("sha256Hash") else {},
                    "compat": "declared" if declared else "unknown", "channel": chan,
                    "page": f"https://hangar.papermc.io/{slug}",
                    "external": not dl.get("downloadUrl"), "key": v["name"], "date": v.get("createdAt"),
                    "mc_ok": None if (not mc or kind in PROXIES or not declared) else _hangar_matches(mc, declared)})
    return out


def hangar_latest(ref, kind, mc=None):
    return next((i for i in _hangar_list(ref, kind, mc) if i["mc_ok"] is not False), None)


def hangar_versions(ref, kind, mc=None, current_id=None, n=5, pre=False):
    return _hangar_list(ref, kind, mc, pre)[:n]


# ---------------------------------------------------------------- SpigotMC via Spiget

def spigot_latest(rid, kind=None, mc=None):
    r = net.get_json(f"{SPIGET}/resources/{rid}", TTL)
    latest = net.get_json(f"{SPIGET}/resources/{rid}/versions/latest", TTL) or {}
    f = r.get("file") or {}
    downloadable = f.get("type") == ".jar" and not r.get("premium") and not r.get("external")
    tested = r.get("testedVersions") or []
    notes = ""
    try:
        u = net.get_json(f"{SPIGET}/resources/{rid}/updates/latest", TTL) or {}
        notes = (u.get("title") or "") + "\n\n" + base64.b64decode(u.get("description") or "").decode("utf-8", "replace")
    except Exception:
        pass
    return {"changelog": clip(notes), "version": latest.get("name") or "?", "url": f"{SPIGET}/resources/{rid}/download" if downloadable else None,
            "filename": f"{r.get('name', rid)}.jar", "hashes": {}, "compat": "unknown", "channel": "release",
            "page": f"https://www.spigotmc.org/resources/{rid}/",
            "note": ("tested on " + ", ".join(tested[-4:])) if tested else "",
            "external": not downloadable}


# ---------------------------------------------------------------- GeyserMC (Geyser, Floodgate)

GEYSER_PLATFORM = {"velocity": "velocity", "waterfall": "bungeecord", "bungeecord": "bungeecord"}


def geyser_versions(project, kind, mc=None, current_id=None, n=5):
    """The newest n builds of the project's newest version."""
    vers = (net.get_json(f"{GEYSER}/{project}", TTL) or {}).get("versions") or []
    if not vers:
        return []
    ver = max(vers, key=mc_tuple)
    d = net.get_json(f"{GEYSER}/{project}/versions/{ver}/builds", TTL) or {}
    plat = GEYSER_PLATFORM.get(kind, "spigot")
    out = []
    for b in sorted(d.get("builds") or [], key=lambda b: b["build"], reverse=True):
        dl = (b.get("downloads") or {}).get(plat)
        if not dl:
            continue
        out.append({"version": f"{ver} (b{b['build']})", "build": b["build"],
                    "url": f"{GEYSER}/{project}/versions/{ver}/builds/{b['build']}/downloads/{plat}",
                    "filename": dl.get("name"), "hashes": {"sha256": dl.get("sha256")} if dl.get("sha256") else {},
                    "compat": "unknown", "channel": "release", "page": f"https://geysermc.org/download?project={project}",
                    "key": f"b{b['build']}", "date": b.get("time"), "mc_ok": None,
                    "changelog": "\n".join("• " + (c.get("summary") or c.get("message") or "").strip().splitlines()[0]
                                           for c in b.get("changes") or [] if (c.get("summary") or c.get("message")))})
        if len(out) >= n:
            break
    return out


def geyser_latest(project, kind, mc=None):
    b = net.get_json(f"{GEYSER}/{project}/versions/latest/builds/latest", TTL)
    plat = GEYSER_PLATFORM.get(kind, "spigot")
    dl = (b.get("downloads") or {}).get(plat)
    if not dl:
        return None
    return {"version": f"{b.get('version')} (b{b.get('build')})", "build": b.get("build"),
            "url": f"{GEYSER}/{project}/versions/latest/builds/{b.get('build')}/downloads/{plat}",
            "filename": dl.get("name"), "hashes": {"sha256": dl.get("sha256")}, "compat": "unknown",
            "channel": "release", "page": f"https://geysermc.org/download?project={project}",
            "note": "GeyserMC follows the newest Minecraft release"}


# ---------------------------------------------------------------- GitHub releases

def _github_list(ref, pre=False):
    """ref = 'owner/repo' or 'owner/repo:regex' (regex picks the asset, default first .jar), optionally
    with @beta to follow pre-releases."""
    ref, channel = split_channel(ref)
    pre = pre or bool(channel) or config.ALLOW_PRERELEASE
    repo, _, rx = ref.partition(":")
    h = {"Authorization": "Bearer " + config.GITHUB_TOKEN} if config.GITHUB_TOKEN else None
    rels = net.get_json(f"https://api.github.com/repos/{repo}/releases?per_page=10", TTL, h) or []
    pat = re.compile(rx or r"\.jar$", re.I)
    out = []
    for r in rels:
        if r.get("draft") or (r.get("prerelease") and not pre):
            continue
        a = next((a for a in r.get("assets", []) if pat.search(a["name"])), None)
        if a:
            dig = (a.get("digest") or "")
            ver = r.get("tag_name") or r.get("name")
            out.append({"version": ver, "url": a["browser_download_url"], "filename": a["name"],
                        "hashes": {"sha256": dig.split(":", 1)[1]} if dig.startswith("sha256:") else {},
                        "compat": "unknown", "channel": "beta" if r.get("prerelease") else "release",
                        "page": r.get("html_url"), "key": ver, "date": r.get("published_at"), "mc_ok": None,
                        "changelog": clip(r.get("body"))})
    return out


def github_latest(ref, kind=None, mc=None):
    rels = _github_list(ref)
    return rels[0] if rels else None


def github_versions(ref, kind=None, mc=None, current_id=None, n=5, pre=False):
    return _github_list(ref, pre)[:n]


# ---------------------------------------------------------------- LuckPerms (luckperms.net)

LUCKPERMS_PLATFORM = {"velocity": "velocity", "waterfall": "bungee", "bungeecord": "bungee", "folia": "bukkit"}


def luckperms_latest(ref=None, kind=None, mc=None):
    d = net.get_json("https://metadata.luckperms.net/data/all", TTL)
    url = (d.get("downloads") or {}).get(LUCKPERMS_PLATFORM.get(kind, "bukkit"))
    if not url:
        return None
    return {"version": d.get("version"), "url": url, "filename": url.rsplit("/", 1)[-1], "hashes": {},
            "compat": "unknown", "channel": "release", "page": "https://luckperms.net/download",
            "note": "luckperms.net follows the newest Minecraft release"}


SOURCES = {
    "modrinth": modrinth_latest,
    "hangar": hangar_latest,
    "spigot": spigot_latest,
    "geyser": geyser_latest,
    "github": github_latest,
    "luckperms": luckperms_latest,
}

# Official homes of well-known plugins. These win over a Modrinth file-hash match, because a
# hash match only says the file is *also* on Modrinth.
KNOWN = {
    "luckperms": ("luckperms", "luckperms"),
    "venturechat": ("spigot", "771"),
    "viaversion": ("hangar", "ViaVersion"),
    "viabackwards": ("hangar", "ViaBackwards"),
    "viarewind": ("hangar", "ViaRewind"),
    "floodgate": ("geyser", "floodgate"),
    "geyser-spigot": ("geyser", "geyser"),
    "geyser-velocity": ("geyser", "geyser"),
    "geyser": ("geyser", "geyser"),
    "protocollib": ("github", "dmulloy2/ProtocolLib:^ProtocolLib\\.jar$"),
}


STORE_NAMES = {"modrinth": "Modrinth", "hangar": "Hangar", "spigot": "SpigotMC", "geyser": "GeyserMC",
               "github": "GitHub", "luckperms": "luckperms.net"}


def _hangar_page(slug):
    """Hangar pages live at /<owner>/<slug>; ask the API for the owner (cached a day)."""
    try:
        ns = (net.get_json(f"{HANGAR}/projects/{urllib.parse.quote(slug)}", TTL * 24) or {}).get("namespace") or {}
        if ns.get("owner") and ns.get("slug"):
            return f"https://hangar.papermc.io/{urllib.parse.quote(ns['owner'])}/{urllib.parse.quote(ns['slug'])}"
    except Exception:
        pass
    return f"https://hangar.papermc.io/{urllib.parse.quote(slug)}"


def store_page(source, ref):
    """The plugin's page on its source."""
    r = split_channel(ref)[0]
    if not source or not r:
        return None
    if source == "hangar":
        return _hangar_page(r)
    if source == "github":
        return "https://github.com/" + urllib.parse.quote(r.partition(":")[0], safe="/")
    q = urllib.parse.quote(r, safe="")
    return {"modrinth": f"https://modrinth.com/plugin/{q}",
            "spigot": f"https://www.spigotmc.org/resources/{q}/",
            "geyser": f"https://geysermc.org/download/?project={q}",
            "luckperms": "https://luckperms.net/download"}.get(source)


def latest(source, ref, kind, mc, current_id=None):
    fn = SOURCES.get(source)
    if not fn:
        return None
    if source == "modrinth":
        return fn(ref, kind, mc, current_id)
    return fn(ref, kind, mc)


# Sources that can list past versions. SpigotMC (Spiget only serves the newest file; older ones
# redirect to spigotmc.org, which blocks automated downloads) and luckperms.net (newest build only)
# offer just their latest.
VERSION_LISTS = {
    "modrinth": modrinth_versions,
    "hangar": hangar_versions,
    "geyser": geyser_versions,
    "github": github_versions,
}


# Sources whose lists can include pre-releases on request.
PRE_CAPABLE = {"modrinth", "hangar", "github"}


def versions(source, ref, kind, mc, current_id=None, n=5):
    """Versions to offer, newest first. When a project publishes only pre-releases (betas, snapshots),
    those are offered rather than nothing; each carries its channel so the UI can say so."""
    fn = VERSION_LISTS.get(source)
    if fn:
        vs = fn(ref, kind, mc, current_id, n)
        if not vs and source in PRE_CAPABLE:
            vs = fn(ref, kind, mc, current_id, n, pre=True)
        return vs
    c = latest(source, ref, kind, mc, current_id)
    return [dict(c, key=c["version"], mc_ok=None)] if c else []


# ---------------------------------------------------------------- PlaceholderAPI eCloud (expansions)

ECLOUD = "https://ecloud.placeholderapi.com/api/v3/?platform=bukkit"


def ecloud_catalog():
    """{lower-case name: {"name", "version", "url", "plugin_page", "updated" (epoch s), "notes", "author"}}
    for every expansion on PlaceholderAPI's eCloud (the list PlaceholderAPI itself downloads from)."""
    d = net.get_json(ECLOUD, TTL) or {}
    out = {}
    for name, e in (d.items() if isinstance(d, dict) else []):
        vs = sorted(e.get("versions") or [], key=lambda v: v.get("created_at") or 0, reverse=True)
        latest = next((v for v in vs if v.get("version") == e.get("latest_version")), vs[0] if vs else None)
        if not latest or not latest.get("url"):
            continue
        out[name.lower()] = {"name": name, "version": latest["version"], "url": latest["url"],
                             "filename": latest["url"].rsplit("/", 1)[-1], "plugin_page": e.get("dependency_url") or "",
                             "updated": (latest.get("created_at") or e.get("last_update") or 0) / 1000,
                             "notes": latest.get("release_notes") or "", "author": e.get("author") or "",
                             "verified": bool(latest.get("verified"))}
    return out
