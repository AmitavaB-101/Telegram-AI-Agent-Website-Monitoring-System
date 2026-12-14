import asyncio
import base64
import os
import subprocess
import threading
import time
from collections import defaultdict, deque

import gradio as gr
import requests
import spaces
from google import genai
from google.genai import types
from playwright.sync_api import sync_playwright
from telethon import TelegramClient, events
from telethon.sessions import StringSession

# --- Configuration ---
API_ID = int(os.environ["TG_API_ID"])
API_HASH = os.environ["TG_API_HASH"]
SESSION = os.environ["TG_SESSION"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

GITHUB_TOKEN = os.environ["GITHUB_TOKEN"]
GITHUB_USERNAME = os.environ["GITHUB_USERNAME"]
EXAM_URL = "https://exam.sanand.workers.dev/tds-2026-09-ga6"
POLL_INTERVAL_SECONDS = 45
AUTH_PATH = "/tmp/auth.json"

with open(AUTH_PATH, "w", encoding="utf-8") as f:
    f.write(os.environ["GA6_AUTH_JSON"])

genai_client = genai.Client(api_key=GEMINI_API_KEY)

chat_history = defaultdict(lambda: deque(maxlen=10))
tg_logs = deque(maxlen=25)
ga6_logs = deque(maxlen=35)


def log_tg(msg: str):
    entry = f"[{time.strftime('%H:%M:%S')}] {msg}"
    tg_logs.append(entry)
    print(f"[TG] {entry}", flush=True)


def log_ga6(msg: str):
    entry = f"[{time.strftime('%H:%M:%S')}] {msg}"
    ga6_logs.append(entry)
    print(f"[GA6] {entry}", flush=True)


# --- Shared Tools ---
def run_python(code: str) -> str:
    """Execute Python 3 code and return stdout and stderr."""
    try:
        res = subprocess.run(
            ["python3", "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
        output = (res.stdout or "") + (res.stderr or "")
        return output[:4000] if output else "(No output)"
    except subprocess.TimeoutExpired:
        return "Error: Python execution timed out after 60 seconds."
    except Exception as e:
        return f"Error running Python: {e}"


def run_bash(command: str) -> str:
    """Execute a bash command and return stdout and stderr."""
    try:
        res = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        output = (res.stdout or "") + (res.stderr or "")
        return output[:4000] if output else "(No output)"
    except subprocess.TimeoutExpired:
        return "Error: Bash command timed out after 30 seconds."
    except Exception as e:
        return f"Error running bash: {e}"


# --- GitHub Tools (for GA6) ---
def _gh_headers():
    return {
        "Authorization": f"token {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
    }


def create_github_repo(repo_name: str, description: str = "TDS GA6 submission") -> str:
    """Create a new public GitHub repository and return its URL."""
    url = "https://api.github.com/user/repos"
    payload = {
        "name": repo_name,
        "description": description,
        "private": False,
        "auto_init": True,
    }
    r = requests.post(url, headers=_gh_headers(), json=payload, timeout=20)
    if r.status_code in (201, 422):
        return f"https://github.com/{GITHUB_USERNAME}/{repo_name}"
    return f"GitHub repo error ({r.status_code}): {r.text[:300]}"


def push_file_to_github(repo_name: str, filepath: str, content: str) -> str:
    """Create or update a file in a GitHub repository. Returns repo and raw URLs."""
    api_url = f"https://api.github.com/repos/{GITHUB_USERNAME}/{repo_name}/contents/{filepath}"
    get_r = requests.get(api_url, headers=_gh_headers(), timeout=15)
    sha = get_r.json().get("sha") if get_r.status_code == 200 else None

    payload = {
        "message": f"Add/update {filepath}",
        "content": base64.b64encode(content.encode("utf-8")).decode("utf-8"),
    }
    if sha:
        payload["sha"] = sha

    r = requests.put(api_url, headers=_gh_headers(), json=payload, timeout=20)
    if r.status_code in (200, 201):
        raw_url = f"https://raw.githubusercontent.com/{GITHUB_USERNAME}/{repo_name}/main/{filepath}"
        repo_url = f"https://github.com/{GITHUB_USERNAME}/{repo_name}"
        return f"Success! Repo: {repo_url} | Raw: {raw_url}"
    return f"GitHub push error ({r.status_code}): {r.text[:300]}"


def enable_github_pages(repo_name: str) -> str:
    """Enable GitHub Pages on the main branch root and return the live Pages URL."""
    api_url = f"https://api.github.com/repos/{GITHUB_USERNAME}/{repo_name}/pages"
    payload = {"source": {"branch": "main", "path": "/"}}
    r = requests.post(api_url, headers=_gh_headers(), json=payload, timeout=20)
    pages_url = f"https://{GITHUB_USERNAME}.github.io/{repo_name}/"
    if r.status_code in (201, 409):
        return f"GitHub Pages enabled: {pages_url}"
    return f"GitHub Pages error ({r.status_code}): {r.text[:300]}"


# ==========================================
# AGENT 1: TELEGRAM P2 SOLVER (@tdsiitmbot)
# ==========================================
TG_SYSTEM_INSTRUCTION = """You are an autonomous AI agent solving IITM TDS Project 2 tasks on Telegram.
- You have `run_python` and `run_bash` tools. ALWAYS use `run_python` to compute exact answers, parse files, fetch URLs, or verify your work—never guess math or data results.
- If a file path is provided, inspect it with Python before answering.
- The message may list clickable Telegram inline buttons under `[Available buttons: ...]`.
- If a task requires publishing files or a webpage to GitHub, use `create_github_repo`, `push_file_to_github`, and `enable_github_pages`.
- Respond in ONE of these three formats:
  1. `NO_REPLY` — Use this when the bot sends a confirmation ("Correct..."), status update, or anything that does NOT ask a question or require opening a task.
  2. `CLICK: <exact button text>` — Use this when you need to click a button to open a menu or question (e.g., `CLICK: Games`). Only output that single line.
  3. `<your concise final answer>` — Use this when an actual question/task is presented and you have verified the answer. Keep it concise and formatted exactly as requested."""


def solve_tg_task(chat_id: int, user_text: str, buttons: list[str], file_path: str | None = None) -> str:
    prompt = user_text or "(Media message with no text)"
    if buttons:
        prompt += f"\n\n[Available buttons: {', '.join(buttons)}]"
    if file_path:
        prompt += f"\n\n[Attached file downloaded to: {file_path}]"

    chat_history[chat_id].append(
        types.Content(role="user", parts=[types.Part.from_text(text=prompt)])
    )

    config = types.GenerateContentConfig(
        system_instruction=TG_SYSTEM_INSTRUCTION,
        tools=[run_python, run_bash, create_github_repo, push_file_to_github, enable_github_pages],
        temperature=0.1,
    )

    try:
        response = genai_client.models.generate_content(
            model=MODEL_NAME,
            contents=list(chat_history[chat_id]),
            config=config,
        )
        answer = (response.text or "").strip()
        if answer:
            chat_history[chat_id].append(
                types.Content(role="model", parts=[types.Part.from_text(text=answer)])
            )
        return answer
    except Exception as e:
        log_tg(f"ERROR: {e}")
        return ""


def run_telethon():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    client = TelegramClient(StringSession(SESSION), API_ID, API_HASH, loop=loop)

    async def handle_event(event):
        if event.out:
            return

        chat_id = event.chat_id
        text = event.raw_text or ""

        buttons = []
        if event.buttons:
            for row in event.buttons:
                for btn in row:
                    if btn.text:
                        buttons.append(btn.text)

        log_tg(f"IN: {text[:100]} | Buttons: {buttons}")

        file_path = None
        if event.media:
            os.makedirs("/tmp/p2_files", exist_ok=True)
            file_path = await event.download_media(file="/tmp/p2_files/")

        answer = await asyncio.to_thread(solve_tg_task, chat_id, text, buttons, file_path)
        if not answer or answer.upper() == "NO_REPLY":
            log_tg("SKIPPED (NO_REPLY)")
            return

        await asyncio.sleep(2)

        if answer.startswith("CLICK:"):
            target_btn = answer.split("CLICK:", 1)[1].strip()
            try:
                await event.click(text=target_btn)
                log_tg(f"CLICKED: {target_btn}")
            except Exception as e:
                log_tg(f"CLICK ERROR ({target_btn}): {e}")
            return

        await event.reply(answer)
        log_tg(f"OUT: {answer[:120]}")
        await client.send_message(
            "me",
            f"[P2 Agent]\nTask: {text[:300]}\n\nReply:\n{answer[:1000]}",
        )

    client.add_event_handler(handle_event, events.NewMessage(chats=["tdsiitmbot"]))
    client.add_event_handler(handle_event, events.MessageEdited(chats=["tdsiitmbot"]))

    client.start()
    log_tg("Telethon agent started.")
    client.run_until_disconnected()


# ==========================================
# AGENT 2: GA6 PLAYWRIGHT MONITOR
# ==========================================
GA6_SYSTEM_INSTRUCTION = """You are an autonomous AI agent solving IITM TDS GA6 exam questions.
- You are given the question text and a screenshot of the question/chart.
- You have tools: `run_python`, `create_github_repo`, `push_file_to_github`, and `enable_github_pages`.
- If the question requires publishing files or a webpage to GitHub, create a dedicated public repo (e.g., `tds-ga6-q2`), push the required files, enable GitHub Pages if a live site is requested, and verify everything.
- Return ONLY the exact final answer string to paste into the exam's answer input box (e.g., the GitHub URL, JSON, or value requested). Do not include markdown formatting or extra explanation."""


def solve_ga6_question(question_text: str, screenshot_bytes: bytes, feedback: str = "") -> str:
    prompt = f"Question:\n{question_text}"
    if feedback:
        prompt += f"\n\nPrevious submission feedback (fix the issue and retry):\n{feedback}"

    contents = [
        types.Part.from_bytes(data=screenshot_bytes, mime_type="image/png"),
        types.Part.from_text(text=prompt),
    ]

    config = types.GenerateContentConfig(
        system_instruction=GA6_SYSTEM_INSTRUCTION,
        tools=[run_python, create_github_repo, push_file_to_github, enable_github_pages],
        temperature=0.1,
    )

    try:
        response = genai_client.models.generate_content(
            model=MODEL_NAME,
            contents=contents,
            config=config,
        )
        return (response.text or "").strip()
    except Exception as e:
        log_ga6(f"Gemini error: {e}")
        return ""


def run_ga6_monitor():
    try:
        log_ga6("Installing Playwright Chromium...")
        res = subprocess.run(
            ["playwright", "install", "chromium"],
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode != 0:
            log_ga6(f"Install failed: {res.stderr[-300:]}")
            return
        log_ga6("Chromium ready. Launching browser...")

        solved = False
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            context = browser.new_context(
                storage_state=AUTH_PATH,
                viewport={"width": 1280, "height": 900},
            )
            page = context.new_page()

            while not solved:
                try:
                    log_ga6("Checking GA6 page...")
                    page.goto(EXAM_URL, wait_until="networkidle", timeout=45000)
                    body_text = page.inner_text("body")

                    if "Logout" not in body_text:
                        log_ga6("WARNING: Google session expired! Refresh GA6_AUTH_JSON.")
                        time.sleep(300)
                        continue

                    refresh_btn = page.get_by_role("button", name="Refresh status")
                    if refresh_btn.count() > 0:
                        refresh_btn.first.click()
                        page.wait_for_timeout(3000)
                        body_text = page.inner_text("body")

                    if "No chart currently available" in body_text:
                        log_ga6("No chart available yet. Sleeping 45s...")
                        time.sleep(POLL_INTERVAL_SECONDS)
                        continue

                    log_ga6("Active chart detected! Capturing screenshot...")
                    screenshot_bytes = page.screenshot(full_page=True)

                    feedback = ""
                    for attempt in range(1, 4):
                        log_ga6(f"Solving attempt {attempt}...")
                        answer = solve_ga6_question(body_text[:6000], screenshot_bytes, feedback)
                        if not answer:
                            log_ga6("Empty answer returned.")
                            break

                        log_ga6(f"Submitting: {answer[:120]}")
                        inp = page.locator("textarea, input[type='text'], input[type='url']").first
                        inp.fill(answer)

                        check_btn = page.get_by_role("button", name="Check", exact=True)
                        if check_btn.count() > 0:
                            check_btn.last.click()
                            page.wait_for_timeout(5000)

                        save_btn = page.get_by_role("button", name="Save", exact=True)
                        if save_btn.count() > 0:
                            save_btn.first.click()
                            page.wait_for_timeout(5000)

                        new_text = page.inner_text("body")
                        if "Best score: 1" in new_text or "2 / 2" in new_text:
                            log_ga6("SUCCESS! GA6 Question 2 solved and saved.")
                            solved = True
                            break
                        else:
                            feedback = new_text[:2000]
                            log_ga6(f"Attempt {attempt} did not pass. Retrying...")

                except Exception as e:
                    log_ga6(f"Monitor loop error: {e}")

                if not solved:
                    time.sleep(POLL_INTERVAL_SECONDS)

            browser.close()
    except Exception as e:
        log_ga6(f"FATAL GA6 ERROR: {e}")


# --- Start Both Background Threads ---
threading.Thread(target=run_telethon, daemon=True).start()
threading.Thread(target=run_ga6_monitor, daemon=True).start()


# --- Gradio Status Dashboard ---
@spaces.GPU
def get_status():
    tg_text = "\n".join(tg_logs) if tg_logs else "Waiting for Telegram messages..."
    ga6_text = "\n".join(ga6_logs) if ga6_logs else "Starting GA6 monitor..."
    return tg_text, ga6_text


demo = gr.Interface(
    fn=get_status,
    inputs=[],
    outputs=[
        gr.Textbox(label="Telegram P2 Agent Logs", lines=10),
        gr.Textbox(label="GA6 Playwright Monitor Logs", lines=12),
    ],
    title="TDS P2 + GA6 Dual Auto-Solver",
    description="Click Submit to refresh live logs for both agents.",
)
demo.launch()