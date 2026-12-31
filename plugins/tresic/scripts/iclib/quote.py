"""ic quote: a prospect's answers -> a recommended configuration, a cost estimate and a pre-filled config sheet.

Runs before the prospect is a company: no sign-in, no API calls, only the helper files.
  pricing/price-book.json    every price, minute allowance, tier, counting rule and piece of quote wording
  patterns/roles.json        pattern names, who the quote puts on the sheet, who gets which alert group
  quote/quote-schema.json    the inputs, their defaults and checks
  alerts/*                   which rules each location gets
  intake/config-template.xlsx + config-schema.json   the sheet the quote pre-fills

This module is a generic evaluator over those files: it knows people, licences, locations and their types,
quantities, pools and tiers, but no commercial value. All money is Decimal.

People the prospect hasn't named are written as roles with placeholder addresses ending .invalid, and unknown
addresses as TBD. `ic sheet read` lists them; `ic plan` refuses until they are replaced.
"""
import datetime as dt, re
from decimal import Decimal, ROUND_HALF_UP

from . import page as _page, plan as _plan
from .page import T
from .sheet import TBD, PLACEHOLDER_DOMAIN, VALUE_COL

CENT = Decimal("0.01")
ZERO = Decimal(0)
TEAM_TYPES = ("team", "site")


class QuoteError(Exception):
    pass


def D(x):
    return Decimal(str(x))


def money(x):
    return D(x).quantize(CENT, rounding=ROUND_HALF_UP)


def fmt(x):
    return f"${money(x):,.2f}"


def fmt_rate(x):
    """A unit price: cents when it has no more precision, otherwise as written (per-minute rates)."""
    d = D(x)
    return fmt(d) if d == d.quantize(CENT) else f"${d.normalize():,f}"


def num(x):
    return f"{int(D(x)):,}"


# ----------------------------------------------------------------------------- helper files
def schema():
    return _plan.load_json_helper("quote/quote-schema.json")


def price_book():
    return _plan.load_json_helper("pricing/price-book.json")


def roles_book():
    return _plan.load_json_helper("patterns/roles.json")


def pattern_name(key, rb=None):
    return (rb or roles_book())["patterns"][key]["name"]


# ----------------------------------------------------------------------------- inputs
def template(name, sch):
    """A quote.json to fill in: every field with its default (or blank) and a $help map."""
    helps = {}

    def fill(fields, path):
        out = {}
        for k, f in fields.items():
            key = f"{path}.{k}" if path else k
            helps[key] = f.get("help", "")
            if "item" in f:
                helps.update({f"{key}[].{ik}": iv.get("help", "") for ik, iv in f["item"].items()})
            if f["type"] == "object" and "fields" in f:
                out[k] = fill(f["fields"], key)
            elif f["type"] == "list" and "item" in f:
                out[k] = [] if f.get("template_empty") else [{ik: iv.get("default") for ik, iv in f["item"].items()}]
            else:
                out[k] = f.get("default")
        return out
    q = fill(sch["fields"], "")
    q["prospect"]["name"] = name
    return {"quote_schema": sch["version"], **q, "$help": helps}


def check(q, sch):
    """Type and required checks from the schema; returns a list of problems (empty = fine)."""
    probs = []
    L = sch["lists"]

    def count(v):
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0

    def one(f, v, key):
        if v is None or v == "" or v == []:
            if f.get("required"):
                probs.append(f"{key}: required.")
            return
        t = f["type"]
        ok = {"string": isinstance(v, str), "bool": isinstance(v, bool), "int": count(v),
              "number": isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0,
              "enum": v in L.get(f.get("list"), []), "object": isinstance(v, dict),
              "list": isinstance(v, list), "people": count(v) or isinstance(v, list)}.get(t, True)
        if not ok:
            want = (f"one of {', '.join(L[f['list']])}" if t == "enum" else
                    "a number or a list of people" if t == "people" else f"a {t}")
            probs.append(f"{key}: {v!r} should be {want}.")
            return
        if t == "object" and "fields" in f:
            walk(f["fields"], v, key)
        if t in ("list", "people") and isinstance(v, list) and "item" in f:
            for i, it in enumerate(v):
                if not isinstance(it, dict):
                    probs.append(f"{key}[{i}]: should be an object."); continue
                walk(f["item"], it, f"{key}[{i}]")

    def walk(fields, obj, path):
        for k, f in fields.items():
            one(f, (obj or {}).get(k), f"{path}.{k}" if path else k)
    walk(sch["fields"], q, "")
    return probs


def _get(q, *path, default=None):
    for p in path:
        q = (q or {}).get(p)
    return default if q is None else q


def _prefix(q):
    return (_get(q, "prospect", "short_name") or q["prospect"]["name"]).strip()


def normalise(q, sch):
    probs = check(q, sch)
    if probs:
        raise QuoteError("The quote file needs fixing:\n  " + "\n  ".join(probs))
    q["pricing"] = q.get("pricing") or sch["fields"]["pricing"].get("default")
    q["sites"] = q.get("sites") or []
    q["teams"] = q.get("teams") or []
    names = [s["name"].strip() for s in q["sites"]]
    if len({n.lower() for n in names}) != len(names):
        raise QuoteError("sites: two sites have the same name.")
    for s in q["sites"]:
        deps = [d.strip() for d in s.get("departments") or [] if d and d.strip()]
        if len({d.lower() for d in deps}) != len(deps):
            raise QuoteError(f"sites: {s['name']} lists a department twice.")
        s["departments"] = deps
    tn = [t["name"].strip().lower() for t in q["teams"]]
    if len(set(tn)) != len(tn):
        raise QuoteError("teams: two teams have the same name.")
    if not q["sites"] and not any((t.get("location_type") or "team") in TEAM_TYPES for t in q["teams"]):
        raise QuoteError("sites or teams: list at least one site, or at least one team.")
    people = {}
    for k, f in sch["fields"]["people"]["fields"].items():
        v = _get(q, "people", k)
        named = v if isinstance(v, list) else []
        people[k] = {"license": f.get("license"), "count": len(named) if isinstance(v, list) else int(v or 0),
                     "named": named}
    if not sum(p["count"] for p in people.values()):
        raise QuoteError("people: give at least one manager or user (a number, or a list of people).")
    q["_people"] = people
    return q


# ----------------------------------------------------------------------------- recommendation
def recommend(q, rb):
    """-> (pattern, reasons). Follows patterns/selector.md; the wording is in patterns/roles.json."""
    S, needs, ch = rb["selection"], q["needs"], q.get("choices") or {}
    by_dept = needs.get("alerts_by_department") or needs.get("access_by_department")
    why = []
    if q["teams"]:
        tl = [t for t in q["teams"] if (t.get("location_type") or "team") in TEAM_TYPES]
        teams = [t for t in tl if (t.get("location_type") or "team") == "team"]
        sites = {((t.get("site") or "") if (t.get("location_type") or "team") == "team" else (t.get("site") or t["name"]))
                 .strip().lower() for t in tl}
        if len(sites) <= 1:
            pat = "multi-department" if len(teams) >= 2 else "single-location"
        else:
            pat = "corporate-location-department" if teams else "multi-location"
        why.append(T(S["teams_listed"], pattern=pattern_name(pat, rb)))
    else:
        sites = q["sites"]
        n = len(sites)
        multi = [s for s in sites if len(s["departments"]) >= 2]
        if n == 1:
            if multi and by_dept:
                pat = "multi-department"
                why.append(S["one_site_teams"])
            else:
                pat = "single-location"
                why.append(S["one_site_shared"] if multi else S["one_site_one_team"])
        elif multi and by_dept:
            pat = "corporate-location-department"
            why.append(T(S["sites_departments"], sites=n, with_departments=len(multi)))
        else:
            pat = "multi-location"
            why.append(T(S["sites_shared"] if multi else S["sites_one_team"], sites=n))
    if ch.get("pattern") and ch["pattern"] != pat:
        why.append(T(S["override"], chosen=pattern_name(ch["pattern"], rb), recommended=pattern_name(pat, rb)))
        pat = ch["pattern"]
    return pat, why


# ----------------------------------------------------------------------------- configuration
def _std(vertical):
    return _plan.standard_sets().get(vertical)


def locations(q, pat, rb):
    """The locations the pattern builds, with site, department, type and the rule count each gets."""
    pre = _prefix(q)
    std = _std(q["prospect"]["vertical"])
    mgmt = _get(q, "choices", "management") or rb["patterns"][pat]["management"]
    quiet = set(rb.get("quiet_groups") or []) | set((std or {}).get("quiet_groups") or [])
    out = []

    def add(name, site, dept, typ, addr):
        rules, routed = 0, []
        if typ != "management" and std:
            dkey = dept or (rb["home_office_department"] if typ == "home_office" else None)
            rs = _plan.rules_for(std, dkey, [])
            rules = len(rs)
            routed = [g for g in std["groups"] if g not in quiet and any(r["group"] == g for r in rs)]
        out.append({"name": name, "site": site, "department": dept, "type": typ, "rules": rules, "groups": routed,
                    "address": addr or {}})

    def add_management(site_addr):
        if mgmt == "per-site":
            for site, addr in site_addr:
                add(f"{pre} - {site} - Management", site, None, "management", addr)
        elif mgmt == "company":
            addr = _get(q, "home_office", "address") or (site_addr[0][1] if site_addr else None)
            add(f"{pre} - Management", None, None, "management", addr)

    if q["teams"]:
        site_addr = []
        for t in q["teams"]:
            typ = t.get("location_type") or "team"
            name = t["name"].strip()
            full = name if name.lower().startswith(pre.lower() + " - ") else f"{pre} - {name}"
            site = (t.get("site") or "").strip() or None
            if typ == "site":
                site = site or name
            elif typ == "team":
                site = site or pre
            dept = ((t.get("department") or "").strip() or name) if typ == "team" else None
            add(full, site, dept, typ, t.get("address"))
            if typ in TEAM_TYPES and site not in [s for s, _a in site_addr]:
                site_addr.append((site, t.get("address")))
        if not any(l["type"] == "management" for l in out):
            add_management(site_addr)
        return out, std
    for s in q["sites"]:
        site, addr = s["name"].strip(), s.get("address")
        if pat == "corporate-location-department" and s["departments"]:
            for d in s["departments"]:
                add(f"{pre} - {site} - {d}", site, d, "team", addr)
        elif pat == "multi-department":
            for d in s["departments"] or [site]:
                add(f"{pre} - {d}", site, d, "team", addr)
        else:
            add(f"{pre} - {site}", site, None, "site", addr)
        if mgmt == "per-site":
            add(f"{pre} - {site} - Management", site, None, "management", addr)
    if _get(q, "home_office", "present") and len(q["sites"]) > 1:
        add(f"{pre} - Home Office", None, None, "home_office", _get(q, "home_office", "address"))
    if mgmt == "company":
        add_management([(s["name"].strip(), s.get("address")) for s in q["sites"]])
    return out, std


def _slug(s):
    return re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-") or "x"


def roles(q, pat, locs, std, rb):
    """People by role and who gets which alert group where, from patterns/roles.json.
    -> (people {email: row}, routing {email: {location: set(groups)}})."""
    P, R, desk = rb["patterns"][pat], rb["roles"], rb.get("desk") or {}
    dom = _slug(_prefix(q)) + PLACEHOLDER_DOMAIN
    people, routing = {}, {}
    sites = {l["site"] for l in locs if l["site"]}
    site_locs = {s: [l for l in locs if l["site"] == s and l["type"] != "management"] for s in sites}
    site_mgmt = {s: [l["name"] for l in locs if l["site"] == s and l["type"] == "management"] for s in sites}
    co_mgmt = [l["name"] for l in locs if l["type"] == "management" and not l["site"]]
    n_sites = len({l["site"] for l in locs if l["type"] in TEAM_TYPES})
    dept_roles = bool(P.get("department_roles"))
    dk = (lambda d: _plan.department_key(std, d)) if std else (lambda d: (d or "").strip().lower())
    conditions = {"several_sites_or_home_office": n_sites > 1 or any(l["type"] == "home_office" for l in locs)}

    def mg(site):
        return site_mgmt.get(site) or co_mgmt

    def desk_locs(s):
        return [x["name"] for x in site_locs.get(s, []) if x["department"] and dk(x["department"]) in desk.get("covers", [])]

    def has_desk(s):
        return dept_roles and bool(s) and any(x["department"] and dk(x["department"]) == desk.get("anchor")
                                               for x in site_locs.get(s, []))

    def make(rname, l=None):
        role = R[rname]
        site = (l or {}).get("site")
        dept = (l or {}).get("department") if role["scope"] in ("team", "department") else None
        e = f"{T(role['key'], site=_slug(site), department=_slug(dept))}@{dom}"
        if e not in people:
            first = T(role["first_name"], site=site or "", department=dept or "")
            last = T(role["last_name"], site=site or "", department=dept or "")
            people[e] = {"email": e, "first_name": first, "last_name": last, "kind": rname,
                         "label": T(role.get("label") or "{first} ({last})", first=first, last=last),
                         "summary": role.get("summary") or first,
                         "role": "Admin" if role.get("admin") else "User", "locations": [],
                         "call_access": "location", "insights_hub": role.get("insights_hub", True),
                         "license": role.get("license"), "weekly_report": bool(role.get("weekly_report")),
                         "company_reports": bool(role.get("company_reports"))}
        how = role.get("locations", "none")
        plocs = []
        if l is not None:
            plocs = ([x["name"] for x in site_locs.get(site, [])] if how == "site" else [l["name"]] if how == "location"
                     else desk_locs(site) if how == "desk" else [])
            if plocs and role.get("with_management"):
                plocs += mg(site)
        for n in plocs:
            if n not in people[e]["locations"]:
                people[e]["locations"].append(n)
        return e

    for rname, role in R.items():
        if role["scope"] == "company" and conditions.get(role.get("when"), True):
            make(rname)

    def company_role(rname):
        role = R[rname]
        return [make(rname)] if conditions.get(role.get("when"), True) else []

    def resolve(target, l):
        """Emails for a routing target at location l; None when the target doesn't exist there."""
        s = l["site"]
        if target == "leader":
            if l["type"] == "home_office":
                return company_role(rb["home_office_leader"])
            return [make(P["leader"], l)]
        if target == "department_manager":
            if not dept_roles or not l["department"]:
                return resolve("leader", l)
            if has_desk(s) and dk(l["department"]) in desk.get("covers", []):
                return [make("desk_manager", l)]
            return [make("department_manager", l)]
        if R.get(target, {}).get("scope") == "desk":
            return [make(target, l)] if has_desk(s) else None
        if R.get(target, {}).get("scope") == "company":
            return company_role(target)
        return [make(target, l)]

    for l in locs:  # every site or team has its leader, even where no alert is routed to them
        if l["type"] in TEAM_TYPES:
            resolve("leader", l)
    for l in locs:
        if l["type"] == "management":
            continue
        for g in l["groups"]:
            rule = next(x for x in rb["routing"] if x["groups"] == "*" or g in x["groups"])
            got = [resolve(t, l) for t in rule["to"]]
            if any(x is None for x in got) and rule.get("otherwise"):
                got = [resolve(t, l) for t in rule["otherwise"]]
            for e in (e for x in got if x for e in x):
                routing.setdefault(e, {}).setdefault(l["name"], set()).add(g)
    return people, routing


def recipient_rows(routing):
    """{email: {loc: groups}} -> sheet rows, one per person and group set."""
    rows = []
    for e, by_loc in routing.items():
        inv = {}
        for loc, gs in by_loc.items():
            inv.setdefault(tuple(sorted(gs)), []).append(loc)
        for gs, ls in inv.items():
            rows.append({"email": e, "locations": ls, "groups": list(gs)})
    return rows


# ----------------------------------------------------------------------------- pricing
def _include(inc, ctx, counts):
    """Whether an optional line is in the quote, and why (None when the SE chose)."""
    chosen = (ctx["choices"] or {}).get(inc.get("choice"))
    if chosen is not None:
        return bool(chosen), None
    for a in inc.get("auto_any") or []:
        if a.get("need") and ctx["needs"].get(a["need"]):
            return True, a.get("reason")
        if a.get("line") and a["line"] in counts and counts[a["line"]]["qty"] >= int(D(a["at_least"])):
            return True, T(a.get("reason"), qty=counts[a["line"]]["qty"], at_least=a["at_least"])
    return False, inc.get("otherwise")


def price(pb, mode, ctx):
    """Lines, totals, minutes and notes from the price book's rules for one pricing mode."""
    md = pb["modes"][mode]
    tiers = [t["key"] for t in pb["tiers"]]
    lines, notes, counts, included, parts = [], [], {}, set(), []
    pool, minutes, extras = ZERO, None, []
    for spec in md["lines"]:
        c, counted, compare = spec["count"], None, None
        if "include" in spec:
            ok, why = _include(spec["include"], ctx, counts)
            if why:
                notes.append(why)
            if not ok:
                continue
        if "people" in c:
            ks = c["people"]
            qty = sum(n for k, n in ctx["people"].items() if ks == "all" or k in ks)
        elif "locations" in c:
            s = c["locations"]
            ls = [l for l in ctx["locations"] if l["type"] not in (s.get("exclude_types") or [])]
            counted = len(ls)
            d = s.get("distinct")
            if d and ctx["pattern"] in (d.get("patterns") or []):
                n = len({l.get(d["field"]) or l["name"] for l in ls})
                compare = len([l for l in ctx["locations"] if l["type"] not in (d.get("compare_exclude_types") or [])])
            else:
                n = counted
            qty = max(0, n - int(D(s.get("free", 0))))
        elif "fixed" in c:
            qty = int(D(c["fixed"]))
        elif c.get("overage"):
            if ctx["monthly"] is None:
                minutes = {"monthly": None, "pool": pool, "overage": None, "parts": parts}
                continue
            over = max(ZERO, D(ctx["monthly"]) - pool).to_integral_value(rounding=ROUND_HALF_UP)
            minutes = {"monthly": D(ctx["monthly"]), "pool": pool, "overage": over, "parts": parts}
            qty = int(over)
            if not qty:
                continue
        else:
            raise QuoteError(f"The price book's line {spec['key']} has a count ic doesn't know: update ic.")
        counts[spec["key"]] = {"qty": qty, "counted": counted}
        included.add(spec["key"])
        if spec.get("pool_per_unit") is not None:
            add = D(spec["pool_per_unit"]) * qty
            pool += add
            if qty:
                parts.append(f"{qty:,} {spec['unit'] if qty == 1 else spec['units']} × {num(spec['pool_per_unit'])}")
        if not qty and not spec.get("show_zero") and not c.get("overage"):
            continue
        lim = spec.get("on_request_over")
        on_req = lim is not None and qty > int(D(lim))
        msrp_u = D(spec["msrp"])
        whs_u = {t: (D(v) if v is not None else None) for t, v in ((t, (spec.get("wholesale") or {}).get(t)) for t in tiers)}
        line = {"key": spec["key"], "qty": qty, "counted": counted, "unit": spec["unit"], "spec": spec,
                "label": T(spec["line_text"], qty=f"{qty:,}", units=spec["unit"] if qty == 1 else spec["units"],
                           counted=counted, monthly=num(minutes["monthly"]) if minutes and minutes["monthly"] is not None
                           else "", pool=num(pool)),
                "on_request": on_req, "msrp_unit": msrp_u, "whs_unit": whs_u,
                "msrp": None if on_req else money(msrp_u * qty),
                "whs": {t: (None if on_req or u is None else money(u * qty)) for t, u in whs_u.items()}}
        if on_req:
            line["note"] = T(spec.get("on_request_note"), limit=lim)
        elif compare is not None and compare > qty and spec.get("distinct_note"):
            x = money(msrp_u * (compare - qty))
            extras.append({"key": spec["key"], "extra": x, "qty": qty, "counted": compare,
                           "note": T(spec["distinct_note"], qty=qty, counted=compare, extra=fmt(x)),
                           "customer_note": T(spec.get("customer_distinct_note"), qty=qty)})
        lines.append(line)
    priced = [l for l in lines if not l["on_request"]]
    tot = {"msrp": money(sum((l["msrp"] for l in priced), ZERO)), "complete": len(priced) == len(lines),
           "whs": {t: (money(sum((l["whs"][t] for l in priced), ZERO)) if all(l["whs"][t] is not None for l in priced)
                       else None) for t in tiers}}
    return {"lines": lines, "total": tot, "minutes": minutes, "notes": notes, "counts": counts,
            "included": included, "extras": extras}


# ----------------------------------------------------------------------------- the quote
def build(q):
    sch = schema()
    q = normalise(q, sch)
    pb, rb = price_book(), roles_book()
    mode = q["pricing"]
    if mode not in pb["modes"]:
        raise QuoteError(f"pricing: the price book has no {mode!r} pricing.")
    pat, why = recommend(q, rb)
    locs, std = locations(q, pat, rb)
    people_counts = {}
    for p in q["_people"].values():
        people_counts[p["license"]] = people_counts.get(p["license"], 0) + p["count"]
    ctx = {"people": people_counts, "locations": locs, "pattern": pat, "needs": q["needs"],
           "choices": q.get("choices") or {}, "monthly": q.get("monthly_minutes")}
    pr = price(pb, mode, ctx)
    people, routing = roles(q, pat, locs, std, rb)
    named = _named_people(q, locs, pb)
    notes = [pb["modes"][mode]["text"]["why"]] + list(why) + pr["notes"]
    if not std:
        notes.append(rb["text"]["no_standard_set"])
    if _get(q, "home_office", "present") and len(q["sites"]) == 1 and not q["teams"]:
        notes.append(rb["text"]["home_office_ignored"])
    if _get(q, "needs", "integrations"):
        notes.append(T(pb["text"]["integrations"], integrations=q["needs"]["integrations"]))
    ih = _company_products(pb["modes"][mode], pr["included"])["insights_hub"]
    configured = [l for l in locs if l["type"] != "management"]
    return {"q": q, "mode": mode, "pattern": pat, "insights_hub": ih, "locations": locs, "configured": len(configured),
            "lines": pr["lines"], "total": pr["total"], "minutes": pr["minutes"], "counts": pr["counts"],
            "included": pr["included"], "extras": pr["extras"], "notes": notes, "people": people,
            "routing": routing, "named": named, "std": std, "pb": pb, "rb": rb,
            "price_book": pb.get("version"), "schema": sch["version"], "date": dt.date.today().isoformat()}


def _company_products(md, included):
    out = {}
    for k, v in (md.get("company_products") or {}).items():
        out[k] = (v["line"] in included) if isinstance(v, dict) else bool(v)
    return out


def _named_people(q, locs, pb):
    """Named managers and users from the quote file -> people rows with their licence and locations."""
    dom = _slug(_prefix(q)) + PLACEHOLDER_DOMAIN
    out = []
    unknown = []
    for k, grp in q["_people"].items():
        for p in grp["named"]:
            first, last = p["first_name"].strip(), p["last_name"].strip()
            ls = []
            for t in p.get("teams") or []:
                tl = t.strip().lower()
                hit = [l["name"] for l in locs if l["type"] != "management" and tl in
                       {(l["site"] or "").lower(), (l["department"] or "").lower(), l["name"].lower(),
                        l["name"].lower().split(" - ", 1)[-1]}]
                if not hit:
                    unknown.append(f"people.{k}: {first} {last}: {t!r} is not a site, department or team in this quote.")
                ls += [n for n in hit if n not in ls]
            lic = pb["licenses"].get(grp["license"]) or {}
            out.append({"email": (p.get("email") or "").strip() or f"{_slug(first + '.' + last)}@{dom}",
                        "first_name": first, "last_name": last, "license": grp["license"], "locations": ls,
                        "call_access": lic.get("call_access", "own")})
    if unknown:
        raise QuoteError("The quote file needs fixing:\n  " + "\n  ".join(unknown))
    return out


# ----------------------------------------------------------------------------- outputs
def _sorted_people(r):
    order = r["rb"].get("order") or []
    rank = lambda p: (order.index(p["kind"]) if p["kind"] in order else len(order), p["email"])
    return sorted(r["people"].values(), key=rank)


def _join_locs(ls, r):
    allx = [l["name"] for l in r["locations"] if l["type"] != "management"]
    if len(ls) == len(allx) and len(ls) > 2:
        return "every location"
    return ", ".join(ls) if len(ls) <= 4 else f"{len(ls)} locations"


def _short(r):
    pre = _prefix(r["q"]) + " - "
    return lambda n: n[len(pre):] if n.startswith(pre) else n


def _routing_lines(r):
    sh, out = _short(r), []
    for p in _sorted_people(r):
        by = r["routing"].get(p["email"]) or {}
        if not by:
            continue
        inv = {}
        for loc, gs in by.items():
            for g in gs:
                inv.setdefault(g, []).append(sh(loc))
        out.append((p["label"], "; ".join(f"{g} at {_join_locs(ls, r)}" for g, ls in sorted(inv.items()))))
    return out


def _role_summary(r):
    """Customer view of the routing: one line per role title, sites folded together."""
    rb = r["rb"]
    by, n = {}, {}
    for p in _sorted_people(r):
        gs = set()
        for loc_gs in (r["routing"].get(p["email"]) or {}).values():
            gs |= loc_gs
        if not gs:
            continue
        by.setdefault(p["summary"], set()).update(gs)
        n[p["summary"]] = n.get(p["summary"], 0) + 1
    order = rb.get("summary_group_order") or []
    k = lambda g: (order.index(g) if g in order else len(order), g)
    suf = rb.get("summary_suffix") or {}
    per = suf.get("team") if r["pattern"] == "multi-department" else suf.get("site")
    return [(t + (per or "" if n[t] > 1 else ""), ", ".join(sorted(gs, key=k))) for t, gs in by.items()]


def _vars(r):
    """Every value the price book's text can use."""
    pb, md = r["pb"], r["pb"]["modes"][r["mode"]]
    mt = md["text"]
    v = {"date": r["date"], "pattern": pattern_name(r["pattern"], r["rb"]), "configured": r["configured"],
         "shape": r["rb"]["patterns"][r["pattern"]]["customer_shape"], "reports": ", ".join(pb.get("weekly_reports") or []),
         "placeholder": PLACEHOLDER_DOMAIN}
    sites = len({l["site"] for l in r["locations"] if l["type"] in TEAM_TYPES})
    v["sites_text"] = f", across {sites} sites" if sites > 1 else ""
    for spec in md["lines"]:
        c = r["counts"].get(spec["key"]) or {}
        v[f"{spec['key']}_msrp"] = fmt_rate(spec["msrp"])
        v[f"{spec['key']}_qty"] = c.get("qty", 0)
        if spec.get("pool_per_unit") is not None:
            v[f"{spec['key']}_pool"] = num(spec["pool_per_unit"])
        if "locations" in spec["count"] and "counted" not in v:
            v["counted"], v["billed"] = c.get("counted", 0), c.get("qty", 0)
            v["counted_n"] = f"{v['counted']:,} {spec['unit'] if v['counted'] == 1 else spec['units']}"
    m = r["minutes"] or {}
    v["pool"] = num(m.get("pool") or 0)
    v["pool_parts"] = " + ".join(m.get("parts") or []) or "0"
    v["monthly"] = num(m["monthly"]) if m.get("monthly") is not None else ""
    v["overage"] = num(m["overage"]) if m.get("overage") is not None else ""
    v["insights_hub_text"] = mt.get("insights_hub_text", "") if r["insights_hub"] else ""
    P = r["q"]["_people"]
    lic = pb["licenses"]
    v["people"] = sum(p["count"] for p in P.values())
    for k, p in P.items():
        v[k] = p["count"]
    roles_by_lic = {}
    for p in r["people"].values():
        if p.get("license"):
            roles_by_lic[p["license"]] = roles_by_lic.get(p["license"], 0) + 1
    for p in r["named"]:
        roles_by_lic[p["license"]] = roles_by_lic.get(p["license"], 0) + 1
    for k, p in P.items():
        v[f"sheet_{k}"] = roles_by_lic.get(p["license"], 0)
    v["sheet_people"] = len(r["people"]) + len(r["named"])
    v["license_counts"] = " · ".join(f"{lic.get(p['license'], {}).get('label', k)}: {p['count']:,}" for k, p in P.items())
    return v


def _tier_heads(r):
    return [t["label"] for t in r["pb"]["tiers"]]


def _price_table(r):
    tiers = [t["key"] for t in r["pb"]["tiers"]]
    ask = r["pb"]["text"]["on_request"]
    na = r["pb"]["text"]["not_listed"]
    out = ["| | MSRP | " + " | ".join(f"Wholesale, {h}" for h in _tier_heads(r)) + " |",
           "|---|---|" + "---|" * len(tiers)]
    for l in r["lines"]:
        m = fmt(l["msrp"]) if l["msrp"] is not None else ask
        ws_ = [fmt(l["whs"][t]) if l["whs"][t] is not None else (ask if l["on_request"] else na) for t in tiers]
        out.append(f"| {l['label']} | {m} | " + " | ".join(ws_) + " |")
    tot = r["total"]
    tail = "" if tot["complete"] else " + " + ", ".join(l["spec"]["label"] for l in r["lines"] if l["on_request"])
    tw = [f"**{fmt(tot['whs'][t])}{tail}**" if tot["whs"][t] is not None else na for t in tiers]
    out.append(f"| **Total per month** | **{fmt(tot['msrp'])}{tail}** | " + " | ".join(tw) + " |")
    return out


def render_md(r):
    q, sh, pb, rb = r["q"], _short(r), r["pb"], r["rb"]
    md = pb["modes"][r["mode"]]
    mt, v = md["text"], _vars(r)
    L = [f"# Quote: {q['prospect']['name']}", "",
         f"Prepared {r['date']} · price book {r['price_book']} · {pb['text']['se_only']}", "",
         "## Recommendation", "", f"- **Pattern:** {v['pattern']}", f"- **Packaging:** {T(mt['package'], **v)}",
         f"- **People:** {v['license_counts']}" if md.get("person_products_from_license") else f"- **People:** {v['people']:,}",
         f"- **{mt.get('teams_label', 'Teams')}:** {T(mt['teams_summary'], **v)}",
         f"- **Monthly minutes:** {v['monthly'] or 'not given'}", ""]
    L += ["Why:", ""] + [f"- {n}" for n in r["notes"] if n] + [""]
    L += ["## Estimate", ""] + _price_table(r) + [""]
    m = r["minutes"]
    if m is not None:
        L.append(f"- {T(mt['pool'], **v)}")
        L.append("- " + (T(mt["no_minutes"], **v) if m["monthly"] is None else
                         T(mt["minutes_over"], **v) if m["overage"] else T(mt["minutes_fit"], **v)))
    L.append(f"- {T(mt['wholesale'], **v)}")
    for l in r["lines"]:
        if l.get("note"):
            L.append(f"- {l['note']}")
    L += [f"- {x['note']}" for x in r["extras"]]
    if not v["people"]:
        L.append(f"- {mt['people_none']}")
    L.append("")
    L += ["## Configuration", "", "| Location | Site | Department | Kind | Alert rules | Billed |", "|---|---|---|---|---|---|"]
    kinds = dict(rb["location_kinds"])
    if rb["patterns"][r["pattern"]].get("department_roles"):
        kinds["team"] = kinds.get("department", kinds["team"])
    marks = pb["text"]["billed_marks"]
    spec = next((s["count"]["locations"] for s in md["lines"] if "locations" in s["count"]), {})
    free, seen, d = int(D(spec.get("free", 0))), set(), spec.get("distinct") or {}
    for l in r["locations"]:
        b = marks["none"]
        if l["type"] not in (spec.get("exclude_types") or []):
            key = l.get(d.get("field")) if r["pattern"] in (d.get("patterns") or []) else l["name"]
            if key in seen:
                b = marks["grouped"]
            elif free > 0:
                b, free = marks["included"], free - 1
            else:
                b = marks["billed"]
            seen.add(key)
        rules = "none" if l["type"] == "management" else str(l["rules"])
        L.append(f"| {l['name']} | {l['site'] or ''} | {l['department'] or ''} | {kinds[l['type']]} | {rules} | {b} |")
    L.append("")
    if r["routing"]:
        quiet = [g for g in rb.get("quiet_groups") or [] if g in (r["std"] or {}).get("groups", [])]
        L += ["### Who gets which alert (by role)", "", "| Role | Alert groups |", "|---|---|"]
        L += [f"| {a} | {b} |" for a, b in _routing_lines(r)]
        L += [""] + ([T(rb["text"]["quiet"], quiet=", ".join(quiet)), ""] if quiet else [])
    lic = pb["licenses"]
    show_lic = md.get("person_products_from_license")
    L += ["### Who sees which calls", "",
          "| Role | " + ("License | " if show_lic else "") + "Locations | Sees calls for |",
          "|---|" + ("---|" if show_lic else "") + "---|---|"]
    acc = {"location": "All lines at their locations", "own": "Own lines"}
    for p in _sorted_people(r) + r["named"]:
        label = p.get("label") or f"{p['first_name']} {p['last_name']}"
        ls = ("every location (admin)" if p.get("role") == "Admin" else
              _join_locs([sh(x) for x in p["locations"]], r) if p["locations"] else "every location")
        lc = (lic.get(p.get("license"), {}).get("label", "") + " | ") if show_lic else ""
        L.append(f"| {label} | {lc}{ls} | {acc[p['call_access']]} |")
    fr = rb["text"]["frontline_row"]
    fl = lic.get(rb["text"].get("frontline_license"), {}).get("label", "")
    L.append(f"| {fr[0]} | " + (fl + " | " if show_lic else "") +
             f"{fr[1]} | {fr[2]} |")
    L += ["", "## Before this becomes a company", ""]
    steps = list(pb["text"]["next_steps"]) + [pb["text"]["alert_email_off"], T(mt["sheet_vs_quote"], **v)]
    L += [f"{i}. {s}" for i, s in enumerate(steps, 1)]
    L += ["", f"Files: quote.json (inputs), quote.md (this), estimate.html (customer), the config sheet. "
          f"Quote schema {r['schema']}.", ""]
    return "\n".join(L)


def _pick(items, r):
    """Text items that are a string, or {text, when_line}: kept when that line has a quantity."""
    out = []
    for it in items or []:
        if isinstance(it, dict):
            if (r["counts"].get(it.get("when_line")) or {}).get("qty"):
                out.append(it["text"])
        else:
            out.append(it)
    return out


def render_html(r):
    q, pb, rb = r["q"], r["pb"], r["rb"]
    mt, v = pb["modes"][r["mode"]]["text"], _vars(r)
    if r["insights_hub"] and "customer_insights_hub" in mt:
        v["insights_hub_text"] = mt["customer_insights_hub"]
    part = q.get("partner") or {}
    E = _page.E
    sep = pb["text"]["customer_on_request"]
    rows = "".join(f"<tr><td>{E(l['label'])}</td><td class=n>{E(fmt_rate(l['msrp_unit']))}</td>"
                   f"<td class=n>{E(fmt(l['msrp'])) if l['msrp'] is not None else E(sep)}</td></tr>" for l in r["lines"])
    total = fmt(r["total"]["msrp"]) + ("" if r["total"]["complete"] else
                                       " + " + ", ".join(f"{l['spec']['label']} ({sep})" for l in r["lines"] if l["on_request"]))
    items = "".join(f"<li>{E(T(t, **v))}</li>" for t in _pick(mt.get("customer_includes"), r))
    summary = _role_summary(r)
    if summary:
        sub = "".join(f"<li><b>{E(a)}</b>: {E(b)}</li>" for a, b in summary)
        items += f"<li>{E(rb['text'].get('estimate_routing_intro', ''))}<ul class=sub>{sub}</ul></li>"
    groups = {g for x in r["routing"].values() for gs in x.values() for g in gs}
    for gl in rb["text"].get("estimate_group_lines") or []:
        if gl["group"] in groups:
            items += f"<li>{E(T(gl['text'], leader_title=rb['patterns'][r['pattern']]['leader_title']))}</li>"
    items += f"<li>{E(rb['patterns'][r['pattern']]['access_line'])}</li>"
    notes = [T(n, **v) for n in _pick(mt.get("customer_notes"), r)]
    notes += [x["customer_note"] for x in r["extras"] if x.get("customer_note")]
    m = r["minutes"]
    if m is not None:
        notes.append(T(mt["customer_no_minutes"] if m["monthly"] is None else mt["customer_minutes"], **v))
    title = f"Estimate for {q['prospect']['name']}"
    body = (_page.header(title, part.get("name"), r["date"]) +
            f"""<h2>Recommended setup</h2><ul>{items}</ul>
<h2>Monthly estimate</h2>
<table><tr><th></th><th class=n>Unit price</th><th class=n>Per month</th></tr>{rows}
<tr class=t><td>Total per month</td><td></td><td class=n>{E(total)}</td></tr></table>
<ul class=note>{''.join(f'<li>{E(n)}</li>' for n in notes)}</ul>
{_page.footer(part.get("contact"))}
""")
    return _page.document(title, part.get("color"), body)


# ----------------------------------------------------------------------------- config sheet
def sheet_data(r, cfg_schema):
    """Values for the config sheet, keyed like config-schema.json, using the sheet's own labels."""
    lab = lambda lst, v: next((k for k, x in cfg_schema["lists"][lst].items() if x == v), v)
    q, pb, rb = r["q"], r["pb"], r["rb"]
    md = pb["modes"][r["mode"]]
    lic = pb["licenses"]
    by_lic = bool(md.get("person_products_from_license"))
    admin = next(p for p in r["people"].values() if p["role"] == "Admin")
    yn = lambda b: "Yes" if b else "No"
    cp = _company_products(md, r["included"])
    co = {"company_name": q["prospect"]["name"], "vertical": lab("vertical", q["prospect"]["vertical"]),
          "pattern": lab("pattern", r["pattern"]), "health_information": yn(q["prospect"].get("health_information")),
          "time_zone": q["prospect"]["time_zone"], "phone_system": lab("phone_system", q["prospect"]["phone_system"]),
          "packaging": lab("packaging", md["sheet_packaging"]),
          **({"alert_set": lab("alert_set", "default")} if by_lic and "alert_set" in cfg_schema["lists"] else {}),
          "after_call": yn(cp.get("after_call")), "first_alert": yn(cp.get("first_alert")),
          "insights_hub": yn(cp.get("insights_hub")), "mfa": "Off", "admin_name": TBD, "admin_email": admin["email"],
          "notes": T(pb["text"]["sheet_notes"], date=r["date"], pattern=pattern_name(r["pattern"], rb),
                     packaging=lab("packaging", md["sheet_packaging"]), placeholder=PLACEHOLDER_DOMAIN)}
    locs = []
    for l in r["locations"]:
        a = l["address"] or {}
        row = {"location_name": l["name"], "site": l["site"], "department": l["department"],
               "location_type": lab("location_type", l["type"]),
               "street": a.get("street") or TBD, "city": a.get("city") or TBD, "state": a.get("state") or TBD,
               "zipcode": str(a.get("zipcode") or TBD)}
        locs.append({k: v for k, v in row.items() if v is not None})

    def products(license_key, ih_flag):
        if by_lic and license_key in lic:
            pr = lic[license_key]["products"]
            return {"after_call": yn(pr.get("after_call") and cp.get("after_call")),
                    "first_alert": yn(pr.get("first_alert") and cp.get("first_alert")),
                    "insights_hub": yn(pr.get("insights_hub") and ih_flag and cp.get("insights_hub"))}
        return {"insights_hub": yn(ih_flag and cp.get("insights_hub"))}

    people = []
    for p in _sorted_people(r):
        row = {"first_name": p["first_name"], "last_name": p["last_name"], "email": p["email"],
               "role": lab("role", "customer_admin" if p["role"] == "Admin" else "frontline_user"),
               "locations": "ALL" if p["role"] == "Admin" or not p["locations"] else "; ".join(p["locations"]),
               "call_access": lab("call_access", p["call_access"]), "alert_email": "No", "invite": "No",
               "notes": pb["text"]["person_note"], **products(p.get("license"), p["insights_hub"])}
        if by_lic and p.get("license"):
            row["license"] = lab("license", p["license"])
            row["company_reports"] = yn(p.get("company_reports"))
        people.append(row)
    for p in r["named"]:
        row = {"first_name": p["first_name"], "last_name": p["last_name"], "email": p["email"],
               "role": lab("role", "frontline_user"), "locations": "; ".join(p["locations"]) or "ALL",
               "call_access": lab("call_access", p["call_access"]), "alert_email": "No", "invite": "No",
               **products(p["license"], True)}
        if by_lic:
            row["license"] = lab("license", p["license"])
        people.append(row)
    weekly = set(rb.get("weekly_report_groups") or [])
    rec = []
    for x in recipient_rows(r["routing"]):
        p = r["people"].get(x["email"]) or {}
        rec.append({"email": x["email"], "locations": "; ".join(x["locations"]), "groups": "; ".join(x["groups"]),
                    "weekly_report": yn(p.get("weekly_report") and weekly & set(x["groups"]))})
    return {"Company": co, "Locations": locs, "Extensions": [], "People": people, "Alert recipients": rec,
            "Branding & sign-in": {"sso": "No"}}


def write_sheet(data, cfg_schema, template_path, out):
    from openpyxl import load_workbook
    wb = load_workbook(template_path)
    first = cfg_schema["data_starts_row"]
    for tab in cfg_schema["tabs"]:
        ws_ = wb[tab["name"]]
        vals = data.get(tab["name"])
        if tab["layout"] == "fields":
            for r_ in range(first, ws_.max_row + 1):
                k = ws_.cell(r_, 1).value
                if k in (vals or {}):
                    _put(ws_.cell(r_, VALUE_COL), vals[k])
        else:
            cols = {}
            for c in range(1, ws_.max_column + 1):
                h = ws_.cell(1, c)
                if h.comment and "key:" in h.comment.text:
                    cols[h.comment.text.split("key:", 1)[1].strip().split()[0]] = c
            for i, row in enumerate(vals or []):
                for k, v in row.items():
                    if k in cols:
                        _put(ws_.cell(first + i, cols[k]), v)
    wb.save(out)
    return out


def _put(cell, v):
    cell.value = v
    if isinstance(v, str) and v.startswith(("=", "+", "-", "@")):
        cell.data_type = "s"  # text, never a formula
