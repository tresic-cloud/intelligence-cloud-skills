"""ic guide: a company's live configuration -> one print-ready getting-started guide for its people (HTML).

Reads only the company's configuration (state.pull, as ic config get and plans do): teams, people and their
Licenses, alert rules and who receives them, contacts. Writes nothing to the company and reads no call data.
Current packaging only: the company is recognised the way ic change recognises it (change.recognise).

The wording comes from helpers/guide/guide-text.json ({vars} filled in here); the rules' plain-word meanings from the
same file, keyed by the rule names of the alert set helper files. Text that is about a product the company doesn't
have on is left out. Every value is escaped; no external resources.

The guide names only people it can place: active people with a recognised License, and administrators. It never
names a partner data login (known from the applied sheet, the company's intake and plans, and the data connection saved
by ic connect --company), an integration user, or a deactivated person. build() lists everyone it leaves out, with why.
"""
import collections, datetime as dt, re, urllib.parse

from . import change as _change, page as _page, plan as _plan, quote as _quote, workspace as _ws

PRIORITY = ("high", "medium", "low")
DOCS = "https://docs.intelligence.cloud/use/"  # the only documentation the guide links to
AC, FA, IH = "after-call-copilot", "first-alert-copilot", "insights-hub"
NOT_CURRENT_THEN = ("ic guide writes guides for the current packaging only: move the company to it from the config "
                    "sheet first (ic sheet read, then ic plan).")
SECTIONS = ("what", "setup", "sign_in", "callers", "managers", "leaders", "first_30", "alerts", "help")
ANCHOR = {"what": "what", "setup": "setup", "sign_in": "sign-in", "callers": "calls", "managers": "managers",
          "leaders": "leaders", "first_30": "first-30-days", "alerts": "alerts", "help": "help"}


class GuideError(Exception):
    pass


def text():
    return _plan.load_json_helper("guide/guide-text.json")


def check_sign_in(url):
    """A sign-in address given on the command line: an https address with a host and nothing else odd in it.
    Control and format characters are dropped and the scheme and host are lower-cased."""
    u = _page.plain(url or "").strip()
    try:
        x = urllib.parse.urlsplit(u)
    except ValueError:
        x = None
    if not x or x.scheme.lower() != "https" or not x.hostname or "." not in x.hostname or x.username or x.password \
            or x.query or x.fragment or re.search(r"[\s\"'<>`\\]", u) or not re.fullmatch(_plan.DOMAIN, x.hostname):
        raise GuideError(f"\"{url}\" isn't a sign-in address: give an https:// address, like the one in the "
                         f"invitation email.")
    return urllib.parse.urlunsplit(("https", x.netloc.lower(), x.path, "", ""))


def docs(tx):
    """The documentation pages of the text file the guide may link to: {key: {label, url, needs}}, only https
    addresses under DOCS."""
    out = {}
    for k, d in (tx.get("docs") or {}).items():
        url = (d or {}).get("url") if isinstance(d, dict) else None
        if isinstance(url, str) and url.startswith(DOCS) and not re.search(r"[\s\"'<>`\\]", url):
            out[k] = {"label": d.get("label") or url, "url": url, "needs": d.get("needs")}
    return out


def data_logins(name, company_id, profiles, account, folder):
    """Partner data logins of the company, from what is on this machine: the data connection saved by ic connect --company
    (its profile; the address only, never the keychain), and the data login address of any intake or plan in the
    company's folder."""
    out = set()
    for acct, p in (profiles or {}).items():
        if acct == "admin" or not isinstance(p, dict):
            continue
        if acct == account or (company_id and p.get("company_id") == company_id) or \
                _ws.slug(p.get("company") or "") == _ws.slug(name):
            if p.get("email"):
                out.add(p["email"].strip().lower())
    for f in [folder / "intake.json"] + sorted(folder.glob("plans/*/plan.json")) + sorted(folder.glob("*/intake.json")):
        d = _ws.read_json(f) or {}
        if not isinstance(d, dict):
            continue
        e = (d.get("company") or {}).get("data_login_email") if isinstance(d.get("company"), dict) else None
        if e:
            out.add(str(e).strip().lower())
        for e, u in ((d.get("desired") or {}).get("users") or {}).items():
            if isinstance(u, dict) and u.get("kind") == "data_login":
                out.add(e.strip().lower())
    return out


# ----------------------------------------------------------------------------- the company, from its model
def _name(u, e):
    n = " ".join(x for x in ((u.get("first_name") or "").strip(), (u.get("last_name") or "").strip()) if x)
    return n or e


def pattern(c):
    """The pattern the company matches (keys of patterns/roles.json), from its active teams: their type, site and
    department when its latest applied sheet says so, otherwise from their names and addresses."""
    L = c.L
    act = [n for n, l in L.items() if l.get("active", True)]
    teams = sorted(c.teams())
    if len(teams) <= 1:
        return "single-location"
    sites = {L[n].get("site") for n in teams if L[n].get("site")}
    deps = {L[n].get("department") for n in teams if L[n].get("department")}
    if any(L[n].get("location_type") == "home_office" for n in act) or (len(sites) > 1 and deps):
        return "corporate-location-department"
    if not sites:
        segs = [n.split(" - ") for n in teams]
        if all(len(s) >= 3 for s in segs) and len({s[-2].strip().lower() for s in segs}) > 1:
            return "corporate-location-department"
    if any(L[n].get("location_type") == "site" for n in teams):
        return "multi-location"
    addr = {((L[n].get("street") or "").strip().lower(), (L[n].get("city") or "").strip().lower())
            for n in teams if L[n].get("street") or L[n].get("city")}
    return "multi-location" if len(addr) > 1 else "multi-department"


def build(live, prior=None, branding=None, sign_in=None, date=None, words=None, dflt=None, defs=None,
          data_logins=(), leave_out=()):
    """Everything the guide shows, from a pulled live state. data_logins: addresses of the company's partner data
    logins (see data_logins()); leave_out: addresses the SE asked to leave out (ic guide --leave-out), removed the
    same way. Raises change.ChangeError when the company isn't on the current packaging, GuideError when a
    --leave-out address is nobody's at the company."""
    live = _page.plain_all(live)
    prior = _page.plain_all(prior) if prior else prior
    c = _change.recognise(live, prior, dflt, defs, then=NOT_CURRENT_THEN)
    tx = words or text()
    defs = c.defs
    lm, base = c.lm, c.base
    co = lm["company"] or {}
    U = base["users"]
    dl = {e.strip().lower() for e in data_logins or ()}
    lo = {_page.plain(e).strip().lower() for e in leave_out or () if (e or "").strip()}
    unknown = sorted(lo - set(U))
    if unknown:
        raise GuideError(f"--leave-out {unknown[0]} isn't the address of anyone at this company: check it against "
                         f"the list ic guide prints, then run it again.")
    # the people the guide names: active administrators, and active people with a recognised License
    reason = {x["email"]: x["reason"] for x in _plan.derive_licenses(lm, base, defs, c.dflt)}
    people, hidden = {}, []
    for e, u in sorted(U.items()):
        if not u.get("active", True):
            continue
        why = ("left out with --leave-out" if e in lo else
               "partner data login" if u.get("kind") == "data_login" or e in dl else
               "integration user" if u.get("integration") else
               None if u.get("role") == "customer_admin" or u.get("license") else
               f"access matches no License ({reason.get(e) or 'no team'})")
        if why:
            hidden.append({"email": e, "name": _name(u, e), "why": why})
        else:
            people[e] = u
    names = {e: _name(u, e) for e, u in people.items()}
    teams = sorted(c.teams())
    mgmt = sorted(n for n, l in c.L.items() if l.get("management") and l.get("active", True))
    products = [p for p in (AC, FA, IH) if p in (co.get("products") or [])]

    def by_name(es):
        return sorted(es, key=lambda e: (names[e].lower(), e))

    roster = []
    for n in teams:
        roster.append({"team": n, **{k: by_name(e for e, u in people.items() if u.get("license") == k
                                             and n in (u.get("locations") or [])) for k in defs}})
    admins = by_name(e for e, u in people.items() if u.get("role") == "customer_admin")

    # alerts on at each team, and who receives each (named members of the rule's groups)
    def recipients(n, groups):
        mem = set()
        for g in groups:
            mem |= {e for e in (lm["locations"][n].get("groups") or {}).get(g) or [] if e in people}
        return by_name(mem)

    def prio(r):
        p = r.get("priority")
        return PRIORITY.index(p) if p in PRIORITY else len(PRIORITY)
    per_team, sig = {}, collections.OrderedDict()
    for n in teams:
        rs = sorted(((rn, r) for rn, r in (lm["locations"][n].get("rules") or {}).items() if r.get("enabled")),
                    key=lambda x: (prio(x[1]), x[0].lower()))
        rows = [{"rule": rn, "priority": r.get("priority"), "to": recipients(n, r.get("groups") or [])} for rn, r in rs]
        per_team[n] = rows
        key = repr([(x["rule"], x["priority"], x["to"]) for x in rows])
        sig.setdefault(key, {"teams": [], "rows": rows})["teams"].append(n)
    alert_blocks = list(sig.values())
    on = {}
    for rows in per_team.values():
        for x in rows:
            p = x["priority"] if x["priority"] in PRIORITY else None
            if x["rule"] not in on or (p and (on[x["rule"]] is None or PRIORITY.index(p) < PRIORITY.index(on[x["rule"]]))):
                on[x["rule"]] = p
    quick = sorted(on.items(), key=lambda kv: (PRIORITY.index(kv[1]) if kv[1] else len(PRIORITY), kv[0].lower()))
    email = {e: bool((lm["users"].get(e) or {}).get("alert_email")) for e in people}
    lines = []
    for n in teams:
        nums = sorted({x for v in (lm["locations"][n].get("first_alert_lines") or {}).values() for x in v} |
                      {x for v in (lm["locations"][n].get("insights_hub_lines") or {}).values() for x in v},
                      key=lambda x: (len(x), x))
        if nums:
            lines.append({"team": n, "lines": nums})

    reports = by_name(e for e in people if c.in_reports(e))
    verts = collections.Counter(c.L[n].get("vertical") for n in teams if c.L[n].get("vertical"))
    vertical = sorted(verts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] if verts else None

    contacts = []
    if co.get("contact_name") or co.get("contact_email") or co.get("contact_phone"):
        contacts.append({"who": None, "name": co.get("contact_name"), "email": co.get("contact_email"),
                         "phone": co.get("contact_phone")})
    support = collections.OrderedDict()
    for n in teams + mgmt:
        l = c.L[n]
        k = tuple((l.get(f) or "").strip() for f in ("support_contact_name", "support_contact_email", "support_contact_phone"))
        if any(k):
            support.setdefault(k, []).append(n)
    for k, ns in support.items():
        if (k[0] or None, (k[1] or "").lower() or None) == (co.get("contact_name"), co.get("contact_email")):
            continue
        contacts.append({"who": ns, "name": k[0] or None, "email": k[1] or None, "phone": k[2] or None})
    # a partner data login, or someone left out on request, is never given as a contact either (by address or name)
    gone = [x for x in hidden if x["why"] in ("left out with --leave-out", "partner data login")]
    gone_e = {x["email"] for x in gone} | lo | dl
    gone_n = {x["name"].strip().lower() for x in gone if x["name"] != x["email"]}
    contacts = [x for x in contacts if (x["email"] or "").lower() not in gone_e
                and (x["name"] or "").strip().lower() not in gone_n]

    return {"company": co.get("name"), "mfa": bool(co.get("mfa")), "products": products, "teams": teams, "mgmt": mgmt,
            "defs": defs, "roster": roster, "admins": admins, "names": names, "email": email, "hidden": hidden,
            "alert_blocks": alert_blocks, "quick": quick, "lines": lines, "reports": reports,
            "pattern": pattern(c), "vertical": vertical, "contacts": contacts, "branding": _page.plain_all(dict(branding or {})),
            "sign_in": sign_in or tx["sign_in_address"], "docs": docs(tx),
            "date": date or dt.date.today().isoformat(), "text": tx,
            "weekly_reports": [_page.plain(x) for x in _quote.price_book().get("weekly_reports") or []]}


def named(g):
    """Everyone the guide names, by address."""
    es = set(g["admins"]) | set(g["reports"])
    for r in g["roster"]:
        for k in g["defs"]:
            es |= set(r[k])
    for b in g["alert_blocks"]:
        for x in b["rows"]:
            es |= set(x["to"])
    return sorted(es, key=lambda e: (g["names"][e].lower(), e))


def sections(g):
    """The sections the guide carries, in order: the leaders' section only when someone receives the company-wide
    reports and Insights Hub is on; the alert reference only with First Alert on."""
    out = []
    for s in SECTIONS:
        if s == "leaders" and not (g["reports"] and IH in g["products"]):
            continue
        if s == "alerts" and FA not in g["products"]:
            continue
        out.append(s)
    return out


# ----------------------------------------------------------------------------- HTML
E = _page.E
NUL = "\x00"  # stands in for a value that carries its own markup, replaced after escaping

CSS = """main{overflow-wrap:anywhere}
.lead{font-size:16px;margin:0 0 16px}
nav{background:#f5f7fa;border-radius:6px;padding:10px 16px;margin:0 0 8px}
nav p{margin:0;font-weight:600}
nav ol{margin:6px 0 0;padding-left:20px;columns:2;column-gap:24px}
nav a{color:var(--ink)}
h3{font-size:15px;margin:20px 0 6px}
dl{margin:8px 0}
dt{font-weight:600;margin-top:8px}
dd{margin:2px 0 0 0}
ol.steps{padding-left:20px}
.muted{color:var(--muted)}
p.more,dd .more{font-size:14px;color:var(--muted)}
@media print{nav{display:none} table,tr,dl{break-inside:avoid} h3{break-after:avoid} a.doc::after{content:" (" attr(href) ")"}}
"""


def render_html(g):
    tx, S = g["text"], g["text"]["sections"]
    prods = set(g["products"])
    v = {"company": g["company"], "product": tx["product"], "sign_in": g["sign_in"],
         "reports": ", ".join(g["weekly_reports"])}

    def doc_links(*keys):
        """Links to documentation pages (those whose product is on), joined, or ""."""
        out = []
        for k in keys:
            d = g["docs"].get(k)
            if d and has(d):
                out.append(f"<a class=doc href=\"{E(d['url'])}\">{E(d['label'])}</a>")
        return " · ".join(out)

    def more(*keys, tag="p"):
        links = doc_links(*keys)
        if not links:
            return ""
        return f"<{tag} class=more>{E(tx.get('more', 'More:'))} {links}</{tag}>" + ("\n" if tag == "p" else "")

    def use_url():
        return (g["docs"].get("use") or {}).get("url")

    def has(x):
        """A text or block is shown when the company has the product it needs on."""
        need = x.get("needs") if isinstance(x, dict) else None
        return not need or all(n in prods for n in ([need] if isinstance(need, str) else need))

    def txt(x):
        return x["text"] if isinstance(x, dict) else x

    def T(s, **kw):
        return _page.T(txt(s), **{**v, **kw})

    def P(s, cls=None, **kw):
        if not has(s):
            return ""
        return f"<p{' class=' + cls if cls else ''}>{E(T(s, **kw))}</p>\n"

    def items(xs, tag="ul", cls=None):
        xs = [x for x in xs if has(x)]
        if not xs:
            return ""
        return (f"<{tag}{' class=' + cls if cls else ''}>" + "".join(f"<li>{E(T(x))}</li>" for x in xs)
                + f"</{tag}>\n")

    def blocks(bs):
        h = ""
        for b in bs:
            body = items(b["items"]) if has(b) else ""
            if body:
                h += f"<h3>{E(T(b['title']))}</h3>\n" + body
        return h

    def joined(xs):
        xs = list(xs)
        return ", ".join(xs[:-1]) + f" {tx['and']} " + xs[-1] if len(xs) > 1 else (xs[0] if xs else "")

    def link(s, key, url, **kw):
        """A sentence with one link in it, shown as its address (the sign-in address, or the documentation's start)."""
        a = f"<a href=\"{E(url)}\">{E(url)}</a>"
        return E(T(s, **{**kw, key: NUL})).replace(E(NUL), a)

    def with_names(s, es, **kw):
        return f"<p>{E(T(s, names=NUL, **kw)).replace(E(NUL), who(es))}</p>\n"

    def who(es, with_email=False):
        out = []
        for e in es:
            s = E(g["names"][e])
            if with_email:
                s += f" <span class=muted>({E(S['managers']['email_on'] if g['email'].get(e) else S['managers']['email_off'])})</span>"
            out.append(s)
        return ", ".join(out)

    def role(k):
        return S["setup"]["role_names"].get(k) or (g["defs"].get(k) or {}).get("label", k)

    def table(heads, rows):
        return ("<table><tr>" + "".join(f"<th>{E(h)}</th>" for h in heads) + "</tr>" +
                "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows) + "</table>\n")

    out = {}
    # 1 what it does
    s = S["what"]
    gives = [s["gives"][p] for p in g["products"] if p in s["gives"]]
    h = P(s["intro"], gives=joined(gives)) if gives else ""
    h += "<dl>"
    for p in g["products"]:
        d = s["products"].get(p)
        if d:
            ks = (p, "weekly_reports") if p == IH else (p,)
            h += f"<dt>{E(T(d['name']))}</dt><dd>{E(T(d['text']))} {more(*ks, tag='span')}</dd>"
    h += "</dl>\n"
    ind = tx.get("industry", {}).get(g["vertical"] or "")
    if ind and has({"needs": tx.get("industry_needs")}):
        h += P(ind)
    if use_url():
        h += f"<p>{link(s['docs'], 'docs', use_url())}</p>\n"
    out["what"] = h
    # 2 setup
    s = S["setup"]
    tn = g["teams"]
    h = P(s["one_team"] if len(tn) == 1 else s["teams"], n=len(tn), teams=joined(tn))
    own = [s["own"][p] for p in g["products"] if p in s["own"]]
    h += f"<p>{E(' '.join([T(s['team_meaning'])] + ([T(s['team_own'], own=joined(own))] if own else [])))}</p>\n"
    if g["mgmt"]:
        mg = [T(s["management"], names=joined(g["mgmt"]))] + ([T(s["management_alerts"])] if has(s["management_alerts"]) else [])
        h += f"<p>{E(' '.join(mg))}</p>\n"
    h += f"<h3>{E(T(s['kinds_title']))}</h3>\n<ul>"
    extras = [s["manager_extras"][p] for p in g["products"] if p in s["manager_extras"]]
    for k in g["defs"]:
        if k in s["kinds"]:
            h += f"<li>{E(T(s['kinds'][k], extras=(', ' + joined(extras)) if extras else ''))}</li>"
    h += f"<li>{E(T(s['admin']))}</li></ul>\n"
    h += f"<h3>{E(T(s['people_title']))}</h3>\n"
    keys = list(g["defs"])
    h += table([T(s["team_head"])] + [role(k) for k in keys],
               [[E(r["team"])] + [who(r[k]) or E(T(s["nobody"])) for k in keys] for r in g["roster"]])
    if g["admins"]:
        h += with_names(s["admins"], g["admins"])
    out["setup"] = h
    # 3 sign in
    s = S["sign_in"]
    steps = "".join(f"<li>{E(T(x))}</li>" for x in s["steps"][:-1])
    steps += f"<li>{link(s['steps'][-1], 'sign_in', g['sign_in'])}</li>"
    h = f"<ol class=steps>{steps}</ol>\n"
    if g["mfa"]:
        h += P(s["mfa"])
    h += P(s["no_invite"]) + P(s["forgot"]) + more("use", "quick_start", "settings")
    out["sign_in"] = h
    # 4 people who take calls
    s = S["callers"]
    out["callers"] = P(s["intro"]) + more(AC) + blocks(s["blocks"])
    # 5 managers
    s = S["managers"]
    intro = T(s["intro"]) + (" " + T(s["intro_alerts"]) if has(s["intro_alerts"]) else "")
    h = f"<p>{E(intro)}</p>\n" + more(FA)
    for b in s["blocks"]:
        part = blocks([b])
        h += part + (more(IH, "weekly_reports") if part and b is s["blocks"][-1] else "")
    pr = S["alerts"]["priority"]
    if FA in prods:
        h += f"<h3>{E(T(s['alerts_title']))}</h3>\n" + P(s["alerts_intro"]) + more("settings")
        for blk in g["alert_blocks"]:
            ts = blk["teams"]
            every = len(ts) == len(g["teams"]) and len(ts) > 1
            head = T(s["every_team"]) if every else joined(ts)
            if not blk["rows"]:
                h += P(s["no_rules_all"]) if every else P(s["no_rules"], teams=head)
                continue
            if not any(x["to"] for x in blk["rows"]):
                rules = ", ".join(x["rule"] for x in blk["rows"])
                h += P(s["nobody_at_all"], rules=rules) if every else P(s["nobody_at"], teams=head, rules=rules)
                continue
            h += f"<p><b>{E(head)}</b></p>\n"
            h += table(s["heads"], [[E(x["rule"]), E((pr.get(x["priority"]) or {}).get("label", x["priority"] or "")),
                                     who(x["to"], with_email=True) or E(T(s["no_recipients"]))] for x in blk["rows"]])
    if g["lines"]:
        h += f"<h3>{E(T(s['lines_title']))}</h3>\n"
        h += table(s["lines_heads"], [[E(x["team"]), E(", ".join(x["lines"]))] for x in g["lines"]])
    h += P(s["change"])
    out["managers"] = h
    # 6 the people who run the business
    if "leaders" in sections(g):
        s = S["leaders"]
        h = with_names(s["intro"], g["reports"])
        if g["weekly_reports"]:
            h += P(s["reports"])
        h += items(s["items"]) + more(IH, "weekly_reports")
        out["leaders"] = h
    # 7 first 30 days
    s = S["first_30"]
    steps = s["patterns"].get(g["pattern"]) or s["patterns"]["single-location"]
    h = ""
    for x in steps:
        parts = [T(p) for p in (x["text"] if isinstance(x["text"], list) else [x["text"]]) if has(p)]
        if parts:
            h += f"<dt>{E(T(x['when']))}</dt><dd>{E(' '.join(parts))}</dd>"
    out["first_30"] = f"<dl>{h}</dl>\n" if h else ""
    # 8 alert quick reference
    if "alerts" in sections(g):
        s = S["alerts"]
        if g["quick"]:
            h = P(s["intro"]) + table(s["heads"], [[E(n), E((pr.get(p) or {}).get("label", p or "")),
                                                    E(T(s["rules"].get(n) or s["unknown_rule"]))] for n, p in g["quick"]])
            used = [p for p in PRIORITY if any(q == p for _, q in g["quick"])]
            h += f"<h3>{E(T(s['priority_title']))}</h3>\n<ul>" + "".join(
                f"<li><b>{E(pr[p]['label'])}</b>: {E(T(pr[p]['text']))}</li>" for p in used) + "</ul>\n"
        else:
            h = P(s["none"])
        out["alerts"] = h + more(FA)
    # 9 getting help
    s = S["help"]
    br = g["branding"]
    rows = []
    for x in g["contacts"]:
        parts = [E(y) for y in (x["name"], x["email"], x["phone"]) if y]
        label = T(s["admin"]) if x["who"] is None else joined(x["who"])
        rows.append(f"<li><b>{E(label)}</b>: {', '.join(parts)}</li>")
    if not rows and br.get("contact"):
        rows.append(f"<li><b>{E(T(s['partner']))}</b>: {E(br['contact'])}</li>")
    h = (P(s["intro_alerts"]) or P(s["intro"])) + (f"<ul>{''.join(rows)}</ul>\n" if rows else P(s["none"])) + P(s["tip"])
    if use_url():
        h += f"<p>{link(s['docs'], 'docs', use_url())}</p>\n"
    out["help"] = h

    order = sections(g)
    nav = (f"<nav><p>{E(T(tx['contents']))}</p><ol>" +
           "".join(f"<li><a href=\"#{ANCHOR[k]}\">{E(T(S[k]['title']))}</a></li>" for k in order) + "</ol></nav>\n")
    body = (_page.header(T(tx["title"]), br.get("name"), g["date"]) + P(tx["lead"], cls="lead") + nav +
            "".join(f"<section id={ANCHOR[k]}>\n<h2>{E(T(S[k]['title']))}</h2>\n{out[k]}</section>\n" for k in order))
    return _page.document(f"{T(tx['title'])}: {g['company']}", br.get("color"), body, CSS)
