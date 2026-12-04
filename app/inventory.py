"""What is installed on a server: its jar, its plugins, and what its last start logged."""
import gzip, json, os, re, zipfile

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
                                "main": str(j.get("main") or ""),
                                "descriptor": d, "website": str(j.get("url") or ""), "depend": [x["id"] for x in deps if not x.get("optional")],
                                "softdepend": [x["id"] for x in deps if x.get("optional")]}
                    y = _yaml_top(text)
                    dep, soft = y.get("depend") or [], y.get("softdepend") or []
                    if d == "paper-plugin.yml":
                        dep, soft = _paper_deps(text)
                    return {"name": str(y.get("name") or ""), "version": str(y.get("version") or ""), "descriptor": d,
                            "main": str(y.get("main") or ""),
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
# a plugin's own console line ("[12:00:00] [Server thread/INFO]: [CoreProtect] Minecraft 26.3 is not supported.")
PLUGIN_LINE = re.compile(r"\]:\s*\[([^\]]+)\]\s*(.*)$")
DISABLING = re.compile(r"^Disabling (\S+) v")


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
    said = {}       # plugin tag -> its last few console lines before "Done", for the reason it turned off
    turned_off = {}  # plugin name -> (tag, the disabling line), for plugins that switched off during startup
    for line in lines:
        if not res["started"]:
            pm = PLUGIN_LINE.search(line)
            if pm:
                tag, msg = pm.group(1), pm.group(2).strip()
                dm = DISABLING.match(msg)
                if dm:
                    turned_off.setdefault(dm.group(1), (tag, line.strip()[:400], list(said.get(tag, []))))
                else:
                    said.setdefault(tag, []).append(msg)
                    del said[tag][:-3]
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
    # A plugin that disabled itself before the server finished starting, without an ERROR line (e.g.
    # CoreProtect: "Minecraft 26.3 is not supported ... unable to start", all at INFO). Only once the
    # server is up: a crash or stop during startup disables everything, and that is reported anyway.
    if res["started"] and turned_off:
        reported = {(i.get("subject") or "").split(":")[0].strip().lower() for i in res["issues"]}
        for name, (tag, line, before) in turned_off.items():
            if name.lower() in reported or tag.lower() in reported:
                continue
            why = [x for x in before if not re.match(r"(Loading|Enabling) ", x)]
            res["issues"].append({"kind": "turned_off", "subject": name, "line": line,
                                  "cause": " ".join(why)[:300] or "it switched itself off while the server was starting"})
    for i in res["issues"]:
        i["key"] = issue_key(i)
    return res


# ---------------------------------------------------------------- one plugin's lines in the logs

LOG_TS = re.compile(r"^\[\d\d:\d\d:\d\d")
LOG_LEVEL = re.compile(r"[/ \[](ERROR|WARN|INFO|DEBUG)\]")


def _log_files(server_dir, logs):
    """latest.log plus up to logs-1 older rotated logs, oldest first: [(name, lines)]."""
    d = os.path.join(server_dir or "", "logs")
    try:
        rotated = sorted((f for f in os.listdir(d) if f.endswith((".log.gz", ".log")) and f != "latest.log"),
                         key=lambda f: os.path.getmtime(os.path.join(d, f)))
    except OSError:
        return []
    out = []
    for f in rotated[-max(0, logs - 1):] if logs > 1 else []:
        try:
            op = gzip.open if f.endswith(".gz") else open
            with op(os.path.join(d, f), "rt", encoding="utf-8", errors="replace") as fh:
                out.append((f, fh.read().splitlines()[-20000:]))
        except (OSError, EOFError):
            continue
    if os.path.isfile(os.path.join(d, "latest.log")):
        with open(os.path.join(d, "latest.log"), encoding="utf-8", errors="replace") as fh:
            out.append(("latest.log", fh.read().splitlines()[-20000:]))
    return out


def plugin_matcher(desc, file=None):
    """A test for one log line: does it mention this plugin? By its [tag], its name or id as a word,
    its jar file, or its code's package (stack traces)."""
    words = {w for w in ((desc or {}).get("name"), (desc or {}).get("id")) if w}
    if file:
        words.add(os.path.splitext(os.path.basename(file))[0])
    pats = [re.escape(w) for w in sorted(words, key=len, reverse=True)]
    main = (desc or {}).get("main") or ""
    pkg = main.rsplit(".", 1)[0] if "." in main else ""
    if pkg.count(".") >= 1:  # "com.example.plugin", not a bare "plugin"
        pats.append(re.escape(pkg) + r"[.$/]")
        pats.append(re.escape(pkg.replace(".", "/")) + "/")
    if not pats:
        return lambda line: False
    rx = re.compile(r"(?<![\w-])(?:" + "|".join(pats) + r")(?![\w-])", re.I)
    return lambda line: bool(rx.search(line))


def plugin_log(server_dir, desc, file=None, logs=1, limit=2000):
    """The log entries that mention one plugin. An entry is a timestamped line plus the lines that
    follow it without a timestamp (stack traces), shown whole when any of its lines matches.
    Returns {"files": [{"name", "entries": [{"level", "lines"}]}], "total", "cut"}."""
    hit = plugin_matcher(desc, file)
    res, total = [], 0
    for name, lines in _log_files(server_dir, logs):
        entries, cur = [], None
        for line in lines:
            if LOG_TS.match(line) or cur is None:
                if cur and cur["hit"]:
                    entries.append(cur)
                lv = LOG_LEVEL.search(line[:60])
                # Paper's startup list of every plugin would match them all
                skip = "[PluginInitializerManager]" in line
                cur = {"level": lv.group(1) if lv else "", "lines": [line], "hit": not skip and hit(line), "skip": skip}
            else:
                cur["lines"].append(line)
                cur["hit"] = cur["hit"] or (not cur["skip"] and hit(line))
        if cur and cur["hit"]:
            entries.append(cur)
        for e in entries:
            del e["hit"], e["skip"]
        total += len(entries)
        res.append({"name": name, "entries": entries})
    cut = total > limit
    while total > limit:  # drop the oldest
        f = next(f for f in res if f["entries"])
        drop = min(len(f["entries"]), total - limit)
        del f["entries"][:drop]
        total -= drop
    return {"files": res, "total": total, "cut": cut}


# ---------------------------------------------------------------- PlaceholderAPI add-ons ("expansions")

PAPI_DIR = os.path.join("plugins", "PlaceholderAPI", "expansions")
PAPI_REGISTERED = re.compile(r"registered (?:external )?expansion: (\S+) \[([^\]]+)\]", re.I)
PAPI_FAILED = re.compile(r"Failed to load expansion class (\S+)", re.I)


def expansion_name(fname):
    """'Expansion-LuckPerms_GVIuEby.jar' -> 'luckperms'; 'ChunkyPlaceholderExpansion-1.0.1.jar' -> 'chunky';
    'WorldGuard-Expansion-1.4.2.jar' -> 'worldguard'. A best guess at the eCloud name, lower case."""
    n = re.sub(r"\.jar$", "", fname, flags=re.I)
    n = re.sub(r"^(PAPI-)?Expansion-", "", n, flags=re.I)
    n = re.sub(r"[-_]v?\d[\w.+-]*$", "", n)              # version suffix
    n = re.sub(r"_[A-Za-z0-9]{5,8}$", "", n)               # eCloud's random suffix (Expansion-Player_QKZu05Z)
    n = re.sub(r"[-_]?(PlaceholderExpansion|Expansion|Placeholders?)$", "", n, flags=re.I)
    return n.lower()


def papi_expansions(server_dir):
    """PlaceholderAPI add-ons in plugins/PlaceholderAPI/expansions, with what the last start said about
    each: [{"file", "name", "version" (as registered, or None), "loaded": True/False/None, "error"}]."""
    d = os.path.join(server_dir, PAPI_DIR)
    if not os.path.isdir(d):
        return []
    registered, failed = {}, {}
    try:
        with open(os.path.join(server_dir, "logs", "latest.log"), encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()[-20000:]
    except OSError:
        lines = []
    for i, line in enumerate(lines):
        m = PAPI_REGISTERED.search(line)
        if m:
            registered[m.group(1).lower()] = m.group(2)
            continue
        m = PAPI_FAILED.search(line)
        if m:
            cause = next((l.strip()[10:].strip() for l in lines[i + 1:i + 40] if l.lstrip().startswith("Caused by:")), "")
            failed[m.group(1).split(".")[-1]] = cause or line.strip()
    out = []
    for fn in sorted(os.listdir(d), key=str.lower):
        p = os.path.join(d, fn)
        if not fn.lower().endswith(".jar") or not os.path.isfile(p):
            continue
        name = expansion_name(fn)
        try:
            with zipfile.ZipFile(p) as z:
                classes = {os.path.basename(n)[:-6] for n in z.namelist() if n.endswith(".class")}
        except (zipfile.BadZipFile, OSError):
            classes = set()
        e = {"file": fn, "name": name, "version": registered.get(name), "loaded": None, "error": None,
             "hashes": hashes(p)}
        bad = next((c for c in classes if c in failed), None)
        if bad:
            e["loaded"], e["error"] = False, failed[bad]
        elif e["version"]:
            e["loaded"] = True
        out.append(e)
    return out


# ---------------------------------------------------------------- does a jar know a Minecraft version?

def _class_strings(data):
    """UTF-8 strings in a class file's constant pool."""
    out = set()
    if data[:4] != b"\xca\xfe\xba\xbe":
        return out
    count = int.from_bytes(data[8:10], "big")
    i, k = 10, 1
    try:
        while k < count:
            tag = data[i]
            if tag == 1:
                ln = int.from_bytes(data[i + 1:i + 3], "big")
                out.add(data[i + 3:i + 3 + ln].decode("utf-8", "replace"))
                i += 3 + ln
            elif tag in (7, 8, 16, 19, 20):
                i += 3
            elif tag == 15:
                i += 4
            elif tag in (3, 4, 9, 10, 11, 12, 17, 18):
                i += 5
            elif tag in (5, 6):
                i += 9
                k += 1  # long/double take two slots
            else:
                break
            k += 1
    except IndexError:
        pass
    return out


def jar_knows_version(path, version, name_hint=r"Protocol|Version|Codec"):
    """True if a class whose name matches name_hint has the exact string `version` (e.g. "26.3") in its
    constant pool: how Velocity, ViaVersion and Geyser list the Minecraft versions they speak.
    None when the jar can't be read."""
    rx = re.compile(name_hint)
    want = {version, version + ".0"} if version.count(".") == 1 else {version}
    vt = tuple(int(x) for x in version.split(".") if x.isdigit())
    rng = re.compile(r"^(\d+(?:\.\d+)+)-(\d+(?:\.\d+)+)$")  # ViaVersion writes "26.1-26.1.2"

    def knows(strings):
        if strings & want:
            return True
        for s in strings:
            m = rng.match(s)
            if m and tuple(map(int, m.group(1).split("."))) <= vt <= tuple(map(int, m.group(2).split("."))):
                return True
        return False
    try:
        with zipfile.ZipFile(path) as z:
            for n in z.namelist():
                if n.endswith(".class") and rx.search(os.path.basename(n)):
                    if knows(_class_strings(z.read(n))):
                        return True
    except (zipfile.BadZipFile, OSError):
        return None
    return False
