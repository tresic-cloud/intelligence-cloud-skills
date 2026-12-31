"""Who holds which line on the current packaging: one model for ic change (change.py) and for sheet plans (plan.build).

A team's lines are the lines the people who don't hold the team's lines have there: every line an active non-holder
with After Call at the team has on its connection, however many. Holders (a licence with call access "location", or
an integration user) hold every line of their teams. An owner is such a person with exactly one line there; the
operations that need someone's one line refuse while they have several. A line is added to the team's First Alert and
Insights Hub lines and to every holder, and released from them only when no other non-holder at the team has it.
Someone with access that matches no License is read by that access, and ic change's notes say so. A Manager's own line
sits on the Management location's connection. A line sits on one connection per phone-system domain. Nothing here
calls the API or the keychain.
"""
import copy
from . import plan as P

AFTER_CALL = "after-call-copilot"
LOC_FIELDS = ("active", "street", "city", "state", "zipcode", "country", "support_contact_name",
              "support_contact_email", "support_contact_phone", "vertical", "products")


class ChangeError(Exception):
    pass


# ----------------------------------------------------------------------------- the live state as a desired state
def mirror(lm, dflt, defs, prior=None):
    """The live model (state.model) as a desired state that plan.diff(.., "sheet") turns into no change (apart from
    the monitor-all items diff always derives from live). prior: the desired state of the company's latest fully
    applied sheet plan; it says which locations are Management locations, their type, site, department and manager
    groups. Without it a location is a Management location when it has no alert rules and no group but the company
    reports group(s)."""
    prior = prior or {}
    pl = prior.get("locations") or {}
    pu = prior.get("users") or {}
    locs = {}
    for n, l in lm["locations"].items():
        p = pl.get(n) or {}
        mg = bool(p["management"]) if "management" in p else \
            (not l.get("rules") and set(l.get("groups") or {}) <= set((dflt.get("company_reports") or {}).get("groups") or []))
        e = {k: copy.deepcopy(l.get(k)) for k in LOC_FIELDS}
        e["connectors"] = copy.deepcopy(l.get("connectors") or {})
        e.update({
            "management": mg, "location_type": p.get("location_type") or ("management" if mg else "team"),
            "department": p.get("department"), "site": p.get("site"),
            "groups": sorted(l.get("groups") or {}),
            "manager_groups": list(p["manager_groups"]) if "manager_groups" in p else
                              ([] if mg else [g for g in dflt.get("manager_groups") or [] if g in (l.get("groups") or {})]),
            "rules": {} if mg else {rn: {k: copy.deepcopy(r[k]) for k in ("priority", "match_logic", "triggers", "groups",
                                                                          "enabled")}
                                    for rn, r in (l.get("rules") or {}).items()},
            "retire_rules": [], "quiet_groups": [], "rule_set": None,
            "insights_hub_groups": list(l.get("insights_hub_groups") or []),
        })
        for key, _, _ in P.LINE_KEYS:
            e[key] = P.norm_lines(l.get(key))
        locs[n] = e
    groups = P.user_groups(lm)
    users = {}
    for e, u in lm["users"].items():
        users[e] = {"first_name": u.get("first_name"), "last_name": u.get("last_name"), "role": u.get("role"),
                    "active": u.get("active", True), "locations": list(u.get("locations") or []),
                    "products": copy.deepcopy(u.get("products") or {}), "groups": groups.get(e, []),
                    "alert_email": None, "lines": P.norm_lines(u.get("lines")), "invite": False,
                    "kind": (pu.get(e) or {}).get("kind") or "person",
                    "integration": (u.get("department") or "").lower() == "integration", "license": None}
    d = {"company": copy.deepcopy(lm.get("company")), "locations": locs, "users": users, "notes": [],
         "health_information": prior.get("health_information"), "alert_set": prior.get("alert_set") or "default",
         "reports_groups": list((dflt.get("company_reports") or {}).get("groups") or [])}
    if prior.get("packaging"):
        d["packaging"] = prior["packaging"]
    for x in P.derive_licenses(lm, d, defs, dflt):
        if x["email"] in users:
            users[x["email"]]["license"] = x["license"]
    return d


# ----------------------------------------------------------------------------- the line model
class Lines:
    """The line model over a desired state d (mirror's shape) and the live model lm, whose running connections are
    the ones lines go on. pick (ic change --connection) chooses where a location has several. single (sheet plans,
    which can't name a connection): a location with several running connections has none to plan on."""

    def __init__(self, lm, d, defs, single=False):
        self.lm, self.d, self.defs, self.single = lm, d, defs, single
        self.pick = None
        self.doms = P.connector_domains(lm)
        self.notes = []
        self._loose = []  # (person, what): people treated by their access because no License matches them

    @property
    def L(self):
        return self.d["locations"]

    @property
    def U(self):
        return self.d["users"]

    def teams(self):
        return [n for n, l in self.L.items() if not l.get("management") and l.get("active", True)]

    def running(self, loc):
        """The location's connections that aren't stopped (live)."""
        return sorted(c for c, x in ((self.lm["locations"].get(loc) or {}).get("connectors") or {}).items()
                      if not x.get("stopped"))

    def line_free(self, e, line, conn):
        """Refuse a line that already sits on another connection of the same phone-system domain (anyone but e)."""
        at = P.line_holders(self.d).get(str(line)) or {}
        for k, who in sorted(at.items()):
            who = [w for w in who if w != e]
            if who and k != conn and (conn is None or P.same_domain(self.doms, k, conn)):
                raise ChangeError(f"{line} is already mapped on {k} ({', '.join(who)}). A line sits on one connection "
                                  f"only: release it there first.")

    def connection(self, loc, need=True):
        """The location's phone-system connection: its one connector that isn't stopped (--connection picks one
        where a location has several). need=False: None when there is none, or when there are several and nobody
        has a line on any of them; several with lines on them is a question only --connection answers."""
        cs = self.running(loc)
        if len(cs) > 1 and self.pick in cs:
            return f"{loc} / {self.pick}"
        if len(cs) == 1:
            return f"{loc} / {cs[0]}"
        if not cs:
            if need:
                raise ChangeError(f"{loc} has no phone-system connection: add it first.")
            return None
        if self.single and not need:
            return None
        keys = {f"{loc} / {c}" for c in cs}
        used = any(k in keys for u in self.U.values() for k in (u.get("lines") or {})) or \
            any(k in keys for key, _, _ in P.LINE_KEYS for k in (self.L.get(loc, {}).get(key) or {}))
        if need or used:
            raise ChangeError(f"{loc} has more than one phone-system connection ({', '.join(cs)}): name one with --connection.")
        return None

    def location_products(self):
        """Per licence with call access "location": the products it switches on (those the company has)."""
        comp = set((self.d.get("company") or {}).get("products") or [])
        flags = dict(P.PRODUCT_FLAGS)
        return [{flags[f] for f, on in (v.get("products") or {}).items() if on and flags.get(f) in comp}
                for v in self.defs.values() if v.get("call_access") == "location"]

    def holder(self, e, loc):
        """Holds every line of the team: a licence with call access "location", an integration user, or (no
        License recognised) someone with every product of such a licence on at the team."""
        u = self.U[e]
        if not u.get("active", True) or loc not in u["locations"]:
            return False
        if u.get("integration"):
            return True
        if u.get("license"):
            return (self.defs.get(u["license"]) or {}).get("call_access") == "location"
        have = set((u.get("products") or {}).get(loc) or [])
        if any(need and need <= have for need in self.location_products()):
            self._loose.append((e, f"holding the lines of {loc}"))
            return True
        return False

    def holders(self, loc, exclude=()):
        return [e for e in self.U if e not in exclude and self.holder(e, loc)]

    def own_lines(self, e, loc):
        """Every line an active non-holder with After Call at the team has on the team's connection. For release
        decisions they all count as theirs, however many there are."""
        u = self.U[e]
        conn = self.connection(loc, need=False)
        if (not conn or not u.get("active", True) or loc not in u["locations"] or self.holder(e, loc)
                or AFTER_CALL not in set((u.get("products") or {}).get(loc) or [])):
            return []
        nums = sorted((u.get("lines") or {}).get(conn) or [])
        if nums and not u.get("license"):
            self._loose.append((e, f"having line{'s' if len(nums) > 1 else ''} {', '.join(nums)} at {loc}"))
        return nums

    def claims(self, loc, exclude=()):
        """person -> the lines they have on the team's connection, for every non-holder with any (own_lines)."""
        out = {}
        for e in self.U:
            if e not in exclude:
                xs = self.own_lines(e, loc)
                if xs:
                    out[e] = xs
        return out

    def team_lines(self, loc, exclude=()):
        """The team's lines: every line a non-holder there has on its connection (so a holder never drops one)."""
        return sorted({x for xs in self.claims(loc, exclude).values() for x in xs})

    def several(self, e, loc, what):
        """Refuse an operation that needs the person's one line at the team when they have several."""
        xs = self.own_lines(e, loc)
        if len(xs) > 1:
            raise ChangeError(f"{e} has {len(xs)} lines on {self.connection(loc, need=False)} ({', '.join(xs)}), and "
                              f"{what} needs their one line. Remove the extra one first with ic change ... line "
                              f"--email {e} --old <line> (or in the Admin UI).")

    @staticmethod
    def _add(lines, conn, nums):
        lines[conn] = sorted(set(lines.get(conn) or []) | set(nums))

    @staticmethod
    def _drop(lines, conn, nums):
        left = sorted(set(lines.get(conn) or []) - set(nums))
        if left:
            lines[conn] = left
        else:
            lines.pop(conn, None)

    def _product_lists(self, loc):
        prods = self.L[loc].get("products") or []
        return [key for key, prod, _ in P.LINE_KEYS if dict(P.PRODUCT_FLAGS)[prod] in prods]

    def attach(self, loc, line, exclude=()):
        """A team line onto the team's First Alert and Insights Hub lines and every holder of the team's lines."""
        conn = self.connection(loc)
        for key in self._product_lists(loc):
            self._add(self.L[loc].setdefault(key, {}), conn, [line])
        for h in self.holders(loc, exclude):
            self._add(self.U[h].setdefault("lines", {}), conn, [line])

    def release(self, loc, line, leaving):
        """A team line off its holders, First Alert and Insights Hub, unless another owner at the team still holds
        it. True when it was released."""
        conn = self.connection(loc, need=False)
        if not conn:
            return False
        kept = [e for e, xs in self.claims(loc, exclude=[leaving]).items() if line in xs]
        if kept:
            odd = [e for e in kept if not self.U[e].get("license")]
            if odd:
                self.notes.append(f"{line} stays on {loc}: {', '.join(odd)} still has it (no License recognised).")
            return False
        for h in self.holders(loc, exclude=[leaving]):
            self._drop(self.U[h].setdefault("lines", {}), conn, [line])
        for key, _, _ in P.LINE_KEYS:
            self._drop(self.L[loc].setdefault(key, {}), conn, [line])
        return True

    def mgmt_of(self, e):
        return [n for n in self.U[e]["locations"] if n in self.L and self.L[n].get("management")]

    def _holder_lines(self, e, teams, own=None, own_at=None):
        """A holder's lines: their own line (on own_at's connection) and every line of their teams."""
        lines = {}
        if own:
            self._add(lines, self.connection(own_at), [own])
        for t in teams:
            conn = self.connection(t, need=False)
            if conn:
                tl = self.team_lines(t, exclude=[e])
                if tl:
                    self._add(lines, conn, tl)
        return lines

    def _mgmt_lines(self, e):
        """(management location, line) of the person's lines on Management connections."""
        out = []
        for n in self.mgmt_of(e) or [n for n, l in self.L.items() if l.get("management")]:
            conn = self.connection(n, need=False)
            out += [(n, x) for x in (self.U[e].get("lines") or {}).get(conn) or []] if conn else []
        return out


# ----------------------------------------------------------------------------- sheet plans
# Why a line on the Extensions tab is not mapped by a sheet plan, and what to do about it ({co}: the company).
NOT_PLANNED = {
    "no_connection": ("Lines at a location with no running phone-system connection",
                      "Once the location exists (apply this plan first if it is new), add its connection with "
                      "`ic change \"{co}\" add-connection --team \"<location>\" --name <name> --domain <domain> "
                      "--api-url https://...`, apply that, then run ic plan again to map these lines."),
    "several": ("Lines at a location with more than one running phone-system connection",
                "The sheet can't say which connection they go on. Once this plan is applied, map each with "
                "`ic change \"{co}\" line --email <owner> --new <line> --connection <name>`."),
    "no_owner": ("Lines with no owner",
                 "ic maps a line to the person who owns it: name the owner on the Extensions tab (a User on that "
                 "team) and run ic plan again, or map the line in the Admin UI."),
    "no_license": ("Lines owned by someone with no License",
                   "Admins hold no lines: name a User or Manager as the owner, then run ic plan again."),
    "wrong_place": ("Lines on the wrong kind of location",
                    "A User's line goes on their team; a Manager's own line on a Management location they "
                    "are on. Fix the Location on the Extensions tab, then run ic plan again."),
    "several_lines": ("People with more than one line",
                      "A User or Manager has one own line: keep one row per person on the Extensions tab, "
                      "then run ic plan again."),
    "plus": ("Lines written differently from the mapped line",
             "A line differs from one already mapped on that connection only by a leading +, and to the phone system "
             "those are different lines. Write it on the Extensions tab exactly as it is mapped, then run ic plan "
             "again."),
    "second_line": ("Lines that would give a User a second line",
                    "A User has one line on their team's connection: see the error for the command that replaces "
                    "it, or change the row back."),
    "not_monitored": ("Lines not monitored",
                      "Monitor calls? is No on the Extensions tab. A line already mapped stays mapped: remove it with "
                      "`ic change \"{co}\" line --email <person> --old <line>`, or in the Admin UI."),
}


def plan_sheet(d, desired, lm, defs, dflt):
    """A sheet plan's lines on the current packaging, with the model ic change uses. d: the intake; desired: the
    sheet's desired state (changed in place); lm: the live model.

    A row of the Extensions tab is planned when its owner holds a License, it is on the kind of location their
    License says (a User's team, a Manager's Management location) and that location has exactly one running
    connection. Its line goes to its owner and, on a team, to the team's First Alert and Insights Hub lines and
    holders; a row that would give a User a second line on their team's connection is an error instead. A line
    is released only when a planned row moves it to another person or connection, and then as ic change releases it (a team line another owner still has stays on the team's lists and with its holders). Nothing
    else is released: a removed row, a row not monitored or not planned leaves its line where it is. A line at a
    location that isn't on the sheet is never touched.

    Sets each person's "lines" and each team's First Alert / Insights Hub lines where they change, "lines_only"
    (people not on the sheet whose lines follow), "line_errors" and "line_warnings". Returns {planned, not_planned,
    left, without_line} for plan.md."""
    D = desired
    co = (D.get("company") or {}).get("name") or ""
    on = set(D["locations"])
    at_sheet = lambda k: bool(k) and k.split(" / ", 1)[0] in on
    base = mirror(lm, dflt, defs, D)
    was = Lines(lm, base, defs, single=True)  # the live state
    comb = copy.deepcopy(base)  # the live state with the sheet's locations and people as the sheet sets them
    for n, l in D["locations"].items():
        old = comb["locations"].get(n) or {}
        x = copy.deepcopy(l)
        x["connectors"] = copy.deepcopy(old.get("connectors") or {})
        for key, _, _ in P.LINE_KEYS:
            x[key] = P.norm_lines(old.get(key))
        comb["locations"][n] = x
    for e, u in D["users"].items():
        old = comb["users"].get(e) or {}
        x = copy.deepcopy(u)
        keep = [n for n in old.get("locations") or [] if n not in on]  # kept by the sheet diff too
        if u.get("role") != "customer_admin":
            x["locations"] = sorted(set(u.get("locations") or []) | set(keep))
            x["products"] = {**{k: v for k, v in (old.get("products") or {}).items() if k in keep}, **(u.get("products") or {})}
        x.update(lines=P.norm_lines(old.get("lines")), integration=bool(old.get("integration")))
        x.setdefault("license", None)
        comb["users"][e] = x
    now = Lines(lm, comb, defs, single=True)

    rep = {"planned": [], "not_planned": [], "left": [], "without_line": []}

    def skip(x, why, what):
        rep["not_planned"].append({"line": str(x["extension"]), "location": x.get("location_name"),
                                   "who": (x.get("user_email") or "").lower() or None, "why": why, "detail": what})
    label = lambda k: (defs.get(k) or {}).get("label", k)
    mine = {}
    for x in d.get("extensions") or []:
        if not x.get("extension") or not x.get("location_name"):
            continue
        who = (x.get("user_email") or "").lower()
        u = D["users"].get(who)
        if x.get("monitor") != "Yes":
            skip(x, "not_monitored", "")
        elif not who:
            skip(x, "no_owner", "")
        elif not u or u.get("role") == "customer_admin" or not u.get("license"):
            skip(x, "no_license", f"{who} holds no License")
        else:
            mine.setdefault(who, []).append(x)
    targets = []  # (person, location, connection key, line, "team" | "management")
    live_at = P.line_holders(base)
    plus, line_errors_first = [], []
    for who, xs in mine.items():
        key = D["users"][who]["license"]
        own = ((defs.get(key) or {}).get("plan") or {}).get("own_line")
        if len(xs) > 1:
            for x in xs:
                skip(x, "several_lines", f"{who} has {len(xs)} lines and a {label(key)} has one")
            continue
        x = xs[0]
        n = x["location_name"]
        kind = "management" if (D["locations"].get(n) or {}).get("management") else "team"
        if own != kind or n not in D["users"][who]["locations"]:
            skip(x, "wrong_place", f"{who} is a {label(key)}")
            continue
        cs = now.running(n)
        if len(cs) != 1:
            skip(x, "no_connection" if not cs else "several", "" if not cs else ", ".join(cs))
            continue
        k, line = f"{n} / {cs[0]}", str(x["extension"])
        near = sorted(y for y, at in live_at.items() if k in at and y != line and y.lstrip("+") == line.lstrip("+"))
        if near:  # "+401" and "401" are different lines to the platform: never silently one for the other
            skip(x, "plus", f"{near[0]} is mapped there")
            plus.append(f"{who}: line {line} on the Extensions tab and {near[0]} already mapped on {k} differ only by a "
                        f"leading +. Write the line on the Extensions tab exactly as it is mapped (or change the "
                        f"mapping), then run ic plan again.")
            continue
        targets.append((who, n, k, line, kind))

    # A User has one line on their team's connection: a row that would give them a second one there is refused
    # (an error, nothing added), unless another row moves the other line away. Two lines make ic change read nobody as
    # the owner of either.
    second = []
    for t_ in targets:
        who, n, k, line, kind = t_
        if kind != "team":
            continue
        have = ((base["users"].get(who) or {}).get("lines") or {}).get(k) or []
        other = [y for y in have if y != line and not any(y == t2[3] and who != t2[0] for t2 in targets)]
        if not other or line in have:
            continue  # nothing added, or a state that is already there (a warning below)
        second.append(t_)
        x = next(x for x in d.get("extensions") or [] if str(x.get("extension")) == line
                 and (x.get("user_email") or "").lower() == who)
        skip(x, "second_line", f"{who} already has {', '.join(other)} there")
        if who in was.U and was.holder(who, n):
            fix = (f"they hold {n}'s lines ({', '.join(other)}) as a {label(base['users'][who].get('license'))}: change "
                   f"their License first with ic change \"{co}\" license --email {who} --to \"{label(D['users'][who]['license'])}\" "
                   f"--team \"{n}\" --line {line}, or change the row back")
        else:
            fix = (f"replace it with ic change \"{co}\" line --email {who} --old {other[0]} --new {line}, or change "
                   f"the row back to {other[0]}")
        line_errors_first.append(f"{who} would get a second line on {k}: {line} on the Extensions tab, and "
                                 f"{', '.join(other)} already mapped there. A User has one line there, so nothing "
                                 f"is added: {fix}. Then run ic plan again.")
    targets = [t_ for t_ in targets if t_ not in second]

    owned = {}  # line -> [(person, team)]: everyone who has it on a team's connection as a non-holder, live
    for t in was.teams():
        for e, ys in was.claims(t).items():
            for y in ys:
                owned.setdefault(y, []).append((e, t))

    # (a) a row moves its line to another person or connection: released from its old owner (on the sheet, at a
    # location on the sheet) first. An old owner off the sheet keeps it; on another connection the check below names
    # the clash, on the same one they share it, as ic change allows.
    for who, n, k, line, kind in targets:
        for q, t in owned.get(line, []):
            kq = was.connection(t, need=False)
            if (q, kq) == (who, k) or q not in D["users"] or t not in on:
                continue
            if q != who and not P.same_domain(now.doms, kq, k):
                continue  # another phone system: no clash
            if now.release(t, line, leaving=q):
                for h in was.holders(t, exclude=[q]):  # live holders the sheet takes off the team hold it no more
                    if h in now.U:
                        now._drop(now.U[h].setdefault("lines", {}), kq, [line])
            now._drop(now.U[q].setdefault("lines", {}), kq, [line])
        for q in D["users"]:  # someone's own line on a Management connection
            if q in was.U and q in now.U:
                for mn, y in was._mgmt_lines(q):
                    kq = was.connection(mn, need=False)
                    if y == line and (q, kq) != (who, k) and mn in on and P.same_domain(now.doms, kq, k):
                        now._drop(now.U[q].setdefault("lines", {}), kq, [line])
        # the row's owner has the line on another team's connection without owning it there (a staged plan's pilot
        # stage keeps a line where it is until its new place is set up): released there unless someone owns it
        for kq, xs in ((base["users"].get(who) or {}).get("lines") or {}).items():
            t = kq.split(" / ", 1)[0]
            if line not in xs or kq == k or t not in on or (D["locations"].get(t) or {}).get("management") \
                    or kq != was.connection(t, need=False) or not P.same_domain(now.doms, kq, k) \
                    or line in was.team_lines(t, exclude=[who]) or (who, t) in owned.get(line, []):
                continue
            if now.release(t, line, leaving=who):
                for h in was.holders(t, exclude=[who]):
                    if h in now.U:
                        now._drop(now.U[h].setdefault("lines", {}), kq, [line])
            now._drop(now.U[who].setdefault("lines", {}), kq, [line])
    for who, n, k, line, kind in targets:
        now._add(now.U[who].setdefault("lines", {}), k, [line])
        if kind == "team":
            now.attach(n, line, exclude=[who])
        rep["planned"].append({"who": who, "license": now.U[who].get("license"), "line": line, "connection": k,
                               "kind": kind})
    for e, u in D["users"].items():  # holders on the sheet hold every line of their teams
        if u.get("role") == "customer_admin" or not u.get("active", True):
            continue
        for t in u.get("locations") or []:
            if t in now.L and not now.L[t].get("management") and now.holder(e, t):
                k = now.connection(t, need=False)
                tl = now.team_lines(t, exclude=[e]) if k else []
                if tl:
                    now._add(now.U[e].setdefault("lines", {}), k, tl)

    # never a line at a location that isn't on the sheet
    for e, x in now.U.items():
        live = P.norm_lines((lm["users"].get(e) or {}).get("lines"))
        x["lines"] = P.norm_lines({**{k: v for k, v in (x.get("lines") or {}).items() if at_sheet(k)},
                                   **{k: v for k, v in live.items() if not at_sheet(k)}})

    errors, warnings = list(line_errors_first), list(plus)
    hold = P.line_holders(now.d)
    told = set()
    for who, n, k, line, kind in targets:
        at = hold.get(line) or {}
        if line in told or not any(P.same_domain(now.doms, a, k) for a in at if a != k):
            continue
        told.add(line)
        rows_k = {t[2] for t in targets if t[3] == line}
        where = "; ".join(f"{a} ({', '.join(at[a])})" for a in sorted(at))
        others = [a for a in sorted(at) if a != k and P.same_domain(now.doms, a, k)]
        off_loc = sorted({a.split(" / ", 1)[0] for a in others if not at_sheet(a)})
        off_people = sorted({h for a in others for h in at[a] if h in now.U and h not in D["users"]})
        if len(rows_k) > 1:
            why = "the Extensions tab gives it to more than one connection. Keep one row for it"
        elif off_loc:
            why = (f"{_and_(off_loc)} {'isn' if len(off_loc) == 1 else 'aren'}'t on the sheet, so this plan leaves "
                   f"{line} there. Remove it there first (ic change \"{co}\" line --email <holder> --old {line}, or "
                   f"in the Admin UI), or add {'that location' if len(off_loc) == 1 else 'those locations'} to the "
                   f"sheet")
        elif off_people:
            why = (f"{_and_(off_people)} {'isn' if len(off_people) == 1 else 'aren'}'t on the sheet, so this plan "
                   f"leaves {line} with them. Remove it first (ic change \"{co}\" line --email "
                   f"{off_people[0]} --old {line}, or in the Admin UI), or add them to the sheet")
        else:
            why = (f"release it there first (ic change \"{co}\" line --email <holder> --old {line}, or in the Admin "
                   f"UI)")
        errors.append(f"Line {line} would be on more than one phone-system connection: {where}. A line sits on one "
                      f"connection: {why}, then run ic plan again.")
    rows = {}
    for x in rep["not_planned"]:
        if x.get("who"):
            rows.setdefault(x["who"], []).append(x)
    for e, u in D["users"].items():
        if u.get("role") == "customer_admin" or not u.get("license") or not u.get("active", True):
            continue
        own = ((defs.get(u["license"]) or {}).get("plan") or {}).get("own_line")
        mylines = now.U[e].get("lines") or {}
        teams = [t for t in u.get("locations") or [] if not (D["locations"].get(t) or {}).get("management")]
        for t in sorted(n for n in on if not D["locations"][n].get("management") and n not in (u.get("locations") or [])):
            left = sorted({x for c in (lm["locations"].get(t) or {}).get("connectors") or {}
                           for x in mylines.get(f"{t} / {c}") or []})
            if not left:
                continue
            lu = was.U.get(e) or {}
            owner = (t in (lu.get("locations") or []) and not was.holder(e, t)
                     and AFTER_CALL in ((lu.get("products") or {}).get(t) or []))  # decided from the live state
            if owner:
                held = rows.get(e, [])
                if held and held[0]["why"] in ("no_connection", "several"):
                    fix = (f"{held[0]['location']} needs exactly one running phone-system connection first (ic change "
                           f"\"{co}\" add-connection --team \"{held[0]['location']}\" ...; it has "
                           f"{'none' if held[0]['why'] == 'no_connection' else 'several'}), then run ic plan again")
                elif held:
                    fix = (f"{e}'s row for {held[0]['line']} at {held[0]['location']} isn't planned "
                           f"({NOT_PLANNED[held[0]['why']][0].lower()}): fix it on the Extensions tab, then run ic plan "
                           f"again")
                else:
                    fix = (f"Add a row on the Extensions tab that moves the line to {e}'s new place (their team, or the "
                           f"Management location for a Manager), or remove it first with ic change \"{co}\" line "
                           f"--email {e} --old {left[0]} (or in the Admin UI), then run ic plan again")
                errors.append(f"{e} moves from {t} to {', '.join(teams) or 'no team'} and would keep line(s) "
                              f"{', '.join(left)} on {t}'s connection, where nothing would ever release them. {fix}.")
            else:
                warnings.append(f"{e} leaves {t} and keeps its line(s) {', '.join(left)}: remove them with ic change "
                                f"\"{co}\" line --email {e} --old <line>, or in the Admin UI, if they shouldn't see "
                                f"those calls.")
        if own == "team":
            for t in teams:
                for c in sorted((lm["locations"].get(t) or {}).get("connectors") or {}):
                    k = f"{t} / {c}"
                    if len(mylines.get(k) or []) > 1:
                        warnings.append(f"{e} has {len(mylines[k])} lines on {k} ({', '.join(mylines[k])}), so ic "
                                        f"change won't read them as the owner of any: remove the extra line with ic "
                                        f"change \"{co}\" line --email {e} --old <line>, or in the Admin UI.")

    for n, l in D["locations"].items():
        for key, _, _ in P.LINE_KEYS:
            new = P.norm_lines(now.L[n].get(key))
            if new != P.norm_lines((lm["locations"].get(n) or {}).get(key)):
                l[key] = new
            else:
                l.pop(key, None)
    for e, u in D["users"].items():
        new = P.norm_lines(now.U[e].get("lines"))
        if new != P.norm_lines((lm["users"].get(e) or {}).get("lines")):
            u["lines"] = new
        else:
            u.pop("lines", None)
    others = {}
    for e, x in now.U.items():
        new = P.norm_lines(x.get("lines"))
        if e not in D["users"] and new != P.norm_lines((lm["users"].get(e) or {}).get("lines")):
            others[e] = new
    for k in ("lines_only", "line_errors", "line_warnings", "lines_mapped"):
        D.pop(k, None)  # lines_mapped: written by an earlier version of ic, no longer used
    if others:
        D["lines_only"] = {"people": others}
    if errors:
        D["line_errors"] = errors
    if warnings:
        D["line_warnings"] = warnings

    named = {(x.get("user_email") or "").lower() for x in d.get("extensions") or []}
    for e, u in D["users"].items():
        if e in named or u.get("role") == "customer_admin" or not u.get("license"):
            continue
        own = ((defs.get(u["license"]) or {}).get("plan") or {}).get("own_line")
        k_own = [now.connection(t, need=False) for t in u.get("locations") or []
                 if (D["locations"].get(t) or {}).get("management") == (own == "management")]
        if not any((now.U[e].get("lines") or {}).get(k) for k in k_own if k):
            rep["without_line"].append({"who": e, "license": u["license"], "own_line": own})

    # left unchanged: lines no item of this plan changes (from the result, not the live state)
    h0, h1 = P.line_holders(base), P.line_holders(now.d)
    norm = lambda at: {k: sorted(v) for k, v in (at or {}).items()}
    byk = {}
    for y in sorted(set(h0) | set(h1)):
        if y not in {t[3] for t in targets} and norm(h0.get(y)) == norm(h1.get(y)):
            for k in h0.get(y) or {}:
                byk.setdefault(k, set()).add(y)
    rep["left"] = [f"Lines on {k} that this plan doesn't change: {', '.join(sorted(v))}" for k, v in sorted(byk.items())]
    rep["company"] = co
    return rep


def _and_(xs):
    xs = list(xs)
    return ", ".join(xs[:-1]) + " and " + xs[-1] if len(xs) > 1 else (xs[0] if xs else "")


def not_planned_items(rep):
    """The lines a sheet plan doesn't map, as plan items for 'Not done by this plan': one per reason."""
    out = []
    co = rep.get("company") or "<company>"
    for why, (item, todo) in NOT_PLANNED.items():
        xs = [x for x in rep.get("not_planned") or [] if x["why"] == why]
        if xs:
            out.append({"item": item, "why": todo.replace("{co}", co),
                        "detail": "; ".join(f"{x['line']} at {x['location']}" +
                                            (f" ({x['who']})" if x.get("who") else "") +
                                            (f": {x['detail']}" if x.get("detail") else "") for x in xs)})
    if rep.get("without_line"):
        out.append({"item": "People with no own line",
                    "detail": ", ".join(x["who"] for x in rep["without_line"]),
                    "why": "A User sees no calls until their line is mapped; a Manager sees their teams' "
                           "lines. Add the line on the Extensions tab and run ic plan again, or later with "
                           f"`ic change \"{co}\" line --email <person> --new <line>`."})
    return out
