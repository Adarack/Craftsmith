"""AMP (CubeCoders) panel backend. With PANEL=amp, crafty.py hands its server/console/backup functions to
these, so the rest of Craftsmith talks to AMP the same way it talks to Crafty.

Craftsmith logs in to AMP's main panel (ADS) and reaches each instance through it at
/API/ADSModule/Servers/<InstanceID>/API/... Server files are read straight from disk: run Craftsmith on
the AMP host with AMP's instances folder mounted at AMP_INSTANCES (default /amp/instances)."""
import datetime, os, re, threading, time

import config, net
from crafty import CraftyError, verify_zip  # noqa: F401  (re-exported)

# AMP's ApplicationState values in which the game server process isn't running
NOT_RUNNING = {-1, 0, 50, 100, 200}  # Undefined, Stopped, Sleeping, Failed, Suspended
STATE_NAMES = {-1: "Undefined", 0: "Stopped", 5: "PreStart", 7: "Configuring", 10: "Starting", 20: "Ready",
               30: "Restarting", 40: "Stopping", 45: "PreparingForSleep", 50: "Sleeping", 60: "Waiting",
               70: "Installing", 75: "Updating", 80: "AwaitingUserInput", 100: "Failed", 200: "Suspended",
               250: "Maintenance", 999: "Indeterminate"}

_lock = threading.Lock()
_sessions = {}  # None (ADS) or InstanceID -> session id
_names = {}  # InstanceID -> InstanceName (folder under AMP_INSTANCES)


def configured():
    return bool(config.AMP_URL and config.AMP_USERNAME and config.AMP_PASSWORD)


def _ctx():
    return None if config.AMP_VERIFY_TLS else net.insecure_context()


def _base(iid):
    return config.AMP_URL + (f"/API/ADSModule/Servers/{iid}/API/" if iid else "/API/")


def _post(iid, method, body):
    try:
        return net.request(_base(iid) + method, "POST", body, {"Accept": "application/json"}, timeout=60, context=_ctx())
    except net.HttpError as e:
        raise CraftyError(f"AMP {method}: {e}") from None


def _login(iid):
    r = _post(iid, "Core/Login", {"username": config.AMP_USERNAME, "password": config.AMP_PASSWORD,
                                  "token": "", "rememberMe": False})
    if not isinstance(r, dict) or not r.get("success") or not r.get("sessionID"):
        why = (r or {}).get("resultReason") if isinstance(r, dict) else r
        raise CraftyError(f"AMP login as {config.AMP_USERNAME} failed{' on an instance' if iid else ''}: {why}")
    _sessions[iid] = r["sessionID"]
    return r["sessionID"]


def _is_error(r):
    # AMP reports failures as {"Title", "Message", "StackTrace"} with HTTP 200
    return isinstance(r, dict) and "Title" in r and "Message" in r and "StackTrace" in r


def _call(method, body=None, iid=None):
    """Call AMP. iid=None is the main panel (ADS), else an instance through it. Logs in when needed and
    once more if the session has expired."""
    if not configured():
        raise CraftyError("AMP_URL, AMP_USERNAME and AMP_PASSWORD are not set")
    for attempt in (0, 1):
        with _lock:
            sess = _sessions.get(iid) or _login(iid)
        r = _post(iid, method, dict(body or {}, SESSIONID=sess))
        if _is_error(r):
            text = f"{r.get('Title')}: {r.get('Message')}"
            if attempt == 0 and re.search(r"(?i)unauthori[sz]ed|session|login", text):
                _sessions.pop(iid, None)
                continue
            raise CraftyError(f"AMP {method}: {text}")
        if isinstance(r, dict) and r.get("Status") is False and "Reason" in r:  # ActionResult
            raise CraftyError(f"AMP {method}: {r.get('Reason') or 'refused'}")
        return r
    raise CraftyError(f"AMP {method}: not authorised")


def _result(r):
    """Some AMP calls wrap their value as {"result": ...}."""
    return r.get("result") if isinstance(r, dict) and set(r) <= {"result", "Status", "Reason"} and "result" in r else r


# -- reading AMP's own settings files -------------------------------------------------------------

def _kvp(path):
    out = {}
    try:
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.rstrip("\r\n").split("=", 1)
                    out[k.strip()] = v
    except OSError:
        pass
    return out


def _instance_dir(name):
    return os.path.join(config.AMP_INSTANCES, name)


def _server_type(kv):
    t = (kv.get("Minecraft.ServerType") or "").lower()
    return "minecraft-bedrock" if "bedrock" in t or "pocket" in t or "mcpe" in t else "minecraft-java"


def _executable(kv, sdir, kind):
    if kind == "minecraft-bedrock":
        return "bedrock_server"
    jar = (kv.get("Minecraft.ServerJAR") or "").strip()
    if jar and not jar.startswith("["):
        return jar
    # [Autoselect]: the jar AMP would pick, by its own preference order
    for j in ("paper.jar", "velocity.jar", "purpur.jar", "folia.jar", "spigot.jar", "paperclip.jar", "minecraft_server.jar"):
        if os.path.isfile(os.path.join(sdir, j)):
            return j
    return jar


def _to_server(inst):
    iid, name = inst.get("InstanceID"), inst.get("InstanceName") or ""
    _names[iid] = name
    idir = _instance_dir(name)
    kv = _kvp(os.path.join(idir, "MinecraftModule.kvp"))
    amp = _kvp(os.path.join(idir, "AMPConfig.conf"))
    sdir = os.path.normpath(os.path.join(idir, kv.get("Minecraft.ServerPath") or "./Minecraft/"))
    kind = _server_type(kv)
    try:
        port = int(kv.get("Minecraft.PortNumber") or kv.get("Minecraft.BedrockPortNumber") or 0) or None
    except ValueError:
        port = None
    return {"server_id": iid, "server_name": inst.get("FriendlyName") or name, "instance_name": name,
            "path": sdir, "executable": _executable(kv, sdir, kind), "type": kind, "server_port": port,
            "auto_start": (amp.get("AMP.AppStartupMode") or "DoNothing") not in ("DoNothing", "0"),
            "amp_running": bool(inst.get("Running")), "app_state": inst.get("AppState"),
            "server_type": kv.get("Minecraft.ServerType"), "panel": "amp"}


def _instances():
    targets = _call("ADSModule/GetInstances") or []
    targets = _result(targets) or []
    out = []
    for t in targets if isinstance(targets, list) else []:
        for inst in t.get("AvailableInstances") or []:
            if inst.get("Module") == "Minecraft":
                out.append(inst)
    return out


def servers():
    return [_to_server(i) for i in _instances()]


def server(sid):
    for i in _instances():
        if i.get("InstanceID") == sid:
            s = _to_server(i)
            st = stats(sid, inst=i)
            s["status"] = {"running": st.get("running"), "backing_up": False, "updating": st.get("state") in (70, 75)}
            return s
    raise CraftyError(f"AMP has no Minecraft instance {sid}")


def _uptime_seconds(v):
    """AMP uptime as "d:hh:mm:ss" (also "d.hh:mm:ss" or "hh:mm:ss")."""
    m = re.match(r"^(?:(\d+)[.:])?(\d+):(\d+):(\d+)$", str(v or "").split(".")[0] if str(v or "").count(":") == 3 else str(v or ""))
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + s


def stats(sid, inst=None):
    """{running, online, started (UTC "YYYY-mm-dd HH:MM:SS"), state, version}."""
    if inst is None:
        inst = next((i for i in _instances() if i.get("InstanceID") == sid), None)
        if inst is None:
            raise CraftyError(f"AMP has no Minecraft instance {sid}")
    if not inst.get("Running"):  # the instance's own AMP process is off, so the game is too
        return {"running": False, "online": 0, "started": None, "state": 0}
    r = _call("Core/GetStatus", iid=sid) or {}
    state = r.get("State")
    running = state not in NOT_RUNNING
    users = ((r.get("Metrics") or {}).get("Active Users") or {}).get("RawValue")
    up = _uptime_seconds(r.get("Uptime")) if running else None
    started = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=up)).strftime("%Y-%m-%d %H:%M:%S") if up else None
    return {"running": running, "online": int(users or 0) if running else 0, "started": started, "state": state,
            "state_name": STATE_NAMES.get(state, str(state)), "version": None}


def is_running(sid):
    return bool(stats(sid).get("running"))


def players(sid):
    st = stats(sid)
    return int(st.get("online") or 0) if st.get("running") else 0


def command(sid, text):
    return _call("Core/SendConsoleMessage", {"message": text}, iid=sid)


# AMP has no "update URL"; its Update button downloads the version named in a setting. Pointing that
# setting at the version Craftsmith installed keeps AMP's Update from pulling a different one.
_VERSION_NODES = {"paper": "SpecificPaperVersion", "velocity": "SpecificVelocityVersion",
                  "purpur": "SpecificPurpurVersion", "folia": "SpecificFoliaVersion"}


def set_update_url(sid, url):
    m = re.search(r"/(paper|velocity|purpur|folia)-(.+?)-(\d+)\.jar(?:$|\?)", url or "")
    if not m:
        raise CraftyError("AMP's Update button picks a version, not a download address, and Craftsmith "
                          f"can't tell the version from {url}")
    node = f"MinecraftModule.Minecraft.{_VERSION_NODES[m.group(1)]}"
    try:
        _call("Core/SetConfig", {"node": node, "value": m.group(2)}, iid=sid)
    except CraftyError as e:
        raise CraftyError(f"couldn't set AMP's {node} to {m.group(2)} (Craftsmith's AMP role needs permission "
                          f"to change that setting): {e}") from None
    return {"node": node, "value": m.group(2)}


def set_update_version(sid, project, version):
    """Point AMP's version setting at a version directly (used after a server jar change)."""
    node = _VERSION_NODES.get((project or "").lower())
    if not node:
        return None
    _call("Core/SetConfig", {"node": f"MinecraftModule.Minecraft.{node}", "value": version}, iid=sid)
    return node


# -- backups ----------------------------------------------------------------------------------------
# AMP keeps one list of backups per instance (no named configs like Crafty). Craftsmith shows them as a
# single "AMP backups" config; each backup is named "<date> <title> ~ <id>" so it sorts newest first.

AMP_CONF = {"backup_id": "amp", "backup_name": "AMP backups", "backup_type": "zip_vault", "max_backups": None}


def backups(sid):
    return [dict(AMP_CONF)]


def _backup_list(sid):
    r = _result(_call("LocalFileBackupPlugin/GetBackups", iid=sid)) or []
    return r if isinstance(r, list) else []


def _when(b):
    """The backup's time (AMP gives UTC, e.g. "2026-12-05T22:19:10.5557364Z") as local "YYYY-mm-dd_HH-MM-SS"."""
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", str(b.get("Timestamp") or b.get("ModifiedDate") or ""))
    if not m:
        return ""
    t = datetime.datetime(*map(int, m.groups()), tzinfo=datetime.timezone.utc)
    return t.astimezone().strftime("%Y-%m-%d_%H-%M-%S")


def _label(b):
    title = re.sub(r"[/~]", "-", str(b.get("Name") or "backup"))
    return f"{_when(b)} {title} ~ {b.get('Id')}"


def backup_files(sid, bid=None):
    return sorted((_label(b) for b in _backup_list(sid)), reverse=True)  # newest first


def own_backup_status(sid):
    return dict(AMP_CONF), None


def pick_backup(sid, log=print, create=True):
    return dict(AMP_CONF)


def backup_status(sid, bid=None):
    return {}


def _tasks(sid):
    try:
        r = _call("Core/GetUpdates", iid=sid) or {}
    except CraftyError:
        return []
    return [t for t in (r.get("Tasks") or []) if t.get("State") not in (2, 3, 4)]  # not Completed/Failed/Cancelled


def _backup_zip(sid, b):
    """The backup's file on disk, if Craftsmith can see it. AMP names it "<yyyymmdd-HHMMSS>-<Id without
    dashes>.zip"."""
    name = _names.get(sid)
    if not name:
        servers()
        name = _names.get(sid)
    folder = os.path.join(_instance_dir(name or ""), "Backups")
    bid = str(b.get("Id") or "")
    if not bid:
        return None
    try:
        names = os.listdir(folder)
    except OSError:
        return None
    for f in sorted(names):
        stem = f.rsplit(".zip", 1)[0] if f.endswith(".zip") else None
        if stem and (stem == bid or stem.endswith("-" + bid.replace("-", ""))):
            return os.path.join(folder, f)
    return None


def run_backup(sid, log=print, progress=None):
    """Take an AMP backup and wait for it to appear in the instance's backup list. Returns ("amp", label)."""
    before = {b.get("Id") for b in _backup_list(sid)}
    expected = max((int(b.get("TotalSizeBytes") or 0) for b in _backup_list(sid)), default=0)
    log("Taking an AMP backup")
    _call("LocalFileBackupPlugin/TakeBackup", {"Title": "Craftsmith", "Description": "Before a Craftsmith change",
                                               "Sticky": False}, iid=sid)
    t0 = time.time()
    while time.time() - t0 < config.BACKUP_TIMEOUT:
        time.sleep(5)
        new = [b for b in _backup_list(sid) if b.get("Id") not in before]
        if new:
            b = new[0]
            size = int(b.get("TotalSizeBytes") or 0)
            log(f"Backup done: {b.get('Name')} ({size / 1048576:.0f} MB)")
            path = _backup_zip(sid, b)
            if path and path.endswith(".zip"):
                log(verify_zip(path))
            return "amp", _label(b)
        if progress and expected:
            tasks = [t for t in _tasks(sid) if "backup" in str(t.get("Name", "") + t.get("Description", "")).lower()]
            pct = max((float(t.get("ProgressPercent") or 0) for t in tasks), default=0)
            progress(min(0.98, pct / 100 if pct else (time.time() - t0) / 600))
        if time.time() - t0 > 120 and not _tasks(sid) and not [b for b in _backup_list(sid) if b.get("Id") not in before]:
            raise CraftyError("AMP didn't start a backup within 2 minutes (see the instance's log in AMP)")
    raise CraftyError(f"AMP backup did not finish within {config.BACKUP_TIMEOUT}s")


def restore_backup(sid, bid, filename):
    """Restore one of AMP's backups (filename as backup_files lists it) and wait for AMP to finish."""
    m = re.search(r"~ (\S+)$", filename or "")
    if not m:
        raise CraftyError(f"not an AMP backup: {filename}")
    _call("LocalFileBackupPlugin/RestoreBackup", {"BackupId": m.group(1), "DeleteExistingData": False}, iid=sid)
    time.sleep(5)
    t0 = time.time()
    while time.time() - t0 < config.BACKUP_TIMEOUT and _tasks(sid):
        time.sleep(5)


# -- power -------------------------------------------------------------------------------------------

def _ensure_instance(sid, log):
    """Start the instance's own AMP process if it's off (the game can't start without it)."""
    inst = next((i for i in _instances() if i.get("InstanceID") == sid), None)
    if inst is None:
        raise CraftyError(f"AMP has no Minecraft instance {sid}")
    if inst.get("Running"):
        return
    log(f"Starting AMP instance {inst.get('InstanceName')}")
    _call("ADSModule/StartInstance", {"InstanceName": inst.get("InstanceName")})
    t0 = time.time()
    while time.time() - t0 < 120:
        time.sleep(3)
        inst = next((i for i in _instances() if i.get("InstanceID") == sid), {})
        if inst.get("Running"):
            _sessions.pop(sid, None)
            time.sleep(3)
            return
    raise CraftyError(f"AMP instance {inst.get('InstanceName')} didn't start within 2 minutes")


def wait_running(sid, want, timeout, log=print, tick=None):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if tick:
            tick(time.time() - t0)
        try:
            if is_running(sid) == want:
                return True
        except CraftyError as e:
            log(f"status: {e}")
        time.sleep(3)
    return False


def stop(sid, log=print, progress=None):
    if not is_running(sid):
        return False
    log("Stopping the server")
    _call("Core/Stop", iid=sid)
    tick = (lambda t: progress(min(0.95, t / 20))) if progress else None
    if not wait_running(sid, False, config.STOP_TIMEOUT, log, tick):
        raise CraftyError(f"server did not stop within {config.STOP_TIMEOUT}s")
    time.sleep(3)
    return True


def start(sid, log=print):
    _ensure_instance(sid, log)
    log("Starting the server")
    _call("Core/Start", iid=sid)
    # AMP stops at "awaiting user input" (a new server's EULA, usually) or "failed" without the game ever
    # logging anything, so say why now instead of waiting out the start timeout.
    t0 = time.time()
    while time.time() - t0 < 30:
        time.sleep(3)
        state = (_call("Core/GetStatus", iid=sid) or {}).get("State")
        if state == 80:
            raise CraftyError("AMP is waiting for an answer in the server's console before it starts "
                              "(for a new server, usually accepting the Minecraft EULA). Answer it in AMP, then retry")
        if state == 100:
            raise CraftyError("AMP says the server failed to start (see its console in AMP)")
        if state in (20, 30) or (state == 10 and time.time() - t0 > 6):
            return


def action(sid, name, action_id=None):
    if name == "start_server":
        return start(sid)
    if name == "stop_server":
        return _call("Core/Stop", iid=sid)
    if name == "restart_server":
        return _call("Core/Restart", iid=sid)
    if name == "backup_server":
        return run_backup(sid)
    raise CraftyError(f"AMP has no action {name}")


EXPORTS = ("configured", "servers", "server", "stats", "is_running", "players", "command", "set_update_url",
           "action", "backups", "backup_files", "restore_backup", "own_backup_status", "pick_backup",
           "backup_status", "run_backup", "wait_running", "stop", "start")

if config.PANEL == "amp":
    import crafty as _crafty
    _crafty._use(__import__(__name__))
