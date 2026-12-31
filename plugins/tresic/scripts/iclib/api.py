"""The only module that talks to the admin API. Every response is projected onto allowlist.py
before it is returned; errors are reduced to status + a plain message."""
import time
import requests
from . import allowlist, auth
from . import workspace as ws


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f"{status}: {message}")
        self.status, self.message = status, message


class TooMany(Exception):
    pass


PLAIN = {400: "The request was rejected as invalid.", 401: "Not connected.", 403: "Not allowed for this connection.",
         404: "Not found, or outside what this login can manage.", 409: "Conflicts with the current state.",
         422: "The request was rejected as invalid.", 429: "Too many requests.", 500: "Server error. Try again later.",
         502: "Server unavailable. Try again later.", 503: "Server unavailable. Try again later."}


def _code(r):
    try:
        j = r.json()
    except ValueError:
        return ""
    e = j.get("error") if isinstance(j, dict) else None
    return (e.get("code") if isinstance(e, dict) else "") or ""


def _message(r):
    """Status + one short human message. Drops request ids, traces and server detail."""
    code = _code(r)
    if r.status_code == 401 and code == "API_KEY_INVALID":
        return auth.KEY_REFUSED
    if r.status_code == 403 and code == "API_KEY_NOT_ALLOWED":
        return auth.KEY_NOT_ALLOWED
    try:
        j = r.json()
    except ValueError:
        return PLAIN.get(r.status_code, "Request failed.")
    if not isinstance(j, dict):
        return PLAIN.get(r.status_code, "Request failed.")
    e = j.get("error")
    m = e.get("message") if isinstance(e, dict) else e
    m = m or j.get("message")
    if not isinstance(m, str) or r.status_code >= 500:
        return PLAIN.get(r.status_code, "Request failed.")
    return (ws.clean(m).splitlines() or [""])[0][:200]  # scrubbed whole, then cut


class Api:
    def __init__(self, acct="admin", new_key=None):
        """new_key: one just pasted and not stored yet, to see whose it is."""
        self.acct = acct
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": auth.UA, "Accept": "application/json"})
        self.s.headers["Authorization"] = "Bearer " + (new_key or auth.key(acct))  # one header; a 401 is final

    def _raw(self, method, path, params=None, body=None, headers=None):
        for attempt in range(4):
            try:
                r = self.s.request(method, auth.BASE + path, params=params, json=body, headers=headers, timeout=60,
                                   allow_redirects=False)  # a body can hold a key: never resent elsewhere
            except requests.RequestException:
                raise ApiError(0, "Can't reach Intelligence Cloud.")
            if r.status_code == 429 and attempt < 3:
                time.sleep(min(int(r.headers.get("Retry-After", "5") or 5), 30)); continue
            return r
        return r

    def get(self, path, **params):
        """GET one page. Returns (data, pagination), both allowlisted."""
        allowlist.spec_for("GET", path)  # fail closed before any request
        r = self._raw("GET", path, params=params or None)
        if r.status_code >= 300:
            raise ApiError(r.status_code, _message(r))
        return allowlist.project_response("GET", path, r.json() if r.text.strip() else {})

    def write(self, method, path, body=None, idempotency_key=None, params=None):
        """One write. Returns the allowlisted response object (or {}). Raises ApiError on any non-2xx.
        No automatic retry on 5xx: a write that may have landed is never sent twice (creates carry an
        Idempotency-Key so a retried create can't duplicate)."""
        allowlist.spec_for(method, path)  # fail closed before any request
        h = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        r = self._raw(method, path, params=params, body=body, headers=h)
        if r.status_code >= 300:
            raise ApiError(r.status_code, _message(r))
        if not r.text.strip():
            return {}
        try:
            data, _ = allowlist.project_response(method, path, r.json())
        except ValueError:
            return {}
        return data or {}

    def one(self, path, **params):
        return self.get(path, **params)[0]

    def all(self, path, limit=100, **params):
        """Every item. Follows next_cursor; stops (TooMany) if has_more comes without a cursor."""
        out, cursor = [], None
        for _ in range(50):
            p = dict(params, limit=limit)
            if cursor:
                p["cursor"] = cursor
            data, page = self.get(path, **p)
            out.extend(data or [])
            if not page.get("has_more"):
                return out
            cursor = page.get("next_cursor")
            if not cursor:
                raise TooMany(f"{path}: more than {limit} items and no cursor to page with")
        raise TooMany(f"{path}: too many pages")
