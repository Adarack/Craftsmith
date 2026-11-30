"""Find add-ons to install: search Modrinth, Hangar and SpigotMC, or resolve a pasted store link.

Every result is a dict:
  {"source", "ref", "title", "author", "description", "downloads", "icon", "page",
   "mc_ok": True|False|None, "mc_note", "platform_ok": bool, "downloadable": bool, "note"}
"source" + "ref" are the same pair the Updates tab uses, so an installed add-on keeps updating
from where it came from.
"""
import json, re, urllib.parse
from concurrent.futures import ThreadPoolExecutor

import config, net, sources

SEARCHABLE = ("modrinth", "hangar", "spigot")
LIMIT = 12
TTL = 300
SPIGOT_SITE = "https://www.spigotmc.org/"

# Modrinth search categories per server kind
MR_CATEGORIES = {"velocity": ["velocity"], "waterfall": ["waterfall", "bungeecord"],
                 "bungeecord": ["bungeecord"], "folia": ["folia"]}
MR_DEFAULT = ["paper", "spigot", "bukkit", "purpur"]


def _q(s):
    return urllib.parse.quote(str(s), safe="")


def _mc_ok(mc, kind, declared):
    if not mc or kind in sources.PROXIES or not declared:
        return None
    return sources._hangar_matches(mc, declared)  # handles exact, "1.21.x" and ranges


# ---------------------------------------------------------------- Modrinth

def _mr_result(h, kind, mc):
    pid = h.get("slug") or h.get("project_id") or h.get("id")
    loaders = set(h.get("loaders") or h.get("categories") or [])
    wanted = set(sources.LOADERS.get(kind, sources.LOADERS["paper"]))
    return {"source": "modrinth", "ref": pid, "project_id": h.get("project_id") or h.get("id"), "title": h.get("title"), "author": h.get("author"),
            "description": h.get("description"), "downloads": h.get("downloads"), "icon": h.get("icon_url"),
            "page": f"https://modrinth.com/plugin/{_q(pid)}",
            "mc_ok": _mc_ok(mc, kind, h.get("versions") or h.get("game_versions")),
            "platform_ok": bool(loaders & wanted), "downloadable": True}


def modrinth_search(q, kind, mc):
    facets = [["project_type:plugin"], [f"categories:{c}" for c in MR_CATEGORIES.get(kind, MR_DEFAULT)]]
    d = net.get_json(f"{sources.MODRINTH}/search?" + net.qs(query=q, limit=LIMIT, facets=json.dumps(facets)), TTL) or {}
    return [_mr_result(h, kind, mc) for h in d.get("hits", [])]


def modrinth_project(ref, kind, mc):
    p = net.get_json(f"{sources.MODRINTH}/project/{_q(ref)}", TTL)
    try:
        members = net.get_json(f"{sources.MODRINTH}/project/{_q(ref)}/members", TTL) or []
        owner = next((m for m in members if (m.get("role") or "").lower() == "owner"), members[0] if members else None)
        p["author"] = ((owner or {}).get("user") or {}).get("username")
    except Exception:
        pass
    return _mr_result(p, kind, mc)


# ---------------------------------------------------------------- Hangar

def _hangar_result(p, kind, mc):
    plat = sources.HANGAR_PLATFORM.get(kind, "PAPER")
    ns = p.get("namespace") or {}
    supported = p.get("supportedPlatforms") or {}
    return {"source": "hangar", "ref": ns.get("slug") or p.get("name"), "title": p.get("name"),
            "author": ns.get("owner"), "description": p.get("description"),
            "downloads": (p.get("stats") or {}).get("downloads"), "icon": p.get("avatarUrl"),
            "page": f"https://hangar.papermc.io/{_q(ns.get('owner', ''))}/{_q(ns.get('slug', ''))}",
            "mc_ok": _mc_ok(mc, kind, supported.get(plat)), "platform_ok": plat in supported or not supported,
            "downloadable": True}


def hangar_search(q, kind, mc):
    plat = sources.HANGAR_PLATFORM.get(kind, "PAPER")
    d = net.get_json(f"{sources.HANGAR}/projects?" + net.qs(q=q, limit=LIMIT, offset=0, platform=plat, sort="-downloads"), TTL) or {}
    return [_hangar_result(p, kind, mc) for p in d.get("result", [])]


def hangar_project(ref, kind, mc):
    return _hangar_result(net.get_json(f"{sources.HANGAR}/projects/{_q(ref)}", TTL), kind, mc)


# ---------------------------------------------------------------- SpigotMC (Spiget)

def _spigot_result(r, kind, mc, author=None):
    f = r.get("file") or {}
    downloadable = f.get("type") == ".jar" and not r.get("premium") and not r.get("external")
    tested = r.get("testedVersions") or []
    icon = (r.get("icon") or {}).get("url")
    return {"source": "spigot", "ref": str(r["id"]), "title": r.get("name"), "author": author,
            "description": r.get("tag"), "downloads": r.get("downloads"),
            "icon": (SPIGOT_SITE + icon) if icon else None,
            "page": f"{SPIGOT_SITE}resources/{r['id']}/", "mc_ok": None,
            "mc_note": ("tested on " + ", ".join(tested[-4:])) if tested else "",
            "platform_ok": True, "downloadable": downloadable,
            "note": "" if downloadable else ("premium" if r.get("premium") else "download from the SpigotMC page")}


def spigot_search(q, kind, mc):
    d = net.get_json(f"{sources.SPIGET}/search/resources/{_q(q)}?" + net.qs(field="name", size=LIMIT, sort="-downloads"), TTL) or []
    return [_spigot_result(r, kind, mc) for r in d]


def spigot_project(ref, kind, mc):
    r = net.get_json(f"{sources.SPIGET}/resources/{_q(ref)}", TTL)
    author = None
    try:
        author = (net.get_json(f"{sources.SPIGET}/authors/{(r.get('author') or {}).get('id')}", TTL * 12) or {}).get("name")
    except Exception:
        pass
    return _spigot_result(r, kind, mc, author)


# ---------------------------------------------------------------- GitHub, GeyserMC, LuckPerms (links only)

def github_project(ref, kind, mc):
    h = {"Authorization": "Bearer " + config.GITHUB_TOKEN} if config.GITHUB_TOKEN else None
    r = net.get_json(f"https://api.github.com/repos/{ref}", TTL, h)
    return {"source": "github", "ref": r["full_name"], "title": r.get("name"), "author": (r.get("owner") or {}).get("login"),
            "description": r.get("description"), "downloads": None, "stars": r.get("stargazers_count"),
            "icon": (r.get("owner") or {}).get("avatar_url"), "page": r.get("html_url"), "mc_ok": None,
            "mc_note": "GitHub releases don't declare Minecraft versions", "platform_ok": True, "downloadable": True}


def geyser_project(ref, kind, mc):
    title = {"geyser": "Geyser", "floodgate": "Floodgate"}.get(ref, ref)
    return {"source": "geyser", "ref": ref, "title": title, "author": "GeyserMC",
            "description": "Lets Bedrock players join Java servers" if ref == "geyser" else "Lets Bedrock players join without a Java account",
            "downloads": None, "icon": None, "page": sources.store_page("geyser", ref), "mc_ok": None,
            "mc_note": "GeyserMC follows the newest Minecraft release", "platform_ok": True, "downloadable": True}


def luckperms_project(ref, kind, mc):
    return {"source": "luckperms", "ref": "luckperms", "title": "LuckPerms", "author": "Luck",
            "description": "A permissions plugin", "downloads": None, "icon": None,
            "page": "https://luckperms.net/download", "mc_ok": None,
            "mc_note": "luckperms.net follows the newest Minecraft release", "platform_ok": True, "downloadable": True}


SEARCH = {"modrinth": modrinth_search, "hangar": hangar_search, "spigot": spigot_search}
PROJECT = {"modrinth": modrinth_project, "hangar": hangar_project, "spigot": spigot_project,
           "github": github_project, "geyser": geyser_project, "luckperms": luckperms_project}

URLS = [  # (pattern on the URL without scheme, source, ref builder)
    (r"^(?:www\.)?modrinth\.com/(?:plugin|mod|project|datapack)/([^/?#]+)", "modrinth", lambda m: m.group(1)),
    (r"^hangar\.papermc\.io/(?!api/)[^/?#]+/([^/?#]+)", "hangar", lambda m: m.group(1)),
    (r"^(?:www\.)?spigotmc\.org/resources/(?:[^/?#]*\.)?(\d+)", "spigot", lambda m: m.group(1)),
    (r"^(?:api\.)?spiget\.org/(?:v2/)?resources/(\d+)", "spigot", lambda m: m.group(1)),
    (r"^(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)", "github", lambda m: f"{m.group(1)}/{re.sub(r'[.]git$', '', m.group(2))}"),
    (r"^(?:www\.)?geysermc\.org/download/?\??(?:.*project=(floodgate|geyser))?", "geyser", lambda m: m.group(1) or "geyser"),
    (r"^(?:www\.|download\.)?luckperms\.net", "luckperms", lambda m: "luckperms"),
]


def parse_url(text):
    """A store link -> (source, ref), or None if it isn't one."""
    t = (text or "").strip()
    if not t or " " in t:
        return None
    t = re.sub(r"^[a-z]+://", "", t, flags=re.I)
    for pat, src, ref in URLS:
        m = re.match(pat, t, re.I)
        if m:
            return src, ref(m)
    return None


def looks_like_url(text):
    t = (text or "").strip()
    return bool(re.match(r"^(https?://|www\.)", t, re.I) or re.match(r"^[\w-]+(\.[\w-]+)+/", t))


def search(q, source, kind, mc):
    """{"from_url": bool, "groups": [{"source", "results", "error"}]}"""
    q = (q or "").strip()
    if not q:
        return {"from_url": False, "groups": []}
    if looks_like_url(q):
        hit = parse_url(q)
        if not hit:
            raise ValueError("That link isn't from Modrinth, Hangar, SpigotMC, GitHub, GeyserMC or luckperms.net.")
        src, ref = hit
        try:
            return {"from_url": True, "groups": [{"source": src, "results": [PROJECT[src](ref, kind, mc)], "error": None}]}
        except net.HttpError as e:
            if e.code == 404:
                raise ValueError(f"{sources.STORE_NAMES.get(src, src)} has no project at that link.")
            raise
    srcs = SEARCHABLE if source in ("", "all", None) else (source,)
    if any(s not in SEARCH for s in srcs):
        raise ValueError("unknown source")

    def one(s):
        try:
            return {"source": s, "results": SEARCH[s](q, kind, mc), "error": None}
        except Exception as e:
            return {"source": s, "results": [], "error": str(e)}

    with ThreadPoolExecutor(len(srcs)) as ex:
        return {"from_url": False, "groups": list(ex.map(one, srcs))}


def installed_on(results, servers):
    """servers: [(id, name, plugins)]. Sets r["installed_on"] = [{id, name, file}] for each result."""
    for r in results:
        r["installed_on"] = []
    for sid, name, plugins in servers:
        for r, m in zip(results, mark_installed([dict(x) for x in results], plugins)):
            if m.get("installed"):
                r["installed_on"].append({"id": sid, "name": name, "file": m["installed"]})
    return results


def mark_installed(results, plugins):
    """Flag results that match an installed plugin (same source+ref, Modrinth project or name)."""
    by_ref = {(p.get("source"), (p.get("ref") or "").split("@")[0].lower()): p["file"] for p in plugins}
    by_mr = {p.get("modrinth_project"): p["file"] for p in plugins if p.get("modrinth_project")}
    by_name = {re.sub(r"[^a-z0-9]", "", p["name"].lower()): p["file"] for p in plugins}
    for r in results:
        r["installed"] = (by_ref.get((r["source"], (r["ref"] or "").lower()))
                          or (by_mr.get(r.get("project_id")) if r.get("project_id") else None)
                          or by_name.get(re.sub(r"[^a-z0-9]", "", (r.get("title") or "").lower())))
    return results
