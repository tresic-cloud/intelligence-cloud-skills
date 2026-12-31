"""Live company state.

pull()  -> the full live configuration with ids (what config get, snapshots and revert use).
model() -> the same state keyed by names with ids, timestamps and counters removed. Plans diff
           models, and the hash of the live model is how apply knows nothing changed since planning.
"""
import hashlib, json, time
from .api import ApiError

PRODUCTS = ["after-call-copilot", "first-alert-copilot", "insights-hub"]


def pull(api, company_id, verticals=None):
    cid = company_id
    verts = verticals or {v["id"]: v.get("key") for v in api.all("/verticals")}
    out = {"pulled_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "company": api.one(f"/companies/{cid}"),
           "locations": [], "users": []}
    users = api.all(f"/companies/{cid}/users")
    members = {}  # user id -> [location ids]
    for l in sorted(api.all(f"/companies/{cid}/locations"), key=lambda x: x.get("location_name", "")):
        lid = l["id"]
        inactive = not l.get("is_active")

        def rd(fn, empty):
            try:
                return fn()
            except ApiError as e:  # an inactive location refuses most reads (422)
                if inactive and e.status == 422:
                    return empty
                raise
        for u in rd(lambda: api.all(f"/locations/{lid}/users"), []):
            members.setdefault(u["id"], []).append(lid)
        out["locations"].append({
            **l,
            "vertical": verts.get(l.get("vertical_id")),
            "connectors": rd(lambda: [{**c, **(rd(lambda: api.one(f"/locations/{lid}/connectors/{c['id']}"), {}) or {})}
                                      for c in api.all(f"/locations/{lid}/connectors")], []),  # the list omits the domain
            "groups": rd(lambda: [api.one(f"/locations/{lid}/user-groups/{g['id']}")
                                  for g in api.all(f"/locations/{lid}/user-groups")], []),
            "rules": rd(lambda: [api.one(f"/locations/{lid}/first-alert/rules/{r['id']}")  # the list omits triggers
                                 for r in api.all(f"/locations/{lid}/first-alert/rules")], []),
            "first_alert_numbers": rd(lambda: api.one(f"/locations/{lid}/first-alert/config"), {}),
            "insights_hub_setup": rd(lambda: api.one(f"/locations/{lid}/insights-hub/setup"), {}),
            "insights_hub_config": rd(lambda: _ih_config(api, lid), {}),
        })
    for u in sorted(users, key=lambda x: x.get("email", "")):
        uid = u["id"]
        lids = members.get(uid, [])
        u = {k: v for k, v in u.items() if k != "locations"}
        u["location_ids"] = lids
        if u.get("role") == "customer_admin":
            u["products"] = {"company": _on(api.all(f"/companies/{cid}/users/{uid}/products"))}
        else:
            on = _on(api.all(f"/companies/{cid}/users/{uid}/products")) if lids else []  # a person's products are
            u["products"] = {lid: list(on) for lid in lids}                              # the same at every location
        u["lines"] = _user_lines(api, cid, uid)  # deactivated people too: a line they still hold blocks it elsewhere
        u["alert_email"] = None
        if lids:
            np = api.one(f"/locations/{lids[0]}/users/{uid}/first-alert/notification-preferences") or {}
            en = np.get("emailNotifications") or {}
            u["alert_email"] = en.get("masterEnabled")
        out["users"].append(u)
    return out


def _ih_config(api, lid):
    """Insights Hub settings of one location. A location without Insights Hub may have none to read (404): then the
    setting is unknown (None in the model) and nothing is planned for it."""
    try:
        return api.one(f"/locations/{lid}/insights-hub/config") or {}
    except ApiError as e:
        if e.status == 404:
            return {}
        raise


def _user_lines(api, cid, uid):
    """The person's lines by connector. A person the API holds no lines for may have nothing to read (404, or 422 for
    a deactivated person)."""
    try:
        return api.one(f"/companies/{cid}/users/{uid}/connector-mappings") or []
    except ApiError as e:
        if e.status in (404, 422):
            return []
        raise


def connector_names(live):
    """connector id -> "Location / Connector name". Two connectors with one name at a location get " (2)", " (3)"
    in the order they were created, so every name points at one connector."""
    out = {}
    for l in live["locations"]:
        seen = {}
        for c in sorted(l.get("connectors") or [], key=lambda c: (c.get("created_at") or "", c.get("id") or "")):
            n = c.get("name") or "connection"
            seen[n] = seen.get(n, 0) + 1
            out[c["id"]] = f"{l['location_name']} / {n}" + (f" ({seen[n]})" if seen[n] > 1 else "")
    # A line mapped on a connection the pull can't list (its location is inactive, for example): named from the
    # mapping, never by its id. Plans keep such lines as they are.
    other = {}
    for m in _all_mappings(live):
        i = m.get("connector_id")
        if i and i not in out and (i not in other or not other[i]):
            other[i] = m.get("connector_name")
    seen = {}
    for i in sorted(other):
        n = f"{other[i] or 'connection'} (not visible)"
        seen[n] = seen.get(n, 0) + 1
        out[i] = n + (f" ({seen[n]})" if seen[n] > 1 else "")
    return out


def _all_mappings(live):
    for l in live["locations"]:
        yield from (l.get("first_alert_numbers") or {}).get("connector_mappings") or []
        yield from (l.get("insights_hub_setup") or {}).get("connector_mappings") or []
    for u in live["users"]:
        yield from u.get("lines") or []


def _lines(mappings, cname):
    """[{connector_id, monitored_numbers}] -> {connector name: sorted lines}; empty entries dropped."""
    out = {}
    for m in mappings or []:
        nums = sorted({str(x) for x in m.get("monitored_numbers") or []})
        if nums:
            k = cname.get(m.get("connector_id"), m.get("connector_id"))
            out[k] = sorted(set(out.get(k, [])) | set(nums))
    return out


def _on(products):
    return sorted(p["product_key"] for p in products or [] if p.get("enabled"))


def empty(company_name):
    """The 'live' state of a company that doesn't exist yet."""
    return {"pulled_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "company": None, "company_name": company_name,
            "locations": [], "users": []}


def norm_triggers(ts):
    out = []
    for t in ts or []:
        c = dict(t.get("config") or {})
        if "keywords" in c:
            c["keywords"] = sorted(k.strip().lower() for k in c["keywords"])
        out.append({"trigger_type": t.get("trigger_type"), "config": c})
    return sorted(out, key=lambda t: json.dumps(t, sort_keys=True))


def model(live):
    co = live.get("company")
    m = {"company": None, "locations": {}, "users": {}}
    if co:
        m["company"] = {"name": co.get("company_name"), "code": co.get("company_code") or None,
                        "mfa": bool(co.get("mfa_enforced")), "products": sorted(co.get("enabled_products") or []),
                        "contact_name": co.get("primary_admin_contact_name") or None,
                        "contact_email": (co.get("primary_admin_contact_email") or "").lower() or None,
                        "contact_phone": co.get("primary_admin_contact_phone") or None,
                        "active": bool(co.get("is_active"))}
    lname = {l["id"]: l["location_name"] for l in live["locations"]}
    cname = connector_names(live)
    for l in live["locations"]:
        gname = {g["id"]: g["group_name"] for g in l["groups"]}  # access ids of no group here stay out of the model
        ih = l.get("insights_hub_setup") or {}
        m["locations"][l["location_name"]] = {
            "active": bool(l.get("is_active")),
            **{k: (l.get(k) or None) for k in ("street", "city", "state", "zipcode", "country",
                                                "support_contact_name", "support_contact_email", "support_contact_phone")},
            "vertical": l.get("vertical"),
            "products": sorted(l.get("enabled_products") or []),
            "groups": {g["group_name"]: sorted(x["email"].lower() for x in g.get("members") or []) for g in l["groups"]},
            "rules": {r["name"]: {"priority": r.get("priority"), "match_logic": r.get("match_logic"),
                                  "enabled": bool(r.get("enabled")), "triggers": norm_triggers(r.get("triggers")),
                                  "groups": sorted(g.get("group_name") or g.get("name") for g in r.get("groups") or [])}
                      for r in l["rules"]},
            "monitor_all_numbers": (l.get("insights_hub_config") or {}).get("monitor_all_numbers"),
            # A connection's status moves by itself while it starts, so only "stopped or not" is part of the state.
            "connectors": {cname[c["id"]].split(" / ", 1)[1]: {"type": c.get("type"),
                                                               "domain": (c.get("config") or {}).get("domain") or None,
                                                               "stopped": c.get("status") == "inactive"}
                           for c in l.get("connectors") or []},
            "first_alert_lines": _lines((l.get("first_alert_numbers") or {}).get("connector_mappings"), cname),
            "insights_hub_lines": _lines(ih.get("connector_mappings"), cname),
            "insights_hub_groups": sorted(gname[x] for x in ih.get("group_access") or [] if x in gname),
        }
    for u in live["users"]:
        prods = {("company" if k == "company" else lname.get(k, k)): v for k, v in (u.get("products") or {}).items()}
        m["users"][u["email"].lower()] = {
            "first_name": u.get("first_name"), "last_name": u.get("last_name"), "role": u.get("role"),
            "active": u.get("status") != "deactivated",
            "locations": sorted(lname.get(x, x) for x in u.get("location_ids") or []),
            "products": prods, "alert_email": u.get("alert_email"), "department": u.get("department") or None,
            # never signed in; and whether an invitation ever went out (not when: timestamps would make plans stale)
            "invited": u.get("status") == "invited", "invitation_sent": bool(u.get("invited_at")),
        }
        if "lines" in u:  # a snapshot pulled before lines were read says nothing about them: revert leaves them
            m["users"][u["email"].lower()]["lines"] = _lines(u["lines"], cname)
    return m


def digest(m):
    return hashlib.sha256(json.dumps(m, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class Index:
    """Name -> id lookups over a pulled live state, kept current as apply creates things."""

    def __init__(self, live):
        self.company_id = (live.get("company") or {}).get("id")
        self.loc = {l["location_name"]: l["id"] for l in live["locations"]}
        self.group = {(l["location_name"], g["group_name"]): g["id"] for l in live["locations"] for g in l["groups"]}
        self.rule = {(l["location_name"], r["name"]): r["id"] for l in live["locations"] for r in l["rules"]}
        self.user = {u["email"].lower(): u["id"] for u in live["users"]}
        self.user_locs = {u["email"].lower(): list(u.get("location_ids") or []) for u in live["users"]}
        self.connector = {v: k for k, v in connector_names(live).items()}  # "Location / Connector name" -> id (kept
        # current as connections are created)
