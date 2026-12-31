"""Local workspace (~/ic-admin) and the only two output paths ic has: say() and write()."""
import json, os, pathlib, re, sys
from . import scrub as _scrub

ROOT = pathlib.Path(os.environ.get("IC_ADMIN_HOME", pathlib.Path.home() / "ic-admin"))
SESSION = ROOT / ".session"
_ALLOW = {str(pathlib.Path.home()), str(ROOT)}  # exempt from the scrub: the user's own folders, own reseller, current company
_REMOVED = [0]


def allow(*names):
    _ALLOW.update(n for n in names if n)


def secret(value):
    """A secret this process holds: removed from everything ic prints or writes, for the life of the process."""
    if value:
        _scrub.SECRETS.add(value)


def session_dir():
    SESSION.mkdir(parents=True, exist_ok=True)
    os.chmod(SESSION, 0o700)
    return SESSION


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "company"


def company_dir(name):
    d = ROOT / slug(name)
    d.mkdir(parents=True, exist_ok=True)
    return d


def clean(text):
    out, n = _scrub.scrub(text, _ALLOW)
    _REMOVED[0] += n
    return out


def short(text, n):
    """A server or model string shortened for output: scrubbed whole first, then cut, so a cut never splits
    something the scrub would remove."""
    t = clean(str(text or ""))
    return t if len(t) <= n else t[:n]


def say(*parts, err=False):
    print(clean(" ".join(str(p) for p in parts)), file=sys.stderr if err else sys.stdout)


def _clean_json(x):
    """Every string of a JSON value scrubbed on its own, so a removal never runs across two fields. A number whose text
    the scrub would change becomes the cleaned string."""
    if isinstance(x, str):
        return clean(x)
    if isinstance(x, dict):
        return {(clean(k) if isinstance(k, str) else k): _clean_json(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean_json(v) for v in x]
    if isinstance(x, (int, float)) and not isinstance(x, bool):
        t = json.dumps(x)
        c = clean(t)
        return x if c == t else c
    return x


_LITERAL = re.compile(r'"(?:[^"\\]|\\.)*"|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?')


def _json_text(content):
    """The JSON text of a value, scrubbed without ever cutting across JSON syntax. First every string and number on its
    own; then the whole text, where a hit the first pass left (a phrase split across two fields or two list items)
    redacts each string or number it touches, whole. The result is always valid JSON."""
    text = json.dumps(_clean_json(content), indent=1, ensure_ascii=False)
    hits = _scrub.find(text, _ALLOW)
    if not hits:
        return text
    lits = [(m.start(), m.end()) for m in _LITERAL.finditer(text)]
    gone = sorted({(a, b) for s, e in hits for a, b in lits if a < e and s < b})
    _REMOVED[0] += len(hits)
    for a, b in reversed(gone):
        text = text[:a] + json.dumps(_scrub.REDACTED) + text[b:]
    return text


def write(path, content):
    """Atomic write of scrubbed text (str) or JSON (anything else)."""
    path = pathlib.Path(path)
    text = clean(content) if isinstance(content, str) else _json_text(content)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    return path


def finish():
    if _REMOVED[0]:
        print(f"(detail removed in {_REMOVED[0]} place(s))", file=sys.stderr)


def read_json(path, default=None):
    try:
        return json.loads(pathlib.Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default
