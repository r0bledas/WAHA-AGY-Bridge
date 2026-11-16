"""Multi-account management for the AGY WhatsApp bridge.

The Antigravity CLI keeps its live login in the Windows Credential Manager
(generic credential target "gemini:antigravity", a plain UTF-8 JSON blob),
not in the token file. This module wraps Windows/accounts.ps1 (the same
helper the portable launcher uses) so the bridge can list, save, and switch
accounts between turns.

Profiles live under AGY_DIR\\data\\accounts\\<name>\\ (credential.json + token),
with the active profile recorded in data\\accounts\\.active.
"""
import json
import os
import subprocess

# Configured by agy_bridge at import time; defaults mirror agy_bridge.
AGY_DIR = os.environ.get("AGY_DIR", r"C:\Users\T450\Downloads\AGY-Portable-v1.6.0-All-Platforms")
ACCOUNTS_PS1 = os.path.join(AGY_DIR, "Windows", "accounts.ps1")
ACCOUNTS_DIR = os.path.join(AGY_DIR, "data", "accounts")


def configure(agy_dir):
    global AGY_DIR, ACCOUNTS_PS1, ACCOUNTS_DIR
    AGY_DIR = agy_dir
    ACCOUNTS_PS1 = os.path.join(AGY_DIR, "Windows", "accounts.ps1")
    ACCOUNTS_DIR = os.path.join(AGY_DIR, "data", "accounts")


def available():
    return os.path.isfile(ACCOUNTS_PS1)


def _run(*args, timeout=90):
    cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-File", ACCOUNTS_PS1] + list(args)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=os.path.dirname(ACCOUNTS_PS1),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.returncode, (proc.stdout or "").strip()
    except Exception as exc:
        return 1, "accounts.ps1 error: %s" % exc


def _json(*args):
    rc, out = _run(*(list(args) + ["-Json"]))
    if rc != 0:
        return None, out or "accounts.ps1 failed"
    try:
        return json.loads(out.splitlines()[-1]), ""
    except Exception:
        return None, out


def list_profiles():
    """Returns (profiles list, error). Each profile:
    {name, email, active, current, has_credential, has_token}"""
    data, err = _json("list")
    if data is None:
        return [], err
    return (data.get("profiles") or []), err


def current_account():
    """Returns (dict {signed_in, email, profile}, error)."""
    return _json("current")


def activate(name):
    """Switch the live vault credential to a saved profile."""
    return _run("use", name)


def capture(name):
    """Snapshot the currently signed-in account into a profile."""
    return _run("save", name)


def refresh_active():
    """Re-snapshot the active profile from the vault (after token refresh)."""
    return _run("refresh")
