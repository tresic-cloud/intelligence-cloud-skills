"""Field allowlist: every API response is projected onto these fields before anything else sees it.

Fail closed: a path with no route here cannot be read. Unknown fields, nested objects not listed,
headers and server error detail never leave api.py.

Spec syntax: a list of field names; a (name, subspec) tuple keeps a nested object or list of objects,
projected with subspec.
"""
import re

ID = "[^/]+"

CONTACT = ["primary_admin_contact_name", "primary_admin_contact_email", "primary_admin_contact_phone"]

SPECS = {
    "me": ["id", "email", "first_name", "last_name", "display_name", "role", "status", "user_type",
           "reseller_id", "company_id", "enabled_products"],
    "reseller": ["id", "reseller_name", "country", "enabled_products", "is_active"],
    "company": ["id", "reseller_id", "company_name", "company_code", *CONTACT, "enabled_products",
                "is_active", "mfa_enforced", "mfa_available", "created_at", "updated_at"],
    "product": ["product_key", "name", "enabled", "enabled_at"],
    "vertical": ["id", "key", "name", "is_active"],
    "location": ["id", "company_id", "company_name", "location_name", "street", "city", "state", "country",
                 "zipcode", "support_contact_name", "support_contact_email", "support_contact_phone",
                 "vertical_id", "vertical_name", "enabled_products", "is_active", "user_count",
                 "created_at", "updated_at"],
    "connector": ["id", "location_id", "location_name", "name", "type", "type_display_name", "status",
                  "status_message", "last_synced_at", "created_at", "updated_at",
                  ("config", ["domain"])],  # the phone-system domain only: never the address or the key
    "user_group": ["id", "location_id", "group_name", "user_count", "created_at", "updated_at",
                   ("members", ["id", "email", "first_name", "last_name", "display_name"])],
    "rule": ["id", "location_id", "name", "priority", "match_logic", "enabled", "created_at", "updated_at",
             ("triggers", ["trigger_type",
                           ("config", ["keywords", "match_logic", "operator", "threshold", "topics"])]),
             ("groups", ["id", "group_name", "name"])],
    "fa_config": ["webhook_url",
                  ("connector_mappings", ["connector_id", "connector_name", "connector_type", "monitored_numbers"])],
    "ih_config": ["monitor_all_numbers"],
    "ih_setup": [("connector_mappings", ["connector_id", "monitored_numbers"]), "group_access",
                 ("available_connectors", ["id", "name", "type"]), ("groups", ["id", "group_name", "has_access"])],
    "company_user": ["id", "company_id", "email", "first_name", "last_name", "display_name", "phone_number",
                     "department", "role", "status", "auth_method", "invited_at", "invite_expires_at",
                     "created_at", "updated_at",
                     ("locations", ["location_id", "assigned_at"])],
    "group_membership": ["id", "name", "is_member", "product_keys"],
    "location_user": ["id", "email", "first_name", "last_name", "display_name", "role", "status",
                      ("locations", ["location_id", "location_name", "assigned_at"])],
    "connector_mappings": ["connector_id", "connector_name", "connector_status", "monitored_numbers"],
    "notification_prefs": [("emailNotifications", ["masterEnabled", ("alerts", ["alertId", "alertName", "emailEnabled"])])],
    "pagination": ["has_more", "next_cursor", "total_count"],
}

# (method, path regex, spec). Paths are relative to the API base, without query string.
ROUTES = [
    ("GET", r"/me", "me"),
    ("GET", rf"/resellers/{ID}", "reseller"),
    ("GET", rf"/resellers/{ID}/companies", "company"),
    ("GET", rf"/companies/{ID}", "company"),
    ("GET", rf"/companies/{ID}/products", "product"),
    ("GET", rf"/companies/{ID}/locations", "location"),
    ("GET", rf"/companies/{ID}/locations/{ID}", "location"),
    ("GET", rf"/companies/{ID}/users", "company_user"),
    ("GET", rf"/companies/{ID}/users/{ID}", "company_user"),
    ("GET", rf"/companies/{ID}/users/{ID}/products", "product"),
    ("GET", rf"/companies/{ID}/users/{ID}/connector-mappings", "connector_mappings"),
    ("GET", rf"/companies/{ID}/connectors", "connector"),
    ("GET", r"/verticals", "vertical"),
    ("GET", rf"/locations/{ID}/connectors", "connector"),
    ("GET", rf"/locations/{ID}/connectors/{ID}", "connector"),
    ("GET", rf"/locations/{ID}/users", "location_user"),
    ("GET", rf"/locations/{ID}/users/{ID}", "location_user"),
    ("GET", rf"/locations/{ID}/user-groups", "user_group"),
    ("GET", rf"/locations/{ID}/user-groups/{ID}", "user_group"),
    ("GET", rf"/locations/{ID}/users/{ID}/group-membership", "group_membership"),
    ("GET", rf"/locations/{ID}/users/{ID}/first-alert/notification-preferences", "notification_prefs"),
    ("GET", rf"/locations/{ID}/first-alert/rules", "rule"),
    ("GET", rf"/locations/{ID}/first-alert/rules/{ID}", "rule"),
    ("GET", rf"/locations/{ID}/first-alert/config", "fa_config"),
    ("GET", rf"/locations/{ID}/insights-hub/setup", "ih_setup"),
    ("GET", rf"/locations/{ID}/insights-hub/config", "ih_config"),
]

# Writes. The response is projected like a read; "none" keeps nothing (status only).
SPECS["none"] = []
P = "after-call-copilot|first-alert-copilot|insights-hub"
ROUTES += [
    ("POST", rf"/resellers/{ID}/companies", "company"),
    ("PATCH", rf"/companies/{ID}", "company"),
    ("POST", rf"/companies/{ID}/(?:deactivate|reactivate)", "none"),
    ("POST", rf"/companies/{ID}/locations", "location"),
    ("PATCH", rf"/companies/{ID}/locations/{ID}", "location"),
    ("POST", rf"/companies/{ID}/locations/{ID}/(?:deactivate|reactivate)", "none"),
    ("POST", rf"/locations/{ID}/user-groups", "user_group"),
    ("PATCH", rf"/locations/{ID}/user-groups/{ID}", "user_group"),
    ("DELETE", rf"/locations/{ID}/user-groups/{ID}", "none"),
    ("POST", rf"/locations/{ID}/first-alert/rules", "rule"),
    ("PATCH", rf"/locations/{ID}/first-alert/rules/{ID}", "rule"),
    ("DELETE", rf"/locations/{ID}/first-alert/rules/{ID}", "none"),
    ("POST", rf"/companies/{ID}/users", "company_user"),
    ("PATCH", rf"/companies/{ID}/users/{ID}", "company_user"),
    ("POST", rf"/companies/{ID}/users/{ID}/(?:deactivate|reactivate|resend-invitation)", "none"),
    ("POST", rf"/companies/{ID}/users/{ID}/products/(?:{P})/(?:enable|disable)", "none"),
    ("POST", rf"/locations/{ID}/users/{ID}/products/(?:{P})/(?:enable|disable)", "none"),
    ("PUT", rf"/locations/{ID}/users/{ID}/first-alert/email-preferences", "none"),
    ("PATCH", rf"/locations/{ID}/insights-hub/config", "ih_config"),
    # Phone-system connections and lines. A connector is stopped, never deleted: there is no DELETE here.
    ("POST", rf"/locations/{ID}/connectors", "connector"),
    ("PATCH", rf"/locations/{ID}/connectors/{ID}", "connector"),
    ("POST", rf"/locations/{ID}/connectors/{ID}/(?:deactivate|reactivate)", "connector"),
    ("PUT", rf"/locations/{ID}/first-alert/config", "fa_config"),
    ("POST", rf"/locations/{ID}/insights-hub/setup", "ih_setup"),
    ("PATCH", rf"/locations/{ID}/insights-hub/setup", "ih_setup"),
    ("PUT", rf"/companies/{ID}/users/{ID}/connector-mappings", "connector_mappings"),
]
_COMPILED = [(m, re.compile(p + r"/?$"), s) for m, p, s in ROUTES]


class NotAllowlisted(Exception):
    pass


def spec_for(method, path):
    path = path.split("?", 1)[0]
    for m, rx, s in _COMPILED:
        if m == method and rx.fullmatch(path):
            return s
    raise NotAllowlisted(f"{method} {path} has no field allowlist; add one to allowlist.py before using it")


def project(obj, spec):
    if isinstance(obj, list):
        return [project(x, spec) for x in obj]
    if not isinstance(obj, dict):
        return obj if not isinstance(spec, list) or not spec else None
    out = {}
    for f in spec:
        name, sub = (f, None) if isinstance(f, str) else f
        if name not in obj:
            continue
        v = obj[name]
        if sub is None:
            if isinstance(v, (dict, list)) and _has_dict(v):
                continue  # nested objects need an explicit subspec
            out[name] = v
        else:
            out[name] = project(v, sub) if v is not None else None
    return out


def _has_dict(v):
    if isinstance(v, dict):
        return True
    return any(isinstance(x, dict) for x in v)


def unwrap(item):
    """{type, attributes:{...}} -> {...}"""
    if isinstance(item, dict) and "attributes" in item and isinstance(item["attributes"], dict):
        return item["attributes"]
    return item


def project_response(method, path, body):
    """Returns (data, pagination). data is a dict or a list of dicts, already projected."""
    spec = SPECS[spec_for(method, path)]
    if not isinstance(body, dict):
        return None, {}
    data = body.get("data", body) if "data" in body else body
    data = [unwrap(x) for x in data] if isinstance(data, list) else unwrap(data)
    page = project(body.get("pagination") or {}, SPECS["pagination"])
    return project(data, spec), page
