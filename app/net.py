"""Small HTTP helpers on urllib (no third-party packages)."""
import hashlib, json, os, ssl, time, urllib.error, urllib.parse, urllib.request

import config

UA = f"Craftsmith/{config.VERSION} (+https://github.com/Adarack/Craftsmith)"
_cache = {}  # url -> (expires, data, fetched)
_fresh_since = 0.0  # cached answers older than this aren't used (see fresh())


class HttpError(Exception):
    def __init__(self, url, code, body=""):
        super().__init__(f"HTTP {code} for {url}: {body[:300]}")
        self.code = code


def request(url, method="GET", body=None, headers=None, timeout=30, context=None):
    h = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        h.update(headers)
    data = None
    if isinstance(body, (bytes, str)):  # raw text (e.g. a console command)
        data = body.encode() if isinstance(body, str) else body
        h["Content-Type"] = "text/plain; charset=utf-8"
    elif body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=context) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        raise HttpError(url, e.code, e.read().decode("utf-8", "replace")) from None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")


def get_json(url, ttl=0, headers=None):
    """GET with an optional in-memory cache (ttl seconds)."""
    now = time.time()
    hit = _cache.get(url)
    if ttl and hit and hit[0] > now and hit[2] >= _fresh_since:
        return hit[1]
    data = request(url, headers=headers)
    if ttl:
        _cache[url] = (now + ttl, data, now)
    return data


def fresh():
    """From now on, ignore everything cached so far (a check for updates asks the sources again).
    Answers fetched after this are cached as usual."""
    global _fresh_since
    _fresh_since = time.time()


def post_json(url, body, headers=None):
    return request(url, "POST", body, headers)


def clear_cache():
    _cache.clear()


def qs(**kw):
    return urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, list) else v) for k, v in kw.items()})


def download(url, dest, hashes=None, headers=None, timeout=300):
    """Download to dest; verify any of hashes {'sha1'|'sha256'|'sha512': hex}. Returns the file's hashes."""
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    algos = {"sha1": hashlib.sha1(), "sha256": hashlib.sha256(), "sha512": hashlib.sha512()}
    tmp = dest + ".part"
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, open(tmp, "wb") as f:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
                for a in algos.values():
                    a.update(chunk)
    except urllib.error.HTTPError as e:
        raise HttpError(url, e.code) from None
    got = {k: v.hexdigest() for k, v in algos.items()}
    for k, v in (hashes or {}).items():
        if k in got and v and got[k].lower() != v.lower():
            os.remove(tmp)
            raise ValueError(f"{k} mismatch for {url}: expected {v}, got {got[k]}")
    os.replace(tmp, dest)
    return got


def file_hashes(path):
    algos = {"sha1": hashlib.sha1(), "sha256": hashlib.sha256(), "sha512": hashlib.sha512()}
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 16)
            if not chunk:
                break
            for a in algos.values():
                a.update(chunk)
    return {k: v.hexdigest() for k, v in algos.items()}


def insecure_context():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx
