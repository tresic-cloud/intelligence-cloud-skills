"""The customer pages ic writes (the quote's estimate, the getting-started guide): one self-contained, print-ready
HTML document with the partner's branding. No external resources, no scripts, no comments; every value escaped."""
import html, unicodedata

from .sheet import COLOR  # the config sheet's brand colour check

DEFAULT_COLOR = "#1F4E79"


class BrandingError(Exception):
    pass


def E(s):
    return html.escape(str(s))


class _Vars(dict):
    def __missing__(self, k):
        return "{" + k + "}"


def T(text, **kw):
    """A helper text with its {vars} filled in; a {name} without a value is left as written. Values are never
    read as templates themselves."""
    return (text or "").format_map(_Vars(kw))


def plain(s):
    """A value without control or format characters (Unicode Cc, Cf: bidi overrides, zero-width marks, NUL): a
    control character becomes a space, a format character is dropped."""
    if not isinstance(s, str):
        return s
    return "".join(" " if unicodedata.category(ch) == "Cc" else ch for ch in s
                   if unicodedata.category(ch) != "Cf")


def plain_all(x):
    """plain() over every string (keys too) of a JSON-like value."""
    if isinstance(x, str):
        return plain(x)
    if isinstance(x, dict):
        return {plain_all(k): plain_all(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [plain_all(v) for v in x]
    return x


def brand_color(value):
    """The partner's colour when it is a hex colour like #1F4E79, otherwise the default."""
    return value if isinstance(value, str) and COLOR.match(value) else DEFAULT_COLOR


def check_branding(name=None, color=None, contact=None):
    """Branding typed on the command line: {name, color, contact} with blanks dropped. A colour that isn't a hex
    colour is refused rather than replaced, so a typo is seen."""
    out = {}
    for k, v in (("name", name), ("color", color), ("contact", contact)):
        v = " ".join(plain(str(v or "")).split())
        if v:
            out[k] = v
    if "color" in out and not COLOR.match(out["color"]):
        raise BrandingError(f"\"{out['color']}\" isn't a colour: give a hex colour like {DEFAULT_COLOR}.")
    for k in ("name", "contact"):
        if len(out.get(k, "")) > 200:
            raise BrandingError(f"The partner {k} is longer than 200 characters.")
    return out


def _css(color):
    return f""":root{{--brand:{color};--ink:#1d2430;--muted:#5b6575;--line:#dde2ea}}
body{{margin:0;background:#fff;color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}}
main{{max-width:760px;margin:0 auto;padding:32px 16px}}
header{{border-bottom:4px solid var(--brand);padding-bottom:12px;margin-bottom:24px}}
h1{{font-size:24px;margin:0}} h2{{font-size:17px;color:var(--brand);margin:28px 0 8px}}
.by{{color:var(--muted);margin:4px 0 0}} ul{{padding-left:20px}} ul.sub{{margin:6px 0;font-size:14px}}
table{{width:100%;border-collapse:collapse;margin-top:8px}} td,th{{padding:8px 4px;border-bottom:1px solid var(--line);text-align:left}}
th{{font-size:13px;color:var(--muted);font-weight:600}} .n{{text-align:right;white-space:nowrap}}
tr.t td{{font-weight:700;border-top:2px solid var(--ink);border-bottom:0}}
.note{{color:var(--muted);font-size:13px}} .c{{margin-top:24px}}
"""


def document(title, color, body, css=""):
    """The whole page: base styles in the partner's colour, then the page's own (css), then print rules."""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{E(title)}</title>
<style>
{_css(brand_color(color))}{css}@media print{{main{{padding:0}} h2{{break-after:avoid}}}}
</style></head><body><main>
{body}</main></body></html>
"""


def header(title, by, date):
    """The page heading and its "Prepared by <partner> · <date>" line (by is the partner's name, unescaped)."""
    by = E(by or "")
    return (f"<header><h1>{E(title)}</h1>\n"
            f"<p class=by>{('Prepared by ' + by + ' · ') if by else ''}{E(date)}</p></header>\n")


def footer(contact, label="Questions"):
    """The partner's contact line at the foot of the page, or nothing."""
    return f"<p class=c>{E(label)}: {E(contact)}</p>" if contact else ""
