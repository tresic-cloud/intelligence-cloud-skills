"""ic sheet read: a filled company config sheet -> intake.json + problems.

The schema (helpers/intake/config-schema.json) is the only source of truth: tabs, columns, types,
lists, defaults and the cross-tab checks. Columns on table tabs are found by the "key: x" note on the
header (or the header text), so a partner reordering columns doesn't break the read.

Problems are {level: error|warning, tab, row, field, message}. Errors block `ic plan`.
"""
import datetime as dt, hashlib, json, pathlib, re

EMAIL = re.compile(r"^[^@\s;,]+@[^@\s;,]+\.[^@\s;,]+$")
PHONE = re.compile(r"^\+?[0-9 ()./-]{7,20}$")
EXT = re.compile(r"^\+?[0-9]{2,15}$")
CODE = re.compile(r"^[A-Za-z0-9]+$")
COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")
ALL = "ALL"
TBD = "TBD"  # placeholders written by ic quote: TBD values and role addresses ending .invalid
PLACEHOLDER_DOMAIN = ".invalid"
VALUE_COL = 3  # fields tabs: key in column 1, label in 2, value in 3
PRODUCT_LABELS = {"after_call": "After Call", "first_alert": "First Alert", "insights_hub": "Insights Hub"}


# ----------------------------------------------------------------------------- current packaging (shared with plan.py)
def license_defs(price_book):
    """The licences of a price book, without comment keys."""
    return {k: v for k, v in ((price_book or {}).get("licenses") or {}).items() if not k.startswith("$")}


def license_key(value, defs):
    """A sheet's License value (key or label) -> the licence key; None when blank or unknown.
    Without definitions the value itself is the key."""
    if not value:
        return None
    if defs is None:
        return value
    if value in defs:
        return value
    want = str(value).strip().lower()
    return next((k for k, v in defs.items() if want in {str(x).lower() for x in (v.get("label", ""), *(v.get("aliases") or []))}), None)


def person_scope(person_locs, locs):
    """A person's Locations -> (teams, management locations). Teams are every location that isn't a Management
    location. Management locations: the ones named; otherwise those of the teams' sites; otherwise the company-level
    ones (no site); otherwise the only one."""
    kind = {l["location_name"]: l for l in locs if l.get("location_name")}
    is_m = lambda n: (kind.get(n) or {}).get("location_type") == "management"
    teams = [n for n in person_locs if n in kind and not is_m(n)]
    named = [n for n in person_locs if is_m(n)]
    if named or not teams:
        return teams, named
    allm = [n for n in kind if is_m(n)]
    sites = {kind[t].get("site") for t in teams if kind[t].get("site")}
    for cand in ([n for n in allm if kind[n].get("site") in sites], [n for n in allm if not kind[n].get("site")],
                 allm if len(allm) == 1 else []):
        if cand:
            return teams, cand
    return teams, []


class Sheet:
    def __init__(self, schema):
        self.schema = schema
        self.sep = schema.get("list_separator", ";")
        self.first = schema.get("data_starts_row", 3)
        self.problems = []
        self.legacy = {}  # tab -> {key: default} for sheets older than schema legacy_defaults.before
        self.licenses = None  # licence definitions (price book), when the caller has them

    # ------------------------------------------------------------- problems
    def p(self, level, tab, row, field, message):
        self.problems.append({"level": level, "tab": tab, "row": row, "field": field, "message": message})

    def err(self, *a):
        self.p("error", *a)

    def warn(self, *a):
        self.p("warning", *a)

    # ------------------------------------------------------------- values
    def lst(self, name):
        return self.schema["lists"][name]

    def convert(self, spec, raw, tab, row):
        """Raw cell -> typed value (None when blank). Records problems; never raises."""
        label = spec["label"]
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        t = spec["type"]
        if isinstance(raw, float) and raw.is_integer():
            raw = int(raw)
        if t == "date":
            if isinstance(raw, (dt.datetime, dt.date)):
                return (raw.date() if isinstance(raw, dt.datetime) else raw).isoformat()
            s = str(raw).strip()
            try:
                return dt.date.fromisoformat(s).isoformat()
            except ValueError:
                self.err(tab, row, label, f'"{s}" is not a date (use YYYY-MM-DD).'); return None
        s = str(raw).strip()
        if spec.get("max") and len(s) > spec["max"]:
            self.err(tab, row, label, f"Longer than {spec['max']} characters.")
        if t == "enum":
            L = self.lst(spec["list"])
            keys = list(L.keys()) if isinstance(L, dict) else list(L)
            hit = next((k for k in keys if k.lower() == s.lower()), None)
            if hit is None:
                vals = list(L.values()) if isinstance(L, dict) else []
                hit = next((k for k, v in (L.items() if isinstance(L, dict) else []) if v == s), None)
            if hit is None:  # labels from an older version of the sheet
                al = (self.schema.get("list_aliases") or {}).get(spec["list"]) or {}
                old = next((k for k in al if k.lower() == s.lower()), None)
                if old is not None:
                    return al[old]
                self.err(tab, row, label, f'"{s}" is not one of: {", ".join(keys)}.'); return None
            return L[hit] if isinstance(L, dict) else hit
        if t == "email":
            if not EMAIL.match(s):
                self.err(tab, row, label, f'"{s}" is not an email address.'); return None
            return s.lower()
        if t == "phone":
            if not PHONE.match(s):
                self.warn(tab, row, label, f'"{s}" doesn\'t look like a phone number.')
            return s
        if t == "code":
            if not CODE.match(s):
                self.err(tab, row, label, "Letters and digits only."); return None
            return s.upper()
        if t == "color":
            if not COLOR.match(s):
                self.err(tab, row, label, f'"{s}" is not a hex colour like #1F4E79.'); return None
            return s.upper()
        if t == "ext":
            s2 = s.replace(" ", "").replace("-", "")
            if not EXT.match(s2):
                self.err(tab, row, label, f'"{s}" is not an extension or phone number.'); return None
            return s2
        if t == "list":
            items = [x.strip() for x in s.split(self.sep) if x.strip()]
            if spec.get("list"):
                allowed = self.lst(spec["list"])
                out = []
                for x in items:
                    hit = next((a for a in allowed if a.lower() == x.lower()), None)
                    if hit is None:
                        self.err(tab, row, label, f'"{x}" is not one of: {", ".join(allowed)}.')
                    else:
                        out.append(hit)
                return out
            return items
        if t == "reflist":
            items = [x.strip() for x in s.split(self.sep) if x.strip()]
            return [ALL] if any(x.upper() == ALL for x in items) else items
        return s  # string, ref

    def default(self, spec, tab=None):
        d = (self.legacy.get(tab) or {}).get(spec["key"], spec.get("default")) if tab else spec.get("default")
        if d is None:
            return None
        return self.convert(spec, d, "(default)", None)

    # ------------------------------------------------------------- tabs
    def read_fields(self, wb, tab):
        name = tab["name"]
        out = {}
        if name not in wb.sheetnames:
            self.err(name, None, None, "Tab is missing.")
            ws = None
        else:
            ws = wb[name]
        cells = {}
        if ws is not None:
            for r in range(self.first, ws.max_row + 1):
                key = ws.cell(r, 1).value
                if key:
                    cells[str(key).strip()] = (r, ws.cell(r, VALUE_COL).value)
        for f in tab["fields"]:
            r, raw = cells.get(f["key"], (None, None))
            v = self.convert(f, raw, name, r)
            out[f["key"]] = v if v is not None else self.default(f, name)
        for f in tab["fields"]:
            if out[f["key"]] in (None, []):
                if f.get("required"):
                    self.err(name, cells.get(f["key"], (None,))[0], f["label"], "Required.")
                elif f.get("required_if"):
                    (k, v), = f["required_if"].items()
                    other = next(x for x in tab["fields"] if x["key"] == k)
                    if out.get(k) == self.convert(other, v, name, None):
                        self.err(name, cells.get(f["key"], (None,))[0], f["label"], f"Required when {other['label']} is {v}.")
        return out

    def read_table(self, wb, tab):
        name = tab["name"]
        if name not in wb.sheetnames:
            self.err(name, None, None, "Tab is missing."); return []
        ws = wb[name]
        cols = {}
        for c in range(1, ws.max_column + 1):
            h = ws.cell(1, c)
            key = None
            if h.comment and "key:" in h.comment.text:
                key = h.comment.text.split("key:", 1)[1].strip().split()[0]
            elif h.value:
                lab = str(h.value).replace("*", "").strip().lower()
                key = next((x["key"] for x in tab["columns"] if x["label"].lower() == lab), None)
            if key:
                cols[key] = c
        legacy = {}  # columns from an older version of the sheet: header -> (column, key, value map)
        for hdr, spec in ((self.schema.get("legacy_columns") or {}).get(name) or {}).items():
            for c in range(1, ws.max_column + 1):
                if str(ws.cell(1, c).value or "").replace("*", "").strip().lower() == hdr.lower():
                    legacy[hdr] = (c, spec["key"], spec["map"])
        for x in tab["columns"]:
            if x.get("required") and x["key"] not in cols:
                self.err(name, 1, x["label"], "Column is missing.")
        rows = []
        for r in range(self.first, ws.max_row + 1):
            raws = {k: ws.cell(r, c).value for k, c in cols.items()}
            if all(v is None or (isinstance(v, str) and not v.strip()) for v in raws.values()):
                continue
            row = {"_row": r}
            for c, key, vmap in legacy.values():
                v = ws.cell(r, c).value
                if isinstance(v, str) and v.strip() in vmap and not raws.get(key):
                    raws[key] = next(k for k, val in self.lst(next(x["list"] for x in tab["columns"] if x["key"] == key)).items()
                                     if val == vmap[v.strip()])
            for x in tab["columns"]:
                v = self.convert(x, raws.get(x["key"]), name, r)
                row[x["key"]] = v if v is not None else self.default(x, name)
                if x.get("required") and row[x["key"]] in (None, []):
                    self.err(name, r, x["label"], "Required.")
            rows.append(row)
        for x in tab["columns"]:
            if x.get("unique"):
                seen = {}
                for row in rows:
                    v = row.get(x["key"])
                    k = v.lower() if isinstance(v, str) else v
                    if v is None:
                        continue
                    if k in seen:
                        self.err(name, row["_row"], x["label"], f'"{v}" appears more than once (also row {seen[k]}).')
                    else:
                        seen[k] = row["_row"]
        return rows

    # ------------------------------------------------------------- checks (schema "checks", in order)
    def checks(self, d):
        co, locs, exts, people, recips = d["company"], d["locations"], d["extensions"], d["people"], d["alert_recipients"]
        for l in locs:  # blank type: a department location if it names a department, otherwise a whole site
            if not l.get("location_type"):
                l["location_type"] = "team" if l.get("department") else "site"
        lnames = {l["location_name"].lower(): l["location_name"] for l in locs if l.get("location_name")}
        mgmt = {l["location_name"] for l in locs if l.get("location_type") == "management"}
        emails = {p["email"] for p in people if p.get("email")}

        def resolve_locs(tab, row, field, names):
            out = []
            for n in names or []:
                if n == ALL:
                    return sorted(lnames.values())
                hit = lnames.get(n.lower())
                if hit is None:
                    self.err(tab, row, field, f'"{n}" is not a location on the Locations tab.')
                else:
                    out.append(hit)
            return out

        # 1. location references
        for e in exts:
            if e.get("location_name"):
                hit = lnames.get(e["location_name"].lower())
                if hit is None:
                    self.err("Extensions", e["_row"], "Location", f'"{e["location_name"]}" is not a location on the Locations tab.')
                e["location_name"] = hit
        for p in people:
            p["locations"] = resolve_locs("People", p["_row"], "Locations", p.get("locations"))
        for r in recips:
            r["locations"] = resolve_locs("Alert recipients", r["_row"], "Locations", r.get("locations"))
        # 2. person references
        for e in exts:
            if e.get("user_email") and e["user_email"].lower() not in emails:
                self.err("Extensions", e["_row"], "Line owner (email)", f'{e["user_email"]} is not on the People tab.')
        for r in recips:
            if r.get("email") and r["email"] not in emails:
                self.err("Alert recipients", r["_row"], "Person (email)", f'{r["email"]} is not on the People tab.')
        # 3. an extension belongs to one location: enforced by the unique column check in read_table.
        # 4. Management locations: no rules, no recipients
        for l in locs:
            if l.get("location_type") == "management":
                l["rules"] = "none"  # always: Management locations get no alert rules
        for r in recips:
            bad = [n for n in r.get("locations") or [] if n in mgmt]
            if bad and r.get("locations") != sorted(lnames.values()):
                self.err("Alert recipients", r["_row"], "Locations",
                         f"Management locations have no alerts: {', '.join(bad)}.")
            r["locations"] = [n for n in r.get("locations") or [] if n not in mgmt]
        # 5. Own lines without a line
        owners = {e["user_email"].lower() for e in exts if e.get("user_email")}
        for p in people:
            if p.get("call_access") == "own" and p.get("role") != "customer_admin" and p.get("email") not in owners:
                self.warn("People", p["_row"], "Sees calls for",
                          f"{p['email']} sees Own lines but owns no line on the Extensions tab, so will see no calls.")
        # 6. every team location has a monitored line and a recipient (current packaging: someone whose licence joins its groups)
        def joins_groups(p):
            key = license_key(p.get("license"), self.licenses) if p.get("role") != "customer_admin" else None
            if not key:
                return False
            if self.licenses is None:
                return True  # without the definitions, any licence counts
            return bool((((self.licenses.get(key) or {}).get("plan") or {}).get("groups_at") or {}).get("team"))
        for l in locs:
            n = l.get("location_name")
            if not n or n in mgmt:
                continue
            if not any(e.get("location_name") == n and e.get("monitor") == "Yes" for e in exts):
                self.warn("Locations", l["_row"], "Location name", f"{n} has no monitored line on the Extensions tab.")
            if co.get("packaging") == "current":
                if l.get("rules") != "none" and not any(n in (p.get("locations") or []) and joins_groups(p) for p in people):
                    self.warn("Locations", l["_row"], "Location name", f"{n} has no Manager: its alerts will show in the app only.")
            elif l.get("rules") != "none" and not any(n in (r.get("locations") or []) for r in recips):
                self.warn("Locations", l["_row"], "Location name", f"{n} has no alert recipient: alerts will show in the app only.")
        # 7. no data login for health information
        if co.get("data_login") == "Yes" and co.get("health_information") == "Yes":
            self.err("Company", None, "Partner data login", "Not allowed: this company handles health information.")
        # 8. person products only when the company has them
        for p in people:
            for k, label in (("after_call", "After Call"), ("first_alert", "First Alert"), ("insights_hub", "Insights Hub")):
                if p.get(k) == "Yes" and co.get(k) != "Yes":
                    self.err("People", p["_row"], label, f"{label} is off for the company (Company tab).")
        # 9-10. the pattern's shape
        pat = co.get("pattern")
        for l in locs:
            if l.get("location_type") != "team":
                continue
            if pat == "corporate-location-department":
                for k, lab in (("site", "Site / store"), ("department", "Department")):
                    if not l.get(k):
                        self.err("Locations", l["_row"], lab, f"{l['location_name']}: a department location needs its {lab}.")
            elif pat == "multi-department" and not l.get("department"):
                self.err("Locations", l["_row"], "Department", f"{l['location_name']}: a team location needs its Department.")
        if pat == "corporate-location-department" and not any(l.get("location_type") == "team" for l in locs):
            self.warn("Company", None, "Shape", "Corporate - location - department, but no location is a department.")
        # extra: shape consistency the plan relies on
        for p in people:
            if p.get("role") == "customer_admin" and p.get("locations") and len(p["locations"]) != len(lnames):
                self.warn("People", p["_row"], "Locations", f"{p['email']} is an Admin: admins manage every location.")
        # 11. current packaging: licences decide products, groups and where a person's own line goes
        if co.get("packaging") == "current":
            self.current_packaging(d, mgmt)
        else:
            if co.get("alert_set") not in (None, "default"):
                self.warn("Company", None, "Alert set", "Applies to Current packaging only: a Full products sheet uses "
                                                        "the Industry's standard set.")
            for p in people:
                if p.get("company_reports") == "Yes":
                    self.warn("People", p["_row"], "Company reports", "Applies to Current packaging only: ignored.")
        if co.get("admin_email") and co["admin_email"] not in emails:
            self.warn("Company", None, "Primary admin email",
                      "The primary admin isn't on the People tab: they get admin access and no alert groups.")

    def current_packaging(self, d, mgmt):
        """Errors that stop ic plan before any API call: a User with no licence, a licence that needs a team on a
        person with none, a licence whose products or own line go on a Management location with none to use."""
        co, locs, people = d["company"], d["locations"], d["people"]
        defs = self.licenses
        for p in people:
            if p.get("role") == "customer_admin":
                continue
            row, who = p["_row"], p.get("email")
            if not p.get("license"):
                self.err("People", row, "License", f"{who} has no License. On Current packaging every User holds one "
                                                   f"(Manager License or User License).")
                continue
            key = license_key(p["license"], defs)
            if defs is not None and key is None:
                self.err("People", row, "License", f'"{p["license"]}" is not a License.'); continue
            plan = ((defs or {}).get(key) or {}).get("plan") or {"needs_team": True}
            label = ((defs or {}).get(key) or {}).get("label") or p["license"]
            teams, m = person_scope(p.get("locations") or [], locs)
            if plan.get("needs_team") and not teams:
                self.err("People", row, "Locations", f"{who} is a {label} with no team: add at least one location "
                                                     f"that isn't a Management location.")
            needs_mgmt = "management" in (plan.get("products_at") or []) or plan.get("own_line") == "management"
            if needs_mgmt and teams and not m:
                self.err("People", row, "Locations", f"{who} is a {label}: their own line and access go on a Management "
                                                     f"location, and the sheet has none for their teams.")
            if not needs_mgmt and any(n in mgmt for n in p.get("locations") or []):
                self.warn("People", row, "Locations", f"{who} is a {label}: {label}s are not placed on Management "
                                                      f"locations, so those are left out.")
            if defs is not None:
                prods = [k for k, on in ((defs.get(key) or {}).get("products") or {}).items() if on]
                off = [k for k in prods if co.get(k) != "Yes"]
                if off:
                    self.err("People", row, "License", f"{who} is a {label}, which needs "
                                                       f"{', '.join(PRODUCT_LABELS.get(k, k) for k in off)} on for the company.")
        if defs is not None:  # own lines go where the licence says
            kinds = {l["location_name"]: ("management" if l.get("location_type") == "management" else "team")
                     for l in locs if l.get("location_name")}
            lic = {p["email"]: license_key(p.get("license"), defs) for p in people if p.get("email")}
            for e in d["extensions"]:
                key = lic.get((e.get("user_email") or "").lower())
                want = ((defs.get(key) or {}).get("plan") or {}).get("own_line") if key else None
                have = kinds.get(e.get("location_name"))
                if want and have and want != have:
                    self.warn("Extensions", e["_row"], "Location",
                              f"{e['extension']} belongs to a {defs[key]['label']}, whose own line goes on "
                              f"{'a Management location' if want == 'management' else 'one of their teams'}.")
            per = {}
            for e in d["extensions"]:
                who = (e.get("user_email") or "").lower()
                if lic.get(who) and e.get("monitor") == "Yes":
                    per.setdefault(who, []).append(e)
            for who, xs in per.items():
                if len(xs) > 1:
                    self.warn("Extensions", xs[1]["_row"], "Line owner (email)",
                              f"{who} owns {len(xs)} monitored lines; a {defs[lic[who]]['label']} has one own line, so "
                              f"ic plan maps none of them.")
        if d["alert_recipients"]:
            self.warn("Alert recipients", None, None,
                      f"Current packaging: alert groups follow the License (Managers are in every group at their "
                      f"teams), so the {len(d['alert_recipients'])} row(s) here change nothing. Company-wide weekly "
                      f"reports go to the people with Company reports = Yes on the People tab.")
        for p in people:
            if p.get("company_reports") != "Yes":
                continue
            key = license_key(p.get("license"), defs)
            lp = ((defs or {}).get(key) or {}).get("plan") or {}
            if p.get("role") == "customer_admin" or not key:
                self.err("People", p["_row"], "Company reports",
                         f"{p.get('email')}: Company reports is for Managers; this person holds no License.")
            elif defs is not None and not lp.get("company_reports"):
                self.err("People", p["_row"], "Company reports",
                         f"{p.get('email')} is a {defs[key]['label']}: Company reports is for Managers.")
            elif not mgmt:
                self.err("People", p["_row"], "Company reports",
                         "Company-wide weekly reports need a Management location on the Locations tab.")

def read(path, schema, licenses=None):
    """licenses: the price book's licence definitions; with them, current-packaging sheets are also checked for
    Management locations, company products and where own lines go."""
    from openpyxl import load_workbook
    path = pathlib.Path(path)
    raw = path.read_bytes()
    wb = load_workbook(path, data_only=True)
    s = Sheet(schema)
    s.licenses = licenses
    version = sheet_version(wb)
    lg = schema.get("legacy_defaults") or {}
    if lg.get("before") and _ver(version) < _ver(lg["before"]):
        s.legacy = {k: v for k, v in lg.items() if isinstance(v, dict)}
    tabs = {t["name"]: t for t in schema["tabs"]}
    d = {
        "schema": schema["name"], "schema_version": schema["version"], "sheet_version": version,
        "source": path.name, "source_sha256": hashlib.sha256(raw).hexdigest(),
        "read_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "company": s.read_fields(wb, tabs["Company"]),
        "locations": s.read_table(wb, tabs["Locations"]),
        "extensions": s.read_table(wb, tabs["Extensions"]),
        "people": s.read_table(wb, tabs["People"]),
        "alert_recipients": s.read_table(wb, tabs["Alert recipients"]),
        "branding": s.read_fields(wb, tabs["Branding & sign-in"]),
    }
    s.checks(d)
    labels = {"company": "Company", "locations": "Locations", "extensions": "Extensions", "people": "People",
              "alert_recipients": "Alert recipients", "branding": "Branding & sign-in"}
    rows = {}
    for where, _v in placeholders(d):
        m = re.match(r"(\w+)(?:\[(\d+)\])?", where)
        rows[(m.group(1), m.group(2))] = rows.get((m.group(1), m.group(2)), 0) + 1
    for (tab, idx), n in rows.items():
        row = d[tab][int(idx)].get("_row") if idx is not None else None
        s.warn(labels[tab], row, None, f"{n} placeholder value(s) from the quote (TBD or an address ending "
                                       f"{PLACEHOLDER_DOMAIN}): replace before ic plan.")
    d["problems"] = s.problems
    return d


def _ver(v):
    try:
        return tuple(int(x) for x in str(v).split("."))
    except ValueError:
        return (0,)


def sheet_version(wb):
    """The template version printed on the Read me tab ("Version 3.0.0"); None for a sheet without one."""
    if "Read me" not in wb.sheetnames:
        return None
    ws = wb["Read me"]
    for r in range(1, min(ws.max_row, 10) + 1):
        m = re.match(r"\s*Version\s+(\d+(?:\.\d+)*)\s*$", str(ws.cell(r, 1).value or ""))
        if m:
            return m.group(1)
    return None


def placeholders(d):
    """Placeholder values left in an intake (TBD, or an address ending .invalid): [(where, value)]."""
    out = []

    def scan(obj, where):
        if isinstance(obj, dict):
            for k, v in obj.items():
                if not str(k).startswith("_"):
                    scan(v, f"{where}.{k}")
        elif isinstance(obj, list):
            for i, v in enumerate(obj):
                scan(v, f"{where}[{i}]")
        elif isinstance(obj, str) and (obj.strip().upper() == TBD or obj.strip().lower().endswith(PLACEHOLDER_DOMAIN)):
            out.append((where, obj))
    for k in ("company", "locations", "extensions", "people", "alert_recipients", "branding"):
        scan(d.get(k), k)
    return out


def problems_md(d):
    P = d["problems"]
    lines = [f"# Sheet problems: {d['source']}", "",
             f"{sum(p['level'] == 'error' for p in P)} error(s), {sum(p['level'] == 'warning' for p in P)} warning(s).", ""]
    if P:
        lines += ["| Level | Tab | Row | Field | Problem |", "|---|---|---|---|---|"]
        for p in P:
            lines.append(f"| {p['level']} | {p['tab']} | {p['row'] or ''} | {p['field'] or ''} | {p['message']} |")
    return "\n".join(lines) + "\n"
