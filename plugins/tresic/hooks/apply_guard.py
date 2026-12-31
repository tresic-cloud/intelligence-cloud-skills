#!/usr/bin/env python3
"""Runs before every shell command. `ic apply --apply` and `ic revert --apply` change a live company, so a person
confirms each one: this asks for confirmation even where shell commands are allowed generally, and refuses when
the session is set to skip confirmations. Other commands pass through untouched.

It is a guard against accidents in ordinary use. It reads the command as written, so it does not see a command
that is assembled or hidden some other way; SKILL.md tells the assistant never to do that."""
import json
import os
import re
import shlex
import sys

WRITES = {"apply", "revert"}
ASK = "This changes a live Intelligence Cloud company. Check the plan and the dry run, then confirm."
REFUSE = ("ic apply --apply and ic revert --apply need a person to confirm each run. "
          "This session skips confirmations: switch to a mode that asks, then run it again.")


KEYS = ("This reads a key ic keeps in the computer's keychain. Keys are never read out: use ic status to see the connection, "
        "or ic connect to replace the key.")
_STORE = re.compile(r"ic-admin|\biclib\b", re.I)
_READ = re.compile(r"find-(generic|internet)-password|get_password|\bkeyring\s+get\b|secret-tool\s+(lookup|search)|CredRead|"
                   r"Get-StoredCredential|Get-Credential|auth\.key\b|vault\.get\b", re.I)


def reads_key(command: str) -> bool:
    """A command that would print a key ic keeps. A speed bump against accidents, not a barrier: a program running as
    this person can always ask the keychain."""
    return bool(re.search(r"\bdump-keychain\b", command)) or bool(_STORE.search(command) and _READ.search(command))


def _apply_flag(word: str) -> bool:
    """--apply, or any shortened form of it."""
    return len(word) >= 3 and "--apply".startswith(word)


def is_live_write(command: str) -> bool:
    if "--a" not in re.sub(r"[\"'\\]", "", command):
        return False
    for part in re.split(r"&&|\|\||[;\n|]", command):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        for i, w in enumerate(words):
            if os.path.basename(w) == "ic" or "iclib" in w:
                rest = words[i + 1:]
                if any(_apply_flag(x) for x in rest) and WRITES & set(rest):
                    return True
    # anything unusual that still looks like one: ask
    return bool(re.search(r"\bic(lib)?\b.*\b(apply|revert)\b.*--a", command, re.S))


def decide(event: dict):
    if event.get("tool_name") not in ("Bash", "PowerShell"):
        return None
    command = (event.get("tool_input") or {}).get("command") or ""
    if reads_key(command):
        return "deny", KEYS
    if not is_live_write(command):
        return None
    if event.get("permission_mode") == "bypassPermissions":
        return "deny", REFUSE
    return "ask", ASK


def main() -> int:
    try:
        event = json.load(sys.stdin)
        d = decide(event)
    except Exception:
        d = ("ask", "The confirmation guard could not read this command. Check it before you allow it.")
    if d:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": d[0],
                                                 "permissionDecisionReason": d[1]}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
