"""Download cache: a plugin or server jar fetched for one server is reused for the others (and for
later jobs) for a while instead of being downloaded again.

Files the source gives a checksum for are kept under that checksum and checked again before every
reuse, so a cached copy can never be the wrong file. Files without one (SpigotMC, luckperms.net) are
kept under their URL plus version: those URLs always serve the newest release, so a new release
gets a new entry instead of the old jar being reused under the new version's name.

Only jobs use this. Checking for updates never reads it."""
import hashlib, os, shutil, time

import config, net, settings

ALGOS = ("sha512", "sha256", "sha1")


def folder():
    return os.path.join(config.DATA_DIR, "cache", "downloads")


def ttl():
    return int(settings.get()["download_cache_hours"]) * 3600


def key(url, hashes=None, version=None):
    for a in ALGOS:
        h = (hashes or {}).get(a)
        if h:
            return f"{a}-{h.lower()}"
    return "url-" + hashlib.sha256(f"{url}|{version or ''}".encode()).hexdigest()


def prune():
    """Delete entries older than the cache's lifetime (everything when the cache is off)."""
    d, t, now, n = folder(), ttl(), time.time(), 0
    if not os.path.isdir(d):
        return 0
    for f in os.listdir(d):
        p = os.path.join(d, f)
        try:
            if t <= 0 or f.endswith(".part") or now - os.path.getmtime(p) > t:
                os.remove(p)
                n += 1
        except OSError:
            pass
    return n


def _matches(path, hashes):
    want = {a: v.lower() for a, v in (hashes or {}).items() if v and a in ALGOS}
    if not want:
        return True
    got = net.file_hashes(path)
    return all(got[a] == v for a, v in want.items())


def fetch(url, dest, hashes=None, version=None):
    """Put the file at dest, from the cache when it holds a copy from the last download_cache_hours.
    Returns True when the copy came from the cache."""
    prune()  # also empties the cache once it's switched off
    if ttl() <= 0:
        net.download(url, dest, hashes)
        return False
    os.makedirs(folder(), exist_ok=True)
    p = os.path.join(folder(), key(url, hashes, version))
    if os.path.isfile(p):
        if _matches(p, hashes):
            shutil.copyfile(p, dest)
            return True
        os.remove(p)  # damaged or not what the source now says: fetch it again
    net.download(url, p, hashes)  # writes p.part and renames it only once the checksum matches
    shutil.copyfile(p, dest)
    return False


def size():
    d = folder()
    if not os.path.isdir(d):
        return 0, 0
    files = [os.path.join(d, f) for f in os.listdir(d)]
    return sum(os.path.getsize(f) for f in files if os.path.isfile(f)), len(files)
