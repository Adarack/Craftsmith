"""Settings, all from environment variables."""
import os


def _bool(name, default=False):
    v = os.environ.get(name)
    if v is None or v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


VERSION = os.environ.get("APP_VERSION", "dev")
PORT = _int("PORT", 8585)
DATA_DIR = os.environ.get("DATA_DIR", "/data")

# Which panel runs the servers: "crafty" (Crafty Controller 4) or "amp" (CubeCoders AMP). Defaults to
# amp when AMP_URL is set.
# AMP: Craftsmith logs in to AMP's main panel (ADS) with a user whose role can start/stop instances, use
# the console and take/restore backups. Mount AMP's instances folder (…/.ampdata/instances) at
# AMP_INSTANCES and run Craftsmith as AMP's user, so swapped jars keep their owner.
AMP_URL = (os.environ.get("AMP_URL") or "").rstrip("/")
AMP_USERNAME = os.environ.get("AMP_USERNAME", "")
AMP_PASSWORD = os.environ.get("AMP_PASSWORD", "")
AMP_VERIFY_TLS = _bool("AMP_VERIFY_TLS", True)
AMP_INSTANCES = (os.environ.get("AMP_INSTANCES") or "/amp/instances").rstrip("/")
PANEL = (os.environ.get("PANEL") or ("amp" if AMP_URL else "crafty")).strip().lower()
PANEL_NAME = "AMP" if PANEL == "amp" else "Crafty"

# Crafty Controller API. Use an API key of a NON-superuser Crafty account: Crafty's
# "superMFA" setting blocks superuser credentials that didn't log in with MFA.
CRAFTY_URL = (os.environ.get("CRAFTY_URL") or "").rstrip("/")
CRAFTY_TOKEN = os.environ.get("CRAFTY_TOKEN", "")
CRAFTY_VERIFY_TLS = _bool("CRAFTY_VERIFY_TLS", False)  # Crafty ships a self-signed cert

# Crafty reports server paths as it sees them inside its own container (e.g.
# /crafty/servers/<uuid>). Mount the same host folder at the same path here, or set
# SERVERS_PATH_MAP="<crafty path>=<path in this container>".
SERVERS_PATH_MAP = os.environ.get("SERVERS_PATH_MAP", "")

# Name of the Crafty backup config to run before changes (default: the one marked
# default in Crafty, else the first).
CRAFTY_BACKUP_NAME = os.environ.get("CRAFTY_BACKUP_NAME", "")
BACKUP_TIMEOUT = _int("BACKUP_TIMEOUT", 3600)
STOP_TIMEOUT = _int("STOP_TIMEOUT", 300)
START_TIMEOUT = _int("START_TIMEOUT", 600)

CHECK_INTERVAL_HOURS = _int("CHECK_INTERVAL_HOURS", 12)
ALLOW_PRERELEASE = _bool("ALLOW_PRERELEASE", False)  # beta/alpha plugin builds, MC pre/rc
KEEP_ROLLBACKS = _int("KEEP_ROLLBACKS", 5)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN", "")  # optional, raises the GitHub API rate limit
# The reverse proxy's address(es), comma-separated: only requests from there are trusted to say who
# the user is (X-authentik-username from forward-auth). Anyone else is recorded by IP.
TRUSTED_PROXIES = {x.strip() for x in (os.environ.get("TRUSTED_PROXIES") or "").split(",") if x.strip()}
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")  # optional update summary


def map_path(p):
    """Translate a path as Crafty reports it into this container's view."""
    if SERVERS_PATH_MAP and "=" in SERVERS_PATH_MAP:
        src, dst = SERVERS_PATH_MAP.split("=", 1)
        src, dst = src.rstrip("/"), dst.rstrip("/")
        if p == src or p.startswith(src + "/"):
            return dst + p[len(src):]
    return p
