import faulthandler
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import deque
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
import requests

try:
    import hermes_backend
except Exception:
    hermes_backend = None

try:
    import ssh_backend
except Exception as _ssh_err:
    print(f"[Bridge] Warning importing ssh_backend: {_ssh_err}", flush=True)
    ssh_backend = None

try:
    import warm_worker
except Exception as _ww_err:
    print(f"[Bridge] Warning importing warm_worker: {_ww_err}", flush=True)
    warm_worker = None

try:
    import send_file as send_file_tool
except Exception:
    send_file_tool = None

try:
    import waharness_backend
except Exception as _wah_err:
    print(f"[Bridge] Warning importing waharness_backend: {_wah_err}", flush=True)
    waharness_backend = None

# ── Local Extensions Hook (Optional private handlers; ignored by git) ──
try:
    import local_extensions
except Exception:
    local_extensions = None

import re
import sqlite3
import datetime
import shutil

import agy_accounts

# Reconfigure stdout/stderr for unbuffered UTF-8 on Windows
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    sys.stderr.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

# ==============================================================================
# Configuration & Environment Loading
# ==============================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
BRIDGE_START_TIME = time.time()
_restart_lock = threading.Lock()
_restart_in_progress = False
_account_cmd_inflight = set()
_crash_log_fh = None

def load_dotenv_file(dotenv_path):
    if not os.path.exists(dotenv_path):
        return
    try:
        with open(dotenv_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except Exception:
        pass

load_dotenv_file(os.path.join(BASE_DIR, ".env"))

PORT = int(os.environ.get("BRIDGE_PORT", "5055"))
PASSPHRASE = os.environ.get("BRIDGE_PASSPHRASE", "CHANGE_ME_PASSPHRASE")
INACTIVITY_TIMEOUT_SECONDS = int(os.environ.get("INACTIVITY_TIMEOUT_SECONDS", "600"))  # 10 minutes session lock
WAHA_URL = os.environ.get("WAHA_URL", "http://127.0.0.1:3001")
_WAHA_HTTP_SESSION = requests.Session()
WAHA_API_KEY = os.environ.get("WAHA_API_KEY", "YOUR_WAHA_API_KEY")
AGY_DIR = os.environ.get("AGY_DIR", r"C:\waha\agy-portable")
AGY_STREAMING_ENABLED = os.environ.get("AGY_STREAMING_ENABLED", "True").lower() == "true"
AGY_WARM_WORKER_ENABLED = os.environ.get("AGY_WARM_WORKER_ENABLED", "True").lower() == "true"
AGY_WARM_MAX_WORKERS = int(os.environ.get("AGY_WARM_MAX_WORKERS", "2"))
AGY_WARM_IDLE_TTL_SECONDS = int(os.environ.get("AGY_WARM_IDLE_TTL_SECONDS", "900"))
AGY_INACTIVITY_TIMEOUT_SECONDS = int(os.environ.get("AGY_INACTIVITY_TIMEOUT_SECONDS", "600"))
AGY_MAX_PROMPT_TIMEOUT_SECONDS = int(os.environ.get("AGY_MAX_PROMPT_TIMEOUT_SECONDS", "1800"))
AGY_TOOL_TIMEOUT_SECONDS = int(os.environ.get("AGY_TOOL_TIMEOUT_SECONDS", "1800"))
AGY_NOTIFY_TOOL_CALLS = os.environ.get("AGY_NOTIFY_TOOL_CALLS", "True").lower() == "true"

# ── Multi-agent routing (AGY primary, Hermes/DeepSeek fallback, SSH terminal) ──
DEFAULT_AGENT = os.environ.get("DEFAULT_AGENT", "agy").strip().lower() or "agy"
# Agent backends available to /switchagent (cycles in this order; ssh is owner-only).
# To add a new harness later:
#   1. Create <name>_backend.py with available() / run() / stop()
#   2. Add its id to AGENT_CYCLE
#   3. Add a dispatch branch in process_message (see HARNESS ARCHITECTURE note)
#   4. Extend /switchagent, /model and /status validation
AGENT_CYCLE = ["agy", "hermes", "ssh"]
AGENT_STATE_FILE = os.path.join(BASE_DIR, "agent_state.json")
AGY_COOLDOWN_DEFAULT_HOURS = int(os.environ.get("AGY_COOLDOWN_DEFAULT_HOURS", "24"))
HERMES_COOLDOWN_DEFAULT_MINUTES = int(os.environ.get("HERMES_COOLDOWN_DEFAULT_MINUTES", "30"))

# ── Multi-account support (Windows Credential Manager profiles) ──
# accounts.ps1 (shipped in the AGY-Portable repo under Windows/) snapshots and
# swaps the "gemini:antigravity" vault credential, which is what agy actually
# reads on Windows. The token file alone is ignored by the CLI there.
agy_accounts.configure(AGY_DIR)
ACCOUNTS_DIR = os.path.join(AGY_DIR, "data", "accounts")
AGY_ACCOUNTS_ENABLED = agy_accounts.available()
AGY_AUTO_ROTATE_ON_QUOTA = os.environ.get("AGY_AUTO_ROTATE_ON_QUOTA", "True").lower() == "true"
AGY_QUOTA_COOLDOWN_HOURS = int(os.environ.get("AGY_QUOTA_COOLDOWN_HOURS", "168"))

# DeepSeek models available to the Hermes backend (id, display label).
HERMES_MODELS = [
    ("deepseek-flash", "DeepSeek V4.1 Flash"),
    ("deepseek-v4-pro", "DeepSeek V4 Pro"),
]

# Thinking / reasoning effort levels exposed by the bridge (Hermes --reasoning).
REASONING_LEVELS = ["none", "low", "high", "max"]
PORTABLE_HOME = os.path.join(AGY_DIR, "data", "home")
PORTABLE_DATA = os.path.join(AGY_DIR, "data")
AGY_EXE = os.path.join(AGY_DIR, "Windows", "bin", "agy.exe")
AGY_DANGER_CMD = os.path.join(AGY_DIR, "Windows", "agy-danger.cmd")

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

SESSIONS_FILE = os.path.join(BASE_DIR, "authorized_sessions.json")
DOWNLOADS_DIR = os.path.join(BASE_DIR, "media", "downloads")
MODELS_CACHE_TTL = 3600  # 1 hour
DEFAULT_MODEL = "claude-sonnet-5-5-low"
# Note: AGY v1.6+ bakes effort levels directly into model IDs (-low/-medium/-high/-xhigh).
# Deprecated --effort flag is intentionally omitted for AGY calls.

# Bot signature prefixes to immediately discard from incoming webhooks
BOT_PREFIXES = (
    "🤖", "🔒", "🔓", "🟢", "⚠️", "🧹", "📋", "⏳", "⚙️", "🔄", "🔁",
    "💻", "🛑", "↪️", "💡", "ℹ️",
    "!WAH_STREAM:", "!WAH_TOOL_REQ:", "!WAH_DONE:", "!WAH_FILE:", "!WAH_ACK:",
    "!WTUN_RES:", "!WTUN_FILE:",
    "!CLI_STREAM:", "!CLI_TOOL_REQ:", "!CLI_DONE:",
)

# Self-account identifiers (loaded from .env + auto-populated via WAHA /api/sessions/default)
MY_ACCOUNTS = {
    acc.strip()
    for acc in os.environ.get("BRIDGE_MY_ACCOUNTS", "").split(",")
    if acc.strip()
}

# State tracking
active_sessions = {}                  # {session_key: last_active_timestamp}
session_locked = {}                   # {session_key: bool}
user_models = {}                      # {session_key: model_name}
chat_history = {}                     # {session_key: bool (has_history)}
session_targets = {}                  # {session_key: target_chat}
user_conversations = {}               # {session_key: {"id": str, "source": str, "title": str}}
last_listed_conversations = {}        # {session_key: [{"id": str, "title": str, "source": str}]}
conversation_browsing_state = {}      # {session_key: {"source": str, "page": int, "total_pages": int, "items": list, "awaiting_selection": bool, "ts": float}}
bot_sent_ids = deque(maxlen=1000)     # Avoid bot reply feedback loops (FIFO)
bot_sent_texts = deque(maxlen=500)    # Avoid bot reply loops by content match (FIFO)
processed_msg_ids = deque(maxlen=1000)# Deduplicate incoming webhook deliveries (FIFO)

# ── Multi-agent state, media batching and tool-note coalescing ──
agent_state = {"chats": {}, "backends": {}}
media_batches = {}        # chat -> {"items": [(body, sender_name, media_dict)], "timer": Timer}
pending_tool_notes = {}   # chat -> {"text", "count", "ts", "timer"}
last_agy_stderr = []      # tail of most recent AGY stderr lines (for quota detection)
running_chats = set()                 # Prevent concurrent overlapping runs for the same chat
cached_models = []                    # [(model_id, label), ...]
last_models_fetch = 0
lock = threading.RLock()              # Reentrant lock to prevent self-deadlock on nested calls

# Active Turn tracking for instant preemption and interruption
class ActiveTurn:
    def __init__(self, session_key, target_chat, prompt_text):
        self.session_key = session_key
        self.target_chat = target_chat
        self.prompt_text = prompt_text
        self.start_time = time.time()
        self.proc = None
        self.abort_callback = None
        self.typing_indicator = None
        self.is_interrupted = threading.Event()
        self.is_completed = threading.Event()
        self.lock = threading.Lock()

    def interrupt(self, reason="Interrupted by new prompt"):
        with self.lock:
            if self.is_completed.is_set():
                return
            self.is_interrupted.set()
            if self.typing_indicator:
                try:
                    self.typing_indicator.stop()
                except Exception:
                    pass
            if self.abort_callback:
                try:
                    self.abort_callback()
                except Exception:
                    pass
            if self.proc and self.proc.pid:
                kill_process_tree(self.proc.pid)

active_turns = {}  # {session_key: ActiveTurn}

def interrupt_active_turn(session_key, reason="Interrupted by user"):
    with lock:
        turn = active_turns.get(session_key)
        if turn and not turn.is_completed.is_set():
            turn.interrupt(reason=reason)
            return turn
    return None

def kill_process_tree(pid):
    """Forcefully kills a process and all its child processes on Windows."""
    if not pid:
        return
    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10
        )
    except Exception:
        pass

def fetch_dynamic_models(force_refresh=False):
    """Dynamically queries agy.exe models with UTF-8 decoding."""
    global cached_models, last_models_fetch
    now = time.time()
    with lock:
        if cached_models and (now - last_models_fetch < MODELS_CACHE_TTL) and not force_refresh:
            return list(cached_models)

    print("[Bridge] Querying dynamic models directly from AGY CLI...", flush=True)
    try:
        cmd = [AGY_EXE, "--dangerously-skip-permissions", "models"] if os.path.exists(AGY_EXE) else [AGY_DANGER_CMD, "models"]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            env=get_agy_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=20
        )
        found = []
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if "\t" in line:
                parts = line.split("\t", 1)
                m_id = parts[0].strip()
                m_label = parts[1].strip()
                if m_id and m_label:
                    found.append((m_id, m_label))

        if found:
            with lock:
                cached_models = found
                last_models_fetch = now
            print(f"[Bridge] Loaded {len(found)} live models from AGY CLI.", flush=True)
            return list(found)
    except Exception as e:
        print(f"[Bridge] Error fetching dynamic models from AGY: {e}", flush=True)

    with lock:
        if not cached_models:
            cached_models = [
                ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
                ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
                ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
                ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
                ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
            ]
        return list(cached_models)

def refresh_my_accounts(max_retries=6, retry_delay=3):
    global MY_ACCOUNTS
    for attempt in range(max_retries):
        try:
            r = requests.get(f"{WAHA_URL}/api/sessions/default", headers={"X-Api-Key": WAHA_API_KEY}, timeout=5)
            if r.status_code == 200:
                me = r.json().get("me", {})
                with lock:
                    if me.get("id"):
                        MY_ACCOUNTS.add(me["id"])
                    if me.get("lid"):
                        MY_ACCOUNTS.add(me["lid"])
                return
        except Exception as e:
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
            else:
                print(f"[Bridge] Error fetching my accounts after {max_retries} attempts: {e}", flush=True)

def is_owner_account(session_key, target_chat=None):
    """Returns True if the session_key or target_chat belongs to the bridge owner."""
    if session_key == "self":
        return True
    with lock:
        if session_key in MY_ACCOUNTS:
            return True
        if target_chat and target_chat in MY_ACCOUNTS:
            return True
    return False

def canonical_chat_id(cid):
    if cid in MY_ACCOUNTS:
        return "self"
    return cid

def get_target_chat_for_session(session_key):
    with lock:
        target = session_targets.get(session_key)
        if not target and session_key == "self":
            target = next((acc for acc in MY_ACCOUNTS if acc.endswith("@c.us")), None) or next(iter(MY_ACCOUNTS), None)
        elif not target:
            target = session_key
        return target

def load_sessions():
    global active_sessions, user_models, chat_history, session_targets, user_conversations, session_locked
    if os.path.exists(SESSIONS_FILE):
        try:
            with open(SESSIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            with lock:
                if "sessions" in data:
                    active_sessions = {k: float(v) for k, v in data.get("sessions", {}).items()}
                    user_models = data.get("models", {})
                    chat_history = data.get("history", {})
                    session_targets = data.get("targets", {})
                    user_conversations = data.get("conversations", {})
                    session_locked = data.get("locked", {})
                else:
                    active_sessions = {k: float(v) for k, v in data.items()}
                print(f"[Bridge] Loaded {len(active_sessions)} saved sessions.", flush=True)
        except Exception as e:
            print(f"[Bridge] Warning loading sessions: {e}", flush=True)

    with lock:
        if "self" not in session_targets:
            session_targets["self"] = next((acc for acc in MY_ACCOUNTS if acc.endswith("@c.us")), None) or next(iter(MY_ACCOUNTS), None)
    save_sessions()

def save_sessions():
    try:
        with lock:
            payload = {
                "sessions": dict(active_sessions),
                "models": dict(user_models),
                "history": dict(chat_history),
                "targets": dict(session_targets),
                "conversations": dict(user_conversations),
                "locked": dict(session_locked),
            }
        with open(SESSIONS_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
    except Exception as e:
        print(f"[Bridge] Warning saving sessions: {e}", flush=True)


# ══════════════════════════════════════════════════════════════════
#  MULTI-AGENT ROUTING (AGY ↔ HERMES) AND RELATED HELPERS
# ══════════════════════════════════════════════════════════════════

def load_agent_state():
    global agent_state
    try:
        if os.path.exists(AGENT_STATE_FILE):
            with open(AGENT_STATE_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                agent_state = loaded
    except Exception as e:
        print(f"[Bridge] Warning loading agent state: {e}", flush=True)
    agent_state.setdefault("chats", {})
    agent_state.setdefault("backends", {})
    # Migrate legacy single reasoning value into the per-model map.
    for _key, chat in agent_state["chats"].items():
        if not isinstance(chat, dict):
            continue
        if chat.get("hermes_reasoning") and not chat.get("hermes_reasoning_by_model"):
            m = chat.get("hermes_model") or os.environ.get("HERMES_MODEL", "") or "deepseek-flash"
            chat["hermes_reasoning_by_model"] = {m: chat["hermes_reasoning"]}


def save_agent_state():
    try:
        tmp_path = AGENT_STATE_FILE + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(agent_state, f, indent=2)
        os.replace(tmp_path, AGENT_STATE_FILE)
    except Exception as e:
        print(f"[Bridge] Warning saving agent state: {e}", flush=True)


def get_chat_agent(session_key):
    with lock:
        chat = agent_state["chats"].setdefault(session_key, {})
        chat.setdefault("pinned", None)
        chat.setdefault("generation", 1)
        return dict(chat)


def backend_on_cooldown(name):
    cd = agent_state["backends"].get(name, {}).get("cooldown_until", 0) or 0
    return time.time() < cd


def set_backend_cooldown(name, seconds):
    with lock:
        entry = agent_state["backends"].setdefault(name, {})
        entry["cooldown_until"] = time.time() + seconds
        save_agent_state()


def account_cooldown_remaining(name, bucket=None):
    with lock:
        entry = agent_state.setdefault("accounts", {}).get(name, {}) or {}
        if bucket:
            cd = (entry.get("buckets") or {}).get(bucket, 0) or 0
        else:
            bvals = list((entry.get("buckets") or {}).values())
            cd = max([entry.get("cooldown_until", 0) or 0] + [v or 0 for v in bvals])
    return max(0, int(cd - time.time()))


def set_account_cooldown(name, seconds, bucket="gemini"):
    with lock:
        accts = agent_state.setdefault("accounts", {})
        entry = accts.setdefault(name, {})
        entry.setdefault("buckets", {})[bucket] = time.time() + seconds
        save_agent_state()


def accounts_auto_enabled():
    with lock:
        return bool(agent_state.get("accounts_auto", AGY_AUTO_ROTATE_ON_QUOTA))


def set_accounts_auto(enabled):
    with lock:
        agent_state["accounts_auto"] = bool(enabled)
        save_agent_state()


def parse_reset_seconds(text):
    """Parse quota reset duration ONLY when explicit reset/retry wording is present."""
    s = str(text or "")
    m = re.search(r"(?:resets?|try\s+again|retry|available)\s+in\s+(\d+)\s*h\s*(\d+)\s*m", s, re.IGNORECASE)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60
    m = re.search(r"(?:resets?|try\s+again|retry|available)\s+in\s+(\d+)\s*(?:h|hr|hour)s?", s, re.IGNORECASE)
    if m:
        return int(m.group(1)) * 3600
    m = re.search(r"(?:resets?|try\s+again|retry|available)\s+in\s+(\d+)\s*(?:m|min|minute)s?", s, re.IGNORECASE)
    if m:
        return int(m.group(1)) * 60
    return None


def agy_quota_hit(reply_text, is_error=False):
    """Return True ONLY when an actual CLI error / stderr indicates quota exhaustion.
    Never trigger on normal successful assistant text that happens to mention numbers."""
    txt = str(reply_text or "").strip()
    looks_like_cli_error = is_error or txt.startswith("⚠️ Error") or txt.startswith("AGY Error:")
    err_candidate = txt if looks_like_cli_error else ""
    if warm_worker is not None:
        return warm_worker.is_real_quota_error(err_candidate, last_agy_stderr)
    blob = " ".join([err_candidate] + list(last_agy_stderr[-8:])).strip()
    if not blob:
        return False
    return bool(re.search(r"RESOURCE_EXHAUSTED|Individual quota reached|quota\s+exceeded|rateLimitExceeded|\bHTTP\s*429\b", blob, re.IGNORECASE))


# Instantiate persistent warm AGY worker pool (eliminates 2-3.5s cold start per turn)
warm_pool = None
if warm_worker is not None and AGY_WARM_WORKER_ENABLED and os.path.exists(AGY_EXE):
    warm_pool = warm_worker.WarmWorkerPool(
        agy_exe=AGY_EXE,
        base_dir=BASE_DIR,
        env_fn=get_agy_env,
        max_workers=AGY_WARM_MAX_WORKERS,
        idle_ttl_seconds=AGY_WARM_IDLE_TTL_SECONDS,
    )


def evict_warm_worker(session_key, reason=""):
    if warm_pool is not None:
        try:
            warm_pool.evict(session_key, reason=reason)
        except Exception:
            pass


def evict_all_warm_workers(reason=""):
    if warm_pool is not None:
        try:
            warm_pool.evict_all(reason=reason)
        except Exception:
            pass


def _current_account_profile_name():
    if not AGY_ACCOUNTS_ENABLED:
        return ""
    try:
        cur, _ = agy_accounts.current_account()
        return (cur or {}).get("profile") or (cur or {}).get("email") or ""
    except Exception:
        return ""


def _gemini_md_mtime():
    try:
        return os.path.getmtime(GEMINI_MD_PATH) if os.path.exists(GEMINI_MD_PATH) else 0.0
    except Exception:
        return 0.0


def _bind_init_conversation(session_key, init_cid):
    if not init_cid or not session_key:
        return
    with lock:
        curr = user_conversations.get(session_key)
        if not curr:
            user_conversations[session_key] = {
                "id": init_cid,
                "source": "agy",
                "title": "Active Session",
            }
            save_sessions()
        elif curr.get("id") != init_cid:
            curr["id"] = init_cid
            save_sessions()


def prewarm_session_worker(session_key):
    """Pre-warm AGY worker in background for an AGY-pinned session."""
    if warm_pool is None or not AGY_STREAMING_ENABLED:
        return
    agent_name, _ = resolve_agent(session_key)
    if agent_name != "agy":
        return
    sync_gemini_md()
    with lock:
        model = user_models.get(session_key, DEFAULT_MODEL)
        bound_conv = user_conversations.get(session_key)
        conv_id = bound_conv.get("id") if bound_conv else None
        cont = chat_history.get(session_key, False)
    if conv_id:
        try:
            ensure_conversation_available(conv_id, source=(bound_conv or {}).get("source", "agy"))
        except Exception:
            pass
    warm_pool.prewarm_async(
        session_key=session_key,
        model=model,
        conversation_id=conv_id,
        continue_session=cont,
        account_profile=_current_account_profile_name(),
        gemini_mtime=_gemini_md_mtime(),
        on_init=lambda cid, sk=session_key: _bind_init_conversation(sk, cid),
    )


def ssh_available():
    if ssh_backend is None:
        return False, "ssh backend module missing"
    return ssh_backend.available()


def hermes_available():
    if hermes_backend is None:
        return False, "hermes backend module missing"
    return hermes_backend.available()


# ══════════════════════════════════════════════════════════════════
#  CONVERSATION MANAGEMENT (AGY, CLI, OTHER/IDE)
# ══════════════════════════════════════════════════════════════════
PORTABLE_GEMINI_CLI_DIR = os.path.join(PORTABLE_HOME, ".gemini", "antigravity-cli")
HOST_USER_DIR = os.environ.get("USERPROFILE", r"C:\Users\T450")
HOST_GEMINI_CLI_DIR = os.path.join(HOST_USER_DIR, ".gemini", "antigravity-cli")
HOST_GEMINI_IDE_DIR = os.path.join(HOST_USER_DIR, ".gemini", "antigravity")

CONVERSATION_SOURCES = {
    "agy": {
        "label": "AGY (Bridge)",
        "db": os.path.join(PORTABLE_GEMINI_CLI_DIR, "conversation_summaries.db"),
        "conversations_dir": os.path.join(PORTABLE_GEMINI_CLI_DIR, "conversations"),
        "brain_dir": os.path.join(PORTABLE_GEMINI_CLI_DIR, "brain"),
    },
    "cli": {
        "label": "Host CLI",
        "db": os.path.join(HOST_GEMINI_CLI_DIR, "conversation_summaries.db"),
        "conversations_dir": os.path.join(HOST_GEMINI_CLI_DIR, "conversations"),
        "brain_dir": os.path.join(HOST_GEMINI_CLI_DIR, "brain"),
    },
    "other": {
        "label": "Antigravity IDE / Desktop",
        "db": os.path.join(HOST_GEMINI_IDE_DIR, "conversation_summaries.db"),
        "conversations_dir": os.path.join(HOST_GEMINI_IDE_DIR, "conversations"),
        "brain_dir": os.path.join(HOST_GEMINI_IDE_DIR, "brain"),
    },
}

def format_conv_timestamp(ts_str):
    if not ts_str:
        return "Unknown date"
    try:
        clean_ts = ts_str.split("+")[0].split(".")[0].strip()
        dt = datetime.datetime.fromisoformat(clean_ts)
        now = datetime.datetime.now()
        if dt.date() == now.date():
            return "Today, " + dt.strftime("%I:%M %p")
        elif dt.date() == (now.date() - datetime.timedelta(days=1)):
            return "Yesterday, " + dt.strftime("%I:%M %p")
        return dt.strftime("%b %d, %I:%M %p")
    except Exception:
        return str(ts_str)[:16]

def count_conversations(source="agy"):
    src_cfg = CONVERSATION_SOURCES.get(source)
    if not src_cfg or not os.path.exists(src_cfg["db"]):
        return 0
    db_path = src_cfg["db"]
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cursor = conn.cursor()
        count = cursor.execute("SELECT COUNT(*) FROM conversation_summaries").fetchone()[0]
        conn.close()
        return count
    except Exception as e:
        print(f"[Bridge] Error counting conversations from {source}: {e}", flush=True)
        return 0

def fetch_conversations(source="agy", limit=10, offset=0):
    src_cfg = CONVERSATION_SOURCES.get(source)
    if not src_cfg or not os.path.exists(src_cfg["db"]):
        return []
    db_path = src_cfg["db"]
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        cursor = conn.cursor()
        rows = cursor.execute('''
            SELECT conversation_id, title, preview, last_modified_time, step_count
            FROM conversation_summaries
            ORDER BY last_modified_time DESC
            LIMIT ? OFFSET ?
        ''', (limit, offset)).fetchall()
        conn.close()
        results = []
        for r in rows:
            cid, title, preview, mtime, steps = r
            clean_title = (title or "").strip()
            clean_prev = (preview or "").strip()
            display_title = clean_title or (clean_prev[:40] + "..." if len(clean_prev) > 40 else clean_prev) or "Untitled Conversation"
            results.append({
                "id": cid,
                "title": display_title,
                "preview": clean_prev,
                "modified": mtime,
                "steps": steps or 0,
                "source": source
            })
        return results
    except Exception as e:
        print(f"[Bridge] Error reading conversations from {source} ({db_path}): {e}", flush=True)
        return []

def ensure_conversation_available(conv_id, source="agy"):
    """
    Ensure the conversation .db and brain folder are available in the portable
    AGY environment so agy.exe can resume it.
    """
    dest_convs = CONVERSATION_SOURCES["agy"]["conversations_dir"]
    dest_brain = CONVERSATION_SOURCES["agy"]["brain_dir"]
    os.makedirs(dest_convs, exist_ok=True)
    os.makedirs(dest_brain, exist_ok=True)

    dest_db_path = os.path.join(dest_convs, f"{conv_id}.db")

    if not os.path.exists(dest_db_path):
        candidate_dirs = [
            CONVERSATION_SOURCES["other"]["conversations_dir"],
            CONVERSATION_SOURCES["cli"]["conversations_dir"],
        ]
        for cdir in candidate_dirs:
            src_db = os.path.join(cdir, f"{conv_id}.db")
            if os.path.exists(src_db):
                try:
                    shutil.copyfile(src_db, dest_db_path)
                    print(f"[Bridge] Copied conversation {conv_id}.db from {cdir} to portable AGY", flush=True)
                    break
                except Exception as e:
                    print(f"[Bridge] Failed copying conversation {conv_id}.db: {e}", flush=True)

    dest_brain_path = os.path.join(dest_brain, conv_id)
    if not os.path.exists(dest_brain_path):
        brain_candidates = [
            os.path.join(CONVERSATION_SOURCES["other"]["brain_dir"], conv_id),
            os.path.join(CONVERSATION_SOURCES["cli"]["brain_dir"], conv_id),
        ]
        for bsrc in brain_candidates:
            if os.path.exists(bsrc):
                try:
                    shutil.copytree(bsrc, dest_brain_path)
                    print(f"[Bridge] Copied brain folder for {conv_id} from {bsrc} to portable AGY", flush=True)
                    break
                except Exception as e:
                    print(f"[Bridge] Failed copying brain folder {conv_id}: {e}", flush=True)

def format_conversation_list_message(session_key, source="agy", page=1, page_size=10):
    cfg = CONVERSATION_SOURCES.get(source, CONVERSATION_SOURCES["agy"])
    total_count = count_conversations(source=source)
    total_pages = max(1, (total_count + page_size - 1) // page_size) if total_count > 0 else 1
    page = max(1, min(page, total_pages))
    offset = (page - 1) * page_size
    items = fetch_conversations(source=source, limit=page_size, offset=offset)

    with lock:
        last_listed_conversations[session_key] = items
        conversation_browsing_state[session_key] = {
            "source": source,
            "page": page,
            "total_pages": total_pages,
            "page_size": page_size,
            "total_count": total_count,
            "items": items,
            "awaiting_selection": True,
            "ts": time.time(),
        }
        bound_conv = user_conversations.get(session_key)

    active_header = ""
    if bound_conv:
        b_title = bound_conv.get("title", "Untitled")
        b_src = bound_conv.get("source", "agy").upper()
        active_header = f"👉 *Active:* {b_title} _[{b_src}]_\n\n"
    else:
        active_header = "👉 *Active:* _(None - next prompt creates default)_\n\n"

    cmd_prefix = "conversation" if source == "agy" else f"conversation-{source}"

    if not items:
        return (
            f"🗂️ *{cfg['label']} Conversations:*\n\n"
            f"{active_header}"
            f"_(No previous conversations found in this database)_\n\n"
            f"Commands: `/conversation`, `/conversation-cli`, `/conversation-other`"
        )

    page_info = f" • *Page {page} of {total_pages}* ({total_count} total)" if total_count > 0 else ""
    lines = [f"🗂️ *{cfg['label']} Conversations*{page_info}:", "", active_header]
    for idx, it in enumerate(items, 1):
        is_cur = " 👈 *[ACTIVE]*" if (bound_conv and bound_conv.get("id") == it["id"]) else ""
        lines.append(f"*{idx}.* {it['title']}{is_cur}")

    lines.append("")
    lines.append(f"🎯 *Select:* Reply `1-{len(items)}` or `/{cmd_prefix} <1-{len(items)}>`")

    # Pagination helpers
    nav_parts = []
    if page < total_pages:
        nav_parts.append(f"`/{cmd_prefix} next` (or `next`)")
    if page > 1:
        nav_parts.append(f"`/{cmd_prefix} prev` (or `prev`)")
    if total_pages > 1:
        nav_parts.append(f"`/{cmd_prefix} p <1-{total_pages}>`")
    if nav_parts:
        lines.append("📄 *Pages:* " + " • ".join(nav_parts))

    # Sources
    other_sources = []
    if source != "agy":
        other_sources.append("`/conversation` (AGY)")
    if source != "cli":
        other_sources.append("`/conversation-cli` (CLI)")
    if source != "other":
        other_sources.append("`/conversation-other` (IDE)")
    lines.append("🔄 *Sources:* " + " • ".join(other_sources))
    lines.append("🧹 *Actions:* `/conversation new` • `/conversation info`")

    return "\n".join(lines)

def switch_to_conversation(target_chat, session_key, matched):
    conv_id = matched["id"]
    conv_title = matched["title"]
    match_source = matched.get("source", "agy")

    ensure_conversation_available(conv_id, source=match_source)
    interrupt_active_turn(session_key, reason="Conversation switched by user")

    agent_name, _ = resolve_agent(session_key)
    switched_agent_note = ""
    if agent_name != "agy":
        with lock:
            agent_state["chats"].setdefault(session_key, {})["pinned"] = "agy"
            save_agent_state()
        switched_agent_note = "\n*(Also switched active agent to AGY)*"

    evict_warm_worker(session_key, reason="conversation switched")
    with lock:
        user_conversations[session_key] = {
            "id": conv_id,
            "source": match_source,
            "title": conv_title
        }
        chat_history[session_key] = True
        save_sessions()

    src_label = CONVERSATION_SOURCES.get(match_source, {}).get("label", match_source.upper())
    send_whatsapp_message(
        target_chat,
        f"🔄 *Switched to Conversation!*\n\n"
        f"• *Title:* {conv_title}\n"
        f"• *ID:* `{conv_id}`\n"
        f"• *Source:* {src_label}{switched_agent_note}\n\n"
        f"Your next prompt will continue directly inside this conversation context.\n"
        f"Send `/conversation info` for details or `/clear` to start fresh."
    )

def try_handle_conversation_selector(target_chat, session_key, raw_text):
    """
    If the user was just looking at a conversation list (within 5 minutes),
    intercept raw number selectors (e.g. '1', '2', '#3', 'select 2', 'next', 'prev')
    so they don't have to type long /slash commands on their phone.
    Returns True if handled, False otherwise.
    """
    text_clean = raw_text.strip()
    if not text_clean or text_clean.startswith("/"):
        return False

    with lock:
        browse = conversation_browsing_state.get(session_key)
        if not browse or not browse.get("awaiting_selection"):
            return False
        if time.time() - browse.get("ts", 0) > 300:
            browse["awaiting_selection"] = False
            return False

        source = browse.get("source", "agy")
        page = browse.get("page", 1)
        total_pages = browse.get("total_pages", 1)
        items = browse.get("items", [])

    lower_text = text_clean.lower()

    # Paging selectors
    if lower_text in ["next", "n", "siguiente"]:
        if page < total_pages:
            reply = format_conversation_list_message(session_key, source=source, page=page + 1)
            send_whatsapp_message(target_chat, reply)
        else:
            send_whatsapp_message(target_chat, f"ℹ️ You are already on the last page ({total_pages}).")
        return True

    if lower_text in ["prev", "previous", "p", "back", "anterior"]:
        if page > 1:
            reply = format_conversation_list_message(session_key, source=source, page=page - 1)
            send_whatsapp_message(target_chat, reply)
        else:
            send_whatsapp_message(target_chat, "ℹ️ You are already on the first page.")
        return True

    if lower_text.startswith(("page ", "p ")) or (lower_text.startswith("p") and lower_text[1:].isdigit()):
        p_arg = lower_text.split()[-1].lstrip("p")
        if p_arg.isdigit():
            target_p = int(p_arg)
            reply = format_conversation_list_message(session_key, source=source, page=target_p)
            send_whatsapp_message(target_chat, reply)
            return True

    # Item selectors: "1", "#1", "select 1", "sel 1", "choose 1"
    sel_arg = ""
    if text_clean.isdigit():
        sel_arg = text_clean
    elif text_clean.startswith("#") and text_clean[1:].isdigit():
        sel_arg = text_clean[1:]
    elif lower_text.startswith(("select ", "sel ", "choose ", "pick ")):
        tokens = text_clean.split(maxsplit=1)
        if len(tokens) > 1:
            sel_arg = tokens[1].strip()

    if sel_arg and sel_arg.isdigit():
        idx = int(sel_arg) - 1
        if 0 <= idx < len(items):
            with lock:
                browse["awaiting_selection"] = False
            switch_to_conversation(target_chat, session_key, items[idx])
            return True

    # Normal text prompt -> dismiss selector mode and proceed to agent
    with lock:
        browse["awaiting_selection"] = False
    return False

def handle_conversation_command(target_chat, session_key, raw_text):
    text_clean = raw_text.strip()
    cmd_token = text_clean.split(maxsplit=1)[0].lower()
    arg = text_clean.split(maxsplit=1)[1].strip() if " " in text_clean else ""

    # Parse hyphenated subactions: e.g. /conversation-new, /conv-new, /conversation-clear, /conv-info, /conversation-next
    if "-" in cmd_token:
        pfx, subaction = cmd_token.split("-", 1)
        if subaction in ["new", "clear", "reset", "info", "current", "status", "next", "prev", "previous", "n", "p"]:
            arg = subaction + (" " + arg if arg else "")
            cmd_token = pfx

    if cmd_token in ["/conversation-cli", "/conv-cli", "/conversations-cli"]:
        source = "cli"
    elif cmd_token in ["/conversation-other", "/conv-other", "/conversations-other", "/conversation-ide", "/conv-ide", "/conversations-ide"]:
        source = "other"
    elif cmd_token in ["/conversation-agy", "/conv-agy", "/conversations-agy"]:
        source = "agy"
    else:
        if arg.lower() == "cli" or arg.lower().startswith("cli "):
            source = "cli"
            arg = arg[3:].strip()
        elif arg.lower() in ["other", "ide", "desktop"] or arg.lower().startswith(("other ", "ide ", "desktop ")):
            source = "other"
            tokens = arg.split(maxsplit=1)
            arg = tokens[1].strip() if len(tokens) > 1 else ""
        elif arg.lower() == "agy" or arg.lower().startswith("agy "):
            source = "agy"
            arg = arg[3:].strip()
        else:
            source = "agy"

    if arg.lower() in ["new", "clear", "reset"]:
        interrupt_active_turn(session_key, reason="Conversation unbound by user")
        evict_warm_worker(session_key, reason="conversation unbound")
        with lock:
            user_conversations.pop(session_key, None)
            chat_history[session_key] = False
            conversation_browsing_state.pop(session_key, None)
            save_sessions()
        send_whatsapp_message(
            target_chat,
            "🧹 *Conversation Unbound*\nStarted a fresh session context. Your next message will create a new AGY conversation."
        )
        return

    if arg.lower() in ["info", "current", "status"]:
        with lock:
            bound_conv = user_conversations.get(session_key)
            active_model = user_models.get(session_key, DEFAULT_MODEL)
            has_hist = chat_history.get(session_key, False)
        if not bound_conv:
            send_whatsapp_message(
                target_chat,
                "ℹ️ *No Specific Conversation Bound*\n"
                f"• Context Active: {'Yes (continuing previous)' if has_hist else 'No (fresh turn)'}\n"
                f"• Active Model: `{active_model}`\n\n"
                "Send `/conversation` to view recent conversations and select one."
            )
            return

        cid = bound_conv.get("id")
        c_src = bound_conv.get("source", "agy")
        c_title = bound_conv.get("title", "Untitled")
        cfg = CONVERSATION_SOURCES.get(c_src, CONVERSATION_SOURCES["agy"])
        send_whatsapp_message(
            target_chat,
            f"ℹ️ *Active Conversation Details:*\n\n"
            f"• *Title:* {c_title}\n"
            f"• *ID:* `{cid}`\n"
            f"• *Source:* {cfg['label']}\n"
            f"• *Model:* `{active_model}`\n"
            f"• *Context Status:* {'Active (continuing)' if has_hist else 'Fresh'}\n\n"
            f"Send `/conversation new` to start fresh or `/conversation` to switch."
        )
        return

    # Pagination navigation: next, prev, page <N>, p <N>, p<N>
    arg_lower = arg.lower()
    with lock:
        browse = conversation_browsing_state.get(session_key, {})
        curr_page = browse.get("page", 1) if browse.get("source") == source else 1
        total_p = browse.get("total_pages", 1)

    if arg_lower in ["next", "n", "siguiente"]:
        reply = format_conversation_list_message(session_key, source=source, page=curr_page + 1)
        send_whatsapp_message(target_chat, reply)
        return

    if arg_lower in ["prev", "previous", "p", "back", "anterior"]:
        reply = format_conversation_list_message(session_key, source=source, page=max(1, curr_page - 1))
        send_whatsapp_message(target_chat, reply)
        return

    if arg_lower.startswith(("page ", "p ")) or (arg_lower.startswith("p") and arg_lower[1:].isdigit()):
        tokens = arg_lower.split()
        p_str = tokens[-1].lstrip("p")
        if p_str.isdigit():
            target_page = int(p_str)
            reply = format_conversation_list_message(session_key, source=source, page=target_page)
            send_whatsapp_message(target_chat, reply)
            return

    # Strip selector keywords: "select 3", "choose 3", "pick 3"
    if arg_lower.startswith(("select ", "choose ", "pick ", "sel ")):
        tokens = arg.split(maxsplit=1)
        arg = tokens[1].strip() if len(tokens) > 1 else ""

    if not arg:
        reply = format_conversation_list_message(session_key, source=source, page=1)
        send_whatsapp_message(target_chat, reply)
        return

    matched = None
    with lock:
        cached_items = last_listed_conversations.get(session_key, [])

    if arg.isdigit():
        idx = int(arg) - 1
        if 0 <= idx < len(cached_items):
            matched = cached_items[idx]
        else:
            fresh_items = fetch_conversations(source=source, limit=max(idx + 1, 10))
            if 0 <= idx < len(fresh_items):
                matched = fresh_items[idx]

    if not matched:
        search_sources = [source] + [s for s in CONVERSATION_SOURCES if s != source]
        for src_key in search_sources:
            pool = fetch_conversations(source=src_key, limit=50)
            for it in pool:
                if it["id"].lower() == arg.lower():
                    matched = it
                    break
            if matched:
                break
            for it in pool:
                if it["id"].lower().startswith(arg.lower()):
                    matched = it
                    break
            if matched:
                break
            if len(arg) >= 4:
                for it in pool:
                    if arg.lower() in it["title"].lower():
                        matched = it
                        break
            if matched:
                break

    if not matched:
        cmd_pfx = "conversation" if source == "agy" else f"conversation-{source}"
        send_whatsapp_message(
            target_chat,
            f"⚠️ *Conversation not found:* `{arg}`\n"
            f"Send `/{cmd_pfx}` to see conversations with selection numbers."
        )
        return

    with lock:
        if session_key in conversation_browsing_state:
            conversation_browsing_state[session_key]["awaiting_selection"] = False

    switch_to_conversation(target_chat, session_key, matched)


# ══════════════════════════════════════════════════════════════════
#  HARNESS ARCHITECTURE
# ══════════════════════════════════════════════════════════════════
# The bridge is intentionally backend-agnostic. Each "agent" is a harness
# exposing a tiny interface:
#
#   available() -> (bool, reason)
#   run(prompt, chat_key, generation, model=None, reasoning=None,
#       on_event=None, on_log=None) -> {text, error, code, session}
#   stop(chat_key, generation)
#
# Current backends:
#   - agy    : local AGY CLI (streamed), implemented in this file
#   - hermes : headless Hermes Agent CLI + DeepSeek, hermes_backend.py
#
# To add another harness later (OpenCode, Goose, Crush, ...):
#   1. Create `<name>_backend.py` with the interface above.
#   2. Import it next to hermes_backend at the top of this file.
#   3. Append its id to AGENT_CYCLE (below) and to the validation lists
#      used by /switchagent and the /model handler.
#   4. Add an `elif agent_name == "<name>":` branch in the turn dispatch
#      inside process_message (search for: agent_name == "hermes").
#   5. Extend /status and /model formatting with its models/reasoning.
#   6. Document new env vars in .env and README.
#
# Per-chat state (agent_state.json):
#   chats[<key>] = {
#     "pinned": "agy" | "hermes",              # active agent (no auto routing)
#     "generation": 1,                         # bump on /clear
#     "hermes_model": "deepseek-v4-pro",
#     "hermes_reasoning_by_model": {"deepseek-flash": "high", ...}
#   }
# ══════════════════════════════════════════════════════════════════


def allowed_agent_cycle(session_key, target_chat=None):
    """External non-owner sessions NEVER get access to SSH mode."""
    if is_owner_account(session_key, target_chat):
        return list(AGENT_CYCLE)
    return [a for a in AGENT_CYCLE if a != "ssh"]


def resolve_agent(session_key, target_chat=None):
    """Return the active agent for this chat (manual selection, owner-gated SSH)."""
    allowed = allowed_agent_cycle(session_key, target_chat)
    chat = get_chat_agent(session_key)
    pinned = chat.get("pinned")
    if pinned in allowed:
        return pinned, "active"
    return (DEFAULT_AGENT if DEFAULT_AGENT in allowed else allowed[0]), "active"


def get_ssh_host(session_key):
    chat = get_chat_agent(session_key)
    return (chat.get("ssh_host") or "t450").strip()


def get_ssh_cwd_map(session_key):
    chat = get_chat_agent(session_key)
    m = chat.get("ssh_cwd_by_host")
    return dict(m) if isinstance(m, dict) else {}


def get_ssh_cwd(session_key, host_id=None):
    hid = (host_id or get_ssh_host(session_key)).strip()
    cwd_map = get_ssh_cwd_map(session_key)
    if hid in cwd_map and cwd_map[hid]:
        return cwd_map[hid]
    if ssh_backend is not None:
        spec = ssh_backend.resolve_host_spec(hid)
        return spec.get("default_cwd") or ""
    return BASE_DIR if hid.lower() == "t450" else ""


def set_ssh_host(session_key, host_id):
    with lock:
        chat = agent_state["chats"].setdefault(session_key, {})
        chat["ssh_host"] = host_id.strip()
        save_agent_state()


def set_ssh_cwd(session_key, host_id, new_cwd):
    if not new_cwd:
        return
    with lock:
        chat = agent_state["chats"].setdefault(session_key, {})
        m = chat.setdefault("ssh_cwd_by_host", {})
        m[host_id.strip()] = new_cwd
        save_agent_state()


def reset_ssh_cwd(session_key, host_id=None):
    hid = (host_id or get_ssh_host(session_key)).strip()
    with lock:
        chat = agent_state["chats"].setdefault(session_key, {})
        m = chat.setdefault("ssh_cwd_by_host", {})
        m.pop(hid, None)
        save_agent_state()


def _agent_label(agent_name, session_key=None):
    if agent_name == "agy":
        return "AGY"
    if agent_name == "hermes":
        return "Hermes (DeepSeek)"
    if agent_name == "ssh":
        h = get_ssh_host(session_key) if session_key else "t450"
        c = (get_ssh_cwd(session_key, h) if session_key else "") or "~"
        return f"SSH [{h} · {c}]"
    return agent_name


def _agent_status_lines(session_key, target_chat=None):
    allowed = allowed_agent_cycle(session_key, target_chat)
    agent, _mode = resolve_agent(session_key, target_chat)
    lines = [f"Active agent: {agent}", "Cycle: " + " -> ".join(allowed)]
    if backend_on_cooldown("agy"):
        cd = agent_state["backends"].get("agy", {}).get("cooldown_until", 0)
        lines.append("AGY: cooling down until " + time.strftime("%Y-%m-%d %H:%M", time.localtime(cd)))
    else:
        wstat = warm_pool.status_for(session_key) if warm_pool is not None else {"warm": False}
        w_tag = f" (warm PID {wstat['pid']}, {wstat['turns']} turns)" if wstat.get("warm") else " (ready)"
        lines.append("AGY: OK" + w_tag)
    ok, why = hermes_available()
    lines.append("Hermes: " + ("OK" if ok else why))
    if "ssh" in allowed:
        sok, swhy = ssh_available()
        h = get_ssh_host(session_key)
        c = get_ssh_cwd(session_key, h) or "~"
        lines.append(f"SSH: {'OK' if sok else swhy} (host={h}, cwd={c})")
    return lines


def switch_agent(session_key, target_chat, arg):
    """No argument cycles to the next agent; an explicit arg selects one."""
    allowed = allowed_agent_cycle(session_key, target_chat)
    arg = (arg or "").strip().lower()
    if arg == "":
        current, _mode = resolve_agent(session_key, target_chat)
        try:
            idx = allowed.index(current)
        except ValueError:
            idx = -1
        next_agent = allowed[(idx + 1) % len(allowed)]
        if next_agent == "hermes":
            ok, why = hermes_available()
            if not ok:
                # If Hermes is unavailable during cycle and another agent exists, skip or warn
                if len(allowed) > 2:
                    idx2 = allowed.index(next_agent)
                    next_agent = allowed[(idx2 + 1) % len(allowed)]
                else:
                    send_whatsapp_message(target_chat, f"⚠️ Cannot switch to Hermes: {why}")
                    return
        if next_agent == "ssh":
            sok, swhy = ssh_available()
            if not sok:
                send_whatsapp_message(target_chat, f"⚠️ Cannot switch to SSH: {swhy}")
                return
        with lock:
            agent_state["chats"].setdefault(session_key, {})["pinned"] = next_agent
            save_agent_state()
        if next_agent == "agy":
            prewarm_session_worker(session_key)
        label = _agent_label(next_agent, session_key)
        extra = ""
        if next_agent == "ssh":
            extra = "\nComandos útiles: /host t450|t470|mac, /grab <archivo>, /btw <pregunta>, /clear (reset cwd)."
        send_whatsapp_message(
            target_chat,
            f"🔄 Modo cambiado a {label}.\nTu siguiente mensaje usará {label}. Envía /switchagent para ciclar.{extra}",
        )
        return
    if arg == "status":
        send_whatsapp_message(target_chat, "🔄 Estado de Agentes\n" + "\n".join(_agent_status_lines(session_key, target_chat)))
        return
    if arg == "auto":
        opts = "|".join(allowed)
        send_whatsapp_message(
            target_chat,
            f"🔄 El modo automático fue retirado. Usa /switchagent para ciclar o /switchagent {opts}.",
        )
        return
    if arg == "ssh" and "ssh" not in allowed:
        send_whatsapp_message(target_chat, "🛑 El modo SSH está restringido exclusivamente al propietario.")
        return
    if arg not in allowed:
        usage_lines = ["🔄 Uso:", "/switchagent - ciclar al siguiente modo"] + [f"/switchagent {a}" for a in allowed] + ["/switchagent status"]
        send_whatsapp_message(target_chat, "\n".join(usage_lines))
        return
    if arg == "hermes":
        ok, why = hermes_available()
        if not ok:
            send_whatsapp_message(target_chat, f"⚠️ Hermes no disponible: {why}")
            return
    if arg == "ssh":
        sok, swhy = ssh_available()
        if not sok:
            send_whatsapp_message(target_chat, f"⚠️ SSH no disponible: {swhy}")
            return
    with lock:
        agent_state["chats"].setdefault(session_key, {})["pinned"] = arg
        save_agent_state()
    if arg == "agy":
        prewarm_session_worker(session_key)
    label = _agent_label(arg, session_key)
    extra = "\nComandos útiles: /host t450|t470|mac, /grab <archivo>, /btw <pregunta>, /clear." if arg == "ssh" else ""
    send_whatsapp_message(
        target_chat,
        f"🔄 Este chat cambió a {label}.\nTu siguiente mensaje usará {label}. Envía /switchagent para ciclar.{extra}",
    )


def get_hermes_model(session_key):
    chat = get_chat_agent(session_key)
    return chat.get("hermes_model") or os.environ.get("HERMES_MODEL", "").strip()


def _hermes_active_model_key(session_key):
    return get_hermes_model(session_key) or "deepseek-flash"


def get_hermes_reasoning(session_key, model=None):
    """Thinking level for a model (per-model memory, legacy value fallback)."""
    chat = get_chat_agent(session_key)
    key = model or _hermes_active_model_key(session_key)
    by_model = chat.get("hermes_reasoning_by_model") or {}
    return by_model.get(key) or chat.get("hermes_reasoning") or ""


def set_hermes_reasoning(session_key, model, level):
    with lock:
        chat = agent_state["chats"].setdefault(session_key, {})
        by_model = chat.setdefault("hermes_reasoning_by_model", {})
        by_model[model] = level
        chat.pop("hermes_reasoning", None)
        save_agent_state()


def format_hermes_models(session_key):
    active = _hermes_active_model_key(session_key)
    reasoning = get_hermes_reasoning(session_key) or "default"
    lines = [
        "*DeepSeek Models (Hermes backend)*",
        f"Currently Active: `{active}`  |  Thinking: `{reasoning}`",
        "",
    ]
    for m_id, label in HERMES_MODELS:
        marker = "👉 " if m_id == active else "  "
        suffix = " _[ACTIVE]_" if m_id == active else ""
        lvl = get_hermes_reasoning(session_key, m_id) or "default"
        lines.append(f"{marker}`{m_id}` - {label} (thinking: {lvl}){suffix}")
    lines += [
        "",
        "🧠 *Thinking levels:* " + ", ".join(REASONING_LEVELS),
        "💡 *Switch model:* `/model <model-id>`",
        "💡 *Switch thinking:* `/reasoning <level>`",
        "Example: `/model deepseek-v4-pro high`",
    ]
    return "\n".join(lines)


class HermesTextStreamer:
    """Relays Hermes token deltas to WhatsApp in readable chunks.

    Deduplicates against the final result text so streaming never repeats the
    answer (the AGY cumulative-response bug).
    """

    def __init__(self, chat_id, min_chars=400, debounce=0.8):
        self.chat_id = chat_id
        self.min_chars = max(80, int(min_chars))
        self.debounce = max(0.3, float(debounce))
        self.buffer = ""
        self.sent_norm = []
        self.lock = threading.RLock()
        self.timer = None
        self.finished = False

    def add(self, text):
        if not text:
            return
        chunk = ""
        with self.lock:
            if self.finished:
                return
            self.buffer += text
            if self.timer:
                self.timer.cancel()
                self.timer = None
            if "\n\n" in self.buffer and len(self.buffer) >= self.min_chars:
                chunk = self._take_locked(paragraph=True)
            elif len(self.buffer) >= self.min_chars:
                chunk = self._take_locked()
            else:
                t = threading.Timer(self.debounce, self._flush_timer)
                t.daemon = True
                self.timer = t
                t.start()
        if chunk:
            self._send(chunk)

    def _flush_timer(self):
        chunk = ""
        with self.lock:
            if self.finished:
                return
            self.timer = None
            chunk = self._take_locked()
        if chunk:
            self._send(chunk)

    def _take_locked(self, paragraph=False):
        if not self.buffer.strip():
            self.buffer = ""
            return ""
        chunk = self.buffer
        if paragraph and "\n\n" in chunk:
            idx = chunk.rfind("\n\n")
            self.buffer = chunk[idx + 2:]
            chunk = chunk[:idx]
        else:
            self.buffer = ""
        chunk = chunk.strip()
        norm = " ".join(chunk.split())
        if not norm or norm in self.sent_norm:
            return ""
        self.sent_norm.append(norm)
        return chunk

    def _send(self, chunk):
        try:
            send_whatsapp_message(self.chat_id, f"🤖 Hermes:\n{chunk}")
        except Exception:
            pass

    def finish(self, final_text):
        chunk = ""
        with self.lock:
            if self.finished:
                return
            self.finished = True
            if self.timer:
                self.timer.cancel()
                self.timer = None
            pending = self.buffer.strip()
            self.buffer = ""
            final_norm = " ".join((final_text or "").split())
            if final_norm:
                delta = _final_delta(final_norm, self.sent_norm)
            else:
                delta = pending
            if pending and pending not in delta:
                if not delta:
                    delta = pending
            delta_norm = " ".join((delta or "").split())
            if delta_norm and delta_norm not in self.sent_norm:
                self.sent_norm.append(delta_norm)
                chunk = delta.strip()
        if chunk:
            self._send(chunk)

    def abort(self):
        with self.lock:
            self.finished = True
            if self.timer:
                self.timer.cancel()
                self.timer = None
            self.buffer = ""


def _hermes_tool_hint(tool_input):
    """Full parameter hint (command/path/query/etc) for a Hermes tool call without truncation."""
    if not isinstance(tool_input, dict):
        return ""
    for key in (
        "command",
        "cmd",
        "CommandLine",
        "file_path",
        "path",
        "TargetFile",
        "AbsolutePath",
        "query",
        "url",
        "pattern",
        "description",
        "prompt",
    ):
        if key in tool_input and tool_input[key]:
            v = str(tool_input[key]).strip()
            if v:
                return f" ({v})"
    pairs = [f"{k}={v}" for k, v in tool_input.items() if v and not str(k).startswith("_")]
    if pairs:
        return f" ({', '.join(pairs)})"
    return ""


def run_hermes_turn(prompt, target_chat, chat_key, generation):
    """Run one Hermes turn, streaming text deltas and tool progress."""
    if hermes_backend is None:
        return {"text": None, "error": "hermes backend module missing", "code": "unavailable"}

    model = get_hermes_model(chat_key)
    reasoning = get_hermes_reasoning(chat_key)
    streamer = None
    if getattr(hermes_backend.CONF, "stream_text", False):
        streamer = HermesTextStreamer(
            target_chat,
            min_chars=getattr(hermes_backend.CONF, "stream_min_chars", 400),
            debounce=getattr(hermes_backend.CONF, "stream_debounce", 2.5),
        )

    def on_event(ev):
        etype = ev.get("type")
        if etype == "tool":
            hint = _hermes_tool_hint(ev.get("input") or {})
            send_tool_note(target_chat, "Ejecutando: " + str(ev.get("name", "tool")) + hint)
        elif etype == "text" and streamer:
            streamer.add(ev.get("text", ""))
        elif etype == "result" and streamer:
            streamer.finish(ev.get("text") or "")

    result = hermes_backend.run(
        prompt, chat_key, generation, model=model, reasoning=reasoning, on_event=on_event
    )
    if streamer:
        if result.get("code") == "ok":
            streamer.finish(result.get("text") or "")
        else:
            streamer.abort()
        result["streamed"] = True
    else:
        result["streamed"] = False
    return result


def stop_hermes(chat_key, generation):
    if hermes_backend is not None:
        try:
            hermes_backend.stop(chat_key, generation)
        except Exception:
            pass


def stop_ssh(chat_key, generation=1):
    if ssh_backend is not None:
        try:
            ssh_backend.stop(chat_key, generation)
        except Exception:
            pass


def _deliver_whatsapp_file(target_chat, file_path, caption=""):
    if not file_path or not os.path.isfile(file_path):
        return False
    safe_caption = caption if caption.startswith(BOT_PREFIXES) else f"💻 {caption}".strip()
    if send_file_tool is not None and hasattr(send_file_tool, "send_file"):
        try:
            return bool(send_file_tool.send_file(file_path, safe_caption, chat_id=target_chat))
        except Exception as e:
            print(f"[Bridge] send_file module error: {e}", flush=True)
    try:
        r = subprocess.run(
            [sys.executable, os.path.join(BASE_DIR, "send_file.py"), file_path, safe_caption, "--chat-id", target_chat],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=45,
        )
        return r.returncode == 0
    except Exception as e:
        print(f"[Bridge] send_file subprocess error: {e}", flush=True)
        return False


def handle_host_command(target_chat, session_key, arg):
    if not is_owner_account(session_key, target_chat):
        send_whatsapp_message(target_chat, "🛑 El comando /host está restringido al propietario.")
        return
    if ssh_backend is None:
        send_whatsapp_message(target_chat, "⚠️ Módulo ssh_backend no disponible.")
        return
    clean_arg = (arg or "").strip()
    if not clean_arg:
        menu = ssh_backend.format_hosts_menu(get_ssh_host(session_key), get_ssh_cwd_map(session_key))
        send_whatsapp_message(target_chat, menu)
        return
    spec = ssh_backend.resolve_host_spec(clean_arg)
    hid = spec["id"]
    set_ssh_host(session_key, hid)
    cur_cwd = get_ssh_cwd(session_key, hid) or spec.get("default_cwd") or "~"
    send_whatsapp_message(
        target_chat,
        f"💻 Destino SSH cambiado a: {hid} ({spec['label']})\nDirectorio activo: {cur_cwd}",
    )


def handle_grab_command(target_chat, session_key, arg):
    if not is_owner_account(session_key, target_chat):
        send_whatsapp_message(target_chat, "🛑 El comando /grab está restringido al propietario.")
        return
    if ssh_backend is None:
        send_whatsapp_message(target_chat, "⚠️ Módulo ssh_backend no disponible.")
        return
    host_id = get_ssh_host(session_key)
    cur_cwd = get_ssh_cwd(session_key, host_id)
    typing_indicator = ContinuousTyping(target_chat)
    typing_indicator.start()
    try:
        local_p, err = ssh_backend.grab_file(arg, host_id, cur_cwd)
        if err or not local_p:
            send_whatsapp_message(target_chat, f"⚠️ Error en /grab [{host_id}]: {err or 'archivo no encontrado'}")
            return
        ok = _deliver_whatsapp_file(target_chat, local_p, f"💻 [{host_id}] {os.path.basename(local_p)}")
        if not ok:
            send_whatsapp_message(target_chat, f"⚠️ No se pudo enviar por WAHA el archivo: {local_p}")
    finally:
        typing_indicator.stop()


def run_ssh_turn(prompt, target_chat, session_key, generation=1, host_override=None, media_paths=None, turn=None):
    """Execute one command in SSH mode (owner-only) and deliver result + any spillover log."""
    if ssh_backend is None:
        send_whatsapp_message(target_chat, "⚠️ Backend SSH no disponible.")
        return None
    if not is_owner_account(session_key, target_chat):
        send_whatsapp_message(target_chat, "🛑 El modo SSH es exclusivo del propietario.")
        return None

    host_id = (host_override or get_ssh_host(session_key)).strip()
    cur_cwd = get_ssh_cwd(session_key, host_id)

    if turn is not None:
        turn.abort_callback = lambda sk=session_key: stop_ssh(sk, generation)

    def _on_ssh_event(ev):
        if ev.get("type") == "stream" and ev.get("text"):
            send_whatsapp_message(target_chat, ev["text"])

    res = ssh_backend.run(
        prompt=prompt,
        chat_key=session_key,
        generation=generation,
        host=host_id,
        cwd=cur_cwd,
        is_owner=True,
        media_paths=media_paths,
        on_event=_on_ssh_event,
    )
    if not host_override and res.get("cwd"):
        set_ssh_cwd(session_key, res.get("host") or host_id, res["cwd"])

    if turn and turn.is_interrupted.is_set():
        return "⚠️ Interrupted"

    reply_text = res.get("text") or f"💻 [{host_id}] {res.get('error') or '(sin respuesta)'}"
    send_whatsapp_message(target_chat, reply_text)

    if res.get("log_file") and os.path.isfile(res["log_file"]):
        _deliver_whatsapp_file(
            target_chat,
            res["log_file"],
            f"💻 [{host_id}] Salida completa ({os.path.basename(res['log_file'])})",
        )
    return reply_text


def _pick_fast_agy_model():
    """Choose a fast live AGY model dynamically (for /btw side-queries)."""
    models = fetch_dynamic_models()
    model_ids = [m_id for m_id, _ in models]
    for preferred in (
        "gemini-hydrogen-low",
        "gemini-4-hydrogen-low",
        "gemini-helium-low",
        "gemini-carbon-low",
        "gemini-4-carbon-low",
        "gemini-neon-low",
        "gemini-4-neon-low",
    ):
        if preferred in model_ids:
            return preferred
    for m_id in model_ids:
        if m_id.endswith("-low"):
            return m_id
    return model_ids[0] if model_ids else DEFAULT_MODEL


def _run_agy_turn(prompt, target_chat, session_key, model, continue_session, turn, typing_indicator):
    """Run one AGY turn via WarmWorkerPool (with automatic cold fallback). Returns reply text."""
    last_agy_stderr.clear()
    if turn is not None:
        turn.last_agy_meta = {"is_quota": False, "is_safety": False, "is_model_dns": False, "is_error": False}

    with lock:
        bound_conv = user_conversations.get(session_key)
        conv_id = bound_conv.get("id") if bound_conv else None
        source = bound_conv.get("source", "agy") if bound_conv else "agy"

    if conv_id:
        ensure_conversation_available(conv_id, source=source)

    # Primary path: Warm Persistent AGY Worker Pool
    if AGY_STREAMING_ENABLED and warm_pool is not None:
        sync_gemini_md()

        def _on_stderr(line):
            last_agy_stderr.append(line)
            if len(last_agy_stderr) > 40:
                last_agy_stderr.pop(0)

        def _on_chunk(chunk):
            send_whatsapp_message(target_chat, f"🤖 AGY:\n{chunk}")

        def _on_tool(t_name, raw_hint):
            if t_name == "update_steps" and raw_hint:
                try:
                    import ast as _ast
                    s_raw = raw_hint.strip()
                    if s_raw.startswith("steps="):
                        s_raw = s_raw[6:].strip()
                    steps_list = _ast.literal_eval(s_raw)
                    if isinstance(steps_list, list) and steps_list:
                        icon_map = {"done": "✅", "in_progress": "⏳", "failed": "❌", "skipped": "⏭️"}
                        lines = ["📋 Progreso:"]
                        for st in steps_list:
                            if isinstance(st, dict):
                                ic = icon_map.get(st.get("status", "pending"), "⬜")
                                lines.append(f"{ic} {st.get('title', '')}")
                        send_whatsapp_message(target_chat, "\n".join(lines))
                        return
                except Exception:
                    pass
            param_hint = f" ({raw_hint})" if raw_hint else ""
            send_tool_note(target_chat, f"Ejecutando: {t_name}{param_hint}")

        outcome = warm_pool.run_turn(
            prompt=prompt,
            session_key=session_key,
            model=model,
            conversation_id=conv_id,
            continue_session=continue_session,
            account_profile=_current_account_profile_name(),
            gemini_mtime=_gemini_md_mtime(),
            turn=turn,
            inactivity_timeout=AGY_INACTIVITY_TIMEOUT_SECONDS,
            tool_timeout=AGY_TOOL_TIMEOUT_SECONDS,
            max_timeout=AGY_MAX_PROMPT_TIMEOUT_SECONDS,
            notify_tools=AGY_NOTIFY_TOOL_CALLS,
            on_init=lambda cid, sk=session_key: _bind_init_conversation(sk, cid),
            on_chunk=_on_chunk,
            on_tool=_on_tool,
            flush_tools=lambda tc=target_chat: flush_tool_note(tc),
            on_stderr=_on_stderr,
        )

        if outcome.get("interrupted") or (turn and turn.is_interrupted.is_set()):
            return "⚠️ Interrupted by new prompt"

        if outcome.get("timeout_notice"):
            send_whatsapp_message(target_chat, outcome["timeout_notice"])
            if turn is not None:
                turn.last_agy_meta["is_error"] = True
            return outcome.get("reply")

        if outcome.get("is_safety"):
            safety_msg = (
                "⚠️ Bloqueo de Filtro de Seguridad (Gemini)\n\n"
                "Esta petición fue bloqueada por los filtros de contenido de Gemini.\n"
                "- Reformula la pregunta en términos técnicos, o\n"
                "- Usa /model claude-sonnet-5-5-high o /switchagent para cambiar a Claude o Hermes."
            )
            send_whatsapp_message(target_chat, safety_msg)
            if turn is not None:
                turn.last_agy_meta.update({"is_safety": True, "is_error": True})
            return "⚠️ Blocked by Gemini safety filters"

        if outcome.get("is_quota"):
            if turn is not None:
                turn.last_agy_meta.update({"is_quota": True, "is_error": True})
            return outcome.get("error") or outcome.get("reply") or "⚠️ Quota error"

        if outcome.get("is_model_dns"):
            dns_msg = (
                f"⚠️ AGY no pudo validar el modelo '{model}' contra el servidor.\n"
                "Esto suele ocurrir por un corte temporal de red/DNS o un modelo retirado.\n"
                "Intenta de nuevo en unos segundos o envía /model refresh."
            )
            send_whatsapp_message(target_chat, dns_msg)
            if turn is not None:
                turn.last_agy_meta.update({"is_model_dns": True, "is_error": True})
            return outcome.get("reply")

        if outcome.get("ok"):
            if outcome.get("empty_notice"):
                send_whatsapp_message(target_chat, "🤖 AGY terminó la ejecución sin generar salida de texto.")
            return outcome.get("reply") or "OK"

        # If warm worker hit an unexpected pipe/init failure before output, fall back transparently to cold stream!
        if outcome.get("fallback_needed"):
            print(f"[Bridge] Warm worker fallback triggered for [{session_key}]: {outcome.get('error')}", flush=True)
        else:
            err_msg = outcome.get("reply") or f"⚠️ Error en AGY: {outcome.get('error')}"
            send_whatsapp_message(target_chat, err_msg)
            if turn is not None:
                turn.last_agy_meta["is_error"] = True
            return err_msg

    # Cold fallback path
    if AGY_STREAMING_ENABLED:
        reply = stream_agy_prompt(prompt, target_chat, model=model, continue_session=continue_session, turn=turn, conversation_id=conv_id, session_key=session_key)
        if turn is not None and str(reply or "").startswith("⚠️"):
            turn.last_agy_meta["is_error"] = True
            turn.last_agy_meta["is_quota"] = agy_quota_hit(reply, is_error=True)
        return reply

    reply = run_agy_prompt(prompt, model=model, continue_session=continue_session, turn=turn, conversation_id=conv_id)
    if not turn.is_interrupted.is_set():
        send_whatsapp_message(target_chat, f"🤖 AGY:\n{reply}")
    if turn is not None and (str(reply or "").startswith("⚠️") or str(reply or "").startswith("AGY Error:")):
        turn.last_agy_meta["is_error"] = True
        turn.last_agy_meta["is_quota"] = agy_quota_hit(reply, is_error=True)
    return reply


def run_btw_query(target_chat, session_key, question):
    """Executes an isolated, side question (/btw) without interrupting or polluting the active task/conversation."""
    print(f"[Bridge] [{session_key}] Processing /btw side question: '{question[:50]}...'", flush=True)
    typing_indicator = ContinuousTyping(target_chat)
    typing_indicator.start()
    try:
        agent_name, _mode = resolve_agent(session_key, target_chat)
        # Check if an active turn is currently running
        with lock:
            active_turn = active_turns.get(session_key)
            is_busy = active_turn is not None and not active_turn.is_completed.is_set()

        # If question is just a status check or '?'
        q_clean = question.strip()
        if not q_clean or q_clean in ("?", "¿?", "status", "alive", "vivo"):
            status_text = "🟢 Turno en progreso:" if is_busy else "⚪ No hay turnos activos:"
            if is_busy:
                elapsed = int(time.time() - getattr(active_turn, "start_time", time.time()))
                msg = f"💡 [btw] {status_text}\nEl agente está ejecutando activamente ({elapsed}s transcurridos). Tu tarea principal no ha sido interrumpida."
            else:
                msg = f"💡 [btw] {status_text}\nEl sistema está listo ({agent_name})."
            send_whatsapp_message(target_chat, msg)
            return

        # Execute lightweight single-shot prompt without --continue or bound conversation ID
        if agent_name in ("agy", "ssh"):
            fast_model = _pick_fast_agy_model()
            btw_prompt = (
                "You are answering a quick side-question asked by the user via /btw while another task or SSH session may be active. "
                f"Answer concisely in plain text (no markdown):\n\n{q_clean}"
            )
            reply = run_agy_prompt(btw_prompt, model=fast_model, continue_session=False, turn=None, conversation_id=None)
            clean_reply = (reply or "").strip()
            if not clean_reply or clean_reply.startswith("⚠️") or clean_reply.startswith("AGY Error:"):
                if hermes_backend is not None and hermes_available()[0]:
                    res = hermes_backend.run(q_clean, f"btw_{session_key}", 1, model="deepseek-flash", reasoning="none")
                    clean_reply = (res.get("text") or "").strip()
            if not clean_reply:
                clean_reply = "No se pudo obtener respuesta inmediata para la consulta lateral."
            send_whatsapp_message(target_chat, f"💡 [btw]:\n{clean_reply}")
        else:
            if hermes_backend is not None:
                res = hermes_backend.run(q_clean, f"btw_{session_key}", 1, model="deepseek-flash", reasoning="none")
                reply = res.get("text", "") or "No response from Hermes"
                send_whatsapp_message(target_chat, f"💡 [btw]:\n{reply}")
            else:
                send_whatsapp_message(target_chat, "⚠️ Backend Hermes no disponible.")
    except Exception as e:
        print(f"[Bridge] Error in /btw query: {e}", flush=True)
        send_whatsapp_message(target_chat, f"⚠️ Error en consulta /btw: {e}")
    finally:
        typing_indicator.stop()


def send_tool_note(chat_id, text):
    """Send a tool progress note, coalescing identical notes within 1.5s."""
    now = time.time()
    with lock:
        cur = pending_tool_notes.get(chat_id)
        if cur and cur["text"] == text and (now - cur["ts"]) < 1.5:
            cur["count"] += 1
            cur["ts"] = now
            if cur["timer"]:
                cur["timer"].cancel()
            t = threading.Timer(1.2, flush_tool_note, args=(chat_id,))
            t.daemon = True
            cur["timer"] = t
            t.start()
            return
        flush_tool_note(chat_id)
        t = threading.Timer(1.2, flush_tool_note, args=(chat_id,))
        t.daemon = True
        pending_tool_notes[chat_id] = {"text": text, "count": 1, "ts": now, "timer": t}
        t.start()


def flush_tool_note(chat_id):
    with lock:
        cur = pending_tool_notes.pop(chat_id, None)
    if not cur:
        return
    label = cur["text"]
    if cur["count"] > 1:
        label += f" ×{cur['count']}"
    send_whatsapp_message(chat_id, f"⚙️ {label}")


def flush_all_tool_notes():
    for chat_id in list(pending_tool_notes.keys()):
        flush_tool_note(chat_id)


# ── Media message batching (multi-image = one turn) ──

def dispatch_message(target_chat, body, sender_name, media_dict=None, msg_timestamp=None):
    """Route an incoming message: media messages are debounced/batched."""
    if media_dict:
        with lock:
            batch = media_batches.setdefault(target_chat, {"items": [], "timer": None})
            batch["items"].append((body, sender_name, media_dict))
            if batch["timer"] is not None:
                batch["timer"].cancel()
            t = threading.Timer(1.8, flush_media_batch, args=(target_chat,))
            t.daemon = True
            batch["timer"] = t
            t.start()
        return
    flush_media_batch(target_chat)
    process_message(target_chat, body, sender_name, None, msg_timestamp=msg_timestamp)


def flush_media_batch(target_chat):
    with lock:
        batch = media_batches.pop(target_chat, None)
    if not batch or not batch["items"]:
        return
    items = batch["items"]
    sender_name = items[0][1] or "User"
    bodies = [b.strip() for b, _sn, _m in items if b and str(b).strip()]
    combined = " ".join(bodies)
    media_paths = []
    for _b, _sn, media_dict in items:
        try:
            saved_path, _mime = download_media_file(media_dict)
            if saved_path:
                media_paths.append(saved_path)
        except Exception:
            pass
    if not media_paths and not combined:
        return
    process_message(target_chat, combined, sender_name, None, media_paths=media_paths)


# Load persisted per-chat agent selection at import time.
load_agent_state()


def chunk_message(text, max_chars=3500):
    """Splits long messages at paragraph or sentence breaks without altering markdown."""
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    chunks = []
    remaining = text
    while len(remaining) > max_chars:
        split_idx = remaining.rfind("\n\n", 0, max_chars)
        if split_idx == -1 or split_idx < max_chars // 3:
            split_idx = remaining.rfind("\n", 0, max_chars)
        if split_idx == -1 or split_idx < max_chars // 3:
            split_idx = remaining.rfind(". ", 0, max_chars)
            if split_idx != -1:
                split_idx += 1
        if split_idx == -1 or split_idx < max_chars // 3:
            split_idx = max_chars

        chunk = remaining[:split_idx].strip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_idx:].strip()

    if remaining:
        chunks.append(remaining)
    return chunks

def _send_whatsapp_single_message(chat_id, text):
    stripped = text.strip()
    if stripped:
        with lock:
            if stripped not in bot_sent_texts:
                bot_sent_texts.append(stripped)

    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": WAHA_API_KEY
    }
    payload = {
        "chatId": chat_id,
        "text": text,
        "session": "default"
    }
    try:
        r = _WAHA_HTTP_SESSION.post(f"{WAHA_URL}/api/sendText", json=payload, headers=headers, timeout=20)
        if r.status_code in [200, 201]:
            data = r.json()
            raw_id = data.get("id")
            with lock:
                if isinstance(raw_id, dict):
                    if raw_id.get("_serialized"):
                        bot_sent_ids.append(str(raw_id.get("_serialized")))
                    if raw_id.get("id"):
                        bot_sent_ids.append(str(raw_id.get("id")))
                elif raw_id:
                    bot_sent_ids.append(str(raw_id))
            print(f"[Bridge] Sent reply to {chat_id} ({len(text)} chars)", flush=True)
        else:
            print(f"[Bridge] Error sending message to {chat_id}: {r.status_code} {r.text}", flush=True)
    except Exception as e:
        print(f"[Bridge] Exception sending message: {e}", flush=True)

def send_whatsapp_message(chat_id, text):
    chunks = chunk_message(text, max_chars=3500)
    for i, chunk in enumerate(chunks):
        _send_whatsapp_single_message(chat_id, chunk)
        if i < len(chunks) - 1:
            time.sleep(0.15)

def session_inactivity_watchdog():
    """
    Background daemon thread that periodically checks for inactive sessions.
    Owner account ('self') is permanently authenticated and never expires.
    """
    timeout_desc = f"{INACTIVITY_TIMEOUT_SECONDS}s" if INACTIVITY_TIMEOUT_SECONDS > 0 else "Disabled (Permanent)"
    print(f"[Bridge] Session inactivity watchdog started (timeout: {timeout_desc})", flush=True)
    while True:
        try:
            time.sleep(10)
            now = time.time()
            expired_sessions = []
            with lock:
                for s_key, last_active in list(active_sessions.items()):
                    if s_key in running_chats:
                        # Keep the session alive while an agent turn is running.
                        active_sessions[s_key] = now
                        continue
                    if INACTIVITY_TIMEOUT_SECONDS > 0 and (now - last_active >= INACTIVITY_TIMEOUT_SECONDS):
                        expired_sessions.append(s_key)
                        del active_sessions[s_key]
                if expired_sessions:
                    save_sessions()

            for s_key in expired_sessions:
                print(f"[Bridge] Session expired due to inactivity for {s_key}", flush=True)
                evict_warm_worker(s_key, reason="session expired")
                target = get_target_chat_for_session(s_key)
                if target:
                    msg = (
                        "🔒 *Session Expired*\n\n"
                        "Your AGY session has automatically ended due to inactivity.\n"
                        "Send the passphrase to start a new session."
                    )
                    send_whatsapp_message(target, msg)
        except Exception as e:
            print(f"[Bridge] Watchdog exception: {e}", flush=True)

def send_presence_online(http_session=None):
    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": WAHA_API_KEY
    }
    req = http_session or requests
    try:
        req.post(f"{WAHA_URL}/api/default/presence", json={"presence": "online"}, headers=headers, timeout=4)
    except Exception:
        pass

def send_seen(chat_id, http_session=None):
    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": WAHA_API_KEY
    }
    payload = {
        "chatId": chat_id,
        "session": "default"
    }
    req = http_session or requests
    try:
        req.post(f"{WAHA_URL}/api/sendSeen", json=payload, headers=headers, timeout=4)
    except Exception:
        pass

def send_typing_indicator(chat_id, http_session=None):
    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": WAHA_API_KEY
    }
    payload = {
        "chatId": chat_id,
        "session": "default"
    }
    req = http_session or requests
    try:
        req.post(f"{WAHA_URL}/api/startTyping", json=payload, headers=headers, timeout=4)
    except Exception:
        pass

def stop_typing_indicator(chat_id, http_session=None):
    headers = {
        "Content-Type": "application/json",
        "X-Api-Key": WAHA_API_KEY
    }
    payload = {
        "chatId": chat_id,
        "session": "default"
    }
    req = http_session or requests
    try:
        req.post(f"{WAHA_URL}/api/stopTyping", json=payload, headers=headers, timeout=4)
    except Exception:
        pass

class ContinuousTyping:
    """
    Continuously refreshes WhatsApp typing indicator while AGY is processing.
    WhatsApp Web (WAWebChatStateBridge) throttles consecutive `sendChatStateComposing`
    calls for 25s while mobile clients hide the indicator after ~10s.
    By briefly pulsing `stopTyping` -> `startTyping` every 4s and maintaining `online`
    presence, WhatsApp Web is forced to transmit a fresh `<composing/>` packet every cycle.
    """
    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _get_target_ids(self):
        targets = [self.chat_id]
        if self.chat_id in MY_ACCOUNTS:
            for alt_id in list(MY_ACCOUNTS):
                if alt_id != self.chat_id:
                    targets.append(alt_id)
        return targets

    def _run(self):
        with requests.Session() as sess:
            targets = self._get_target_ids()
            send_presence_online(sess)
            for cid in targets:
                send_seen(cid, sess)

            tick = 0
            while not self.stop_event.is_set():
                targets = self._get_target_ids()
                if tick > 0:
                    # Pulse paused -> composing so WhatsApp Web bypasses its 25s internal throttle
                    send_presence_online(sess)
                    for cid in targets:
                        stop_typing_indicator(cid, sess)
                    if self.stop_event.wait(0.15):
                        break
                for cid in targets:
                    send_typing_indicator(cid, sess)
                tick += 1
                # Wait 8 seconds before the next state-refresh pulse
                self.stop_event.wait(8.0)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        targets = self._get_target_ids()
        def _stop_async():
            with requests.Session() as sess:
                for cid in targets:
                    stop_typing_indicator(cid, sess)
        threading.Thread(target=_stop_async, daemon=True).start()

def download_media_file(media_dict):
    """Downloads media from WAHA into C:\\waha\\media\\downloads."""
    url = media_dict.get("url")
    if not url:
        return None, None

    url = url.replace("localhost:3000", "localhost:3001").replace("127.0.0.1:3000", "127.0.0.1:3001")
    if url.startswith("/api/"):
        url = f"{WAHA_URL}{url}"

    filename = media_dict.get("filename")
    mimetype = media_dict.get("mimetype", "application/octet-stream")
    ext = mimetype.split("/")[-1].split(";")[0] if "/" in mimetype else "bin"
    if ext == "plain":
        ext = "txt"
    elif ext == "jpeg":
        ext = "jpg"

    if not filename:
        filename = f"media_{int(time.time() * 1000)}.{ext}"

    os.makedirs(DOWNLOADS_DIR, exist_ok=True)
    clean_filename = "".join([c for c in filename if c.isalnum() or c in "._- "]).strip(" .")
    if not clean_filename:
        clean_filename = f"media_{int(time.time() * 1000)}.{ext}"
    save_path = os.path.join(DOWNLOADS_DIR, clean_filename)

    headers = {"X-Api-Key": WAHA_API_KEY}
    try:
        print(f"[Bridge] Downloading media from {url} to {save_path}...", flush=True)
        r = requests.get(url, headers=headers, timeout=45)
        if r.status_code == 200:
            with open(save_path, "wb") as f:
                f.write(r.content)
            print(f"[Bridge] Downloaded {len(r.content)} bytes -> {save_path}", flush=True)
            return save_path, mimetype
        else:
            print(f"[Bridge] Failed to download media: {r.status_code} {r.text}", flush=True)
    except Exception as e:
        print(f"[Bridge] Error downloading media from {url}: {e}", flush=True)
    return None, None

GEMINI_MD_PATH = os.path.join(BASE_DIR, "GEMINI.md")

def sync_gemini_md():
    """Ensures GEMINI.md in the bridge directory is synced to the portable AGY home and .gemini directories."""
    if not os.path.exists(GEMINI_MD_PATH):
        return
    try:
        with open(GEMINI_MD_PATH, "r", encoding="utf-8") as f:
            content = f.read()
        targets = [
            os.path.join(PORTABLE_HOME, "GEMINI.md"),
            os.path.join(PORTABLE_HOME, ".gemini", "GEMINI.md"),
        ]
        for t in targets:
            os.makedirs(os.path.dirname(t), exist_ok=True)
            with open(t, "w", encoding="utf-8") as out_f:
                out_f.write(content)
    except Exception as e:
        print(f"[Bridge] Warning syncing GEMINI.md: {e}", flush=True)

def run_agy_prompt(prompt, model=None, continue_session=False, turn=None, conversation_id=None):
    """Executes agy.exe directly using file-backed stdout/stderr to avoid Windows pipe inheritance hangs."""
    proc = None
    try:
        sync_gemini_md()
        if os.path.exists(AGY_EXE):
            cmd = [AGY_EXE, "--dangerously-skip-permissions"]
        else:
            cmd = [AGY_DANGER_CMD]

        if model:
            cmd.extend(["--model", model])
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        elif continue_session:
            cmd.append("--continue")
        cmd.extend(["-p", prompt])

        print(f"[Bridge] Command: {os.path.basename(cmd[0])} {'--model ' + model if model else ''} {'--continue' if continue_session else ''} -p ...", flush=True)

        with tempfile.TemporaryFile(mode="w+b") as out_f, tempfile.TemporaryFile(mode="w+b") as err_f:
            proc = subprocess.Popen(
                cmd,
                cwd=BASE_DIR,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                shell=False,
                env=get_agy_env(),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            if turn:
                turn.proc = proc
            try:
                proc.wait(timeout=AGY_MAX_PROMPT_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                print(f"[Bridge] AGY process {proc.pid} timed out after {AGY_MAX_PROMPT_TIMEOUT_SECONDS}s, killing process tree...", flush=True)
                kill_process_tree(proc.pid)
                return f"⚠️ AGY execution timed out after {AGY_MAX_PROMPT_TIMEOUT_SECONDS // 60} minutes."

            # Ensure any lingering grandchild processes are cleaned up
            kill_process_tree(proc.pid)

            if turn and turn.is_interrupted.is_set():
                return "⚠️ Interrupted by new prompt"

            out_f.seek(0)
            err_f.seek(0)
            raw_output = out_f.read().decode("utf-8", errors="replace")
            raw_err = err_f.read().decode("utf-8", errors="replace")

        # Clean loading artifacts if any
        cleaned_lines = []
        for line in raw_output.splitlines():
            stripped = line.strip()
            if (
                stripped.startswith("[Preparing Runner]") or
                stripped.startswith("Reading from USB") or
                stripped.startswith("- Progress:") or
                stripped.startswith("[Ready]") or
                stripped.startswith("===") or
                stripped.startswith("Google Antigravity")
            ):
                continue
            cleaned_lines.append(line)

        clean_text = "\n".join(cleaned_lines).strip()
        if not clean_text and raw_err.strip():
            clean_text = f"AGY Error: {raw_err.strip()}"
        return clean_text or "(No response returned by AGY)"
    except Exception as e:
        if proc and proc.pid:
            kill_process_tree(proc.pid)
        return f"⚠️ Failed to execute AGY: {str(e)}"

def _final_delta(final_norm, sent_norm):
    """Return the portion of final_norm not already sent ("" if fully covered)."""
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


def stream_agy_prompt(prompt, target_chat, model=None, continue_session=False, turn=None, conversation_id=None, session_key=None):
    """
    Executes agy.exe with --output-format stream-json, progressively
    parsing NDJSON events and dispatching separated responses to WhatsApp.
    """
    sync_gemini_md()

    if os.path.exists(AGY_EXE):
        cmd = [AGY_EXE, "--dangerously-skip-permissions", "--output-format", "stream-json"]
    else:
        cmd = [AGY_DANGER_CMD, "--output-format", "stream-json"]

    if model:
        cmd.extend(["--model", model])
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    elif continue_session:
        cmd.append("--continue")
    cmd.extend(["-p", prompt])

    print(f"[Bridge-Stream] Spawning: {' '.join(cmd[:5])} -p ...", flush=True)

    proc = None
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=BASE_DIR,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=get_agy_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        if turn:
            turn.proc = proc
    except Exception as e:
        print(f"[Bridge-Stream] Failed to spawn AGY process: {e}", flush=True)
        return f"⚠️ Failed to spawn AGY: {e}"

    line_queue = queue.Queue()
    stderr_lines = []

    def stdout_reader():
        try:
            for line in iter(proc.stdout.readline, ""):
                line_queue.put(("STDOUT", line))
        except Exception:
            pass
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    def stderr_reader():
        try:
            for line in iter(proc.stderr.readline, ""):
                line_queue.put(("STDERR", line))
        except Exception:
            pass
        finally:
            try:
                proc.stderr.close()
            except Exception:
                pass

    t_out = threading.Thread(target=stdout_reader, daemon=True)
    t_err = threading.Thread(target=stderr_reader, daemon=True)
    t_out.start()
    t_err.start()

    start_time = time.time()
    last_activity = time.time()

    inactivity_timeout = AGY_INACTIVITY_TIMEOUT_SECONDS
    tool_timeout = AGY_TOOL_TIMEOUT_SECONDS
    max_timeout = AGY_MAX_PROMPT_TIMEOUT_SECONDS
    notify_tools = AGY_NOTIFY_TOOL_CALLS

    current_response_buffer = []
    sent_norm = []
    final_response = None
    has_sent_intermediate = False
    tool_active = False
    tool_started = 0.0

    while True:
        if turn and turn.is_interrupted.is_set():
            print(f"[Bridge-Stream] Turn interrupted. Aborting stream...", flush=True)
            kill_process_tree(proc.pid)
            return "⚠️ Interrupted by new prompt"

        now = time.time()

        # Check Watchdogs
        if tool_active:
            if now - tool_started > tool_timeout:
                print(f"[Bridge-Stream] Tool exceeded {tool_timeout}s. Killing...", flush=True)
                kill_process_tree(proc.pid)
                send_whatsapp_message(target_chat, f"⚠️ La herramienta de AGY supero {tool_timeout // 60} minutos y fue cancelada.")
                return "⚠️ Timed out during tool execution"
        elif now - last_activity > inactivity_timeout:
            print(f"[Bridge-Stream] Process hung (no output for {inactivity_timeout}s). Killing...", flush=True)
            kill_process_tree(proc.pid)
            send_whatsapp_message(target_chat, f"⚠️ AGY se congelo ({inactivity_timeout}s sin actividad) y fue cancelado.")
            return "⚠️ Timed out due to inactivity"

        if now - start_time > max_timeout:
            print(f"[Bridge-Stream] Process exceeded maximum ceiling of {max_timeout}s. Killing...", flush=True)
            kill_process_tree(proc.pid)
            send_whatsapp_message(target_chat, f"⚠️ La tarea supero el tiempo maximo de {max_timeout // 60} minutos.")
            return "⚠️ Exceeded max timeout"

        try:
            stream_type, line = line_queue.get(timeout=0.25)
        except queue.Empty:
            if proc.poll() is not None and line_queue.empty():
                break
            continue

        if turn and turn.is_interrupted.is_set():
            kill_process_tree(proc.pid)
            return "⚠️ Interrupted by new prompt"

        last_activity = time.time()
        line = line.strip()
        if not line:
            continue

        if stream_type == "STDERR":
            stderr_lines.append(line)
            last_agy_stderr.append(line)
            if len(last_agy_stderr) > 40:
                last_agy_stderr.pop(0)
            continue

        if stream_type == "STDOUT":
            try:
                data = json.loads(line)
            except Exception:
                continue

            event = data.get("event")

            if event == "init":
                init_cid = data.get("conversation_id")
                if init_cid and session_key:
                    with lock:
                        curr = user_conversations.get(session_key)
                        if not curr:
                            user_conversations[session_key] = {
                                "id": init_cid,
                                "source": "agy",
                                "title": "Active Session"
                            }
                            save_sessions()
                        elif curr.get("id") != init_cid:
                            curr["id"] = init_cid
                            save_sessions()

            # 1. Capture Agent Response Text Deltas
            if event == "step_update":
                step = data.get("step_update", {})
                step_type = step.get("step_type")
                state = step.get("state")

                if step_type == "agent_response":
                    delta = step.get("text_delta", "")
                    if delta:
                        current_response_buffer.append(delta)
                        tool_active = False

                    # When an agent conversational turn finishes
                    if state == "DONE":
                        chunk = "".join(current_response_buffer).strip()
                        current_response_buffer = []
                        chunk_norm = " ".join(chunk.split())
                        if chunk_norm and chunk_norm not in sent_norm:
                            sent_norm.append(chunk_norm)
                            has_sent_intermediate = True
                            send_whatsapp_message(target_chat, f"🤖 AGY:\n{chunk}")

                # 2. Tool Invocation Notifications
                elif step_type == "tool" and notify_tools:
                    if state == "ACTIVE":
                        tool_active = True
                        tool_started = now
                        last_activity = now
                    else:
                        tool_active = False
                        last_activity = now

                    tool_name = step.get("tool_name", "herramienta")
                    tool_info = step.get("tool_info", {}) or {}
                    params = tool_info.get("parameters", {}) or {}

                    def _tool_hint(src):
                        if not isinstance(src, dict):
                            return ""
                        for key in (
                            "CommandLine", "command", "cmd", "TargetFile", "AbsolutePath",
                            "file_path", "path", "query", "file", "url", "pattern", "description", "prompt"
                        ):
                            if key in src and src[key]:
                                v = str(src[key]).strip()
                                if v:
                                    return v
                        pairs = [f"{k}={v}" for k, v in src.items() if v and not str(k).startswith("_")]
                        if pairs:
                            return ", ".join(pairs)
                        return ""

                    raw_hint = _tool_hint(params) or _tool_hint(tool_info)
                    param_hint = f" ({raw_hint})" if raw_hint else ""

                    if state == "ACTIVE":
                        send_tool_note(target_chat, f"Ejecutando: {tool_name}{param_hint}")

            # 3. Final Result Event
            elif event == "result":
                res = data.get("result", {})
                final_response = res.get("response", "").strip()

    try:
        proc.wait(timeout=5)
    except Exception:
        pass
    kill_process_tree(proc.pid)

    if turn and turn.is_interrupted.is_set():
        return "⚠️ Interrupted by new prompt"

    flush_tool_note(target_chat)

    # If any remaining text in buffer
    if current_response_buffer:
        leftover = "".join(current_response_buffer).strip()
        leftover_norm = " ".join(leftover.split())
        if leftover_norm and leftover_norm not in sent_norm:
            sent_norm.append(leftover_norm)
            send_whatsapp_message(target_chat, f"🤖 AGY:\n{leftover}")

    # Check for Gemini safety filter blocks in final_response or stderr
    combined_err_blob = " ".join([str(final_response or "")] + stderr_lines)
    if re.search(r"blocked by Gemini's filters|PROHIBITED_CONTENT|SAFETY_BLOCK|finishReason.*SAFETY", combined_err_blob, re.IGNORECASE):
        safety_msg = (
            "⚠️ *Bloqueo de Filtro de Seguridad (Gemini)*\n\n"
            "Esta petición fue bloqueada por los filtros de contenido de Gemini.\n"
            "• Reformula la pregunta en términos de análisis técnico/arquitectura, o\n"
            "• Usa `/model claude-sonnet-5-5-high` o `/switchagent` para cambiar a Claude o Hermes."
        )
        send_whatsapp_message(target_chat, safety_msg)
        return "⚠️ Blocked by Gemini safety filters"

    # If final response exists, send only the part not already delivered.
    if final_response:
        clean_final = final_response.strip()
        final_norm = " ".join(clean_final.split())
        if final_norm:
            delta_norm = _final_delta(final_norm, sent_norm)
            if delta_norm and delta_norm not in sent_norm:
                sent_norm.append(delta_norm)
                send_whatsapp_message(target_chat, f"🤖 AGY:\n{delta_norm}")
        return clean_final or "OK"
    elif not sent_norm:
        if stderr_lines:
            err_msg = "\n".join(stderr_lines[-5:])
            send_whatsapp_message(target_chat, f"⚠️ Error en AGY: {err_msg}")
            return f"⚠️ Error: {err_msg}"
        if not has_sent_intermediate:
            send_whatsapp_message(target_chat, "🤖 AGY termino la ejecucion sin generar salida de texto.")
            return "(No output generated)"
    return "OK"

_ELEMENT_SHORT_MAP = {
    "neon": ("n", ("n", "ne")),
    "carbon": ("c", ("c",)),
    "helium": ("he", ("he",)),
    "hydrogen": ("h", ("h", "hy")),
    "argon": ("a", ("a", "ar")),
}

_EFFORT_SHORT_MAP = {
    "low": ("l", ("l",)),
    "medium": ("m", ("m",)),
    "high": ("h", ("h",)),
    "xhigh": ("xh", ("xh", "x")),
}


def _model_shortcuts_for(m_id, label=""):
    """Return (canonical_short, set_of_all_aliases) for an AGY model ID.
    Supports numberless periodic-table shortcuts (ghel=Helium, ghl/ghyl=Hydrogen,
    gnm=Neon, gcm=Carbon, gon/goc=Orchestrator, col/csl=Claude) plus legacy g4* aliases.
    """
    low_id = (m_id or "").lower()
    tokens = [t for t in re.split(r"[^a-z0-9]+", low_id) if t]
    aliases = set()
    canonical = ""

    # Raw ID acronym (e.g. gemini-4-hydrogen-low -> g4hl, claude-sonnet-5-5-high -> cs55h)
    raw_acr = "".join(t if t.isdigit() else t[0] for t in tokens)
    if raw_acr:
        aliases.add(raw_acr)

    # Orchestrator models
    if "orchestrator" in tokens:
        if "neon" in tokens:
            canonical = "gon"
            aliases.update({"gon", "on", "gpon", "orne", "georne"})
        else:
            canonical = "goc"
            aliases.update({"goc", "oc", "gpo", "orca", "georca"})
        return canonical, aliases

    # Gemini element models (with or without version number like '4')
    if tokens and tokens[0] == "gemini":
        elem = next((t for t in tokens if t in _ELEMENT_SHORT_MAP), None)
        effort = next((t for t in reversed(tokens) if t in _EFFORT_SHORT_MAP), None)
        if elem and effort:
            elem_canon, elem_variants = _ELEMENT_SHORT_MAP[elem]
            eff_canon, eff_variants = _EFFORT_SHORT_MAP[effort]
            canonical = f"g{elem_canon}{eff_canon}"
            # Remove ambiguous single-letter 'gh*' from Helium so 'ghl' belongs cleanly to Hydrogen
            if elem == "helium":
                aliases.discard(f"gh{eff_canon}")
                for ev in eff_variants:
                    aliases.discard(f"gh{ev}")
            # 2-letter syllable style: GeHeLo, GeHyLo, GeNeMe, GeCaHi, GeHeXh, etc.
            eff_2 = "xh" if effort == "xhigh" else effort[:2]
            aliases.add(f"ge{elem[:2]}{eff_2}")
            for el_v in elem_variants:
                for ef_v in eff_variants:
                    aliases.add(f"g{el_v}{ef_v}")
                    # Keep legacy g4* compatibility even after Google drops '4' from IDs
                    if elem in ("neon", "carbon", "hydrogen", "argon"):
                        aliases.add(f"g4{el_v}{ef_v}")
            return canonical, aliases

    # Claude models (e.g. claude-opus-5-5-high -> coh + co55h + clophi)
    if tokens and tokens[0] == "claude":
        family = next((t for t in tokens if t in ("opus", "sonnet", "haiku")), None)
        effort = next((t for t in reversed(tokens) if t in _EFFORT_SHORT_MAP), None)
        if family and effort:
            fam_c = family[0]
            eff_canon, eff_variants = _EFFORT_SHORT_MAP[effort]
            canonical = f"c{fam_c}{eff_canon}"
            aliases.add(f"cl{family[:2]}{effort[:2]}")
            for ef_v in eff_variants:
                aliases.add(f"c{fam_c}{ef_v}")
            return canonical, aliases

    # Generic fallback: digit-stripped acronym
    nodigit_acr = "".join(t[0] for t in tokens if not t.isdigit())
    if nodigit_acr:
        aliases.add(nodigit_acr)
        canonical = canonical or nodigit_acr
    return canonical or raw_acr, aliases


def _resolve_agy_model(arg, models):
    """Resolve user /model argument to (m_id, label) using exact, shortcut, or substring match."""
    arg_low = (arg or "").strip().lower()
    if not arg_low:
        return None, None

    # 1. Exact ID or label match
    for m_id, label in models:
        if arg_low == m_id.lower() or arg_low == label.lower():
            return m_id, label

    # 2. Exact shortcut / acronym match (checked before loose substring so 'ghl'/'ghel'/'gnm' are exact)
    arg_clean = re.sub(r"[^a-z0-9]", "", arg_low)
    for m_id, label in models:
        _canon, aliases = _model_shortcuts_for(m_id, label)
        if arg_clean in aliases:
            return m_id, label

    # 3. Substring match on ID or label
    for m_id, label in models:
        if arg_low in m_id.lower() or arg_low in label.lower():
            return m_id, label

    return None, None


def format_model_list(current_model, force_refresh=False):
    models = fetch_dynamic_models(force_refresh=force_refresh)

    gemini_models = []
    claude_models = []
    other_models = []

    for m_id, label in models:
        short_code, _ = _model_shortcuts_for(m_id, label)
        short_tag = f" [{short_code}]" if short_code else ""
        item = f"`{m_id}`{short_tag} - {label}"
        if m_id == current_model:
            item = f"👉 *{label}* (`{m_id}`){short_tag} _[ACTIVE]_"

        lower_id = m_id.lower()
        if "gemini" in lower_id:
            gemini_models.append(item)
        elif "claude" in lower_id:
            claude_models.append(item)
        else:
            other_models.append(item)

    lines = [
        "🤖 *Live AGY Models (Direct from Google CLI)*",
        f"Currently Active: `{current_model}`",
        ""
    ]
    if gemini_models:
        lines.append("• *Google Gemini:*")
        lines.extend([f"  {m}" for m in gemini_models])
    if claude_models:
        lines.append("• *Anthropic Claude:*")
        lines.extend([f"  {m}" for m in claude_models])
    if other_models:
        lines.append("• *Other Models:*")
        lines.extend([f"  {m}" for m in other_models])

    lines.extend([
        "",
        "💡 *To switch model:*",
        "Send: `/model <shortcut-or-id>` (e.g. `/model gnm`, `/model ghel`, `/model ghl`, `/model csh`)",
        "",
        "🔄 *To refresh live list from Google:*",
        "Send: `/model refresh`"
    ])
    return "\n".join(lines)

def handle_tunnel_restart(target_chat):
    """
    Handles remote hard restart of the AGY bridge tunnel.
    Can be invoked via '///restart' from WhatsApp to recover if AGY hangs.
    """
    global _restart_in_progress
    with _restart_lock:
        if _restart_in_progress:
            print(f"[Bridge] Ignoring duplicate restart request from {target_chat} (restart already in progress).", flush=True)
            return
        _restart_in_progress = True

    print(f"[Bridge] Remote hard restart requested by {target_chat}!", flush=True)
    send_whatsapp_message(
        target_chat,
        "🔄 *Restarting AGY Tunnel...*\n\n"
        "• Terminating active AGY tasks & child processes\n"
        "• Clearing locks and resetting bridge state\n"
        "• Rebooting bridge service in 3 seconds..."
    )

    # Save marker file so the new instance notifies the chat upon startup
    try:
        marker_file = os.path.join(BASE_DIR, ".restart_notify")
        with open(marker_file, "w", encoding="utf-8") as f:
            json.dump({"chat_id": target_chat, "timestamp": time.time()}, f)
    except Exception as e:
        print(f"[Bridge] Warning writing restart marker: {e}", flush=True)

    # Evict warm pool workers cleanly before killing any stray agy.exe processes
    evict_all_warm_workers(reason="tunnel restart")
    try:
        subprocess.run(
            ["taskkill", "/F", "/IM", "agy.exe", "/T"],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=5
        )
    except Exception:
        pass

    # Launch detached restart worker via WMI so it outlives this process.
    # IMPORTANT: Do NOT use -RedirectStandardOutput/-RedirectStandardError on bridge_stdout.log;
    # agy_bridge.py opens those logs in append mode inside enforce_singleton_and_logging().
    restart_script = os.path.join(BASE_DIR, "restart_tunnel_worker.ps1")
    ps_content = (
        "$logFile = 'C:\\waha\\restart_worker.log'\n"
        "function Write-Log($msg) {\n"
        "    try { Add-Content -Path $logFile -Value \"[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $msg\" -Encoding UTF8 } catch {}\n"
        "}\n"
        "Write-Log \"Restart worker started (PID=$PID). Waiting 2s...\"\n"
        "Start-Sleep -Seconds 2\n"
        "$pids = Get-CimInstance Win32_Process | Where-Object { ($_.CommandLine -like '*agy_bridge.py*' -or $_.CommandLine -like '*supervisor.py*') -and $_.ProcessId -ne $PID } | Select-Object -ExpandProperty ProcessId\n"
        "foreach ($p in $pids) {\n"
        "    Write-Log \"Stopping PID=$p\"\n"
        "    try { Stop-Process -Id $p -Force -ErrorAction SilentlyContinue } catch {}\n"
        "}\n"
        "# Wait up to 5s for port 5055 to be released\n"
        "for ($i = 0; $i -lt 10; $i++) {\n"
        "    $busy = Get-NetTCPConnection -LocalPort 5055 -State Listen -ErrorAction SilentlyContinue\n"
        "    if (-not $busy) { break }\n"
        "    Start-Sleep -Milliseconds 500\n"
        "}\n"
        "function Start-BridgeOnce {\n"
        "    try {\n"
        "        $proc = Start-Process -FilePath 'C:\\Program Files\\Python311\\python.exe' -ArgumentList '-u','C:\\waha\\agy_bridge.py' -WorkingDirectory 'C:\\waha' -WindowStyle Hidden -PassThru\n"
        "        Write-Log \"Launched agy_bridge.py (PID=$($proc.Id))\"\n"
        "    } catch {\n"
        "        Write-Log \"Start-Process failed: $($_.Exception.Message)\"\n"
        "    }\n"
        "}\n"
        "Start-BridgeOnce\n"
        "# Verify port 5055 comes up within 10s, retry once if needed\n"
        "$healthy = $false\n"
        "for ($attempt = 1; $attempt -le 2; $attempt++) {\n"
        "    for ($w = 0; $w -lt 20; $w++) {\n"
        "        Start-Sleep -Milliseconds 500\n"
        "        if (Get-NetTCPConnection -LocalPort 5055 -State Listen -ErrorAction SilentlyContinue) {\n"
        "            $healthy = $true\n"
        "            break\n"
        "        }\n"
        "    }\n"
        "    if ($healthy) {\n"
        "        Write-Log \"Bridge healthy on port 5055 (attempt $attempt).\"\n"
        "        break\n"
        "    }\n"
        "    if ($attempt -eq 1) {\n"
        "        Write-Log \"Port 5055 not listening after 10s; retrying launch...\"\n"
        "        Start-BridgeOnce\n"
        "    } else {\n"
        "        Write-Log \"ERROR: Bridge failed to listen on port 5055 after 2 attempts.\"\n"
        "    }\n"
        "}\n"
    )
    try:
        with open(restart_script, "w", encoding="utf-8") as f:
            f.write(ps_content)

        wmi_cmd = f'powershell.exe -ExecutionPolicy Bypass -NoProfile -File "{restart_script}"'
        subprocess.run(
            [
                "powershell.exe", "-NoProfile", "-Command",
                f"Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{{CommandLine='{wmi_cmd}'}}"
            ],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=10
        )
    except Exception as e:
        print(f"[Bridge] Exception triggering WMI restart: {e}", flush=True)
        with _restart_lock:
            _restart_in_progress = False

def _fmt_cooldown(secs):
    if secs <= 0:
        return ""
    h = int(secs // 3600)
    m = int((secs % 3600) // 60)
    if h:
        return f"quota en {h}h {m:02d}m"
    return f"quota en {m}m"


def _handle_account_command(target_chat, session_key, body_clean):
    """Owner-only multi-account commands: /accounts, /account <sub> <arg>."""
    low = body_clean.lower()
    parts = body_clean.split()
    sub = parts[1].lower() if len(parts) > 1 else ""
    arg = parts[2] if len(parts) > 2 else ""

    if low in ("/accounts", "/account") or sub in ("list", "ls"):
        send_whatsapp_message(target_chat, "⏳ Fetching account info...")
        profiles, err = agy_accounts.list_profiles()
        if err and not profiles:
            send_whatsapp_message(target_chat, f"⚠️ {err}")
            return
        cur, _ = agy_accounts.current_account()
        cur_email = (cur or {}).get("email") or ""
        lines = ["📋 *Cuentas AGY*"]
        if not profiles:
            lines.append("(sin perfiles guardados)")
        for p in profiles:
            name = p.get("name") or "?"
            email = p.get("email") or "sin email"
            marks = []
            if p.get("active"):
                marks.append("activa")
            if p.get("current") or (email and email == cur_email):
                marks.append("en uso")
            cd = account_cooldown_remaining(name)
            if cd:
                marks.append(_fmt_cooldown(cd))
            mark = (" [" + ", ".join(marks) + "]") if marks else ""
            icon = "🔑" if p.get("has_credential") else "⚠️ sin credencial"
            allow_swap = not bool(active_turns.get(session_key))
            q_str = agy_accounts.format_quota_full(agy_accounts.get_profile_usage(name, force=True, allow_swap=allow_swap)) if p.get("has_credential") else ""
            lines.append(f"{icon} *{name}* — {email}{mark}")
            if q_str:
                lines.append(q_str)
        auto = accounts_auto_enabled()
        lines.append("")
        lines.append("Rotación automática: " + ("ON ✅" if auto else "OFF ❌") + " (/account auto on|off)")
        lines.append("Ver una cuenta: `/account status <nombre>` o `/account <nombre>`")
        send_whatsapp_message(target_chat, "\n".join(lines))
        return

    if sub == "use":
        if not arg:
            send_whatsapp_message(target_chat, "Uso: /account use <nombre>")
            return
        if active_turns.get(session_key):
            send_whatsapp_message(target_chat, "⚠️ Hay una tarea en curso. Espera a que termine o usa /stop.")
            return
        rc, out = agy_accounts.activate(arg)
        if rc != 0:
            send_whatsapp_message(target_chat, f"⚠️ {out or 'No se pudo cambiar de cuenta.'}")
            return
        try:
            evict_all_warm_workers(reason=f"account switched to {arg}")
        except Exception as exc:
            print(f"[Bridge] Warning evicting warm workers after account switch: {exc}", flush=True)
        try:
            prewarm_session_worker(session_key)
        except Exception as exc:
            print(f"[Bridge] Warning prewarming worker after account switch: {exc}", flush=True)
        send_whatsapp_message(target_chat, f"🔄 *Cuenta activa:* {out}")
        return

    if sub == "save":
        if not arg:
            send_whatsapp_message(target_chat, "Uso: /account save <nombre>")
            return
        rc, out = agy_accounts.capture(arg)
        if rc != 0:
            send_whatsapp_message(target_chat, f"⚠️ {out or 'No se pudo guardar la cuenta.'}")
            return
        send_whatsapp_message(target_chat, f"💾 *Cuenta guardada:* {out}")
        return

    if sub in ("status", "quota"):
        send_whatsapp_message(target_chat, "⏳ Fetching account info...")
        if arg:
            profiles, _ = agy_accounts.list_profiles()
            matched = next((p for p in profiles if (p.get("name") or "").lower() == arg.lower()), None)
            if not matched:
                avail = ", ".join(p.get("name", "?") for p in profiles) or "(ninguno)"
                send_whatsapp_message(target_chat, f"⚠️ Perfil `{arg}` no encontrado. Disponibles: {avail}")
                return
            pname = matched["name"]
            email = matched.get("email") or "sin email"
            allow_swap = not bool(active_turns.get(session_key))
            q_full = agy_accounts.format_quota_full(agy_accounts.get_profile_usage(pname, force=True, allow_swap=allow_swap), indent="")
            send_whatsapp_message(target_chat, f"🔑 *{pname}* — {email}\n\n{q_full}")
            return
        cur, err = agy_accounts.current_account()
        if cur is None:
            send_whatsapp_message(target_chat, f"⚠️ {err}")
            return
        if not cur.get("signed_in"):
            send_whatsapp_message(target_chat, "⚠️ No hay sesión de agy en este equipo.")
            return
        prof = cur.get("profile") or "(sin perfil)"
        q_block = ""
        if cur.get("profile"):
            q_block = "\n\n" + agy_accounts.format_quota_full(agy_accounts.get_profile_usage(cur["profile"], force=True, allow_swap=False), indent="")
        send_whatsapp_message(target_chat, f"🔑 En uso: {cur.get('email')}\n📁 Perfil: *{prof}*{q_block}")
        return

    if sub == "add":
        if not arg:
            send_whatsapp_message(target_chat, "Uso: /account add <nombre>")
            return
        send_whatsapp_message(
            target_chat,
            f"➕ Para añadir *{arg}*:\n"
            "1. En la PC: ejecuta `agy`, escribe `/logout` y sal (`/exit`).\n"
            "2. Ejecuta `agy` de nuevo e inicia sesión con la OTRA cuenta de Google.\n"
            f"3. Aquí: envía `/account save {arg}`.",
        )
        return

    if sub == "auto":
        if arg in ("on", "off"):
            set_accounts_auto(arg == "on")
        auto = accounts_auto_enabled()
        send_whatsapp_message(target_chat, "Rotación automática: " + ("ON ✅" if auto else "OFF ❌"))
        return

    # Shorthand: /account <profile_name> -> inspect full quota for that profile
    if sub:
        profiles, _ = agy_accounts.list_profiles()
        matched = next((p for p in profiles if (p.get("name") or "").lower() == sub), None)
        if matched:
            send_whatsapp_message(target_chat, "⏳ Fetching account info...")
            pname = matched["name"]
            email = matched.get("email") or "sin email"
            allow_swap = not bool(active_turns.get(session_key))
            q_full = agy_accounts.format_quota_full(agy_accounts.get_profile_usage(pname, force=True, allow_swap=allow_swap), indent="")
            send_whatsapp_message(target_chat, f"🔑 *{pname}* — {email}\n\n{q_full}")
            return

    send_whatsapp_message(
        target_chat,
        "Comandos: /accounts · /account <nombre> · /account status [nombre] · use <n> · save <n> · add <n> · auto on|off",
    )


def get_help_message():
    return (
        "📋 *WhatsApp Agent Commands:*\n\n"
        "• `/conversation` - View AGY conversations (paginated list)\n"
        "• `/conversation next|prev` - Browse conversation pages (or reply 'next'/'prev')\n"
        "• `/conversation p <#>` - Jump directly to page #\n"
        "• `/conversation <1-10>` - Resume conversation (or reply directly with 1-10)\n"
        "• `/conversation-cli` - View & resume Host CLI conversations\n"
        "• `/conversation-other` - View & resume Desktop/IDE conversations\n"
        "• `/conversation new` - Unbind & start fresh conversation\n"
        "• `/conversation info` - Inspect active conversation details\n"
        "• `/switchagent` - Cycle to the next agent (agy -> hermes -> ssh)\n"
        "• `/switchagent agy|hermes|ssh` - Select an agent directly (ssh is owner-only)\n"
        "• `/switchagent status` - Show current agent, warm PID & health\n"
        "• `/host [t450|t470|mac|user@ip]` - View or switch SSH target machine (owner)\n"
        "• `/grab <path>` - Download a file from the active SSH host to WhatsApp (owner)\n"
        "• `/ssh [host] <cmd>` - Run a quick terminal command from any mode (owner)\n"
        "• `/accounts` - Listar cuentas de AGY guardadas (propietario)\n"
        "• `/account use <nombre>` - Cambiar la cuenta activa al instante\n"
        "• `/account save <nombre>` - Guardar el login actual como perfil\n"
        "• `/account add <nombre>` - Instrucciones para añadir otra cuenta\n"
        "• `/account status` - Ver cuenta en uso (propietario)\n"
        "• `/account auto on|off` - Rotación automática al agotar cuota\n"
        "• `/stop` - Detener inmediatamente la tarea activa\n"
        "• `/btw <pregunta>` - Pregunta lateral sin interrumpir la tarea activa ni gastar contexto\n"
        "• `/model` - View the active agent's models (AGY or DeepSeek)\n"
        "• `/model <name>` - Switch LLM model (e.g. `/model deepseek-v4-pro`)\n"
        "• `/model <name> <level>` - Switch model + thinking level (e.g. `/model deepseek-v4-pro high`)\n"
        "• `/model refresh` - Pull latest model updates (AGY)\n"
        "• `/reasoning` - Show or set thinking level: none, low, high, max (Hermes)\n"
        "• `/reasoning <level>` - e.g. `/reasoning high` (aliases: /thinking, /effort)\n"
        "• `/clear` - Reset context and start a clean session\n"
        "• `/compact` - Compact/shrink the active AGY conversation (keeps backup; `/compact undo` to restore)\n"
        "• `/token` - Show active context window token count for the current AGY conversation\n"
        "• `/status` - Check timeout countdown & active model\n"
        "• `/lock` - Manually lock the session\n"
        "• `/restart` (or `///restart`) - Hard reset & reboot bridge tunnel if unresponsive\n"
        "• `/help` - Show this commands list\n\n"
        "📎 *Documents & Images:*\n"
        "Attach any PDF, code, document, or image with your prompt to have the agent analyze it directly!"
    )

def process_message(target_chat, body, sender_name, media_dict=None, media_paths=None, msg_timestamp=None):
    session_key = canonical_chat_id(target_chat)
    now = time.time()
    body_clean = body.strip()

    # Step 0: Remote Hard Restart Command ("///restart" or "/restart")
    # Allows recovering the tunnel remotely even if a task hangs or session expires
    if body_clean.lower() in ("///restart", "/restart") or body_clean.lower().startswith(("/restart ", "///restart ")):
        if msg_timestamp is not None and msg_timestamp < (BRIDGE_START_TIME - 3):
            print(f"[Bridge] Ignoring stale replayed restart command from {target_chat} (msg_ts={msg_timestamp}, start={BRIDGE_START_TIME:.0f})", flush=True)
            return
        passphrase_arg = body_clean.split(maxsplit=1)[1].strip() if " " in body_clean else ""
        is_self = (session_key == "self")
        with lock:
            last_active = active_sessions.get(session_key)
            is_authed = (last_active is not None and (now - last_active <= INACTIVITY_TIMEOUT_SECONDS))

        if is_self or is_authed or passphrase_arg == PASSPHRASE:
            handle_tunnel_restart(target_chat)
            return

    # Step 0.1: Master Passphrase Verification (Always takes absolute precedence over any sub-mode)
    if body_clean == PASSPHRASE:
        if local_extensions and hasattr(local_extensions, "reset_session"):
            try:
                local_extensions.reset_session(session_key)
            except Exception:
                pass
        with lock:
            session_locked.pop(session_key, None)
            active_sessions[session_key] = now
            session_targets[session_key] = target_chat
            save_sessions()
        welcome_msg = "🔓 *Access Granted!*\n\nYou are now connected to *Google Antigravity (AGY)* in `--dangerously-skip-permissions` mode.\n\n• Send any prompt, code, question, or attach documents & images.\n• Commands: `/model`, `/clear`, `/status`, `/lock`, `/help`\n• Session auto-locks after *10 minutes* of inactivity."
        print(f"[Bridge] Master passphrase unlocked access for {session_key} ({sender_name})", flush=True)
        send_whatsapp_message(target_chat, welcome_msg)
        return

    # Step 0.2: Local Private Extensions Hook (Optional pre-auth custom handlers)
    if local_extensions and hasattr(local_extensions, "handle_message"):
        try:
            if local_extensions.handle_message(
                target_chat=target_chat,
                session_key=session_key,
                body_clean=body_clean,
                send_msg_fn=send_whatsapp_message,
                is_owner_fn=is_owner_account
            ):
                return
        except Exception as e:
            print(f"[Bridge] local_extensions execution notice: {e}", flush=True)

    # Step 1: Authentication & Inactivity Check
    with lock:
        last_active = active_sessions.get(session_key)
        is_authenticated = False

        if last_active is not None and not session_locked.get(session_key, False):
            time_since = now - last_active
            if INACTIVITY_TIMEOUT_SECONDS <= 0 or time_since <= INACTIVITY_TIMEOUT_SECONDS:
                is_authenticated = True
                active_sessions[session_key] = now
                session_targets[session_key] = target_chat
                save_sessions()
            else:
                print(f"[Bridge] Session expired for {session_key} ({int(time_since)}s > {INACTIVITY_TIMEOUT_SECONDS}s)", flush=True)
                active_sessions.pop(session_key, None)
                save_sessions()
                evict_warm_worker(session_key, reason="session expired inline")

    # If session was detected as expired on this incoming message
    if session_key != "self" and last_active is not None and not is_authenticated:
        send_whatsapp_message(
            target_chat,
            "🔒 *Session Expired*\n\n"
            "Your AGY session has automatically ended due to inactivity.\n"
            "Send the passphrase to start a new session."
        )
        return

    # If already authenticated -> Check bridge slash commands first (NEVER blocked by busy lock!)
    if is_authenticated:
        # Sending the passphrase while already unlocked should never reach the agent.
        if body_clean == PASSPHRASE:
            send_whatsapp_message(target_chat, "🔓 *Already unlocked.* Send a command or prompt.")
            return

        # Command: /btw <pregunta> (Side-question that does NOT interrupt active tasks)
        if body_clean.lower() == "/btw" or body_clean.lower().startswith("/btw "):
            question = body_clean[4:].strip() if len(body_clean) > 4 else ""
            t_btw = threading.Thread(target=run_btw_query, args=(target_chat, session_key, question), daemon=True)
            t_btw.start()
            return

        # Command: /stop, /cancel, /halt
        if body_clean.lower() in ["/stop", "/cancel", "/halt"]:
            if msg_timestamp is not None and msg_timestamp < (BRIDGE_START_TIME - 3):
                print(f"[Bridge] Ignoring stale replayed /stop from {target_chat} (msg_ts={msg_timestamp}, start={BRIDGE_START_TIME:.0f})", flush=True)
                return
            interrupted = interrupt_active_turn(session_key, reason="Stopped by user command")
            evict_warm_worker(session_key, reason="stopped by user")
            with lock:
                gen = int(agent_state["chats"].setdefault(session_key, {}).get("generation", 1))
            stop_hermes(session_key, gen)
            stop_ssh(session_key, gen)
            if interrupted:
                send_whatsapp_message(target_chat, "🛑 *Tarea detenida por el usuario.*")
            else:
                send_whatsapp_message(target_chat, "ℹ️ No hay ninguna tarea activa ejecutándose.")
            return

        # Command: /lock or /logout
        if body_clean.lower() in ["/lock", "/logout", "/exit"]:
            interrupt_active_turn(session_key, reason="Locked by user")
            evict_warm_worker(session_key, reason="locked by user")
            with lock:
                session_locked[session_key] = True
                active_sessions.pop(session_key, None)
                save_sessions()
            send_whatsapp_message(
                target_chat,
                "🔒 *Session Locked*\nAGY access has been locked for this chat. Send the passphrase to unlock again."
            )
            return

        # Command: /unfreeze or /resetcooldown
        if body_clean.lower() in ["/unfreeze", "/resetcooldown", "/cooldown"]:
            interrupt_active_turn(session_key, reason="Unfrozen by user")
            evict_all_warm_workers(reason="unfrozen by user")
            with lock:
                for b_info in agent_state.get("backends", {}).values():
                    if isinstance(b_info, dict):
                        b_info["cooldown_until"] = 0
                for a_info in agent_state.get("accounts", {}).values():
                    if isinstance(a_info, dict):
                        a_info["cooldown_until"] = 0
                save_agent_state()
            send_whatsapp_message(
                target_chat,
                "🟢 *Cooldowns & Locks Cleared*\nAll AGY backend and account cooldowns have been reset to 0, and any stuck turn was terminated."
            )
            return

        # Command: /clear or /reset
        if body_clean.lower() in ["/clear", "/reset", "/new"]:
            interrupt_active_turn(session_key, reason="Cleared by user")
            evict_warm_worker(session_key, reason="cleared by user")
            agent_name, _mode = resolve_agent(session_key, target_chat)
            if agent_name == "ssh":
                reset_ssh_cwd(session_key)
                h = get_ssh_host(session_key)
                c = get_ssh_cwd(session_key, h) or "~"
                send_whatsapp_message(
                    target_chat,
                    f"🧹 Directorio SSH reiniciado en {h}: {c}",
                )
                return
            with lock:
                chat_history[session_key] = False
                user_conversations.pop(session_key, None)
                conversation_browsing_state.pop(session_key, None)
                chat = agent_state["chats"].setdefault(session_key, {})
                chat["generation"] = int(chat.get("generation", 1)) + 1
                save_sessions()
                save_agent_state()
            label = "AGY" if agent_name == "agy" else "Hermes"
            send_whatsapp_message(
                target_chat,
                f"🧹 *Chat Context Cleared*\nStarted a fresh {label} session. Your next message will have a clean context."
            )
            return

        # Command: /compact [disk|undo]
        if body_clean.lower() in ["/compact", "/compact disk", "/compact undo"]:
            sub_c = body_clean.lower().split()[1] if len(body_clean.split()) > 1 else ""
            agent_name, _mode = resolve_agent(session_key, target_chat)
            if agent_name != "agy":
                send_whatsapp_message(
                    target_chat,
                    f"⚠️ `/compact` solo está disponible en modo *AGY* (modo actual: `{agent_name}`)."
                )
                return
            with lock:
                conv_entry = user_conversations.get(session_key)
                conv_id = conv_entry.get("id") if isinstance(conv_entry, dict) else None
                active_model = user_models.get(session_key, DEFAULT_MODEL)
            if not conv_id:
                send_whatsapp_message(
                    target_chat,
                    "⚠️ No hay una conversación activa de AGY para compactar."
                )
                return

            interrupt_active_turn(session_key, reason="Compacting conversation")
            evict_warm_worker(session_key, reason="compacting conversation")

            # Disk-only compaction or undo via `agy conversations compact`
            if sub_c in ("disk", "undo"):
                is_undo = sub_c == "undo"
                action_label = "Restaurando backup de" if is_undo else "Compactando en disco"
                send_whatsapp_message(target_chat, f"🗜️ *{action_label}* `{conv_id[:8]}…`")
                cmd = [AGY_EXE, "conversations", "compact", "--undo" if is_undo else "--yes", conv_id]
                try:
                    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                    res = subprocess.run(
                        cmd, capture_output=True, text=True, encoding="utf-8",
                        errors="replace", env=get_agy_env(), timeout=120, creationflags=flags,
                    )
                    detail = ((res.stdout or "").strip() or (res.stderr or "").strip() or "(sin salida)")[:1500]
                    if res.returncode == 0:
                        done_label = "Backup restaurado" if is_undo else "Compactado en disco"
                        send_whatsapp_message(target_chat, f"✅ *{done_label}* (`{conv_id[:8]}`)\n\n```\n{detail}\n```")
                    else:
                        send_whatsapp_message(target_chat, f"❌ *Error* (exit {res.returncode}):\n\n```\n{detail}\n```")
                except Exception as e:
                    send_whatsapp_message(target_chat, f"❌ *Error:* `{e}`")
                return

            # Real LLM context compaction: summarize active conversation -> seed fresh conversation
            send_whatsapp_message(
                target_chat,
                f"🗜️ *Compactando contexto* de `{conv_id[:8]}…` (resumiendo y abriendo sesión limpia)"
            )
            typing_ind = ContinuousTyping(target_chat)
            typing_ind.start()
            try:
                flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
                sum_prompt = (
                    "Produce a concise, high-signal compaction summary of our entire conversation so far "
                    "so a fresh session can continue seamlessly without losing any context. Include: "
                    "(1) Main goal & current state, (2) Key technical decisions, file paths, URLs, credentials/config names, "
                    "(3) Completed work, (4) Open issues or next steps. Do NOT call any tools; output ONLY the summary."
                )
                sum_cmd = [
                    AGY_EXE, "-p", sum_prompt,
                    "--conversation", conv_id,
                    "--model", active_model,
                    "--dangerously-skip-permissions",
                    "--disable-slash-commands",
                    "--output-format", "json",
                ]
                res_sum = subprocess.run(
                    sum_cmd, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", env=get_agy_env(), timeout=180, creationflags=flags,
                )
                summary_text = ""
                for line in reversed((res_sum.stdout or "").splitlines()):
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            summary_text = (json.loads(line).get("response") or "").strip()
                            break
                        except Exception:
                            pass
                if not summary_text:
                    err_detail = ((res_sum.stderr or "").strip() or (res_sum.stdout or "").strip() or f"exit {res_sum.returncode}")[:600]
                    send_whatsapp_message(target_chat, f"❌ *No se pudo resumir la conversación:*\n```\n{err_detail}\n```")
                    return

                # Seed a brand-new conversation with the compacted summary
                seed_prompt = (
                    f"[COMPACTED CONTEXT FROM PREVIOUS CONVERSATION {conv_id[:8]}]\n\n"
                    f"{summary_text}\n\n"
                    "Acknowledge briefly in one sentence that you have the compacted context and are ready to continue. Do not call any tools."
                )
                seed_cmd = [
                    AGY_EXE, "-p", seed_prompt,
                    "--model", active_model,
                    "--dangerously-skip-permissions",
                    "--disable-slash-commands",
                    "--output-format", "json",
                ]
                res_seed = subprocess.run(
                    seed_cmd, capture_output=True, text=True, encoding="utf-8",
                    errors="replace", env=get_agy_env(), timeout=120, creationflags=flags,
                )
                new_cid = ""
                new_tokens = 0
                for line in reversed((res_seed.stdout or "").splitlines()):
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            j = json.loads(line)
                            new_cid = j.get("conversation_id") or ""
                            u = j.get("usage") or {}
                            new_tokens = int(u.get("input_tokens") or 0) + int(u.get("cache_read_tokens") or 0)
                            break
                        except Exception:
                            pass
                if not new_cid:
                    err_detail = ((res_seed.stderr or "").strip() or (res_seed.stdout or "").strip() or f"exit {res_seed.returncode}")[:600]
                    send_whatsapp_message(target_chat, f"❌ *No se pudo crear la nueva conversación compactada:*\n```\n{err_detail}\n```")
                    return

                with lock:
                    user_conversations[session_key] = {
                        "id": new_cid,
                        "source": "agy",
                        "title": f"Compacted from {conv_id[:8]}",
                    }
                    chat_history[session_key] = True
                    chat = agent_state["chats"].setdefault(session_key, {})
                    chat["generation"] = int(chat.get("generation", 1)) + 1
                    save_sessions()
                    save_agent_state()

                prewarm_session_worker(session_key)
                tok_note = f" (~`{new_tokens:,}` tokens)" if new_tokens else ""
                send_whatsapp_message(
                    target_chat,
                    f"✅ *Contexto compactado*\n"
                    f"• Anterior: `{conv_id[:8]}` (guardada en `/conversation`)\n"
                    f"• Nueva: `{new_cid[:8]}`{tok_note}\n\n"
                    f"Ya puedes continuar normalmente con memoria intacta."
                )
            except subprocess.TimeoutExpired:
                send_whatsapp_message(target_chat, "⏱️ `/compact` excedió el tiempo límite.")
            except Exception as e:
                send_whatsapp_message(target_chat, f"❌ *Error al compactar:* `{e}`")
            finally:
                typing_ind.stop()
            return

        # Command: /token or /tokens
        if body_clean.lower() in ["/token", "/tokens"]:
            agent_name, _mode = resolve_agent(session_key, target_chat)
            if agent_name != "agy":
                send_whatsapp_message(
                    target_chat,
                    f"⚠️ `/token` solo está disponible en modo *AGY* (modo actual: `{agent_name}`)."
                )
                return
            with lock:
                conv_entry = user_conversations.get(session_key)
                conv_id = conv_entry.get("id") if isinstance(conv_entry, dict) else None
            if not conv_id:
                send_whatsapp_message(
                    target_chat,
                    "📊 *Contexto activo:* `0 tokens` (conversación nueva sin historial)."
                )
                return

            transcript_path = os.path.join(
                AGY_DIR, "data", "home", ".gemini", "antigravity-cli",
                "brain", conv_id, ".system_generated", "logs", "transcript.jsonl"
            )
            if not os.path.isfile(transcript_path):
                send_whatsapp_message(
                    target_chat,
                    f"⚠️ No se encontró `transcript.jsonl` para `{conv_id[:8]}`."
                )
                return

            try:
                last_pr = None
                total_steps = 0
                with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        total_steps += 1
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        if obj.get("type") == "PLANNER_RESPONSE":
                            last_pr = obj
                if not last_pr:
                    send_whatsapp_message(
                        target_chat,
                        f"📊 *Conversación* `{conv_id[:8]}`: aún sin turnos registrados."
                    )
                    return
                in_tok = int(last_pr.get("input_tokens") or 0)
                cache_tok = int(last_pr.get("cache_read_tokens") or 0)
                out_tok = int(last_pr.get("output_tokens") or 0)
                ctx_tok = in_tok + cache_tok
                model_used = last_pr.get("model") or "?"
                pct_1m = round((ctx_tok / 1_000_000) * 100.0, 1)
                send_whatsapp_message(
                    target_chat,
                    f"🧮 *Tokens en contexto* (`{conv_id[:8]}`)\n\n"
                    f"• *Contexto activo:* `{ctx_tok:,}` tokens ({pct_1m}% de 1M)\n"
                    f"• *Cacheados:* `{cache_tok:,}` · *Nuevos:* `{in_tok:,}`\n"
                    f"• *Última salida:* `{out_tok:,}` tokens\n"
                    f"• *Pasos:* `{total_steps}` · *Modelo:* `{model_used}`"
                )
            except Exception as e:
                send_whatsapp_message(target_chat, f"❌ Error leyendo tokens: `{e}`")
            return

        # Command: /conversation, /conv, /select, /choose, /pick (and any subcommands/hyphenated variants)
        cmd_lower = body_clean.lower()
        if (
            cmd_lower in [
                "/conversation", "/conversations", "/conv",
                "/select", "/choose", "/pick",
            ]
            or cmd_lower.startswith((
                "/conversation", "/conversations", "/conv",
                "/select", "/choose", "/pick",
            ))
        ):
            handle_conversation_command(target_chat, session_key, body_clean)
            return

        # Command: /switchagent (aliases: /agent, /harness)
        if body_clean.lower() in ["/switchagent", "/agent", "/harness"] or body_clean.lower().startswith(("/switchagent ", "/agent ", "/harness ")):
            arg = ""
            for prefix in ("/switchagent", "/agent", "/harness"):
                if body_clean.lower().startswith(prefix + " "):
                    arg = body_clean[len(prefix):].strip()
                    break
            switch_agent(session_key, target_chat, arg)
            return

        # Command: /accounts, /account ... (owner-only multi-account management)
        if (
            body_clean.lower() in ["/accounts", "/account"]
            or body_clean.lower().startswith(("/accounts ", "/account "))
        ):
            if not is_owner_account(session_key, target_chat):
                return
            if not AGY_ACCOUNTS_ENABLED:
                send_whatsapp_message(
                    target_chat,
                    "⚠️ accounts.ps1 no está en AGY_DIR\\Windows (¿release de AGY-Portable muy vieja?).",
                )
                return
            with lock:
                if session_key in _account_cmd_inflight:
                    send_whatsapp_message(target_chat, "⏳ Ya hay un comando /account en curso, espera unos segundos...")
                    return
                _account_cmd_inflight.add(session_key)

            def _run_account_bg(tc=target_chat, sk=session_key, bc=body_clean):
                try:
                    _handle_account_command(tc, sk, bc)
                except Exception as exc:
                    print(f"[Bridge] Error in /account background handler: {exc}", flush=True)
                    send_whatsapp_message(tc, f"⚠️ Error en /account: {exc}")
                finally:
                    with lock:
                        _account_cmd_inflight.discard(sk)

            threading.Thread(target=_run_account_bg, daemon=True).start()
            return

        # Command: /host, /hosts (SSH target selector, owner-only)
        if body_clean.lower() in ["/host", "/hosts"] or body_clean.lower().startswith(("/host ", "/hosts ")):
            h_arg = body_clean.split(maxsplit=1)[1].strip() if " " in body_clean else ""
            handle_host_command(target_chat, session_key, h_arg)
            return

        # Command: /grab, /pull, /download (fetch file from active SSH host into WhatsApp, owner-only)
        if body_clean.lower() in ["/grab", "/pull", "/download"] or body_clean.lower().startswith(("/grab ", "/pull ", "/download ")):
            g_arg = body_clean.split(maxsplit=1)[1].strip() if " " in body_clean else ""
            handle_grab_command(target_chat, session_key, g_arg)
            return

        # Command: /ssh [host] <cmd> (one-shot SSH execution without leaving AGY/Hermes, owner-only)
        if body_clean.lower() == "/ssh" or body_clean.lower().startswith("/ssh "):
            if not is_owner_account(session_key, target_chat):
                send_whatsapp_message(target_chat, "🛑 El comando /ssh está restringido al propietario.")
                return
            ssh_rest = body_clean[4:].strip() if len(body_clean) > 4 else ""
            if not ssh_rest:
                send_whatsapp_message(
                    target_chat,
                    "💻 Uso rápido: /ssh <comando>  o  /ssh <t450|t470|mac> <comando>\n"
                    "Para entrar en modo SSH interactivo continuo usa: /switchagent ssh",
                )
                return
            override_h = None
            ssh_cmd = ssh_rest
            parts_ssh = ssh_rest.split(maxsplit=1)
            if len(parts_ssh) > 1 and (parts_ssh[0].lower() in ("t450", "t470", "mac") or "@" in parts_ssh[0]):
                override_h = parts_ssh[0]
                ssh_cmd = parts_ssh[1]
            threading.Thread(
                target=run_ssh_turn,
                args=(ssh_cmd, target_chat, session_key, 1, override_h, None, None),
                daemon=True,
            ).start()
            return

        # Command: /help
        if body_clean.lower() in ["/help", "/commands"]:
            send_whatsapp_message(target_chat, get_help_message())
            return

        # Command: /model (alias: /models)
        if body_clean.lower() in ("/model", "/models") or body_clean.lower().startswith(("/model ", "/models ")):
            agent_name, _mode = resolve_agent(session_key, target_chat)
            parts = body_clean.split(maxsplit=1)
            arg = parts[1].strip() if len(parts) > 1 else ""

            if agent_name == "ssh":
                handle_host_command(target_chat, session_key, arg)
                return

            if agent_name == "hermes":
                if not arg:
                    send_whatsapp_message(target_chat, format_hermes_models(session_key))
                    return
                tokens = arg.split()
                model_arg = tokens[0]
                level_arg = tokens[1].lower() if len(tokens) > 1 else ""
                matched = None
                for m_id, label in HERMES_MODELS:
                    if model_arg.lower() == m_id.lower() or model_arg.lower() == label.lower() or model_arg.lower() in m_id.lower():
                        matched = m_id
                        break
                if not matched:
                    avail = ", ".join(m_id for m_id, _ in HERMES_MODELS)
                    send_whatsapp_message(target_chat, f"⚠️ *Unknown Hermes model:* `{model_arg}`\nAvailable: {avail}")
                    return
                if level_arg and level_arg not in REASONING_LEVELS:
                    send_whatsapp_message(
                        target_chat,
                        f"⚠️ *Unknown thinking level:* `{level_arg}`\nAvailable: " + ", ".join(REASONING_LEVELS),
                    )
                    return
                with lock:
                    chat = agent_state["chats"].setdefault(session_key, {})
                    chat["hermes_model"] = matched
                    save_agent_state()
                if level_arg:
                    set_hermes_reasoning(session_key, matched, level_arg)
                level_label = get_hermes_reasoning(session_key, matched) or "default"
                send_whatsapp_message(
                    target_chat,
                    f"🤖 *Hermes model switched to:* `{matched}`\n🧠 *Thinking:* `{level_label}`\nTakes effect on the next message.",
                )
                return

            # AGY path
            with lock:
                active_model = user_models.get(session_key, DEFAULT_MODEL)
            if not arg:
                send_whatsapp_message(target_chat, format_model_list(active_model))
                return
            if arg.lower() == "refresh":
                typing_indicator = ContinuousTyping(target_chat)
                typing_indicator.start()
                try:
                    reply = format_model_list(active_model, force_refresh=True)
                finally:
                    typing_indicator.stop()
                send_whatsapp_message(target_chat, reply)
                return

            # Find matching model from dynamic list (exact, element/numberless shortcut, or substring)
            models = fetch_dynamic_models()
            matched_id, matched_label = _resolve_agy_model(arg, models)

            if matched_id:
                with lock:
                    user_models[session_key] = matched_id
                    save_sessions()
                evict_warm_worker(session_key, reason=f"model switched to {matched_id}")
                prewarm_session_worker(session_key)
                send_whatsapp_message(
                    target_chat,
                    f"🤖 *Model Switched:* *{matched_label}*"
                )
            else:
                send_whatsapp_message(
                    target_chat,
                    f"⚠️ *Unknown Model:* `{arg}`\nSend `/model` to see the live list of models provided by AGY."
                )
            return

        # Command: /reasoning (aliases: /thinking, /effort)
        if body_clean.lower() in ["/reasoning", "/thinking", "/effort"] or body_clean.lower().startswith(("/reasoning ", "/thinking ", "/effort ")):
            agent_name, _mode = resolve_agent(session_key)
            arg = ""
            for prefix in ("/reasoning", "/thinking", "/effort"):
                if body_clean.lower().startswith(prefix + " "):
                    arg = body_clean[len(prefix):].strip().lower()
                    break
            if agent_name != "hermes":
                send_whatsapp_message(
                    target_chat,
                    "🧠 On AGY, the thinking level is part of the model name. Use `/model <name>` with `-low`, `-medium`, or `-high` (e.g. `/model claude-sonnet-5-5-high`).",
                )
                return
            if not arg:
                model = _hermes_active_model_key(session_key)
                current = get_hermes_reasoning(session_key) or "default"
                send_whatsapp_message(
                    target_chat,
                    f"🧠 *Thinking for* `{model}`: `{current}`\nOptions: " + ", ".join(REASONING_LEVELS) + "\nUse: `/reasoning <level>`",
                )
                return
            if arg not in REASONING_LEVELS:
                send_whatsapp_message(
                    target_chat,
                    f"⚠️ *Unknown thinking level:* `{arg}`\nAvailable: " + ", ".join(REASONING_LEVELS),
                )
                return
            model = _hermes_active_model_key(session_key)
            set_hermes_reasoning(session_key, model, arg)
            send_whatsapp_message(target_chat, f"🧠 *Thinking for* `{model}` set to `{arg}`.\nTakes effect on the next message.")
            return

        # Command: /status
        if body_clean.lower() == "/status":
            with lock:
                rem = max(0, int(INACTIVITY_TIMEOUT_SECONDS - (time.time() - active_sessions.get(session_key, time.time()))))
                has_hist = chat_history.get(session_key, False)
                bound_conv = user_conversations.get(session_key)
            agent_name, _mode = resolve_agent(session_key, target_chat)
            if agent_name == "agy":
                with lock:
                    active_model = user_models.get(session_key, DEFAULT_MODEL)
                wstat = warm_pool.status_for(session_key) if warm_pool is not None else {"warm": False}
                w_line = f"• *Warm Worker:* Active (PID {wstat['pid']}, {wstat['turns']} turns)\n" if wstat.get("warm") else "• *Warm Worker:* Standby (spawns on next message)\n"
                thinking_line = w_line
            elif agent_name == "ssh":
                h = get_ssh_host(session_key)
                c = get_ssh_cwd(session_key, h) or "~"
                active_model = f"host:{h}"
                thinking_line = f"• *SSH CWD:* `{c}`\n"
            else:
                active_model = get_hermes_model(session_key) or "deepseek-flash"
                thinking_line = f"• *Thinking:* `{get_hermes_reasoning(session_key) or 'default'}`\n"
            conv_line = ""
            if bound_conv and agent_name == "agy":
                b_title = bound_conv.get("title", "Untitled")
                b_id = bound_conv.get("id", "")
                b_src = bound_conv.get("source", "agy").upper()
                short_id = f"{b_id[:8]}...{b_id[-4:]}" if len(b_id) > 16 else b_id
                conv_line = f"• *Conversation:* {b_title} (`{short_id}`) [{b_src}]\n"
            if INACTIVITY_TIMEOUT_SECONDS <= 0:
                lock_line = "• *Auto-lock:* Disabled (Permanent Session)\n"
            else:
                mins = rem // 60
                secs = rem % 60
                lock_line = f"• *Auto-lock in:* {mins}m {secs}s\n"
            send_whatsapp_message(
                target_chat,
                f"🟢 *Agent Status: Active*\n"
                f"• *Agent:* {agent_name}\n"
                f"• *Model / Target:* `{active_model}`\n"
                f"{thinking_line}"
                f"{conv_line}"
                f"• *Context Active:* {'Yes (continuing)' if has_hist else 'No (fresh turn)'}\n"
                f"{lock_line}\n"
                f"Commands: `/switchagent`, `/model`, `/host`, `/grab`, `/ssh`, `/clear`, `/lock`, `/help`"
            )
            return

        active_agent_now, _ = resolve_agent(session_key, target_chat)

        # Strict Slash Command Interceptor:
        # In SSH mode, allow absolute UNIX paths like `/usr/bin/python3` or `/etc/hosts` (2+ slashes in first token)
        # to pass straight through to the shell while still catching mistyped single-slash bot commands!
        if body_clean.startswith("/"):
            cmd_token = body_clean.split()[0]
            is_unix_path_in_ssh = (active_agent_now == "ssh" and cmd_token.count("/") >= 2 and not cmd_token.startswith("///"))
            if not is_unix_path_in_ssh:
                send_whatsapp_message(
                    target_chat,
                    f"⚠️ *Comando desconocido o inválido:* `{cmd_token}`\n\nUsa `/help` para ver la lista de comandos disponibles."
                )
                return

        # Conversational Selector / Paging Interceptor:
        # If the user was just shown a conversation list, check if this message is a selector
        # (e.g. "1", "#2", "select 3", "next", "prev", "page 2")
        if active_agent_now != "ssh" and try_handle_conversation_selector(target_chat, session_key, body_clean):
            return

        # Document / Media Handling (single or multiple attachments)
        actual_prompt = body_clean
        media_paths = list(media_paths or [])
        if media_dict:
            typing_indicator = ContinuousTyping(target_chat)
            typing_indicator.start()
            try:
                saved_path, _mime = download_media_file(media_dict)
            finally:
                typing_indicator.stop()

            if saved_path:
                media_paths.append(saved_path)
            else:
                send_whatsapp_message(target_chat, "⚠️ Failed to download the attached file from WhatsApp.")
                return

        unique_media_paths = []
        if media_paths:
            seen = set()
            for p in media_paths:
                key = os.path.normcase(os.path.abspath(str(p)))
                if key not in seen:
                    seen.add(key)
                    unique_media_paths.append(p)
            print(f"[Bridge] [{session_key}] Attachments: {len(unique_media_paths)} file(s)", flush=True)
            # Only wrap in English LLM prompt when NOT in SSH mode; SSH mode stages $FILE directly!
            if active_agent_now != "ssh":
                file_block = "\n".join(f"- {p}" for p in unique_media_paths)
                if actual_prompt:
                    actual_prompt = f"The user provided the following attached file(s):\n{file_block}\n\nUser's prompt: {actual_prompt}"
                else:
                    actual_prompt = f"The user provided the following attached file(s):\n{file_block}\n\nPlease inspect, read, and summarize or analyze them."

        if not actual_prompt and not (active_agent_now == "ssh" and unique_media_paths):
            return

        # Instant Preemption: if a previous task is active for this chat, interrupt it immediately
        had_interrupted_turn = False
        old_turn = interrupt_active_turn(session_key, reason="Interrupted by new prompt")
        if old_turn:
            had_interrupted_turn = True
            send_whatsapp_message(target_chat, "⚠️ *[Interrumpido por nuevo mensaje]*")
            time.sleep(0.35)

        new_turn = ActiveTurn(session_key, target_chat, actual_prompt)
        with lock:
            active_turns[session_key] = new_turn
            running_chats.add(session_key)

        try:
            with lock:
                active_model = user_models.get(session_key, DEFAULT_MODEL)
                continue_session = chat_history.get(session_key, False)
                # If we interrupted a running turn, always use --continue to preserve context
                if had_interrupted_turn:
                    continue_session = True
                chat = get_chat_agent(session_key)
                generation = chat.get("generation", 1)

            agent_name, _ = resolve_agent(session_key, target_chat)
            if agent_name == "agy":
                model_label = active_model
            elif agent_name == "ssh":
                model_label = "ssh:" + get_ssh_host(session_key)
            else:
                hm = get_hermes_model(session_key)
                hr = get_hermes_reasoning(session_key)
                model_label = "deepseek:" + (hm or "default") + "/" + (hr or "default")
            print(f"[Bridge] [{session_key}] agent={agent_name} model={model_label}: {actual_prompt[:60].replace(PASSPHRASE, '***')}...", flush=True)

            # Continuous typing indicator active for the entire prompt generation
            typing_indicator = ContinuousTyping(target_chat)
            new_turn.typing_indicator = typing_indicator
            typing_indicator.start()
            final_reply = None
            try:
                if agent_name == "ssh":
                    final_reply = run_ssh_turn(
                        actual_prompt,
                        target_chat,
                        session_key,
                        generation=generation,
                        media_paths=unique_media_paths,
                        turn=new_turn,
                    )
                elif agent_name == "hermes":
                    hermes_res = run_hermes_turn(actual_prompt, target_chat, session_key, generation)
                    if hermes_res.get("code") == "ok" and hermes_res.get("text"):
                        final_reply = hermes_res["text"]
                        if not hermes_res.get("streamed"):
                            send_whatsapp_message(target_chat, f"🤖 Hermes:\n{final_reply}")
                    else:
                        err = hermes_res.get("error") or "unknown error"
                        set_backend_cooldown("hermes", HERMES_COOLDOWN_DEFAULT_MINUTES * 60)
                        send_whatsapp_message(target_chat, f"⚠️ Hermes error: {err}")
                        send_whatsapp_message(target_chat, "💡 Use /switchagent to switch to AGY.")
                else:
                    req_bucket = agy_accounts.model_quota_bucket(active_model) if AGY_ACCOUNTS_ENABLED else "gemini"
                    # Proactive pre-flight rotation: if active profile is at 0% for this bucket (gemini vs claude), switch before hitting 429
                    if AGY_ACCOUNTS_ENABLED and accounts_auto_enabled() and not new_turn.is_interrupted.is_set():
                        try:
                            cur_info_pre, _ = agy_accounts.current_account()
                            cur_name_pre = (cur_info_pre or {}).get("profile") or ""
                            if cur_name_pre:
                                cur_q = agy_accounts.get_profile_quota(cur_name_pre)
                                b_info = (cur_q or {}).get(req_bucket)
                                if b_info is not None and b_info.get("pct", 100) <= 0.5:
                                    profiles_pre, _ = agy_accounts.list_profiles()
                                    best_cand = None
                                    best_pct = 0.5
                                    for p in profiles_pre:
                                        pname = p.get("name")
                                        if not pname or pname == cur_name_pre or not p.get("has_credential"):
                                            continue
                                        if account_cooldown_remaining(pname, bucket=req_bucket) > 0:
                                            continue
                                        pq = agy_accounts.get_profile_quota(pname)
                                        pb = (pq or {}).get(req_bucket)
                                        ppct = pb.get("pct", 0) if pb else 0
                                        if ppct > best_pct:
                                            best_pct = ppct
                                            best_cand = pname
                                    if best_cand:
                                        send_whatsapp_message(
                                            target_chat,
                                            f"⚡ Cuota {req_bucket} en 0% en *{cur_name_pre}*. Cambiando proactivamente a *{best_cand}* ({int(round(best_pct))}%)...",
                                        )
                                        evict_all_warm_workers(reason=f"proactive quota rotate {cur_name_pre} -> {best_cand}")
                                        rc_pre, out_pre = agy_accounts.activate(best_cand)
                                        print(f"[Bridge] [Accounts] proactive activate({best_cand}) rc={rc_pre} out={(out_pre or '').strip()[:200]}", flush=True)
                        except Exception as pre_exc:
                            print(f"[Bridge] [Accounts] proactive quota check skipped: {pre_exc}", flush=True)

                    final_reply = _run_agy_turn(actual_prompt, target_chat, session_key, active_model, continue_session, new_turn, typing_indicator)
                    agy_meta = getattr(new_turn, "last_agy_meta", None) or {}
                    quota_triggered = bool(agy_meta.get("is_quota"))
                    if quota_triggered:
                        reset_secs = parse_reset_seconds(final_reply) or (AGY_QUOTA_COOLDOWN_HOURS * 3600)
                        rotated = False
                        rotation_notified = False
                        if AGY_ACCOUNTS_ENABLED:
                            cur_info, _ = agy_accounts.current_account()
                            cur_name = (cur_info or {}).get("profile") or ""
                            if cur_name:
                                set_account_cooldown(cur_name, reset_secs, bucket=req_bucket)
                            candidate = None
                            if accounts_auto_enabled() and not new_turn.is_interrupted.is_set():
                                profiles, _err = agy_accounts.list_profiles()
                                candidates = [
                                    p.get("name")
                                    for p in profiles
                                    if p.get("has_credential")
                                    and p.get("name") != cur_name
                                    and account_cooldown_remaining(p.get("name") or "", bucket=req_bucket) <= 0
                                ]
                                candidate = candidates[0] if candidates else None
                            if candidate:
                                send_whatsapp_message(
                                    target_chat,
                                    f"↪️ Cuota {req_bucket} agotada en *{cur_name or 'cuenta actual'}*. Cambiando a *{candidate}* y reintentando...",
                                )
                                evict_all_warm_workers(reason=f"quota rotate {cur_name} -> {candidate}")
                                rc, _out = agy_accounts.activate(candidate)
                                print(f"[Bridge] [Accounts] activate({candidate}) rc={rc} out={(_out or '').strip()[:200]}", flush=True)
                                if rc == 0:
                                    retry_reply = _run_agy_turn(actual_prompt, target_chat, session_key, active_model, continue_session, new_turn, typing_indicator)
                                    retry_meta = getattr(new_turn, "last_agy_meta", None) or {}
                                    if retry_meta.get("is_quota"):
                                        set_account_cooldown(candidate, parse_reset_seconds(retry_reply) or (AGY_QUOTA_COOLDOWN_HOURS * 3600), bucket=req_bucket)
                                        final_reply = None
                                        rotation_notified = True
                                        send_whatsapp_message(target_chat, f"💡 La otra cuenta también agotó su cuota de {req_bucket}. Usa /switchagent para cambiar a Hermes.")
                                    else:
                                        rotated = True
                                        final_reply = retry_reply
                                else:
                                    final_reply = None
                                    rotation_notified = True
                                    send_whatsapp_message(target_chat, "⚠️ No se pudo cambiar de cuenta. Usa /switchagent para cambiar a Hermes.")
                        if not rotated and (final_reply is None or quota_triggered):
                            set_backend_cooldown("agy", reset_secs)
                            if not rotation_notified:
                                send_whatsapp_message(target_chat, "💡 AGY quota reached. Use /switchagent to switch to Hermes.")
            finally:
                typing_indicator.stop()

            if new_turn.is_interrupted.is_set():
                print(f"[Bridge] [{session_key}] Turn was preempted/interrupted, skipping post-run state update.", flush=True)
                return

            with lock:
                # Refresh inactivity timestamp on completion so long runs don't eat into user timeout
                if session_key in active_sessions:
                    active_sessions[session_key] = time.time()
                if agent_name != "ssh" and final_reply and not str(final_reply).startswith("⚠️"):
                    chat_history[session_key] = True
                save_sessions()

            # Keep the active profile's credential snapshot fresh (tokens get
            # refreshed by the CLI after successful turns).
            if agent_name == "agy" and final_reply and not str(final_reply).startswith("⚠️"):
                if AGY_ACCOUNTS_ENABLED and os.path.isdir(ACCOUNTS_DIR):
                    try:
                        agy_accounts.refresh_active()
                    except Exception as e:
                        print(f"[Bridge] account snapshot refresh failed: {e}", flush=True)
        finally:
            new_turn.is_completed.set()
            with lock:
                if active_turns.get(session_key) is new_turn:
                    del active_turns[session_key]
                    running_chats.discard(session_key)
        return

    # Not authenticated: check for passphrase
    if body_clean == PASSPHRASE:
        with lock:
            session_locked.pop(session_key, None)
            active_sessions[session_key] = now
            session_targets[session_key] = target_chat
            save_sessions()
        welcome_msg = "🔓 *Access Granted!*"
        print(f"[Bridge] Authorized access for {session_key} ({sender_name})", flush=True)
        send_whatsapp_message(target_chat, welcome_msg)
        return
    else:
        # STRICT STEALTH MODE:
        # When unauthenticated and the passphrase does not match, silently ignore the message.
        # This applies to all contacts including owner/self, allowing personal files and notes
        # to be sent in self-chat without triggering agent responses or lock prompts.
        print(f"[Bridge] Silently ignoring unauthenticated message for {session_key} (stealth mode: no passphrase match)", flush=True)
        return

def handle_webhook_payload(post_data):
    """Processes incoming WAHA webhook JSON asynchronously off the HTTP server thread."""
    try:
        event_data = json.loads(post_data.decode("utf-8", errors="replace"))
    except Exception:
        return

    event_type = event_data.get("event")
    if event_type not in ["message", "message.any"]:
        return

    payload = event_data.get("payload", {})
    msg_id = payload.get("id")
    from_me = payload.get("fromMe", False)
    from_chat = payload.get("from", "") or ""
    to_chat = payload.get("to", "") or ""
    body = payload.get("body", "") or ""
    has_media = payload.get("hasMedia", False)
    media_dict = payload.get("media") if has_media else None
    location_dict = payload.get("location")
    if isinstance(location_dict, dict) and location_dict.get("latitude") is not None and location_dict.get("longitude") is not None:
        try:
            lat_v = float(location_dict["latitude"])
            lon_v = float(location_dict["longitude"])
            loc_tag = f"[Ubicación GPS: {lat_v:.7f},{lon_v:.7f}]"
            clean_body = "" if (isinstance(body, str) and body.strip().startswith("/9j/")) else body
            body = f"{loc_tag} {clean_body}".strip() if clean_body else loc_tag
        except (TypeError, ValueError):
            pass

    # Ignore if both body and media are empty
    if not body and not has_media:
        return

    body_stripped = body.strip() if isinstance(body, str) else ""

    # 1. ANTI-RECURSION: Ignore any message starting with a known bot prefix
    if body_stripped.startswith(BOT_PREFIXES):
        return

    # Extract canonical message ID string
    msg_id_str = ""
    if isinstance(msg_id, dict):
        msg_id_str = str(msg_id.get("_serialized") or msg_id.get("id") or "")
    elif msg_id:
        msg_id_str = str(msg_id)

    # 2. ANTI-RECURSION & DEDUPLICATION: Check bot sent caches and already-processed webhook IDs
    with lock:
        if body_stripped and body_stripped in bot_sent_texts:
            return
        if msg_id_str and msg_id_str in bot_sent_ids:
            return
        if isinstance(msg_id, dict):
            if str(msg_id.get("_serialized")) in bot_sent_ids or str(msg_id.get("id")) in bot_sent_ids:
                return
        if msg_id_str:
            if msg_id_str in processed_msg_ids:
                return
            processed_msg_ids.append(msg_id_str)

    # 3. Ignore group chats and status broadcasts
    if from_chat.endswith("@g.us") or to_chat.endswith("@g.us") or "status@broadcast" in (from_chat, to_chat):
        return

    # 3.5. WaHarness Isolated CLI Channel (Mac <-> T450 over self-chat)
    # Intercept !WAH_ / !CLI_ packets BEFORE @lid filtering and BEFORE normal
    # "self" session routing so companion-device (Baileys) traffic never gets
    # dropped by @lid rules and never collides with the WhatsApp assistant session.
    if body_stripped.startswith(("!WAH_PROMPT:", "!WAH_TOOL_RES:", "!WAH_CMD:", "!WAH_POLL:", "!WAH_CHUNK:", "!CLI_PROMPT:", "!CLI_TOOL_RES:")):
        base_from = from_chat.split(":")[0] + ("@" + from_chat.split("@")[1] if "@" in from_chat else "")
        base_to = to_chat.split(":")[0] + ("@" + to_chat.split("@")[1] if "@" in to_chat else "")
        if from_me or (base_from in MY_ACCOUNTS) or (base_to in MY_ACCOUNTS):
            if waharness_backend is not None:
                wah_target = "5218135537757@c.us"
                for acc in MY_ACCOUNTS:
                    if acc.endswith("@c.us"):
                        wah_target = acc
                        break
                print(f"[Bridge] Routing WaHarness packet ({body_stripped[:28]}...) to isolated backend", flush=True)
                threading.Thread(
                    target=waharness_backend.handle_packet,
                    args=(wah_target, body_stripped, _send_whatsapp_single_message),
                    daemon=True,
                ).start()
            return

    # 3.6. WaTunnel Isolated Zero-Rate HTTP/DNS Tunnel (Android/Termux <-> T450)
    if body_stripped.startswith("!WTUN_REQ:"):
        base_from = from_chat.split(":")[0] + ("@" + from_chat.split("@")[1] if "@" in from_chat else "")
        base_to = to_chat.split(":")[0] + ("@" + to_chat.split("@")[1] if "@" in to_chat else "")
        if from_me or (base_from in MY_ACCOUNTS) or (base_to in MY_ACCOUNTS):
            wtun_target = "5218135537757@c.us"
            for acc in MY_ACCOUNTS:
                if acc.endswith("@c.us"):
                    wtun_target = acc
                    break
            def _fwd_wtun(chat_t, body_t):
                try:
                    import urllib.request as _ur
                    req = _ur.Request(
                        "http://127.0.0.1:5065/webhook",
                        data=json.dumps({"payload": {"from": chat_t, "body": body_t}}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    _ur.urlopen(req, timeout=30).read()
                except Exception as exc:
                    print(f"[Bridge] WaTunnel forward error: {exc}", flush=True)
            threading.Thread(target=_fwd_wtun, args=(wtun_target, body_stripped), daemon=True).start()
            return

    # 4. Detect self-messages vs external messages
    is_self = (from_chat in MY_ACCOUNTS) and (not to_chat or to_chat in MY_ACCOUNTS)
    if not is_self and from_chat and from_chat == to_chat:
        is_self = True

    if is_self:
        # Anti-recursion is already enforced above via BOT_PREFIXES, bot_sent_texts,
        # bot_sent_ids, and processed_msg_ids. Allow @lid so NOWEB (Baileys) self-chat works.
        target_chat = to_chat or from_chat
    elif from_me:
        # Outgoing message sent by the user/API to an external contact -> ignore
        return
    else:
        # Incoming message from an external contact
        target_chat = from_chat

    if not target_chat:
        return

    sender_name = payload.get("_data", {}).get("notifyName", "User")
    msg_ts = payload.get("timestamp")
    try:
        msg_ts = float(msg_ts) if msg_ts is not None else None
    except (TypeError, ValueError):
        msg_ts = None
    safe_body = body.replace(PASSPHRASE, "***") if isinstance(body, str) else ""
    print(f"[Bridge] Webhook incoming from {from_chat} (media={has_media}): {safe_body[:50]!r}", flush=True)

    dispatch_message(target_chat, body, sender_name, media_dict, msg_timestamp=msg_ts)

class BridgeHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

class WebhookHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        resp = json.dumps({
            "status": "running",
            "service": "WAHA-AGY-Bridge",
            "waharness_backend": waharness_backend is not None,
            "waharness_rpc_port": getattr(waharness_backend, "RPC_PORT", 5056) if waharness_backend is not None else None,
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(resp)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(resp)

    def do_POST(self):
        try:
            content_length = int(self.headers.get("Content-Length", 0))
            post_data = self.rfile.read(content_length) if content_length > 0 else b""
        except Exception:
            post_data = b""

        # Respond immediately to WAHA with 200 OK before any locking or processing
        resp = b'{"status":"ok"}'
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(resp)
            self.wfile.flush()
        except Exception:
            pass

        if post_data:
            t = threading.Thread(target=handle_webhook_payload, args=(post_data,), daemon=True)
            t.start()

    def log_message(self, format, *args):
        # Mute standard HTTP request access logging
        pass

def check_and_notify_restart():
    restart_marker = os.path.join(BASE_DIR, ".restart_notify")
    if os.path.exists(restart_marker):
        try:
            with open(restart_marker, "r", encoding="utf-8") as rf:
                rdata = json.load(rf)
            notify_chat = rdata.get("chat_id")
            if notify_chat:
                time.sleep(2)
                with lock:
                    active_mod = user_models.get(canonical_chat_id(notify_chat), DEFAULT_MODEL)
                msg = (
                    "🟢 *AGY Tunnel Restarted Successfully*\n\n"
                    "Bridge is online, locks cleared, and service is operational.\n"
                    f"• *Active Model:* `{active_mod}`\n"
                    "• *Timeout Watchdog:* 10 minutes\n\n"
                    "Send any prompt or command to continue."
                )
                send_whatsapp_message(notify_chat, msg)
        except Exception as e:
            print(f"[Bridge] Error handling restart notify: {e}", flush=True)
        finally:
            try:
                if os.path.exists(restart_marker):
                    os.remove(restart_marker)
            except Exception:
                pass

def enforce_singleton_and_logging():
    """Terminates any duplicate agy_bridge.py or supervisor.py processes and tees output to bridge_stdout.log."""
    my_pid = os.getpid()
    try:
        ps_kill = (
            f"Get-CimInstance Win32_Process | Where-Object {{ "
            f"$_.Name -like 'python*' -and "
            f"($_.CommandLine -like '*agy_bridge.py*' -or $_.CommandLine -like '*supervisor.py*') "
            f"-and $_.ProcessId -ne {my_pid} }} | ForEach-Object {{ "
            f"try {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }} catch {{}} }}"
        )
        subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_kill],
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=8
        )
        time.sleep(0.5)
    except Exception:
        pass

    try:
        stdout_log = os.path.join(BASE_DIR, "bridge_stdout.log")
        stderr_log = os.path.join(BASE_DIR, "bridge_stderr.log")
        crash_log = os.path.join(BASE_DIR, "bridge_crash.log")
        sys.stdout = open(stdout_log, "a", encoding="utf-8", errors="replace", buffering=1)
        sys.stderr = open(stderr_log, "a", encoding="utf-8", errors="replace", buffering=1)
        global _crash_log_fh
        _crash_log_fh = open(crash_log, "a", encoding="utf-8", errors="replace", buffering=1)
        try:
            faulthandler.enable(file=_crash_log_fh, all_threads=True)
        except Exception:
            pass

        def _log_crash(kind, exc_type, exc_value, exc_tb):
            ts_s = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            text = f"\n[{ts_s}] UNHANDLED {kind} (PID={my_pid}):\n" + "".join(
                traceback.format_exception(exc_type, exc_value, exc_tb)
            )
            try:
                _crash_log_fh.write(text)
                _crash_log_fh.flush()
            except Exception:
                pass
            try:
                sys.stderr.write(text)
                sys.stderr.flush()
            except Exception:
                pass

        sys.excepthook = lambda t, v, tb: _log_crash("MAIN_EXCEPTION", t, v, tb)
        if hasattr(threading, "excepthook"):
            threading.excepthook = lambda args: _log_crash(
                f"THREAD_EXCEPTION({getattr(args.thread, 'name', '?')})",
                args.exc_type,
                args.exc_value,
                args.exc_traceback,
            )
        ts_start = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{ts_start}] === AGY Bridge starting (PID={my_pid}) ===", flush=True)
    except Exception:
        pass

def main():
    enforce_singleton_and_logging()
    sync_gemini_md()
    refresh_my_accounts()
    load_sessions()
    load_agent_state()
    fetch_dynamic_models()  # Pre-fetch models on startup
    prewarm_session_worker("self")  # Pre-warm owner AGY worker in background so Turn 1 is instant!

    try:
        ok, _why = hermes_available()
        if ok:
            hermes_backend.sync_context()
            print("[Bridge] Hermes context synced (GEMINI.md + skills).", flush=True)
        else:
            print(f"[Bridge] Hermes unavailable at startup: {_why}", flush=True)
    except Exception as e:
        print(f"[Bridge] Hermes sync error at startup: {e}", flush=True)

    watchdog_thread = threading.Thread(target=session_inactivity_watchdog, daemon=True)
    watchdog_thread.start()

    if waharness_backend is not None:
        try:
            waharness_backend.ensure_rpc_server()
        except Exception as e:
            print(f"[Bridge] Warning starting WaHarness RPC server: {e}", flush=True)

    threading.Thread(target=check_and_notify_restart, daemon=True).start()

    server_address = ("", PORT)
    httpd = BridgeHTTPServer(server_address, WebhookHandler)
    print("=" * 60, flush=True)
    print(f"[Bridge] WAHA <-> AGY Bridge running on port {PORT} (Multi-Threaded)", flush=True)
    print(f"[Bridge] My Accounts: {MY_ACCOUNTS}", flush=True)
    print("[Bridge] Security: Passphrase required (********)", flush=True)
    print(f"[Bridge] Inactivity Timeout: {INACTIVITY_TIMEOUT_SECONDS // 60} minutes", flush=True)
    print(f"[Bridge] AGY Executable: {AGY_EXE if os.path.exists(AGY_EXE) else AGY_DANGER_CMD}", flush=True)
    print("=" * 60, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping bridge server...", flush=True)
        httpd.server_close()

if __name__ == "__main__":
    main()
