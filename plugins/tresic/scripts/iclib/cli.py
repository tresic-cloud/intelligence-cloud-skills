"""ic: Intelligence Cloud admin tool. Short summaries on stdout; detail goes to ~/ic-admin/<company>/."""
import argparse, os, sys, time
from . import auth, helpers, prompt as _prompt, workspace as ws
from .api import Api, ApiError, TooMany

ADMIN_ROLES = {"reseller_admin", "reseller_support"}
HEALTHCARE = {"outpatient-healthcare"}


# ------------------------------------------------------------------ helpers
def admin_api():
    if "admin" not in auth.profiles() and not auth.env_key():
        raise auth.AuthError("Not connected. Run: ic connect")
    return Api("admin")


def reseller(api):
    me = api.one("/me")
    rid = me.get("reseller_id")
    if not rid:
        raise auth.AuthError("This key isn't a reseller admin's.")
    r = api.one(f"/resellers/{rid}")
    ws.allow(r.get("reseller_name"), me.get("email"), me.get("display_name"))  # the SE's own name and address
    return me, r


def all_companies(api, rid):
    cos = api.all(f"/resellers/{rid}/companies")
    ws.allow(*[c.get("company_name") for c in cos])  # the reseller's own customers are never redacted
    return cos


def resolve(api, rid, ref):
    cos = all_companies(api, rid)
    for c in cos:
        if ref in (c["id"], c.get("company_code")) or (c.get("company_name") or "").lower() == ref.lower():
            return c
    hits = [c for c in cos if ref.lower() in (c.get("company_name") or "").lower()]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise SystemExit("More than one company matches: " + "; ".join(c["company_name"] for c in hits))
    raise SystemExit(f'No company matching "{ref}" under this reseller. Run: ic companies')


# ------------------------------------------------------------------ commands
STEPS = ("1. Sign in at {page} (it opened in your browser) as {who}.\n"
         "2. Create key: {access}, 90 days. Name it after this computer.\n"
         "3. Copy the key and paste it here.\n\n"
         "The key stays in this computer's keychain. It never goes in the chat.")


RISK_VERSION = 1  # raise it when the wording below changes in substance: everyone is asked again
RISK = ("Before you connect, read this.\n\n"
        "- Your API key can do everything you can do, for every customer you manage.\n"
        "- It is kept in this computer's keychain. Other programs you run here, Claude Code included, could read it.\n"
        "- You are responsible for this computer, for the key, and for the changes you approve.\n"
        "- If the computer or the key is lost or exposed, revoke the key at once on the API Keys page.\n\n"
        "Type accept to go on.")


def _accept_risk(retry):
    """Asked once on each computer, before the first key: the person accepts what holding a key here means."""
    path = ws.session_dir() / "key-risk.json"
    if (ws.read_json(path, {}) or {}).get("version") == RISK_VERSION:
        return
    if auth.sys.stdin is not None and auth.sys.stdin.isatty():
        print(RISK)
    text = RISK
    for _ in range(3):
        if _prompt.ask("Before you connect", text, "Type accept to go on: ", retry, secret=False).strip().lower() == "accept":
            break
        text = "That wasn't the word accept. To go on, type it in the box. To stop, choose Cancel.\n\n" + RISK
    else:
        raise _prompt.PromptError(f"Not accepted, so nothing was stored. To try again, run: {retry}")
    ws.write(path, {"version": RISK_VERSION, "accepted_on": time.strftime("%Y-%m-%d")})


def _ask_key(who, access, retry, browser=True):
    """The key a person pastes, checked, with the user it belongs to. Nothing is stored yet."""
    _accept_risk(retry)
    if browser:
        import webbrowser
        try:
            webbrowser.open(auth.KEYS_PAGE)
        except Exception:  # noqa: BLE001  the address is in the text either way
            pass
    k = _prompt.ask("Connect to Intelligence Cloud", STEPS.format(page=auth.KEYS_PAGE, who=who, access=access),
                    f"Create a key at {auth.KEYS_PAGE} ({access}, 90 days), then paste it here (hidden): ", retry)
    try:
        return auth.check_key(k), auth.whose(k)
    finally:  # accepted or not, a key isn't left on the clipboard
        if "icl_" in k:
            _prompt.clear_clipboard(k)


def cmd_connect(a):
    if a.company:
        return connect_data(a)
    if auth.os.environ.get(auth.KEY_ENV):
        raise SystemExit(f"{auth.KEY_ENV} is set, and ic uses it before any stored key, so there is nothing to "
                         "connect. Unset it to store a key instead.")
    replaced = "admin" in auth.profiles()
    k, user = _ask_key("yourself, a reseller admin", "Full access", "ic connect", not a.no_browser)
    if user["role"] not in ADMIN_ROLES:
        raise SystemExit(f"Nothing was stored: this key belongs to {user.get('email')} ({user['role']}), not a reseller "
                         "admin. Sign in to the web app as a reseller admin and create the key there.")
    api = Api("admin", new_key=k)
    me, r = reseller(api)
    n = len(all_companies(api, me["reseller_id"]))
    _confirm_account(me, r, n)
    auth.store("admin", k, user)
    ws.say(f"Connected as {me.get('display_name') or me['email']} · {me['role']} · {r.get('reseller_name')} · {n} companies")
    if replaced:
        ws.say(f"The key it replaces still works until you revoke it: {auth.KEYS_PAGE}")
    try:  # the connection stands, whatever happens to the helper files
        if not helpers.has_token():
            helpers.set_token()
            ws.say("Helper access saved.")
        return cmd_start(a)
    except (helpers.HelpersError, _prompt.PromptError) as e:
        ws.say(f"You are connected, but the helper files (setup patterns, alert sets, prices) are not up to date: {e}")
        return 0


def _confirm_account(me, r, n):
    """The person sees whose key it is, and for which partner, before anything is stored."""
    text = (f"This key belongs to:\n\n{me.get('display_name') or me['email']}\n{me['email']}\n"
            f"Partner: {r.get('reseller_name')} ({n} {'company' if n == 1 else 'companies'})\n\n"
            "Changes you make are logged under this name. Is this the right account? Type yes to connect.")
    if auth.sys.stdin is not None and auth.sys.stdin.isatty():
        print(text)
    a = _prompt.ask("Check the account", text, "Type yes to connect: ", "ic connect", secret=False)
    if a.strip().lower() not in ("yes", "y"):
        raise _prompt.PromptError(f"Nothing was stored. Revoke the key you just made ({auth.KEYS_PAGE}), sign in there as "
                                  "the right person, then run: ic connect")


NO_DATA = "{name}: no data connection. {why} Configuration only."


def health_gate(api, co, me):
    """Fail closed: a data login is allowed only when nothing marks the company as handling health
    information AND that has been explicitly declared (at onboarding or once by the SE)."""
    name = co["company_name"]
    verts = {v["id"]: v.get("key") for v in api.all("/verticals")}
    locs = [l for l in api.all(f"/companies/{co['id']}/locations") if l.get("is_active")]
    if not locs:
        raise SystemExit(NO_DATA.format(name=name, why="It has no active locations, so it can't be checked."))
    if any(verts.get(l.get("vertical_id")) in HEALTHCARE for l in locs):
        raise SystemExit(NO_DATA.format(name=name, why="A location is in the healthcare vertical."))
    path = ws.company_dir(name) / "company.json"
    rec = ws.read_json(path, {})
    hi = rec.get("health_information")
    if hi is None:
        ws.say(f"{name}: does this company handle patient or health information (clinics, dental, pharmacy, "
               f"therapy, home health, medical billing)?")
        q = (f"Does {name} handle patient or health information (clinics, dental, pharmacy, therapy, home health, "
             "medical billing)?\n\nType yes or no.")
        ans = _prompt.ask("Health information", q, "Type yes or no: ", f'ic connect --company "{name}"', secret=False).lower()
        if ans not in ("yes", "no"):
            raise SystemExit(NO_DATA.format(name=name, why="No answer recorded."))
        hi = ans == "yes"
        rec.update(health_information=hi, health_declared_by=me.get("email"),
                   health_declared_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), health_source="data connection prompt")
        ws.write(path, rec)
    if hi:
        raise SystemExit(NO_DATA.format(name=name, why="It handles health information "
                                        f"(recorded {rec.get('health_declared_at', '')} by {rec.get('health_declared_by', '?')})."))


def connect_data(a):
    api = admin_api()
    me, _ = reseller(api)
    co = resolve(api, me["reseller_id"], a.company)
    name = co["company_name"]
    ws.allow(name)
    health_gate(api, co, me)
    k, user = _ask_key(f"the frontline user created for you at {name}", "Read calls and conversations, and Read alerts",
                       f'ic connect --company "{name}"', not a.no_browser)
    if user["role"] != "frontline_user" or user.get("company_id") != co["id"]:
        raise SystemExit(f"Nothing was stored: this key must belong to a frontline user at {name} (it belongs to a "
                         f"{user['role']}{'' if user.get('company_id') == co['id'] else ' somewhere else'}).")
    auth.store(auth.account(name), k, user, company=name, company_id=co["id"])
    ws.say(f"Data connection saved for {name}: {user['email']} · frontline_user")


def _renewal_line(p):
    r = auth.renewal(p)
    if not r:
        return None
    if r[1] < 0:
        return f"This key is past the longest a full-access key lasts ({r[0]}). Replace it now: ic connect"
    if r[1] <= auth.WARN_DAYS:
        return f"This key stops working by {r[0]} at the latest ({r[1]} days). Replace it: ic connect"
    return f"Key good until {r[0]} at the latest"


def cmd_status(a):
    profs = dict(auth.profiles())
    env = bool(auth.os.environ.get(auth.KEY_ENV))
    if env:
        profs["admin"] = {}
    if "admin" not in profs:
        ws.say("Not connected. Run: ic connect"); return 1
    bad = 0
    for acct, p in sorted(profs.items()):
        who = "admin" if acct == "admin" else f"data connection · {p.get('company')}"
        try:
            api = Api(acct)
            if acct == "admin":
                me, r = reseller(api)
                ro = " (read-only)" if me["role"] == "reseller_support" else ""
                ws.say(f"Connected as {me.get('display_name') or me['email']} · {me['email']} · {me['role']}{ro} · "
                       f"{r.get('reseller_name')}{' · key from ' + auth.KEY_ENV if env else ''}")
                line = _renewal_line(p)
                if line:
                    ws.say(line)
            else:
                me = api.one("/me")
                ws.say(f"{who}: {me['email']} · {me['role']}")
        except (auth.AuthError, ApiError) as e:
            bad = 1
            ws.say(f"{who}: {e if isinstance(e, auth.AuthError) else e.message}")
    return bad


def cmd_start(a):
    """Everything a session needs, in one command: the connection, the helper files, and whether an update is out."""
    rc = cmd_status(a)
    if not helpers.has_token():
        ws.say("No helper access yet. Run: ic helpers token"); return 1
    rc = cmd_helpers_sync(a) or rc
    for line in helpers.news():
        ws.say(line)
    return rc


def cmd_update(a):
    """Updates the plugin with Claude Code's own command. The new version loads after /reload-plugins."""
    import shutil, subprocess
    exe = shutil.which("claude")
    if not exe:
        ws.say(helpers.UPDATE_BY_HAND); return 1
    for args in (["plugin", "marketplace", "update", helpers.MARKETPLACE], ["plugin", "update", helpers.PLUGIN_ID]):
        r = subprocess.run([exe, *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
        if r.returncode:
            ws.say(((r.stderr or r.stdout).strip().splitlines() or ["The update failed."])[-1], err=True)
            ws.say(helpers.UPDATE_BY_HAND, err=True)
            return 1
    ws.say((r.stdout.strip().splitlines() or ["Updated."])[-1])
    ws.say("To load it in this session, type: /reload-plugins")


def cmd_disconnect(a):
    profs = auth.profiles()
    accts = list(profs) if a.all else [auth.account(a.company)]
    for acct in accts:
        if acct not in profs:
            ws.say("Not connected" + (f" for {a.company}." if a.company else ".")); continue
        auth.forget(acct)
        what = f" for {profs[acct].get('company')}" if acct != "admin" else ""
        ws.say(f"Disconnected{what}: the key was deleted from this computer. It still works until you revoke it: "
               f"{auth.KEYS_PAGE}")
    if a.all and helpers.has_token():
        helpers.clear_token()
        ws.say("Your helper access code was deleted from this computer.")
    if auth.os.environ.get(auth.KEY_ENV):
        ws.say(f"{auth.KEY_ENV} is still set in this environment, so ic keeps using that key until you unset it.")


def cmd_companies(a):
    api = admin_api()
    me, r = reseller(api)
    cos = sorted(all_companies(api, me["reseller_id"]), key=lambda c: c.get("company_name", "").lower())
    ws.ROOT.mkdir(parents=True, exist_ok=True)
    ws.write(ws.ROOT / "companies.json", cos)
    ws.say(f"{r.get('reseller_name')}: {len(cos)} companies")
    for c in cos:
        ws.say(f"  {c['company_name']:45} {'active' if c.get('is_active') else 'INACTIVE':8} "
               f"MFA {'on ' if c.get('mfa_enforced') else 'off'}  {', '.join(sorted(c.get('enabled_products') or []))}")
    ws.say(f"detail: {ws.ROOT / 'companies.json'}")


def cmd_config_get(a):
    api = admin_api()
    me, _ = reseller(api)
    co = resolve(api, me["reseller_id"], a.company)
    cid = co["id"]
    out = {"pulled_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "company": api.one(f"/companies/{cid}"),
           "products": api.one(f"/companies/{cid}/products"), "locations": [],
           "users": [api.one(f"/companies/{cid}/users/{u['id']}") for u in api.all(f"/companies/{cid}/users")],  # list omits locations
           "connectors": api.one(f"/companies/{cid}/connectors")}
    for u in out["users"]:  # the company's own people and contacts are never redacted
        ws.allow(u.get("email"), u.get("first_name"), u.get("last_name"), u.get("display_name"))
    ws.allow(out["company"].get("primary_admin_contact_name"), out["company"].get("primary_admin_contact_email"))
    for l in sorted(api.all(f"/companies/{cid}/locations"), key=lambda x: x.get("location_name", "")):
        lid = l["id"]
        ws.allow(l.get("support_contact_name"), l.get("support_contact_email"))
        rules = [api.one(f"/locations/{lid}/first-alert/rules/{r['id']}")  # the list omits triggers
                 for r in api.all(f"/locations/{lid}/first-alert/rules")]
        out["locations"].append({
            **l,
            "connectors": api.all(f"/locations/{lid}/connectors"),
            "groups": [api.one(f"/locations/{lid}/user-groups/{g['id']}") for g in api.all(f"/locations/{lid}/user-groups")],
            "rules": rules,
            "first_alert_numbers": api.one(f"/locations/{lid}/first-alert/config"),
            "insights_hub_setup": api.one(f"/locations/{lid}/insights-hub/setup"),
        })
    d = ws.company_dir(co["company_name"])
    ws.write(d / "config.json", out)
    ws.write(d / "config.md", summary_md(out))
    L = out["locations"]
    ws.say(f"{co['company_name']} · {'active' if co.get('is_active') else 'INACTIVE'} · MFA {'on' if co.get('mfa_enforced') else 'off'}")
    ws.say(f"  {sum(l['is_active'] for l in L)} active / {len(L)} locations · {len(out['users'])} users · "
           f"{len(out['connectors'] or [])} connectors · {sum(len(l['groups']) for l in L)} groups · "
           f"{sum(len(l['rules']) for l in L)} rules ({sum(r.get('enabled', False) for l in L for r in l['rules'])} on)")
    ws.say(f"detail: {d / 'config.md'}  ·  {d / 'config.json'}")


def summary_md(c):
    co = c["company"]
    lines = [f"# {co['company_name']}", "",
             f"Pulled {c['pulled_at']} · {'active' if co.get('is_active') else 'inactive'} · "
             f"MFA {'on' if co.get('mfa_enforced') else 'off'} · products: {', '.join(co.get('enabled_products') or [])}", "",
             "## Locations", "", "| Location | Active | Connectors | Groups | Rules on/total | First Alert numbers |",
             "|---|---|---|---|---|---|"]
    for l in c["locations"]:
        nums = sum(len(m.get("monitored_numbers") or []) for m in (l["first_alert_numbers"] or {}).get("connector_mappings") or [])
        lines.append(f"| {l['location_name']} | {'yes' if l.get('is_active') else 'no'} | {len(l['connectors'])} | "
                     f"{len(l['groups'])} | {sum(r.get('enabled', False) for r in l['rules'])}/{len(l['rules'])} | {nums} |")
    lines += ["", "## Users", "", "| Email | Role | Status | Locations |", "|---|---|---|---|"]
    names = {l["id"]: l["location_name"] for l in c["locations"]}
    for u in sorted(c["users"], key=lambda u: u.get("email", "")):
        lines.append(f"| {u.get('email')} | {u.get('role')} | {u.get('status')} | "
                     f"{', '.join(names.get(x['location_id'], '?') for x in u.get('locations') or []) or '-'} |")
    return "\n".join(lines) + "\n"


def cmd_helpers_sync(a):
    if getattr(a, "channel", None):
        helpers.set_channel(a.channel)
    r = helpers.sync()
    st = r["status"]
    if st == "offline":
        ws.say(f"helpers {r['channel']} {r['version']} (cached; {r['reason']})")
    elif st == "skill_too_old":
        ws.say(f"New helpers need skill {r['need']} (installed {r['have']}). Keeping cached helpers "
               f"{r['version'] or '(none)'}. Update the skill: ic update")
        return 1
    else:
        extra = (f" · updated: {', '.join(r['changed'])}" if r["changed"] else "") + \
                (f" · removed: {', '.join(r['removed'])}" if r["removed"] else "")
        ws.say(f"helpers {r['channel']} {r['version']}: {r['files']} files, "
               f"{'up to date' if st == 'current' else 'synced'}{extra}")
        ws.say(f"helper files: {r['path']}")


def cmd_helpers_status(a):
    ch = helpers.channel()
    m = helpers.cached_manifest(ch)
    ws.say(f"channel {ch} · token {'saved' if helpers.has_token() else 'missing (ic helpers token)'} · "
           + (f"cached {m['version']} ({len(m.get('files', {}))} files, published {m.get('generated')})" if m else "nothing cached (ic helpers sync)")
           + f" · skill {helpers.skill_version()}")


def cmd_helpers_token(a):
    if a.clear:
        helpers.clear_token(); ws.say("Helper token removed."); return
    helpers.set_token()
    ws.say("Helper access saved and checked. Run: ic helpers sync")


# ------------------------------------------------------------------ sheet / plan / apply / verify / revert
import json as _json, pathlib as _pl
from . import sheet as _sheet, plan as _plan, state as _state, apply as _apply, quote as _quote, change as _change
from . import connkey as _connkey, guide as _guide, page as _page


def _now():
    return time.strftime("%Y-%m-%dT%H-%M-%S")


def _allow_intake(d):
    co = d["company"]
    ws.allow(co.get("company_name"), co.get("admin_name"), co.get("admin_email"), co.get("data_login_email"),
             co.get("data_login_name"), co.get("approved_by"))
    for l in d["locations"]:
        ws.allow(l.get("location_name"), l.get("support_name"), l.get("support_email"))
    for p in d["people"]:
        ws.allow(p.get("email"), p.get("first_name"), p.get("last_name"),
                 f"{p.get('first_name')} {p.get('last_name')}")


def _allow_live(live):
    co = live.get("company") or {}
    ws.allow(co.get("company_name"), co.get("primary_admin_contact_name"), co.get("primary_admin_contact_email"))
    for l in live["locations"]:
        ws.allow(l.get("location_name"), l.get("support_contact_name"), l.get("support_contact_email"))
    for u in live["users"]:
        ws.allow(u.get("email"), u.get("first_name"), u.get("last_name"), u.get("display_name"))


def cmd_sheet_read(a):
    schema = _plan.load_json_helper("intake/config-schema.json")
    d = _sheet.read(a.file, schema, _plan.license_defs())
    _allow_intake(d)
    name = d["company"].get("company_name") or _pl.Path(a.file).stem
    out = ws.company_dir(name)
    ws.write(out / "intake.json", d)
    ws.write(out / "sheet-problems.md", _sheet.problems_md(d))
    P = d["problems"]
    e, w = sum(p["level"] == "error" for p in P), sum(p["level"] == "warning" for p in P)
    ws.say(f"{name}: {len(d['locations'])} locations, {len(d['extensions'])} lines, {len(d['people'])} people, "
           f"{len(d['alert_recipients'])} alert recipient rows · {e} error(s), {w} warning(s)")
    for p in P[:15]:
        ws.say(f"  {p['level']}: {p['tab']}{' row ' + str(p['row']) if p['row'] else ''}"
               f"{' · ' + p['field'] if p['field'] else ''}: {p['message']}")
    if len(P) > 15:
        ws.say(f"  … {len(P) - 15} more in sheet-problems.md")
    ws.say(f"intake: {out / 'intake.json'}")
    return 1 if e else 0


def _find_company(api, rid, name):
    for c in all_companies(api, rid):
        if (c.get("company_name") or "").lower() == name.lower():
            return c


def _verticals(api):
    return {v["id"]: v.get("key") for v in api.all("/verticals")}


def _live(api, rid, name, verts, company_id=None):
    co = None
    if company_id:
        co = {"id": company_id}
    else:
        co = _find_company(api, rid, name)
    live = _state.pull(api, co["id"], verts) if co else _state.empty(name)
    _allow_live(live)
    return live


def cmd_plan(a):
    d = ws.read_json(a.intake)
    if not d or "company" not in d:
        raise SystemExit(f"{a.intake} is not an intake file. Run: ic sheet read <sheet.xlsx>")
    _allow_intake(d)
    if _plan.REDACTED in _json.dumps(d, ensure_ascii=False):
        raise SystemExit("The intake file has removed detail in it; run ic sheet read again.")
    errs = [p for p in d["problems"] if p["level"] == "error"]
    if errs:
        raise SystemExit(f"The sheet has {len(errs)} error(s); fix them and run ic sheet read again.")
    ph = _sheet.placeholders(d)
    if ph:
        raise SystemExit(f"The sheet still has {len(ph)} placeholder value(s) from the quote (TBD, or an address ending "
                         f"{_sheet.PLACEHOLDER_DOMAIN}), for example {ph[0][0]}. Replace them and run ic sheet read again.")
    sets = _plan.standard_sets()
    desired = _plan.desired_from_intake(d, sets)  # licence errors stop here, before any API call
    name = desired["company"]["name"]
    api = admin_api()
    me, _r = reseller(api)
    verts = _verticals(api)
    live = _live(api, me["reseller_id"], name, verts)
    p = _plan.build(d, live, desired=desired, sets=sets, reseller_id=me["reseller_id"], created_by=me.get("email"),
                    created_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    return _write_plan(p, name)


def _write_plan(p, name):
    """plans/<ts>/plan.json + plan.md and the summary (ic plan, ic change). 1 on validation errors."""
    ops, b, pilot, left = p["ops"], p["batches"], p["pilot"], p["left"]
    base = ws.company_dir(name) / "plans"
    pd, i = base / _now(), 1
    while pd.exists():  # never overwrite a plan
        i += 1
        pd = base / f"{_now()}-{i}"
    pd.mkdir(parents=True)
    ws.write(pd / "plan.json", p)
    ws.write(pd / "plan.md", _plan.render_md(p))
    errs = [m for l, m in p["validation"] if l == "error"]
    what = f"change: {p['source']}" if p.get("kind") == "change" else ('new company' if not p['company_id'] else 'existing company')
    ws.say(f"{name}: {what} · {len(ops)} change(s)"
           + (f" · staged: pilot {pilot} ({len(b['pilot'])}), then rest ({len(b['rest'])})" if pilot else ""))
    kinds = {}
    for o in ops:
        kinds[o["kind"]] = kinds.get(o["kind"], 0) + 1
    ws.say("  " + ", ".join(f"{k} {v}" for k, v in kinds.items()) if kinds else "  nothing to change")
    if p["manual"]:
        ws.say("  not done by this plan: " + "; ".join(m["item"] for m in p["manual"]))
    for x in p["notes"] if p.get("kind") == "change" else []:
        ws.say(f"  note: {x}")
    if left:
        ws.say(f"  left unchanged: {len(left)} item(s) not on the sheet")
    bad = [x for x in p.get("licenses_live") or [] if not x["license"] and x.get("kind") != "data_login"]
    if bad:
        ws.say(f"  people on the company now without a recognised License: {len(bad)} (listed in plan.md)")
    for l, m in p["validation"]:
        ws.say(f"  validate {l}: {m}")
    ws.say(f"plan: {pd / 'plan.md'}  ·  {pd / 'plan.json'}")
    return 1 if errs else 0


def _prior(name):
    """The desired state of the company's latest sheet plan with every stage applied, or None."""
    for pf in sorted((ws.company_dir(name) / "plans").glob("*/plan.json"), reverse=True):
        p = ws.read_json(pf) or {}
        st = ws.read_json(pf.parent / "state.json") or {}
        if p.get("kind") == "sheet" and p.get("batches") and all(b in (st.get("applied") or {}) for b in p["batches"]):
            return p.get("desired")
    return None


def cmd_change(a):
    """ic change "<company>" <operation> ...: plans one change; nothing is written to the company."""
    args = {k: v for k, v in vars(a).items() if k not in ("fn", "cmd", "company", "op")}
    api = admin_api()
    me, _r = reseller(api)
    co = resolve(api, me["reseller_id"], a.company)
    verts = _verticals(api)
    live = _live(api, me["reseller_id"], co["company_name"], verts, company_id=co["id"])
    try:
        p = _change.plan_change(live, a.op, args, _prior(co["company_name"]), verticals=verts,
                                reseller_id=me["reseller_id"], created_by=me.get("email"),
                                created_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    except _change.ChangeError as e:
        ws.say(str(e), err=True); return 1
    # only what the change matched or validated is exempt from the scrub: live names, the new person, the new team
    D = p["desired"]
    for e in p["changed"]["people"]:
        u = D["users"][e]
        ws.allow(e, u.get("first_name"), u.get("last_name"), f"{u.get('first_name')} {u.get('last_name')}")
    for n in p["changed"]["locations"]:
        ws.allow(n, D["locations"][n].get("site"), D["locations"][n].get("department"))
    for o in p["ops"]:
        if o["kind"].startswith("connector."):
            ws.allow(o["name"], o.get("domain"), o.get("api_url"))
        if o["kind"] in _plan.KEY_ITEMS:  # whether the key is ready (the stored time only; the key is not read)
            o["key_ready"] = _connkey.ready(co["company_name"], o["loc"], o["name"])
            p["notes"].append(f"The connection's key is in the keychain; it is usable for {_connkey.TTL // 60} minutes from when it was typed."
                              if o["key_ready"] else
                              f"The connection's key isn't in the keychain yet. Before ic apply --apply, "
                              f"run: {_connkey.command(co['company_name'], o['loc'], o['name'])}")
    return _write_plan(p, co["company_name"])


def _key_host(company, team, name):
    """The API address the company's newest plan sends this connection's key to, or None."""
    norm = lambda x: " ".join(str(x or "").split()).lower()
    plans = (ws.company_dir(company) / "plans").glob("*/plan.json")
    for pf in sorted(plans, reverse=True):
        for o in (ws.read_json(pf) or {}).get("ops") or []:
            if o.get("kind") in _plan.KEY_ITEMS and norm(o.get("loc")) == norm(team) and norm(o.get("name")) == norm(name):
                return o.get("api_url") or None
    return None


def cmd_connector_key(a):
    """ic connector key "<company>" --team <location> --name <connection>: the connection's API key, typed
    at a masked prompt and stored in the keychain, usable for 30 minutes and deleted by the next ic command after
    that. --forget deletes it at once. No sign-in, no API call: the names are those of the plan (ic change ... add-connection)."""
    company, team, name = (" ".join((x or "").split()) for x in (a.company, a.team, a.name))
    if not (company and team and name):
        raise SystemExit("Give the company, --team and --name exactly as the plan names them.")
    ws.allow(company, team, name)
    if a.forget:
        if not _connkey.forget(company, team, name):
            ws.say(f"Key of {name} at {team} ({company}) could NOT be deleted: the OS keychain isn't available to ic (is it "
                   "locked?). Unlock it and run this again.", err=True); return 1
        ws.say(f"Key of {name} at {team} ({company}) deleted from the keychain (if it was there).")
        return 0
    try:
        _connkey.ask(company, team, name, _key_host(company, team, name))
    except (_connkey.ConnKeyError, _prompt.PromptError) as e:
        ws.say(str(e), err=True); return 1
    ws.say(f"Key of {name} at {team} ({company}) stored in the keychain. It is usable for {_connkey.TTL // 60} minutes: "
           f"the next ic apply --apply of the plan that creates this connection (or updates its key) uses it once and "
           f"deletes it. After "
           f"{_connkey.TTL // 60} minutes the next ic command deletes it; if you won't run ic again, delete it now with "
           f"--forget.")
    return 0


def _load(path, fmt):
    """A plan or snapshot file, or None for anything else (missing, a folder, not JSON, another format)."""
    try:
        p = ws.read_json(path)
    except (OSError, ValueError):
        return None
    return p if isinstance(p, dict) and p.get("format") == fmt else None


def _load_plan(path):
    p = _load(path, "ic-plan/1")
    if not p:
        raise SystemExit(f"{path} is not a plan file. Give the path of the plan.json that ic plan or ic change printed.")
    ws.allow(p.get("company_name"))
    for e in p["desired"]["users"]:
        ws.allow(e)
    ws.allow(*p["desired"]["locations"].keys())
    return p


def cmd_validate(a):
    p = _load_plan(a.plan)
    res = _plan.validate(p)
    for l, m in res:
        ws.say(f"{l}: {m}")
    errs = sum(1 for l, _ in res if l == "error")
    ws.say(f"validate: {'OK' if not errs else 'FAILED'} · {errs} error(s), {len(res) - errs} warning(s)")
    return 1 if errs else 0


def _require_writer(me):
    if me.get("role") != "reseller_admin":
        raise SystemExit(f"{me.get('role')} is read-only: ic won't apply changes with this login.")


def cmd_apply(a):
    pf = _pl.Path(a.plan).resolve()
    p = _load_plan(pf)
    errs = [m for l, m in _plan.validate(p) if l == "error"]
    if errs:
        raise SystemExit("Refused: the plan doesn't validate:\n  " + "\n  ".join(errs))
    st_path = pf.parent / "state.json"
    st = ws.read_json(st_path, {"applied": {}})
    order = list(p["batches"])
    todo = [b for b in order if b not in st["applied"]]
    if not todo:
        ws.say("Every stage of this plan is already applied. Run: ic verify"); return 0
    batch = a.batch or todo[0]
    if batch not in p["batches"]:
        raise SystemExit(f"No stage {batch}; this plan has: {', '.join(order)}")
    if batch in st["applied"]:
        raise SystemExit(f"Stage {batch} is already applied.")
    if batch != todo[0]:
        raise SystemExit(f"Apply stage {todo[0]} first.")
    expect = p["before_hash"] if not st["applied"] else st["applied"][order[order.index(batch) - 1]]["after_hash"]
    byn = {o["n"]: o for o in p["ops"]}
    mfa = [o for o in (byn[n] for n in p["batches"][batch]) if _apply.sets_mfa(o)]
    if mfa:
        raise SystemExit("Refused, nothing was written: sign-in codes (MFA) can't be changed with an API key "
                         f"(change {', '.join(str(o['n']) for o in mfa)}). Change them in the Admin UI, then plan again.")
    if a.apply:
        helpers.require_current()
    if a.apply:  # before any write (and any API call): the key of every key item (new connection, key update) is ready
        miss = [o for o in (byn[n] for n in p["batches"][batch])
                if o["kind"] in _plan.KEY_ITEMS and not _connkey.ready(p["company_name"], o["loc"], o["name"])]
        if miss:
            raise SystemExit(f"Refused, nothing was written: the key of {len(miss)} connection(s) isn't in the "
                             f"keychain (a key is usable for {_connkey.TTL // 60} minutes). Run:\n  "
                             + "\n  ".join(_connkey.command(p["company_name"], o["loc"], o["name"]) for o in miss)
                             + f"\nthen apply again: ic apply {pf}{' --batch ' + batch if len(order) > 1 else ''} --apply")
    api = admin_api()
    me, _r = reseller(api)
    _require_writer(me)
    if me["reseller_id"] != p["reseller_id"]:
        raise SystemExit("Refused: this plan was made for another reseller.")
    verts = _verticals(api)
    cid = p.get("company_id") or (st.get("company_id"))
    live = _live(api, me["reseller_id"], p["company_name"], verts, company_id=cid)
    if not cid and live.get("company"):
        cid = live["company"]["id"]
    h = _state.digest(_state.model(live))
    if h != expect:
        raise SystemExit(f"Refused: {p['company_name']} changed since this plan was made "
                         f"({'planned' if not st['applied'] else 'last stage'} {expect[:12]}, now {h[:12]}). Run ic plan again.")
    ops = [byn[n] for n in p["batches"][batch]]  # the stage's own order (stage-sorted)
    ex = _apply.Executor(api, me["reseller_id"], live, p["company_name"], verts, apply=a.apply,
                         plan_id=p["before_hash"] + batch)
    label = f"stage {batch} " if len(order) > 1 else ""
    if not a.apply:
        lines = _apply.dry_lines(ex, ops)
        ws.write(pf.parent / f"dry-run-{batch}.txt", "\n".join(lines) + "\n")
        ws.say(f"DRY RUN {label}· {p['company_name']} · {len(ops)} change(s), {sum(1 for x in ex.log if not x.get('note'))} write(s) · live state matches the plan")
        for l in lines[:a.show]:
            ws.say(l)
        if len(lines) > a.show:
            ws.say(f"  … full list: {pf.parent / f'dry-run-{batch}.txt'}")
        new = [o["user"] for o in ops if o["kind"] in ("user.create", "user.invite")]
        ws.say(f"Invitation emails: {', '.join(new) if new else 'none'}")
        ws.say(f"Nothing written. To apply: ic apply {pf} {'--batch ' + batch + ' ' if len(order) > 1 else ''}--apply")
        return 0
    sd = ws.company_dir(p["company_name"]) / "snapshots"
    sd.mkdir(parents=True, exist_ok=True)
    snap = sd / f"{_now()}.json"
    ws.write(snap, {"format": "ic-snapshot/1", "company_name": p["company_name"], "reseller_id": me["reseller_id"],
                    "plan": str(pf), "batch": batch, "live": live})
    ws.say(f"snapshot {snap.name}")
    failed = partial = None
    for o in ops:
        try:
            ex.run(o)
        except _apply.Stop as e:  # partial: the item's write landed but it didn't finish (a connection not running)
            failed, partial = str(e), e.partial and f"change {o['n']} {e.partial}"; break
        except ApiError as e:
            failed = f"Change {o['n']} ({o['label']}) failed: {e}"; break
    ws.write(pf.parent / f"apply-log-{batch}-{_now()}.json", ex.log)
    ws.say(f"{len(ex.done)}/{len(ops)} applied" + (f"; {partial}" if partial else ""))
    if failed:
        ws.say(f"STOPPED: {failed}")
        ws.say(f"To undo what was applied: ic revert {snap}")
        return 1
    cid = cid or ex.idx.company_id
    after = _state.pull(api, cid, verts)
    _allow_live(after)
    am = _state.model(after)
    st.setdefault("company_id", cid)
    st["applied"][batch] = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "snapshot": str(snap), "after_hash": _state.digest(am)}
    ws.write(st_path, st)
    left_ops, _ = _plan.diff(p["desired"], am, "sheet")
    rest = [b for b in order if b not in st["applied"]]
    if p.get("kind") == "sheet" and not rest:
        rec_path = ws.company_dir(p["company_name"]) / "company.json"
        rec = ws.read_json(rec_path, {})
        if "health_information" not in rec:
            rec.update(health_information=p["health_information"], health_declared_by=me.get("email"),
                       health_declared_at=time.strftime("%Y-%m-%dT%H:%M:%S%z"), health_source="onboarding intake")
            ws.write(rec_path, rec)
    ws.say(f"verify: {'OK' if not left_ops else str(len(left_ops)) + ' change(s) still to make'}"
           + (f" (stage{'s' if len(rest) > 1 else ''} {', '.join(rest)} not applied yet)" if rest else ""))
    ws.say(f"revert: ic revert {snap}")
    if rest:
        ws.say(f"next: check {p.get('pilot') or 'the result'}, then ic apply {pf} --batch {rest[0]}")
    return 0


def cmd_verify(a):
    api = admin_api()
    me, _r = reseller(api)
    co = resolve(api, me["reseller_id"], a.company)
    pf = a.plan
    if not pf:
        plans = sorted((ws.company_dir(co["company_name"]) / "plans").glob("*/plan.json"))
        if not plans:
            raise SystemExit("No plan to verify against. Give one with --plan.")
        pf = plans[-1]
    p = _load_plan(pf)
    live = _state.pull(api, co["id"], _verticals(api))
    _allow_live(live)
    lm = _state.model(live)
    ops, _ = _plan.diff(p["desired"], lm, p.get("mode", "sheet"))
    d = ws.company_dir(co["company_name"])
    md = "# Verify\n\n" + (f"Plan {pf}\n\n" + "\n".join(f"- {o['label']}" for o in ops) if ops else "Live matches the plan.\n")
    lic = []
    if p["desired"].get("packaging") == "current":
        defs = p.get("licenses") or _plan.license_defs()
        lic = [x for x in _plan.derive_licenses(lm, p["desired"], defs, _plan.default_set()) if x.get("kind") != "data_login"]
        bad = [x for x in lic if not x["license"]]
        md += ("\n## Licenses\n\n| Person | License |\n|---|---|\n" +
               "".join(f"| {x['email']} | {defs[x['license']]['label'] if x['license'] else 'not recognised: ' + x['reason']} |\n"
                       for x in lic))
    ws.write(d / "verify.md", md)
    ws.say(f"verify {co['company_name']} against {_pl.Path(pf).parent.name}: "
           + ("OK, live matches the plan" if not ops else f"{len(ops)} difference(s)"))
    for o in ops[:20]:
        ws.say(f"  {o['label']}")
    codes = _plan.codes_by_hand(p["desired"], lm)
    if codes:
        ws.say(f"  still to do by hand: {codes}")
    if lic:
        bad = [x for x in lic if not x["license"]]
        ws.say(f"  licenses: {len(lic) - len(bad)} of {len(lic)} people match a License"
               + (f"; not recognised: {len(bad)}" if bad else ""))
        for x in bad[:20]:
            ws.say(f"    {x['email']}: {x['reason']}")
    return 1 if ops else 0


def cmd_revert(a):
    sf = _pl.Path(a.snapshot).resolve()
    s = _load(sf, "ic-snapshot/1")
    if not s:
        raise SystemExit(f"{sf} is not a snapshot file.")
    if a.apply:
        helpers.require_current()
    api = admin_api()
    me, _r = reseller(api)
    _require_writer(me)
    if me["reseller_id"] != s["reseller_id"]:
        raise SystemExit("Refused: this snapshot is from another reseller.")
    verts = _verticals(api)
    _allow_live(s["live"])
    ws.allow(s["company_name"])
    if any("lines" not in u for u in s["live"]["users"]):
        ws.say("People's lines are not in this snapshot (it was taken before ic read them), so they are left as they are.")
    cid = (s["live"].get("company") or {}).get("id")
    if not cid:
        co = _find_company(api, me["reseller_id"], s["company_name"])
        cid = co and co["id"]
    if not cid:
        ws.say("Nothing to revert: the company doesn't exist."); return 0
    live = _state.pull(api, cid, verts)
    _allow_live(live)
    want = _state.model(s["live"])
    lm = _state.model(live)
    ops, _ = _plan.diff(want, lm, "full", delete_created=a.delete_created)
    codes = _plan.codes_by_hand(want, lm)
    if codes:
        ws.say(f"Not part of the revert: {codes}.")
    clash = _plan.connection_clashes(want, lm, ops)
    if clash:
        raise SystemExit("Refused, nothing was written:\n  " + "\n  ".join(clash))
    ex = _apply.Executor(api, me["reseller_id"], live, s["company_name"], verts, apply=a.apply, plan_id="revert" + sf.name)
    out = sf.parent / f"revert-{sf.stem}"
    out.mkdir(exist_ok=True)
    if not a.apply:
        lines = _apply.dry_lines(ex, ops)
        ws.write(out / "dry-run.txt", "\n".join(lines) + "\n")
        ws.say(f"DRY RUN revert · {s['company_name']} to {sf.stem} · {len(ops)} change(s)")
        for l in lines[:a.show]:
            ws.say(l)
        if len(lines) > a.show:
            ws.say(f"  … full list: {out / 'dry-run.txt'}")
        ws.say(f"Nothing written. To revert: ic revert {sf} {'--delete-created ' if a.delete_created else ''}--apply")
        return 0
    snap = ws.company_dir(s["company_name"]) / "snapshots" / f"{_now()}.json"
    ws.write(snap, {"format": "ic-snapshot/1", "company_name": s["company_name"], "reseller_id": me["reseller_id"],
                    "plan": f"revert {sf.name}", "batch": "revert", "live": live})
    ws.say(f"snapshot {snap.name}")
    failed = None
    for o in ops:
        try:
            ex.run(o)
        except (_apply.Stop, ApiError) as e:
            failed = f"{o['label']}: {e}"; break
    ws.write(out / f"apply-log-{_now()}.json", ex.log)
    ws.say(f"{len(ex.done)}/{len(ops)} reverted")
    if failed:
        ws.say(f"STOPPED: {failed}"); return 1
    now = _state.model(_state.pull(api, cid, verts))
    rest, _ = _plan.diff(want, now, "full", delete_created=a.delete_created)
    exact = _apply.exact_diff(want, now)
    ws.write(out / "exact-diff.txt", "\n".join(exact) + "\n")
    ws.say(f"verify: {'OK' if not rest else str(len(rest)) + ' change(s) left'} · "
           + ("identical to the snapshot" if not exact else f"{len(exact)} remaining difference(s) (created since, now inactive): {out / 'exact-diff.txt'}"))
    return 1 if rest else 0


# ------------------------------------------------------------------ main
def cmd_quote(a):
    """ic quote new <name>  |  ic quote <quote.json>. No sign-in: helpers only."""
    if a.target == "new":
        if not a.name:
            raise SystemExit("Usage: ic quote new \"<prospect name>\"")
        ws.allow(a.name)
        out = ws.ROOT / "quotes" / ws.slug(a.name)
        out.mkdir(parents=True, exist_ok=True)
        f = out / "quote.json"
        if f.exists() and not a.force:
            raise SystemExit(f"{f} already exists. Edit it, or add --force to start again.")
        ws.write(f, _quote.template(a.name, _quote.schema()))
        ws.say(f"quote input: {f}")
        ws.say("Fill it in from the quoting guide's questions ($help explains each field), then run: ic quote " + str(f))
        return 0
    path = _pl.Path(a.target)
    q = ws.read_json(path)
    if not isinstance(q, dict) or "prospect" not in q:
        raise SystemExit(f"{path} is not a quote file. Start one with: ic quote new \"<prospect name>\"")
    q.pop("$help", None)
    pr = q.get("prospect") or {}
    ws.allow(pr.get("name"), pr.get("short_name"), (q.get("partner") or {}).get("name"), (q.get("partner") or {}).get("contact"))
    for s in q.get("sites") or []:
        ws.allow(s.get("name"), *((s.get("address") or {}).values()))
        ws.allow(*(s.get("departments") or []))
    for t in q.get("teams") or []:
        ws.allow(t.get("name"), t.get("site"), t.get("department"), *((t.get("address") or {}).values()))
    for grp in (q.get("people") or {}).values():
        for p in grp if isinstance(grp, list) else []:
            if isinstance(p, dict):
                ws.allow(p.get("first_name"), p.get("last_name"), p.get("email"),
                         f"{p.get('first_name')} {p.get('last_name')}", *(p.get("teams") or []))
    ws.allow(*(((q.get("home_office") or {}).get("address") or {}).values()))
    try:
        r = _quote.build(q)
    except _quote.QuoteError as e:
        ws.say(str(e), err=True); return 1
    ws.allow(*(l["name"] for l in r["locations"]))
    out = path.parent
    ws.write(out / "quote.md", _quote.render_md(r))
    ws.write(out / "estimate.html", _quote.render_html(r))
    cfg = _plan.load_json_helper("intake/config-schema.json")
    sheet_path = out / f"{ws.slug(pr['name'])}-config.xlsx"
    _quote.write_sheet(_quote.sheet_data(r, cfg), cfg, _plan.helper_path("intake/config-template.xlsx"), sheet_path)
    chk = _sheet.read(sheet_path, cfg)
    e = [p for p in chk["problems"] if p["level"] == "error"]
    w = len(chk["problems"]) - len(e)
    t = r["total"]
    ws.say(f"{pr['name']}: {_quote.pattern_name(r['pattern'], r['rb'])} · {r['mode']} pricing · "
           f"{r['configured']} locations")
    tiers = " · ".join(f"{_quote.fmt(t['whs'][k['key']])} at {k['label']}" for k in r["pb"]["tiers"]
                       if t["whs"][k["key"]] is not None)
    ws.say(f"estimate per month: {_quote.fmt(t['msrp'])} MSRP" + (f" · wholesale {tiers}" if tiers else "")
           + ("" if t["complete"] else " · part of it priced by Tresic (see quote.md)"))
    ws.say(f"quote (SE, shows wholesale): {out / 'quote.md'}")
    ws.say(f"customer estimate (MSRP only): {out / 'estimate.html'}")
    ws.say(f"config sheet: {sheet_path} · {len(e)} error(s), {w} warning(s) (placeholders and lines to fill in)")
    for p in e[:10]:
        ws.say(f"  error: {p['tab']}{' row ' + str(p['row']) if p['row'] else ''}: {p['message']}")
    return 1 if e else 0


def cmd_guide(a):
    """ic guide "<company>": the company's getting-started guide from its live configuration. Reads configuration
    only (no call data) and writes nothing to the company."""
    try:
        br = _page.check_branding(a.partner, a.color, a.contact)
        sign_in = _guide.check_sign_in(a.sign_in) if a.sign_in else None
    except (_page.BrandingError, _guide.GuideError) as e:
        ws.say(str(e), err=True); return 1
    ws.allow(br.get("name"), br.get("contact"), sign_in)
    api = admin_api()
    me, _r = reseller(api)
    co = resolve(api, me["reseller_id"], a.company)
    live = _live(api, me["reseller_id"], co["company_name"], _verticals(api), company_id=co["id"])
    name = co["company_name"]
    dls = _guide.data_logins(name, co["id"], auth.profiles(), auth.account(name), ws.company_dir(name))
    try:
        g = _guide.build(live, _prior(name), branding=br, sign_in=sign_in, data_logins=dls,
                         leave_out=a.leave_out or ())
    except (_change.ChangeError, _guide.GuideError) as e:
        ws.say(str(e), err=True); return 1
    out = ws.company_dir(name) / "getting-started-guide.html"
    ws.write(out, _guide.render_html(g))
    T = g["text"]["sections"]
    prods = set(g["products"])
    ws.say(f"{name}: getting-started guide · {len(g['teams'])} team(s) · {len(g['quick'])} alert(s) on · "
           f"MFA code {'mentioned' if g['mfa'] else 'not mentioned (off)'}")
    ws.say("  sections: " + "; ".join(T[k]["title"] for k in _guide.sections(g)))
    if _guide.FA not in prods:
        ws.say(f"  left out: {T['alerts']['title']} and every alert table (First Alert is off for the company)")
    if "leaders" not in _guide.sections(g):
        ws.say(f"  left out: {T['leaders']['title']} ("
               + ("Insights Hub is off for the company" if _guide.IH not in prods else
                  "nobody receives the company-wide reports") + ")")
    if not g["contacts"]:
        ws.say("  getting help: " + ("your contact from --contact" if br.get("contact") else
                                     "no contact in the company's settings and no --contact: it says to ask the administrator"))
    elif br.get("contact"):
        ws.say("  --contact not used: the company has its own contact, which the guide gives under Getting help")
    who = _guide.named(g)
    ws.say(f"  named in the guide ({len(who)}); check them before you send it:")
    for e in who:
        ws.say(f"    {g['names'][e]} <{e}>")
    ws.say("  A partner sign-in used to read call data must not be named in the guide. If one is listed above, run "
           "this command again with --leave-out <address> (repeat it for each).")
    for x in g["hidden"]:
        ws.say(f"  not shown in the guide: {x['name']} <{x['email']}>: {x['why']}")
    ws.say(f"guide: {out}")
    return 0


class _Parser(argparse.ArgumentParser):
    """Flags must be typed in full: `--a` is not `--apply`."""
    def __init__(self, *a, **kw):
        kw["allow_abbrev"] = False
        super().__init__(*a, **kw)


def main(argv=None):
    os.umask(0o077)  # everything ic writes is readable by this user only
    ap = _Parser(prog="ic", description="Intelligence Cloud admin tool")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("connect", help="connect with an API key you create in the web app (pasted in a masked window, "
                                       "never in chat); run it again to replace the key")
    p.add_argument("--company", help="data connection for one customer company, with a frontline user's key")
    p.add_argument("--no-browser", action="store_true", help="don't open the API Keys page")
    p.set_defaults(fn=cmd_connect)
    sub.add_parser("start", help="start of a session: connection, helper files, updates").set_defaults(fn=cmd_start)
    sub.add_parser("status", help="who ic is connected as").set_defaults(fn=cmd_status)
    sub.add_parser("update", help="get the latest version of the skill").set_defaults(fn=cmd_update)
    p = sub.add_parser("disconnect", help="delete the key from this computer")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--company")
    g.add_argument("--all", action="store_true", help="every key and the helper access code")
    p.set_defaults(fn=cmd_disconnect)
    sub.add_parser("companies", help="companies under your reseller").set_defaults(fn=cmd_companies)
    p = sub.add_parser("config", help="company configuration")
    cs = p.add_subparsers(dest="sub", required=True)
    q = cs.add_parser("get", help="pull the live config to ~/ic-admin/<company>/")
    q.add_argument("company"); q.set_defaults(fn=cmd_config_get)
    p = sub.add_parser("helpers", help="helper files (patterns, alert sets, templates)")
    hs = p.add_subparsers(dest="sub", required=True)
    q = hs.add_parser("sync", help="fetch changed helper files (run at the start of a session)")
    q.add_argument("--channel", choices=helpers.CHANNELS); q.set_defaults(fn=cmd_helpers_sync)
    hs.add_parser("status", help="channel, token and cached version").set_defaults(fn=cmd_helpers_status)
    q = hs.add_parser("token", help="save your helper access code")
    q.add_argument("--clear", action="store_true"); q.set_defaults(fn=cmd_helpers_token)
    p = sub.add_parser("sheet", help="company config sheet")
    ss = p.add_subparsers(dest="sub", required=True)
    q = ss.add_parser("read", help="sheet -> intake.json + problems"); q.add_argument("file"); q.set_defaults(fn=cmd_sheet_read)
    p = sub.add_parser("quote", help="recommend a configuration and estimate its cost (no sign-in): "
                                     "'ic quote new <name>' then 'ic quote <quote.json>'")
    p.add_argument("target", help="new, or a quote.json"); p.add_argument("name", nargs="?", help="prospect name (with new)")
    p.add_argument("--force", action="store_true", help="with new: start the quote file again")
    p.set_defaults(fn=cmd_quote)
    p = sub.add_parser("guide", help="write the company's getting-started guide (HTML) from its live configuration; "
                                     "nothing is written to the company")
    p.add_argument("company")
    p.add_argument("--partner", help="your company name, shown as 'Prepared by'")
    p.add_argument("--color", help="your brand colour, hex like #1F4E79")
    p.add_argument("--contact", help="name, email or phone for questions, used when the company has no contact set")
    p.add_argument("--sign-in", help="the sign-in address people use, when it isn't the default (https://...)")
    p.add_argument("--leave-out", action="append", metavar="EMAIL",
                   help="leave this person out of the guide entirely (a partner sign-in used to read call data); repeat "
                        "for each")
    p.set_defaults(fn=cmd_guide)
    p = sub.add_parser("plan", help="intake.json -> plan.json + plan.md (nothing is written to the company)")
    p.add_argument("intake"); p.set_defaults(fn=cmd_plan)
    p = sub.add_parser("change", help="plan one change to a company (people, Licenses, lines, teams); nothing is "
                                      "written until ic apply")
    p.add_argument("company")
    co = p.add_subparsers(dest="op", required=True)
    q = co.add_parser("add-person", help="add a person with a License")
    q.add_argument("--email", required=True); q.add_argument("--first-name"); q.add_argument("--last-name")
    q.add_argument("--license", required=True); q.add_argument("--team", action="append", required=True)
    q.add_argument("--line"); q.add_argument("--company-reports", action="store_true")
    q.add_argument("--no-invite", action="store_true", help="no invitation wanted: the plan warns, because creating a person always emails one")
    q.add_argument("--connection", help="the phone-system connection to use where a location has several")
    q = co.add_parser("remove-person", help="take a person out of every group, release their line, deactivate them")
    q.add_argument("--email", required=True); q.add_argument("--keep-lines", action="store_true")
    q.add_argument("--connection")
    q = co.add_parser("move-person", help="move a person from one team to another")
    q.add_argument("--email", required=True); q.add_argument("--from", dest="from_team", required=True)
    q.add_argument("--to", dest="to_team", required=True); q.add_argument("--connection")
    q = co.add_parser("license", help="change a person's License (or fix one that matches none)")
    q.add_argument("--email", required=True); q.add_argument("--to", required=True)
    q.add_argument("--team", action="append"); q.add_argument("--line"); q.add_argument("--connection")
    q = co.add_parser("line", help="give, replace or remove a person's own line")
    q.add_argument("--email", required=True)
    q.add_argument("--old", help="the line it replaces; leave out for a first line; alone, the line to remove")
    q.add_argument("--new", help="the new line; leave out to remove --old")
    q.add_argument("--connection")
    q = co.add_parser("add-team", help="add a location (a team by default)")
    q.add_argument("--name", required=True)
    q.add_argument("--type", dest="location_type", choices=_change.TYPES, default="team")
    q.add_argument("--department"); q.add_argument("--site"); q.add_argument("--vertical")
    for f in ("street", "city", "state", "zipcode", "country"):
        q.add_argument(f"--{f}")
    q = co.add_parser("add-connection", help="add a phone-system connection at a location (its API key is typed "
                                             "later with ic connector key)")
    q.add_argument("--team", required=True); q.add_argument("--name", required=True)
    q.add_argument("--domain", required=True, help="the phone-system domain")
    q.add_argument("--api-url", required=True, help="the phone system's API address (https://...)")
    q.add_argument("--type", help=f"connection type (default {_change.CONNECTOR_TYPE})")
    q = co.add_parser("stop-connection", help="stop a phone-system connection (never deleted)")
    q.add_argument("--team", required=True); q.add_argument("--name", required=True)
    q.add_argument("--release-lines", action="store_true", help="release every line still mapped on it first")
    q = co.add_parser("restart-connection", help="restart a stopped phone-system connection")
    q.add_argument("--team", required=True); q.add_argument("--name", required=True)
    q = co.add_parser("update-connection-key", help="give a phone-system connection a new API key (a mistyped or a "
                                                    "rotated one; typed first with ic connector key)")
    q.add_argument("--team", required=True); q.add_argument("--name", required=True)
    q.add_argument("--api-url", help="the phone system's API address (https://...), sent with the key when given")
    q.add_argument("--domain", help="the phone-system domain, sent with the key when given")
    p.set_defaults(fn=cmd_change)
    p = sub.add_parser("connector", help="phone-system connection keys")
    cs = p.add_subparsers(dest="sub", required=True)
    q = cs.add_parser("key", help="type a new connection's API key in a masked window (usable 30 minutes)")
    q.add_argument("company"); q.add_argument("--team", required=True); q.add_argument("--name", required=True)
    q.add_argument("--forget", action="store_true", help="delete the stored key")
    q.set_defaults(fn=cmd_connector_key)
    p = sub.add_parser("validate", help="check a plan"); p.add_argument("plan"); p.set_defaults(fn=cmd_validate)
    p = sub.add_parser("apply", help="apply a plan (dry run unless --apply)")
    p.add_argument("plan"); p.add_argument("--batch", help="stage to apply (pilot, rest)")
    p.add_argument("--apply", action="store_true"); p.add_argument("--show", type=int, default=60)
    p.set_defaults(fn=cmd_apply)
    p = sub.add_parser("verify", help="live config vs a plan"); p.add_argument("company"); p.add_argument("--plan")
    p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("revert", help="restore a snapshot (dry run unless --apply)")
    p.add_argument("snapshot"); p.add_argument("--apply", action="store_true")
    p.add_argument("--delete-created", action="store_true",
                   help="delete rules and groups created since the snapshot instead of disabling / emptying them "
                        "(only when they never alerted)")
    p.add_argument("--show", type=int, default=60); p.set_defaults(fn=cmd_revert)
    argv = sys.argv[1:] if argv is None else list(argv)
    if any("icl_" in x for x in argv):
        # An API key typed on the command line: never echoed, never used.
        ws.say("Refused: an API key is never taken on the command line. Run ic connect and paste it "
               "in the window that opens. Treat the key you typed as exposed (it may be in your shell history): revoke "
               f"it at {auth.KEYS_PAGE} and create a new one.", err=True)
        return 2
    _connkey.sweep()  # connection keys past their 30 minutes are deleted at the start of every command
    if argv[:1] == ["connector"]:
        # Nothing under connector is ever echoed back: an unexpected value may be the key. argparse's own error
        # (which quotes the value) is swallowed and replaced by a fixed message; --help still prints.
        import contextlib, io
        a = extra = None
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                a, extra = ap.parse_known_args(argv)
        except SystemExit as e:
            if e.code in (0, None):
                return 0
            a = None
        if a is None or extra:
            ws.say('Usage: ic connector key "<company>" --team <location> --name <name> [--forget]. Nothing else is '
                   "taken: the key is typed at the hidden prompt it shows, never on the command line.", err=True)
            return 2
    else:
        a = ap.parse_args(argv)
    try:
        rc = a.fn(a) or 0
    except (auth.AuthError, ApiError, TooMany, helpers.HelpersError, _plan.PlanError, _connkey.ConnKeyError, _prompt.PromptError) as e:
        ws.say(str(e), err=True); rc = 1
    except KeyboardInterrupt:
        rc = 130
    ws.finish()
    return rc


if __name__ == "__main__":
    sys.exit(main())
