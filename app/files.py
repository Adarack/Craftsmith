"""A small file browser and text editor for a server's folder (server.properties, plugin configs).

Paths are relative to the server's folder and can't leave it (symlinks included). Only text files
up to MAX_EDIT bytes can be edited; logs are read-only. A save is refused when the file changed on
disk after it was opened (a plugin may rewrite its config), and the previous version is kept in
Craftsmith's data folder so it can be restored."""
import hashlib, json, os, re, shutil, time

import config, planner

MAX_EDIT = 2 * 1024 * 1024
MAX_LIST = 3000
KEEP_VERSIONS = 20
TEXT = {".yml", ".yaml", ".properties", ".json", ".json5", ".toml", ".conf", ".cfg", ".ini", ".txt", ".md",
        ".csv", ".mcmeta", ".lang", ".sk", ".js", ".html", ".xml", ".sh", ".env", ".list", ".secret"}
READ_ONLY = {".log"}


class FileError(ValueError):
    pass


def _root(server):
    return os.path.realpath(planner.server_dir(server))


def resolve(server, rel):
    """rel (relative to the server folder) -> real path inside it."""
    root = _root(server)
    rel = (rel or "").replace("\\", "/").strip("/")
    if any(p in ("..",) for p in rel.split("/")):
        raise FileError("that path isn't inside the server's folder")
    full = os.path.realpath(os.path.join(root, rel))
    if full != root and not full.startswith(root + os.sep):
        raise FileError("that path isn't inside the server's folder")
    return root, full, rel


def _kind(path, size):
    ext = os.path.splitext(path)[1].lower()
    if ext in READ_ONLY:
        return "text", "logs are read-only"
    if ext in TEXT or os.path.basename(path) in ("eula.txt", "permissions.yml", "ops.json", "whitelist.json"):
        if size > MAX_EDIT:
            return "text", f"too big to edit here (over {MAX_EDIT // 1048576} MB)"
        return "text", None
    return "other", "not a text file Craftsmith edits"


def listing(server, rel=""):
    root, full, rel = resolve(server, rel)
    if not os.path.isdir(full):
        raise FileError("not a folder")
    out = []
    with os.scandir(full) as it:
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                continue
            if e.is_symlink():
                continue  # don't follow links out of the server's folder
            if e.is_dir(follow_symlinks=False):
                out.append({"name": e.name, "type": "dir", "mtime": st.st_mtime})
            else:
                kind, why = _kind(e.name, st.st_size)
                out.append({"name": e.name, "type": "file", "size": st.st_size, "mtime": st.st_mtime,
                            "editable": kind == "text" and not why, "viewable": kind == "text" and st.st_size <= MAX_EDIT})
            if len(out) >= MAX_LIST:
                break
    out.sort(key=lambda x: (x["type"] != "dir", x["name"].lower()))
    return {"path": rel, "entries": out, "truncated": len(out) >= MAX_LIST}


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def read(server, rel):
    root, full, rel = resolve(server, rel)
    if not os.path.isfile(full):
        raise FileError("no such file")
    size = os.path.getsize(full)
    kind, why = _kind(full, size)
    if kind != "text" or size > MAX_EDIT:
        raise FileError(why or "can't open that file here")
    with open(full, "rb") as f:
        data = f.read()
    if b"\x00" in data[:8192]:
        raise FileError("that's a binary file")
    return {"path": rel, "text": data.decode("utf-8", "replace"), "sha": _sha(data), "size": size,
            "mtime": os.path.getmtime(full), "editable": why is None, "readonly_reason": why}


def check(rel, text):
    """Problems that would stop the file loading (empty list when it looks fine)."""
    ext = os.path.splitext(rel)[1].lower()
    problems = []
    if ext == ".json":
        try:
            json.loads(text)
        except ValueError as e:
            problems.append(f"isn't valid JSON: {e}")
    if ext in (".yml", ".yaml"):
        for n, line in enumerate(text.split("\n"), 1):
            if re.match(r"^ *\t", line):
                problems.append(f"line {n} is indented with a tab; YAML only allows spaces")
                break
    return problems


def _history_dir(server, rel):
    return os.path.join(config.DATA_DIR, "file-history", server["server_id"], rel.replace("/", "%2F"))


def save(server, rel, text, base_sha, force=False):
    """Write text to the file. base_sha is the version the editor opened ('' for a new file)."""
    root, full, rel = resolve(server, rel)
    if not rel or os.path.isdir(full):
        raise FileError("pick a file")
    exists = os.path.isfile(full)
    kind, why = _kind(full, len(text.encode()))
    if kind != "text" or why:
        raise FileError(why or "can't save that file here")
    if exists:
        with open(full, "rb") as f:
            cur = f.read()
        if _sha(cur) != base_sha:
            raise FileError("the file changed on disk since you opened it (a plugin may have rewritten it). "
                            "Reload it, then make your change again")
    elif base_sha:
        raise FileError("the file was deleted since you opened it")
    problems = [] if force else check(rel, text)
    if problems:
        raise FileError("not saved: it " + "; ".join(problems) + ". Fix it, or save anyway")
    data = text.encode("utf-8")
    backup = None
    if exists:
        hd = _history_dir(server, rel)
        os.makedirs(hd, exist_ok=True)
        backup = time.strftime("%Y%m%d-%H%M%S")
        bp = os.path.join(hd, backup + ".txt")
        if not os.path.exists(bp):  # two saves in one second: keep the earlier (pre-edit) copy
            with open(bp, "wb") as f:
                f.write(cur)
        for old in sorted(os.listdir(hd))[:-KEEP_VERSIONS]:
            os.remove(os.path.join(hd, old))
    tmp = full + ".craftsmith-new"
    with open(tmp, "wb") as f:
        f.write(data)
    ref = full if exists else os.path.dirname(full)
    try:
        st = os.stat(ref)
        os.chown(tmp, st.st_uid, st.st_gid)
        os.chmod(tmp, (st.st_mode & 0o777) if exists else 0o644)
    except OSError:
        pass
    os.replace(tmp, full)
    return {"ok": True, "sha": _sha(data), "mtime": os.path.getmtime(full), "backup": backup}


def history(server, rel):
    root, full, rel = resolve(server, rel)
    hd = _history_dir(server, rel)
    if not os.path.isdir(hd):
        return []
    return [{"version": f[:-4], "size": os.path.getsize(os.path.join(hd, f))}
            for f in sorted(os.listdir(hd), reverse=True) if f.endswith(".txt")]


def old_version(server, rel, version):
    root, full, rel = resolve(server, rel)
    if not re.fullmatch(r"\d{8}-\d{6}", version or ""):
        raise FileError("bad version")
    p = os.path.join(_history_dir(server, rel), version + ".txt")
    if not os.path.isfile(p):
        raise FileError("no such version")
    with open(p, "rb") as f:
        return {"path": rel, "version": version, "text": f.read().decode("utf-8", "replace")}
