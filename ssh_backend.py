# -*- coding: utf-8 -*-
"""Stateful in-chat SSH & Terminal Harness for WAHA WhatsApp Bridge (T450).

Owner-only 3rd agent mode (`AGENT_CYCLE = ["agy", "hermes", "ssh"]`).
Supports:
  - t450 : Local PowerShell on Lenovo T450 (UTF-8 forced, persistent cwd)
  - t470 : Remote Windows 10 SSH (T470@100.77.73.92 via PowerShell EncodedCommand, persistent cwd)
  - mac  : Remote MacBook Air (WaHarness mac_rpc on 127.0.0.1:5056 with fallback to SSH 100.119.223.52, persistent cwd)
  - Custom `user@host[:port]` targets (auto-detects Windows vs POSIX shell)
"""

import base64
import json
import os
import queue
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOADS_DIR = os.path.join(BASE_DIR, "media", "downloads")

SSH_TIMEOUT_SECONDS = int(os.environ.get("SSH_COMMAND_TIMEOUT_SECONDS", "120"))
SSH_STREAM_INTERVAL = 4.0
SSH_MAX_INLINE_CHARS = 3600

ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][AB012]")
PWD_SENTINEL = "__WAHA_PWD_9f3a__"

BUILTIN_HOSTS = {
    "t450": {
        "id": "t450",
        "label": "Lenovo T450 (Local PowerShell)",
        "mode": "local_ps",
        "default_cwd": BASE_DIR,
    },
    "t470": {
        "id": "t470",
        "label": "Lenovo T470 (100.77.73.92 · Win10 SSH)",
        "mode": "ssh_ps",
        "ssh_target": os.environ.get("SSH_T470_TARGET", "T470@100.77.73.92").strip(),
        "host": os.environ.get("SSH_T470_HOST", "100.77.73.92").strip(),
        "port": int(os.environ.get("SSH_T470_PORT", "22")),
        "default_cwd": "",
    },
    "mac": {
        "id": "mac",
        "label": "MacBook Air (mac_rpc / 100.119.223.52)",
        "mode": "mac",
        "ssh_target": os.environ.get("SSH_MAC_TARGET", "100.119.223.52").strip(),
        "host": os.environ.get("SSH_MAC_HOST", "100.119.223.52").strip(),
        "port": int(os.environ.get("SSH_MAC_PORT", "22")),
        "default_cwd": "~",
    },
}

# TUI / full-screen / interactive REPL commands that hang headless pipes
INTERACTIVE_TUI_HINTS = {
    "vim": "Usa lectura/edición no interactiva, ej: cat archivo | Get-Content archivo",
    "vi": "Usa cat <archivo> o sed en lugar de vi interactivo.",
    "nvim": "Usa cat <archivo> o python -c para editar archivos sin TUI.",
    "nano": "Usa cat <archivo> o redirección en lugar de nano interactivo.",
    "less": "Usa cat <archivo> o Get-Content <archivo> -TotalCount 80.",
    "more": "Usa cat <archivo> o Select-Object -First 80.",
    "top": "En Linux/Mac usa: ps aux | head -n 20  |  En Windows: Get-Process | Sort-Object CPU -Descending | Select-Object -First 15",
    "htop": "Usa: ps aux | head -n 20  (o Get-Process en Windows).",
    "btop": "Usa: ps aux | head -n 20  (o Get-Process en Windows).",
    "pause": "pause espera teclado interactivo y colgaría la sesión.",
}

BARE_REPLS = {"python", "python3", "py", "node", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "bash", "zsh", "sh", "irb", "lua"}

_active_procs = {}       # session_key -> Popen
_stop_events = {}        # session_key -> threading.Event
_remote_os_cache = {}    # ssh_target -> "ssh_ps" | "ssh_posix"
_lock = threading.Lock()


def available():
    """Return (ok, reason) per bridge harness interface."""
    if os.name == "nt":
        ps = shutil.which("powershell.exe") or shutil.which("powershell")
        if not ps:
            return False, "powershell.exe not found"
    return True, "ok"


def _kill_tree(proc):
    if proc is None or proc.pid is None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=8,
            )
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def stop(chat_key, generation=None):
    with _lock:
        ev = _stop_events.get(chat_key)
        proc = _active_procs.get(chat_key)
    if ev:
        ev.set()
    if proc is not None and proc.poll() is None:
        _kill_tree(proc)


def tcp_reachable(host, port, timeout=3.0):
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def mac_rpc_reachable(timeout=0.6):
    return tcp_reachable("127.0.0.1", 5056, timeout=timeout)


def sanitize_mobile_command(raw_text):
    """Fix mobile keyboard quirks (auto-cap first letter, smart quotes, iOS em-dash)
    without corrupting path casing or PowerShell cmdlets.
    Prefix `raw ` runs the rest verbatim."""
    text = (raw_text or "").strip()
    if not text:
        return ""
    if text.lower().startswith("raw ") and len(text) > 4:
        return text[4:].lstrip()

    # 1. Replace typographic curly quotes with straight ASCII quotes
    for ch in ("\u201c", "\u201d", "\u201e", "\u00ab", "\u00bb"):
        text = text.replace(ch, '"')
    for ch in ("\u2018", "\u2019", "\u201a"):
        text = text.replace(ch, "'")

    # 2. Replace iOS/macOS auto-em-dash flags (` —all` -> ` --all`)
    text = re.sub(r"(?<=\s)[\u2014\u2013](?=[A-Za-z0-9])", "--", text)

    # 3. Auto-lowercase first token ONLY if single initial capital followed by lowercase
    #    (e.g. `Ls -la` -> `ls -la`, `Cd Documents` -> `cd Documents`, `Git status` -> `git status`),
    #    leaving `Get-Process`, `README`, `/usr/bin/Foo`, `D:` untouched.
    parts = text.split(" ", 1)
    first = parts[0]
    if len(first) >= 2 and re.match(r"^[A-Z][a-z0-9_]*$", first):
        first = first.lower()
        text = first + (" " + parts[1] if len(parts) > 1 else "")
    return text


def check_command_safety(cmd_text, host_id):
    """Return an error/hint string if the command is an interactive TUI trap or
    violates Rule 4 Self-Surgery on t450; otherwise return None."""
    stripped = (cmd_text or "").strip()
    if not stripped:
        return None

    # Extract first command token (ignoring leading env assignments on POSIX)
    tokens = stripped.split()
    first_tok = os.path.basename(tokens[0]).lower()
    if first_tok.endswith(".exe"):
        base_tok = first_tok[:-4]
    else:
        base_tok = first_tok

    # 1. Interactive TUI check
    if base_tok in INTERACTIVE_TUI_HINTS:
        # Allow e.g. `top -b -n 1` (batch mode)
        if base_tok == "top" and ("-b" in tokens or "-l" in tokens):
            pass
        else:
            return f"⚠️ '{tokens[0]}' es interactivo (TUI) y congelaría el chat.\n💡 {INTERACTIVE_TUI_HINTS[base_tok]}"

    # 2. Bare REPL with zero arguments (e.g. typing just `python` or `powershell`)
    if len(tokens) == 1 and first_tok in BARE_REPLS:
        return (
            f"⚠️ '{tokens[0]}' sin argumentos abre una consola interactiva infinita.\n"
            f"💡 Pasa un comando o archivo, ej: {tokens[0]} --version  o  python -c \"print(1+1)\""
        )

    # 3. Bare `ssh user@host` with no remote command -> tell user to use `/host`!
    if base_tok == "ssh":
        non_flag = [t for t in tokens[1:] if not t.startswith("-")]
        if len(non_flag) <= 1:
            target_example = non_flag[0] if non_flag else "t470"
            return (
                f"⚠️ 'ssh {target_example}' sin comando abre sesión interactiva.\n"
                f"💡 Usa /host {target_example} para cambiar este chat a ese equipo de forma persistente."
            )

    # 4. Self-Surgery Guard on t450 (Rule 4: never kill all python.exe / own bridge PID)
    if host_id == "t450":
        low = stripped.lower()
        my_pid = str(os.getpid())
        if re.search(r"taskkill\b[^;|&\n]*/im\s+python", low) or re.search(r"\bpkill\b[^;|&\n]*python", low):
            return (
                "🛑 Bloqueado por seguridad (Regla 4): matar python.exe globalmente apagaría este mismo bridge de WhatsApp.\n"
                "💡 Usa /restart para reiniciar el túnel de forma segura, o mata un PID específico distinto de " + my_pid + "."
            )
        if re.search(r"stop-process\b[^;|&\n]*-name\s+['\"]?python", low):
            return (
                "🛑 Bloqueado por seguridad (Regla 4): Stop-Process -Name python apagaría agy_bridge.py.\n"
                "💡 Usa /restart o indica -Id <PID> excluyendo " + my_pid + "."
            )
        if re.search(f"\\b(?:taskkill|stop-process)\\b[^;|&\\n]*\\b{my_pid}\\b", low):
            return f"🛑 Bloqueado: el PID {my_pid} es el proceso actual de agy_bridge.py. Usa /restart."

    return None


def clean_terminal_output(raw_text):
    """Strip ANSI escape sequences and collapse carriage-return progress bars."""
    if not raw_text:
        return ""
    text = ANSI_CSI_RE.sub("", raw_text)
    text = text.replace("\r\n", "\n")
    cleaned_lines = []
    for line in text.split("\n"):
        if "\r" in line:
            segments = [seg for seg in line.split("\r") if seg != ""]
            line = segments[-1] if segments else ""
        cleaned_lines.append(line.rstrip())
    return "\n".join(cleaned_lines).strip()


def resolve_host_spec(host_key):
    """Resolve a host key (`t450`, `t470`, `mac`, or custom `user@host[:port]`) to a spec dict."""
    key = (host_key or "t450").strip()
    low = key.lower()
    if low in BUILTIN_HOSTS:
        return dict(BUILTIN_HOSTS[low])

    # Custom user@host[:port] or host[:port]
    port = 22
    target = key
    host_only = key
    if "@" in key:
        user_part, host_part = key.split("@", 1)
    else:
        user_part, host_part = "", key

    if ":" in host_part and not host_part.startswith("["):
        hp, pp = host_part.rsplit(":", 1)
        if pp.isdigit():
            host_part = hp
            port = int(pp)
            target = f"{user_part}@{host_part}" if user_part else host_part
    host_only = host_part

    return {
        "id": key,
        "label": f"Custom SSH ({target}:{port})",
        "mode": "ssh_auto",
        "ssh_target": target,
        "host": host_only,
        "port": port,
        "default_cwd": "",
    }


def format_hosts_menu(active_host, cwd_map=None):
    cwd_map = cwd_map or {}
    spec = resolve_host_spec(active_host)
    cur_cwd = cwd_map.get(spec["id"]) or spec.get("default_cwd") or "~"
    lines = [
        "💻 Destinos SSH disponibles (modo terminal)",
        f"Activo: {spec['id']}  |  Directorio: {cur_cwd}",
        "",
    ]
    for hid, info in BUILTIN_HOSTS.items():
        marker = "👉 " if hid == spec["id"].lower() else "   "
        saved_cwd = cwd_map.get(hid) or info.get("default_cwd") or "~"
        lines.append(f"{marker}{hid} - {info['label']} [{saved_cwd}]")
    if spec["id"].lower() not in BUILTIN_HOSTS:
        lines.append(f"👉 {spec['id']} - {spec['label']} [{cur_cwd}]")
    lines += [
        "",
        "Cambiar destino: /host t450 | /host t470 | /host mac | /host usuario@ip",
        "(En modo SSH también funciona /model <destino>)",
        "Traer archivo a WhatsApp: /grab <ruta>",
        "Atajo desde AGY/Hermes: /ssh [destino] <comando>",
    ]
    return "\n".join(lines)


def _detect_remote_ssh_mode(ssh_target, port=22):
    cached = _remote_os_cache.get((ssh_target, port))
    if cached:
        return cached
    cmd = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
        "-p", str(port), ssh_target, "ver",
    ]
    try:
        res = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=8,
        )
        out = (res.stdout or "") + " " + (res.stderr or "")
        mode = "ssh_ps" if "Microsoft Windows" in out else "ssh_posix"
    except Exception:
        mode = "ssh_posix"
    _remote_os_cache[(ssh_target, port)] = mode
    return mode


def _build_powershell_encoded(user_cmd, cwd=None, attached_file=None):
    """Build a UTF-16LE Base64 PowerShell wrapper that forces UTF-8 output,
    restores persistent cwd, injects $env:FILE, runs user_cmd, and prints PWD sentinel."""
    lines = [
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
        "$OutputEncoding = [System.Text.Encoding]::UTF8",
    ]
    if cwd:
        safe_cwd = str(cwd).replace("'", "''")
        lines.append(f"if (Test-Path -LiteralPath '{safe_cwd}') {{ Set-Location -LiteralPath '{safe_cwd}' }}")
    if attached_file:
        safe_f = str(attached_file).replace("'", "''")
        lines.append(f"$env:FILE = '{safe_f}'")
        lines.append(f"$FILE = '{safe_f}'")

    lines.append("$global:LASTEXITCODE = 0")
    lines.append("try {")
    lines.append(user_cmd)
    lines.append("    if (-not $? -and ($null -eq $LASTEXITCODE -or $LASTEXITCODE -eq 0)) { $ __waha_ec = 1 } else { $__waha_ec = [int]$LASTEXITCODE }".replace("$ __waha_ec", "$__waha_ec"))
    lines.append("} catch {")
    lines.append("    Write-Error $_")
    lines.append("    $__waha_ec = 1")
    lines.append("}")
    lines.append(f'Write-Output ("`n{PWD_SENTINEL}:" + (Get-Location).Path + ":" + $__waha_ec)')
    script = "\n".join(lines)
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


def _build_posix_script(user_cmd, cwd=None, attached_file=None):
    lines = ["export TERM=dumb PAGER=cat GIT_PAGER=cat GIT_TERMINAL_PROMPT=0"]
    if cwd and cwd != "~":
        safe_cwd = str(cwd).replace("'", "'\"'\"'")
        lines.append(f"cd '{safe_cwd}' 2>/dev/null || cd ~")
    else:
        lines.append("cd ~ 2>/dev/null || true")
    if attached_file:
        safe_f = str(attached_file).replace("'", "'\"'\"'")
        lines.append(f"export FILE='{safe_f}'")
    lines.append(user_cmd)
    lines.append("__waha_ec=$?")
    lines.append(f'printf "\\n{PWD_SENTINEL}:%s:%d\\n" "$(pwd)" "$__waha_ec"')
    return "\n".join(lines)


def _extract_sentinel(raw_output, fallback_cwd):
    """Strip PWD_SENTINEL line and return (cleaned_text, new_cwd, exit_code)."""
    new_cwd = fallback_cwd
    exit_code = None
    kept = []
    for line in (raw_output or "").splitlines():
        if PWD_SENTINEL + ":" in line:
            idx = line.find(PWD_SENTINEL + ":")
            prefix = line[:idx].rstrip()
            if prefix:
                kept.append(prefix)
            tail = line[idx + len(PWD_SENTINEL) + 1:].strip()
            if ":" in tail:
                cwd_part, ec_part = tail.rsplit(":", 1)
                if cwd_part:
                    new_cwd = cwd_part.strip()
                try:
                    exit_code = int(ec_part.strip())
                except Exception:
                    exit_code = 0
            continue
        # Suppress PowerShell CLIXML progress noise on stderr
        if line.strip().startswith("#< CLIXML") or "<Objs Version=" in line:
            continue
        kept.append(line)
    return clean_terminal_output("\n".join(kept)), new_cwd, exit_code


def _run_subprocess_streamed(argv, chat_key, fallback_cwd, env=None, on_stream=None, timeout=SSH_TIMEOUT_SECONDS):
    stop_ev = threading.Event()
    with _lock:
        _stop_events[chat_key] = stop_ev

    run_env = (env or os.environ).copy()
    run_env["GIT_TERMINAL_PROMPT"] = "0"
    run_env["PAGER"] = "cat"
    run_env["GIT_PAGER"] = "cat"
    run_env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.Popen(
        argv,
        cwd=BASE_DIR,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=run_env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    with _lock:
        _active_procs[chat_key] = proc

    q = queue.Queue()

    def _reader():
        try:
            for line in iter(proc.stdout.readline, ""):
                q.put(line)
        except Exception:
            pass
        finally:
            q.put(None)

    threading.Thread(target=_reader, daemon=True).start()

    collected = []
    stream_buf = []
    last_stream_ts = time.time()
    start_ts = time.time()
    timed_out = False

    try:
        while True:
            if stop_ev.is_set():
                _kill_tree(proc)
                break
            if time.time() - start_ts > timeout:
                timed_out = True
                _kill_tree(proc)
                break
            try:
                item = q.get(timeout=0.25)
            except queue.Empty:
                if on_stream and stream_buf and (time.time() - last_stream_ts >= SSH_STREAM_INTERVAL):
                    chunk_raw, _, _ = _extract_sentinel("".join(stream_buf), fallback_cwd)
                    stream_buf.clear()
                    last_stream_ts = time.time()
                    if chunk_raw:
                        on_stream(chunk_raw)
                if proc.poll() is not None and q.empty():
                    break
                continue

            if item is None:
                break
            collected.append(item)
            if PWD_SENTINEL not in item:
                stream_buf.append(item)
            if on_stream and len("".join(stream_buf)) >= 1200 and (time.time() - last_stream_ts >= SSH_STREAM_INTERVAL):
                chunk_raw, _, _ = _extract_sentinel("".join(stream_buf), fallback_cwd)
                stream_buf.clear()
                last_stream_ts = time.time()
                if chunk_raw:
                    on_stream(chunk_raw)
    finally:
        try:
            proc.wait(timeout=2)
        except Exception:
            _kill_tree(proc)
        with _lock:
            if _active_procs.get(chat_key) is proc:
                _active_procs.pop(chat_key, None)
            if _stop_events.get(chat_key) is stop_ev:
                _stop_events.pop(chat_key, None)

    cleaned, new_cwd, sentinel_ec = _extract_sentinel("".join(collected), fallback_cwd)
    rc = sentinel_ec if sentinel_ec is not None else (proc.returncode if proc.returncode is not None else 1)
    return {
        "output": cleaned,
        "cwd": new_cwd,
        "exit_code": rc,
        "interrupted": stop_ev.is_set(),
        "timed_out": timed_out,
    }


def _stage_attachment_to_remote(local_path, spec):
    """Copy a WhatsApp attachment to /tmp or %TEMP% on remote host so $FILE works seamlessly."""
    if not local_path or not os.path.isfile(local_path):
        return None
    fname = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(local_path))
    mode = spec["mode"]
    if mode == "local_ps":
        return local_path
    if mode == "mac" and mac_rpc_reachable():
        remote_dst = f"/tmp/{fname}"
        try:
            with open(local_path, "rb") as f:
                raw_bytes = f.read()
            # Text files via write_file; binary via base64 bash
            b64 = base64.b64encode(raw_bytes).decode("ascii")
            payload = json.dumps({
                "action": "bash",
                "cmd": f"printf '%s' '{b64}' | base64 -d > '{remote_dst}' 2>/dev/null || printf '%s' '{b64}' | base64 -D > '{remote_dst}'",
                "cwd": "/tmp",
            }).encode("utf-8")
            req = urllib.request.Request("http://127.0.0.1:5056/rpc", data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=20) as resp:
                if json.loads(resp.read().decode("utf-8")).get("ok"):
                    return remote_dst
        except Exception:
            pass
    # SCP fallback for t470 / mac / custom ssh
    ssh_target = spec.get("ssh_target")
    port = spec.get("port", 22)
    if ssh_target:
        remote_dst = f"C:/Users/Public/{fname}" if mode == "ssh_ps" else f"/tmp/{fname}"
        scp_cmd = [
            "scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
            "-P", str(port), local_path, f"{ssh_target}:{remote_dst}",
        ]
        try:
            r = subprocess.run(scp_cmd, capture_output=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode == 0:
                return remote_dst.replace("/", "\\") if mode == "ssh_ps" else remote_dst
        except Exception:
            pass
    return None


def grab_file(path_arg, host_key, current_cwd=None):
    """Fetch a file from t450, t470, mac, or custom SSH host to local disk so bridge can send_file it.
    Returns (local_path, error_msg)."""
    raw = (path_arg or "").strip().strip('"').strip("'")
    if not raw:
        return None, "Uso: /grab <ruta_del_archivo>"

    os.makedirs(DOWNLOADS_DIR, exist_ok=True)
    spec = resolve_host_spec(host_key)
    mode = spec["mode"]
    if mode == "ssh_auto":
        mode = _detect_remote_ssh_mode(spec["ssh_target"], spec.get("port", 22))

    if mode == "local_ps":
        candidate = raw if os.path.isabs(raw) else os.path.abspath(os.path.join(current_cwd or BASE_DIR, raw))
        if not os.path.isfile(candidate):
            return None, f"No se encontró el archivo en t450: {candidate}"
        return candidate, None

    if mode == "mac" and mac_rpc_reachable():
        remote_p = raw
        if not raw.startswith("/") and not raw.startswith("~") and current_cwd and current_cwd != "~":
            remote_p = current_cwd.rstrip("/") + "/" + raw
        b64_cmd = f"base64 < {json.dumps(remote_p)}"
        payload = json.dumps({"action": "bash", "cmd": b64_cmd, "cwd": current_cwd or ""}).encode("utf-8")
        try:
            req = urllib.request.Request("http://127.0.0.1:5056/rpc", data=payload, headers={"Content-Type": "application/json"}, method="POST")
            with urllib.request.urlopen(req, timeout=30) as resp:
                res = json.loads(resp.read().decode("utf-8"))
            rbody = res.get("result") or {}
            if res.get("ok") and rbody.get("code", 1) == 0 and rbody.get("out"):
                data = base64.b64decode("".join(rbody["out"].split()))
                dst = os.path.join(DOWNLOADS_DIR, os.path.basename(remote_p))
                with open(dst, "wb") as f:
                    f.write(data)
                return dst, None
        except Exception:
            pass

    # Remote SCP pull
    host = spec.get("host")
    port = spec.get("port", 22)
    if host and not tcp_reachable(host, port, timeout=3.0):
        return None, f"{spec['id']} ({host}:{port}) no responde (¿equipo apagado o sin Tailscale?)."

    remote_p = raw
    if mode == "ssh_ps":
        if not re.match(r"^[A-Za-z]:[\\/]", raw) and current_cwd:
            remote_p = current_cwd.rstrip("\\/") + "\\" + raw
        scp_remote = remote_p.replace("\\", "/")
    else:
        if not raw.startswith("/") and not raw.startswith("~") and current_cwd and current_cwd != "~":
            remote_p = current_cwd.rstrip("/") + "/" + raw
        scp_remote = remote_p

    dst = os.path.join(DOWNLOADS_DIR, f"{spec['id']}_{os.path.basename(scp_remote.rstrip('/'))}")
    scp_cmd = [
        "scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=6",
        "-P", str(port), f"{spec['ssh_target']}:{scp_remote}", dst,
    ]
    try:
        r = subprocess.run(
            scp_cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=60,
        )
        if r.returncode == 0 and os.path.isfile(dst):
            return dst, None
        return None, (r.stderr or r.stdout or "scp falló").strip()
    except Exception as e:
        return None, str(e)


def run(
    prompt,
    chat_key,
    generation=1,
    host="t450",
    cwd=None,
    is_owner=False,
    media_paths=None,
    on_event=None,
    on_log=None,
):
    """Execute one stateful SSH/terminal command.

    Returns dict compatible with bridge harness contract:
      {
        "code": "ok" | "forbidden" | "blocked" | "unreachable" | "timeout" | "interrupted" | "error",
        "text": formatted_whatsapp_reply,
        "raw_output": str,
        "exit_code": int,
        "host": str,
        "cwd": str,
        "log_file": optional path if output exceeded inline limit,
        "error": optional error string,
      }
    """
    if not is_owner:
        return {
            "code": "forbidden",
            "text": None,
            "error": "El modo SSH está restringido exclusivamente al propietario del host.",
            "host": host,
            "cwd": cwd,
        }

    spec = resolve_host_spec(host)
    host_id = spec["id"]
    cur_cwd = cwd or spec.get("default_cwd") or ""

    # Stage media attachment if sent in SSH mode
    staged_file = None
    if media_paths:
        staged_file = _stage_attachment_to_remote(media_paths[0], spec)

    cmd_text = sanitize_mobile_command(prompt)
    if not cmd_text and staged_file:
        msg = f"💻 [{host_id}] Archivo recibido y listo:\n{staged_file}\nÚsalo en tu siguiente comando como $FILE (PowerShell/bash)."
        return {
            "code": "ok",
            "text": msg,
            "raw_output": msg,
            "exit_code": 0,
            "host": host_id,
            "cwd": cur_cwd,
            "log_file": None,
            "error": None,
        }

    safety_err = check_command_safety(cmd_text, host_id.lower())
    if safety_err:
        return {
            "code": "blocked",
            "text": f"💻 [{host_id}]\n{safety_err}",
            "raw_output": safety_err,
            "exit_code": 126,
            "host": host_id,
            "cwd": cur_cwd,
            "log_file": None,
            "error": safety_err,
        }

    mode = spec["mode"]
    t0 = time.time()

    def _emit_stream(chunk_text):
        if on_event and chunk_text:
            try:
                on_event({"type": "stream", "text": f"💻 [{host_id} · en curso]:\n{chunk_text[:1500]}"})
            except Exception:
                pass

    # 1. Mac via local WaHarness mac_rpc (if tunnel open on 127.0.0.1:5056)
    if mode == "mac" and mac_rpc_reachable():
        posix_script = _build_posix_script(cmd_text, cwd=cur_cwd, attached_file=staged_file)
        payload = json.dumps({"action": "bash", "cmd": posix_script, "cwd": ""}).encode("utf-8")
        try:
            req = urllib.request.Request(
                "http://127.0.0.1:5056/rpc",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=SSH_TIMEOUT_SECONDS) as resp:
                rpc_res = json.loads(resp.read().decode("utf-8", errors="replace"))
            if rpc_res.get("ok"):
                rbody = rpc_res.get("result") or {}
                combined = (rbody.get("out") or "") + ("\n" + rbody["err"] if rbody.get("err") else "")
                cleaned, new_cwd, sentinel_ec = _extract_sentinel(combined, cur_cwd or "~")
                ec = sentinel_ec if sentinel_ec is not None else int(rbody.get("code", 0))
                return _finalize_ssh_result(host_id, new_cwd, cleaned, ec, time.time() - t0)
        except Exception as rpc_err:
            if on_log:
                on_log(f"mac_rpc fallback to ssh: {rpc_err}")
        # Fall through to direct SSH to 100.119.223.52 if mac_rpc failed
        mode = "ssh_posix"

    # 2. Local PowerShell on T450
    if mode == "local_ps":
        ps_exe = shutil.which("powershell.exe") or "powershell.exe"
        enc = _build_powershell_encoded(cmd_text, cwd=cur_cwd or BASE_DIR, attached_file=staged_file)
        argv = [ps_exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc]
        res = _run_subprocess_streamed(argv, chat_key, cur_cwd or BASE_DIR, on_stream=_emit_stream)
    else:
        # Remote SSH (t470, mac fallback, or custom user@host)
        remote_host = spec.get("host")
        remote_port = spec.get("port", 22)
        if remote_host and not tcp_reachable(remote_host, remote_port, timeout=3.0):
            msg = (
                f"💻 [{host_id}] ⚠️ Sin conexión a {remote_host}:{remote_port} (timeout 3s).\n"
                f"¿Está el equipo dormido/apagado o sin Tailscale? Usa /host t450 para volver a local."
            )
            return {
                "code": "unreachable",
                "text": msg,
                "raw_output": msg,
                "exit_code": 255,
                "host": host_id,
                "cwd": cur_cwd,
                "log_file": None,
                "error": "host unreachable",
            }

        if mode in ("ssh_auto", "mac"):
            mode = "ssh_posix" if mode == "mac" else _detect_remote_ssh_mode(spec["ssh_target"], remote_port)

        ssh_base = [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=5",
            "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=2",
            "-p", str(remote_port),
            spec["ssh_target"],
        ]
        if mode == "ssh_ps":
            enc = _build_powershell_encoded(cmd_text, cwd=cur_cwd, attached_file=staged_file)
            remote_cmd = f"powershell.exe -NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {enc}"
        else:
            posix_script = _build_posix_script(cmd_text, cwd=cur_cwd or "~", attached_file=staged_file)
            escaped = "'" + posix_script.replace("'", "'\"'\"'") + "'"
            remote_cmd = f"sh -c {escaped}"

        res = _run_subprocess_streamed(ssh_base + [remote_cmd], chat_key, cur_cwd or "~", on_stream=_emit_stream)

    elapsed = time.time() - t0
    if res["interrupted"]:
        return {
            "code": "interrupted",
            "text": f"💻 [{host_id}] 🛑 Comando detenido.",
            "raw_output": res["output"],
            "exit_code": 130,
            "host": host_id,
            "cwd": res["cwd"],
            "log_file": None,
            "error": "interrupted",
        }
    if res["timed_out"]:
        tail = res["output"][-1200:] if res["output"] else "(sin salida)"
        return {
            "code": "timeout",
            "text": f"💻 [{host_id}] ⚠️ Timeout tras {SSH_TIMEOUT_SECONDS}s.\nÚltima salida:\n{tail}",
            "raw_output": res["output"],
            "exit_code": 124,
            "host": host_id,
            "cwd": res["cwd"],
            "log_file": None,
            "error": "timeout",
        }

    return _finalize_ssh_result(host_id, res["cwd"], res["output"], res["exit_code"], elapsed)


def _finalize_ssh_result(host_id, new_cwd, output, exit_code, elapsed):
    cwd_disp = new_cwd or "~"
    ec_tag = f" [exit {exit_code}]" if exit_code not in (0, None) else ""
    header = f"💻 [{host_id} {cwd_disp}]{ec_tag} ({elapsed:.2f}s)"

    if not output:
        body = "(OK - sin salida)" if exit_code in (0, None) else "(sin salida)"
        return {
            "code": "ok",
            "text": f"{header}\n{body}",
            "raw_output": "",
            "exit_code": exit_code or 0,
            "host": host_id,
            "cwd": new_cwd,
            "log_file": None,
            "error": None,
        }

    log_file = None
    if len(output) > SSH_MAX_INLINE_CHARS:
        os.makedirs(DOWNLOADS_DIR, exist_ok=True)
        safe_h = re.sub(r"[^A-Za-z0-9_.-]+", "_", host_id)
        log_file = os.path.join(DOWNLOADS_DIR, f"ssh_{safe_h}_{int(time.time())}.txt")
        try:
            with open(log_file, "w", encoding="utf-8") as f:
                f.write(output)
        except Exception:
            log_file = None

        head = output[:1500].rstrip()
        tail = output[-1500:].lstrip()
        preview = (
            f"{head}\n\n"
            f"... [{len(output) - 3000} caracteres omitidos en chat; adjuntando log completo] ...\n\n"
            f"{tail}"
        )
        text_msg = f"{header}\n{preview}"
    else:
        text_msg = f"{header}\n{output}"

    return {
        "code": "ok",
        "text": text_msg,
        "raw_output": output,
        "exit_code": exit_code or 0,
        "host": host_id,
        "cwd": new_cwd,
        "log_file": log_file,
        "error": None,
    }
