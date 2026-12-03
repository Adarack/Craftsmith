"""Checks across servers: proxy forwarding (can a backend be joined around the proxy?), Bedrock
versions, and settings that differ between servers."""
import os, re

import crafty, net, planner, rehearse, sources

SECRET_KEY = re.compile(r"pass(word)?|secret|token|api-?key|^key$|webhook|credential", re.I)


# ---------------------------------------------------------------- proxy forwarding

def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def velocity_info(sdir):
    t = _read(os.path.join(sdir, "velocity.toml"))
    if t is None:
        return None
    get = lambda k: (re.search(rf"(?m)^{re.escape(k)}\s*=\s*\"?([^\"\n]*)\"?", t) or [None, None])[1]
    secret = None
    sf = get("forwarding-secret-file")
    if sf:
        secret = (_read(os.path.join(sdir, sf)) or "").strip() or None
    secret = secret or get("forwarding-secret")
    servers = {}
    m = re.search(r"(?ms)^\[servers\]\s*\n(.*?)(?=^\[)", t + "\n[end]")
    for line in (m.group(1) if m else "").splitlines():
        mm = re.match(r"\s*([\w.-]+)\s*=\s*\"([^\"]+)\"", line)
        if mm and mm.group(1) != "try":
            servers[mm.group(1)] = mm.group(2)
    return {"online_mode": (get("online-mode") or "true").lower() == "true",
            "mode": (get("player-info-forwarding-mode") or "").lower(), "secret": secret, "servers": servers}


def backend_info(sdir):
    props = {}
    for line in (_read(os.path.join(sdir, "server.properties")) or "").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            props[k.strip()] = v.strip()
    pg = dict(rehearse._yaml_pairs(_read(os.path.join(sdir, "config", "paper-global.yml")) or ""))
    sp = dict(rehearse._yaml_pairs(_read(os.path.join(sdir, "spigot.yml")) or ""))
    truthy = lambda v: str(v).lower() == "true"
    return {"online_mode": truthy(props.get("online-mode", "true")), "port": props.get("server-port"),
            "velocity": truthy(pg.get(("proxies", "velocity", "enabled"))),
            "velocity_online_mode": truthy(pg.get(("proxies", "velocity", "online-mode"))),
            "velocity_secret": pg.get(("proxies", "velocity", "secret")) or None,
            "bungeecord": truthy(sp.get(("settings", "bungeecord")))}


def forwarding():
    """[{id, name, role: proxy|backend, checks: [{level: bad|warn|ok|info, text}]}]"""
    servers = planner.list_servers()
    overviews = []
    for s in servers:
        try:
            overviews.append((s, planner.overview(s)))
        except Exception as e:
            overviews.append((s, {"error": str(e)}))
    proxy = next(((s, o) for s, o in overviews if o.get("kind") == "velocity"), None)
    pinfo = velocity_info(planner.server_dir(proxy[0])) if proxy else None
    out = []
    if proxy:
        checks = []
        if not pinfo:
            checks.append({"level": "warn", "text": "couldn't read velocity.toml"})
        else:
            checks.append({"level": "ok" if pinfo["mode"] == "modern" else "warn",
                           "text": f"player-info-forwarding-mode = {pinfo['mode'] or '(not set)'}"
                                   + ("" if pinfo["mode"] == "modern" else ": modern is the one that can't be faked")})
            if pinfo["mode"] == "modern":
                n = len(pinfo["secret"] or "")
                checks.append({"level": "ok" if n >= 16 else "warn",
                               "text": "forwarding secret set" + (f", but only {n} characters (16 or more is safer)" if n < 16 else f" ({n} characters)")})
            checks.append({"level": "ok" if pinfo["online_mode"] else "bad",
                           "text": "online-mode = true" if pinfo["online_mode"] else "online-mode = false: the proxy doesn't check accounts with Mojang"})
        out.append({"id": proxy[0]["server_id"], "name": proxy[0].get("server_name"), "role": "proxy", "checks": checks})
    listed = set()
    if pinfo:
        listed = {v.split(":")[-1] for v in pinfo["servers"].values()}
    for s, o in overviews:
        if o.get("kind") in sources.PROXIES or o.get("error"):
            continue
        b = backend_info(planner.server_dir(s))
        checks = []
        guarded = b["velocity"] or b["bungeecord"]
        if b["online_mode"] and not guarded:
            checks.append({"level": "ok", "text": "online-mode = true (checks accounts itself, no proxy forwarding)"})
        elif not b["online_mode"] and not guarded:
            checks.append({"level": "bad", "text": "offline mode without proxy forwarding: anyone who reaches its port "
                                                   f"({b['port']}) directly can join under any name"})
        if b["velocity"]:
            if not pinfo:
                checks.append({"level": "warn", "text": "Velocity forwarding is on, but Craftsmith found no Velocity proxy"})
            else:
                if pinfo["mode"] != "modern":
                    checks.append({"level": "bad", "text": "Velocity forwarding is on, but the proxy doesn't use modern forwarding"})
                elif b["velocity_secret"] and b["velocity_secret"] == pinfo["secret"]:
                    checks.append({"level": "ok", "text": "modern forwarding with the proxy's secret: direct joins are refused"})
                else:
                    checks.append({"level": "bad", "text": "the Velocity secret doesn't match the proxy's: players can't join through the proxy"})
                if b["velocity_online_mode"] != pinfo["online_mode"]:
                    checks.append({"level": "warn", "text": f"proxies.velocity.online-mode is {str(b['velocity_online_mode']).lower()} but the proxy's "
                                                            f"online-mode is {str(pinfo['online_mode']).lower()}; Paper says they should match "
                                                            "(plugins that ask about online mode get the wrong answer)"})
            if b["online_mode"]:
                checks.append({"level": "bad", "text": "online-mode = true behind a proxy: players can't log in (set it false and keep forwarding on)"})
        if b["bungeecord"] and pinfo and pinfo["mode"] == "modern":
            checks.append({"level": "warn", "text": "spigot.yml bungeecord: true (legacy forwarding) alongside Velocity's modern forwarding"})
        if pinfo and b["port"] and b["port"] not in listed:
            checks.append({"level": "info", "text": f"not in the proxy's server list (port {b['port']})"})
        out.append({"id": s["server_id"], "name": s.get("server_name"), "role": "backend", "checks": checks})
    return out


# ---------------------------------------------------------------- Bedrock

BEDROCK_LINKS = "https://net-secondary.web.minecraft-services.net/api/v1.0/download/links"


def _vt(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


def bedrock():
    """Bedrock Dedicated Servers in Crafty, with the version running and Mojang's newest (read-only)."""
    out = []
    try:
        crafty_servers = [s for s in crafty.servers() if str(s.get("type", "")).startswith("minecraft-bedrock")]
    except crafty.CraftyError as e:
        return [{"error": str(e)}]
    if not crafty_servers:
        return out
    latest = None
    try:
        links = (net.get_json(BEDROCK_LINKS, 3600) or {}).get("result", {}).get("links", [])
        url = next((l["downloadUrl"] for l in links if l.get("downloadType") == "serverBedrockLinux"), "")
        m = re.search(r"bedrock-server-([\d.]+)\.zip", url)
        latest = m.group(1) if m else None
    except Exception:
        pass
    for s in crafty_servers:
        st = {}
        try:
            st = crafty.stats(s["server_id"])
        except crafty.CraftyError:
            pass
        cur = str(st.get("version") or "") or None
        if cur and not re.match(r"^\d", cur):
            cur = None
        behind = None
        if cur and latest:
            lt, ct = _vt(latest), _vt(cur)
            behind = lt[:len(ct)] > ct if len(ct) < len(lt) else lt > ct
        out.append({"id": s["server_id"], "name": s.get("server_name"), "running": bool(st.get("running")),
                    "version": cur, "latest": latest, "behind": behind})
    return out


# ---------------------------------------------------------------- settings that differ between servers

def _mask(path, v):
    return "•••" if v and any(SECRET_KEY.search(k) for k in path) else v


def compare(folder, servers):
    """Settings files in plugins/<folder>/ on each server, key by key: the keys whose values differ.
    Secrets are masked (still marked when they differ). servers: [(id, name, dir)]."""
    if not re.fullmatch(r"[\w .+-]{1,80}", folder or ""):
        raise ValueError("bad plugin folder name")
    files = set()
    for _, _, d in servers:
        p = os.path.join(d, "plugins", folder)
        if os.path.isdir(p):
            files |= {f for f in os.listdir(p) if f.lower().endswith((".yml", ".yaml"))}
    diffs = []
    for fn in sorted(files):
        maps = {}
        for sid, _, d in servers:
            t = _read(os.path.join(d, "plugins", folder, fn))
            maps[sid] = None if t is None else {p: v for p, v in rehearse._yaml_pairs(t) if v != ""}
        present = [m for m in maps.values() if m is not None]
        keys = sorted(set().union(*[set(m) for m in present])) if present else []
        for k in keys:
            vals = {sid: (m.get(k) if m is not None else None) for sid, m in maps.items()}
            if len({v for v in vals.values()}) > 1:
                diffs.append({"file": fn, "key": ".".join(k), "values": {sid: _mask(k, v) for sid, v in vals.items()},
                              "secret": any(SECRET_KEY.search(x) for x in k)})
    return {"folder": folder, "files": sorted(files), "servers": [{"id": i, "name": n} for i, n, _ in servers], "diffs": diffs}
