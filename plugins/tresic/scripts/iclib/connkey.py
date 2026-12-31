"""Phone-system connection keys: typed at a masked prompt, stored in the OS keychain, usable for 30 minutes, used once.

The key is the customer's phone-system API key. ic takes it only from the keyboard, at a masked prompt (prompt.py): never as an
argument, from the environment or from a pipe. It is never written to a file and never printed, not even in part.
It is read from the keychain only to send the request that creates the connection (or updates its key), and deleted
from it as soon as that request succeeds or the key is refused. While this process holds it, the output scrub removes it wherever it
would appear.

Each key has two keychain entries under its own service name: the key, and the time it was stored. The time is what
ic checks before applying a plan, so the key itself is read once. A key is usable for 30 minutes. ic can only delete
an entry when it runs: every ic command first deletes the keys older than that (a local index lists which accounts
hold one, with the time stored, never the key). If ic is never run again, an expired key stays in the keychain until
it is deleted there; `ic connector key ... --forget` deletes it at once.
"""
import hashlib, json, os, shlex, time
from . import prompt, vault, workspace as ws

SERVICE = "ic-admin-connection-key"
TTL = 30 * 60
MARKER = "[connection key]"  # what every request body ic records or shows carries in place of the key
KEYRING = None               # the keyring module, unless replaced (the offline checks pass an in-memory one)
clock = time.time


class ConnKeyError(Exception):
    pass


def _kr():
    if KEYRING is not None:
        return KEYRING
    return vault.backend()


def _norm(x):
    return " ".join(str(x or "").split()).lower()


def account(company, team, name):
    """The keychain account of one connection: readable, and unique for company + location + connection name."""
    parts = [_norm(company), _norm(team), _norm(name)]
    h = hashlib.sha256("\n".join(parts).encode()).hexdigest()[:12]
    return ":".join(ws.slug(p) for p in parts) + ":" + h


def command(company, team, name):
    return "ic connector key " + " ".join(shlex.quote(x) for x in (company, "--team", team, "--name", name))


def update_command(company, team, name):
    """The change that gives an existing connection the key typed with command()."""
    return ("ic change " + shlex.quote(company) + " update-connection-key "
            + " ".join(shlex.quote(x) for x in ("--team", team, "--name", name)))


def _when(acct):
    return acct + ":stored-at"


# ------------------------------------------------------------------ the local index: account -> time stored
def _index_path():
    return ws.session_dir() / "connection-keys.json"


def _index():
    x = ws.read_json(_index_path(), {})
    return {k: v for k, v in x.items() if isinstance(k, str) and isinstance(v, (int, float))} if isinstance(x, dict) else {}


def _index_set(acct, t):
    x = _index()
    if t is None:
        if acct not in x:
            return
        x.pop(acct)
    else:
        x[acct] = t
    path = _index_path()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(x, indent=1))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _expired(t, now):
    return now - t > TTL or t - now > 60


def sweep():
    """Deletes every stored key past its 30 minutes (run at the start of every ic command). Never fails a command."""
    try:
        x = _index()
        now = clock()
        for acct, t in x.items():
            if _expired(t, now):
                _delete(acct)
    except Exception:  # noqa: BLE001
        pass


def _delete(acct):
    """True when both entries are gone. Otherwise the index keeps the account, so the next command tries again."""
    for a in (acct, _when(acct)):
        try:
            _kr().delete_password(SERVICE, a)
        except Exception:  # noqa: BLE001  not there, or couldn't be deleted: look
            try:
                if _kr().get_password(SERVICE, a) is not None:
                    return False
            except Exception:  # noqa: BLE001
                return False
    try:
        _index_set(acct, None)
    except OSError:
        pass
    return True


def forget(company, team, name):
    """Deletes the key; False when the keychain didn't (ic tries again at the next command)."""
    return _delete(account(company, team, name))


def stored_at(company, team, name):
    """When the key was stored, or None. An expired entry (or one from the future) is deleted on sight."""
    acct = account(company, team, name)
    try:
        t = _kr().get_password(SERVICE, _when(acct))
    except Exception:  # noqa: BLE001
        raise ConnKeyError("The OS keychain isn't available to ic.") from None
    if t is None:
        return None
    try:
        t = float(t)
    except ValueError:
        t = None
    now = clock()
    if t is None or _expired(t, now):
        _delete(acct)
        return None
    return t


def ready(company, team, name):
    """True when an unexpired key is stored. Reads the stored time only, never the key."""
    try:
        return stored_at(company, team, name) is not None
    except ConnKeyError:
        return False


def store(company, team, name, key):
    key = (key or "").strip()
    if len(key) < 8 or any(c.isspace() for c in key):
        raise ConnKeyError("That doesn't look like an API key (at least 8 characters, no spaces). Nothing was stored.")
    ws.secret(key)
    acct = account(company, team, name)
    t = clock()
    try:
        _index_set(acct, t)  # listed first, so a key the keychain holds is always one the sweep knows about
        _kr().set_password(SERVICE, acct, key)
        _kr().set_password(SERVICE, _when(acct), repr(t))
    except Exception:  # noqa: BLE001
        _delete(acct)
        raise ConnKeyError("The OS keychain isn't available to ic; the key was not stored.") from None


def take(company, team, name):
    """The stored key, for the one request that creates the connection or updates its key. Raises ConnKeyError when
    it is missing or expired. The caller deletes it (forget) once that request succeeds."""
    acct = account(company, team, name)
    if stored_at(company, team, name) is None:
        raise ConnKeyError(f"The connection's key isn't in the keychain (a key is usable for {TTL // 60} minutes). "
                           f"Run: {command(company, team, name)}")
    try:
        key = _kr().get_password(SERVICE, acct)
    except Exception:  # noqa: BLE001
        raise ConnKeyError("The OS keychain isn't available to ic.") from None
    if not key:
        _delete(acct)
        raise ConnKeyError(f"The connection's key isn't in the keychain. Run: "
                           f"{command(company, team, name)}")
    ws.secret(key)
    return key


# ------------------------------------------------------------------ typing the key
def ask(company, team, name, host=None):
    """host: where the plan sends the key, shown in the window. Asks for the key twice at a masked prompt and stores it. Raises ConnKeyError, or PromptError if it can't ask."""
    title, retry = "Phone-system key", command(company, team, name)
    a = prompt.ask(title, f"Paste the phone system's API key for:\n{name} at {team} ({company})\n\nThis is the phone "
                   "system's own key, not your Intelligence Cloud key. It is used once and then deleted.\n\n"
                   + (f"It will be used with: {host}\nCancel if that isn't your customer's phone system." if host else
                      "Check the phone system's address in the plan before you apply it."),
                   "Connection API key (hidden): ", retry)
    b = None
    try:
        b = prompt.ask(title, "Paste the same key again, to check.", "Again, to check (hidden): ", retry)
        if a != b:
            raise ConnKeyError("The two entries differ. Nothing was stored; run the command again.")
        store(company, team, name, a)
    finally:  # whatever happened, a key isn't left on the clipboard
        for x in {a, b} - {None, ""}:
            prompt.clear_clipboard(x)
