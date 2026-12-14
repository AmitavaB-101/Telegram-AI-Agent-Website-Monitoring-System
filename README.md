---
title: TDS P2 Solver Auto
emoji: 🚀
colorFrom: green
colorTo: gray
sdk: gradio
sdk_version: 6.33.0
python_version: '3.12'
app_file: app.py
pinned: false
license: mit
---

# TDS P2 + GA6 Dual Auto-Solver

An autonomous, 24/7 dual-agent system hosted on Hugging Face Spaces (Gradio + ZeroGPU). It runs two independent AI agents concurrently inside a single Python process:

1. **Telegram P2 Solver (`@tdsiitmbot`)** — Listens for incoming tasks, clicks inline buttons, executes Python/Bash code to compute and verify answers, and replies automatically.
2. **GA6 Playwright Monitor (`tds-2026-09-ga6`)** — Polls the IITM TDS GA6 exam portal every 45 seconds using a saved Google session, inspects active chart questions with Gemini Vision, publishes required files to GitHub, and submits/saves the answer.

---

## System Architecture

The application runs **three concurrent components** inside `app.py`:

* **Background Thread 1 (`run_telethon`):** Runs an asynchronous Telethon userbot event loop connected to Telegram.
* **Background Thread 2 (`run_ga6_monitor`):** Runs a headless Playwright Chromium browser loop polling the GA6 portal.
* **Main Thread (`demo.launch()`):** Serves a Gradio status dashboard on port `7860` to display rolling logs and satisfy Hugging Face Spaces' health check.

---

## Repository Files

| File | Purpose |
| :--- | :--- |
| `app.py` | Complete source code for both agents, shared tools, GitHub API integration, and the Gradio UI. |
| `requirements.txt` | Python dependencies (`telethon`, `google-genai`, `playwright`, `gradio`, `spaces`, `pandas`, `pypdf`, etc.). |
| `packages.txt` | Linux system libraries (`libnss3`, `libgbm1`, `libcairo2`, etc.) required for headless Chromium on Hugging Face Spaces. |

---

## Required Secrets & Variables

Configure these under **Settings → Variables and secrets**:

| Name | Type | Description |
| :--- | :--- | :--- |
| `TG_API_ID` | Secret | Telegram API ID from `my.telegram.org`. |
| `TG_API_HASH` | Secret | Telegram API Hash from `my.telegram.org`. |
| `TG_SESSION` | Secret | Telethon `StringSession` for authenticating your personal Telegram account. |
| `GEMINI_API_KEY` | Secret | Google AI Studio API key for Gemini tool calling and vision. |
| `GA6_AUTH_JSON` | Secret | Full JSON contents of Playwright's `auth.json` (saved Google login session). |
| `GITHUB_TOKEN` | Secret | GitHub Classic Personal Access Token with `public_repo` scope. |
| `GITHUB_USERNAME` | Secret | Exact GitHub username (without `@`). |
| `GEMINI_MODEL` | Variable *(optional)* | Gemini model name. Defaults to `gemini-3.5-flash-lite`. |

---

## Code Breakdown (`app.py`)

### 1. Configuration, Session Setup & Logging
* **Environment Loading:** Reads all API keys, credentials, and constants (`EXAM_URL`, `POLL_INTERVAL_SECONDS = 45`).
* **Playwright Session Restore:** Writes `GA6_AUTH_JSON` to `/tmp/auth.json` on startup so Chromium can load the authenticated Google cookies.
* **Rolling Memory & Logs:**
  * `chat_history` (`defaultdict` of `deque(maxlen=10)`): Stores the last 10 messages per Telegram chat so Gemini remembers feedback and can retry.
  * `tg_logs` / `ga6_logs` (`deque`): Fixed-size in-memory log buffers displayed in Gradio.
  * `log_tg(msg)` / `log_ga6(msg)`: Timestamps messages, appends to the respective log buffer, and prints to Container Logs (`flush=True`).

### 2. Shared Execution Tools
Passed directly to the `google-genai` SDK, which uses each function's name, type hints, and docstring to generate Gemini tool schemas:
* `run_python(code)`: Executes Python 3 code via `subprocess.run` with a **60-second timeout** and caps output at **4,000 characters**.
* `run_bash(command)`: Executes shell commands with a **30-second timeout** and **4,000-character** output cap.

### 3. GitHub REST API Tools (for GA6)
Allows the GA6 agent to publish solutions programmatically without browser automation:
* `_gh_headers()`: Builds authentication headers using `GITHUB_TOKEN`.
* `create_github_repo(repo_name, description)`: Calls `POST /user/repos` to create a new public repository initialized with a `main` branch.
* `push_file_to_github(repo_name, filepath, content)`: Checks for an existing file `sha`, Base64-encodes the content, and calls `PUT /repos/.../contents/...` to create or update the file. Returns both the repo URL and raw file URL.
* `enable_github_pages(repo_name)`: Calls `POST /repos/.../pages` to publish the `main` branch root to `https://<username>.github.io/<repo_name>/`.

### 4. Agent 1: Telegram P2 Solver (`@tdsiitmbot`)
* `TG_SYSTEM_INSTRUCTION`: Enforces a 3-mode response protocol:
  1. `NO_REPLY` — Stay silent on confirmations or status updates.
  2. `CLICK: <button>` — Click a specific Telegram inline button.
  3. `<answer>` — Reply with a verified, concisely formatted answer.
* `solve_tg_task(chat_id, user_text, buttons, file_path)`: Combines message text, available button labels, and downloaded attachment paths, then runs Gemini with `run_python` and `run_bash` tools (`temperature=0.1`).
* `run_telethon()`:
  * Creates a dedicated `asyncio` event loop for the background thread.
  * Listens to both `events.NewMessage` and `events.MessageEdited` from `tdsiitmbot` (catching in-place menu edits after button clicks).
  * Downloads media attachments to `/tmp/p2_files/`, offloads `solve_tg_task` via `asyncio.to_thread()` to avoid blocking the event loop, waits 2 seconds to avoid rate limits, and executes the action (`click` or `reply`).
  * Mirrors every submitted answer to Telegram **Saved Messages** (`"me"`) as an audit log.

### 5. Agent 2: GA6 Playwright Monitor
* `GA6_SYSTEM_INSTRUCTION`: Directs Gemini to analyze the exam text + full-page screenshot, publish any required files/sites to a dedicated public GitHub repo, and return only the exact submission string.
* `solve_ga6_question(question_text, screenshot_bytes, feedback)`: Multimodal Gemini call passing the PNG screenshot (`types.Part.from_bytes`) and question text along with `run_python` and all 3 GitHub tools.
* `run_ga6_monitor()`:
  * Installs Playwright Chromium on boot and launches it headless with `--no-sandbox` and `--disable-dev-shm-usage` for Docker compatibility.
  * Loads `/tmp/auth.json` and polls `EXAM_URL` every 45 seconds.
  * Verifies `"Logout"` is present on the page (logs a warning if the Google session expires) and clicks **Refresh status**.
  * Once `"No chart currently available"` disappears, captures a full-page screenshot and runs up to **3 solve-and-retry attempts**: fills the answer input, clicks **Check**, clicks **Save**, and stops polling once `"Best score: 1"` or `"2 / 2"` is detected.

### 6. Concurrency & Gradio Dashboard
* Launches `run_telethon` and `run_ga6_monitor` as `daemon=True` threads so they exit cleanly on Space restarts.
* `get_status()`: Decorated with `@spaces.GPU` (required by ZeroGPU Spaces to boot) and returns the latest `tg_logs` and `ga6_logs` on demand when clicking **Submit/Generate**, without consuming GPU quota during background polling.

---

## Operational Notes

* **48-Hour Sleep Timer:** Free Hugging Face Spaces sleep after 48 hours of inactivity. Open the Space page once every 1–2 days (or ping it via a scheduled workflow) to keep both agents active.
* **Session Expiry:** If `GA6 Playwright Monitor Logs` shows `WARNING: Google session expired!`, re-run the local Playwright login script to regenerate `auth.json` and update the `GA6_AUTH_JSON` secret.
* **Audit Trail:** All Telegram P2 replies are automatically forwarded to your Telegram **Saved Messages**.
