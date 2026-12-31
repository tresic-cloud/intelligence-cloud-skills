"""Maintenance changes (ic change): one change to a live company, planned like a sheet.

mirror() turns the live state into a desired state that plans no change. A Change then edits that desired state
(add, remove or move a person, change a License or a line, add a team, add, stop or restart a phone-system
connection, or update its API key) and plan.build_change turns it into an ordinary plan: approval, staged apply, verify and revert work as
for a sheet. Nothing here calls the API or the keychain.

Lines follow the model in lines.py (who owns and who holds which line), which sheet plans use too.
"""
import collections, copy, re
from . import plan as P, sheet as _sheet
from .lines import AFTER_CALL, LOC_FIELDS, ChangeError, Lines, mirror  # noqa: F401  (shared with sheet plans)

EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
TYPES = ("team", "site", "home_office", "management")
CONNECTOR_TYPE = "netsapiens"  # the phone-system connection type ic creates unless --type says otherwise


# ----------------------------------------------------------------------------- changes
class Change(Lines):
    def __init__(self, lm, dflt, defs, prior=None):
        self.dflt, self.prior = dflt, prior or {}
        self.base = mirror(lm, dflt, defs, prior)
        super().__init__(lm, copy.deepcopy(self.base), defs)
        self.source = ""
        self.actions = []  # items that are no state difference (plan.diff): a connection's key update
        self.raw = {}      # the pulled live state (plan_change sets it): a connection's status, which the model leaves out

    # ------------------------------------------------------------ lookups
    def team(self, name):
        if name in self.L and not self.L[name].get("management") and not self.L[name].get("active", True):
            raise ChangeError(f"{name} is deactivated.")
        hit = [n for n in self.teams() if n == name] or [n for n in self.teams() if n.lower() == (name or "").strip().lower()]
        if len(hit) == 1:
            return hit[0]
        raise ChangeError(f"No team \"{name}\". Teams: {', '.join(sorted(self.teams())) or 'none'}.")

    def person(self, email, active=True):
        e = check_email(email)
        u = self.U.get(e)
        if not u:
            raise ChangeError(f"{e} isn't a person of this company.")
        if active and not u.get("active", True):
            raise ChangeError(f"{e} is deactivated.")
        return e, u

    def lic(self, value):
        k = _sheet.license_key(value, self.defs)
        if not k:
            raise ChangeError(f"No License \"{value}\". Licenses: {', '.join(v['label'] for v in self.defs.values())}.")
        return k

    def label(self, k):
        return (self.defs.get(k) or {}).get("label", k)

    def plan_of(self, k):
        return (self.defs.get(k) or {}).get("plan") or {}

    # ------------------------------------------------------------ alert groups
    def emptied_groups(self, e, locs):
        """Notes for teams whose alert groups this person leaves with nobody of a manager-group licence in them."""
        mgr = [k for k, v in self.defs.items() if ((v.get("plan") or {}).get("groups_at") or {}).get("team") == "manager_groups"]
        lab = " or ".join(self.label(k) for k in mgr) or "manager"
        mine = {tuple(x) for x in self.U[e].get("groups") or []}
        out = []
        for n in locs:
            if n not in self.L or self.L[n].get("management"):
                continue
            sent = sorted({g for r in (self.L[n].get("rules") or {}).values() for g in r["groups"]})
            empty = [g for g in sent if (n, g) in mine and not any(
                q != e and u.get("active", True) and u.get("license") in mgr and [n, g] in [list(x) for x in u.get("groups") or []]
                for q, u in self.U.items())]
            if empty:
                out.append(f"{n} has no {lab} left in {', '.join(empty)}; its alerts were not changed.")
        return out

    def _spread(self, loc, line, e):
        """The line is on the team's First Alert / Insights Hub lines or with one of its holders (besides e)."""
        k = self.connection(loc, need=False)
        return bool(k) and (any(line in ((self.L[loc].get(k2) or {}).get(k) or []) for k2, _, _ in P.LINE_KEYS) or
                            any(line in ((self.U[h].get("lines") or {}).get(k) or []) for h in self.holders(loc, exclude=[e])))

    # ------------------------------------------------------------ access by licence
    def _locs_for_scope(self):
        return [{"location_name": n, "location_type": l.get("location_type") or ("management" if l.get("management") else "team"),
                 "site": l.get("site")} for n, l in self.L.items()]

    def _top(self):
        rg = self.d.get("reports_groups") or []
        rl = sorted(n for n, l in self.L.items() if l.get("management") and any(g in l["groups"] for g in rg))
        return [n for n in rl if not self.L[n].get("site")] or rl

    def in_reports(self, e):
        rg = self.d.get("reports_groups") or []
        return any([n, g] in [list(x) for x in self.U[e].get("groups") or []] for n in self._top() for g in rg)

    def access(self, e, key, teams, reports=False):
        """Locations, products and groups the licence gives at these teams (plan.license_access)."""
        _, m = _sheet.person_scope(list(teams), self._locs_for_scope())
        products = sorted((self.d.get("company") or {}).get("products") or [])
        errs, acc = P.license_access(e, self.defs[key], list(teams), m, self.L, products, self._top(),
                                     self.d.get("reports_groups") or [], reports)
        if errs or acc is None:
            raise ChangeError(errs[0] if errs else f"{e}: the {self.label(key)} can't be set up here.")
        return acc, m

    def _has_products(self, e, key, teams):
        """False when someone recognised by an older product set of their License lacks what it gives today."""
        if not teams or not self.plan_of(key).get("also_matches"):
            return True
        acc, _ = self.access(e, key, teams)
        have = self.U[e].get("products") or {}
        return all(sorted(have.get(t) or []) == acc["products"].get(t) for t in teams)

    def _set_access(self, e, key, acc):
        self.U[e].update(license=key, locations=acc["locations"], products=acc["products"], groups=acc["groups"])

    # ------------------------------------------------------------ operations
    def add_person(self, email, first_name, last_name, license, teams, line=None, company_reports=False, invite=True):
        e = check_email(email)
        key = self.lic(license)
        lp = self.plan_of(key)
        ts = _uniq(self.team(t) for t in teams or [])
        if not ts:
            raise ChangeError("Name the person's team with --team.")
        if line is not None:
            line = check_line(line)
        if company_reports and not lp.get("company_reports"):
            ok = [v["label"] for v in self.defs.values() if (v.get("plan") or {}).get("company_reports")]
            raise ChangeError(f"Company reports is for {' or '.join(ok) or 'nobody'}s.")
        u = self.U.get(e)
        lu = self.lm["users"].get(e) or {}
        # someone created by an earlier, stopped run (never signed in, nothing in place yet) is carried on with
        pending = lu.get("invited") and not any((u or {}).get("products", {}).values()) and not (u or {}).get("lines")
        if u and u.get("active", True) and (u.get("locations") or u.get("role") == "customer_admin") and not pending:
            raise ChangeError(f"{e} is already set up. To change what they have use ic change ... license or move-person.")
        if u and u.get("role") not in (None, "frontline_user"):
            raise ChangeError(f"{e} is an admin; Licenses are for Users.")
        own = lp.get("own_line")
        if own == "team" and len(ts) != 1:
            raise ChangeError(f"A {self.label(key)} is on exactly one team.")
        new = u is None
        if new:
            if not first_name or not last_name:
                raise ChangeError("A new person needs --first-name and --last-name.")
            u = self.U[e] = {"first_name": first_name, "last_name": last_name, "role": "frontline_user", "active": True,
                             "locations": [], "products": {}, "groups": [], "alert_email": False, "lines": {},
                             "invite": False, "invite_after": bool(invite), "kind": "person", "integration": False,
                             "license": None}
        else:
            u.update(active=True, first_name=first_name or u.get("first_name"), last_name=last_name or u.get("last_name"))
            if lu.get("invited"):  # never signed in: alert email off, and the invitation if none ever went out
                u["alert_email"] = False
                u["invite_after"] = bool(invite) and not lu.get("invitation_sent")
        acc, m = self.access(e, key, ts, company_reports)
        if line:
            self.line_free(e, line, self.connection(ts[0]) if own == "team" else
                           (self.connection(m[0]) if own == "management" and m else None))
        self._set_access(e, key, acc)
        if own == "team":
            if line:
                u["lines"] = {self.connection(ts[0]): [line]}
                self.attach(ts[0], line, exclude=[e])
            else:
                self.notes.append(f"{e} sees no calls until a line is mapped: ic change ... line, or add it with --line.")
        if (self.defs[key].get("call_access") == "location") or own == "management":
            if own == "management" and line and not m:
                raise ChangeError(f"A {self.label(key)}'s own line goes on a Management location; there is none.")
            u["lines"] = self._holder_lines(e, ts, line if own == "management" else None, m[0] if m else None)
            if own == "management" and not line:
                self._no_own_line(e, u)
        self.source = f"add {self.label(key)} {e} on {', '.join(ts)}"

    def _no_own_line(self, e, u):
        team = sorted({x for v in (u["lines"] or {}).values() for x in v})
        self.notes.append((f"The line(s) mapped to {e} are the team's ({', '.join(team)}). " if team else "")
                          + f"{e} has no line of their own; add one later with ic change ... line.")

    def remove_person(self, email, keep_lines=False):
        e, u = self.person(email, active=False)
        if not u.get("active", True) and not u.get("lines") and not u.get("groups"):
            raise ChangeError(f"{e} is already deactivated.")
        if e == ((self.d.get("company") or {}).get("contact_email") or "").lower():
            raise ChangeError(f"{e} is the company's primary contact: make someone else the primary contact in the app "
                              f"first.")
        admins = [x for x, v in self.U.items() if v.get("role") == "customer_admin" and v.get("active", True)]
        if u.get("role") == "customer_admin" and u.get("active", True) and admins == [e]:
            raise ChangeError(f"{e} is the company's last active admin: add another admin first.")
        if u.get("active", True):
            self.notes += self.emptied_groups(e, u["locations"])
        released = []
        if not keep_lines and u.get("active", True):
            for t in u["locations"]:
                for line in (self.own_lines(e, t) if t in self.L and not self.L[t].get("management") else []):
                    spread = self._spread(t, line, e)
                    if self.release(t, line, leaving=e) and spread:  # owner-aware: kept where another non-holder has it
                        released.append(line)
        if released:
            self.notes.append(f"Released {', '.join(released)} from the team's First Alert, Insights Hub and holders.")
        u.update(groups=[], lines={}, active=False)
        self.source = f"remove {e}"

    def move_person(self, email, from_team, to_team):
        e, u = self.person(email)
        src, dst = self.team(from_team), self.team(to_team)
        if src == dst:
            raise ChangeError("--from and --to are the same team.")
        if src not in u["locations"]:
            raise ChangeError(f"{e} isn't on {src}" + (f"; they are on {dst} already." if dst in u["locations"] else "."))
        if u.get("integration"):
            raise ChangeError(f"{e} is an integration user: they are on every team already.")
        key = u.get("license")
        if not key:
            raise ChangeError(f"{e} has no recognised License: fix it with ic change ... license first.")
        reports = self.in_reports(e)
        teams = [t for t in u["locations"] if t in self.L and not self.L[t].get("management") and t != src]
        teams = _uniq(teams + [dst])
        self.notes.append(f"Call history stays with {src}: calls captured before the move remain there.")
        self.notes.append(f"If they hold open tasks at {src}, the apply stops there: move them in the Admin UI, which asks who "
                          "takes the tasks.")
        if self.holder(e, src):
            self.notes += self.emptied_groups(e, [src])
            acc, _ = self.access(e, key, teams, reports)
            self._set_access(e, key, acc)
            at_src = {f"{src} / {c}" for c in (self.lm["locations"].get(src) or {}).get("connectors") or {}}
            lines = {k: v for k, v in (u.get("lines") or {}).items() if k not in at_src}
            conn = self.connection(dst, need=False)
            if conn:
                self._add(lines, conn, self.team_lines(dst, exclude=[e]))
            u["lines"] = P.norm_lines(lines)
        else:
            sconn = self.connection(src, need=False)
            held = ((u.get("lines") or {}).get(sconn) or []) if sconn else []
            if not held and not self.connection(dst, need=False):  # no line to carry and nowhere to put one yet
                acc, _ = self.access(e, key, teams, reports)
                self._set_access(e, key, acc)
                self.notes.append(f"{e} has no line: they see no calls at {dst} until one is mapped.")
                self.source = f"move {e} from {src} to {dst}"
                return
            dconn = self.connection(dst)
            nums = sorted(set(held) | set((u.get("lines") or {}).get(dconn) or []))
            if len(nums) != 1:
                raise ChangeError(f"{e} should hold exactly one line to carry and holds {len(nums)} "
                                  f"({', '.join(nums) or 'none'}). Remove the extra one first with ic change ... line "
                                  f"--email {e} --old <line> (or in the Admin UI).")
            line = nums[0]
            shared = sorted(q for q, xs in self.claims(src, exclude=[e]).items() if line in xs) if sconn else []
            if shared and sconn != dconn:
                raise ChangeError(f"{line} is also {_and(shared)}'s line at {src}. A line sits on one connection, so it "
                                  f"can't move to {dst} while they have it there: remove it from one of them first "
                                  f"with ic change ... line --email <person> --old {line} (or in the Admin UI).")
            if sconn:
                self.release(src, line, leaving=e)
            acc, _ = self.access(e, key, teams, reports)
            self._set_access(e, key, acc)
            lines = {k: v for k, v in (u.get("lines") or {}).items() if k != sconn}
            self._add(lines, dconn, [line])
            u["lines"] = lines
            self.attach(dst, line, exclude=[e])
        self.source = f"move {e} from {src} to {dst}"

    def change_license(self, email, to, teams=None, line=None):
        e, u = self.person(email)
        if u.get("role") != "frontline_user":
            raise ChangeError(f"{e} is an admin; Licenses are for Users.")
        if u.get("integration"):
            raise ChangeError(f"{e} is an integration user; it holds no License.")
        key = self.lic(to)
        if line is not None:
            line = check_line(line)
        cur = [t for t in u["locations"] if t in self.L and not self.L[t].get("management")]
        ts = _uniq(self.team(t) for t in teams) if teams else cur
        if u.get("license") == key and not teams and line is None and self._has_products(e, key, cur):
            raise ChangeError(f"{e} is a {self.label(key)} already.")
        if not ts:
            raise ChangeError(f"{e} is on no team: name one with --team.")
        own_kind = self.plan_of(key).get("own_line")
        mg_nums = self._mgmt_lines(e)
        had = P.norm_lines(u.get("lines"))
        doubt = []  # lines on team connections that are neither provably theirs nor a team's: left on them
        if own_kind == "management":
            # their own line: on Management already, or a line on a team connection that is provably theirs: no
            # other non-holder there has it, and it is either theirs as that team's owner or on none of its lists
            stray = []
            for t in self.teams():
                conn = self.connection(t, need=False)
                if not conn:
                    continue
                claimed = set(self.team_lines(t, exclude=[e]))
                listed = {x for k2, _, _ in P.LINE_KEYS for x in (self.L[t].get(k2) or {}).get(conn) or []}
                others = {x for h in self.holders(t, exclude=[e]) for x in (self.U[h].get("lines") or {}).get(conn) or []}
                owner = bool(self.own_lines(e, t))
                for x in (u.get("lines") or {}).get(conn) or []:
                    if x in claimed:
                        continue
                    if owner or (x not in listed and x not in others):
                        stray.append((t, x))
                    else:
                        doubt.append((conn, x))
            if not line and not mg_nums and len({x for _, x in stray}) > 1:
                raise ChangeError(f"{e} has {len(stray)} lines of their own on team connections "
                                  f"({', '.join(x for _, x in stray)}): name the one to keep with --line, or remove "
                                  f"the others first with ic change ... line --email {e} --old <line>.")
            own = line or (mg_nums[0][1] if mg_nums else (stray[0][1] if stray else None))
            former = [t for t in cur if t not in ts]
            self.notes += self.emptied_groups(e, former)
            reports = self.in_reports(e)
            for t, x in stray:
                spread = self._spread(t, x, e)
                if self.release(t, x, leaving=e) and spread:
                    self.notes.append(f"Released {x} from {t}'s First Alert and Insights Hub lines and its holders: it "
                                      f"was {e}'s own line there and nobody else at {t} has it.")
            acc, m = self.access(e, key, ts, reports)
            if own and not m:
                raise ChangeError(f"A {self.label(key)}'s own line goes on a Management location; there is none.")
            if line:
                self.line_free(e, line, self.connection(m[0]))
            self._set_access(e, key, acc)
            u["lines"] = self._holder_lines(e, ts, own, m[0] if own else None)
            for k, x in doubt:
                self._add(u["lines"], k, [x])
            if not own:
                self._no_own_line(e, u)
        elif own_kind == "team":
            if teams and len(ts) != 1:
                raise ChangeError(f"A {self.label(key)} is on exactly one team: name one with --team.")
            if len(ts) != 1:
                raise ChangeError(f"{e} is on {len(ts)} teams and a {self.label(key)} is on one: name it with --team.")
            keep = ts[0]
            conn = self.connection(keep)
            self.several(e, keep, f"a change to {self.label(key)}")
            mine = self.own_lines(e, keep)  # their own line there today (none for someone holding the team's lines)
            own = line or (mg_nums[0][1] if mg_nums else (mine[0] if mine else None))
            if not own:
                raise ChangeError(f"{e} has no own line to keep: give one with --line.")
            if line:
                self.line_free(e, line, conn)
            # their own line(s) today that this one replaces (a User given another line, or another team)
            olds = [(t, x) for t in cur for x in self.own_lines(e, t) if (t, x) != (keep, own)]
            for t, x in olds:
                spread = self._spread(t, x, e)
                if self.release(t, x, leaving=e):
                    if spread:
                        self.notes.append(f"Released {x} from {t}'s First Alert and Insights Hub lines and its holders: "
                                          f"{own} replaces it as {e}'s line and nobody else at {t} has it.")
                elif spread:
                    self.notes.append(f"{x} stays on {t}'s First Alert and Insights Hub lines and with its holders: "
                                      f"someone else there still has it.")
            self.notes += self.emptied_groups(e, cur)
            acc, _ = self.access(e, key, [keep])
            self._set_access(e, key, acc)
            u["lines"] = {conn: [own]}
            self.attach(keep, own, exclude=[e])
        else:
            raise ChangeError(f"ic change can't place the own line of a {self.label(key)}.")
        now = P.norm_lines(u.get("lines"))
        gone = [f"{x} ({k})" for k, xs in had.items() for x in xs if x not in (now.get(k) or [])]
        if gone:
            self.notes.append(f"{e} no longer has {_and(gone)}.")
        if mg_nums and own_kind == "team" and own == mg_nums[0][1]:
            self.notes.append(f"{own} moves from {mg_nums[0][0]} to {keep}: it is {e}'s own line.")
        if doubt:
            self.notes.append(f"Left on {e}: {_and(f'{x} ({k})' for k, x in doubt)}, which is neither provably theirs nor "
                              f"a line of a team they hold. Remove it with ic change ... line --email {e} --old <line> "
                              f"if they shouldn't have it.")
        self.source = f"{e} to {self.label(key)}"

    def change_line(self, email, old, new):
        if new is None:
            if old is None:
                raise ChangeError("Give --new N for a first line, --old N --new N to replace one, or --old N alone to "
                                  "remove one.")
            return self.remove_line(email, old)
        e, u = self.person(email)
        if old is None:  # a first line: the person's License decides where it goes
            if not u.get("license"):
                raise ChangeError(f"{e} matches no License: give them one with ic change ... license --line.")
            if (self.defs.get(u["license"]) or {}).get("call_access") == "location":
                have = sorted({x for _, x in self._mgmt_lines(e)})
            else:
                have = sorted({x for t in u["locations"] if t in self.L and not self.L[t].get("management")
                               for x in self.own_lines(e, t)})
            if len(have) == 1:
                raise ChangeError(f"{e} already has line {have[0]}: to replace it use ic change ... line --email {e} "
                                  f"--old {have[0]} --new {check_line(new)}. Adding a second line isn't supported.")
            if have:
                raise ChangeError(f"{e} has {len(have)} lines ({', '.join(have)}): remove the extra ones with ic change "
                                  f"... line --email {e} --old <line>, then replace the one left with --old <line> "
                                  f"--new {check_line(new)}.")
            self.change_license(e, self.label(u["license"]), None, new)
            self.source = f"{e}: line {check_line(new)}"
            return
        old, new = check_line(old), check_line(new)
        if old == new:
            raise ChangeError("--old and --new are the same line.")
        if u.get("integration"):
            raise ChangeError(f"{e} is an integration user: it holds every line and has none of its own.")
        lines = u.setdefault("lines", {})
        self.source = f"{e}: line {old} to {new}"
        if u.get("license") and (self.defs.get(u["license"]) or {}).get("call_access") == "location" or \
                not u.get("license") and any(self.holder(e, t) for t in self.teams()):
            mine = self._mgmt_lines(e)
            hit = [n for n, x in mine if x in (old, new)]
            if not hit:
                raise ChangeError(f"{old} isn't {e}'s own line; a team line changes with the person who owns it.")
            conn = self.connection(hit[0])
            self.line_free(e, new, conn)
            if old in (lines.get(conn) or []):
                lines[conn] = sorted({new if x == old else x for x in lines[conn]})
            return
        team = next((t for t in u["locations"] if t in self.L and not self.L[t].get("management")
                     and self.connection(t, need=False)
                     and ({old, new} & set(lines.get(self.connection(t, need=False)) or []))), None)
        if team is None:
            raise ChangeError(f"{old} isn't one of {e}'s lines.")
        conn = self.connection(team)
        self.line_free(e, new, conn)
        shared = old in self.team_lines(team, exclude=[e])
        if old in (lines.get(conn) or []):
            lines[conn] = sorted({new if x == old else x for x in lines[conn]})

        def swap(target, k):
            have = target.get(k) or []
            out = list(have) if shared else [x for x in have if x != old]
            target[k] = sorted(set(out) | {new})
        for h in self.holders(team, exclude=[e]):
            swap(self.U[h].setdefault("lines", {}), conn)
        for key in self._product_lists(team):
            swap(self.L[team].setdefault(key, {}), conn)

    def remove_line(self, email, old):
        """A line off the person: released from the team's First Alert and Insights Hub lines and its holders unless
        another owner at the team still has it; a Manager's own line comes off them only. Works on a deactivated
        person too (lines left mapped on them)."""
        e, u = self.person(email, active=False)
        if not u.get("active", True):
            self.notes.append(f"{e} is deactivated; the line comes off them all the same.")
        old = check_line(old)
        if u.get("integration"):
            raise ChangeError(f"{e} is an integration user: it holds every line and has none of its own.")
        at = sorted(k for k, v in (u.get("lines") or {}).items() if old in v)
        if not at:
            raise ChangeError(f"{old} isn't one of {e}'s lines.")
        if self.pick:
            if not any(k.split(" / ", 1)[1] == self.pick for k in at):
                raise ChangeError(f"{old} isn't on a connection named {self.pick}: {e} has it on {', '.join(at)}.")
            at = [k for k in at if k.split(" / ", 1)[1] == self.pick]
        for k in at:
            loc = k.split(" / ", 1)[0]
            team = loc in self.L and not self.L[loc].get("management")
            if team and loc in u["locations"] and self.holder(e, loc):
                raise ChangeError(f"{old} is a line of {loc}, which {e} holds as one of its team's lines: it changes "
                                  f"with the person who owns it.")
            if team and k == self.connection(loc, need=False):
                spread = self._spread(loc, old, e)
                if self.release(loc, old, leaving=e):
                    if spread:
                        self.notes.append(f"Released {old} from {loc}'s First Alert and Insights Hub lines and its "
                                          f"holders too: nobody else at {loc} has it.")
                elif spread:
                    self.notes.append(f"{old} stays on {loc}'s First Alert and Insights Hub lines and with its holders: "
                                      f"another owner there still has it.")
            self._drop(u["lines"], k, [old])  # on a Management connection (a Manager's own line): theirs only
        self.notes.append(f"{e} sees no calls on {old} from now on." +
                          ("" if u["lines"] or not u.get("active", True)
                           or (self.defs.get(u.get("license")) or {}).get("call_access") == "location"
                           else f" {e} has no line left and sees no calls until one is mapped (ic change ... line --new)."))
        self.source = f"{e}: remove line {old}"

    def add_team(self, name, location_type="team", department=None, site=None, vertical=None, **address):
        name = (name or "").strip()
        if not name:
            raise ChangeError("Name the new location with --name.")
        if name in self.L or name.lower() in {n.lower() for n in self.L}:
            raise ChangeError(f"{name} exists already.")
        location_type = location_type or "team"
        if location_type not in TYPES:
            raise ChangeError(f"--type is one of {', '.join(TYPES)}.")
        if not vertical:
            vs = collections.Counter(self.L[n].get("vertical") for n in self.teams() if self.L[n].get("vertical"))
            vertical = vs.most_common(1)[0][0] if vs else None
        if not vertical:
            raise ChangeError("No team has an industry to copy: give one with --vertical.")
        up = None
        if self.prior.get("alert_set") not in (None, "default"):
            up = P.standard_sets().get(self.prior["alert_set"])
        products = sorted((self.d.get("company") or {}).get("products") or [])
        row = {"location_name": name, "location_type": location_type, "department": department, "site": site,
               "vertical": vertical, **{k: v for k, v in address.items() if v}}
        self.L[name] = P.location_entry(row, vertical, products, self.dflt, up, None, self.notes)
        for key, _, _ in P.LINE_KEYS:
            self.L[name].setdefault(key, {})
        if location_type != "management":
            self.notes.append(f"{name} has no phone-system connection yet: add it before adding people with lines there.")
        self.source = f"add {location_type.replace('_', ' ')} {name}"


    # ------------------------------------------------------------ phone-system connections
    def place(self, name):
        """An active location of any type: connections sit at teams and at Management locations."""
        act = [n for n, l in self.L.items() if l.get("active", True)]
        want = (name or "").strip().lower()
        hit = [n for n in act if n == name] or [n for n in act if n.lower() == want]
        if len(hit) == 1:
            return hit[0]
        if any(n.lower() == want for n in self.L):
            raise ChangeError(f"{name} is deactivated.")
        raise ChangeError(f"No location \"{name}\". Locations: {', '.join(sorted(act)) or 'none'}.")

    def conn_at(self, loc, name):
        cs = self.L[loc].get("connectors") or {}
        want = " ".join((name or "").split()).lower()
        hit = [c for c in cs if c == name] or [c for c in cs if c.lower() == want]
        if len(hit) == 1:
            return hit[0]
        raise ChangeError(f"No phone-system connection \"{name}\" at {loc}. Connections there: "
                          f"{', '.join(sorted(cs)) or 'none'}.")

    def _running_same_domain(self, loc, domain, but=None):
        d = (domain or "").lower()
        return sorted(c for c, x in (self.L[loc].get("connectors") or {}).items()
                      if c != but and d and not x.get("stopped") and (x.get("domain") or "").lower() == d)

    def add_connection(self, team, name, domain, api_url, type=None):
        loc = self.place(team)
        name = " ".join((name or "").split())
        if not name or len(name) > 100 or " / " in name:
            raise ChangeError("Name the connection with --name (up to 100 characters, no \" / \").")
        cs = self.L[loc].setdefault("connectors", {})
        if name.lower() in {c.lower() for c in cs}:
            raise ChangeError(f"{loc} has a connection named {name} already (running or stopped): choose another name.")
        domain = (domain or "").strip()
        why = P.bad_domain(domain) or P.bad_api_url((api_url or "").strip())
        if why:
            raise ChangeError(why + ".")
        api_url = api_url.strip()
        typ = (type or CONNECTOR_TYPE).strip().lower()
        if not re.fullmatch(P.CONNECTOR_TYPE, typ):
            raise ChangeError(f"\"{type}\" isn't a connection type.")
        same = self._running_same_domain(loc, domain)
        if same:
            raise ChangeError(f"{loc} has a running connection for {domain} already ({', '.join(same)}): a location has "
                              f"one running connection per phone-system domain. Use it, or stop it first.")
        # the address first: what follows a typed value in the plan file is a fixed word (the scrub reads across fields)
        cs[name] = {"api_url": api_url, "type": typ, "domain": domain, "stopped": False}
        self.notes.append(f"Lines are mapped to {name} separately once it is running (ic change ... add-person, line "
                          f"or license).")
        self.source = f"add connection {name} at {loc}"

    def stop_connection(self, team, name, release_lines=False):
        loc = self.place(team)
        c = self.conn_at(loc, name)
        x = self.L[loc]["connectors"][c]
        if x.get("stopped"):
            raise ChangeError(f"{c} at {loc} is stopped already.")
        k = f"{loc} / {c}"
        people = sorted(e for e, u in self.U.items() if (u.get("lines") or {}).get(k))
        lists = [(label, sum(len((l.get(key) or {}).get(k) or []) for l in self.L.values())) for key, _, label in P.LINE_KEYS]
        if people or any(v for _, v in lists):
            parts = ([f"{len(people)} {'person' if len(people) == 1 else 'people'}"] if people else []) + \
                    [f"{v} {label} line{'s' if v != 1 else ''}" for label, v in lists if v]
            if not release_lines:
                raise ChangeError(f"Lines are still mapped on {k}: {P._and(parts)}. Release them first, or plan the stop "
                                  f"with --release-lines.")
            for e in people:
                self.U[e]["lines"].pop(k, None)
            for l in self.L.values():
                for key, _, _ in P.LINE_KEYS:
                    (l.get(key) or {}).pop(k, None)
            self.notes.append(f"Released from {c} before it stops: {P._and(parts)}. Those lines show no new calls until "
                              f"they are mapped on another connection.")
        x["stopped"] = True
        self.notes.append(f"Calls already captured on {c} stay; new calls on it are not captured while it is stopped.")
        self.source = f"stop connection {c} at {loc}"

    def restart_connection(self, team, name):
        loc = self.place(team)
        c = self.conn_at(loc, name)
        x = self.L[loc]["connectors"][c]
        if not x.get("stopped"):
            raise ChangeError(f"{c} at {loc} is running already.")
        same = self._running_same_domain(loc, x.get("domain"), but=c)
        if same:
            raise ChangeError(f"{loc} has a running connection for {x['domain']} already ({', '.join(same)}): a location "
                              f"has one running connection per phone-system domain. Stop it first.")
        x["stopped"] = False
        self.source = f"restart connection {c} at {loc}"

    def update_connection_key(self, team, name, api_url=None, domain=None):
        """A new API key for a connection: a mistyped key (the connection reports an error) or a rotated one. The key
        is typed with ic connector key; --api-url and --domain are sent with it only when given. An action, not a
        state difference: the desired state is left as it is."""
        loc = self.place(team)
        if "(not visible)" in (name or "").lower():
            raise ChangeError(f"{name} is a connection ic can't read (it is only named by lines mapped on it, at a "
                              f"location ic can't list): its key can't be updated with ic. Update it in the app.")
        c = self.conn_at(loc, name)
        x = self.L[loc]["connectors"][c]
        api_url = (api_url or "").strip() or None
        domain = (domain or "").strip() or None
        why = (domain and P.bad_domain(domain)) or (api_url and P.bad_api_url(api_url))
        if why:
            raise ChangeError(why + ".")
        if domain and not x.get("stopped") and domain.lower() != (x.get("domain") or "").lower():
            same = self._running_same_domain(loc, domain, but=c)
            if same:
                raise ChangeError(f"{loc} has a running connection for {domain} already ({', '.join(same)}): a location "
                                  f"has one running connection per phone-system domain.")
        self.actions.append({"kind": "connector.key", "loc": loc, "name": c, "api_url": api_url, "domain": domain,
                             "stopped": bool(x.get("stopped"))})
        if x.get("stopped"):
            self.notes.append(f"{c} is stopped: it gets the new key and stays stopped. Restart it with ic change ... "
                              f"restart-connection when it should capture calls again.")
        elif _status(self.raw, loc, c) == "error":
            self.notes.append(f"{c} reports an error now. Once its key is updated, apply waits for it to run, and "
                              f"restarts it once if it still reports an error.")
        if not (api_url and domain):
            self.notes.append("Only the key is sent. If the platform refuses an update without the API address and "
                              "domain, plan it again with both --api-url and --domain.")
        self.source = f"update the API key of connection {c} at {loc}"


def check_email(x):
    e = (x or "").strip().lower()
    if not EMAIL.match(e):
        raise ChangeError(f"\"{x}\" isn't an email address.")
    return e


def check_line(x):
    s = str(x or "").strip()
    if not re.fullmatch(P.LINE, s):
        raise ChangeError(f"\"{x}\" isn't a line: an extension or a phone number (digits, an optional leading +).")
    return s


def _and(xs):
    return P._and(list(xs))


def _uniq(xs):
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
    return out


# ----------------------------------------------------------------------------- the planning core (no API)
OPERATIONS = {
    "add-person": lambda c, a: c.add_person(a["email"], a.get("first_name"), a.get("last_name"), a["license"],
                                            a.get("team") or [], a.get("line"), bool(a.get("company_reports")),
                                            not a.get("no_invite")),
    "remove-person": lambda c, a: c.remove_person(a["email"], bool(a.get("keep_lines"))),
    "move-person": lambda c, a: c.move_person(a["email"], a["from_team"], a["to_team"]),
    "license": lambda c, a: c.change_license(a["email"], a["to"], a.get("team") or None, a.get("line")),
    "line": lambda c, a: c.change_line(a["email"], a.get("old"), a.get("new")),
    "add-team": lambda c, a: c.add_team(a["name"], a.get("location_type") or "team", a.get("department"), a.get("site"),
                                        a.get("vertical"), **{k: a.get(k) for k in ("street", "city", "state", "zipcode",
                                                                                     "country")}),
    "add-connection": lambda c, a: c.add_connection(a["team"], a["name"], a["domain"], a["api_url"], a.get("type")),
    "stop-connection": lambda c, a: c.stop_connection(a["team"], a["name"], bool(a.get("release_lines"))),
    "restart-connection": lambda c, a: c.restart_connection(a["team"], a["name"]),
    "update-connection-key": lambda c, a: c.update_connection_key(a["team"], a["name"], a.get("api_url"), a.get("domain")),
}


def _status(live, loc, name):
    """The status a connection reports now (raw live state), or None."""
    for l in live.get("locations") or []:
        if l.get("location_name") == loc:
            for c in l.get("connectors") or []:
                if (c.get("name") or "").lower() == (name or "").lower():
                    return c.get("status")
    return None


NOT_CURRENT = ("This company isn't recognisably on the current packaging: no person matches a License and no applied "
               "config sheet says so.")


def recognise(live, prior=None, dflt=None, defs=None, then=""):
    """The live company as a Change (its mirror in .base), when it is recognisably on the current packaging: its
    latest applied sheet says so, or an active person matches a License. Raises ChangeError (NOT_CURRENT + then)
    otherwise. ic change and ic guide both start here."""
    from . import state
    if not live.get("company"):
        raise ChangeError("The company doesn't exist yet: onboard it from the config sheet first.")
    dflt = dflt or P.default_set()
    defs = defs if defs is not None else P.license_defs()
    c = Change(state.model(live), dflt, defs, prior)
    if (prior or {}).get("packaging") != "current" and \
            not any(u.get("license") for u in c.base["users"].values() if u.get("active", True)):
        raise ChangeError(NOT_CURRENT + (" " + then if then else ""))
    return c


def plan_change(live, operation, args, prior=None, dflt=None, defs=None, verticals=None, **meta):
    """A pulled live state (state.pull shape) + one operation and its arguments -> the plan dict. Raises ChangeError.
    verticals: the platform's industries ({id: key}); add-team --vertical is checked against them when given."""
    if not live.get("company"):
        raise ChangeError("The company doesn't exist yet: onboard it from the config sheet first.")
    if operation not in OPERATIONS:
        raise ChangeError(f"No change \"{operation}\". Changes: {', '.join(OPERATIONS)}.")
    c = recognise(live, prior, dflt, defs, then="Plan changes to it from the config sheet instead (ic sheet read, "
                                                "then ic plan).")
    v = args.get("vertical") if operation == "add-team" else None
    if v and verticals is not None and v not in set(verticals.values()):
        raise ChangeError(f"No industry \"{v}\". Industries: {', '.join(sorted(x for x in verticals.values() if x))}.")
    c.raw = live
    c.pick = args.get("connection")
    c.subject = args.get("email")
    OPERATIONS[operation](c, args)
    seen = []
    for e, what in c._loose:
        if (e, what) not in seen:
            seen.append((e, what))
            c.notes.append(f"{e} matches no License; ic treated them as {what}. Fix them with ic change ... license.")
    for n, l in c.L.items():
        on = sorted(rn for rn, r in ((c.lm["locations"].get(n) or {}).get("rules") or {}).items() if r.get("enabled"))
        if l.get("management") and on:
            c.notes.append(f"{n} is a Management location and has alert rules on ({', '.join(on)}): this plan switches "
                           f"them off, as Management locations have no alert rules.")
    return P.build_change(c.d, live, c.base, c.source, c.notes, c.actions, **meta)
