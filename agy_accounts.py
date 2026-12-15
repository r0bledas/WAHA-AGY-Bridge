"""Multi-account management & live 2-bucket quota inspection for the AGY WhatsApp bridge.

The Antigravity CLI keeps its live login in the Windows Credential Manager
(generic credential target "gemini:antigravity", a plain UTF-8 JSON blob),
not in the token file. This module wraps accounts.ps1 (the same helper the
portable launcher uses) so the bridge can list, save, switch, and query live
per-bucket (Gemini vs Claude) quota between turns.

Profiles live under AGY_DIR\\data\\accounts\\<name>\\ (credential.json + token),
with the active profile recorded in data\\accounts\\.active.

Credits:
- CloudCode fetchAvailableModels quota endpoint discovery: lbjlaq/Antigravity-Manager
- Independent model-family quota buckets & affinity patterns: Draculabo/AntigravityManager
"""
import datetime
import json
import os
import subprocess
import threading
import time
import urllib.request

_VAULT_LOCK = threading.Lock()

# Configured by agy_bridge at import time; defaults mirror agy_bridge.
AGY_DIR = os.environ.get("AGY_DIR", r"C:\Users\T450\Downloads\AGY-Portable-v1.6.0-All-Platforms")
def _resolve_accounts_ps1(agy_dir):
    p_v3 = os.path.join(agy_dir, "core", "win", "accounts.ps1")
    if os.path.isfile(p_v3):
        return p_v3
    return os.path.join(agy_dir, "Windows", "accounts.ps1")

ACCOUNTS_PS1 = _resolve_accounts_ps1(AGY_DIR)
ACCOUNTS_DIR = os.path.join(AGY_DIR, "data", "accounts")

QUOTA_ENDPOINTS = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:fetchAvailableModels",
)
_QUOTA_CACHE = {}
_QUOTA_TTL_SECS = 60


def configure(agy_dir):
    global AGY_DIR, ACCOUNTS_PS1, ACCOUNTS_DIR
    AGY_DIR = agy_dir
    ACCOUNTS_PS1 = _resolve_accounts_ps1(agy_dir)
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


def model_quota_bucket(model_name):
    """Latest AGY builds merge all Gemini models into one bucket and keep Claude separate."""
    m = (model_name or "").lower()
    if "claude" in m:
        return "claude"
    return "gemini"


def _fmt_reset_in(reset_iso):
    if not reset_iso:
        return "", ""
    try:
        ts = datetime.datetime.fromisoformat(reset_iso.replace("Z", "+00:00"))
        now = datetime.datetime.now(datetime.timezone.utc)
        secs = max(0, int((ts - now).total_seconds()))
        window = "semanal" if secs > 24 * 3600 else "5h"
        if secs < 60:
            return f"{secs}s", window
        mins = secs // 60
        if mins < 60:
            return f"{mins}m", window
        hrs = mins // 60
        rem_m = mins % 60
        if hrs >= 24:
            days = hrs // 24
            rem_h = hrs % 24
            return (f"{days}d {rem_h}h" if rem_h else f"{days}d"), window
        return (f"{hrs}h {rem_m}m" if rem_m else f"{hrs}h"), window
    except Exception:
        return "", ""


def _read_profile_access_token(profile_name):
    for fn in ("credential.json", "token"):
        p = os.path.join(ACCOUNTS_DIR, profile_name, fn)
        if os.path.isfile(p):
            try:
                data = json.load(open(p, "r", encoding="utf-8"))
                tok = (data.get("token") or {}).get("access_token") or data.get("access_token")
                if tok:
                    return tok
            except Exception:
                pass
    return ""


def get_profile_quota(profile_name, force=False, timeout=8):
    """Query live 2-bucket quota (gemini, claude) for a saved profile via CloudCode API."""
    now = time.time()
    cached = _QUOTA_CACHE.get(profile_name)
    if not force and cached and (now - cached[0]) < _QUOTA_TTL_SECS:
        return cached[1]

    tok = _read_profile_access_token(profile_name)
    if not tok:
        return {"gemini": None, "claude": None, "error": "no access_token"}

    last_err = ""
    resp_data = None
    for ep in QUOTA_ENDPOINTS:
        try:
            req = urllib.request.Request(
                ep,
                data=b"{}",
                headers={
                    "Authorization": "Bearer " + tok,
                    "Content-Type": "application/json",
                    "User-Agent": "antigravity/1.15.8",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as r:
                resp_data = json.loads(r.read().decode("utf-8"))
            break
        except Exception as exc:
            last_err = str(exc)

    if resp_data is None:
        err_msg = last_err or "quota fetch failed"
        if "401" in err_msg:
            err_msg = f"token expirado (usa `/account use {profile_name}` para refrescar)"
        return {"gemini": None, "claude": None, "models": [], "error": err_msg}

    models = resp_data.get("models") or {}
    buckets = {"gemini": None, "claude": None}
    model_entries = []
    for m_id, info in sorted(models.items()):
        qi = info.get("quotaInfo") or {}
        if "remainingFraction" not in qi:
            continue
        ml = m_id.lower()
        if "tab_" in ml:
            continue
        frac = float(qi.get("remainingFraction") or 0.0)
        reset_iso = qi.get("resetTime") or ""
        reset_in, window = _fmt_reset_in(reset_iso)
        entry = {
            "pct": round(frac * 100.0, 1),
            "reset_iso": reset_iso,
            "reset_in": reset_in,
            "window": window,
        }
        b = "claude" if "claude" in ml else ("gemini" if "gemini" in ml else None)
        if b and (buckets[b] is None or entry["pct"] < buckets[b]["pct"]):
            buckets[b] = entry

    res = {
        "gemini": buckets["gemini"],
        "claude": buckets["claude"],
        "error": "",
    }
    _QUOTA_CACHE[profile_name] = (now, res)
    return res


def format_quota_summary(q):
    if not q or q.get("error"):
        return f"quota unavailable ({(q or {}).get('error', 'unknown')})"
    parts = []
    for label, key in (("Gemini", "gemini"), ("Claude", "claude")):
        b = q.get(key)
        if b is not None:
            rst = f" ({b['reset_in']})" if b.get("reset_in") else ""
            parts.append(f"{label} {int(round(b['pct']))}%{rst}")
    return " | ".join(parts) if parts else "no quota data"


def _agy_exe_path():
    return os.path.join(AGY_DIR, "Windows", "bin", "agy.exe")


def _agy_env():
    env = os.environ.copy()
    home = os.path.join(AGY_DIR, "data", "home")
    if os.path.isdir(home):
        env["USERPROFILE"] = home
        env["HOME"] = home
    return env


def _parse_usage_json(data):
    groups = (((data or {}).get("command") or {}).get("data") or {}).get("groups") or []
    out = {"gemini": {}, "claude": {}, "error": ""}
    for g in groups:
        gname = (g.get("name") or "").lower()
        fam = "claude" if ("claude" in gname or "gpt" in gname or "3p" in gname) else ("gemini" if "gemini" in gname else None)
        if not fam:
            continue
        for b in g.get("buckets") or []:
            win = (b.get("window") or "").lower()
            if win not in ("weekly", "5h"):
                bid = (b.get("id") or "").lower()
                win = "weekly" if "weekly" in bid else ("5h" if "5h" in bid else "")
            if not win:
                continue
            frac = float(b.get("remaining_fraction") if b.get("remaining_fraction") is not None else 0.0)
            reset_iso = b.get("reset_time") or ""
            reset_in, _ = _fmt_reset_in(reset_iso)
            out[fam][win] = {
                "pct": round(frac * 100.0, 1),
                "reset_iso": reset_iso,
                "reset_in": reset_in,
            }
    return out


def _run_agy_usage(timeout=20):
    exe = _agy_exe_path()
    if not os.path.isfile(exe):
        return None, "agy.exe not found"
    try:
        proc = subprocess.run(
            [exe, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_agy_env(),
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        raw = (proc.stdout or "").strip()
        if proc.returncode != 0 or not raw:
            return None, (proc.stderr or raw or f"agy usage exit {proc.returncode}").strip()[:200]
        # Find the JSON object line
        for line in reversed(raw.splitlines()):
            line = line.strip()
            if line.startswith("{"):
                return _parse_usage_json(json.loads(line)), ""
        return None, "invalid usage JSON"
    except Exception as exc:
        return None, str(exc)


def get_profile_usage(profile_name, force=False, allow_swap=True):
    """Query live 5h + weekly quota for any saved profile via `agy.exe usage --json`."""
    cache_key = f"usage:{profile_name}"
    now = time.time()
    cached = _QUOTA_CACHE.get(cache_key)
    if not force and cached and (now - cached[0]) < _QUOTA_TTL_SECS:
        return cached[1]

    with _VAULT_LOCK:
        cur, _ = current_account()
        cur_prof = (cur or {}).get("profile") or ""
        needs_swap = bool(profile_name and cur_prof and profile_name.lower() != cur_prof.lower())
        if needs_swap and not allow_swap:
            return {"gemini": {}, "claude": {}, "error": "tarea en curso (no se puede consultar otro perfil ahora)"}

        swapped = False
        try:
            if needs_swap:
                rc, out = activate(profile_name)
                if rc != 0:
                    return {"gemini": {}, "claude": {}, "error": out or f"no se pudo activar {profile_name}"}
                swapped = True

            parsed, err = _run_agy_usage()
            if swapped:
                try:
                    refresh_active()
                except Exception:
                    pass
            if parsed is None:
                return {"gemini": {}, "claude": {}, "error": err or "usage fetch failed"}
            _QUOTA_CACHE[cache_key] = (now, parsed)
            return parsed
        finally:
            if swapped and cur_prof:
                activate(cur_prof)


def format_quota_full(q, indent="   "):
    """Format clean per-family (Gemini & Claude) 5h + weekly quota breakdown for WhatsApp."""
    if not q or q.get("error"):
        return f"{indent}⚠️ {(q or {}).get('error', 'quota unavailable')}"

    lines = []
    for label, key in (("Gemini", "gemini"), ("Claude & GPT", "claude")):
        fam = q.get(key)
        if not fam:
            continue
        if isinstance(fam, dict) and ("weekly" in fam or "5h" in fam):
            lines.append(f"{indent}*{label}:*")
            for w_label, w_key in (("Weekly", "weekly"), ("5h", "5h")):
                b = fam.get(w_key)
                if not b:
                    continue
                pct = b.get("pct", 0.0)
                pct_str = f"{int(round(pct))}%"
                dot = "🟢" if pct >= 50 else ("🟡" if pct >= 15 else "🔴")
                rst = b.get("reset_in") or ""
                rst_str = f" · ⏱️ {rst}" if rst else ""
                lines.append(f"{indent}  {dot} {w_label}: `{pct_str}`{rst_str}")
        else:
            # Fallback for legacy single-bucket dict
            pct = fam.get("pct", 0.0)
            pct_str = f"{int(round(pct))}%"
            dot = "🟢" if pct >= 50 else ("🟡" if pct >= 15 else "🔴")
            rst = fam.get("reset_in") or ""
            rst_str = f" · ⏱️ {rst}" if rst else ""
            lines.append(f"{indent}{dot} *{label}:* `{pct_str}`{rst_str}")
    return "\n".join(lines) if lines else f"{indent}no quota data"
