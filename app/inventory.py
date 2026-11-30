"""What is installed on a server: its jar, its plugins, and what its last start logged."""
import json, os, re, zipfile

import config, net, sources

PLUGIN_DESCRIPTORS = ("paper-plugin.yml", "plugin.yml", "velocity-plugin.json", "bungee.yml")
_hash_cache = {}  # (path, size, mtime) -> hashes


def hashes(path):
    st = os.stat(path)
    key = (path, st.st_size, st.st_mtime)
    if key not in _hash_cache:
        _hash_cache[key] = net.file_hashes(path)
    return _hash_cache[key]


# ---------------------------------------------------------------- tiny YAML reader for plugin.yml

def _yaml_scalar(v):
    v = v.split(" #", 1)[0].strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    return v


def _yaml_top(text):
    """Top-level keys of a plugin.yml: scalars and simple lists. Enough for name/version/depend."""
    out, key = {}, None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
            if not m:
                key = None
                continue
            key, val = m.group(1), m.group(2).strip()
            if val.startswith("["):
                out[key] = [_yaml_scalar(x) for x in val.strip("[]").split(",") if x.strip()]
            elif val:
                out[key] = _yaml_scalar(val)
            else:
                out[key] = []
        elif key and isinstance(out.get(key), list):
            m = re.match(r"^\s+-\s+(.*)$", line)
            if m:
                out[key].append(_yaml_scalar(m.group(1)))
    return out


def _paper_deps(text):
    """paper-plugin.yml `dependencies: server: Name: {required: true}` -> required names."""
    req, opt = [], []
    m = re.search(r"^dependencies:\s*\n((?:[ \t]+.*\n?)*)", text, re.M)
    if not m:
        return req, opt
    block = m.group(1)
    for name, body in re.findall(r"^\s{4}([A-Za-z0-9_.-]+):\s*\n((?:\s{6,}.*\n?)*)", block, re.M):
        (req if re.search(r"required:\s*true", body) else opt).append(name)
    return req, opt


def read_descriptor(path):
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            for d in PLUGIN_DESCRIPTORS:
                if d in names:
                    text = z.read(d).decode("utf-8", "replace")
                    if d.endswith(".json"):
                        j = json.loads(text)
                        deps = j.get("dependencies") or []
                        return {"name": j.get("name") or j.get("id"), "id": j.get("id"), "version": str(j.get("version", "")),
                                "descriptor": d, "website": str(j.get("url") or ""), "depend": [x["id"] for x in deps if not x.get("optional")],
                                "softdepend": [x["id"] for x in deps if x.get("optional")]}
                    y = _yaml_top(text)
                    dep, soft = y.get("depend") or [], y.get("softdepend") or []
                    if d == "paper-plugin.yml":
                        dep, soft = _paper_deps(text)
                    return {"name": str(y.get("name") or ""), "version": str(y.get("version") or ""), "descriptor": d,
                            "website": str(y.get("website") or ""),
                            "depend": dep if isinstance(dep, list) else [dep],
                            "softdepend": soft if isinstance(soft, list) else [soft]}
    except (zipfile.BadZipFile, OSError, ValueError, KeyError):
        return None
    return None


# ---------------------------------------------------------------- server jar

def identify_jar(path):
    """{"project": paper|folia|purpur|velocity|..., "mc": "26.2", "version": str, "build": int|None}"""
    info = {"project": None, "mc": None, "version": None, "build": None, "file": os.path.basename(path)}
    if not os.path.isfile(path):
        info["error"] = "jar not found"
        return info
    try:
        with zipfile.ZipFile(path) as z:
            names = set(z.namelist())
            if "META-INF/versions.list" in names:  # paperclip (Paper, Folia, Purpur, ...)
                line = z.read("META-INF/versions.list").decode().split("\n")[0].split("\t")
                if len(line) >= 3:
                    info["mc"] = line[1]
                    info["project"] = os.path.basename(line[2]).split("-")[0].lower()
                    info["version"] = line[1]
            elif "com/velocitypowered/proxy/Velocity.class" in names:
                info["project"] = "velocity"
                mf = z.read("META-INF/MANIFEST.MF").decode("utf-8", "replace") if "META-INF/MANIFEST.MF" in names else ""
                m = re.search(r"Implementation-Version:\s*(\S+)", mf)
                info["version"] = m.group(1) if m else None
            elif "io/papermc/paper/PaperBootstrap.class" in names or "org/bukkit/craftbukkit/Main.class" in names:
                info["project"] = "paper"
    except (zipfile.BadZipFile, OSError) as e:
        info["error"] = str(e)
        return info
    info["hashes"] = hashes(path)
    if info["project"] in sources.FILL_PROJECTS and info["version"]:
        try:
            info["build"] = sources.fill_find_build(info["project"], info["version"], info["hashes"]["sha256"])
        except Exception as e:  # network trouble shouldn't hide the server
            info["lookup_error"] = str(e)
    return info


def server_kind(jar_info):
    p = jar_info.get("project")
    return p if p in sources.LOADERS else "paper"


# ---------------------------------------------------------------- plugins

def plugins(server_dir):
    d = os.path.join(server_dir, "plugins")
    out = []
    if not os.path.isdir(d):
        return out
    for fn in sorted(os.listdir(d), key=str.lower):
        p = os.path.join(d, fn)
        if not fn.lower().endswith(".jar") or not os.path.isfile(p):
            continue
        desc = read_descriptor(p) or {}
        st = os.stat(p)
        out.append({"file": fn, "name": desc.get("name") or fn[:-4], "id": desc.get("id"), "version": desc.get("version", ""),
                    "descriptor": desc.get("descriptor"), "depend": desc.get("depend", []),
                    "softdepend": desc.get("softdepend", []), "size": st.st_size, "mtime": st.st_mtime,
                    "website": desc.get("website", ""), "hashes": hashes(p), "valid": bool(desc)})
    return out


def pluginportal_map(server_dir):
    """PluginPortal's own record of where its plugins came from: sha256 -> (source, ref), name -> (source, ref)."""
    p = os.path.join(server_dir, "plugins", "PluginPortal", "plugins.json")
    by_hash, by_name = {}, {}
    try:
        items = json.load(open(p))
    except (OSError, ValueError):
        return by_hash, by_name
    plat = {"MODRINTH": "modrinth", "HANGAR": "hangar", "SPIGOTMC": "spigot"}
    for it in items if isinstance(items, list) else []:
        src = plat.get(str(it.get("platform", "")).upper())
        if not src or not it.get("platformId"):
            continue
        val = (src, str(it["platformId"]))
        if it.get("sha256"):
            by_hash[it["sha256"]] = val
        if it.get("name"):
            by_name[it["name"].lower()] = val
    return by_hash, by_name


def duplicates(plugin_list):
    seen = {}
    for p in plugin_list:
        seen.setdefault(p["name"].lower(), []).append(p["file"])
    return {k: v for k, v in seen.items() if len(v) > 1}


# ---------------------------------------------------------------- log health

LOG_PATTERNS = [
    (re.compile(r"Error occurred while enabling (\S+) v?(\S+)"), "enable_failed"),
    (re.compile(r"Could not load plugin '([^']+)'"), "load_failed"),
    (re.compile(r"Could not load '([^']+)' in (?:folder|'plugins')"), "load_failed"),
    (re.compile(r"Ambiguous plugin name '([^']+)'"), "duplicate"),
    (re.compile(r"(?:Unknown/missing dependency plugins|missing dependencies?):?\s*\[?([^\]]+)"), "missing_dependency"),
    (re.compile(r"This crash report has been saved to: (.+)$"), "crash"),
    (re.compile(r"Encountered an unexpected exception"), "exception"),
]
DONE = re.compile(r"\]: Done \(([\d.,]+)s\)!|\bDone \(([\d.,]+)s\)!")
# any other ERROR line: Paper's "[12:00:00] [Server thread/ERROR]: [Plugin] msg" or a console "[12:00:00 ERROR]: msg"
ERROR_LINE = re.compile(r"(?:/| )ERROR\]:\s*(?:\[([^\]]+)\]\s*)?(.*)$")


def issue_key(i):
    """Identity of an issue across starts: kind + subject with numbers masked."""
    return i["kind"] + "|" + re.sub(r"\d+", "#", (i.get("subject") or "").lower())


def log_health(server_dir, since=None, lines=None):
    """Scan logs/latest.log. Returns {"exists", "mtime", "started", "stopped", "issues": [...]}."""
    path = os.path.join(server_dir or "", "logs", "latest.log")
    res = {"exists": False, "mtime": None, "started": False, "stopped": False, "issues": []}
    if lines is None:
        if not os.path.isfile(path):
            return res
        st = os.stat(path)
        res.update(exists=True, mtime=st.st_mtime)
        if since and st.st_mtime < since:
            return res
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()[-20000:]
    else:
        res["exists"] = True
    for line in lines:
        m = DONE.search(line)
        if m:
            res["started"] = True
            try:
                res["done_seconds"] = float((m.group(1) or m.group(2)).replace(",", ""))
            except ValueError:
                pass
        if "Stopping server" in line or "Shutting down" in line:
            res["stopped"] = True
        for rx, kind in LOG_PATTERNS:
            m = rx.search(line)
            if m:
                res["issues"].append({"kind": kind, "subject": m.group(1).strip() if m.groups() else "",
                                      "line": line.strip()[:400]})
                break
        else:
            m = ERROR_LINE.search(line)
            if m:
                tag, msg = m.group(1), m.group(2).strip()
                res["issues"].append({"kind": "error", "subject": (f"{tag}: {msg}" if tag else msg)[:160],
                                      "line": line.strip()[:400]})
                continue
            if not res["issues"]:
                continue
            last = res["issues"][-1]
            # the last "Caused by" after a failure is the root cause
            if line.lstrip().startswith("Caused by:"):
                last["cause"] = line.strip()[10:].strip()[:300]
            # otherwise the exception line right after the failure
            elif "cause" not in last and not line.startswith(("[", " ", "\t")) and re.match(r"^[\w.$]+(Exception|Error)\b", line):
                last["cause"] = line.strip()[:300]
    for i in res["issues"]:
        i["key"] = issue_key(i)
    return res
