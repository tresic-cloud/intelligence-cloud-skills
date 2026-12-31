"""Signing in with Intelligence Cloud API keys, and where the keys are kept.

- Each person uses a key they made themselves, on the API Keys page of the web app. It acts as that person, so the
  audit log names them, and it can be revoked without affecting anyone else.
- A key is typed or pasted at a masked prompt (prompt.py), checked for shape and checksum, confirmed with GET /me, and
  only then kept, in the OS keychain. It is never read from the command line, printed or written to a file.
- IC_API_KEY in the environment (from a secrets manager) is used before a kept admin key.
- A key is sent as a Bearer header, only to BASE. There is no sign-in call and nothing to renew.
- Two kinds of connection: the reseller admin ("admin"), and one data connection per customer company ("data:<slug>"),
  a frontline user's key.
"""
import datetime as dt, json, os, pathlib, re, sys, time, urllib.parse, zlib
import requests
from . import vault, workspace as ws

BASE = os.environ.get("IC_API_BASE", "https://app.intelligence.cloud/api/v1")
_u = urllib.parse.urlsplit(BASE)
if _u.scheme != "https" or not (_u.hostname or "").endswith(".intelligence.cloud"):
    sys.exit("IC_API_BASE must be an https address on intelligence.cloud.")  # a key is only ever sent there
KEYS_PAGE = f"https://{_u.hostname}/api-keys"
SERVICE = "ic-admin"
try:
    _v = json.loads((pathlib.Path(__file__).resolve().parents[2] / ".claude-plugin/plugin.json").read_text())["version"]
except Exception:
    _v = "0"
UA = "ic-admin/" + _v

KEY_ENV = "IC_API_KEY"
MAX_DAYS = 90    # a full-access key lasts at most this long
WARN_DAYS = 14   # start reminding this long before that
_B62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_KEY_RX = re.compile(r"icl_(live|stg|dev)_([0-9A-Za-z]{12})_([0-9A-Za-z]{43})_([0-9A-Za-z]{6})")
KEY_REFUSED = (f"The API key was refused: it has expired or been revoked. Create a new one at {KEYS_PAGE} and run: "
               "ic connect")
KEY_NOT_ALLOWED = "Not available with an API key; do it in the Admin UI."


class AuthError(Exception):
    pass


# ------------------------------------------------------------------ the key's format
def _checksum(body):
    n, out = zlib.crc32(body.encode()) & 0xFFFFFFFF, ""
    while n:
        n, r = divmod(n, 62)
        out = _B62[r] + out
    return out.rjust(6, "0")


def key_ok(text):
    """True when text is a whole Intelligence Cloud API key with a correct checksum. Nothing is trimmed."""
    if not isinstance(text, str):
        return False
    m = _KEY_RX.fullmatch(text)
    return bool(m) and _checksum(text.rsplit("_", 1)[0]) == m.group(4)


def check_key(text, where="That"):
    if not key_ok(text):
        raise AuthError(f"{where} isn't a whole Intelligence Cloud API key (they start with icl_). Copy it again with "
                        "the Copy button; if the page is closed, create a new key.")
    ws.secret(text)
    return text


# ------------------------------------------------------------------ connections: what is stored, without the key
def account(company=None):
    return f"data:{ws.slug(company)}" if company else "admin"


def _profiles_path():
    return ws.session_dir() / "profiles.json"


def profiles():
    return ws.read_json(_profiles_path(), {})


def _save_profile(acct, prof):
    p = profiles()
    if prof is None:
        p.pop(acct, None)
    else:
        p[acct] = prof
    path = _profiles_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(p, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# ------------------------------------------------------------------ the key itself
def _entry(acct):
    return acct + ":api-key"


def env_key():
    v = os.environ.get(KEY_ENV)
    return check_key(v, KEY_ENV) if v else None


def _stored(acct):
    if (profiles().get(acct) or {}).get("auth") != "api_key":
        return None
    try:
        v = vault.get(SERVICE, _entry(acct))
    except vault.VaultError:
        raise AuthError(vault.NONE) from None
    return check_key(v, "The key in the keychain") if v else None


def key(acct="admin"):
    """The key of a connection. Raises AuthError when there is none."""
    k = (env_key() if acct == "admin" else None) or _stored(acct)
    if not k:
        raise AuthError("Not connected. Run: " + connect_cmd(acct))
    return k


def whose(k):
    """GET /me with a key that isn't stored yet: the user it belongs to."""
    try:
        r = requests.get(BASE + "/me", headers={"User-Agent": UA, "Accept": "application/json",
                                                "Authorization": "Bearer " + k}, timeout=30,
                         allow_redirects=False)
    except requests.RequestException:
        raise AuthError("Can't reach Intelligence Cloud. Check the network and try again.") from None
    if r.status_code == 401:
        raise AuthError(KEY_REFUSED)
    try:
        u = r.json() if r.status_code == 200 else None
    except ValueError:
        u = None
    u = u.get("data", u) if isinstance(u, dict) else None
    if not isinstance(u, dict) or not u.get("role"):
        raise AuthError(f"The key couldn't be checked ({r.status_code}). Nothing was stored; try again.")
    return u


def store(acct, k, user, company=None, company_id=None):
    """Keeps a checked key in the keychain and its non-secret facts in the profile."""
    try:
        vault.put(SERVICE, _entry(acct), k)
    except vault.VaultError:
        raise AuthError(vault.NONE + " The key was not stored.") from None
    prof = {"auth": "api_key", "email": user.get("email"), "role": user.get("role"), "user_id": user.get("id"),
            "display_name": user.get("display_name"), "reseller_id": user.get("reseller_id"), "company": company,
            "company_id": company_id, "connected_on": time.strftime("%Y-%m-%d")}
    _save_profile(acct, prof)
    return prof


def forget(acct):
    """Deletes the key. If the keychain doesn't, says so and keeps the profile, so it can be tried again."""
    try:
        for entry in (_entry(acct), acct):  # the second: a session kept by versions before 0.5.0
            vault.remove(SERVICE, entry)
    except vault.VaultError:
        raise AuthError("The key could NOT be deleted from this computer's keychain (is it locked?). Unlock it and run the "
                        f"command again, and revoke the key at {KEYS_PAGE}.") from None
    _save_profile(acct, None)


# ------------------------------------------------------------------ wording
def connect_cmd(acct):
    p = profiles().get(acct) or {}
    return f'ic connect --company "{p["company"]}"' if p.get("company") else "ic connect"


def renewal(prof, today=None):
    """(latest day the key can last to, days left). The API doesn't say when a key expires, so this is the longest a
    full-access key connected that day could last: the real date is on the API Keys page and may be earlier."""
    try:
        d = dt.date.fromisoformat((prof or {}).get("connected_on") or "") + dt.timedelta(days=MAX_DAYS)
    except ValueError:
        return None
    return d, (d - (today or dt.date.today())).days
