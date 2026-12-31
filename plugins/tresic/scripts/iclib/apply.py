"""Executing plans: apply (dry run unless --apply), snapshots, verify and revert.

Every write goes through Executor.run(op). Ids are resolved by name at the moment of the write, from an
index built off the live pull and updated as things are created, so a plan never carries stale ids.
A write that fails stops the run: what's done is logged, and the snapshot taken first restores it.
"""
import json, time, uuid
from . import connkey, plan as P, state, workspace as ws
from .api import ApiError, PLAIN

NS = uuid.UUID("6c1d7f0e-8f4b-4d5c-9a51-1f3b2b8e2c11")
RUNNING = ("active", "connected")


class Stop(Exception):
    """A write failed or did not finish. partial: what the item did before it stopped, when its write landed (a
    connection created, or its key updated, that isn't running)."""

    def __init__(self, message, status=None, partial=None):
        super().__init__(message)
        self.status, self.partial = status, partial


def sets_mfa(op):
    """True when the item changes sign-in codes (MFA), which an API key may not do. A new company starts with them on,
    so the item that confirms "on" after a create changes nothing."""
    f = op.get("fields") or {}
    return op.get("kind") == "company.patch" and "mfa" in f and f["mfa"] != (op.get("before") or {}).get("mfa")


def key_update_body(op):
    """The body of a connection's key update (PATCH /locations/{id}/connectors/{id}), the one place its shape is
    decided: the key's marker in config, and the API address and domain only when the change names them."""
    cfg = {"api_key": connkey.MARKER}
    if op.get("api_url"):
        cfg["api_url"] = op["api_url"]
    if op.get("domain"):
        cfg["domain"] = op["domain"]
    return {"config": cfg}


def _carries(text, key, n=4):
    """True when text holds the key or any run of n of its characters (a cut-off key included)."""
    text = str(text or "")
    return any(key[i:i + n] in text for i in range(max(1, len(key) - n + 1)))


class Executor:
    POLL, WAIT = 10, 600       # a new or restarted connection is checked every POLL seconds for up to WAIT seconds
    sleep = staticmethod(time.sleep)

    def __init__(self, api, reseller_id, live, company_name, verticals, apply=False, plan_id=""):
        self.api, self.rid, self.apply, self.plan_id = api, reseller_id, apply, plan_id
        self.idx = state.Index(live)
        self.company_name = company_name
        self.vid = {k: i for i, k in verticals.items()}
        self.done, self.log = [], []
        self.ih_saved = {l["location_name"] for l in live["locations"]
                         if (l.get("insights_hub_setup") or {}).get("group_access")
                         or (l.get("insights_hub_setup") or {}).get("connector_mappings")}

    # ------------------------------------------------------------ id resolution
    def cid(self):
        if not self.idx.company_id and self.apply:
            raise Stop("The company doesn't exist yet.")
        return self.idx.company_id or "{company}"

    def lid(self, name):
        if name in self.idx.loc:
            return self.idx.loc[name]
        if self.apply and self.idx.company_id:
            for l in self.api.all(f"/companies/{self.idx.company_id}/locations"):
                self.idx.loc[l["location_name"]] = l["id"]
        if name in self.idx.loc:
            return self.idx.loc[name]
        if self.apply:
            raise Stop(f"Location {name} not found.")
        return "{" + name + "}"

    def gid(self, loc, g):
        k = (loc, g)
        if k not in self.idx.group and self.apply:
            for x in self.api.all(f"/locations/{self.lid(loc)}/user-groups"):
                self.idx.group[(loc, x["group_name"])] = x["id"]
        if k in self.idx.group:
            return self.idx.group[k]
        if self.apply:
            raise Stop(f"Group {g} at {loc} not found.")
        return "{" + g + "}"

    def rule_id(self, loc, name):
        k = (loc, name)
        if k not in self.idx.rule and self.apply:
            for x in self.api.all(f"/locations/{self.lid(loc)}/first-alert/rules"):
                self.idx.rule[(loc, x["name"])] = x["id"]
        if k in self.idx.rule:
            return self.idx.rule[k]
        if self.apply:
            raise Stop(f"Rule {name} at {loc} not found.")
        return "{" + name + "}"

    def uid(self, email):
        if email not in self.idx.user and self.apply and self.idx.company_id:
            for u in self.api.all(f"/companies/{self.idx.company_id}/users"):
                self.idx.user[u["email"].lower()] = u["id"]
        if email in self.idx.user:
            return self.idx.user[email]
        if self.apply:
            raise Stop(f"User {email} not found.")
        return "{" + email + "}"

    def conn(self, key):
        """ "<Location> / <Connector name>" -> connector id (one created earlier in this run included)."""
        if key in self.idx.connector:
            return self.idx.connector[key]
        if self.apply:
            raise Stop(f"Phone-system connection {key} not found. Add it, then plan again.")
        return "{" + key + "}"

    def _mappings(self, lines):
        return [{"connector_id": self.conn(k), "monitored_numbers": list(v)} for k, v in sorted(lines.items()) if v]

    def ikey(self, op, extra=""):
        return str(uuid.uuid5(NS, f"{self.plan_id}:{op['n']}:{op['kind']}{extra}"))

    # ------------------------------------------------------------ one write
    def w(self, method, path, body=None, op=None, idem=False, ok=(), key=None):
        """One write. Request bodies are never logged. key: a connection key, sent in place of connkey.MARKER in the
        body's config only (the body itself keeps the marker); a server message that carries any part of it is
        replaced by the plain one for its status. idem: True, or a string that tells this request apart from an
        earlier one of the same item (a retry with another key)."""
        line = f"{method} {path}"
        if not self.apply:
            self.log.append({"n": op and op["n"], "dry": line})
            return {}
        send = body
        if key is not None:
            send = {**body, "config": {**body["config"], "api_key": key}}
        try:
            r = self.api.write(method, path, send,
                               idempotency_key=self.ikey(op, idem if isinstance(idem, str) else "") if idem else None)
        except ApiError as e:
            del send
            if key is not None and _carries(e.message, key):
                e = ApiError(e.status, PLAIN.get(e.status, "Request failed."))
            if e.status in ok:
                self.log.append({"n": op and op["n"], "write": line, "status": e.status, "accepted": True})
                return {"_status": e.status}
            self.log.append({"n": op and op["n"], "write": line, "status": e.status, "error": ws.clean(e.message)})
            raise Stop(ws.clean(f"Change {op and op['n']} ({op and op['label']}) failed: {e}"), e.status) from None
        self.log.append({"n": op and op["n"], "write": line, "status": "ok"})
        return r

    def run(self, op):
        k = op["kind"]
        if k.startswith("check."):  # plan-time checks, nothing to write
            self.done.append(op["n"]); return
        getattr(self, "op_" + k.replace(".", "_"))(op)
        self.done.append(op["n"])

    # ------------------------------------------------------------ operations
    def op_company_create(self, op):
        c = op["company"]
        body = {"company_name": c["name"], "primary_admin_contact_name": c["contact_name"],
                "primary_admin_contact_email": c["contact_email"], "enabled_products": c["products"]}
        if c.get("code"):
            body["company_code"] = c["code"]
        if c.get("contact_phone"):
            body["primary_admin_contact_phone"] = c["contact_phone"]
        r = self.w("POST", f"/resellers/{self.rid}/companies", body, op, idem=True)
        if self.apply:
            self.idx.company_id = r.get("id")
            if not self.idx.company_id:
                raise Stop("The company was created but no id came back. Run ic companies, then re-plan.")
            ws.allow(c["name"])

    FIELD = {"name": "company_name", "code": "company_code", "mfa": "mfa_enforced", "products": "enabled_products",
             "contact_name": "primary_admin_contact_name", "contact_phone": "primary_admin_contact_phone"}

    def op_company_patch(self, op):
        fields = op["fields"]
        if "mfa" in fields:  # only in a plan made before 0.5.0
            if sets_mfa(op):
                raise Stop(f"Change {op['n']} ({op['label']}): sign-in codes (MFA) can't be changed with an API key. "
                           "Change them in the Admin UI.")
            fields = {k: v for k, v in fields.items() if k != "mfa"}  # already as planned; a key may not send it
            if not fields:
                self.log.append({"n": op["n"], "write": "none (sign-in codes already on)", "status": "ok"})
                return
        self.w("PATCH", f"/companies/{self.cid()}", {self.FIELD[k]: v for k, v in fields.items()}, op)

    def op_company_activate(self, op):
        self.w("POST", f"/companies/{self.cid()}/{'reactivate' if op['active'] else 'deactivate'}", {}, op, ok=(409,))

    def _loc_body(self, f):
        b = {}
        for k, v in f.items():
            if k == "vertical":
                if v not in self.vid:
                    raise Stop(f"Unknown industry {v}.")
                b["vertical_id"] = self.vid[v]
            elif k == "products":
                b["enabled_products"] = v
            else:
                b[k] = v
        return b

    def op_location_create(self, op):
        r = self.w("POST", f"/companies/{self.cid()}/locations", {"location_name": op["loc"], **self._loc_body(op["fields"])}, op, idem=True)
        if self.apply:
            self.idx.loc[op["loc"]] = r["id"]

    def op_location_patch(self, op):
        self.w("PATCH", f"/companies/{self.cid()}/locations/{self.lid(op['loc'])}", self._loc_body(op["fields"]), op)

    def op_location_activate(self, op):
        self.w("POST", f"/companies/{self.cid()}/locations/{self.lid(op['loc'])}/{'reactivate' if op['active'] else 'deactivate'}",
               {}, op, ok=(409,))

    def op_group_create(self, op):
        r = self.w("POST", f"/locations/{self.lid(op['loc'])}/user-groups", {"group_name": op["group"]}, op, idem=True)
        if self.apply:
            self.idx.group[(op["loc"], op["group"])] = r["id"]

    def op_group_delete(self, op):
        self.w("DELETE", f"/locations/{self.lid(op['loc'])}/user-groups/{self.gid(op['loc'], op['group'])}", None, op)

    def op_group_members(self, op):
        lid, gid = self.lid(op["loc"]), self.gid(op["loc"], op["group"])
        if not self.apply:
            self.w("PATCH", f"/locations/{lid}/user-groups/{gid}", None, op); return
        cur = [m["id"] for m in (self.api.one(f"/locations/{lid}/user-groups/{gid}").get("members") or [])]
        rem = {self.uid(e) for e in op["remove"]}
        new = [x for x in cur if x not in rem] + [self.uid(e) for e in op["add"] if self.uid(e) not in cur]
        self.w("PATCH", f"/locations/{lid}/user-groups/{gid}", {"member_ids": new}, op)

    def _rule_body(self, loc, r, enabled):
        return {"name": r.get("name"), "priority": r["priority"], "match_logic": r["match_logic"], "enabled": enabled,
                "triggers": [{"trigger_type": t["trigger_type"], "config": t["config"]} for t in r["triggers"]],
                "group_ids": [self.gid(loc, g) for g in r["groups"]]}

    def op_rule_create(self, op):
        body = self._rule_body(op["loc"], {**op["rule"], "name": op["name"]}, False)
        r = self.w("POST", f"/locations/{self.lid(op['loc'])}/first-alert/rules", body, op, idem=True)
        if self.apply:
            self.idx.rule[(op["loc"], op["name"])] = r["id"]

    def op_rule_patch(self, op):
        body = self._rule_body(op["loc"], {**op["rule"], "name": op["name"]}, op["rule"]["enabled"])
        self.w("PATCH", f"/locations/{self.lid(op['loc'])}/first-alert/rules/{self.rule_id(op['loc'], op['name'])}", body, op)

    def op_rule_enabled(self, op):
        self.w("PATCH", f"/locations/{self.lid(op['loc'])}/first-alert/rules/{self.rule_id(op['loc'], op['name'])}",
               {"enabled": op["enabled"]}, op)

    def op_location_ih_monitor_all(self, op):
        if op.get("on") is not False:  # validate refuses this too: monitor all numbers is only ever switched off
            raise Stop(f"Change {op['n']}: Insights Hub monitor all numbers can only be switched off.")
        self.w("PATCH", f"/locations/{self.lid(op['loc'])}/insights-hub/config", {"monitor_all_numbers": op["on"]}, op)

    def op_rule_delete(self, op):
        lid, rid = self.lid(op["loc"]), self.rule_id(op["loc"], op["name"])
        r = self.w("DELETE", f"/locations/{lid}/first-alert/rules/{rid}", None, op, ok=(409,))
        if r.get("_status") == 409:  # a default rule can't be deleted: leave it disabled
            self.w("PATCH", f"/locations/{lid}/first-alert/rules/{rid}", {"enabled": False}, op)

    def op_user_create(self, op):
        u = op["info"]
        body = {"email": op["user"], "first_name": u["first_name"], "last_name": u["last_name"], "role": u["role"],
                "send_invitation": bool(u.get("invite"))}
        lids = []
        if u["role"] != "customer_admin":
            lids = [self.lid(n) for n in u["locations"] if not self.apply or n in self.idx.loc or self._has_loc(n)]
            body["location_ids"] = lids
        r = self.w("POST", f"/companies/{self.cid()}/users", body, op, idem=True)
        if self.apply:
            self.idx.user[op["user"]] = r["id"]
            self.idx.user_locs[op["user"]] = lids

    def _has_loc(self, n):
        try:
            self.lid(n); return True
        except Stop:
            return False

    def op_user_activate(self, op):
        self.w("POST", f"/companies/{self.cid()}/users/{self.uid(op['user'])}/{'reactivate' if op['active'] else 'deactivate'}",
               {}, op, ok=(409,))

    def op_user_locations(self, op):
        lids = [self.lid(n) for n in op["locations"] if not self.apply or self._has_loc(n)]
        try:
            self.w("PATCH", f"/companies/{self.cid()}/users/{self.uid(op['user'])}", {"location_ids": lids}, op)
        except Stop as e:
            if e.args[1:] == (409,) or getattr(e, "status", None) == 409:  # nothing was written by this request
                raise Stop(f"Change {op['n']} ({op['label']}) stopped: {op['user']} may hold open tasks at a team they are "
                           "leaving. Take them off that team in the Admin UI (Edit User), which asks who takes the "
                           "tasks, then plan again.", 409) from None
            raise
        if self.apply:
            self.idx.user_locs[op["user"]] = lids

    def op_user_product(self, op):
        act = "enable" if op["on"] else "disable"
        if op["scope"] == "company":
            path = f"/companies/{self.cid()}/users/{self.uid(op['user'])}/products/{op['product']}/{act}"
        else:
            path = f"/locations/{self.lid(op['scope'])}/users/{self.uid(op['user'])}/products/{op['product']}/{act}"
        self.w("POST", path, {}, op)

    def op_user_alert_email(self, op):
        uid = self.uid(op["user"])
        lids = self.idx.user_locs.get(op["user"]) or []
        if not lids and self.apply:
            lids = [x["location_id"] for x in self.api.one(f"/companies/{self.cid()}/users/{uid}").get("locations") or []]
        if not lids:
            if self.apply:
                raise Stop(f"{op['user']} has no location, so alert email can't be set.")
            self.w("PUT", f"/locations/{{a location of {op['user']}}}/users/{uid}/first-alert/email-preferences", None, op); return
        path = f"/locations/{lids[0]}/users/{uid}/first-alert/email-preferences"
        alerts = []
        if self.apply:
            np = self.api.one(f"/locations/{lids[0]}/users/{uid}/first-alert/notification-preferences") or {}
            alerts = [{"alertId": a["alertId"], "emailEnabled": a["emailEnabled"]}
                      for a in (np.get("emailNotifications") or {}).get("alerts") or []]
        self.w("PUT", path, {"masterEnabled": op["on"], "alerts": alerts}, op)

    def op_user_lines(self, op):
        # the whole list is replaced: connectors with no lines are left out, [] clears everything
        self.w("PUT", f"/companies/{self.cid()}/users/{self.uid(op['user'])}/connector-mappings",
               {"mappings": self._mappings(op["lines"])}, op)

    def _ih_setup(self, loc, lid):
        """(saved before, current group access ids). Saved: either list has something, or this run wrote it."""
        if not self.apply:
            return loc in self.ih_saved, []
        s = self.api.one(f"/locations/{lid}/insights-hub/setup") or {}
        return bool(s.get("group_access") or s.get("connector_mappings") or loc in self.ih_saved), list(s.get("group_access") or [])

    def _ih_write(self, op, lid, saved, patch, post):
        """PATCH a saved setup, POST a never-saved one. A setup emptied by an earlier run reads as never saved: if the
        POST is refused as a conflict or invalid, the same change is sent as a PATCH."""
        path = f"/locations/{lid}/insights-hub/setup"
        if saved or self.w("POST", path, post, op, ok=(409, 422)).get("_status"):
            self.w("PATCH", path, patch, op)
        self.ih_saved.add(op["loc"])

    def op_location_lines(self, op):
        lid, maps = self.lid(op["loc"]), self._mappings(op["lines"])
        if op["product"] == "first_alert":  # PUT replaces the config: keep its webhook address
            cfg = (self.api.one(f"/locations/{lid}/first-alert/config") or {}) if self.apply else {}
            self.w("PUT", f"/locations/{lid}/first-alert/config",
                   {"webhook_url": cfg.get("webhook_url"), "connector_mappings": maps}, op)
            return
        saved, access = self._ih_setup(op["loc"], lid)
        self._ih_write(op, lid, saved, {"connector_mappings": maps}, {"connector_mappings": maps, "group_access": access})

    def op_location_ih_groups(self, op):
        lid = self.lid(op["loc"])
        gids = [self.gid(op["loc"], g) for g in op["groups"]]
        saved, access = self._ih_setup(op["loc"], lid)
        if self.apply and access:  # access ids of no group at this location are kept as they are
            here = {x["id"] for x in self.api.all(f"/locations/{lid}/user-groups")}
            gids += [x for x in access if x not in here and x not in gids]
        self._ih_write(op, lid, saved, {"group_access": gids}, {"connector_mappings": [], "group_access": gids})

    def op_user_invite(self, op):
        self.w("POST", f"/companies/{self.cid()}/users/{self.uid(op['user'])}/resend-invitation", {}, op)

    # ------------------------------------------------------------ phone-system connections (stopped, never deleted)
    def _new_key(self, loc, name):
        """How to give a connection a new key: type it at ic's masked prompt, then plan the key update."""
        return (f"run: {connkey.command(self.company_name, loc, name)}, then plan the key "
                f"update: {connkey.update_command(self.company_name, loc, name)}")

    def _key_write(self, op, method, path, body, refused):
        """The one request of a key item (plan.KEY_ITEMS): the key is read from the keychain now, sent in place of
        connkey.MARKER, and deleted from the keychain once the request succeeds or is refused as invalid (400/422).
        refused: what to do after such a refusal. Returns the response; None in a dry run."""
        loc, name = op["loc"], op["name"]
        if not self.apply:
            self.w(method, path, body, op)
            self.log.append({"n": op["n"], "note": True, "dry": "key: ready in the keychain" if connkey.ready(self.company_name, loc, name)
                             else "key: not in the keychain yet; run: "
                                  + connkey.command(self.company_name, loc, name)})
            return None
        try:
            stored = connkey.stored_at(self.company_name, loc, name)
            key = connkey.take(self.company_name, loc, name)  # read now, for this one request
        except connkey.ConnKeyError as e:
            raise Stop(f"Change {op['n']} ({op['label']}): {e}") from None
        try:  # the key's stored time (never the key) tells a retry with a newly typed key apart from the refused one
            r = self.w(method, path, body, op, idem=f":{stored!r}", key=key)
        except Stop as e:
            if e.status in (400, 422):  # refused as invalid: the key is not kept
                gone = connkey.forget(self.company_name, loc, name)
                raise Stop(f"{e} The key was {'deleted from the keychain' if gone else 'NOT deleted from the keychain'}. "
                           f"{refused}", e.status) from None
            raise
        finally:
            key = None
        if not connkey.forget(self.company_name, loc, name):
            self.log.append({"n": op["n"], "key": "sent, but NOT deleted from the keychain; ic tries again at its next command"})
        return r

    def op_connector_create(self, op):
        loc, name = op["loc"], op["name"]
        lid = self.lid(loc)
        body = {"name": name, "type": op["type"],
                "config": {"api_url": op["api_url"], "domain": op["domain"], "api_key": connkey.MARKER}}
        r = self._key_write(op, "POST", f"/locations/{lid}/connectors", body,
                            f"Check the domain, API address and key with the customer; to try again, type the key with: {connkey.command(self.company_name, loc, name)}, then apply again "
                            f"(re-plan first if the domain or address was wrong).")
        if not self.apply:
            return
        cid = (r or {}).get("id")
        if not cid:
            raise Stop(f"Change {op['n']}: the connection was created but no id came back. Run ic verify, then plan again.",
                       partial="created, not checked")
        self.idx.connector[f"{loc} / {name}"] = cid
        self._wait(op, lid, cid, RUNNING, done="created")

    def op_connector_key(self, op):
        """A connection's new API key (a mistyped or a rotated one). A stopped connection gets it and stays stopped;
        any other is checked until running, and restarted once if it still reports an error after the update."""
        loc, name = op["loc"], op["name"]
        lid, cid = self.lid(loc), self.conn(f"{loc} / {name}")
        path = f"/locations/{lid}/connectors/{cid}"
        both = op.get("api_url") and op.get("domain")
        self._key_write(op, "PATCH", path, key_update_body(op),
                        "The platform refused the update of the connection's key. "
                        + ("" if both else "It may need the API address and domain with the key: type the key again, "
                           "then plan the update again with both --api-url and --domain. ")
                        + f"Check the key with the customer; to try again, {self._new_key(loc, name)}"
                        + ("" if both else " --api-url https://... --domain <domain>") + ".")
        if not self.apply:
            self.log.append({"n": op["n"], "note": True, "dry": "then: it stays stopped" if op.get("stopped") else
                             "then: checked until running (restarted once if it still reports an error)"})
            return
        if op.get("stopped"):
            self.log.append({"n": op["n"], "key_update": "key updated; stopped, so not started"})
            return
        st = (self.api.one(path) or {}).get("status")
        if st == "error":  # still in error after the new key: restart it once
            self.log.append({"n": op["n"], "key_update": "still in error after the update: restarted once", "status_now": st})
            try:
                self.w("POST", f"{path}/reactivate", {}, op, ok=(409,))
            except Stop as e:
                raise Stop(f"{e} The key was updated, but the connection isn't running.", e.status,
                           partial="key updated, not running") from None
        else:
            self.log.append({"n": op["n"], "key_update": "key updated; waiting for it to run", "status_now": st})
        self._wait(op, lid, cid, RUNNING, done="key updated")

    def op_connector_start(self, op):
        lid, cid = self.lid(op["loc"]), self.conn(f"{op['loc']} / {op['name']}")
        self.w("POST", f"/locations/{lid}/connectors/{cid}/reactivate", {}, op, ok=(409,))
        if self.apply:
            self._wait(op, lid, cid, RUNNING)

    def op_connector_stop(self, op):
        lid, cid = self.lid(op["loc"]), self.conn(f"{op['loc']} / {op['name']}")
        self.w("POST", f"/locations/{lid}/connectors/{cid}/deactivate", {}, op, ok=(409,))
        if self.apply:
            self._wait(op, lid, cid, ("inactive",))

    def _wait(self, op, lid, cid, final, done=None):
        """Checks the connection until its status is one of final. Starting, "error" or the time running out stops
        the run; stopping waits for "inactive" only. done: what the item's write did ("created", "key updated"), for
        the message and the apply summary when it stops."""
        checks = 0
        partial = f"{done}, not running" if done else None
        while True:
            c = self.api.one(f"/locations/{lid}/connectors/{cid}") or {}
            st = c.get("status")
            if st in final:
                self.log.append({"n": op["n"], "status_now": st, "waited_s": checks * self.POLL})
                return
            out = {"n": op["n"], "status_now": st, "waited_s": checks * self.POLL, **({"outcome": partial} if partial else {})}
            if st == "error" and "inactive" not in final:
                self.log.append(out)
                why = (ws.clean(str(c.get("status_message") or "")).splitlines() or [""])[0][:200]
                fix = self._new_key(op["loc"], op["name"])
                lead = {"created": "the connection was created but isn't running: it reports an error",
                        "key updated": "the key was updated but the connection isn't running: it reports an error"}.get(
                    done, "the connection reports an error")
                raise Stop(f"Change {op['n']} ({op['label']}): {lead}" + (f" ({why})" if why else "") + ". "
                           + ("The phone system may have refused the key (or the domain or API address). Check them "
                              f"with the customer. To give it a new key, {fix}." if done else
                              f"It isn't running: check the domain, API address and key with the customer. If the key "
                              f"is wrong, {fix}; or fix it in the app."), partial=partial)
            if checks * self.POLL >= self.WAIT:
                self.log.append(out)
                raise Stop(f"Change {op['n']} ({op['label']}): the connection isn't "
                           f"{'stopped' if 'inactive' in final else 'running'} after {self.WAIT // 60} minutes "
                           f"(status {st or 'unknown'})" + (f"; it was {done}" if done else "")
                           + ". Check it in the app, then run ic verify"
                           + (f". If it reports an error, give it a new key: {self._new_key(op['loc'], op['name'])}"
                              if done else "") + ".", partial=partial)
            self.sleep(self.POLL)
            checks += 1


# ---------------------------------------------------------------------------- dry-run rendering
def dry_lines(ex, ops):
    out = []
    for o in ops:
        start = len(ex.log)
        try:
            ex.run(o)
        except Stop as e:
            out.append(f"  {o['n']:>4}. {o['label']}  !! {e}")
            continue
        calls = [named(ex, x["dry"]) for x in ex.log[start:]]
        out.append(f"  {o['n']:>4}. {o['label']}")
        out += [f"        {c}" for c in calls]
    return out


def named(ex, text):
    """Show names instead of ids in dry-run output."""
    rev = {v: k for k, v in ex.idx.loc.items()}
    rev.update({v: f"{k[1]}" for k, v in ex.idx.group.items()})
    rev.update({v: f"{k[1]}" for k, v in ex.idx.rule.items()})
    rev.update({v: k for k, v in ex.idx.user.items()})
    rev.update({v: k for k, v in ex.idx.connector.items()})
    if ex.idx.company_id:
        rev[ex.idx.company_id] = "{company}"
    if ex.rid:
        rev[ex.rid] = "{reseller}"
    for i, n in rev.items():
        if i:
            text = text.replace(i, n if n.startswith("{") else "{" + n + "}")
    return text


def exact_diff(a, b, path=""):
    """Paths where two models differ (for revert evidence)."""
    out = []
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a:
                out.append(f"{path}/{k}: only now")
            elif k not in b:
                out.append(f"{path}/{k}: only in snapshot")
            else:
                out += exact_diff(a[k], b[k], f"{path}/{k}")
    elif a != b:
        out.append(f"{path}: {ws.short(json.dumps(a, ensure_ascii=False), 120)} -> {ws.short(json.dumps(b, ensure_ascii=False), 120)}")
    return out
