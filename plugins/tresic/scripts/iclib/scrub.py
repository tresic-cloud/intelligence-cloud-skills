"""Output scrub: every line ic prints and every file it writes passes through scrub(), so an API key or an address or
reference that belongs to neither the partner nor its customer never ends up in either's files.

The company being worked on and the user's own reseller are exempt (allow=...).
"""
import hashlib, json, pathlib, re

_HERE = pathlib.Path(__file__).parent
_TOKEN = re.compile(r"[a-z0-9]+")
MAX_N = 4
REDACTED = "[detail removed]"

PATTERNS = [
    re.compile(r"\b[A-Z]{2,5}-\d{2,5}\b"),                           # ticket keys
    re.compile(r"\b[a-z0-9._+-]+@tresic\.cloud\b", re.I),            # internal addresses
    re.compile(r"\b[a-z0-9-]+(?:\.[a-z0-9-]+)*\.internal\b", re.I),  # internal hostnames
    re.compile(r"\btresic-cloud/(?!intelligence-cloud-skills\b)[\w.-]+", re.I),  # repositories other than this one
    re.compile(r"\bicl_[A-Za-z0-9_]+"),                                 # Intelligence Cloud API keys, whole or cut off
]
# Phrases that are fine even though a pattern matches inside them (matched case-insensitively).
ALLOW = ["intelligence cloud", "app.intelligence.cloud", "partner.intelligence.cloud", "support@tresic.cloud",
         "security@tresic.cloud", "legal@tresic.cloud", "tresic-cloud/intelligence-cloud-skills"]
# Secret values held by this process (a connection key while ic uses it): removed wherever they appear, whatever is
# allowed. Never written anywhere, only matched.
SECRETS = set()


def _load():
    """Optional extra terms file beside this module. A release may ship without one."""
    p = _HERE / "denyhash.json"
    if not p.exists():
        return "", set()
    d = json.loads(p.read_text())
    ALLOW.extend(d.get("allow", []))
    PATTERNS.extend(re.compile(rx, re.I if "i" in fl else 0) for rx, fl in d.get("patterns", []))
    return d["salt"], set(d["hashes"])


SALT, HASHES = _load()


def norm_tokens(text):
    return _TOKEN.findall(text.lower())


def h(phrase_tokens):
    return hashlib.sha256((SALT + " ".join(phrase_tokens)).encode()).hexdigest()[:24]


def find(text, allow=()):
    """Return [(start, end)] spans that hit the deny-list or a pattern. A hit lying entirely inside an
    allowed phrase (ALLOW, or the current company / own reseller) is ignored; a longer hit is not."""
    low = text.lower()
    ok = []
    for a in list(ALLOW) + [x.lower() for x in allow if x]:
        ok += [(m.start(), m.end()) for m in re.finditer(re.escape(a), low)]
    spans = []
    toks = [(m.group(), m.start(), m.end()) for m in _TOKEN.finditer(low)]
    if HASHES:
        for i in range(len(toks)):
            for n in range(1, MAX_N + 1):
                if i + n > len(toks):
                    break
                if h([t[0] for t in toks[i:i + n]]) in HASHES:
                    spans.append((toks[i][1], toks[i + n - 1][2]))
    for rx in PATTERNS:
        spans += [(m.start(), m.end()) for m in rx.finditer(text)]
    spans = [(s, e) for s, e in spans if not any(a <= s and e <= b for a, b in ok)]
    for v in SECRETS:
        i = text.find(v)
        while i >= 0:
            spans.append((i, i + len(v)))
            i = text.find(v, i + 1)
    return _merge(spans)


def _merge(spans):
    out = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def scrub(text, allow=()):
    """Returns (clean_text, hits)."""
    spans = find(text, allow)
    if not spans:
        return text, 0
    parts, last = [], 0
    for s, e in spans:
        parts.append(text[last:s]); parts.append(REDACTED); last = e
    parts.append(text[last:])
    return "".join(parts), len(spans)
