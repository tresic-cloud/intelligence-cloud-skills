"""Asking the person at the keyboard for something, without it passing through the chat.

ask() uses the terminal when there is one. Inside Claude Code there isn't, so it opens a small window of the operating
system's own (macOS, Windows, or Linux with zenity) with a masked field. What is typed goes straight to ic over a
private pipe: it is never an argument, never in the environment, never in a file and never printed.

Set IC_NO_DIALOG=1 to allow the terminal only.
"""
import base64, getpass, os, shutil, subprocess, sys, warnings

TIMEOUT = 540  # seconds a window waits; below the 10 minutes Claude Code allows one command


class PromptError(Exception):
    """Cancelled, timed out, or nowhere to ask."""


CANCELLED = "Cancelled. Nothing was changed."
TIMED_OUT = "The window closed after 9 minutes with no answer. Nothing was changed; run the command again when ready."

_MAC = """on run argv
  set hide to (item 3 of argv) is "1"
  activate
  set r to display dialog (item 2 of argv) with title (item 1 of argv) default answer "" hidden answer hide ¬
    buttons {"Cancel", "OK"} default button "OK" cancel button "Cancel" giving up after (item 4 of argv as integer)
  if gave up of r then error "timeout" number 5000
  return text returned of r
end run"""

_WIN = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$f = New-Object Windows.Forms.Form
$f.Text = $env:IC_PROMPT_TITLE; $f.ClientSize = '480,340'; $f.StartPosition = 'CenterScreen'; $f.TopMost = $true
$f.FormBorderStyle = 'FixedDialog'; $f.MaximizeBox = $false; $f.MinimizeBox = $false
$l = New-Object Windows.Forms.Label; $l.Text = $env:IC_PROMPT_TEXT; $l.SetBounds(12, 12, 456, 245)
$t = New-Object Windows.Forms.TextBox; $t.SetBounds(12, 262, 456, 24)
if ($env:IC_PROMPT_HIDE -eq '1') { $t.UseSystemPasswordChar = $true }
$o = New-Object Windows.Forms.Button; $o.Text = 'OK'; $o.DialogResult = 'OK'; $o.SetBounds(292, 300, 84, 28)
$c = New-Object Windows.Forms.Button; $c.Text = 'Cancel'; $c.DialogResult = 'Cancel'; $c.SetBounds(384, 300, 84, 28)
$f.Controls.AddRange(@($l, $t, $o, $c)); $f.AcceptButton = $o; $f.CancelButton = $c
$f.Add_Shown({ $f.Activate(); $t.Focus() })
if ($f.ShowDialog() -ne 'OK') { exit 10 }
[Console]::Out.Write($t.Text)
"""


def _has_terminal():
    """A real terminal on stdin. A pipe is not one: a piped secret is refused, not read."""
    return sys.stdin is not None and sys.stdin.isatty()


def _command(title, text, secret):
    """(argv, extra environment) of this system's window, or None. Only the wording goes in, never an answer."""
    if os.environ.get("IC_NO_DIALOG"):
        return None
    if sys.platform == "darwin":
        return ["/usr/bin/osascript", "-e", _MAC, title, text, "1" if secret else "0", str(TIMEOUT)], {}
    if os.name == "nt":
        code = base64.b64encode(_WIN.encode("utf-16-le")).decode()
        return (["powershell.exe", "-NoProfile", "-STA", "-EncodedCommand", code],
                {"IC_PROMPT_TITLE": title, "IC_PROMPT_TEXT": text, "IC_PROMPT_HIDE": "1" if secret else "0"})
    if (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) and shutil.which("zenity"):
        return ["zenity", "--entry", "--title", title, "--text", text, *(["--hide-text"] if secret else [])], {}
    return None


def _window(title, text, secret, retry):
    cmd = _command(title, text, secret)
    nowhere = PromptError("ic can't open a window here to ask for this. Open a terminal window and run:  " + retry)
    if cmd is None:
        raise nowhere
    try:
        r = subprocess.run(cmd[0], env={**os.environ, **cmd[1]}, stdin=subprocess.DEVNULL, capture_output=True,
                           timeout=TIMEOUT + 15)
    except subprocess.TimeoutExpired:
        raise PromptError(TIMED_OUT) from None
    except OSError:
        raise nowhere from None
    if r.returncode == 0:
        return r.stdout.decode("utf-8", "replace").rstrip("\r\n")
    err = r.stderr.decode("utf-8", "replace")
    if "(5000)" in err:
        raise PromptError(TIMED_OUT)
    if "(-128)" in err or r.returncode == 10 or (cmd[0][0] == "zenity" and r.returncode == 1):
        raise PromptError(CANCELLED)
    raise nowhere


def ask(title, text, short, retry, secret=True):
    """The answer, stripped. title and text are for a window; short is the one-line terminal prompt; retry is the
    command to run in a terminal when no window can be opened."""
    if not _has_terminal():
        return _window(title, text, secret, retry).strip()
    try:
        if not secret:
            return input(short).strip()
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)  # never fall back to an echoing prompt
            return getpass.getpass(short).strip()
    except (getpass.GetPassWarning, OSError, EOFError):
        raise PromptError("This terminal can't hide what is typed. Open another terminal window and run:  " + retry) from None


def clear_clipboard(value):
    """Empties the clipboard if it still holds value (a key just pasted). Best effort."""
    try:
        if sys.platform == "darwin":
            if subprocess.run(["/usr/bin/pbpaste"], capture_output=True, timeout=5).stdout.decode().strip() == value:
                subprocess.run(["/usr/bin/pbcopy"], input=b"", timeout=5)
        elif os.name == "nt":
            ps = ["powershell.exe", "-NoProfile", "-STA", "-Command"]
            if subprocess.run(ps + ["Get-Clipboard"], capture_output=True, timeout=15).stdout.decode().strip() == value:
                subprocess.run(ps + ["Add-Type -A System.Windows.Forms; [Windows.Forms.Clipboard]::Clear()"], timeout=15)
    except Exception:  # noqa: BLE001
        pass
