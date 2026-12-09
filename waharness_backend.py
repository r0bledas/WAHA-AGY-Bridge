# -*- coding: utf-8 -*-
"""Isolated T450 Backend Engine for WaHarness (Mac OpenCode-style CLI over WhatsApp).

Maintains completely separate conversation state (C:\\waha\\waharness_sessions.json)
so Mac CLI prompts and tool executions never collide with the normal WhatsApp
'self' session in agy_bridge.py.
"""
import hashlib
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import hermes_backend
except Exception:
    hermes_backend = None

try:
    import ssh_backend
except Exception:
    ssh_backend = None

try:
    import warm_worker
except Exception:
    warm_worker = None

try:
    import web_backend
except Exception:
    web_backend = None

try:
    import send_file as send_file_tool
except Exception:
    send_file_tool = None

import base64
import gzip

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WAH_WORKDIR = os.path.join(BASE_DIR, "waharness_workspace")
WAH_GEMINI_MD = os.path.join(WAH_WORKDIR, "GEMINI.md")
SESSIONS_PATH = os.path.join(BASE_DIR, "waharness_sessions.json")
RPC_PORT = int(os.environ.get("WAHARNESS_RPC_PORT", "5056"))

AGY_DIR = os.environ.get(
    "AGY_DIR", r"C:\Users\T450\Downloads\AGY-Portable-v1.6.0-All-Platforms"
)
PORTABLE_HOME = os.path.join(AGY_DIR, "data", "home")
PORTABLE_DATA = os.path.join(AGY_DIR, "data")
AGY_EXE = os.path.join(AGY_DIR, "Windows", "bin", "agy.exe")
AGY_DANGER_CMD = os.path.join(AGY_DIR, "Windows", "agy-danger.cmd")

_lock = threading.RLock()
_pending_tools = {}  # req_id -> {"event": Event, "result": dict}
_completed_results = {}  # req_id -> done_payload dict (never stores huge html_gz!)
_inflight_reqs = set()   # req_ids currently executing on T450
_aborted_reqs = set()    # req_ids cancelled by Mac (window close / Stop / Cmd+W)
_poll_resend_ts = {}     # req_id -> last resend timestamp (throttle duplicate polls)
_chunk_buffers = {}      # chunk_id -> {"prefix": str, "total": int, "parts": dict, "ts": float}
_active_context = {
    "target_chat": "5218135537757@c.us",
    "send_fn": None,
    "prefix": "!WAH_",
    "cwd": "",
}
_rpc_server_started = False
_wah_warm_pool = None


def _get_wah_warm_pool():
    global _wah_warm_pool
    if _wah_warm_pool is not None:
        return _wah_warm_pool
    if warm_worker is not None and os.path.exists(AGY_EXE):
        os.makedirs(WAH_WORKDIR, exist_ok=True)
        _wah_warm_pool = warm_worker.WarmWorkerPool(
            agy_exe=AGY_EXE,
            base_dir=WAH_WORKDIR,
            env_fn=get_agy_env,
            max_workers=1,
            idle_ttl_seconds=900,
        )
    return _wah_warm_pool


def _wah_gemini_mtime():
    try:
        return os.path.getmtime(WAH_GEMINI_MD) if os.path.exists(WAH_GEMINI_MD) else 0.0
    except Exception:
        return 0.0


def get_agy_env():
    env = os.environ.copy()
    env["USERPROFILE"] = PORTABLE_HOME
    env["HOME"] = PORTABLE_HOME
    env["HOMEDRIVE"] = PORTABLE_DATA[:2]
    env["HOMEPATH"] = PORTABLE_DATA[2:] + r"\home"
    env["APPDATA"] = os.path.join(PORTABLE_DATA, "AppData", "Roaming")
    env["LOCALAPPDATA"] = os.path.join(PORTABLE_DATA, "AppData", "Local")
    bin_dir = os.path.dirname(AGY_EXE)
    env["PATH"] = f"{bin_dir};{env.get('PATH', '')}"
    return env


def _load_sessions():
    if not os.path.exists(SESSIONS_PATH):
        return {"workspaces": {}}
    try:
        with open(SESSIONS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict) and "workspaces" in data:
                return data
    except Exception:
        pass
    return {"workspaces": {}}


def _save_sessions(data):
    try:
        with open(SESSIONS_PATH, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        print(f"[WaHarness] Error saving sessions: {e}", flush=True)


def _workspace_key(cwd):
    norm = (cwd or "/Users/raudel").strip().rstrip("/") or "default"
    h = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:10]
    base = os.path.basename(norm) or "mac"
    clean_base = "".join(c if c.isalnum() else "-" for c in base).strip("-")[:20] or "mac"
    return f"wah-{clean_base}-{h}"


def _send_packet(target_chat, send_fn, prefix, kind, payload_Obj, max_chunk_chars=10000):
    if not send_fn or not target_chat:
        return
    if isinstance(payload_Obj, str):
        serialized = payload_Obj
    else:
        serialized = json.dumps(payload_Obj, ensure_ascii=False)

    full_prefix = f"{prefix}{kind}:"
    if prefix == "!WAH_" and len(serialized) > max_chunk_chars:
        chunk_id = uuid.uuid4().hex[:8]
        total = (len(serialized) + max_chunk_chars - 1) // max_chunk_chars
        for idx in range(total):
            part = serialized[idx * max_chunk_chars:(idx + 1) * max_chunk_chars]
            chunk_pkt = "!WAH_CHUNK:" + json.dumps(
                {"id": chunk_id, "prefix": full_prefix, "idx": idx, "total": total, "data": part},
                ensure_ascii=False,
            )
            try:
                send_fn(target_chat, chunk_pkt)
                if idx + 1 < total:
                    time.sleep(0.15)
            except Exception as e:
                print(f"[WaHarness] Error sending chunk {idx + 1}/{total} for {full_prefix}: {e}", flush=True)
        return

    raw = f"{full_prefix}{serialized}"
    try:
        send_fn(target_chat, raw)
    except Exception as e:
        print(f"[WaHarness] Error sending packet {prefix}{kind}: {e}", flush=True)


class _RPCHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        with _lock:
            inflight = len(_inflight_reqs)
        self._reply(200, {
            "status": "running",
            "service": "WaHarness-RPC",
            "port": RPC_PORT,
            "inflight": inflight,
        })

    def do_POST(self):
        if self.path != "/rpc":
            self.send_response(404)
            self.end_headers()
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8", errors="replace")
            req_data = json.loads(body)
        except Exception as e:
            self._reply(400, {"ok": False, "error": f"Invalid JSON: {e}"})
            return

        req_id = uuid.uuid4().hex[:8]
        ev = threading.Event()
        with _lock:
            _pending_tools[req_id] = {"event": ev, "result": None}
            target_chat = _active_context.get("target_chat") or "5218135537757@c.us"
            send_fn = _active_context.get("send_fn")
            prefix = _active_context.get("prefix") or "!WAH_"
            default_cwd = _active_context.get("cwd") or ""

        if not send_fn:
            with _lock:
                _pending_tools.pop(req_id, None)
            self._reply(503, {"ok": False, "error": "WaHarness WhatsApp sender not initialized"})
            return

        tool_pkt = {
            "id": req_id,
            "action": req_data.get("action", "bash"),
            "cmd": req_data.get("cmd", ""),
            "path": req_data.get("path", ""),
            "content": req_data.get("content", ""),
            "target": req_data.get("target", ""),
            "replacement": req_data.get("replacement", ""),
            "cwd": req_data.get("cwd") or default_cwd,
        }
        print(f"[WaHarness] Requesting Mac tool {tool_pkt['action']} (id={req_id})...", flush=True)
        _send_packet(target_chat, send_fn, prefix, "TOOL_REQ", tool_pkt)

        # Wait up to 120s for the Mac client to execute the tool and reply with !WAH_TOOL_RES:
        completed = ev.wait(timeout=120.0)
        with _lock:
            entry = _pending_tools.pop(req_id, None)

        if not completed or not entry:
            self._reply(504, {"ok": False, "error": "Timed out waiting for Mac tool execution (120s)"})
            return

        self._reply(200, {"ok": True, "result": entry.get("result")})

    def _reply(self, code, data):
        raw = json.dumps(data).encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except Exception:
            pass

    def log_message(self, format, *args):
        pass


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def ensure_rpc_server():
    global _rpc_server_started
    with _lock:
        if _rpc_server_started:
            return
        _rpc_server_started = True

    def _serve():
        try:
            srv = _ReusableThreadingHTTPServer(("127.0.0.1", RPC_PORT), _RPCHandler)
            print(f"[WaHarness] Local Mac RPC server listening on 127.0.0.1:{RPC_PORT}", flush=True)
            srv.serve_forever()
        except Exception as e:
            print(f"[WaHarness] Failed to start RPC server on {RPC_PORT}: {e}", flush=True)

    t = threading.Thread(target=_serve, daemon=True)
    t.start()


def _build_remote_mac_prompt(user_prompt, cwd, files_preview=None, mode="build", attachments=None, is_followup=False):
    attach_note = ""
    if attachments and isinstance(attachments, dict):
        parts = ["\nAttached Mac File Contents (@mentions):"]
        for fpath, fcontent in attachments.items():
            parts.append(f"--- {fpath} ---\n{fcontent}\n--- end {fpath} ---")
        attach_note = "\n".join(parts) + "\n"
    if is_followup:
        mode_tag = "PLAN (READ-ONLY)" if str(mode).lower() == "plan" else "BUILD"
        return f"[WAHARNESS MAC · cwd: {cwd} · mode: {mode_tag}]{attach_note}\n{user_prompt}"
    files_note = ""
    if files_preview:
        files_note = f"\nTop-level files in {cwd}: {', '.join(files_preview[:40])}\n"
    mode_note = ""
    if str(mode).lower() == "plan":
        mode_note = (
            "\n[ACTIVE MODE: PLAN (READ-ONLY)]\n"
            "The user is currently in OpenCode PLAN mode. You may inspect files (--read, --list) and run read-only shell commands, "
            "but DO NOT modify, write, or delete any files until the user switches back to BUILD mode.\n"
        )
    return (
        "[WAHARNESS MAC TERMINAL SESSION]\n"
        f"You are WaHarness, an OpenCode-style interactive CLI coding agent running on the user's MacBook at working directory: {cwd}\n"
        f"{files_note}{mode_note}"
        "IMPORTANT TOOL EXECUTION INSTRUCTIONS FOR MAC:\n"
        "Your brain runs on the T450 host, while the user's files and terminal are on their remote MacBook.\n"
        "Whenever you need to inspect files, list directories, edit code, or run shell commands on the user's MacBook, "
        "execute the local RPC bridge command using your shell/command tool:\n"
        f'  - Run shell command on Mac: "C:\\Program Files\\Python311\\python.exe" C:\\waha\\mac_rpc.py --bash "<command>" --cwd "{cwd}"\n'
        f'  - Read file on Mac:         "C:\\Program Files\\Python311\\python.exe" C:\\waha\\mac_rpc.py --read "<path>" --cwd "{cwd}"\n'
        f'  - Surgical edit on Mac:     "C:\\Program Files\\Python311\\python.exe" C:\\waha\\mac_rpc.py --edit "<path>" --target "<old_text>" --replacement "<new_text>" --cwd "{cwd}"\n'
        f'  - Write file on Mac:        "C:\\Program Files\\Python311\\python.exe" C:\\waha\\mac_rpc.py --write "<path>" --content "<text>" --cwd "{cwd}"\n'
        f'  - List directory on Mac:    "C:\\Program Files\\Python311\\python.exe" C:\\waha\\mac_rpc.py --list "<path>" --cwd "{cwd}"\n'
        "Keep your responses concise, direct, and formatted for a clean terminal CLI.\n"
        f"{attach_note}\n"
        f"User Request:\n{user_prompt}"
    )


def _sync_waharness_gemini_md():
    """Syncs the custom WaHarness GEMINI.md into PORTABLE_HOME so AGY loads ONLY WaHarness rules."""
    if not os.path.exists(WAH_GEMINI_MD):
        return
    try:
        with open(WAH_GEMINI_MD, "r", encoding="utf-8") as f:
            content = f.read()
        for t in (
            os.path.join(PORTABLE_HOME, "GEMINI.md"),
            os.path.join(PORTABLE_HOME, ".gemini", "GEMINI.md"),
        ):
            os.makedirs(os.path.dirname(t), exist_ok=True)
            with open(t, "w", encoding="utf-8") as out_f:
                out_f.write(content)
    except Exception as e:
        print(f"[WaHarness] Warning syncing custom GEMINI.md: {e}", flush=True)


try:
    import agy_accounts
except Exception:
    agy_accounts = None


def _get_live_quota_line():
    if agy_accounts is None or not agy_accounts.available():
        return ""
    try:
        cur, _ = agy_accounts.current_account()
        prof = (cur or {}).get("profile") or ""
        if not prof:
            return ""
        return agy_accounts.format_quota_summary(agy_accounts.get_profile_quota(prof))
    except Exception:
        return ""


def _proactive_rotate_agy_if_needed(model_name, pool):
    """Proactively switch AGY account if active profile is at 0% for this model's bucket (gemini vs claude)."""
    if agy_accounts is None or not agy_accounts.available():
        return "waharness"
    try:
        cur, _ = agy_accounts.current_account()
        cur_prof = (cur or {}).get("profile") or ""
        if not cur_prof:
            return "waharness"
        bucket = agy_accounts.model_quota_bucket(model_name)
        cur_q = agy_accounts.get_profile_quota(cur_prof)
        b_info = (cur_q or {}).get(bucket)
        if b_info is not None and b_info.get("pct", 100) <= 0.5:
            profiles, _ = agy_accounts.list_profiles()
            best_cand, best_pct = None, 0.5
            for p in profiles:
                pname = p.get("name")
                if not pname or pname == cur_prof or not p.get("has_credential"):
                    continue
                pq = agy_accounts.get_profile_quota(pname)
                pb = (pq or {}).get(bucket)
                ppct = pb.get("pct", 0) if pb else 0
                if ppct > best_pct:
                    best_pct = ppct
                    best_cand = pname
            if best_cand:
                if pool is not None:
                    pool.evict_all(reason=f"waharness proactive rotate {cur_prof} -> {best_cand}")
                rc, _ = agy_accounts.activate(best_cand)
                if rc == 0:
                    print(f"[WaHarness] Proactive {bucket} quota rotate: {cur_prof} -> {best_cand} ({int(round(best_pct))}%)", flush=True)
                    return best_cand
        return cur_prof
    except Exception:
        return "waharness"


def _run_agy_isolated(full_prompt, cwd, model_name, target_chat, send_fn, prefix, req_id, _retry_net=True):
    _sync_waharness_gemini_md()
    with _lock:
        sessions = _load_sessions()
        ws = sessions["workspaces"].setdefault(cwd, {})
        conv_id = ws.get("agy_conversation_id")

    effective_model = None
    if model_name and model_name.lower() not in ("agy", "default", "auto"):
        effective_model = model_name

    # Fast path: reuse persistent WarmWorkerPool for WaHarness workspace
    pool = _get_wah_warm_pool()
    if pool is not None:
        ws_key = _workspace_key(cwd)

        def _save_init_cid(new_cid):
            if new_cid:
                with _lock:
                    s = _load_sessions()
                    w = s["workspaces"].setdefault(cwd, {})
                    if w.get("agy_conversation_id") != new_cid:
                        w["agy_conversation_id"] = new_cid
                        _save_sessions(s)

        active_prof = _proactive_rotate_agy_if_needed(effective_model or "gemini-4-hydrogen-low", pool)
        outcome = pool.run_turn(
            prompt=full_prompt,
            session_key=ws_key,
            model=effective_model or "gemini-4-hydrogen-low",
            conversation_id=conv_id,
            continue_session=bool(conv_id),
            account_profile=active_prof,
            gemini_mtime=_wah_gemini_mtime(),
            turn=None,
            inactivity_timeout=300,
            tool_timeout=600,
            max_timeout=600,
            notify_tools=False,
            on_init=_save_init_cid,
        )
        if outcome.get("ok"):
            return (outcome.get("reply") or "").strip() or "(No response from AGY)"
        if outcome.get("is_quota") and agy_accounts is not None and agy_accounts.available() and _retry_net:
            try:
                profiles, _ = agy_accounts.list_profiles()
                alt = next((p.get("name") for p in profiles if p.get("has_credential") and p.get("name") != active_prof), None)
                if alt:
                    pool.evict_all(reason=f"waharness quota rotate {active_prof} -> {alt}")
                    rc, _ = agy_accounts.activate(alt)
                    if rc == 0:
                        print(f"[WaHarness] Warm AGY quota hit on {active_prof}; rotated to {alt} and retrying...", flush=True)
                        return _run_agy_isolated(full_prompt, cwd, model_name, target_chat, send_fn, prefix, req_id, _retry_net=False)
            except Exception:
                pass
        if outcome.get("is_quota") and hermes_backend is not None and hermes_backend.available()[0]:
            print("[WaHarness] Warm AGY quota hit; falling back to isolated Hermes...", flush=True)
            return _run_hermes_isolated(full_prompt, cwd, "deepseek-flash", target_chat, send_fn, prefix, req_id)
        if not outcome.get("fallback_needed"):
            err_msg = outcome.get("error") or outcome.get("reply") or "AGY error"
            if conv_id and _retry_net:
                print(f"[WaHarness] Warm AGY error on conv {conv_id}; resetting and retrying fresh...", flush=True)
                pool.evict(ws_key, reason="retry fresh")
                with _lock:
                    s = _load_sessions()
                    s["workspaces"].setdefault(cwd, {}).pop("agy_conversation_id", None)
                    _save_sessions(s)
                return _run_agy_isolated(full_prompt, cwd, model_name, target_chat, send_fn, prefix, req_id, _retry_net=False)
            return f"AGY Error: {err_msg}"
        print(f"[WaHarness] Warm pool fallback to cold spawn: {outcome.get('error')}", flush=True)

    if os.path.exists(AGY_EXE):
        cmd = [AGY_EXE, "--dangerously-skip-permissions", "--output-format", "stream-json"]
    else:
        cmd = [AGY_DANGER_CMD, "--output-format", "stream-json"]

    if effective_model:
        cmd.extend(["--model", effective_model])
    if conv_id:
        cmd.extend(["--conversation", conv_id])
    cmd.extend(["-p", full_prompt])

    os.makedirs(WAH_WORKDIR, exist_ok=True)
    print(f"[WaHarness] Spawning isolated AGY turn (conv={conv_id or 'NEW'})...", flush=True)
    proc = subprocess.Popen(
        cmd,
        cwd=WAH_WORKDIR,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=get_agy_env(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

    q = queue.Queue()

    def _reader(stream, tag):
        try:
            for line in iter(stream.readline, ""):
                q.put((tag, line))
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    threading.Thread(target=_reader, args=(proc.stdout, "OUT"), daemon=True).start()
    threading.Thread(target=_reader, args=(proc.stderr, "ERR"), daemon=True).start()

    chunks = []
    final_response = None
    err_lines = []
    start_ts = time.time()

    while True:
        try:
            tag, line = q.get(timeout=0.3)
        except queue.Empty:
            if proc.poll() is not None and q.empty():
                break
            if time.time() - start_ts > 600:
                try:
                    proc.kill()
                except Exception:
                    pass
                return "Timed out after 600s."
            continue

        line = line.strip()
        if not line:
            continue
        if tag == "ERR":
            err_lines.append(line)
            continue

        try:
            data = json.loads(line)
        except Exception:
            continue

        ev = data.get("event")
        if ev == "init":
            new_cid = data.get("conversation_id")
            if new_cid and new_cid != conv_id:
                conv_id = new_cid
                with _lock:
                    sessions = _load_sessions()
                    ws = sessions["workspaces"].setdefault(cwd, {})
                    ws["agy_conversation_id"] = new_cid
                    _save_sessions(sessions)
        elif ev == "step_update":
            step = data.get("step_update", {})
            stype = step.get("step_type")
            state = step.get("state")
            if stype == "agent_response":
                delta = step.get("text_delta", "")
                if delta:
                    chunks.append(delta)
        elif ev == "result":
            res = data.get("result", {})
            final_response = (res.get("response") or "").strip()

    try:
        proc.wait(timeout=5)
    except Exception:
        pass

    text = final_response or "".join(chunks).strip()
    err_blob = "\n".join(err_lines[-10:])
    if not text and proc.returncode not in (0, None):
        lower_err = err_blob.lower()
        if _retry_net and any(k in lower_err for k in ("no such host", "connection reset", "temporary failure", "eof", "i/o timeout")):
            print(f"[WaHarness] Transient network error in AGY (rc={proc.returncode}); retrying in 3s...", flush=True)
            time.sleep(3)
            return _run_agy_isolated(full_prompt, cwd, model_name, target_chat, send_fn, prefix, req_id, _retry_net=False)
        if any(k in lower_err for k in ("resource_exhausted", "quota", "429", "rate limit")) and hermes_backend is not None:
            ok_h, _ = hermes_backend.available()
            if ok_h:
                print("[WaHarness] AGY quota/rate-limit detected; falling back to isolated Hermes...", flush=True)
                return _run_hermes_isolated(full_prompt, cwd, "deepseek-flash", target_chat, send_fn, prefix, req_id)
        if conv_id:
            print(f"[WaHarness] Saved conversation {conv_id} failed (rc={proc.returncode}); resetting and retrying fresh...", flush=True)
            with _lock:
                sessions = _load_sessions()
                ws = sessions["workspaces"].setdefault(cwd, {})
                ws.pop("agy_conversation_id", None)
                _save_sessions(sessions)
            return _run_agy_isolated(full_prompt, cwd, model_name, target_chat, send_fn, prefix, req_id, _retry_net=False)
    if not text and err_lines:
        text = "AGY Error: " + "\n".join(err_lines[-6:])
    return text or "(No response from AGY)"


def _run_hermes_isolated(full_prompt, cwd, model_name, target_chat, send_fn, prefix, req_id):
    if hermes_backend is None:
        return _run_agy_isolated(full_prompt, cwd, "agy", target_chat, send_fn, prefix, req_id)
    ok, reason = hermes_backend.available()
    if not ok:
        return _run_agy_isolated(full_prompt, cwd, "agy", target_chat, send_fn, prefix, req_id)

    with _lock:
        sessions = _load_sessions()
        ws = sessions["workspaces"].setdefault(cwd, {})
        gen = int(ws.get("hermes_generation", 1))

    os.makedirs(WAH_WORKDIR, exist_ok=True)
    orig_gemini = getattr(hermes_backend.CONF, "gemini_source", None)
    orig_workdir = getattr(hermes_backend.CONF, "workdir", None)
    if orig_gemini is not None:
        hermes_backend.CONF.gemini_source = WAH_GEMINI_MD
    if orig_workdir is not None:
        hermes_backend.CONF.workdir = WAH_WORKDIR

    chat_key = _workspace_key(cwd)
    h_model = None
    if model_name and model_name.startswith("deepseek"):
        h_model = model_name

    print(f"[WaHarness] Running isolated Hermes turn (session=wa-{chat_key}-g{gen}, model={h_model})...", flush=True)
    try:
        res = hermes_backend.run(
            full_prompt,
            chat_key=chat_key,
            generation=gen,
            model=h_model,
        )
    finally:
        if orig_gemini is not None:
            hermes_backend.CONF.gemini_source = orig_gemini
        if orig_workdir is not None:
            hermes_backend.CONF.workdir = orig_workdir
    if res.get("text"):
        return res["text"].strip()
    # Fallback to AGY if Hermes errors out (e.g., quota/auth)
    err = res.get("error") or "Hermes returned no output"
    print(f"[WaHarness] Hermes error ({err}), falling back to isolated AGY...", flush=True)
    return _run_agy_isolated(full_prompt, cwd, "agy", target_chat, send_fn, prefix, req_id)


def _run_ssh_isolated(user_cmd, cwd, ssh_host=None):
    """Execute one stateful SSH/terminal command on T450/T470/custom host for WaHarness."""
    if ssh_backend is None:
        return "SSH backend module is missing on T450.", (ssh_host or "t450"), ""
    with _lock:
        sessions = _load_sessions()
        ws = sessions["workspaces"].setdefault(cwd, {})
        active_host = (ssh_host or ws.get("ssh_host") or "t450").strip()
        cwd_map = ws.setdefault("ssh_cwd_by_host", {})
        saved_cwd = cwd_map.get(active_host) or ""

    chat_key = f"wah_ssh_{_workspace_key(cwd)}"
    print(f"[WaHarness] Running SSH command on host={active_host} (cwd={saved_cwd or 'default'}): {user_cmd[:80]!r}", flush=True)
    res = ssh_backend.run(
        prompt=user_cmd,
        chat_key=chat_key,
        host=active_host,
        cwd=saved_cwd or None,
        is_owner=True,
    )
    resolved_host = res.get("host") or active_host
    new_cwd = res.get("cwd") or saved_cwd
    with _lock:
        sessions = _load_sessions()
        ws = sessions["workspaces"].setdefault(cwd, {})
        if not ssh_host:
            ws["ssh_host"] = resolved_host
        if new_cwd:
            ws.setdefault("ssh_cwd_by_host", {})[resolved_host] = new_cwd
        _save_sessions(sessions)
    reply_text = res.get("text") or res.get("error") or "(no output)"
    return reply_text, resolved_host, new_cwd


def handle_packet(target_chat, body_stripped, send_fn):
    """Entry point called by agy_bridge.py when a !WAH_ or !CLI_ packet arrives."""
    ensure_rpc_server()

    # 0. Chunked packet reassembly (!WAH_CHUNK:)
    if body_stripped.startswith("!WAH_CHUNK:"):
        raw_json = body_stripped.split(":", 1)[1].strip()
        try:
            chunk = json.loads(raw_json)
        except Exception as e:
            print(f"[WaHarness] Invalid CHUNK JSON: {e}", flush=True)
            return
        cid = chunk.get("id")
        total = int(chunk.get("total") or 0)
        idx = int(chunk.get("idx") or 0)
        if not cid or total <= 0:
            return
        reassembled = None
        with _lock:
            now = time.time()
            stale = [k for k, v in _chunk_buffers.items() if now - v["ts"] > 300]
            for k in stale:
                _chunk_buffers.pop(k, None)
            buf = _chunk_buffers.setdefault(cid, {
                "prefix": chunk.get("prefix") or "!WAH_TOOL_RES:",
                "total": total,
                "parts": {},
                "ts": now,
            })
            buf["parts"][idx] = chunk.get("data") or ""
            if len(buf["parts"]) >= buf["total"]:
                _chunk_buffers.pop(cid, None)
                joined = "".join(buf["parts"].get(i, "") for i in range(buf["total"]))
                reassembled = f"{buf['prefix']}{joined}"
        if reassembled:
            handle_packet(target_chat, reassembled, send_fn)
        return

    prefix = "!WAH_" if body_stripped.startswith("!WAH_") else "!CLI_"

    # 1. Tool response returning from the Mac
    if body_stripped.startswith(("!WAH_TOOL_RES:", "!CLI_TOOL_RES:")):
        raw_json = body_stripped.split(":", 1)[1].strip()
        try:
            data = json.loads(raw_json)
        except Exception as e:
            print(f"[WaHarness] Invalid TOOL_RES JSON: {e}", flush=True)
            return
        req_id = data.get("id")
        with _lock:
            entry = _pending_tools.get(req_id)
            if entry:
                entry["result"] = data.get("result")
                entry["event"].set()
                print(f"[WaHarness] Received Mac tool result for id={req_id}", flush=True)
        return

    # 2. Session control command from the Mac (e.g. /new)
    if body_stripped.startswith("!WAH_CMD:"):
        raw_json = body_stripped.split(":", 1)[1].strip()
        try:
            data = json.loads(raw_json)
        except Exception:
            return
        cmd = data.get("cmd")
        cwd = data.get("cwd") or "/Users/raudel"
        req_id = data.get("id") or "cmd"
        if cmd == "ping":
            _send_packet(
                target_chat,
                send_fn,
                prefix,
                "DONE",
                {
                    "id": req_id,
                    "text": "pong",
                    "dur": 0.0,
                    "status": "ok",
                },
            )
            return
        if cmd == "new":
            pool = _get_wah_warm_pool()
            if pool is not None:
                pool.evict(_workspace_key(cwd), reason="waharness /new")
            with _lock:
                sessions = _load_sessions()
                ws = sessions["workspaces"].setdefault(cwd, {})
                ws.pop("agy_conversation_id", None)
                ws["hermes_generation"] = int(ws.get("hermes_generation", 1)) + 1
                _save_sessions(sessions)
            _send_packet(
                target_chat,
                send_fn,
                prefix,
                "DONE",
                {
                    "id": req_id,
                    "text": f"Reset isolated WaHarness session for workspace: {cwd}",
                    "dur": 0.1,
                },
            )
            return
        if cmd == "ssh_host":
            new_host = (data.get("host") or "").strip()
            with _lock:
                sessions = _load_sessions()
                ws = sessions["workspaces"].setdefault(cwd, {})
                if new_host:
                    ws["ssh_host"] = new_host
                    _save_sessions(sessions)
                cur_host = (ws.get("ssh_host") or "t450").strip()
                cwd_map = ws.get("ssh_cwd_by_host") or {}
            if ssh_backend is not None:
                spec = ssh_backend.resolve_host_spec(cur_host)
                cur_cwd = cwd_map.get(spec["id"]) or spec.get("default_cwd") or "~"
                msg = (
                    f"SSH host set to {spec['id']} ({spec['label']}) [{cur_cwd}]"
                    if new_host
                    else ssh_backend.format_hosts_menu(cur_host, cwd_map)
                )
            else:
                cur_cwd = "~"
                msg = "SSH backend not available on T450."
            _send_packet(
                target_chat,
                send_fn,
                prefix,
                "DONE",
                {"id": req_id, "text": msg, "dur": 0.0, "ssh_host": cur_host, "ssh_cwd": cur_cwd},
            )
            return
        if cmd == "ssh_stop":
            if ssh_backend is not None:
                ssh_backend.stop(f"wah_ssh_{_workspace_key(cwd)}")
            _send_packet(
                target_chat,
                send_fn,
                prefix,
                "DONE",
                {"id": req_id, "text": "Stopped active SSH command on T450.", "dur": 0.0},
            )
            return
        if cmd == "abort":
            target_id = (data.get("target_id") or "").strip()
            with _lock:
                if target_id:
                    _aborted_reqs.add(target_id)
                    _completed_results.pop(target_id, None)
                    _inflight_reqs.discard(target_id)
                else:
                    for rid in list(_inflight_reqs):
                        _aborted_reqs.add(rid)
                    _inflight_reqs.clear()
                    _completed_results.clear()
            if ssh_backend is not None:
                ssh_backend.stop(f"wah_ssh_{_workspace_key(cwd)}")
            print(f"[WaHarness] Aborted request(s) (target_id={target_id or 'ALL'}) on Mac close/cancel", flush=True)
            return
        if cmd == "btw":
            question = (data.get("question") or "").strip()

            def _run_btw():
                t0 = time.time()
                if not question or question in ("?", "status", "alive"):
                    with _lock:
                        busy_cnt = len(_inflight_reqs)
                    txt = (
                        f"[btw] {busy_cnt} task(s) currently running on T450."
                        if busy_cnt
                        else "[btw] Tunnel is idle and ready."
                    )
                    _send_packet(
                        target_chat,
                        send_fn,
                        prefix,
                        "DONE",
                        {"id": req_id, "btw": True, "text": txt, "dur": 0.0, "model": "btw"},
                    )
                    return
                btw_prompt = (
                    "Answer this quick side-question concisely for a terminal CLI user (no extra preamble):\n\n"
                    + question
                )
                reply_txt = ""
                try:
                    exe = AGY_EXE if os.path.exists(AGY_EXE) else AGY_DANGER_CMD
                    r = subprocess.run(
                        [exe, "--dangerously-skip-permissions", "--model", "gemini-4-hydrogen-low", "-p", btw_prompt],
                        cwd=WAH_WORKDIR,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=get_agy_env(),
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        timeout=60,
                    )
                    reply_txt = (r.stdout or "").strip()
                except Exception:
                    reply_txt = ""
                if not reply_txt and hermes_backend is not None:
                    try:
                        hres = hermes_backend.run(question, f"wah_btw_{_workspace_key(cwd)}", 1, model="deepseek-flash", reasoning="none")
                        reply_txt = (hres.get("text") or "").strip()
                    except Exception:
                        pass
                if not reply_txt:
                    reply_txt = "(No response for /btw query)"
                _send_packet(
                    target_chat,
                    send_fn,
                    prefix,
                    "DONE",
                    {
                        "id": req_id,
                        "btw": True,
                        "text": reply_txt,
                        "dur": round(time.time() - t0, 1),
                        "model": "btw",
                    },
                )

            threading.Thread(target=_run_btw, daemon=True).start()
            return
        return

    # 2.5. Reliability Poll from Mac CLI (re-sends cached DONE if missed during Baileys ratchet/reconnect)
    if body_stripped.startswith("!WAH_POLL:"):
        raw_json = body_stripped.split(":", 1)[1].strip()
        try:
            data = json.loads(raw_json)
        except Exception:
            return
        req_id = data.get("id")
        if not req_id:
            return
        with _lock:
            if req_id in _aborted_reqs:
                return
            cached = _completed_results.get(req_id)
            is_running = req_id in _inflight_reqs
            last_rs = _poll_resend_ts.get(req_id, 0)
        if cached:
            if time.time() - last_rs < 25.0:
                return
            with _lock:
                _poll_resend_ts[req_id] = time.time()
            if cached.get("_gz_file_path") and send_file_tool is not None and os.path.isfile(cached["_gz_file_path"]):
                print(f"[WaHarness] Poll hit for completed Web id={req_id}, re-sending single .html.gz file...", flush=True)
                send_file_tool.send_file(cached["_gz_file_path"], cached["_file_caption"], chat_id=target_chat)
                return
            resend_payload = {k: v for k, v in cached.items() if not k.startswith("_")}
            resend_payload["retry_ts"] = int(time.time())
            print(f"[WaHarness] Poll hit for completed id={req_id}, re-sending DONE packet...", flush=True)
            _send_packet(target_chat, send_fn, "!WAH_", "DONE", resend_payload)
            return
        if is_running:
            print(f"[WaHarness] Poll received for in-flight id={req_id} (still running)...", flush=True)
            return
        # If neither completed nor running, the initial !WAH_PROMPT: was lost during reconnect; run it now if prompt is attached
        if data.get("prompt"):
            print(f"[WaHarness] Poll recovered lost prompt id={req_id}, executing now...", flush=True)
            body_stripped = "!WAH_PROMPT:" + raw_json
        else:
            return

    # 3. User prompt from the Mac CLI
    if body_stripped.startswith(("!WAH_PROMPT:", "!CLI_PROMPT:")):
        raw_json = body_stripped.split(":", 1)[1].strip()
        try:
            data = json.loads(raw_json)
        except Exception as e:
            print(f"[WaHarness] Invalid PROMPT JSON: {e}", flush=True)
            return

        req_id = data.get("id") or uuid.uuid4().hex[:8]
        with _lock:
            if req_id in _aborted_reqs or req_id in _inflight_reqs:
                return
            if req_id in _completed_results:
                cached = _completed_results[req_id]
                if cached.get("_gz_file_path") and send_file_tool is not None and os.path.isfile(cached["_gz_file_path"]):
                    send_file_tool.send_file(cached["_gz_file_path"], cached["_file_caption"], chat_id=target_chat)
                else:
                    resend_payload = {k: v for k, v in cached.items() if not k.startswith("_")}
                    resend_payload["retry_ts"] = int(time.time())
                    _send_packet(target_chat, send_fn, "!WAH_", "DONE", resend_payload)
                return
            _inflight_reqs.add(req_id)

        user_prompt = (data.get("prompt") or "").strip()
        cwd = (data.get("cwd") or "/Users/raudel").strip()
        model_name = (data.get("model") or "agy").strip()
        files_preview = data.get("files") or []
        mode = (data.get("mode") or "build").strip()
        attachments = data.get("attachments") or {}

        with _lock:
            _active_context["target_chat"] = target_chat
            _active_context["send_fn"] = send_fn
            _active_context["prefix"] = prefix
            _active_context["cwd"] = cwd

        print(f"[WaHarness] Inbound Mac prompt (id={req_id}, model={model_name}, mode={mode}, cwd={cwd}): {user_prompt[:80]!r}", flush=True)

        # Immediate "pong-like" ACK so Mac knows T450 received the prompt and started inference
        if prefix == "!WAH_":
            _send_packet(
                target_chat,
                send_fn,
                "!WAH_",
                "ACK",
                {"id": req_id, "stage": "received", "model": ("web" if mode.lower() == "web" else model_name)},
            )

        start_ts = time.time()
        ssh_host_param = (data.get("ssh_host") or "").strip() or None
        is_ssh_turn = (mode.lower() == "ssh" or model_name.lower().startswith("ssh:"))
        is_web_turn = (mode.lower() == "web" or model_name.lower() == "web")
        ssh_meta = {}
        web_meta = {}

        # Background heartbeat every 15s for long-running LLM turns
        hb_stop = threading.Event()
        if prefix == "!WAH_" and not is_ssh_turn and not is_web_turn:
            def _heartbeat():
                while not hb_stop.wait(15.0):
                    elapsed = int(time.time() - start_ts)
                    _send_packet(
                        target_chat,
                        send_fn,
                        "!WAH_",
                        "ACK",
                        {"id": req_id, "stage": "working", "elapsed": elapsed, "model": model_name},
                    )
            threading.Thread(target=_heartbeat, daemon=True).start()

        try:
            if is_web_turn:
                if web_backend is not None:
                    web_interact = data.get("web_interact")
                    if isinstance(web_interact, dict):
                        wres = web_backend.interact_on_page(
                            url=web_interact.get("url") or user_prompt,
                            action=web_interact.get("action") or "click",
                            selector=web_interact.get("selector") or "",
                            text=web_interact.get("text") or "",
                            form_inputs=web_interact.get("form_inputs"),
                            rich=bool(data.get("web_rich")),
                        )
                    else:
                        wres = web_backend.run(user_prompt, rich=bool(data.get("web_rich")))
                    reply_text = wres.get("text") or ""
                    web_meta = {
                        "html": wres.get("html") or "",
                        "url": wres.get("url") or "",
                        "title": wres.get("title") or user_prompt,
                    }
                    if wres.get("html_gz"):
                        web_meta["html_gz"] = wres["html_gz"]
                else:
                    reply_text = "web_backend.py not available on T450."
            elif is_ssh_turn:
                reply_text, resolved_host, new_cwd = _run_ssh_isolated(
                    user_prompt, cwd, ssh_host=ssh_host_param
                )
                ssh_meta = {"ssh_host": resolved_host, "ssh_cwd": new_cwd}
            else:
                with _lock:
                    has_conv = bool(_load_sessions()["workspaces"].get(cwd, {}).get("agy_conversation_id"))
                full_prompt = _build_remote_mac_prompt(
                    user_prompt, cwd, files_preview, mode=mode, attachments=attachments, is_followup=has_conv
                )
                if model_name.lower().startswith(("deepseek", "hermes")):
                    reply_text = _run_hermes_isolated(
                        full_prompt, cwd, model_name, target_chat, send_fn, prefix, req_id
                    )
                else:
                    reply_text = _run_agy_isolated(
                        full_prompt, cwd, model_name, target_chat, send_fn, prefix, req_id
                    )
        finally:
            hb_stop.set()
            with _lock:
                _inflight_reqs.discard(req_id)

        with _lock:
            was_aborted = req_id in _aborted_reqs
        if was_aborted:
            print(f"[WaHarness] Suppressing reply for aborted id={req_id}", flush=True)
            return

        dur = round(time.time() - start_ts, 1)

        if prefix == "!CLI_":
            _send_packet(target_chat, send_fn, "!CLI_", "STREAM", reply_text)
            time.sleep(0.2)
            _send_packet(target_chat, send_fn, "!CLI_", "DONE", {"id": req_id, "dur": dur})
            return

        # Web turns ALWAYS deliver via single-file .html.gz (NEVER chunked text messages!)
        if web_meta and send_file_tool is not None:
            raw_html_str = web_meta.get("html") or ""
            gz_b64_str = web_meta.get("html_gz") or ""
            if gz_b64_str or raw_html_str:
                try:
                    dl_dir = os.path.join(BASE_DIR, "media", "downloads")
                    os.makedirs(dl_dir, exist_ok=True)
                    gz_path = os.path.join(dl_dir, f"wah_web_{req_id}.html.gz")
                    gz_bytes = (
                        base64.b64decode(gz_b64_str)
                        if gz_b64_str
                        else gzip.compress(raw_html_str.encode("utf-8", errors="replace"), compresslevel=7)
                    )
                    with open(gz_path, "wb") as gf:
                        gf.write(gz_bytes)
                    file_meta = {
                        "id": req_id,
                        "url": web_meta.get("url") or "",
                        "title": web_meta.get("title") or "Web",
                        "dur": dur,
                        "model": "web",
                        "bytes": len(gz_bytes),
                    }
                    caption = "!WAH_FILE:" + json.dumps(file_meta, ensure_ascii=False)
                    with _lock:
                        _completed_results[req_id] = {
                            "id": req_id,
                            "_gz_file_path": gz_path,
                            "_file_caption": caption,
                        }
                        if len(_completed_results) > 40:
                            _completed_results.pop(next(iter(_completed_results)), None)
                    if send_file_tool.send_file(gz_path, caption, chat_id=target_chat):
                        print(f"[WaHarness] Sent single-file .html.gz ({len(gz_bytes)} bytes) for id={req_id} in {dur}s", flush=True)
                        return
                except Exception as fe:
                    print(f"[WaHarness] Single-file error for id={req_id}: {fe}", flush=True)

        done_payload = {
            "id": req_id,
            "text": reply_text,
            "dur": dur,
            "model": ("web" if web_meta else (f"ssh:{ssh_meta['ssh_host']}" if ssh_meta else model_name)),
        }
        q_line = _get_live_quota_line()
        if q_line:
            done_payload["quota"] = q_line
        if ssh_meta:
            done_payload.update(ssh_meta)
        with _lock:
            _completed_results[req_id] = done_payload
            if len(_completed_results) > 40:
                _completed_results.pop(next(iter(_completed_results)), None)
        _send_packet(
            target_chat,
            send_fn,
            "!WAH_",
            "DONE",
            done_payload,
        )
        print(f"[WaHarness] Completed Mac prompt id={req_id} in {dur}s", flush=True)
