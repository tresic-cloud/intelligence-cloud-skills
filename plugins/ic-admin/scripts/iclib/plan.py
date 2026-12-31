"""Plans: desired state -> ordered operations against the live state.

Two diff modes:
- "sheet": the sheet says what it manages and nothing else is touched. Locations, users, rules and groups
  the sheet doesn't mention are listed as "left unchanged". People on the sheet get exactly the locations,
  products, alert email and groups the sheet gives them.
- "full": used by revert. The desired state is a snapshot and everything is brought back to it. Things
  created since are made inert (deactivated / disabled; deleted only with --delete-created).

Every operation names its targets by name (location, group, rule, email), never by id, so a plan can be read
by a person and re-resolved against the live state at apply time.
"""
import copy, json, pathlib
from . import state, sheet as _sheet

PRODUCT_FLAGS = [("after_call", "after-call-copilot"), ("first_alert", "first-alert-copilot"), ("insights_hub", "insights-hub")]
# A connection is created or restarted before any lines item and stopped after every lines release.
STAGE_ORDER = ["company", "locations", "groups", "setup", "rules", "users", "user_locations", "products",
               "alert_email_off", "members", "alert_email_on", "release_early", "disconnect_first", "connect", "lines",
               "leave", "disconnect", "enable", "invite", "retire", "record"]
STAGE_OF = {"build": ["company", "locations", "groups", "setup", "rules"],
            "users": ["users", "user_locations", "products", "alert_email_off", "members", "alert_email_on"],
            "connections": ["disconnect_first", "connect", "disconnect"],
            "lines": ["release_early", "lines", "leave"], "enable": ["enable"], "invite": ["invite"], "retire": ["retire"], "record": ["record"]}
LINE = r"\+?[0-9*#]{1,32}"  # an extension or a phone number, as the platform accepts it
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9])?"
DOMAIN = rf"{_LABEL}(?:\.{_LABEL})*"  # a phone-system domain: a name or a dotted name, no scheme, no path
CONNECTOR_TYPE = r"[a-z0-9_-]{1,40}"
LINE_KEYS = (("first_alert_lines", "first_alert", "First Alert"), ("insights_hub_lines", "insights_hub", "Insights Hub"))
MAX_WRITES, MAX_LOCATIONS = 200, 5
MONITOR_ALL, MONITOR_OP = "monitor_all_numbers", "location.ih_monitor_all"
KEY_ITEMS = ("connector.create", "connector.key")  # items that send a connection key typed with ic connector key
REDACTED = "[detail removed]"


class PlanError(Exception):
    pass


def bad_domain(d):
    """None when d is a phone-system domain, else why not."""
    import re
    if not isinstance(d, str) or not d or len(d) > 253 or not re.fullmatch(DOMAIN, d):
        return f"\"{d}\" isn't a phone-system domain (letters, digits, dots, hyphens; no https:// and no path)"
    return None


def bad_api_url(u):
    """None when u is an https address with a host (and at most a port and a path), else why not."""
    import re, urllib.parse
    if not isinstance(u, str) or not u or len(u) > 2048 or any(c.isspace() for c in u):
        return f"\"{u}\" isn't an API address"
    try:
        x = urllib.parse.urlsplit(u)
        x.port  # noqa: B018  an invalid port raises
    except ValueError:
        return f"\"{u}\" isn't an API address"
    if x.scheme != "https":
        return f"\"{u}\": the API address must start with https://"
    if x.username or x.password or "@" in x.netloc:
        return f"\"{u}\": the API address can't carry a user name or password"
    if x.query or x.fragment or "?" in u or "#" in u:
        return f"\"{u}\": the API address can't carry a query (?) or a fragment (#)"
    if not x.hostname or not re.fullmatch(DOMAIN, x.hostname) or "." not in x.hostname:
        return f"\"{u}\": the API address needs a host name"
    return None


# ----------------------------------------------------------------------------- helper files
def helper_path(rel):
    """Synced helper copy first, then the copy bundled with the skill."""
    from . import helpers
    p = helpers.cache_dir() / rel
    if p.exists() and helpers.usable():
        return p
    p = pathlib.Path(__file__).resolve().parents[2] / "helpers" / rel
    if p.exists():
        return p
    raise PlanError(f"Helper file {rel} is missing. Run: ic helpers sync")


def _vkey(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


def load_json_helper(rel):
    """The synced copy or the copy bundled with the skill, whichever carries the higher version."""
    from . import helpers
    best = None
    for p in (helpers.cache_dir() / rel, pathlib.Path(__file__).resolve().parents[2] / "helpers" / rel):
        if p.exists() and (helpers.usable() or helpers.cache_dir() not in p.parents):
            d = json.loads(p.read_text())
            if best is None or _vkey(d.get("version")) > _vkey(best.get("version")):
                best = d
    if best is None:
        raise PlanError(f"Helper file {rel} is missing. Run: ic helpers sync")
    return best


def default_set():
    """The default alert set (current packaging) and the Insights Hub access group name every plan uses."""
    return load_json_helper("alerts/default-set.json")


def access_group():
    return default_set()["access_group"]


def license_defs():
    return _sheet.license_defs(load_json_helper("pricing/price-book.json"))


def standard_sets():
    out = {}
    for rel in ("alerts/csp-msp-standard-set.json", "alerts/auto-dealer-standard-set.json"):
        s = load_json_helper(rel)
        out[s["vertical"]] = s
    return out


def department_key(std, department):
    """Department name -> the set's department key. Exact alias first; otherwise a known department or alias
    contained in the name as whole words ("North Service" -> service, "Main Reception" -> reception). Longer
    matches win, so "service cashier" beats "service"."""
    import re
    dep = (department or "").strip().lower()
    al = std.get("department_aliases") or {}
    if dep in al:
        return al[dep]
    known = _known_departments(std)
    if dep in known:
        return dep
    cands = {**{k: k for k in known}, **al}
    hits = [k for k in cands if re.search(r"(?<![a-z])" + re.escape(k) + r"(?![a-z])", dep)]
    return cands[max(hits, key=len)] if hits else dep


def rules_for(std, department, competitors):
    """The standard set as it applies to one location (department variants, company competitors).
    No department = one location for the whole site: every rule except the department-only ones."""
    dep = department_key(std, department)
    out = []
    for r in std["rules"]:
        only = r.get("departments_only")
        if not dep:
            if r.get("requires_department"):
                continue
        elif only and dep not in only:
            continue
        r2 = {k: copy.deepcopy(r[k]) for k in ("name", "group", "priority", "match_logic", "triggers")}
        drop = set((r.get("drop_keywords") or {}).get(dep) or [])
        for t in r2["triggers"]:
            kw = t["config"].get("keywords")
            if kw is None:
                continue
            kw = [k for k in kw if k not in drop]
            if r.get("add_company_competitors"):
                kw += [c.lower() for c in competitors or [] if c.lower() not in kw]
            t["config"]["keywords"] = kw
        out.append(r2)
    return out


# ----------------------------------------------------------------------------- desired state from intake
def _known_departments(std):
    known = set((std.get("department_aliases") or {}).values())
    for r in std["rules"]:
        known |= set(r.get("departments_only") or [])
        known |= set((r.get("drop_keywords") or {}).keys())
    return known


def desired_from_intake(d, sets, dflt=None, defs=None):
    """The desired state. Current packaging: licences, the default alert set and an optional industry set
    (_desired_current). Full products (and every intake without a packaging): as it has always been."""
    if d["company"].get("packaging") == "current":
        return _desired_current(d, sets, dflt or default_set(), defs if defs is not None else license_defs())
    ACCESS_GROUP = access_group()
    co, notes = d["company"], []
    products = [p for f, p in PRODUCT_FLAGS if co.get(f) == "Yes"]
    locs, users = {}, {}
    mgmt = set()
    for l in d["locations"]:
        n = l["location_name"]
        vert = l.get("vertical") or co["vertical"]
        ltype = l.get("location_type") or ("team" if l.get("department") else "site")
        is_mgmt = ltype == "management"
        dept = l.get("department") or ("home office" if ltype == "home_office" else None)
        if is_mgmt:
            mgmt.add(n)
        std = sets.get(vert)
        rules, groups = [], []
        if not is_mgmt and l.get("rules") != "none":
            if std:
                rules = rules_for(std, dept, co.get("competitors"))
                groups = [g for g in std["groups"] if any(r["group"] == g for r in rules)]
                if dept and department_key(std, dept) not in _known_departments(std):
                    notes.append(f"{n}: department \"{dept}\" isn't one the {std['name']} knows, so it gets only the "
                                 f"rules that run in every department.")
            else:
                notes.append(f"{n}: no standard alert set for this industry yet, so no alert rules.")
        if not is_mgmt and "insights-hub" in products:
            groups.append(ACCESS_GROUP)
        locs[n] = {
            "active": True, "street": l.get("street"), "city": l.get("city"), "state": l.get("state"),
            "zipcode": l.get("zipcode"), "country": l.get("country"),
            "support_contact_name": l.get("support_name"), "support_contact_email": l.get("support_email"),
            "support_contact_phone": l.get("support_phone"), "vertical": vert, "products": sorted(products),
            "management": is_mgmt, "location_type": ltype, "department": dept, "site": l.get("site"),
            "retire_rules": sorted({r["name"] for r in std["rules"]} - {r["name"] for r in rules})
                            if std and not is_mgmt and l.get("rules") != "none" else [],
            "quiet_groups": list((std or {}).get("quiet_groups") or []),
            "groups": groups, "rules": {r["name"]: {**{k: r[k] for k in ("priority", "match_logic", "triggers")},
                                                    "groups": [r["group"]], "enabled": True} for r in rules},
            "rule_set": f"{std['name']}@{std['version']}" if std and rules else None,
        }
    team = [n for n in locs if n not in mgmt]

    def person(email, first, last, role, plocs, prods, alert_email, groups, invite, kind="person"):
        admin = role == "customer_admin"
        return {"first_name": first, "last_name": last, "role": role, "active": True,
                "locations": [] if admin else sorted(plocs),
                "products": ({"company": sorted(prods)} if admin else {n: sorted(prods) for n in plocs}),
                "alert_email": alert_email, "groups": sorted(groups), "invite": invite, "kind": kind}

    rec = {}
    for r in d["alert_recipients"]:
        for n in r.get("locations") or []:
            for g in r.get("groups") or []:
                rec.setdefault(r["email"], set()).add((n, g))
    for p in d["people"]:
        prods = [k for f, k in PRODUCT_FLAGS if p.get(f) == "Yes" and k in products]
        groups = set(rec.get(p["email"], set()))
        if p.get("insights_hub") == "Yes" and "insights-hub" in products and p.get("role") != "customer_admin":
            groups |= {(n, ACCESS_GROUP) for n in p["locations"] if n in team}  # admins see the whole company already
        users[p["email"]] = person(p["email"], p["first_name"], p["last_name"], p.get("role") or "frontline_user",
                                   p.get("locations") or [], prods, p.get("alert_email") == "Yes",
                                   [list(x) for x in groups], p.get("invite") == "Yes")
    if co.get("data_login") == "Yes" and co.get("data_login_email"):
        e = co["data_login_email"]
        first, _, last = (co.get("data_login_name") or "Data Login").partition(" ")
        groups = [[n, g] for n in team for g in locs[n]["groups"]]
        users[e] = person(e, first, last or "-", "frontline_user", list(locs), products, False, groups, True, kind="data_login")
        notes.append(f"Partner data login {e}: every location, number and alert group, alert email off, "
                     f"approved by {co.get('approved_by')} on {co.get('approved_on')}.")
    company = {"name": co["company_name"], "code": co.get("company_code"), "mfa": co.get("mfa") == "On",
               "products": sorted(products), "contact_name": co.get("admin_name"),
               "contact_email": co.get("admin_email"), "contact_phone": co.get("admin_phone"), "active": True}
    return {"company": company, "locations": locs, "users": users, "notes": notes,
            "health_information": co.get("health_information") == "Yes"}


def _same_rule(a, b):
    return a["match_logic"] == b["match_logic"] and state.norm_triggers(a["triggers"]) == state.norm_triggers(b["triggers"])


def location_entry(l, company_vertical, products, dflt, up=None, competitors=None, notes=None):
    """One location of the current packaging, from its sheet row (or an ic change add-team): a team gets the default
    set's rules and groups (an industry set adds its rules by department); a Management location gets no rules and
    the company reports group."""
    notes = notes if notes is not None else []
    base_rules = dflt["rules"]
    alert_groups = [r["group"] for r in base_rules]
    rep = dflt.get("company_reports") or {}
    reports_type, reports_groups = rep.get("location_type"), list(rep.get("groups") or [])
    n = l["location_name"]
    ltype = l.get("location_type") or ("team" if l.get("department") else "site")
    is_mgmt = ltype == "management"
    dept = l.get("department") or ("home office" if ltype == "home_office" else None)
    rules, groups, retire, mgr_groups = [], [], [], []
    if is_mgmt:
        groups = list(reports_groups) if ltype == reports_type else []
    else:
        if l.get("rules") == "none":
            groups = [g for g in dflt["groups"] if g not in alert_groups]
        else:
            rules = [copy.deepcopy(r) for r in base_rules]
            groups = list(dflt["groups"])
            if up:
                mine = rules_for(up, dept, competitors)
                added = [r for r in mine if not any(_same_rule(r, b) or r["name"] == b["name"] for b in base_rules)]
                rules += added
                groups += [g for g in up["groups"] if g not in groups and any(r["group"] == g for r in added)]
                retire = sorted({r["name"] for r in up["rules"]} - {r["name"] for r in added})
                if dept and department_key(up, dept) not in _known_departments(up):
                    notes.append(f"{n}: department \"{dept}\" isn't one the {up['name']} knows, so it gets only "
                                 f"the rules that run in every department.")
        mgr_groups = [g for g in groups if g in dflt.get("manager_groups", []) or g not in dflt["groups"]]
    rule_set = None
    if rules:
        rule_set = f"{dflt['name']}@{dflt['version']}"
        if up and len(rules) > len(base_rules):
            rule_set += f" + {up['name']}@{up['version']}"
    out = {
        "active": True, "street": l.get("street"), "city": l.get("city"), "state": l.get("state"),
        "zipcode": l.get("zipcode"), "country": l.get("country"),
        "support_contact_name": l.get("support_name"), "support_contact_email": l.get("support_email"),
        "support_contact_phone": l.get("support_phone"), "vertical": l.get("vertical") or company_vertical,
        "products": sorted(products), "management": is_mgmt, "location_type": ltype, "department": dept,
        "site": l.get("site"), "retire_rules": retire, "quiet_groups": list((up or {}).get("quiet_groups") or []),
        "groups": groups, "manager_groups": mgr_groups,
        "rules": {r["name"]: {**{k: r[k] for k in ("priority", "match_logic", "triggers")},
                              "groups": [r["group"]], "enabled": True} for r in rules},
        "rule_set": rule_set,
    }
    ag = dflt.get("access_group")
    if not is_mgmt and ag in groups and "insights-hub" in products:
        out["insights_hub_groups"] = [ag]  # the group Insights Hub is opened to at this team
    return out


def license_access(e, lic, teams, m, locs, products, top=(), reports_groups=(), in_reports=False):
    """What a licence gives one person: (errors, {locations, products, groups} or None). teams and m are the
    person's teams and Management locations; locs the desired locations (their groups decide the memberships)."""
    lp = lic.get("plan") or {}
    prod_of = dict(PRODUCT_FLAGS)
    if lp.get("needs_team") and not teams:
        return [f"{e}: a {lic['label']} with no team."], None
    at = set(lp.get("products_at") or [])
    needs_m = "management" in at or lp.get("own_line") == "management"
    if needs_m and not m:
        return [f"{e}: a {lic['label']} needs a Management location for their teams."], None
    errors = []
    want = sorted(prod_of[k] for k, on in (lic.get("products") or {}).items() if on and prod_of.get(k) in products)
    missing = [k for k, on in (lic.get("products") or {}).items() if on and prod_of.get(k) not in products]
    if missing:
        errors.append(f"{e}: a {lic['label']} needs {', '.join(_sheet.PRODUCT_LABELS.get(k, k) for k in missing)} "
                      f"on for the company.")
    mg = list(m) if needs_m else []
    if in_reports:
        mg += [n for n in top if n not in mg]
    plocs = list(teams) + mg
    prods = {n: (want if ("team" in at if n in teams else "management" in at) else []) for n in plocs}
    groups = set()
    for kind, where in (("team", teams), ("management", mg)):
        ga = (lp.get("groups_at") or {}).get(kind) or []
        for n in where:
            gs = locs[n]["manager_groups"] if ga == "manager_groups" else [g for g in ga if g in locs[n]["groups"]]
            groups |= {(n, g) for g in gs}
    if in_reports:
        groups |= {(n, g) for n in top for g in reports_groups}
    return errors, {"locations": sorted(plocs), "products": {n: sorted(v) for n, v in prods.items()},
                    "groups": sorted([list(x) for x in groups])}


def _desired_current(d, sets, dflt, defs):
    """Current packaging. Every User holds a licence; the licence's 'plan' (price book) says where its products are
    on, which groups it joins and where its own line goes. Every team gets the default set's rules and groups; an
    industry set (Company 'Alert set') adds its rules by department on top. Management locations get no rules and the
    company reports group. Errors stop the plan before any API call."""
    co, notes, errors = d["company"], [], []
    products = [p for f, p in PRODUCT_FLAGS if co.get(f) == "Yes"]
    prod_of = dict(PRODUCT_FLAGS)  # sheet flag -> product key
    up_key = co.get("alert_set") or "default"
    up = None
    if up_key != "default":
        up = sets.get(up_key)
        if not up:
            raise PlanError(f"Alert set {up_key} has no helper file. Run: ic helpers sync")
    base_rules = dflt["rules"]
    alert_groups = [r["group"] for r in base_rules]
    rep = dflt.get("company_reports") or {}
    reports_type, reports_groups = rep.get("location_type"), list(rep.get("groups") or [])
    locs, users, mgmt = {}, {}, set()
    for l in d["locations"]:
        n = l["location_name"]
        locs[n] = location_entry(l, co["vertical"], products, dflt, up, co.get("competitors"), notes)
        if locs[n]["management"]:
            mgmt.add(n)
    team_names = sorted(n for n in locs if n not in mgmt)
    reports_locs = [n for n in sorted(mgmt) if locs[n]["groups"]]
    top = [n for n in reports_locs if not locs[n]["site"]] or reports_locs  # the company-level one(s)

    def lic_of(p):
        return _sheet.license_key(p.get("license"), defs)
    # company-wide reports: exactly the people with Company reports = Yes (People tab); Alert recipients play no part
    reports_people = set()
    for p in d["people"]:
        if p.get("company_reports") != "Yes":
            continue
        key = lic_of(p)
        if p.get("role") == "customer_admin" or not key or not ((defs[key].get("plan") or {}).get("company_reports")):
            errors.append(f"{p['email']}: Company reports is for Managers.")
        else:
            reports_people.add(p["email"])
    if reports_people and not top:
        errors.append("Company-wide weekly reports need a Management location.")
    for p in d["people"]:
        e, role = p["email"], p.get("role") or "frontline_user"
        base = {"first_name": p["first_name"], "last_name": p["last_name"], "role": role, "active": True,
                "alert_email": p.get("alert_email") == "Yes", "invite": p.get("invite") == "Yes", "kind": "person"}
        if role == "customer_admin":  # admins manage the whole company and hold no licence
            prods = [k for f, k in PRODUCT_FLAGS if p.get(f) == "Yes" and k in products]
            users[e] = {**base, "locations": [], "products": {"company": sorted(prods)}, "groups": []}
            continue
        key = lic_of(p)
        if not key:
            errors.append(f"{e}: no License. On Current packaging every User holds one."); continue
        teams, m = _sheet.person_scope(p.get("locations") or [], d["locations"])
        errs, acc = license_access(e, defs[key], teams, m, locs, products, top, reports_groups, e in reports_people)
        errors += errs
        if acc is None:
            continue
        users[e] = {**base, "license": key, **acc}
    if errors:
        raise PlanError("The sheet can't be planned on Current packaging:\n  " + "\n  ".join(errors))
    if co.get("data_login") == "Yes" and co.get("data_login_email"):
        e = co["data_login_email"]
        first, _, last = (co.get("data_login_name") or "Data Login").partition(" ")
        users[e] = {"first_name": first, "last_name": last or "-", "role": "frontline_user", "active": True,
                    "locations": sorted(locs), "products": {n: sorted(products) for n in locs}, "alert_email": False,
                    "groups": sorted([n, g] for n in team_names for g in locs[n]["groups"]), "invite": True,
                    "kind": "data_login"}
        notes.append(f"Partner data login {e}: every location, number and alert group, alert email off, "
                     f"approved by {co.get('approved_by')} on {co.get('approved_on')}.")
    company = {"name": co["company_name"], "code": co.get("company_code"), "mfa": co.get("mfa") == "On",
               "products": sorted(products), "contact_name": co.get("admin_name"),
               "contact_email": co.get("admin_email"), "contact_phone": co.get("admin_phone"), "active": True}
    return {"company": company, "locations": locs, "users": users, "notes": notes,
            "health_information": co.get("health_information") == "Yes",
            "packaging": "current", "alert_set": up_key, "reports_groups": reports_groups}


def _codes_item(desired, live):
    todo = codes_by_hand(desired, live)
    return [{"item": "Sign-in codes (MFA)", "detail": todo + ("" if live.get("company") else ", once the company exists"),
             "why": "An API key can't change this setting. Do it before people are told to sign in."}] if todo else []


def manual_items(d, lines=None):
    """What the sheet asks for that ic doesn't do yet: listed in the plan, never silently dropped. lines: on the
    current packaging, the sheet's lines as lines.plan_sheet planned them; the ones it doesn't map are listed."""
    out = []
    current = d["company"].get("packaging") == "current"
    if current and lines is not None:
        from . import lines as _lines
        out += _lines.not_planned_items(lines)
    mon = [e for e in d["extensions"] if e.get("monitor") == "Yes"]
    if mon and lines is None:
        by = {}
        for e in mon:
            by.setdefault(e["location_name"], []).append(e["extension"])
        out.append({"item": "Phone system connection and monitored lines",
                    "detail": f"{len(mon)} lines on {len(by)} locations: " +
                              "; ".join(f"{k}: {', '.join(v)}" for k, v in sorted(by.items())),
                    "why": "Needs the phone system's API key, which never goes in the sheet. Lines, Insights Hub "
                           "lines and who sees which calls are set when the phone system is connected."})
    if current and lines is None:
        defs = license_defs()
        lines = {}
        for x in d["extensions"]:
            if x.get("user_email"):
                lines.setdefault(x["user_email"].lower(), []).append(x)
        parts = []
        for p in d["people"]:
            key = _sheet.license_key(p.get("license"), defs)
            if p.get("role") == "customer_admin" or not key:
                continue
            own = (defs[key].get("plan") or {}).get("own_line")
            teams, m = _sheet.person_scope(p.get("locations") or [], d["locations"])
            cands = m if own == "management" else teams
            mine = lines.get(p["email"]) or []
            if not mine:
                parts.append(f"{p['email']} ({defs[key]['label']}): no line on the Extensions tab")
                continue
            for x in mine:
                at = x["location_name"] if x["location_name"] in cands else (cands[0] if cands else x["location_name"])
                parts.append(f"{p['email']} ({defs[key]['label']}): line {x['extension']} on the phone-system "
                             f"connection of {at}")
        if parts:
            out.append({"item": "Own lines by License", "detail": "; ".join(parts),
                        "why": "Add each line to that location's connection and map it to the person by hand in the "
                               "Admin UI: ic doesn't map lines yet. Users' lines go on their team, Managers' "
                               "lines on the Management location."})
    if not current and any(r.get("weekly_report") == "Yes" for r in d["alert_recipients"]):
        out.append({"item": "Weekly report readers",
                    "detail": ", ".join(sorted({r["email"] for r in d["alert_recipients"] if r.get("weekly_report") == "Yes"})),
                    "why": "Set up in the Admin UI (Single sign-on) or by your Tresic contact."})
    b = d.get("branding") or {}
    if any(b.get(k) for k in ("custom_domain", "email_sender_name", "email_sender_address", "logo", "brand_color", "user_support")) \
            or b.get("sso") == "Yes":
        out.append({"item": "Branding and sign-in", "detail": ", ".join(k for k, v in b.items() if v and k != "notes"),
                    "why": "Set in the Admin UI (Whitelabeling) or by your Tresic contact."})
    if any(p.get("sign_in") == "sso" for p in d["people"]):
        out.append({"item": "Single sign-on users", "detail": ", ".join(p["email"] for p in d["people"] if p.get("sign_in") == "sso"),
                    "why": "Invited as password users until single sign-on is set up for the company."})
    return out


# ----------------------------------------------------------------------------- diff
def user_groups(m):
    """email -> sorted [[loc, group]] derived from location group members (for models pulled from live)."""
    out = {}
    for n, l in m["locations"].items():
        for g, mem in (l.get("groups") or {}).items():
            for e in mem:
                out.setdefault(e, []).append([n, g])
    return {e: sorted(v) for e, v in out.items()}


def codes_by_hand(desired, live):
    """What to do in the Admin UI when the sign-in codes (MFA) setting should differ from what it is, or None. No API
    key may change it. A new company starts with codes on."""
    want = (desired.get("company") or {}).get("mfa")
    now = live["company"].get("mfa") if live.get("company") else True
    if want is None or bool(want) == bool(now):
        return None
    return f"Turn sign-in codes {'on' if want else 'off'} for the company in the Admin UI"


def diff(desired, live, mode="sheet", delete_created=False, actions=()):
    """Returns (ops, leftovers). live is a model (state.model). actions: items that are no difference between the
    desired and the live state (a connection's key update, which no read can show). They are planned only when a
    change asks for them, so verify, a re-plan and revert, which diff the state alone, never plan them again."""
    ops, left, orphans = [], [], []

    def op(stage, kind, label, loc=None, user=None, **data):
        ops.append({"stage": stage, "kind": kind, "label": label, "loc": loc, "user": user, **data})

    dc, lc = desired.get("company"), live.get("company")
    # company (sign-in codes are never an item: an API key can't change them; see codes_by_hand)
    if dc and not lc:
        op("company", "company.create", f"Create company {dc['name']}", company=dc)
    elif dc and lc:
        f = {k: dc[k] for k in ("name", "code", "products", "contact_name", "contact_phone")
             if dc.get(k) is not None and dc[k] != lc.get(k)}
        if f:
            op("company", "company.patch", "Company: " + ", ".join(f), fields=f,
               before={k: lc.get(k) for k in f}, after=f)
        if dc.get("active") and not lc.get("active"):
            op("company", "company.activate", "Reactivate company", active=True)
    elif not dc and lc and mode == "full" and lc.get("active"):
        op("retire", "company.activate", "Deactivate company (it didn't exist in the snapshot)", active=False)

    D, L = desired["locations"], live["locations"]
    # locations
    for n, dl in D.items():
        ll = L.get(n)
        fields = {k: dl[k] for k in ("street", "city", "state", "zipcode", "country", "support_contact_name",
                                     "support_contact_email", "support_contact_phone", "vertical", "products")
                  if dl.get(k) not in (None, "")}
        if not ll:
            op("locations", "location.create", f"Create location {n}", loc=n, fields=fields)
            continue
        ch = {k: v for k, v in fields.items() if v != ll.get(k)}
        if ch:
            op("locations", "location.patch", f"{n}: " + ", ".join(ch), loc=n, fields=ch,
               before={k: ll.get(k) for k in ch}, after=ch)
        if dl.get("active", True) != ll.get("active"):
            op("locations" if dl.get("active", True) else "retire", "location.activate",
               f"{'Reactivate' if dl.get('active', True) else 'Deactivate'} location {n}", loc=n, active=dl.get("active", True))
    for n, ll in L.items():
        if n not in D:
            if mode == "full" and ll.get("active"):
                op("retire", "location.activate", f"Deactivate location {n} (not in the snapshot)", loc=n, active=False)
            elif mode == "sheet":
                left.append(f"Location {n} ({'active' if ll.get('active') else 'inactive'})")
    # Insights Hub "monitor all numbers": always off, at every location, in every mode (never switched on)
    for n, ll in L.items():
        if ll.get(MONITOR_ALL) is True:
            op("locations", MONITOR_OP, f"{n}: Insights Hub monitor all numbers off", loc=n, on=False,
               before={MONITOR_ALL: True}, after={MONITOR_ALL: False})

    # groups (existence)
    for n, dl in D.items():
        lg = (L.get(n) or {}).get("groups") or {}
        dg = dl["groups"] if isinstance(dl["groups"], list) else list(dl["groups"])
        for g in dg:
            if g not in lg:
                op("groups", "group.create", f"{n}: create group {g}", loc=n, group=g)
        for g in lg:
            if g not in dg:
                if mode == "full":
                    if delete_created:
                        op("retire", "group.delete", f"{n}: delete group {g} (not in the snapshot)", loc=n, group=g)
                elif n in D and not D[n].get("management") and L[n].get("active"):
                    left.append(f"{n}: group {g}")

    # rules
    for n, dl in D.items():
        lr = (L.get(n) or {}).get("rules") or {}
        for rn, r in dl["rules"].items():
            want = {"priority": r["priority"], "match_logic": r["match_logic"],
                    "triggers": state.norm_triggers(r["triggers"]), "groups": sorted(r["groups"])}
            cur = lr.get(rn)
            if not cur:
                recreate = mode == "full"
                op("rules", "rule.create", f"{n}: create rule {rn} (disabled)", loc=n, name=rn,
                   rule={**r, "enabled": False})
                if r.get("enabled") and not recreate:
                    op("enable", "rule.enabled", f"{n}: enable {rn}", loc=n, name=rn, enabled=True)
                continue
            have = {k: cur[k] for k in want}
            if have != want:
                what = [k for k in want if want[k] != have[k]]
                if "groups" in what and cur.get("enabled"):
                    lg_ = (L.get(n) or {}).get("groups") or {}
                    had = any(lg_.get(g) for g in have["groups"])
                    will = any(_members_after(desired, live, mode, n, g) for g in want["groups"])
                    if had and not will:
                        orphans.append(f"{n}: {rn} moves from {', '.join(have['groups'])} to {', '.join(want['groups'])}, "
                                       f"which has nobody in it. Add its recipients on the Alert recipients tab first, "
                                       f"or its alerts reach no one by email.")
                op("rules", "rule.patch", f"{n}: update rule {rn} ({', '.join(what)})", loc=n, name=rn,
                   rule={**r, "enabled": cur["enabled"]}, before={k: _short(have[k]) for k in what},
                   after={k: _short(want[k]) for k in what})
            if bool(r.get("enabled")) != cur["enabled"]:
                op("enable" if r.get("enabled") else "retire", "rule.enabled",
                   f"{n}: {'enable' if r.get('enabled') else 'disable'} {rn}", loc=n, name=rn, enabled=bool(r.get("enabled")))
        for rn, cur in lr.items():
            if rn in dl["rules"]:
                continue
            if mode == "full":
                if delete_created:
                    op("retire", "rule.delete", f"{n}: delete rule {rn} (not in the snapshot)", loc=n, name=rn)
                elif cur["enabled"]:
                    op("retire", "rule.enabled", f"{n}: disable rule {rn} (not in the snapshot)", loc=n, name=rn, enabled=False)
            elif dl.get("management") and cur["enabled"]:
                op("retire", "rule.enabled", f"{n}: disable {rn} (Management locations have no alert rules)",
                   loc=n, name=rn, enabled=False)
            elif rn in (dl.get("retire_rules") or []) and cur["enabled"]:
                op("retire", "rule.enabled", f"{n}: disable {rn} (not part of this department's alert set; kept, not deleted)",
                   loc=n, name=rn, enabled=False)
            else:
                left.append(f"{n}: rule {rn} ({'on' if cur['enabled'] else 'off'})")

    # Insights Hub access and lines: only where the desired state names them
    for n, dl in D.items():
        ll = L.get(n) or {}
        if "insights_hub_groups" in dl:
            have = sorted(ll.get("insights_hub_groups") or [])
            want = sorted(set(dl["insights_hub_groups"]) | (set(have) if mode == "sheet" else set()))
            if want != have:
                op("setup", "location.ih_groups", f"{n}: Insights Hub access for {', '.join(want) or 'no group'}",
                   loc=n, groups=want, before=have)
        for key, prod, label in LINE_KEYS:
            if key in dl:
                want, have = norm_lines(dl[key]), norm_lines(ll.get(key))
                if want != have:
                    op("lines", "location.lines", f"{n}: {label} lines {line_count(have)} -> {line_count(want)}",
                       loc=n, product=prod, lines=want, before=have)

    # phone-system connections: only where the desired state names them. Created, stopped or restarted, never deleted.
    # A connection's status moves by itself while it starts, so only "stopped or not" is compared.
    for n, dl in D.items():
        if "connectors" not in dl or (mode == "full" and (n not in L or not dl.get("active", True))):
            continue
        lc = (L.get(n) or {}).get("connectors") or {}
        for c, x in dl["connectors"].items():
            cur = lc.get(c)
            what = f"{c} at {n} ({x.get('type') or (cur or {}).get('type')}, domain {x.get('domain') or (cur or {}).get('domain') or 'unknown'})"
            if cur is None:
                if mode != "full" and not x.get("stopped"):
                    op("connect", "connector.create", f"Create phone-system connection {c} at {n} (API address "
                       f"{x.get('api_url')}, domain {x.get('domain')}, type {x.get('type')})", loc=n, name=c,
                       api_url=x.get("api_url"), type=x.get("type"), domain=x.get("domain"))
            elif bool(x.get("stopped")) != bool(cur.get("stopped")):
                dom = x.get("domain") or cur.get("domain")
                if x.get("stopped"):
                    op("disconnect", "connector.stop", f"Stop phone-system connection {what}", loc=n, name=c, domain=dom)
                else:
                    op("connect", "connector.start", f"Restart phone-system connection {what}", loc=n, name=c, domain=dom)
        if mode == "full":
            for c, cur in lc.items():
                if c not in dl["connectors"] and not cur.get("stopped"):
                    op("disconnect", "connector.stop", f"Stop phone-system connection {c} at {n} ({cur.get('type')}, "
                       f"domain {cur.get('domain') or 'unknown'}; not in the snapshot)", loc=n, name=c,
                       domain=cur.get("domain"))
    if mode == "full":  # a location created since the snapshot: its lists released, its connections stopped, before
        for n, ll in L.items():  # it is deactivated
            if n in D or not ll.get("active"):
                continue
            for key, prod, label in LINE_KEYS:
                have = norm_lines(ll.get(key))
                if have:
                    op("lines", "location.lines", f"{n}: {label} lines {line_count(have)} -> 0 (not in the snapshot)",
                       loc=n, product=prod, lines={}, before=have)
            for c, cur in (ll.get("connectors") or {}).items():
                if not cur.get("stopped"):
                    op("disconnect", "connector.stop", f"Stop phone-system connection {c} at {n} ({cur.get('type')}, "
                       f"domain {cur.get('domain') or 'unknown'}; its location is not in the snapshot)", loc=n, name=c,
                       domain=cur.get("domain"))

    # users
    DU, LU = desired["users"], live["users"]
    lgroups = user_groups(live)
    dgroups = {e: sorted(map(list, u["groups"])) for e, u in DU.items() if "groups" in u}
    if mode == "full":
        dgroups = user_groups(desired)
    managed = set(DU) | (set(LU) if mode == "full" else set())
    primary = (dc or {}).get("contact_email") if dc and not lc else None
    for e, u in DU.items():
        lu = had = LU.get(e)
        if not lu:
            if e == primary:
                pass  # created with the company
            else:
                # creating a person always emails the invitation, whatever the request asks for: so it is never sent a
                # second time, and a plan that didn't want one says so (validate, side effects)
                wanted = bool(u.get("invite") or (u.get("invite_after") and u.get("active", True)))
                op("users", "user.create", f"Create user {e} ({_role(u['role'])}); an invitation email goes out",
                   user=e, info={**u, "invite": wanted})
            lu = {"active": True, "locations": u["locations"] if e != primary else [], "products": {},
                  "alert_email": None, "role": u["role"]}
        else:
            if u.get("active", True) != lu["active"]:
                op("users" if u.get("active", True) else "retire", "user.activate",
                   f"{'Reactivate' if u.get('active', True) else 'Deactivate'} user {e}", user=e, active=u.get("active", True))
            if u["role"] != lu["role"]:
                left.append(f"User {e}: role is {_role(lu['role'])}, the sheet says {_role(u['role'])} (role changes are not made by ic)")
        if "lines" in u:  # a deactivated person's leftover lines are cleared too
            want, have = norm_lines(u["lines"]), norm_lines((had or {}).get("lines"))
            if want != have:
                op("lines", "user.lines", f"{e}: lines {line_count(have)} -> {line_count(want)}", user=e, lines=want,
                   before=have)
        if had and u.get("invite_after") and u.get("active", True) and had.get("invited") and not had.get("invitation_sent"):
            op("invite", "user.invite", f"Send invitation to {e}", user=e)  # never sent one yet
        if not u.get("active", True):
            continue
        target = sorted(set(u["locations"]) | ({x for x in lu["locations"] if x not in D} if mode == "sheet" else set()))
        before = sorted(lu["locations"])
        if u["role"] != "customer_admin" and target != before:
            if "lines" in u and set(before) - set(target):
                # as the proven sequence does it: join the new locations first, leave the old ones once lines moved
                if set(target) - set(before):
                    mid = sorted(set(before) | set(target))
                    op("user_locations", "user.locations", f"{e}: locations {len(before)} -> {len(mid)}",
                       user=e, locations=mid, before=before)
                    before = mid
                op("leave", "user.locations", f"{e}: locations {len(before)} -> {len(target)}",
                   user=e, locations=target, before=before)
            else:
                op("user_locations", "user.locations", f"{e}: locations {len(lu['locations'])} -> {len(target)}",
                   user=e, locations=target, before=sorted(lu["locations"]))
        for scope, want in (u.get("products") or {}).items():
            have = set((lu.get("products") or {}).get(scope) or [])
            for p in sorted(set(want) - have):
                op("products", "user.product", f"{e}: {p} on at {scope}", user=e, loc=None if scope == "company" else scope,
                   scope=scope, product=p, on=True)
            for p in sorted(have - set(want)):
                op("products", "user.product", f"{e}: {p} off at {scope}", user=e, loc=None if scope == "company" else scope,
                   scope=scope, product=p, on=False)
        ae = u.get("alert_email")
        if ae is not None and ae != lu.get("alert_email") and not (ae and lu.get("alert_email") is None):
            if u["role"] == "customer_admin" and not u["locations"]:
                left.append(f"{e}: alert email {'on' if ae else 'off'} (admins with no location: set it in the app)")
            else:
                op("alert_email_off" if not ae else "alert_email_on", "user.alert_email",
                   f"{e}: alert email {'on' if ae else 'off'}", user=e, on=ae)
    if mode == "full":
        for e, lu in LU.items():
            if e not in DU and lu["active"]:
                if norm_lines(lu.get("lines")):  # a line sits on one connection only: free it for its old holder
                    op("lines", "user.lines", f"{e}: lines {line_count(norm_lines(lu['lines']))} -> 0 (not in the snapshot)",
                       user=e, lines={}, before=norm_lines(lu["lines"]))
                op("retire", "user.activate", f"Deactivate user {e} (not in the snapshot)", user=e, active=False)
    else:
        # lines of people the sheet doesn't list, which follow a line the sheet maps (lines.plan_sheet)
        lo = (desired.get("lines_only") or {}).get("people") or {}
        for e, lu in LU.items():
            if e not in DU and e not in lo:
                left.append(f"User {e} ({_role(lu['role'])}, {'active' if lu['active'] else 'deactivated'})")
        for e, ln in sorted(lo.items()):
            want, have = norm_lines(ln), norm_lines((LU.get(e) or {}).get("lines"))
            if want != have:
                op("lines", "user.lines", f"{e}: lines {line_count(have)} -> {line_count(want)} ({FOLLOWS})", user=e,
                   lines=want, before=have, note=FOLLOWS)

    # group membership (people the plan manages only)
    pairs = {tuple(x) for e in managed for x in dgroups.get(e, [])} | \
            {tuple(x) for e in managed for x in lgroups.get(e, [])}
    for n, g in sorted(pairs):
        if mode == "sheet" and n not in D:
            continue  # a location the sheet doesn't mention: memberships there are left as they are
        have = set(((L.get(n) or {}).get("groups") or {}).get(g) or [])
        want = {e for e in managed if [n, g] in dgroups.get(e, [])}
        add, rem = sorted(want - have), sorted((have & managed) - want)
        if mode == "full" and delete_created and g not in ((D.get(n) or {}).get("groups") or {}):
            continue  # the group itself is deleted
        if add or rem:
            op("members", "group.members", f"{n} / {g}: " + ", ".join(
                ([f"+{len(add)}"] if add else []) + ([f"-{len(rem)}"] if rem else [])),
               loc=n, group=g, add=add, remove=rem)
    for a in actions:
        if a["kind"] != "connector.key":
            raise PlanError(f"Unknown action {a['kind']}.")
        op("connect", "connector.key", key_label(a), loc=a["loc"], name=a["name"], api_url=a.get("api_url"),
           domain=a.get("domain"), stopped=bool(a.get("stopped")))
    _release_first(ops)
    if mode == "full":
        _stop_before_start(ops)
    if orphans:
        ops.append({"stage": "record", "kind": "check.orphans", "label": "Recipients needed before apply",
                    "loc": None, "user": None, "problems": orphans})
    if desired.get("line_errors"):
        ops.append({"stage": "record", "kind": "check.lines", "label": "Lines to sort out before apply",
                    "loc": None, "user": None, "problems": list(desired["line_errors"])})
    ops.sort(key=_op_key)
    for i, o in enumerate(ops, 1):
        o["n"] = i
    return ops, left


RETIRE_ORDER = ["rule.enabled", "rule.delete", "group.delete", "user.activate", "location.activate", "company.activate"]


def _op_key(o):
    """The order ops are applied in: by stage; within retire by kind; within lines releases first (_line_order)."""
    return (STAGE_ORDER.index(o["stage"]),
            RETIRE_ORDER.index(o["kind"]) if o["stage"] == "retire" and o["kind"] in RETIRE_ORDER else
            _line_order(o) if o["stage"] in ("lines", "release_early") else 0)


def key_label(a):
    """The label of a connection's key update: what is sent with the key, and whether the connection stays stopped."""
    also = [x for x in (a.get("api_url") and f"API address {a['api_url']}", a.get("domain") and f"domain {a['domain']}") if x]
    return (f"Update the API key of phone-system connection {a['name']} at {a['loc']}"
            + (f" (with {_and(also)})" if also else "") + ("; it stays stopped" if a.get("stopped") else ""))


def _stop_before_start(ops):
    """A revert that restarts one connection and stops another of the same phone-system domain stops that one first:
    its lines are released (stage release_early), then it is stopped (disconnect_first), then the other is restarted
    and its lines mapped. A lines item that both releases from such a connection and maps elsewhere is split."""
    starts = {(o.get("domain") or "").lower() for o in ops if o["kind"] == "connector.start" and o.get("domain")}
    early = {f"{o['loc']} / {o['name']}" for o in ops
             if o["kind"] == "connector.stop" and (o.get("domain") or "").lower() in starts}
    if not early:
        return
    for o in ops:
        if o["kind"] == "connector.stop" and f"{o['loc']} / {o['name']}" in early:
            o["stage"] = "disconnect_first"
    for o in list(ops):
        if o["kind"] not in LINE_OPS or o["stage"] != "lines":
            continue
        b, a = o.get("before") or {}, o["lines"]
        rel = norm_lines({k: (v if k not in early else [x for x in v if x in (a.get(k) or [])]) for k, v in b.items()})
        if rel == norm_lines(b):
            continue
        if norm_lines(a) == rel:
            o["stage"] = "release_early"
            continue
        who = o["user"] or o["loc"]
        ops.insert(ops.index(o), {**o, "stage": "release_early", "lines": rel, "before": b,
                                  "label": f"{who}: lines {line_count(b)} -> {line_count(rel)} (released before a "
                                           f"connection of the same domain restarts)"})
        o["before"] = rel
        o["label"] = f"{who}: lines {line_count(rel)} -> {line_count(a)}"


def connection_clashes(desired, live, ops):
    """Locations where the plan would leave two running connections of one phone-system domain (a revert is refused
    on them rather than left to the platform to refuse)."""
    out = []
    for n, ll in live["locations"].items():
        run = {}
        for c, cur in (ll.get("connectors") or {}).items():
            st = [o["kind"] for o in ops if o["kind"] in ("connector.start", "connector.stop") and o["loc"] == n and o["name"] == c]
            on = (st[-1] == "connector.start") if st else not cur.get("stopped")
            if on and cur.get("domain"):
                run.setdefault(cur["domain"].lower(), []).append(c)
        out += [f"{n} would have {len(cs)} running connections for {d} ({', '.join(sorted(cs))}); a location has one "
                f"running connection per phone-system domain. Stop one of them first (ic change ... stop-connection), "
                f"then revert again." for d, cs in sorted(run.items()) if len(cs) > 1]
    return out


def _release_first(ops):
    """A line that moves between connections (it is on one connection before and another after, for anyone) is taken
    off every old place before it is mapped on the new one. Each lines op that both removes such a line and adds
    lines is split: first a release (what it keeps of before), then the rest from there."""
    where = {}
    for o in ops:
        if o["kind"] in LINE_OPS:
            for m in (o.get("before") or {}, o["lines"]):
                for k, v in m.items():
                    for x in v:
                        where.setdefault(x, set()).add(k)
    moved = {x for x, ks in where.items() if len(ks) > 1}
    for o in list(ops):
        if o["kind"] not in LINE_OPS:
            continue
        b, a = o.get("before") or {}, o["lines"]
        removed = {x for k, v in b.items() for x in v if x not in (a.get(k) or [])}
        added = any(x not in (b.get(k) or []) for k, v in a.items() for x in v)
        if not (removed & moved and added):
            continue
        keep = norm_lines({k: [x for x in v if x in (a.get(k) or [])] for k, v in b.items()})
        ops.insert(ops.index(o), {**o, "lines": keep, "before": b,
                                  "label": _line_label(o, f"{line_count(b)} -> {line_count(keep)}", "release before the move")})
        o["before"] = keep
        o["label"] = _line_label(o, f"{line_count(keep)} -> {line_count(a)}")


def norm_lines(x):
    """{connector key: lines} with empty entries dropped and lines sorted, as plans compare them."""
    return {k: sorted({str(n) for n in v}) for k, v in sorted((x or {}).items()) if v}


def line_count(x):
    return sum(len(v) for v in (x or {}).values())


def _line_order(o):
    """A line is released from its old holders before it is mapped elsewhere: one line sits on one connection
    across everyone on the same phone-system domain. Removals first (people, then First Alert / Insights Hub),
    then people's other changes, then the locations' other changes."""
    removes_only = all(set(v) <= set((o.get("before") or {}).get(k) or []) for k, v in o["lines"].items())
    if o["kind"] == "user.lines":
        return 0 if removes_only else 2
    return 1 if removes_only else 3


def _members_after(desired, live, mode, n, g):
    """Who will be in group g at location n once the plan is applied."""
    lgm = set((((live["locations"].get(n) or {}).get("groups") or {}).get(g)) or [])
    if mode == "full":
        return {e for e, x in user_groups(desired).items() if [n, g] in x}
    managed = set(desired["users"])
    want = {e for e, u in desired["users"].items() if [n, g] in [list(x) for x in u.get("groups") or []]}
    return (lgm - managed) | want


def _role(r):
    return {"customer_admin": "Admin", "frontline_user": "User"}.get(r, r)


def _short(v):
    if isinstance(v, list) and v and isinstance(v[0], dict):
        kw = sum(len((t.get("config") or {}).get("keywords") or []) for t in v)
        return f"{len(v)} trigger(s), {kw} phrase(s)"
    return v


# ----------------------------------------------------------------------------- batches
def batches(ops, desired):
    writes = len([o for o in ops if not o["kind"].startswith(("record.", "check."))])
    locs = {o["loc"] for o in ops if o.get("loc")}
    if writes <= MAX_WRITES and len(locs) <= MAX_LOCATIONS:
        return {"all": [o["n"] for o in ops]}, None
    team = [n for n, l in desired["locations"].items() if not l.get("management") and n in locs]
    pilot = team[0] if team else sorted(locs)[0]
    users_at_pilot = {e for e, u in desired["users"].items() if pilot in u.get("locations", []) or u["role"] == "customer_admin"}
    first = []
    for o in ops:
        if o["kind"].startswith("company.") or o.get("loc") == pilot or \
                (o.get("loc") is None and o.get("user") in users_at_pilot) or o["kind"] == "user.create" and o["user"] in users_at_pilot:
            first.append(o["n"])
    if any(o["kind"] in LINE_OPS for o in ops):
        first = _pilot_lines(ops, pilot, first)
    # someone in the pilot stage who also joins a location created only in the rest stage joins it there (and leaves
    # what they leave after that)
    later = {o["loc"] for o in ops if o["kind"] == "location.create" and o["loc"] != pilot}
    nxt = max(o["n"] for o in ops) + 1
    for o in [o for o in ops if o["kind"] == "user.locations" and o["stage"] == "user_locations" and o["n"] in first]:
        if set(o["locations"]) & later:
            part = sorted(x for x in o["locations"] if x not in later)
            ops.append({**o, "locations": o["locations"], "before": part, "n": nxt,
                        "label": f"{o['user']}: locations {len(part)} -> {len(o['locations'])} (created in the rest stage)"})
            o.update(locations=part, label=f"{o['user']}: locations {len(o.get('before') or [])} -> {len(part)}")
            leave = {x["n"] for x in ops if x["kind"] == "user.locations" and x["stage"] == "leave" and x["user"] == o["user"]}
            first = [n for n in first if n not in leave]
            nxt += 1
    rest = [o["n"] for o in ops if o["n"] not in first]
    # New people created in the pilot stage get only the pilot's locations then; the rest stage adds the others.
    nxt = max(o["n"] for o in ops) + 1
    for o in [o for o in ops if o["kind"] == "user.create" and o["n"] in first]:
        u = o["info"]
        if u["role"] != "customer_admin" and set(u["locations"]) - {pilot}:
            ops.append({"stage": "user_locations", "kind": "user.locations", "label": f"{o['user']}: all {len(u['locations'])} locations",
                        "loc": None, "user": o["user"], "locations": sorted(u["locations"]), "before": [pilot], "n": nxt})
            rest.insert(0, nxt); nxt += 1
    rest.sort(key=lambda n: (STAGE_ORDER.index(next(o for o in ops if o["n"] == n)["stage"]), n))
    return {"pilot": first, "rest": rest}, pilot


def _pilot_lines(ops, pilot, first):
    """Staged sheet plans: each holder's lines (a person, or a location's First Alert or Insights Hub lines) go from
    their live state to a pilot state in the pilot stage, and from there to the planned state in the rest stage, each
    stage written as whole replacements made from those states (never by splitting the planned items). The pilot state
    is the planned lines on the pilot location's connections, and elsewhere what the holder has now, less any line the
    pilot maps (a line is released before it is mapped, across stages as within one). A line leaving the pilot
    location for another location stays on the pilot location's connection (holders and lists) until the rest stage
    moves it, so it is never left uncaptured between the stages. Within a stage a line that moves
    is released first. Someone who still has lines to change in the rest stage leaves locations in the rest stage. Ops
    are renumbered; returns the pilot stage's op numbers, in the order they are applied."""
    at_pilot = lambda k: k.split(" / ", 1)[0] == pilot
    holder = lambda o: ("u", o["user"]) if o["kind"] == "user.lines" else ("l", o["loc"], o["product"])
    chains = {}
    for o in ops:
        if o["kind"] in LINE_OPS:
            chains.setdefault(holder(o), []).append(o)
    start = {h: norm_lines(c[0].get("before")) for h, c in chains.items()}
    end = {h: norm_lines(c[-1]["lines"]) for h, c in chains.items()}
    mapped = {x for h in chains for k, v in end[h].items() if at_pilot(k) for x in v if x not in (start[h].get(k) or [])}
    # a line leaving the pilot location for another one stays where it is until the rest stage maps it there
    leaving = {x for h in chains for k, v in end[h].items() if not at_pilot(k) for x in v
               if x not in (start[h].get(k) or [])} & \
              {x for h in chains for k, v in start[h].items() if at_pilot(k) for x in v} - mapped
    mid = {h: norm_lines({k: sorted(set(end[h].get(k) or []) | {x for x in start[h].get(k) or [] if x in leaving})
                          if at_pilot(k) else
                          [x for x in start[h].get(k) or [] if x in (end[h].get(k) or []) or x not in mapped]
                          for k in set(start[h]) | set(end[h])}) for h in chains}

    def stage(frm, to, why):
        out = []
        for h, c in chains.items():
            if frm[h] != to[h]:
                o = {k: v for k, v in c[-1].items() if k not in ("n", "label")}
                o.update(before=frm[h], lines=to[h])
                o["label"] = _line_label(o, f"{line_count(frm[h])} -> {line_count(to[h])}", why(h))
                out.append(o)
        _release_first(out)
        return sorted(out, key=_op_key)
    pil = stage(start, mid, lambda h: "at the pilot location first" if mid[h] != end[h] else None)
    rst = stage(mid, end, lambda h: None)
    late = {h[1] for h in chains if h[0] == "u" and mid[h] != end[h]}
    at = next(i for i, o in enumerate(ops) if o["kind"] in LINE_OPS)
    keep = [o for o in ops if o["kind"] not in LINE_OPS]
    pick = {id(o) for o in keep if o["n"] in first and not (o["stage"] == "leave" and o["user"] in late)}
    pick |= {id(o) for o in pil}
    head = {id(o) for o in ops[:at]}
    ops[:] = [o for o in keep if id(o) in head] + pil + rst + [o for o in keep if id(o) not in head]
    for i, o in enumerate(ops, 1):
        o["n"] = i
    return [o["n"] for o in sorted((o for o in ops if id(o) in pick), key=lambda o: (_op_key(o), o["n"]))]


# ----------------------------------------------------------------------------- plan.md
def render_md(p):
    ops = p["ops"]
    by = {}
    for o in ops:
        by[o["kind"]] = by.get(o["kind"], 0) + 1
    L = [f"# Plan: {p['company_name']}", "",
         f"{p['created_at']} · source {p['source']} · {len(ops)} change(s) · mode {p['mode']}", "",
         "Nothing has changed yet. Review this, then apply with `ic apply` (a dry run until `--apply`).", ""]
    if p.get("batches") and len(p["batches"]) > 1:
        L += [f"**Staged:** pilot location **{p['pilot']}** first ({len(p['batches']['pilot'])} changes), "
              f"then the rest ({len(p['batches']['rest'])}). Check the pilot before applying the rest.", ""]
    L += ["## Summary", "", "| Change | Count |", "|---|---|"]
    names = {"company.create": "Create company", "company.patch": "Company settings", "company.activate": "Company (de)activate",
             "location.create": "Create location", "location.patch": "Location settings", "location.activate": "Location (de)activate",
             "group.create": "Create alert group", "group.delete": "Delete alert group", "group.members": "Alert group members",
             "rule.create": "Create alert rule (disabled)", "rule.patch": "Update alert rule", "rule.enabled": "Enable / disable rule",
             "rule.delete": "Delete alert rule", "user.create": "Create user", "user.activate": "User (de)activate",
             "user.locations": "User locations", "user.product": "User product", "user.alert_email": "User alert email",
             "record.health": "Workspace record", MONITOR_OP: "Insights Hub: monitor all numbers off",
             "location.ih_groups": "Insights Hub access", "location.lines": "First Alert / Insights Hub lines",
             "user.lines": "Person's lines", "user.invite": "Send invitation",
             "connector.create": "Create phone-system connection", "connector.stop": "Stop phone-system connection",
             "connector.start": "Restart phone-system connection", "check.lines": "Lines to sort out before apply",
             "connector.key": "Update a connection's API key"}
    for k, v in by.items():
        L.append(f"| {names.get(k, k)} | {v} |")
    if p.get("kind") == "change":
        L += change_md(p)
    elif p["desired"].get("packaging") == "current":
        L += current_md(p)
    if p.get("locations_after"):
        L += ["", "## Locations: before → after", "",
              "| Location | Active | Groups | Rules (on/total) | Alert set |", "|---|---|---|---|---|"]
        for n, a in p["locations_after"].items():
            b = p["locations_before"].get(n)
            bt = lambda x, k: "-" if not x else x[k]
            L.append(f"| {n}{' (Management)' if a.get('management') else ''} | {bt(b, 'active')} → {a['active']} | "
                     f"{bt(b, 'groups')} → {a['groups']} | {bt(b, 'rules')} → {a['rules']} | {a.get('rule_set') or '-'} |")
    if p.get("users_after"):
        L += ["", "## People: before → after", "",
              "| Person | Role | Locations | Products | Alert email | Alert groups |", "|---|---|---|---|---|---|"]
        for e, a in p["users_after"].items():
            b = p["users_before"].get(e)
            f = lambda k: (f"{b[k]} → {a[k]}" if b and b[k] != a[k] else str(a[k])) if b else f"new: {a[k]}"
            L.append(f"| {e} | {f('role')} | {f('locations')} | {f('products')} | {f('alert_email')} | {f('groups')} |")
    L += ["", "## Changes, in order", ""]
    stage = None
    for o in ops:
        st = next(k for k, v in STAGE_OF.items() if o["stage"] in v)
        if st != stage:
            stage = st
            L += ["", f"### {st}", ""]
        extra = ""
        if o.get("before") is not None and o["kind"] in ("company.patch", "location.patch", "rule.patch"):
            extra = f" — before {json.dumps(o['before'], ensure_ascii=False)}, after {json.dumps(o['after'], ensure_ascii=False)}"
        elif o["kind"] in ("location.lines", "user.lines", "location.ih_groups"):
            after = o["groups"] if o["kind"] == "location.ih_groups" else o["lines"]
            extra = f" — before {json.dumps(o['before'], ensure_ascii=False)}, after {json.dumps(after, ensure_ascii=False)}"
        L.append(f"{o['n']}. {o['label']}{extra}")
        if o["kind"] in KEY_ITEMS:
            L.append(f"   - {key_line(p['company_name'], o)}")
    if p.get("side_effects"):
        L += ["", "## Side effects", ""] + [f"- {s}" for s in p["side_effects"]]
    if p.get("manual"):
        L += ["", "## Not done by this plan", ""] + [f"- **{m['item']}:** {m['detail']}. {m['why']}" for m in p["manual"]]
    if p.get("left"):
        L += ["", "## Left unchanged", ""] + [f"- {x}" for x in p["left"]]
    if p.get("notes"):
        L += ["", "## Notes", ""] + [f"- {x}" for x in p["notes"]]
    L += ["", f"Live state hash at planning: `{p['before_hash'][:16]}`. `ic apply` refuses if it has changed.",
          f"Helpers: {', '.join(p.get('helpers') or []) or '-'}"]
    return "\n".join(L) + "\n"


def key_line(company, o):
    """One line on whether the key of a key item (a new connection, a key update) is ready. Never the key."""
    from . import connkey
    if o.get("key_ready"):
        return (f"Key: in this machine's keychain when this plan was made. It is usable for {connkey.TTL // 60} minutes "
                f"from when it was typed; if that has passed, ic apply --apply asks for it again.")
    return (f"Key: not in the keychain yet. Before ic apply --apply, run: "
            f"`{connkey.command(company, o['loc'], o['name'])}` (it is usable for {connkey.TTL // 60} minutes).")


PRODUCT_NAMES = {"after-call-copilot": "After Call", "first-alert-copilot": "First Alert", "insights-hub": "Insights Hub"}


def _and(xs):
    xs = list(xs)
    return ", ".join(xs[:-1]) + " and " + xs[-1] if len(xs) > 1 else (xs[0] if xs else "")


def _when(r):
    """A rule's triggers in words, from the rule itself."""
    parts = []
    for t in r["triggers"]:
        c = t.get("config") or {}
        if t["trigger_type"] == "keyword_match":
            parts.append(f"one of {len(c.get('keywords') or [])} phrases")
        elif t["trigger_type"] == "sentiment":
            parts.append(f"sentiment {'below' if c.get('operator') == 'lt' else c.get('operator')} {c.get('threshold')}")
        else:
            parts.append(t["trigger_type"].replace("_", " "))
    return (" and " if r.get("match_logic") == "all" else " or ").join(parts)


def license_lines(defs, company_products):
    """What each licence gives, in words, from its definition."""
    where = {"team": "each of their teams", "management": "the Management location"}
    out = []
    for v in defs.values():
        lp = v.get("plan") or {}
        prods = [PRODUCT_NAMES.get(k2, k2) for f, k2 in PRODUCT_FLAGS if (v.get("products") or {}).get(f)
                 and k2 in company_products]
        ga = (lp.get("groups_at") or {}).get("team")
        grp = "in every alert group at their teams" if ga == "manager_groups" else \
              (f"in {_and(ga)} at their teams" if ga else
               "in no alert group" + (", so they see an alert only when it is assigned to them"
                                      if (v.get("products") or {}).get("first_alert") else ""))
        out.append(f"- **{v['label']}:** {_and(prods)} at {_and(where[x] for x in lp.get('products_at') or [] if x in where)}; "
                   f"{grp}; own line on {where.get(lp.get('own_line'), 'their team').replace('each of their teams', 'their team')}.")
    return out


def current_md(p):
    D = p["desired"]
    defs = p.get("licenses") or {}
    locs, users = D["locations"], D["users"]
    teams = [n for n, l in locs.items() if not l.get("management")]
    mgmt = [n for n, l in locs.items() if l.get("management")]
    lab = lambda k: (defs.get(k) or {}).get("label", k)
    L = ["", "## Licenses", "", "Every User holds a License. Products and alert groups follow it:", ""]
    L += license_lines(defs, D["company"]["products"])
    admins = [e for e, u in users.items() if u["role"] == "customer_admin"]
    if admins:
        L.append(f"- **Admins** ({', '.join(admins)}) manage the whole company and hold no License.")
    keys = [k for k in defs]
    rp = sorted(e for e, u in users.items() if any(n in mgmt and g in (D.get("reports_groups") or [])
                                                   for n, g in u.get("groups") or []))
    L += ["", "Company-wide weekly reports: " + (", ".join(rp) if rp else "nobody (Company reports = Yes on a "
                                                                       "Manager adds them)") + "."]
    L += ["", "| Team | " + " | ".join(lab(k) + "s" for k in keys) + " |", "|---|" + "---|" * len(keys)]
    for n in teams:
        cells = []
        for k in keys:
            who = sorted(e for e, u in users.items() if u.get("license") == k and n in u["locations"])
            cells.append(", ".join(who) or "-")
        L.append(f"| {n} | " + " | ".join(cells) + " |")
    on = sorted(e for e, u in users.items() if u.get("alert_email"))
    L += ["", "Alert email is off for everyone" + (f" except {', '.join(on)}." if on else ".")]
    sl = p.get("sheet_lines")
    if sl is not None:
        L += ["", "## Lines", "",
              "A line on the Extensions tab is mapped where its location has one running phone-system connection: to "
              "its owner, to the team's First Alert and Insights Hub lines and to everyone who holds the team's lines "
              "(its managers, and any integration user or data login). A Manager's own line goes on the "
              "Management location. A row that would give a User a second line on their team's connection is "
              "refused: replace the line with `ic change … line --old <line> --new <line>` first. A line is released only when a row this plan "
              "maps moves it to another person or connection; a team line another owner still has stays on the "
              "team's lists and with its holders. Nothing else is released: a line whose row was removed, is not "
              "monitored or isn't mapped by this plan stays where it is (see Left unchanged), and lines at a "
              "location that isn't on the sheet are never touched. To remove a line, use "
              f"`ic change \"{D['company']['name']}\" line --email <person> --old <line>` or the Admin UI: the "
              "person sees no calls on it afterwards, and a User left with no line sees no calls until one is "
              "mapped."]
        if sl["planned"]:
            L += ["", "| Person | License | Line | Connection |", "|---|---|---|---|"]
            L += [f"| {x['who']} | {lab(x['license'])} | {x['line']} | {x['connection']} |" for x in sl["planned"]]
        else:
            L += ["", "No line is mapped by this plan."]
        if sl["not_planned"] or sl["without_line"]:
            L += ["", "Lines this plan doesn't map are listed under Not done by this plan, with what to do."]
    L += ["", "## Alerts at each team", ""]
    sig = {}
    for n in teams:
        rs = locs[n]["rules"]
        key = json.dumps([[rn, r["priority"], _when(r), r["groups"]] for rn, r in rs.items()])
        sig.setdefault(key, []).append(n)
    for key, ns in sig.items():
        rows = json.loads(key)
        L += [f"**{'Every team' if len(ns) == len(teams) and len(teams) > 1 else _and(ns)}**" +
              (f" ({len(ns)})" if len(ns) > 1 else "") + ":", ""]
        if not rows:
            L += ["No alert rules.", ""]
            continue
        L += ["| Alert | Priority | When | Group |", "|---|---|---|---|"]
        L += [f"| {rn} | {pr} | {w} | {', '.join(g)} |" for rn, pr, w, g in rows] + [""]
    for n in mgmt:
        gs = locs[n]["groups"]
        mem = {g: sorted(e for e, u in users.items() if [n, g] in [list(x) for x in u.get("groups") or []]) for g in gs}
        L.append(f"**{n}** (Management): no alert rules." + "".join(
            f" {g}: {', '.join(mem[g]) or 'nobody yet'}." for g in gs))
    if p.get("licenses_live"):
        ppl = [x for x in p["licenses_live"] if x.get("kind") != "data_login"]
        bad = [x for x in ppl if not x["license"]]
        L += ["", "## People on the company now", "",
              f"{len(ppl) - len(bad)} of {len(ppl)} people match a License."]
        if bad:
            L += [""] + [f"- {x['email']}: not a recognised License ({x['reason']})" for x in bad]
    return L


def change_md(p):
    """What a change plan does to the people and locations it changes."""
    D, defs = p["desired"], p.get("licenses") or {}
    ch = p.get("changed") or {}
    L = []
    if ch.get("people"):
        L += ["", "## People this change touches", "", "| Person | License after | Locations | Lines |", "|---|---|---|---|"]
        for e in ch["people"]:
            u = D["users"][e]
            lab = (defs.get(u.get("license")) or {}).get("label") or ("integration" if u.get("integration") else "not recognised")
            st = "" if u.get("active", True) else " (deactivated)"
            L.append(f"| {e}{st} | {lab} | {', '.join(u.get('locations') or []) or '-'} | "
                     f"{'; '.join(f'{k}: ' + ', '.join(v) for k, v in (u.get('lines') or {}).items()) or '-'} |")
    if ch.get("locations"):
        L += ["", "Locations this change touches: " + ", ".join(ch["locations"]) + "."]
    return L


def derive_licenses(m, desired, defs, dflt):
    """Each active live User's licence, from what they hold now: [{email, license, reason}]. A person matches a
    licence when their products, teams, Management locations and group memberships are exactly what the licence's
    plan gives; otherwise license is None and reason names what differs from the closest licence."""
    D = (desired or {}).get("locations") or {}
    du = (desired or {}).get("users") or {}
    reports = set(((dflt or {}).get("company_reports") or {}).get("groups") or [])
    # Only groups of the alert sets the customer is on count: the default set's, plus an industry set's when the sheet
    # asks for it (desired locations carry the groups the plan builds). Leftover or customer-made groups are ignored.
    base_mgr = set((dflt or {}).get("manager_groups") or [])
    known_all = set((dflt or {}).get("groups") or []) | {g for l in D.values() for g in l.get("groups") or []}

    def required(n):
        return set(D[n].get("manager_groups") or []) if n in D and "manager_groups" in D[n] else base_mgr

    def known(n):
        return set(D[n].get("groups") or []) | set((dflt or {}).get("groups") or []) if n in D else known_all

    def is_mgmt(n):
        if n in D:
            return bool(D[n].get("management"))
        return not ((m["locations"].get(n) or {}).get("rules"))  # not on the sheet: no rules = Management
    ug = user_groups(m)
    out = []
    for e, u in sorted(m["users"].items()):
        if not u.get("active") or u["role"] == "customer_admin":
            continue
        if (du.get(e) or {}).get("kind") == "data_login":
            out.append({"email": e, "license": None, "kind": "data_login", "reason": "partner data login"}); continue
        teams = [n for n in u["locations"] if not is_mgmt(n)]
        mg = [n for n in u["locations"] if is_mgmt(n)]
        have_g = {}
        for n, g in ug.get(e, []):
            have_g.setdefault(n, set()).add(g)
        best = None
        for k, v in defs.items():
            lp = v.get("plan") or {}
            at = set(lp.get("products_at") or [])
            want = [sorted(k2 for f, k2 in PRODUCT_FLAGS if x.get(f))
                    for x in (v.get("products") or {}, *(lp.get("also_matches") or []))]
            miss = []
            if lp.get("needs_team") and not teams:
                miss.append("no team")
            for kind, where in (("team", teams), ("management", mg)):
                ga = (lp.get("groups_at") or {}).get(kind) or []
                for n in where:
                    if kind not in at:
                        miss.append(f"on {n}")
                        continue
                    hp = sorted((u.get("products") or {}).get(n) or [])
                    if kind in at and hp not in want:
                        miss.append(f"{n}: {', '.join(PRODUCT_NAMES.get(x, x) for x in hp) or 'no products'}")
                    lg = set((m["locations"].get(n) or {}).get("groups") or {})
                    exp = (required(n) if ga == "manager_groups" else set(ga)) & lg
                    got = (have_g.get(n, set()) & known(n)) - (reports if kind == "management" else set())
                    if got - exp:
                        miss.append(f"{n}: in {', '.join(sorted(got - exp))}")
                    if exp - got:
                        miss.append(f"{n}: not in {', '.join(sorted(exp - got))}")
            if best is None or len(miss) < len(best[1]):
                best = (k, miss)
        if best and not best[1]:
            out.append({"email": e, "license": best[0], "reason": ""})
        else:
            lab = (defs.get(best[0]) or {}).get("label", best[0]) if best else "-"
            out.append({"email": e, "license": None,
                        "reason": f"closest is {lab}: " + "; ".join(best[1][:3]) + ("; …" if len(best[1]) > 3 else "")})
    return out


def _takes_line(op):
    """True when a lines change takes a line off somebody or something."""
    have, want = norm_lines(op.get("before")), norm_lines(op.get("lines"))
    return any(set(v) - set(want.get(c) or []) for c, v in have.items())


def unwanted_invitations(ops):
    """People a plan creates with "no invitation": they get the email all the same."""
    return [o["user"] for o in ops if o["kind"] == "user.create" and not o["info"].get("invite")]


def side_effects(ops, desired, live):
    s = []
    k = {o["kind"] for o in ops}
    if "company.create" in k:
        s.append(f"Creating the company invites the primary admin ({desired['company']['contact_email']}) by email.")
    new = [o["user"] for o in ops if o["kind"] == "user.create"]
    if new:
        s.append(f"{len(new)} invitation email(s) go out as soon as the people are created, before the rest of their "
                 f"setup is in place: {', '.join(new)}.")
    if any(o["kind"] == "user.alert_email" and not o["on"] for o in ops):
        s.append("Alert email is switched off before anyone is added to an alert group, so no email slips through.")
    if "rule.enabled" in k:
        s.append("Enabled rules start alerting on new calls as soon as the location's lines are monitored.")
    if any(o["kind"] == "location.patch" and "vertical" in o["fields"] for o in ops):
        s.append("Changing a location's industry changes which alert set and reports apply to it.")
    if any(o["kind"] == "user.locations" and set(o.get("before") or []) - set(o["locations"]) for o in ops):
        s.append("Removing a person from a location hides that location's calls and alerts from them.")
    if MONITOR_OP in k:
        s.append("Insights Hub monitor all numbers is switched off: Insights Hub then covers the lines set up for "
                 "each location, not every number on the phone system.")
    if "location.ih_groups" in k:
        s.append("Insights Hub opens to the named groups: their members see that location's Insights Hub.")
    if any(o["kind"] in ("user.lines", "location.lines") and _takes_line(o) for o in ops):
        s.append("A line sits on one connection only, across everyone on the same phone-system domain: it is taken "
                 "off its old holders before it is mapped anywhere else. Someone who loses a line no longer sees new "
                 "calls on it.")
    inv = [o["user"] for o in ops if o["kind"] == "user.invite"]
    if inv:
        s.append(f"{len(inv)} invitation email(s) go out last, to people created earlier who never got one.")
    if "connector.create" in k:
        s.append("A new phone-system connection starts reading the phone system once it is running; apply waits for "
                 "that. Its API key is used once and then deleted from the keychain. Lines are mapped to it separately.")
    if "connector.stop" in k:
        s.append("A stopped connection captures no new calls; calls already captured on it stay. It is stopped, never "
                 "deleted, and can be restarted.")
    if "connector.start" in k:
        s.append("A restarted connection captures new calls again once it is running; calls in between were not captured.")
    keys = [o for o in ops if o["kind"] == "connector.key"]
    if keys:
        s.append("The connection's API key is replaced by the newly typed key, which is used once and then deleted from "
                 "the keychain. A key change can't be reverted: ic never has the old key, so ic revert leaves the key "
                 "(and any API address or domain sent with it) as it is. To go back, type the old key and update it "
                 "again.")
        if any(not o.get("stopped") for o in keys):
            s.append("Apply waits until the connection is running, restarting it once if it still reports an error "
                     "after the update. Calls while it was in error were not captured.")
        if any(o.get("stopped") for o in keys):
            s.append("A stopped connection keeps its new key and stays stopped: restart it with ic change ... "
                     "restart-connection when it should capture calls again.")
    return s


def summaries(desired, live):
    def loc_sum(l):
        if not l:
            return None
        rules = l.get("rules") or {}
        on = sum(1 for r in rules.values() if r.get("enabled"))
        return {"active": "yes" if l.get("active", True) else "no", "groups": len(l.get("groups") or []),
                "rules": f"{on}/{len(rules)}", "management": l.get("management"), "rule_set": l.get("rule_set")}

    def user_sum(u, groups):
        if not u:
            return None
        prods = sorted({p for v in (u.get("products") or {}).values() for p in v})
        return {"role": _role(u["role"]), "locations": len(u.get("locations") or []) if u["role"] != "customer_admin" else "all",
                "products": ", ".join(x.split("-")[0] for x in prods) or "-",
                "alert_email": {True: "on", False: "off", None: "-"}[u.get("alert_email")], "groups": len(groups)}

    lg = user_groups(live)
    la = {n: loc_sum(l) for n, l in desired["locations"].items()}
    lb = {n: loc_sum(live["locations"].get(n)) for n in desired["locations"]}
    ua = {e: user_sum(u, u.get("groups") or []) for e, u in desired["users"].items()}
    ub = {e: user_sum(live["users"].get(e), lg.get(e, [])) for e in desired["users"]}
    return la, lb, ua, ub


# ----------------------------------------------------------------------------- the whole plan, offline
def build(d, live, desired=None, sets=None, **meta):
    """intake + a pulled live state (state.pull shape, or state.empty) -> the plan dict ic plan writes. No API call:
    ic plan pulls the live state first. meta: reseller_id, created_by,
    created_at."""
    sets = sets if sets is not None else standard_sets()
    desired = desired or desired_from_intake(d, sets)
    name = desired["company"]["name"]
    lm = state.model(live)
    lines = None
    if desired.get("packaging") == "current":  # lines, with the model ic change uses
        from . import lines as _lines
        lines = _lines.plan_sheet(d, desired, lm, license_defs(), default_set())
    ops, left = diff(desired, lm, "sheet")
    if lines:
        left += lines["left"]
    b, pilot = batches(ops, desired)
    la, lb, ua, ub = summaries(desired, lm)
    p = {"format": "ic-plan/1", "kind": "sheet", "mode": "sheet", "company_name": name,
         "company_id": (live.get("company") or {}).get("id"), "reseller_id": meta.get("reseller_id"),
         "created_at": meta.get("created_at"), "created_by": meta.get("created_by"),
         "source": d["source"], "source_sha256": d["source_sha256"],
         "helpers": sorted({x for l in desired["locations"].values() if l.get("rule_set")
                            for x in l["rule_set"].split(" + ")}),
         "desired": desired, "ops": ops, "batches": b, "pilot": pilot,
         "before_hash": state.digest(lm), "left": left, "manual": _codes_item(desired, lm) + manual_items(d, lines),
         "notes": desired["notes"], "side_effects": side_effects(ops, desired, lm),
         "locations_after": la, "locations_before": lb, "users_after": ua, "users_before": ub,
         "health_information": desired["health_information"],
         "monitor_all_at_planning": {n: l.get(MONITOR_ALL) for n, l in lm["locations"].items()}}
    if lines is not None:
        p["sheet_lines"] = lines
    if desired.get("packaging") == "current":
        pb, dflt = load_json_helper("pricing/price-book.json"), default_set()
        p["licenses"] = _sheet.license_defs(pb)
        p["licenses_live"] = derive_licenses(lm, desired, p["licenses"], dflt)
        p["helpers"] = sorted(set(p["helpers"]) | {f"{dflt['name']}@{dflt['version']}", f"{pb['name']}@{pb['version']}"})
    if any(o["kind"] in LINE_OPS for o in ops):
        p["connectors_at_planning"] = connector_keys(lm)
        p["connector_domains"] = connector_domains(lm)
    p["validation"] = validate(p)
    return p


LINE_OPS = ("user.lines", "location.lines")
FOLLOWS = "not on the sheet; follows a line the sheet maps"


def _line_label(o, text, why=None):
    """A lines item's label when it is split: who, what, the counts, why it was split, and its own note."""
    who = o["user"] or o["loc"]
    what = "lines" if o["kind"] == "user.lines" else f"{dict((p, l) for _, p, l in LINE_KEYS)[o['product']]} lines"
    extra = "; ".join(x for x in (why, o.get("note")) if x)
    return f"{who}: {what} {text}" + (f" ({extra})" if extra else "")


def connector_domains(m):
    """connector key -> its phone-system domain (None when unknown)."""
    return {f"{n} / {c}": x.get("domain") for n, l in m["locations"].items() for c, x in (l.get("connectors") or {}).items()}


def line_holders(D):
    """line -> {connector key: [who has it there]}, over every person's lines and every location's lists."""
    out = {}
    for e, u in D["users"].items():
        for k, v in (u.get("lines") or {}).items():
            for x in v:
                out.setdefault(str(x), {}).setdefault(k, []).append(e)
    for n, l in D["locations"].items():
        for key, _, label in LINE_KEYS:
            for k, v in (l.get(key) or {}).items():
                for x in v:
                    out.setdefault(str(x), {}).setdefault(k, []).append(f"{n} {label}")
    lo = D.get("lines_only") or {}  # sheet plans: people and locations not on the sheet whose lines it changes
    for e, ln in (lo.get("people") or {}).items():
        for k, v in ln.items():
            for x in v:
                out.setdefault(str(x), {}).setdefault(k, []).append(e)
    for n, ks in (lo.get("locations") or {}).items():
        for key, _, label in LINE_KEYS:
            for k, v in (ks.get(key) or {}).items():
                for x in v:
                    out.setdefault(str(x), {}).setdefault(k, []).append(f"{n} {label}")
    return out


def same_domain(domains, a, b):
    da, db = (domains or {}).get(a), (domains or {}).get(b)
    return da is None or db is None or da == db


def line_clashes(p):
    """A line sits on one connection only across a phone-system domain: one on two connections is an error. A change
    plan checks the lines of what it touches; someone else's odd live setup doesn't block it."""
    D, out = p["desired"], []
    doms = p.get("connector_domains") or {}
    mine = None
    if p.get("kind") == "change":
        ch = p["changed"]
        mine = {str(x) for e in ch["people"] for v in (D["users"][e].get("lines") or {}).values() for x in v}
        mine |= {str(x) for n in ch["locations"] for key, _, _ in LINE_KEYS
                 for v in (D["locations"][n].get(key) or {}).values() for x in v}
    for x, at in sorted(line_holders(D).items()):
        if mine is not None and x not in mine:
            continue
        ks = sorted(at)
        clash = [(a, b) for i, a in enumerate(ks) for b in ks[i + 1:] if same_domain(doms, a, b)]
        if clash:
            out.append(("error", f"Line {x} would be on more than one phone-system connection: " +
                        "; ".join(f"{k} ({', '.join(at[k])})" for k in ks) + "."))
    return out


def connector_keys(m):
    """Every "<Location> / <Connector name>" of a model: the connections a plan may put lines on."""
    return sorted(f"{n} / {c}" for n, l in m["locations"].items() for c in l.get("connectors") or {})


def build_change(desired, live, base, source, notes=(), actions=(), **meta):
    """A change (ic change) as a plan: desired is the live state as a desired state (change.mirror, base) with the
    change made to it, plus actions that are no state difference (see diff). Same shape as build; kind "change".
    meta: reseller_id, created_by, created_at."""
    lm = state.model(live)
    ops, _left = diff(desired, lm, "sheet", actions=actions)
    b, pilot = {"all": [o["n"] for o in ops]}, None  # one explicit change: one batch, never a pilot stage
    changed = {"people": sorted(e for e, u in desired["users"].items() if base["users"].get(e) != u),
               "locations": sorted(n for n, l in desired["locations"].items() if base["locations"].get(n) != l)}
    la, lb, ua, ub = summaries(desired, lm)
    for e, a in ua.items():  # alert email left as it is: show what it is
        if desired["users"][e].get("alert_email") is None and ub.get(e):
            a["alert_email"] = ub[e]["alert_email"]
    pb, dflt = load_json_helper("pricing/price-book.json"), default_set()
    defs = _sheet.license_defs(pb)
    p = {"format": "ic-plan/1", "kind": "change", "mode": "sheet", "company_name": (lm.get("company") or {}).get("name"),
         "company_id": (live.get("company") or {}).get("id"), "reseller_id": meta.get("reseller_id"),
         "created_at": meta.get("created_at"), "created_by": meta.get("created_by"),
         "source": source, "source_sha256": None,
         "helpers": sorted({f"{dflt['name']}@{dflt['version']}", f"{pb['name']}@{pb['version']}"} |
                           {x for n in changed["locations"] if desired["locations"][n].get("rule_set")
                            for x in desired["locations"][n]["rule_set"].split(" + ")}),
         "desired": desired, "ops": ops, "batches": b, "pilot": pilot, "changed": changed,
         "before_hash": state.digest(lm), "left": [], "manual": [], "notes": list(notes),
         "side_effects": side_effects(ops, desired, lm),
         "locations_after": {n: la[n] for n in changed["locations"]},
         "locations_before": {n: lb[n] for n in changed["locations"]},
         "users_after": {e: ua[e] for e in changed["people"]}, "users_before": {e: ub[e] for e in changed["people"]},
         "health_information": desired.get("health_information"),
         "monitor_all_at_planning": {n: l.get(MONITOR_ALL) for n, l in lm["locations"].items()},
         "connectors_at_planning": connector_keys(lm), "connector_domains": connector_domains(lm),
         "licenses": defs, "licenses_live": derive_licenses(lm, desired, defs, dflt)}
    p["validation"] = validate(p)
    return p


# ----------------------------------------------------------------------------- validate
def validate_monitor_all(p):
    """Insights Hub monitor all numbers must end up off everywhere: every location the plan saw with it on has the
    change that switches it off, and nothing in the plan switches it on."""
    out = []
    seen = p.get("monitor_all_at_planning")
    if seen is None:
        return [("error", "The plan doesn't record Insights Hub monitor all numbers; re-run ic plan.")]
    offs = {o["loc"] for o in p["ops"] if o["kind"] == MONITOR_OP and o.get("on") is False}
    for o in p["ops"]:
        if o["kind"] == MONITOR_OP and o.get("on") is not False:
            out.append(("error", f"{o['loc']}: the plan switches Insights Hub monitor all numbers on; it must stay off."))
    for n, on in sorted(seen.items()):
        if on and n not in offs:
            out.append(("error", f"{n}: Insights Hub monitor all numbers is on and the plan leaves it on; it must be off."))
    for n, l in p["desired"]["locations"].items():
        if l.get(MONITOR_ALL):
            out.append(("error", f"{n}: Insights Hub monitor all numbers must be off."))
    return out


def validate(p):
    """Returns [(level, message)]. apply refuses on any error."""
    out = []
    D, ops = p["desired"], p["ops"]
    if REDACTED in json.dumps(p, ensure_ascii=False):
        out.append(("error", "The plan file contains removed detail; re-run ic plan."))
    if '"api_key"' in json.dumps(p, ensure_ascii=False):
        out.append(("error", "The plan file carries a connection key field; delete the plan and plan again."))
    no_mail = unwanted_invitations(ops)
    if no_mail:
        out.append(("warning", f"No invitation was asked for, but one can't be held back: {', '.join(no_mail)} will be emailed "
                    "as soon as they are created. Leave them out of the plan if they must not hear yet."))
    for n, l in D["locations"].items():
        if l.get("management") and l.get("rules"):
            out.append(("error", f"{n}: Management locations have no alert rules."))
        for rn, r in (l.get("rules") or {}).items():
            for g in r["groups"]:
                if g not in l["groups"]:
                    out.append(("error", f"{n}: rule {rn} sends to group {g}, which the location doesn't have."))
            for t in r["triggers"]:
                if t["trigger_type"] == "keyword_match" and t["config"].get("match_logic") not in ("any", "all", "exact_phrase"):
                    out.append(("error", f"{n}: rule {rn} needs a phrase match setting (any, all or exact phrase)."))
    for e, u in D["users"].items():  # one switch per person: off at one location is off at all of them
        sets = {tuple(sorted(v)) for v in (u.get("products") or {}).values()}
        if u.get("active", True) and len(sets) > 1:
            out.append(("error", f"{e}: products differ between locations. A person's products are the same everywhere."))
    import re
    line_rx = re.compile(LINE)

    def bad_lines(where, lines):
        for ck, nums in (lines or {}).items():
            bad = [str(x) for x in nums if not line_rx.fullmatch(str(x))]
            if bad:
                out.append(("error", f"{where}: {', '.join(bad)} on {ck} isn't a line (an extension or a phone number)."))
    # A change plan checks the lines and people it changes: someone else's odd live setup doesn't block it.
    change = p.get("kind") == "change"
    for n, l in D["locations"].items():
        if not change or n in p["changed"]["locations"]:
            for key, _, _ in LINE_KEYS:
                bad_lines(n, l.get(key))
    comp = set(D["company"]["products"]) if D.get("company") else None
    members = {}
    checked = set(p["changed"]["people"]) if change else set(D["users"])
    for e, u in D["users"].items():
        for n, g in u.get("groups") or []:
            members.setdefault((n, g), []).append(e)
        if e not in checked:
            continue
        bad_lines(e, u.get("lines"))
        for n, g in u.get("groups") or []:
            if n not in D["locations"] or g not in D["locations"][n]["groups"]:
                out.append(("error", f"{e}: alert group {g} at {n} isn't part of that location's alert set."))
        for scope, prods in (u.get("products") or {}).items():
            if comp is not None and set(prods) - comp:
                out.append(("error", f"{e}: {', '.join(set(prods) - comp)} is off for the company."))
            if scope != "company" and scope in D["locations"] and set(prods) - set(D["locations"][scope]["products"]):
                out.append(("error", f"{e}: product not on at {scope}."))
        if u["role"] != "customer_admin":
            for n in u["locations"]:
                if n not in D["locations"]:
                    out.append(("warning", f"{e}: location {n} isn't on the sheet (kept as is)."))
        if u.get("kind") == "data_login" and D.get("health_information"):
            out.append(("error", f"{e}: no data login for a company that handles health information."))
    out += [("warning", m) for m in D.get("line_warnings") or []]
    lo = D.get("lines_only") or {}
    for e, ln in (lo.get("people") or {}).items():
        bad_lines(e, ln)
    for n, ks in (lo.get("locations") or {}).items():
        for key, _, _ in LINE_KEYS:
            bad_lines(n, ks.get(key))
    told = {m.split()[1] for o in ops if o["kind"] == "check.lines" for m in o["problems"] if m.startswith("Line ")}
    out += [(lvl, m) for lvl, m in line_clashes(p) if m.split()[1] not in told]  # one clash, said once
    ag = access_group()
    for n, l in D["locations"].items():
        if change and n not in p["changed"]["locations"]:
            continue  # a change plan warns about the locations it touches
        sent = {g for r in (l.get("rules") or {}).values() for g in r["groups"]}
        for g in l["groups"]:
            if g != ag and g not in (l.get("quiet_groups") or []) and l.get("rules") and g in sent \
                    and not members.get((n, g)):
                out.append(("warning", f"{n}: nobody is in {g}, so its alerts are in the app only."))
    out += validate_monitor_all(p)
    for o in ops:
        if o["kind"] in ("check.orphans", "check.lines"):
            out += [("error", m) for m in o["problems"]]
        if o["kind"] in ("location.delete", "company.delete", "connector.delete"):
            out.append(("error", f"{o['label']}: never delete; deactivate or stop instead."))
        if o["kind"] == "rule.delete" and p["mode"] != "full":
            out.append(("error", f"{o['label']}: rules are only deleted by revert with --delete-created."))
        if o["kind"] == "connector.create":
            for why in (bad_domain(o.get("domain")), bad_api_url(o.get("api_url")),
                        None if re.fullmatch(CONNECTOR_TYPE, str(o.get("type") or "")) else f"\"{o.get('type')}\" isn't a connection type"):
                if why:
                    out.append(("error", f"{o['label']}: {why}."))
        if o["kind"] == "connector.key":
            for why in (o.get("domain") and bad_domain(o["domain"]), o.get("api_url") and bad_api_url(o["api_url"])):
                if why:
                    out.append(("error", f"{o['label']}: {why}."))
            if f"{o['loc']} / {o['name']}" not in (p.get("connectors_at_planning") or []) or "(not visible)" in o["name"]:
                out.append(("error", f"{o['label']}: not a phone-system connection ic can see at {o['loc']}."))
        if o["kind"] == "connector.stop" and p["mode"] != "full":
            k = f"{o['loc']} / {o['name']}"
            held = {x for x, at in line_holders(D).items() if k in at}
            if held:
                out.append(("error", f"{o['label']}: {len(held)} line(s) would still be mapped on it. Release them first."))
        if o["kind"] in LINE_OPS:
            conns = p.get("connectors_at_planning")
            made = {f"{x['loc']} / {x['name']}" for x in ops if x["kind"] == "connector.create"}
            for ck in o["lines"]:
                if (conns is None or ck not in conns) and ck not in made and (o.get("before") or {}).get(ck) != o["lines"][ck]:
                    out.append(("error", f"{o['label']}: {ck} isn't a phone-system connection of the company. "
                                         f"Add the connection first, then plan again."))
    if p.get("kind") == "change" and len(p.get("batches") or {}) > 1:
        out.append(("error", "This change plan was written in stages by an older version of ic: plan it again."))
    if p.get("kind") != "change" and (len(ops) > MAX_WRITES or len({o['loc'] for o in ops if o.get('loc')}) > MAX_LOCATIONS):
        if len(p.get("batches") or {}) < 2:
            out.append(("error", "Large plan without a pilot stage."))
    return out
