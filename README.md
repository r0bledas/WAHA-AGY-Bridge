# WhatsApp Antigravity Bridge (`WAHA-AGY-Bridge`)

A lightweight, multi-threaded Python bridge that connects **WhatsApp** (via self-hosted [WAHA — WhatsApp HTTP API](https://waha.devlike.pro/)) to your machine's agents, allowing you to remotely control the machine, switch models and backends, and send/receive documents & images directly from WhatsApp.

Three agent backends, one bridge:

- **AGY** — Google Antigravity CLI (primary, `agy.exe` with persistent **Warm Worker Pool** via `warm_worker.py` to eliminate cold-start latency)
- **Hermes** - [Nous Research Hermes Agent](https://hermes-agent.nousresearch.com) headless CLI running on **DeepSeek** (alternative backend)
- **SSH** — Stateful in-chat terminal harness (`ssh_backend.py`, **owner-only**) supporting local PowerShell (`t450`), remote Windows SSH (`t470`), macOS (`mac`), and custom `user@host` targets with persistent `cwd`

`/switchagent` cycles or selects the backend per chat. There is **no automatic router**: you choose the agent explicitly, and a quota/error just tells you to switch. The Hermes backend follows the **same `GEMINI.md` instructions and the same skills** as the AGY setup - they are synced into the Hermes profile before every run.

---

## Features

- **Strict Stealth Passphrase Authentication**:
  - Works in both self-chat ("Message Yourself") and external chats.
  - Unauthenticated chats are **100% silent** (zero feedback) unless the exact passphrase (`BRIDGE_PASSPHRASE`) is sent.
  - Automatic session lock after **10 minutes** of inactivity (`INACTIVITY_TIMEOUT_SECONDS`).
- **Parallel `/btw` Side Queries**:
  - Ask side questions, check status, or query syntax while heavy tasks are running without killing active processes or polluting main conversation context.
- **Multi-Account Profile Management & Quota Auto-Rotation**:
  - Save, switch, and inspect multiple Google Antigravity profiles on the fly via Windows Credential Manager snapshots (`/accounts`, `/account use <name>`).
  - Automatic quota exhaustion detection and seamless failover rotation to the next ready profile.
- **Conversation Session Browsing & Resumption**:
  - Paginated interactive listing and switching across previous AGY sessions (`/conversation`, `/conversation-cli`, `/conversation-other`).
- **Multi-agent routing**:
  - `/switchagent` - cycle to the next agent; `/switchagent agy|hermes` to select; `/switchagent status` for health.
  - **Streaming Hermes replies**: token deltas are batched into readable chunks (~400 chars / 2.5 s quiet), with the final result deduplicated so nothing repeats. Tool progress shows the tool **and its command/path** (e.g. `⚙️ Ejecutando: terminal (echo ...)`).
  - Per-chat persistence across bridge restarts (`agent_state.json`).
  - AGY quota detection with parsed reset cooldowns (informational; you switch manually).
  - Hermes sessions continue per chat (named sessions with a generation counter; `/clear` starts a fresh one).
- **Live Dynamic Model Discovery (`/model`)** for AGY:
  - Queries `agy.exe models` directly from the Google CLI with a 1-hour cache and `/model refresh` support.
- **Full Media & Document Support**:
  - Incoming PDFs, code files, documents, and images are automatically downloaded from WAHA and passed to the active agent.
  - **Multi-image batching**: several images/captions sent in a burst are debounced and processed as ONE turn instead of interrupting each other.
  - Files can be sent back to WhatsApp via the `send_file.py` helper / WAHA's `/api/sendFile` endpoint.
- **Adaptive watchdogs (no more premature cutoffs)**:
  - AGY inactivity kill raised to 600 s and suspended while a tool is running (`AGY_TOOL_TIMEOUT_SECONDS`).
  - Hard ceiling raised to 1800 s (`AGY_MAX_PROMPT_TIMEOUT_SECONDS`).
  - Sessions with an active turn are no longer expired by the 10-minute lock.
- **Cumulative-response deduplication**:
  - AGY's final `result.response` is diffed against already-sent intermediates; only the new part is sent.
  - Tool notifications include file/command detail and identical notes are coalesced (`×N`).
- **Continuous WhatsApp Typing Indicators** while an agent is processing.
- **Multi-Threaded & Deadlock-Free Execution**:
  - Built on `ThreadingHTTPServer` with instant `200 OK` webhook acknowledgment, FIFO message deduplication, and Windows process-tree cleanup (`taskkill /F /T`).
- **Automatic `GEMINI.md` + skills synchronization**:
  - Syncs `GEMINI.md` into the portable AGY home directory, and into the Hermes profile + workspace.
  - Copies the bridge's skills (`C:\waha\.agents\skills`) into the Hermes profile so both agents share them.
- **Passphrase never logged**: startup banner and inbound message logging redact `BRIDGE_PASSPHRASE`.

---

## WhatsApp Slash Commands (Once Unlocked)

### 💬 Conversation & Session Browsing
| Command | Aliases / Subcommands | Description |
| :--- | :--- | :--- |
| `/conversation` | `/conversations`, `/conv` | View AGY conversations (paginated interactive list) |
| `/conversation next` | `/conversation prev`, `next`, `prev` | Browse next or previous conversation page |
| `/conversation p <#>` | `/conv p <#>` | Jump directly to page number `#` |
| `/conversation <1-10>` | Reply `1`, `2`, ..., `10` | Select and resume a conversation from the active page |
| `/conversation-cli` | `/conv-cli` | View and resume Host CLI (`agy`) conversations |
| `/conversation-other` | `/conv-other` | View and resume Desktop / IDE conversations |
| `/conversation new` | `/conv new`, `/conversation-new` | Unbind active conversation and start a clean session |
| `/conversation info` | `/conv info`, `/conversation-info` | Inspect active conversation metadata and conversation ID |

### 🤖 Multi-Agent & Backend Routing
| Command | Aliases | Description |
| :--- | :--- | :--- |
| `/switchagent` | `/agent`, `/harness` | Cycle between available agents (`agy` -> `hermes` -> `ssh`, owner-only for `ssh`) |
| `/switchagent agy` | `/agent agy` | Explicitly switch active backend to Google Antigravity |
| `/switchagent hermes` | `/agent hermes` | Explicitly switch active backend to Hermes (DeepSeek) |
| `/switchagent ssh` | `/agent ssh` | Explicitly switch active backend to stateful SSH terminal mode (owner-only) |
| `/switchagent status` | `/agent status` | Display current active agent, warm worker PID, and backend operational status |
| `/host [target]` | `/hosts` | View or switch SSH target (`t450`, `t470`, `mac`, or `user@host[:port]`) |
| `/grab <path>` | `/pull`, `/download` | Pull a file from the active SSH host directly into WhatsApp |
| `/ssh [host] <cmd>` | — | Run a one-shot terminal command without leaving AGY or Hermes |

### 👤 Multi-Account Management (Owner Only)
| Command | Subcommands | Description |
| :--- | :--- | :--- |
| `/accounts` | `/account`, `/account list`, `/account ls` | List all saved Google AGY profiles, credential status, and cooldowns |
| `/account use <name>` | `/account switch <name>` | Instantly switch active Google account profile in Windows Credential Manager |
| `/account save <name>` | — | Snapshot and save the currently authenticated AGY credentials as profile `<name>` |
| `/account add <name>` | — | Display step-by-step instructions to link a new Google account profile |
| `/account status` | — | View detailed metadata of the currently active account profile |
| `/account auto on` | `/account auto off` | Toggle automatic account rotation when AGY quota limits are reached |

### 🧠 Model Selection & Reasoning Configuration
| Command | Parameters / Aliases | Description |
| :--- | :--- | :--- |
| `/model` | `/models` | View live list of available models for active agent |
| `/model <name>` | — | Switch LLM model (e.g. `/model gemini-3.8-flash-low` or `/model deepseek-v4-pro`) |
| `/model <name> <level>`| — | Switch Hermes model + thinking level simultaneously (e.g. `/model deepseek-v4-pro high`) |
| `/model refresh` | — | Force refresh the cached dynamic model list from `agy.exe models` |
| `/reasoning` | `/thinking`, `/effort` | Show current thinking level for Hermes / DeepSeek |
| `/reasoning <level>` | — | Set Hermes thinking level: `none`, `low`, `high`, `max` (remembered per model) |

### ⚡ Execution Control, Side Queries & Maintenance
| Command | Aliases | Description |
| :--- | :--- | :--- |
| `/btw <question>` | `/btw ?`, `/btw status` | Ask an isolated side-question or check running status without killing active tasks or polluting context |
| `/stop` | `/cancel`, `/halt` | Immediately terminate the currently executing AGY or Hermes task |
| `/clear` | `/reset`, `/new` | Clear current chat context and start a clean session for the active agent |
| `/status` | — | Check remaining session timeout, active agent/model, thinking level, and conversation status |
| `/lock` | `/logout`, `/exit` | Manually lock the WhatsApp session immediately |
| `/restart` | `///restart` | Trigger safe WMI watchdog reboot of the bridge tunnel if unresponsive |
| `/help` | `/commands` | Display complete list of available WhatsApp commands |

---

## Tool Execution Notifications & Self Surgery Mode

- **Full Tool Command Visibility (Zero Truncation)**:
  - Both AGY and Hermes report tool invocations directly to WhatsApp in full without `(X...)` ellipsis truncation.
  - Commands, file paths, and parameter payloads are delivered completely so operators on WhatsApp can audit exact scripts and executions in real time.
- **Self Surgery Mode**:
  - When agents are tasked with maintaining, modifying, or repairing their own runtime (`agy_bridge.py`, `hermes_backend.py`, host daemons), they operate in **Self Surgery Mode**.
  - Enforces mandatory pre-flight syntax compilation (`python -m py_compile`), process lifeline preservation, permanent session lock preservation, and delayed non-blocking daemon reboots (`/restart`).

---

## Quick Start

1. **Configure Environment**:
   Copy `.env.example` to `.env` and fill in `WAHA_API_KEY`, `BRIDGE_PASSPHRASE`, and `AGY_DIR`:
   ```powershell
   Copy-Item .env.example .env
   ```

2. **Hermes backend (optional)**:
   Create the dedicated profile (CLI-only, no messaging channels):
   ```powershell
   hermes profile create wa --clone
   ```
   Ensure the profile has DeepSeek configured (inherited via `--clone`). Configure `HERMES_PROFILE`, `HERMES_WORKDIR`, and timeouts in `.env` if the defaults don't fit.

3. **Start WAHA Container**:
   ```powershell
   docker-compose up -d
   ```

4. **Start the Bridge**:
   ```powershell
   python -u agy_bridge.py
   ```
   Or double-click `start_bridge.bat`.

---

## Multi-agent configuration (`.env`)

```
DEFAULT_AGENT=agy                # initial agent (no auto router)
AGY_COOLDOWN_DEFAULT_HOURS=24
HERMES_ENABLED=true
HERMES_PROFILE=wa
HERMES_WORKDIR=C:\waha\workspace
HERMES_MODEL=                    # empty = profile default (deepseek-flash)
HERMES_IDLE_TIMEOUT_SECONDS=900
HERMES_MAX_RUNTIME_SECONDS=1800
HERMES_STREAM_TEXT=true
HERMES_STREAM_MIN_CHARS=400
HERMES_STREAM_DEBOUNCE_SECONDS=2.5
HERMES_GEMINI_SOURCE=C:\waha\GEMINI.md
HERMES_SKILLS_SOURCE=C:\waha\.agents\skills
HERMES_COOLDOWN_DEFAULT_MINUTES=30
AGY_INACTIVITY_TIMEOUT_SECONDS=600
AGY_MAX_PROMPT_TIMEOUT_SECONDS=1800
AGY_TOOL_TIMEOUT_SECONDS=1800
```

## Credits & Acknowledgments
- **lbjlaq/Antigravity-Manager** (`github.com/lbjlaq/Antigravity-Manager`): CloudCode `fetchAvailableModels` live quota endpoint discovery.
- **Draculabo/AntigravityManager** (`github.com/Draculabo/AntigravityManager`): Independent model-family quota buckets (merged Gemini vs Claude) and proactive account rotation patterns.

---

## Ecosystem & You May Also Be Interested In

These are independent products that layer cleanly on top of each other:

- **[AGY-Portable](https://github.com/r0bledas/AGY-Portable)** — The portable multi-OS AGY CLI runtime & multi-account vault manager that WAHA-AGY-Bridge builds on top of.
- **[WAHA-AGY-Bridge](https://github.com/r0bledas/WAHA-AGY-Bridge)** *(this repo)* — 24/7 WhatsApp AI bridge with warm worker pool, live 2-bucket quota auto-rotation, Tunnel SSH, and zero-rate Web Engine.
- **[WaHarness](https://github.com/r0bledas/WaHarness)** — Built on top of WAHA-AGY-Bridge; native macOS SwiftUI app + OpenCode-style terminal TUI client over zero-rated WhatsApp.
- **[WAHA-SSH](https://github.com/r0bledas/WAHA-SSH)** *(standalone edition)* — A stripped-down, zero-AI Tunnel SSH-over-WhatsApp utility for remote shell access over zero-rated mobile data (full Tunnel SSH remains built into WAHA-AGY-Bridge as-is).
