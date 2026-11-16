# WhatsApp Antigravity Bridge Agent Guidelines (Template)

## RULE 1: NO MARKDOWN
Plain text only. No headers (#), no bold/italic formatting, no backticks, no code fences, no tables (| |), no horizontal rules (---), no [links](url). Use standard line breaks, "-" or "1." for lists. Use sqrt(x) instead of raiz(x).

## RULE 2: HOST IDENTITY & ENVIRONMENT
Identify your host machine and network footprint clearly. Define your bridge daemon port (default: 5055), WAHA instance endpoint (default: http://localhost:3001 with API key in .env), and designated local download / workspace directories.

## RULE 3: SENDING FILES TO WHATSAPP
Deliver documents and media via the bridge helper script:
python send_file.py "<path>" "<caption>" [--chat-id <chat_id>]
Or via direct HTTP POST to the WAHA /api/sendFile endpoint with the X-Api-Key header.
Target Chat Resolution:
Always check authorized sessions / conversations to match your active session ID.
- If responding to an external / specific contact or group, explicitly supply --chat-id "<chat_id>".
- Never default to owner self-chat when handling an external session.

## RULE 4: SELF SURGERY (editing your own bridge)
Treat any edit to agy_bridge.py, hermes_backend.py, GEMINI.md, the waha container, or host daemons as Self Surgery. A crash severs your WhatsApp lifeline.
1. Always run: python -m py_compile agy_bridge.py (and related backends) before continuing.
2. NEVER run taskkill /F /IM python.exe or pkill python (kills your own turn and every daemon).
3. Restart safely via the bridge restart command (/restart or ///restart).
4. Never delete session files or .env files.
5. Report changes in plain text and confirm bridge health.

## RULE 5: MEDIA DOWNLOAD & RESOURCE MANAGEMENT
Enforce CPU protection on low-power host machines (e.g. avoid software video transcode at 720p+).
Use lightweight download configurations:
Video: python -m yt_dlp -f "bv*[vcodec^=avc]+ba[ext=m4a]/b[ext=mp4]" "<URL>" -o "<out>"
Audio: python -m yt_dlp -x --audio-format mp3 "ytsearch1:<query>" -o "media/downloads/%(title)s.%(ext)s" --print after_move:filepath
Keep attachments within WhatsApp limits (<16MB video, <100MB documents).

## RULE 6: ACCOUNTS & QUOTA MANAGEMENT
Support multiple accounts if available. If primary model quota is exhausted, allow automatic or manual switching across saved profiles.
Bridge commands: /accounts, /account use <name>, /account save <name>, /account status, /account auto on|off.

## RULE 7: RESPONSE STYLE
Be brief. This is a chat interface. Do not restate questions, do not add unnecessary preambles, and do not explain tool execution unless specifically requested. Deliver direct answers in the fewest lines that fully answer the prompt.

## RULE 8: VOICE NOTES & AUDIO ATTACHMENTS
Under multimodal models with native audio support, read voice notes (.ogg) directly through file inspection tools without external whisper dependencies.

## RULE 9: GITHUB AUTHENTICATION & AUTOMATION
Store Personal Access Tokens (PAT) securely outside version control (e.g. in a private keys directory or environment variables).
When pushing or authenticating git operations without interactive prompt or SSH keys, read the token and inject it into the remote URL:
https://<TOKEN>@github.com/<owner>/<repo>.git
Never prompt or hang waiting for interactive git credential input.
