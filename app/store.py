"""SQLite state: plugin source links, holds, jobs and cached check results."""
import json, os, sqlite3, threading, time

import config

_lock = threading.RLock()
_db = None


def db():
    global _db
    with _lock:
        if _db is None:
            os.makedirs(config.DATA_DIR, exist_ok=True)
            _db = sqlite3.connect(os.path.join(config.DATA_DIR, "craftsmith.sqlite"), check_same_thread=False)
            _db.row_factory = sqlite3.Row
            _db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS links (name TEXT PRIMARY KEY, source TEXT NOT NULL, ref TEXT NOT NULL, updated REAL);
            CREATE TABLE IF NOT EXISTS holds (server_id TEXT, name TEXT, note TEXT, PRIMARY KEY (server_id, name));
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, server_id TEXT, server_name TEXT, kind TEXT, status TEXT,
                created REAL, finished REAL, request TEXT, result TEXT, log TEXT DEFAULT '');
            CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE IF NOT EXISTS accepted (scope TEXT, key TEXT, subject TEXT, who TEXT, at REAL,
                PRIMARY KEY (scope, key));
            """)
            cols = {r[1] for r in _db.execute("PRAGMA table_info(jobs)")}
            if "user" not in cols:
                _db.execute("ALTER TABLE jobs ADD COLUMN user TEXT")
            if "progress" not in cols:
                _db.execute("ALTER TABLE jobs ADD COLUMN progress REAL DEFAULT 0")
                _db.execute("ALTER TABLE jobs ADD COLUMN stage TEXT DEFAULT ''")
            # a job that was running when the container stopped can't still be running
            _db.execute("UPDATE jobs SET status='interrupted', finished=? WHERE status IN ('queued','running')", (time.time(),))
            _db.commit()
        return _db


def _q(sql, args=(), one=False):
    with _lock:
        cur = db().execute(sql, args)
        rows = [dict(r) for r in cur.fetchall()]
        db().commit()
    return (rows[0] if rows else None) if one else rows


# links: plugin name (lower) -> source/ref chosen by the user
def links():
    return {r["name"]: (r["source"], r["ref"]) for r in _q("SELECT * FROM links")}


def set_link(name, source, ref):
    if not source:
        _q("DELETE FROM links WHERE name=?", (name.lower(),))
    else:
        _q("INSERT OR REPLACE INTO links VALUES (?,?,?,?)", (name.lower(), source, ref, time.time()))


def holds(server_id):
    return {r["name"]: r["note"] for r in _q("SELECT * FROM holds WHERE server_id=?", (server_id,))}


def set_hold(server_id, name, on, note=""):
    if on:
        _q("INSERT OR REPLACE INTO holds VALUES (?,?,?)", (server_id, name.lower(), note))
    else:
        _q("DELETE FROM holds WHERE server_id=? AND name=?", (server_id, name.lower()))


def kv_get(k, default=None):
    r = _q("SELECT v FROM kv WHERE k=?", (k,), one=True)
    return json.loads(r["v"]) if r else default


def kv_set(k, v):
    _q("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v, default=str)))


# jobs
def job_create(server_id, server_name, kind, request, user=None):
    with _lock:
        cur = db().execute("INSERT INTO jobs (server_id, server_name, kind, status, created, request, user) VALUES (?,?,?,?,?,?,?)",
                           (server_id, server_name, kind, "queued", time.time(), json.dumps(request), user))
        db().commit()
        return cur.lastrowid


def job_log(jid, msg):
    line = time.strftime("%H:%M:%S ") + msg + "\n"
    _q("UPDATE jobs SET log = log || ? WHERE id=?", (line, jid))


def job_progress(jid, pct, stage):
    _q("UPDATE jobs SET progress=?, stage=? WHERE id=?", (round(max(0.0, min(100.0, pct)), 1), stage, jid))


def job_set(jid, **kw):
    for k, v in kw.items():
        if k in ("result", "request"):
            v = json.dumps(v, default=str)
        _q(f"UPDATE jobs SET {k}=? WHERE id=?", (v, jid))


def _job_row(r):
    if r:
        for k in ("request", "result"):
            r[k] = json.loads(r[k]) if r.get(k) else None
    return r


def job(jid):
    return _job_row(_q("SELECT * FROM jobs WHERE id=?", (jid,), one=True))


def jobs(server_id=None, limit=30):
    if server_id:
        rows = _q("SELECT id, server_id, server_name, kind, status, created, finished, progress, stage, result, user, request FROM jobs WHERE server_id=? ORDER BY id DESC LIMIT ?", (server_id, limit))
    else:
        rows = _q("SELECT id, server_id, server_name, kind, status, created, finished, progress, stage, result, user, request FROM jobs ORDER BY id DESC LIMIT ?", (limit,))
    for r in rows:
        r["result"] = json.loads(r["result"]) if r.get("result") else None
        r["request"] = json.loads(r["request"]) if r.get("request") else None
    return rows


def active_job(server_id):
    return _q("SELECT id, kind, status, progress, stage FROM jobs WHERE server_id=? AND status IN ('queued','running') ORDER BY id DESC LIMIT 1", (server_id,), one=True)


# accepted log errors: scope is a server id or "*" (every server)
def accepted(server_id=None):
    rows = _q("SELECT * FROM accepted WHERE scope IN (?, '*') ORDER BY at", (server_id or "*",)) if server_id else _q("SELECT * FROM accepted ORDER BY at")
    return rows


def accepted_keys(server_id):
    return {r["key"] for r in accepted(server_id)}


def accept(scope, key, subject, who):
    _q("INSERT OR REPLACE INTO accepted VALUES (?,?,?,?,?)", (scope, key, subject, who, time.time()))


def unaccept(scope, key):
    _q("DELETE FROM accepted WHERE scope=? AND key=?", (scope, key))
