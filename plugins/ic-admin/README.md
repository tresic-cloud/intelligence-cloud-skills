# Intelligence Cloud admin skill

> Provided as is, without support. It works only with an Intelligence Cloud partner
> administrator account, and it needs helper access: to request it, email support@tresic.cloud. Commands and files
> may change between versions.

A Claude Code plugin for a partner's sales engineers and support staff. Type `/ic-admin`, or just say what you need: set
up a customer from the standard config sheet, change locations, people, licenses and alerts, make a customer's
getting-started guide, and recommend and price a configuration for a prospect.

Runs in Claude Code only (terminal or the desktop app's Code tab), on your own computer.

## Install

You need Claude Code, [uv](https://docs.astral.sh/uv/getting-started/installation/) (one small free tool; it fetches
everything else) and, on Windows, [Git for Windows](https://git-scm.com/downloads/win). In Claude Code:

```
/plugin marketplace add tresic-cloud/intelligence-cloud-skills
/plugin install ic-admin@intelligence-cloud
/reload-plugins
```

Then type `/ic-admin`. The first time, a window tells you what keeping an API key on this computer means and asks you to
accept it. Then two private windows open, one after the other:

1. **Your API key.** The API Keys page opens in your browser. Sign in as yourself, create a key (Full access, 90 days),
   copy it and paste it into the window.
2. **Your helper access code**: email support@tresic.cloud for it. It unlocks the setup patterns, alert sets and pricing.

Both go into your computer's keychain. Neither goes in the chat, on a command line or in a file.

## Updates

Turn on automatic updates once: type `/plugin`, open **Marketplaces**, choose **intelligence-cloud**, then **Enable
auto-update**. Without it, the skill says when a new version is out and what it adds, and installs it when you say yes.

Alert sets, setup patterns, prices and the config sheet update by themselves at the start of a session. If the platform
changes so that an older version would write something wrong, that version stops making changes until you update; it can
still read and quote.

## Your key

- Everyone uses their own key, on each computer. The audit log then shows who changed what, and one key can be
  revoked without affecting anyone else.
- A key lasts at most 90 days. The skill reminds you from 14 days before; say "replace my key" and paste a new one.
- Lost computer, or a key pasted in the wrong place: revoke it at https://app.intelligence.cloud/api-keys.
- `ic disconnect` deletes your key from this computer; `ic disconnect --all` also deletes customer data keys and your
  helper access code. A key works until it ends or you revoke it.
- Sign-in codes (MFA) can't be changed with a key: do it in the Admin UI.
- The private window opens only right after you ask to connect or add a phone-system connection. It never asks for a
  password. If one appears at any other time, cancel it. To avoid windows, run `ic connect` in a terminal instead.
- The key can do whatever you can do. The keychain keeps it out of files and the chat, but other programs running as you
  on this computer, Claude Code included, could ask the keychain for it. Use a computer you trust, lock it, and
  revoke the key when you stop using the skill.
- `IC_API_KEY` in the environment is used before a stored key. It is meant for automation: any program you start can
  read it.

### For your IT team

- `ic` runs with exact library versions, checked by hash (`scripts/ic.py.lock`), downloaded from pypi.org. It ignores
  package settings and code in the folder it is started in.
- On Windows the key window is a small PowerShell form started with `-EncodedCommand`; the script is in
  `scripts/iclib/prompt.py`. Endpoint protection may ask about it. `IC_NO_DIALOG=1` turns windows off.
- Keys are kept in the macOS Keychain, Windows Credential Manager (this computer only) or, on Linux, the Secret Service
  or KWallet. They are sent only to `intelligence.cloud`.

## Layout

| Path | What it is |
|---|---|
| `skills/ic-admin/` | `SKILL.md`: instructions only |
| `bin/ic`, `scripts/` | The `ic` command-line tool. Every API call goes through it |
| `hooks/` | The confirmation guard for `ic apply --apply` and `ic revert --apply` |

## Commands

Claude runs these for you. They also work in a terminal.

```
ic start                           # connection, helper files, and whether an update is out
ic connect                         # connect, or replace your key
ic connect --company "<company>"   # that customer's call data, with the key of the user created for you there
ic status · ic disconnect          # who you are connected as · delete the key from this computer
ic update                          # install the newest version

ic helpers sync                    # fetch helper files (ic helpers token: enter your access code again)
ic companies                       # companies under your reseller
ic config get "<company>"          # live config -> ~/ic-admin/<company>/config.md + config.json

ic quote new "<name>"              # start a quote: ~/ic-admin/quotes/<name>/quote.json (no connection)
ic quote <quote.json>              # recommended configuration, estimate (MSRP + wholesale tiers for you,
                                   # MSRP only for the customer) and a pre-filled config sheet

ic guide "<company>"               # the customer's getting-started guide (HTML), from its live configuration

ic sheet read <sheet.xlsx>         # config sheet -> intake.json + a list of problems to fix
ic plan <intake.json>              # every change, before and after; nothing is written to the company
ic validate <plan.json>            # check a plan
ic apply <plan.json>               # dry run
ic apply <plan.json> --apply       # make the changes; takes a snapshot first
ic verify "<company>"              # live config against the plan
ic revert <snapshot.json>          # dry run of restoring a snapshot; add --apply to restore
```

## Changing a company without the sheet

For one explicit change to a company already on the current packaging, `ic change` is quicker than editing the
sheet. It writes an ordinary plan: nothing changes until you apply it, and verify and revert work as usual.

```
ic change "<company>" add-person --email E --license L --team T   # also --first-name, --last-name, --line
ic change "<company>" remove-person --email E
ic change "<company>" move-person --email E --from T --to T
ic change "<company>" license --email E --to L
ic change "<company>" line --email E --new N                      # --old N to replace a line; --old N alone removes it
ic change "<company>" add-team --name T
ic change "<company>" add-connection --team T --name N --domain D --api-url https://...
ic change "<company>" stop-connection --team T --name N           # --release-lines if lines are mapped
ic change "<company>" restart-connection --team T --name N
ic change "<company>" update-connection-key --team T --name N     # a new API key; --api-url, --domain if needed
```

Type flags in full and give team names in full. A company not on the current packaging is refused: use the sheet.
The primary contact and the last admin can't be removed. Connections are stopped, never deleted.

Example: `ic change "Acme" add-person ...`, read plan.md, `ic validate <plan.json>`, `ic apply <plan.json>` (dry run),
then `ic apply <plan.json> --apply` and `ic verify "Acme"`.

### Connection key

A new connection needs your customer's phone-system API key. Never paste it into Claude Code: Claude opens a private
window for it, or run this in a terminal:

```
ic connector key "<company>" --team <location> --name <connection>   # --forget deletes it
```

The key is kept in the OS keychain and usable for 30 minutes. `ic apply --apply` uses it once to create the
connection and deletes it. An unused key is deleted at the next `ic` command after it expires, or at once with
`--forget`. If you pasted a key into the chat by mistake, replace it at the phone system first. A mistyped key (the
connection then reports an error) or a rotated one: enter the new key the same way, then
`ic change "<company>" update-connection-key`.

## Getting-started guide

`ic guide` writes one print-ready guide for a customer's people from the company's live configuration: what the
products do, its teams and who is on them, how to sign in, what people who take calls and managers do each day, the
alerts at each team and who receives them, the company-wide reports (when someone receives them), the first 30 days,
an alert quick reference and who to ask for help. It reads configuration only, no call data, and changes nothing.

```
ic guide "<company>"                                  # ~/ic-admin/<company>/getting-started-guide.html
ic guide "<company>" --partner "<your name>" --color "#1F4E79" --contact "help@example.com"
ic guide "<company>" --sign-in https://calls.example.com   # when people sign in somewhere other than the default
```

Only the products the company has on are described, and each links to its page of the product documentation.
`ic guide` prints the people the guide names and those it leaves out (with why): check the list before you send it.
The guide lists the customer's own people. A partner's data login (a user the customer approved, visible in their user
list, that lets the partner review call data) isn't one of them: if it is listed, run the command again with
`--leave-out <address>` (repeatable).
It is for companies on the current packaging only; others are refused with the same check `ic change` uses. Open
the file in a browser and print it, or save it as PDF. Don't edit it: change the company and run `ic guide` again.

## Changes need a person

`ic apply` and `ic revert` are dry runs unless `--apply` is given. With `--apply`, Claude Code asks you to confirm
each run, even if you have allowed shell commands generally. In a session set to skip confirmations the command is
refused. The confirmation is there to prevent accidents: read the plan and the dry run before you confirm.

## Licence

See `LICENSE`. Use of the Intelligence Cloud API is governed by the API and SDK Terms at
https://docs.intelligence.cloud/terms/api and by your agreement with Tresic or with your provider.
