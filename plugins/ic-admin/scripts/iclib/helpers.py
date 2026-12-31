"""Helper files: fetch from the partner site into a local cache, verified against manifest.json.

- The helper access code (one line, "<id>:<secret>", sent to the partner) lives in the OS keychain and is sent ONLY to
  HELPERS_BASE. Redirects are never followed, so the token can't be forwarded anywhere else.
- Every file is checked against the manifest's sha256 before the new set replaces the cached one.
- If the helper set needs a newer skill, the cached set is kept and the SE is told to update.
"""
import hashlib, json, os, pathlib, shutil, urllib.parse
import requests
from . import auth, prompt, workspace as ws, vault

HELPERS_BASE = "https://partner.intelligence.cloud/llm-skill-helpers/"
_HOST = urllib.parse.urlsplit(HELPERS_BASE).hostname
KEY_ACCOUNT = "helpers-token"
CHANNELS = ("v1", "beta")
MIN_SET = "3.0.0"  # the oldest helper set this version can read
MARKETPLACE = "intelligence-cloud"
PLUGIN_ID = "ic-admin@" + MARKETPLACE
UPDATE_BY_HAND = (f"To update: type /plugin, open Marketplaces, choose {MARKETPLACE}, then Update marketplace. "
                  "Then type /reload-plugins.")
PLUGIN_JSON = pathlib.Path(__file__).resolve().parents[2] / ".claude-plugin/plugin.json"


class HelpersError(Exception):
    pass


def skill_version():
    try:
        return json.loads(PLUGIN_JSON.read_text())["version"]
    except (OSError, ValueError, KeyError):
        return "0.0.0"


def _ver(v):
    try:
        return tuple(int(x) for x in str(v).split("-")[0].split("."))
    except ValueError:
        return (0,)


# ------------------------------------------------------------------ token
def has_token():
    try:
        return bool(vault.get(auth.SERVICE, KEY_ACCOUNT))
    except vault.VaultError:
        return False


def _token():
    raw = vault.get(auth.SERVICE, KEY_ACCOUNT)
    if not raw:
        raise HelpersError("No helper access. Email support@tresic.cloud for your helper access code; then run: ic helpers token")
    t = json.loads(raw)
    return t["id"], t["secret"]


def set_token():
    """Asks for the helper access code, checks it against the helper site, and keeps it in the keychain."""
    code = prompt.ask("Helper access", "Paste your helper access code (from support@tresic.cloud).\n\nIt unlocks the setup "
                      "patterns, alert sets and pricing the skill uses. You do this once on each computer.",
                      "Helper access code (hidden): ", "ic helpers token")
    cid, _, sec = (x.strip() for x in code.partition(":"))
    if not cid or not sec or any(c.isspace() for c in cid + sec):
        raise HelpersError("That isn't a whole helper access code. Copy the full line you were sent.")
    ws.secret(sec)
    old = vault.get(auth.SERVICE, KEY_ACCOUNT)
    vault.put(auth.SERVICE, KEY_ACCOUNT, json.dumps({"id": cid, "secret": sec}))
    try:
        _get(f"{channel()}/manifest.json")
    except HelpersError as e:
        vault.put(auth.SERVICE, KEY_ACCOUNT, old) if old else clear_token()
        raise HelpersError(f"The code was not saved: {e}") from None
    prompt.clear_clipboard(code)


def clear_token():
    vault.remove(auth.SERVICE, KEY_ACCOUNT)


# ------------------------------------------------------------------ fetch
def _get(rel):
    rel = rel.lstrip("/")
    if ".." in rel.split("/") or "\\" in rel or "%" in rel:
        raise HelpersError(f"Refused helper path: {rel}")
    url = urllib.parse.urljoin(HELPERS_BASE, rel)
    if urllib.parse.urlsplit(url).hostname != _HOST or not url.startswith(HELPERS_BASE):
        raise HelpersError(f"Refused helper URL outside the helper site: {rel}")
    cid, sec = _token()
    try:
        r = requests.get(url, headers={"CF-Access-Client-Id": cid, "CF-Access-Client-Secret": sec, "User-Agent": auth.UA},
                         allow_redirects=False, timeout=30)
    except requests.RequestException:
        raise HelpersError("Can't reach the helper site.")
    if r.status_code in (301, 302, 303, 307, 308, 401, 403):
        raise HelpersError("Helper access was refused. Email support@tresic.cloud for a new code, then run: ic helpers token")
    if r.status_code != 200:
        raise HelpersError(f"Helper site returned {r.status_code} for {rel}.")
    return r.content


# ------------------------------------------------------------------ cache
def settings_path():
    return ws.ROOT / "settings.json"


def channel():
    return (ws.read_json(settings_path(), {}) or {}).get("helpers_channel", "beta")  # the only one published so far


def set_channel(ch):
    s = ws.read_json(settings_path(), {}) or {}
    s["helpers_channel"] = ch
    ws.ROOT.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(json.dumps(s, indent=1))


def cache_dir(ch=None):
    return ws.ROOT / ".helpers" / (ch or channel())


def cached_manifest(ch=None):
    return ws.read_json(cache_dir(ch) / "manifest.json")


def usable(ch=None):
    """False when the cached set is older than this version can read (kept from before an update)."""
    m = cached_manifest(ch)
    return bool(m) and _ver(m.get("version")) >= _ver(MIN_SET)


def sync(ch=None):
    """Returns a dict summary. Raises HelpersError; on any failure the cached set is left as it was."""
    ch = ch or channel()
    cur = cached_manifest(ch)
    try:
        man = json.loads(_get(f"{ch}/manifest.json"))
    except (HelpersError, ValueError) as e:
        if cur and usable(ch):
            return {"status": "offline", "channel": ch, "version": cur.get("version"), "reason": str(e)}
        raise HelpersError(str(e) if isinstance(e, HelpersError) else "Helper manifest is not valid JSON.")
    if _ver(man.get("version")) < _ver(MIN_SET):
        raise HelpersError(f"The helper site has set {man.get('version')}; this version of the skill needs {MIN_SET} or later. "
                           "Nothing was changed. Try again later, or email support@tresic.cloud.")
    need = man.get("min_skill_version", "0")
    if _ver(skill_version()) < _ver(need):
        return {"status": "skill_too_old", "channel": ch, "need": need, "have": skill_version(),
                "version": (cur or {}).get("version")}
    files = man.get("files") or {}
    dest = cache_dir(ch)
    stage = dest.with_name(dest.name + ".new")
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    changed = []
    try:
        for rel, meta in sorted(files.items()):
            old = dest / rel
            if old.is_file() and hashlib.sha256(old.read_bytes()).hexdigest() == meta["sha256"]:
                data = old.read_bytes()
            else:
                data = _get(f"{ch}/{rel}")
                if hashlib.sha256(data).hexdigest() != meta["sha256"]:
                    raise HelpersError(f"{rel} didn't match the manifest. Nothing was changed; try again later.")
                changed.append(rel)
            p = (stage / rel).resolve()
            if rel.startswith(("/", "\\")) or stage.resolve() not in p.parents:
                raise HelpersError(f"Refused helper path: {rel}")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        (stage / "manifest.json").write_text(json.dumps(man, indent=1))
    except Exception:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    removed = sorted(set((cur or {}).get("files", {})) - set(files))
    old_dir = dest.with_name(dest.name + ".old")
    shutil.rmtree(old_dir, ignore_errors=True)
    if dest.exists():
        os.replace(dest, old_dir)
    os.replace(stage, dest)
    shutil.rmtree(old_dir, ignore_errors=True)
    return {"status": "updated" if (changed or removed or not cur) else "current", "channel": ch,
            "version": man.get("version"), "files": len(files), "changed": changed, "removed": removed,
            "path": str(dest)}


# ------------------------------------------------------------------ updates of the skill itself
def _remember(**kv):
    s = ws.read_json(settings_path(), {}) or {}
    s.update(kv)
    ws.ROOT.mkdir(parents=True, exist_ok=True)
    settings_path().write_text(json.dumps(s, indent=1))


def _changes(releases, after, upto):
    """The published lines of every release newer than `after`, up to and including `upto`."""
    out = []
    for r in releases if isinstance(releases, list) else []:
        if isinstance(r, dict) and _ver(after) < _ver(r.get("version")) <= _ver(upto):
            out += [f"  - {x}" for x in r.get("changes") or [] if isinstance(x, str)]
    return out


def news():
    """What to tell the person at the start of a session: a newer version of the skill, or what the version they just
    got can do. Read from the cached manifest, which sync() refreshed."""
    m = cached_manifest() or {}
    have, latest = skill_version(), str(m.get("latest_skill_version") or "0")
    seen = (ws.read_json(settings_path(), {}) or {}).get("seen_version")
    out = []
    if seen and _ver(seen) < _ver(have):
        new = _changes(m.get("releases"), seen, have)
        out += [f"Updated to {have}." + (" New:" if new else "")] + new
    if seen != have:
        _remember(seen_version=have)
    if _ver(have) < _ver(latest):
        out += [f"Version {latest} is available (this is {have}). To get it: ic update"] + _changes(m.get("releases"), have, latest)
    return out


def require_current():
    """Before a live change: refuse when the platform has moved past what this version can safely write. The minimum
    comes from the helper site; when it can't be reached, the change goes ahead on the last known one."""
    ch = channel()
    try:
        need = json.loads(_get(f"{ch}/manifest.json")).get("min_write_version")
        _remember(min_write_version=need)
    except Exception:  # noqa: BLE001  offline, no helper access, no keychain: use what was last known
        need = (ws.read_json(settings_path(), {}) or {}).get("min_write_version")
    if need and _ver(skill_version()) < _ver(need):
        raise HelpersError(f"Refused, nothing was written: the platform has changed, and changes now need version {need} "
                           f"of the skill (this is {skill_version()}). Run: ic update")
