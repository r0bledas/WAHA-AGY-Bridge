# -*- coding: utf-8 -*-
"""Persistent stream-json Warm Worker Pool for AGY CLI on Windows (T450).

Eliminates the ~2-3.5s cold process startup on every WhatsApp turn while
preserving:
  - 100% dynamic /model switching (no --effort injection; effort lives in model IDs)
  - Multi-account credential isolation & instant eviction on vault swap
  - Progressive step_update streaming (agent_response chunks + tool notes)
  - Instant preemption & /stop without mutex deadlocks
  - Automatic Windows Job Object cleanup (zero zombie agy.exe processes if bridge dies)
  - Strict error/quota classification (never false-positives on normal assistant text)
"""

import atexit
import ctypes
from ctypes import wintypes
import json
import os
import queue
import re
import subprocess
import threading
import time


# ── Windows Job Object (auto-reap children if Python host crashes/exits) ──

_JOB_HANDLE = None
_JOB_LOCK = threading.Lock()


def _init_win_job_object():
    """Create a Windows Job Object with KILL_ON_JOB_CLOSE so warm agy.exe
    workers never linger as orphans if agy_bridge.py crashes."""
    global _JOB_HANDLE
    if os.name != "nt":
        return None
    with _JOB_LOCK:
        if _JOB_HANDLE is not None:
            return _JOB_HANDLE
        try:
            kernel32 = ctypes.windll.kernel32

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", wintypes.DWORD),
                    ("SchedulingClass", wintypes.DWORD),
                ]

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            CreateJobObjectW = kernel32.CreateJobObjectW
            CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
            CreateJobObjectW.restype = wintypes.HANDLE

            SetInformationJobObject = kernel32.SetInformationJobObject
            SetInformationJobObject.argtypes = [
                wintypes.HANDLE,
                 ctypes.c_int,
                wintypes.LPVOID,
                wintypes.DWORD,
            ]
            SetInformationJobObject.restype = wintypes.BOOL

            job = CreateJobObjectW(None, None)
            if not job:
                return None

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
            JobObjectExtendedLimitInformation = 9
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

            ok = SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(job)
                return None

            _JOB_HANDLE = job
            return _JOB_HANDLE
        except Exception as e:
            print(f"[WarmPool] Notice: JobObject init skipped ({e})", flush=True)
            return None


def _assign_pid_to_job(pid):
    job = _init_win_job_object()
    if not job or not pid or os.name != "nt":
        return
    try:
        kernel32 = ctypes.windll.kernel32
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001
        h_proc = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
        if h_proc:
            try:
                kernel32.AssignProcessToJobObject(job, h_proc)
            finally:
                kernel32.CloseHandle(h_proc)
    except Exception:
        pass


def kill_tree(pid):
    if not pid:
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=8,
        )
    except Exception:
        pass


QUOTA_ERROR_RE = re.compile(
    r"RESOURCE_EXHAUSTED"
    r"|Individual quota reached"
    r"|quota\s+exceeded"
    r"|rateLimitExceeded"
    r"|\bHTTP\s*429\b"
    r"|\bstatus(?:\s+code)?\s*[:=]?\s*429\b"
    r"|\bcode\s*[:=]?\s*429\b"
    r"|429\s+Too\s+Many\s+Requests",
    re.IGNORECASE,
)

MODEL_UNRECOGNIZED_RE = re.compile(
    r"invalid model selection.*is not recognized as a known model",
    re.IGNORECASE,
)

SAFETY_ERROR_RE = re.compile(
    r"blocked by Gemini's filters|PROHIBITED_CONTENT|SAFETY_BLOCK|finishReason.*SAFETY",
    re.IGNORECASE,
)


def is_real_quota_error(error_text, stderr_lines=None):
    """Evaluate quota exhaustion ONLY against actual CLI error strings / stderr,
    NEVER against normal successful assistant text."""
    parts = []
    if error_text:
        parts.append(str(error_text))
    if stderr_lines:
        parts.extend(str(s) for s in stderr_lines[-10:] if s)
    blob = " ".join(parts).strip()
    if not blob:
        return False
    return bool(QUOTA_ERROR_RE.search(blob))


def extract_tool_hint(src):
    if not isinstance(src, dict):
        return ""
    for key in (
        "CommandLine", "command", "cmd", "TargetFile", "AbsolutePath",
        "Path", "file_path", "path", "query", "file", "url", "pattern",
        "description", "prompt",
    ):
        if key in src and src[key]:
            v = str(src[key]).strip()
            if v:
                return v
    pairs = [f"{k}={v}" for k, v in src.items() if v and not str(k).startswith("_")]
    if pairs:
        return ", ".join(pairs)
    return ""


def _final_delta(final_norm, sent_norm):
    if not final_norm:
        return ""
    if final_norm in sent_norm:
        return ""
    joined = " ".join(sent_norm)
    if joined and final_norm.startswith(joined):
        return final_norm[len(joined):].strip()
    max_end = 0
    for s in sent_norm:
        if len(s) >= 40 and s in final_norm:
            idx = final_norm.rfind(s)
            if idx >= 0:
                max_end = max(max_end, idx + len(s))
    if max_end > 0:
        return final_norm[max_end:].strip()
    return final_norm


class WarmAgyWorker:
    """Single persistent `agy.exe --input-format stream-json --output-format stream-json` worker."""

    def __init__(self, session_key, model, conversation_id, account_profile, gemini_mtime, proc, init_cid=None):
        self.session_key = session_key
        self.model = model
        self.conversation_id = init_cid or conversation_id
        self.account_profile = account_profile or ""
        self.gemini_mtime = float(gemini_mtime or 0.0)
        self.proc = proc
        self.pid = proc.pid if proc else None
        self.created_at = time.time()
        self.last_used = time.time()
        self.turns_served = 0
        self.busy = False
        self.dead = False
        self.queue = queue.Queue()
        self.stderr_tail = []

        self._t_out = threading.Thread(target=self._stdout_Loop, daemon=True)
        self._t_err = threading.Thread(target=self._stderr_loop, daemon=True)
        self._t_out.start()
        self._t_err.start()

    def _stdout_Loop(self):
        try:
            for line in iter(self.proc.stdout.readline, ""):
                self.queue.put(("STDOUT", line))
        except Exception:
            pass
        finally:
            self.queue.put(("EOF", ""))

    def _stderr_loop(self):
        try:
            for line in iter(self.proc.stderr.readline, ""):
                s = line.strip()
                if s:
                    self.stderr_tail.append(s)
                    if len(self.stderr_tail) > 40:
                        self.stderr_tail = self.stderr_tail[-40:]
                    self.queue.put(("STDERR", s))
        except Exception:
            pass

    def is_alive(self):
        return (not self.dead) and (self.proc is not None) and (self.proc.poll() is None)

    def matches(self, model, conversation_id, account_profile, gemini_mtime):
        if not self.is_alive():
            return False
        if (self.model or "") != (model or ""):
            return False
        if (self.account_profile or "") != (account_profile or ""):
            return False
        if abs(self.gemini_mtime - float(gemini_mtime or 0.0)) > 0.5:
            return False
        # If caller specifies an explicit conversation_id, it must match our bound conversation_id
        if conversation_id and self.conversation_id != conversation_id:
            return False
        # If caller explicitly wants a brand-new conversation (conversation_id is None and not continuing),
        # handled by caller passing require_fresh=True or evicting beforehand.
        return True

    def drain_stale_events(self):
        """Discard any leftover items from a previous turn before writing new input."""
        while True:
            try:
                etype, _ = self.queue.get_nowait()
                if etype == "EOF":
                    self.dead = True
                    break
            except queue.Empty:
                break

    def close(self):
        self.dead = True
        proc = self.proc
        self.proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            kill_tree(proc.pid)


class WarmWorkerPool:
    """Session-keyed LRU pool of WarmAgyWorker processes."""

    def __init__(
        self,
        agy_exe,
        base_dir,
        env_fn,
        max_workers=2,
        idle_ttl_seconds=900,
        init_timeout_seconds=25,
    ):
        self.agy_exe = agy_exe
        self.base_dir = base_dir
        self.env_fn = env_fn
        self.max_workers = max(1, int(max_workers))
        self.idle_ttl_seconds = max(60, int(idle_ttl_seconds))
        self.init_timeout_seconds = max(5, int(init_timeout_seconds))
        self._lock = threading.RLock()
        self._workers = {}  # session_key -> WarmAgyWorker
        self._shutdown = False

        _init_win_job_object()
        self._reaper = threading.Thread(target=self._reap_loop, daemon=True)
        self._reaper.start()
        atexit.register(self.shutdown)

    def _reap_loop(self):
        while not self._shutdown:
            time.sleep(60)
            self.reap_idle()

    def reap_idle(self):
        now = time.time()
        to_close = []
        with self._lock:
            for skey, w in list(self._workers.items()):
                if not w.is_alive():
                    self._workers.pop(skey, None)
                    to_close.append(w)
                elif (not w.busy) and (now - w.last_used > self.idle_ttl_seconds):
                    print(f"[WarmPool] Reaping idle worker for [{skey}] PID={w.pid} (idle {int(now - w.last_used)}s)", flush=True)
                    self._workers.pop(skey, None)
                    to_close.append(w)
        for w in to_close:
            w.close()

    def evict(self, session_key, reason=""):
        """Immediately detach and terminate a session's warm worker (non-blocking to new turns)."""
        w = None
        with self._lock:
            w = self._workers.pop(session_key, None)
        if w is not None:
            if reason:
                print(f"[WarmPool] Evicting worker [{session_key}] PID={w.pid}: {reason}", flush=True)
            w.close()
            return True
        return False

    def abort(self, session_key, reason="aborted"):
        """Alias used by /stop and turn preemption."""
        return self.evict(session_key, reason=reason)

    def evict_all(self, reason="evict_all"):
        workers = []
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        if workers:
            print(f"[WarmPool] Evicting all {len(workers)} warm worker(s): {reason}", flush=True)
        for w in workers:
            w.close()

    def shutdown(self):
        self._shutdown = True
        self.evict_all(reason="shutdown")

    def status_for(self, session_key):
        with self._lock:
            w = self._workers.get(session_key)
            if w and w.is_alive():
                return {
                    "warm": True,
                    "pid": w.pid,
                    "model": w.model,
                    "conversation_id": w.conversation_id,
                    "account": w.account_profile,
                    "turns": w.turns_served,
                    "idle_seconds": int(time.time() - w.last_used),
                }
        return {"warm": False}

    def _enforce_lru_cap_unlocked(self, exclude_session=None):
        """Ensure total warm workers stay <= max_workers before spawning a new one."""
        to_close = []
        # Clean dead ones first
        for sk, w in list(self._workers.items()):
            if not w.is_alive():
                self._workers.pop(sk, None)
                to_close.append(w)

        while len(self._workers) >= self.max_workers:
            candidates = [
                (w.last_used, sk, w)
                for sk, w in self._workers.items()
                if sk != exclude_session and not w.busy
            ]
            if not candidates:
                break
            candidates.sort(key=lambda item: item[0])
            _, victim_sk, victim_w = candidates[0]
            print(f"[WarmPool] LRU evicting [{victim_sk}] PID={victim_w.pid} to stay within cap={self.max_workers}", flush=True)
            self._workers.pop(victim_sk, None)
            to_close.append(victim_w)
        return to_close

    def _spawn_worker(
        self,
        session_key,
        model,
        conversation_id,
        continue_session,
        account_profile,
        gemini_mtime,
        on_init=None,
    ):
        """Spawn a new warm agy.exe process and wait for its initial `init` event."""
        if not os.path.isfile(self.agy_exe):
            raise RuntimeError(f"AGY executable not found: {self.agy_exe}")

        cmd = [
            self.agy_exe,
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--input-format", "stream-json",
            "--output-format", "stream-json",
        ]
        if model:
            cmd.extend(["--model", model])
        # NOTE: Never pass deprecated --effort here; AGY v1.6+ bakes effort into model names.
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        elif continue_session:
            cmd.append("--continue")

        t0 = time.time()
        proc = subprocess.Popen(
            cmd,
            cwd=self.base_dir,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=self.env_fn(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        _assign_pid_to_job(proc.pid)
        worker = WarmAgyWorker(
            session_key=session_key,
            model=model,
            conversation_id=conversation_id,
            account_profile=account_profile,
            gemini_mtime=gemini_mtime,
            proc=proc,
        )

        # Wait for the initial {"event": "init", ...} (or immediate startup {"event": "result", "status": "ERROR"})
        deadline = time.time() + self.init_timeout_seconds
        init_cid = None
        while time.time() < deadline:
            rem = max(0.1, deadline - time.time())
            try:
                etype, line = worker.queue.get(timeout=min(0.5, rem))
            except queue.Empty:
                if proc.poll() is not None:
                    err_tail = " ".join(worker.stderr_tail[-5:])
                    worker.close()
                    raise RuntimeError(f"AGY exited during startup: {err_tail or 'EOF'}")
                continue

            if etype == "EOF":
                err_tail = " ".join(worker.stderr_tail[-5:])
                worker.close()
                raise RuntimeError(f"AGY closed stdout during startup: {err_tail or 'EOF'}")
            if etype == "STDERR":
                continue
            if etype == "STDOUT":
                s = line.strip()
                if not s:
                    continue
                try:
                    ev = json.loads(s)
                except Exception:
                    continue
                ev_type = ev.get("event")
                if ev_type == "init":
                    init_cid = ev.get("conversation_id") or conversation_id
                    worker.conversation_id = init_cid
                    if init_cid and on_init:
                        try:
                            on_init(init_cid)
                        except Exception:
                            pass
                    print(
                        f"[WarmPool] Spawned warm worker [{session_key}] PID={proc.pid} model={model} "
                        f"cid={str(init_cid)[:8]} in {time.time() - t0:.2f}s",
                        flush=True,
                    )
                    return worker
                if ev_type == "result":
                    res = ev.get("result") or {}
                    err_msg = res.get("error") or res.get("response") or "startup error"
                    worker.close()
                    raise RuntimeError(str(err_msg))

        worker.close()
        raise RuntimeError(f"AGY warm worker init timed out after {self.init_timeout_seconds}s")

    def prewarm_async(self, session_key, model, conversation_id, continue_session, account_profile, gemini_mtime, on_init=None):
        """Optional background pre-warm so even the very first message after boot/model-switch is instant."""
        def _bg():
            try:
                with self._lock:
                    existing = self._workers.get(session_key)
                    if existing and (existing.busy or existing.matches(model, conversation_id, account_profile, gemini_mtime)):
                        return
                    victims = self._enforce_lru_cap_unlocked(exclude_session=session_key)
                for v in victims:
                    v.close()
                w = self._spawn_worker(
                    session_key=session_key,
                    model=model,
                    conversation_id=conversation_id,
                    continue_session=continue_session,
                    account_profile=account_profile,
                    gemini_mtime=gemini_mtime,
                    on_init=on_init,
                )
                with self._lock:
                    cur = self._workers.get(session_key)
                    if cur is not None and cur.is_alive():
                        # Another turn already created one while we spawned
                        w.close()
                    else:
                        self._workers[session_key] = w
            except Exception as e:
                print(f"[WarmPool] Background prewarm skipped for [{session_key}]: {e}", flush=True)

        threading.Thread(target=_bg, daemon=True).start()

    def run_turn(
        self,
        prompt,
        session_key,
        model,
        conversation_id,
        continue_session,
        account_profile,
        gemini_mtime,
        turn,
        inactivity_timeout=600,
        tool_timeout=1800,
        max_timeout=1800,
        notify_tools=True,
        on_init=None,
        on_chunk=None,
        on_tool=None,
        flush_tools=None,
        on_stderr=None,
    ):
        """Execute one turn on a warm worker (reusing existing PID or spawning one).

        Returns dict:
          {
            "ok": bool,
            "reply": str,
            "is_quota": bool,
            "is_safety": bool,
            "is_model_dns": bool,
            "interrupted": bool,
            "fallback_needed": bool,
            "error": str,
            "reused": bool,
            "pid": int | None,
          }
        """
        for attempt in range(2):
            reused = False
            stale_to_close = []
            with self._lock:
                w = self._workers.get(session_key)
                require_fresh = (not conversation_id) and (not continue_session)
                if w is not None:
                    if (not w.busy) and (not require_fresh) and w.matches(model, conversation_id, account_profile, gemini_mtime):
                        w.busy = True
                        w.last_used = time.time()
                        reused = True
                    else:
                        self._workers.pop(session_key, None)
                        stale_to_close.append(w)
                        w = None
                if w is None:
                    stale_to_close.extend(self._enforce_lru_cap_unlocked(exclude_session=session_key))

            for old_w in stale_to_close:
                old_w.close()

            if turn and turn.is_interrupted.is_set():
                return {
                    "ok": False, "reply": "⚠️ Interrupted by new prompt",
                    "is_quota": False, "is_safety": False, "is_model_dns": False,
                    "interrupted": True, "fallback_needed": False, "error": "interrupted",
                    "reused": reused, "pid": None,
                }

            if w is None:
                try:
                    w = self._spawn_worker(
                        session_key=session_key,
                        model=model,
                        conversation_id=conversation_id,
                        continue_session=continue_session,
                        account_profile=account_profile,
                        gemini_mtime=gemini_mtime,
                        on_init=on_init,
                    )
                except Exception as spawn_err:
                    err_str = str(spawn_err)
                    is_q = is_real_quota_error(err_str)
                    is_dns = bool(MODEL_UNRECOGNIZED_RE.search(err_str))
                    print(f"[WarmPool] Spawn error for [{session_key}]: {err_str}", flush=True)
                    return {
                        "ok": False,
                        "reply": f"⚠️ Error en AGY: {err_str}",
                        "is_quota": is_q,
                        "is_safety": False,
                        "is_model_dns": is_dns,
                        "interrupted": False,
                        "fallback_needed": (not is_q and not is_dns),
                        "error": err_str,
                        "reused": False,
                        "pid": None,
                    }
                with self._lock:
                    w.busy = True
                    self._workers[session_key] = w
            else:
                print(
                    f"[WarmPool] Reusing warm worker [{session_key}] PID={w.pid} "
                    f"(turn #{w.turns_served + 1}, model={w.model})",
                    flush=True,
                )

            # Hook turn interruption to evict this worker cleanly without lock contention
            if turn is not None:
                turn.abort_callback = lambda sk=session_key: self.abort(sk, reason="turn interrupted")

            w.drain_stale_events()
            payload = json.dumps({"event": "user", "message": {"role": "user", "content": prompt}})
            try:
                w.proc.stdin.write(payload + "\n")
                w.proc.stdin.flush()
            except Exception as write_err:
                self.evict(session_key, reason=f"stdin write failed: {write_err}")
                if reused and attempt == 0:
                    # Stale warm pipe died while idle -> transparently retry once with a fresh worker!
                    continue
                return {
                    "ok": False,
                    "reply": f"⚠️ Error de pipe en AGY: {write_err}",
                    "is_quota": False,
                    "is_safety": False,
                    "is_model_dns": False,
                    "interrupted": False,
                    "fallback_needed": True,
                    "error": str(write_err),
                    "reused": reused,
                    "pid": w.pid,
                }

            start_time = time.time()
            last_activity = start_time
            tool_active = False
            tool_started = 0.0
            current_buffer = []
            sent_norm = []
            has_sent_any = False
            turn_stderr = []
            result_obj = None
            eof_broken = False

            try:
                while True:
                    if turn and turn.is_interrupted.is_set():
                        self.evict(session_key, reason="interrupted mid-stream")
                        return {
                            "ok": False, "reply": "⚠️ Interrupted by new prompt",
                            "is_quota": False, "is_safety": False, "is_model_dns": False,
                            "interrupted": True, "fallback_needed": False, "error": "interrupted",
                            "reused": reused, "pid": w.pid,
                        }

                    now = time.time()
                    if tool_active and (now - tool_started > tool_timeout):
                        self.evict(session_key, reason="tool timeout")
                        return {
                            "ok": False,
                            "reply": "⚠️ Timed out during tool execution",
                            "timeout_notice": f"⚠️ La herramienta de AGY superó {tool_timeout // 60} minutos y fue cancelada.",
                            "is_quota": False, "is_safety": False, "is_model_dns": False,
                            "interrupted": False, "fallback_needed": False, "error": "tool_timeout",
                            "reused": reused, "pid": w.pid,
                        }
                    elif (not tool_active) and (now - last_activity > inactivity_timeout):
                        self.evict(session_key, reason="inactivity timeout")
                        return {
                            "ok": False,
                            "reply": "⚠️ Timed out due to inactivity",
                            "timeout_notice": f"⚠️ AGY se congeló ({inactivity_timeout}s sin actividad) y fue cancelado.",
                            "is_quota": False, "is_safety": False, "is_model_dns": False,
                            "interrupted": False, "fallback_needed": False, "error": "inactivity_timeout",
                            "reused": reused, "pid": w.pid,
                        }
                    if now - start_time > max_timeout:
                        self.evict(session_key, reason="max timeout")
                        return {
                            "ok": False,
                            "reply": "⚠️ Exceeded max timeout",
                            "timeout_notice": f"⚠️ La tarea superó el tiempo máximo de {max_timeout // 60} minutos.",
                            "is_quota": False, "is_safety": False, "is_model_dns": False,
                            "interrupted": False, "fallback_needed": False, "error": "max_timeout",
                            "reused": reused, "pid": w.pid,
                        }

                    try:
                        etype, line = w.queue.get(timeout=0.25)
                    except queue.Empty:
                        if not w.is_alive() and w.queue.empty():
                            eof_broken = True
                            break
                        continue

                    last_activity = time.time()

                    if etype == "EOF":
                        eof_broken = True
                        break

                    if etype == "STDERR":
                        turn_stderr.append(line)
                        if on_stderr:
                            try:
                                on_stderr(line)
                            except Exception:
                                pass
                        continue

                    if etype == "STDOUT":
                        s = line.strip()
                        if not s:
                            continue
                        try:
                            data = json.loads(s)
                        except Exception:
                            continue

                        ev = data.get("event")
                        if ev == "init":
                            init_cid = data.get("conversation_id")
                            if init_cid:
                                w.conversation_id = init_cid
                                if on_init:
                                    try:
                                        on_init(init_cid)
                                    except Exception:
                                        pass
                        elif ev == "step_update":
                            step = data.get("step_update") or {}
                            step_type = step.get("step_type")
                            state = step.get("state")

                            if step_type == "agent_response":
                                delta = step.get("text_delta") or ""
                                if delta:
                                    current_buffer.append(delta)
                                    tool_active = False
                                if state == "DONE":
                                    chunk = "".join(current_buffer).strip()
                                    current_buffer = []
                                    chunk_norm = " ".join(chunk.split())
                                    if chunk_norm and chunk_norm not in sent_norm:
                                        sent_norm.append(chunk_norm)
                                        has_sent_any = True
                                        if on_chunk:
                                            on_chunk(chunk)
                            elif step_type == "tool" and notify_tools:
                                if state == "ACTIVE":
                                    tool_active = True
                                    tool_started = now
                                else:
                                    tool_active = False
                                tool_name = step.get("tool_name") or "herramienta"
                                tool_info = step.get("tool_info") or {}
                                params = tool_info.get("parameters") or {}
                                raw_hint = extract_tool_hint(params) or extract_tool_hint(tool_info)
                                if state == "ACTIVE" and on_tool:
                                    has_sent_any = True
                                    on_tool(tool_name, raw_hint)
                        elif ev == "result":
                            result_obj = data.get("result") or {}
                            res_cid = result_obj.get("conversation_id")
                            if res_cid and res_cid != w.conversation_id:
                                w.conversation_id = res_cid
                                if on_init:
                                    try:
                                        on_init(res_cid)
                                    except Exception:
                                        pass
                            break
            finally:
                with self._lock:
                    w.busy = False
                    w.last_used = time.time()

            if turn and turn.is_interrupted.is_set():
                self.evict(session_key, reason="interrupted post-loop")
                return {
                    "ok": False, "reply": "⚠️ Interrupted by new prompt",
                    "is_quota": False, "is_safety": False, "is_model_dns": False,
                    "interrupted": True, "fallback_needed": False, "error": "interrupted",
                    "reused": reused, "pid": w.pid,
                }

            if flush_tools:
                try:
                    flush_tools()
                except Exception:
                    pass

            # Unexpected EOF before any output on a reused worker -> respawn once!
            if eof_broken and result_obj is None:
                err_tail = "\n".join((turn_stderr or w.stderr_tail)[-5:])
                self.evict(session_key, reason="unexpected EOF")
                if reused and (not has_sent_any) and attempt == 0:
                    print(f"[WarmPool] Reused worker [{session_key}] hit EOF before output; retrying fresh...", flush=True)
                    continue
                is_q = is_real_quota_error(err_tail, turn_stderr)
                return {
                    "ok": False,
                    "reply": f"⚠️ Error en AGY: {err_tail or 'proceso cerrado inesperadamente'}",
                    "is_quota": is_q,
                    "is_safety": bool(SAFETY_ERROR_RE.search(err_tail)),
                    "is_model_dns": bool(MODEL_UNRECOGNIZED_RE.search(err_tail)),
                    "interrupted": False,
                    "fallback_needed": (not has_sent_any and not is_q),
                    "error": err_tail or "EOF",
                    "reused": reused,
                    "pid": w.pid,
                }

            # Flush any trailing buffered delta
            if current_buffer:
                leftover = "".join(current_buffer).strip()
                leftover_norm = " ".join(leftover.split())
                if leftover_norm and leftover_norm not in sent_norm:
                    sent_norm.append(leftover_norm)
                    if on_chunk:
                        on_chunk(leftover)

            res = result_obj or {}
            status = str(res.get("status") or "SUCCESS").upper()
            final_response = str(res.get("response") or "").strip()
            err_text = str(res.get("error") or "").strip()

            # Evaluate errors strictly on non-SUCCESS or explicit error field
            if status != "SUCCESS" or (err_text and not final_response):
                combined_err = " ".join([err_text] + turn_stderr)
                is_q = is_real_quota_error(err_text, turn_stderr)
                is_safety = bool(SAFETY_ERROR_RE.search(combined_err + " " + final_response))
                is_dns = bool(MODEL_UNRECOGNIZED_RE.search(combined_err))
                # Recycle worker on error/quota so next turn has clean state / new credentials
                self.evict(session_key, reason=f"turn status={status}")
                return {
                    "ok": False,
                    "reply": f"⚠️ Error en AGY: {err_text or status}",
                    "is_quota": is_q,
                    "is_safety": is_safety,
                    "is_model_dns": is_dns,
                    "interrupted": False,
                    "fallback_needed": False,
                    "error": err_text or status,
                    "reused": reused,
                    "pid": w.pid,
                }

            # Also check safety filter if empty response + safety message in stderr
            if not final_response and not sent_norm and SAFETY_ERROR_RE.search(" ".join(turn_stderr)):
                self.evict(session_key, reason="safety filter")
                return {
                    "ok": False,
                    "reply": "⚠️ Blocked by Gemini safety filters",
                    "is_quota": False,
                    "is_safety": True,
                    "is_model_dns": False,
                    "interrupted": False,
                    "fallback_needed": False,
                    "error": "safety_block",
                    "reused": reused,
                    "pid": w.pid,
                }

            w.turns_served += 1

            if final_response:
                final_norm = " ".join(final_response.split())
                if final_norm:
                    delta_norm = _final_delta(final_norm, sent_norm)
                    if delta_norm and delta_norm not in sent_norm:
                        sent_norm.append(delta_norm)
                        if on_chunk:
                            on_chunk(delta_norm)
                return {
                    "ok": True,
                    "reply": final_response,
                    "is_quota": False,
                    "is_safety": False,
                    "is_model_dns": False,
                    "interrupted": False,
                    "fallback_needed": False,
                    "error": "",
                    "reused": reused,
                    "pid": w.pid,
                }

            if not sent_norm and not has_sent_any:
                return {
                    "ok": True,
                    "reply": "(No output generated)",
                    "empty_notice": True,
                    "is_quota": False,
                    "is_safety": False,
                    "is_model_dns": False,
                    "interrupted": False,
                    "fallback_needed": False,
                    "error": "",
                    "reused": reused,
                    "pid": w.pid,
                }

            return {
                "ok": True,
                "reply": "OK",
                "is_quota": False,
                "is_safety": False,
                "is_model_dns": False,
                "interrupted": False,
                "fallback_needed": False,
                "error": "",
                "reused": reused,
                "pid": w.pid,
            }

        return {
            "ok": False,
            "reply": "⚠️ Warm worker retry exhausted",
            "is_quota": False,
            "is_safety": False,
            "is_model_dns": False,
            "interrupted": False,
            "fallback_needed": True,
            "error": "retry_exhausted",
            "reused": False,
            "pid": None,
        }
