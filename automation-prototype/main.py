"""LLM-driven iterative Playwright runner."""
import argparse
import io
import json
import textwrap
import traceback
from contextlib import redirect_stdout, redirect_stderr
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Tuple
from urllib.parse import urljoin, urlparse

from dotenv import load_dotenv
from openai import OpenAI
from interpreter import interpret
from logger import log_event
from playwright.sync_api import sync_playwright

LOG_DIR = Path("logs")
PIPELINE_LOG = LOG_DIR / "pipeline.log"

MAX_STEPS = 20
TARGET_SITE = "seacargotracking.net"
DEFAULT_BOOKING_ID = "SINI25432400"
DEFAULT_MODEL = "gpt-4.1-mini"
DOM_PREVIEW_LIMIT = 4000
ATTEMPT_HISTORY_LIMIT = 6
TARGET_CARRIER_NAME = "HMM"
DEFAULT_CARRIER_KEYWORD = "hmm"
CARRIER_KEYWORD = DEFAULT_CARRIER_KEYWORD
SYSTEM_PROMPT = (
    "You are a resilient, perseverant, helpful web automation expert. "
    "You know Playwright inside out and are skilled at navigating anti-bot screens. "
    "CRITICAL: You MUST always mimic human behavior - random delays, mouse movements, scrolling, reading time. "
    "Never perform actions instantly or robotically. Every action must feel human and natural."
)

BEST_PRACTICES: List[str] = [
    "If a site does not load, try URL variations such as switching to http.",
    "Always enter through the target site and navigate to carriers via links you discover there.",
    "Never guess URLs. Only follow ones present in the DOM or previously encountered.",
    "If a click jumps to ad domains (googleads, doubleclick, mapsplatform, etc.), go back and then continue with your intended link.",
    "Continuously monitor the current URL and navigate back if you leave the target/carrier domain.",
    "Carrier pages often open new tabs; inspect context.pages and continue in the tab whose URL matches the carrier."
]

AD_BLOCK_SUBSTRINGS = (
    "doubleclick",
    "googleads",
    "googlesyndication",
    "googletagmanager",
    "mapsplatform.google",
    "adsafeprotected",
    "adservice.google",
    "taboola",
    "zedo",
)


def carrier_display() -> str:
    return CARRIER_KEYWORD.upper()


def build_tasks() -> List[dict]:
    carrier_label = carrier_display()
    return [
        {"key": "reach_target", "description": "Go to the target site"},
        {"key": "open_carrier", "description": f"Find and open the {carrier_label} carrier page"},
        {"key": "find_eservices", "description": "Look for 'eservices' or similar options (e-services, e-services, track, tracking, cargo tracking, etc.) on the carrier page"},
        {"key": "click_eservices", "description": "Click on the eservices or similar option to navigate to the tracking page"},
        {"key": "find_booking_input", "description": "Find the booking ID input field on the tracking page"},
        {"key": "enter_booking_id", "description": "Enter the booking ID in the input field"},
        {"key": "submit_search", "description": "Submit the search and capture voyage number and arrival date"},
    ]


TASKS = build_tasks()


def set_carrier_keyword(value: str | None) -> None:
    global CARRIER_KEYWORD, TASKS
    candidate = (value or "").strip().lower()
    if not candidate:
        candidate = DEFAULT_CARRIER_KEYWORD
    CARRIER_KEYWORD = candidate
    TASKS = build_tasks()


class _CarrierLinkParser(HTMLParser):
    """Collect carrier links matching the configured carrier name."""

    def __init__(self, carrier_label: str) -> None:
        super().__init__()
        self._carrier_label = carrier_label.lower()
        self._active_anchor = False
        self._current_href: str | None = None
        self._text_parts: List[str] = []
        self.links: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        attrs_dict = dict(attrs)
        self._active_anchor = True
        self._current_href = attrs_dict.get("href")
        self._text_parts.clear()

    def handle_data(self, data: str) -> None:
        if self._active_anchor and data:
            self._text_parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or not self._active_anchor:
            return
        anchor_text = "".join(self._text_parts).strip().lower()
        if self._current_href and self._carrier_label in anchor_text:
            self.links.append(self._current_href)
        self._active_anchor = False
        self._current_href = None
        self._text_parts.clear()


def extract_carrier_domains(dom_html: str, base_url: str) -> List[str]:
    """Parse hub HTML to surface carrier domains without hardcoding."""

    parser = _CarrierLinkParser(TARGET_CARRIER_NAME)
    try:
        parser.feed(dom_html or "")
    except Exception:
        return []

    domains: List[str] = []
    base = base_url or f"http://{TARGET_SITE}/"
    for href in parser.links:
        absolute = urljoin(base, href)
        netloc = urlparse(absolute).netloc.lower()
        if not netloc or netloc.endswith(TARGET_SITE):
            continue
        normalized = netloc.removeprefix("www.") or netloc
        if normalized not in domains:
            domains.append(normalized)
    return domains


def _task_completed(task_key: str, known_data: Dict[str, object]) -> bool:
    stage = (known_data.get("current_stage") or "").lower()
    if task_key == "reach_target":
        return stage in {"target", "carrier"}
    if task_key == "open_carrier":
        return stage == "carrier"
    if task_key == "find_eservices":
        return bool(known_data.get("eservices_found"))
    if task_key == "click_eservices":
        return bool(known_data.get("eservices_clicked"))
    if task_key == "find_booking_input":
        return bool(known_data.get("booking_input_found"))
    if task_key == "enter_booking_id":
        return bool(known_data.get("booking_id_entered"))
    if task_key == "submit_search":
        return bool(known_data.get("voyage_number")) and bool(known_data.get("arrival_date"))
    return False


def ensure_active_tasks(known_data: Dict[str, object], stage: str) -> None:
    active = known_data.get("active_tasks")
    if not isinstance(active, list) or not active:
        known_data["active_tasks"] = [task["key"] for task in TASKS]
    if stage == "blank":
        known_data["active_tasks"] = [task["key"] for task in TASKS]


def update_active_tasks(known_data: Dict[str, object]) -> None:
    ensure_active_tasks(known_data, known_data.get("current_stage", ""))
    active = known_data.get("active_tasks", [])
    if not isinstance(active, list):
        active = [task["key"] for task in TASKS]
    while active:
        current_key = active[0]
        if _task_completed(current_key, known_data):
            active.pop(0)
        else:
            break
    known_data["active_tasks"] = active
    known_data["active_task_descriptions"] = [
        next((task["description"] for task in TASKS if task["key"] == key), key)
        for key in active
    ]


def render_remaining_tasks(active_task_keys: List[str]) -> str:
    if not active_task_keys:
        return "\n- Remaining tasks: (none)\n"
    lines = []
    for key in active_task_keys:
        description = next((task["description"] for task in TASKS if task["key"] == key), key)
        lines.append(f" - {description}")
    return "\n- Remaining tasks:\n" + "\n".join(lines) + "\n"


def detect_stage(url: str) -> str:
    if not url:
        return "blank"
    lowered = url.lower()
    if lowered.startswith("about:") or "chrome-error://" in lowered:
        return "blank"
    if any(token in lowered for token in ("mapsplatform.google", "doubleclick", "googleads", "googlesyndication")):
        return "ad"
    carrier_token = TARGET_CARRIER_NAME.lower()
    if carrier_token and carrier_token in lowered and TARGET_SITE not in lowered:
        return "carrier"
    if TARGET_SITE in lowered:
        return "target"
    return "other"


def describe_stage(stage: str, url: str) -> str:
    if stage == "blank":
        return f"Browser is still on an error/blank page ({url or 'about:blank'})."
    if stage == "target":
        return "On target hub; next milestone is to follow the carrier link and reach the carrier site."
    if stage == "carrier":
        return f"On carrier site ({url})."
    if stage == "ad":
        return f"On ad/third-party domain ({url}); close it and return to the target site."
    return f"On {url or 'an unknown page'}."


RECOVERY_PROMPT = """You are an automation recovery planner. You will be given a list of best practices and details about a failed step.\nPick the single most appropriate best practice to attempt next.\n\nBest practices:\n{best_practices}\n\nFailure context:\n- Step: {step}\n- Error message: {error_message}\n- Current URL: {current_url}\n- Snippet code:\n{snippet_code}\n- Stdout tail:\n{stdout}\n- Stderr tail:\n{stderr}\n- DOM excerpt:\n{dom_preview}\n\nRespond strictly in JSON with keys \"practice\" (exact text from the list or empty string if none apply) and \"reason\" (short explanation)."""

PROMPT_TEMPLATE = """
You are running automation code step-by-step. Execute only the next logical chunk of Python.

- Steps
  - Go to the target site
  - Find the carrier or client
  - Visit the carrier/client site
  - Look for "eservices" or similar options (e-services, e-services, track, tracking, cargo tracking, etc.)
  - Click on the eservices or similar option
  - On the new page, find an input text field
  - Enter the booking ID in the input field
  - Submit the search (click search button or press Enter)
  - Extract the voyage number and arrival date from the results

- Environment:
  - `page`: Playwright Page (Chromium) already open. Do NOT launch a new browser.
  - `context`: its BrowserContext.
  - `known_data`: dict for storing extracted info (keys like "voyage_number", "arrival_date", etc.). You may update it.
  - If you open the carrier site in a new tab, immediately assign `page = carrier_page`, refresh `known_data["current_url"]`, and continue work in that tab.
  - When you complete a milestone, update the related flags in `known_data` (e.g., set `eservices_found=True` when you find the eservices link, `eservices_clicked=True` after clicking, `booking_input_found=True` when you locate the input field, `booking_id_entered=True` after filling it, and populate `voyage_number` / `arrival_date` after submission).
  - When `known_data` exposes `candidate_carrier_domains`, use that list to recognize the carrier site instead of hardcoding domain strings.
  - Playwright sync API ONLY. **Do not use `await` or async semantics.** Call methods directly, e.g. `page.goto(...)`, `count = locator.count()`.
  - **HUMAN-LIKE PAGE NAVIGATION:** After `page.goto()`, always: (1) Wait for load: `page.wait_for_load_state("load")`, (2) Simulate human reading/browsing: `time.sleep(random.uniform(2.0, 4.5))`, (3) Occasionally scroll down to simulate reading: `page.evaluate("window.scrollBy(0, random.randint(200, 600))")` then `time.sleep(random.uniform(0.5, 1.5))`, (4) Scroll back up sometimes: `page.evaluate("window.scrollBy(0, -random.randint(100, 300))")`. Never immediately interact after page load.
  - You MUST write Python statements only (no surrounding prose or quotes or enclosers at all). Avoid defining new functions or classes unless absolutely necessary.
  - At the end of your code, set the `result` dict with keys:
        result = {{
            "status": "continue" | "success" | "error",
            "message": "short log of what happened",
            "data": {{... any extra data you captured ...}}
        }}
  - Use triple-quoted strings or helper variables for any multi-line JavaScript you pass to page.evaluate.
  - Always wrap locator searches in checks (e.g., `if locator.count() > 0:`) before acting.
  - **CRITICAL - HUMAN-LIKE BEHAVIOR:** You MUST mimic human behavior to avoid bot detection:
    - *Random delays:* Use `time.sleep(random.uniform(1.5, 4.5))` before major actions (clicks, form fills). Vary delays - never use fixed times.
    - *Mouse movements:* Before clicking, simulate human mouse behavior: `page.mouse.move(random.randint(100, 500), random.randint(100, 500))` then `time.sleep(random.uniform(0.2, 0.8))`.
    - *Scrolling:* Humans scroll to view content. Before interacting with elements: `page.evaluate("window.scrollBy(0, random.randint(100, 400))")` and wait `time.sleep(random.uniform(0.3, 1.0))`. Scroll both up and down occasionally.
    - *Reading time:* After page loads, simulate reading: `time.sleep(random.uniform(2.0, 5.0))` - humans don't instantly interact.
    - *Variable typing:* When filling forms, type character-by-character with random delays: `for char in text: elem.type(char); time.sleep(random.uniform(0.05, 0.3))` or use `elem.fill()` with a pause after.
    - *Hover before click:* Hover over elements before clicking: `elem.hover()` then `time.sleep(random.uniform(0.3, 0.8))` before clicking.
    - *Don't be too fast:* Never perform actions instantly. Always add realistic human delays between actions.
  - When switching between carrier tabs (e.g., "Tracking", "Trace", etc.), prefer `[role="tab"]` locators, click the specific tab text you need, and confirm it becomes active (such as `aria-selected="true"`) before proceeding.
  - **Mandatory:** if a recovery hint appears below, you must attempt that exact practice in your code before trying alternatives.
  - For pages that require CSS/JavaScript to render properly (like dashboards), after `page.wait_for_load_state("load")`, add `time.sleep(3-5)` to allow stylesheets and scripts to fully load. If a page appears as text-only (unstyled), wait longer or check for styled elements before proceeding.
  - Do NOT call `page.wait_for_load_state("networkidle")` unless necessary; prefer `"load"`, `"domcontentloaded"`, or explicit locator-based waits.
  - While the current URL is still the hub site, your next milestone is to follow the carrier link and confirm the URL contains the carrier's domain before continuing to tracking actions.
  - Once on the carrier site, look for the eservices element. **IMPORTANT:** The eservices element may be a `<div>` with class "e-service-container" or similar, NOT necessarily an `<a>` tag with visible text. Prioritize structural/class selectors over text matching.
  - **CRITICAL for finding eservices:** Try these approaches IN ORDER: (1) **Class-based selector FIRST**: `eservices_elem = page.locator("div.e-service-container")` or `page.locator("[class*='e-service']")` or `page.locator("[class*='eservice']")`. (2) **If class selector fails**, try text-based: `page.locator("a").filter(has_text="eservices")` or `page.get_by_text("eservices", exact=False)`. (3) Check it exists and is visible: `if eservices_elem.count() > 0: elem = eservices_elem.first; if elem.is_visible():`. (4) **HUMAN-LIKE PREPARATION:** Before clicking: scroll into view: `elem.scroll_into_view_if_needed()`, wait for visibility: `elem.wait_for(state="visible", timeout=5000)`, simulate reading: `time.sleep(random.uniform(1.5, 3.0))`, hover: `elem.hover()` then `time.sleep(random.uniform(0.4, 0.9))`, move mouse slightly: `page.mouse.move(random.randint(10, 50), random.randint(10, 50))`. (5) Click with new page handling: use `with context.expect_page() as new_page_info:` around the click, then `new_page = new_page_info.value; page = new_page; page.wait_for_load_state("load")`. (6) **IMPORTANT:** After the new page loads, wait for resources: `page.wait_for_load_state("domcontentloaded")`, simulate reading time: `time.sleep(random.uniform(3.0, 6.0))` to allow CSS/JS to load. If page appears unstyled (text-only), wait longer: `time.sleep(random.uniform(5.0, 8.0))` and check if styled elements appear. If normal click fails, use `elem.click(force=True)` or `elem.evaluate("el => el.click()")`. NEVER pass `has_text` or `exact` as keyword arguments to `locator()` directly.
  - On the tracking page/dashboard, look for the booking ID input field. **CRITICAL:** The booking ID MUST be entered in the field with `id="selectTnt"`. Try these selectors IN ORDER: (1) **PRIMARY TARGET**: `input_field = page.locator("#selectTnt")` or `page.locator('input[id="selectTnt"]')` - this is the correct field. (2) If that fails, try: `input[type="text"]`, `input[placeholder*="booking"]`, `input[name*="booking"]`, etc. but ALWAYS prioritize `#selectTnt` first.
  - **HUMAN-LIKE FORM INTERACTION:** When filling the booking ID input (preferably `#selectTnt`): (1) Scroll to element first: `input_field.scroll_into_view_if_needed()`, (2) Wait: `time.sleep(random.uniform(0.5, 1.5))`, (3) Click to focus: `input_field.click()` then `time.sleep(random.uniform(0.3, 0.7))`, (4) Type with human-like delays: `for char in booking_id: input_field.type(char, delay=random.uniform(50, 200))` or use `input_field.fill()` followed by `time.sleep(random.uniform(0.5, 1.0))`, (5) Pause as if reviewing: `time.sleep(random.uniform(1.0, 2.5))`.
  - After entering the booking ID, look for the Search button. **CRITICAL:** The Search button is `<button type="button" onclick="gotoTrkNTrc()">Search</button>` located in the same `div.search-form` as the `#selectTnt` input. Try these selectors IN ORDER: (1) **PRIMARY TARGET (MOST SPECIFIC)**: `search_button = page.locator('button[onclick="gotoTrkNTrc()"]')` - this is the exact button. (2) If that fails, try: `page.locator('button[onclick*="gotoTrkNTrc"]')` (partial match). (3) If that fails, try: `page.locator('button:has-text("Search")').first` in the search-form area. (4) Only as last resort, find buttons near the input: `input_field = page.locator("#selectTnt"); search_button = input_field.locator("xpath=following::button[contains(@onclick, 'gotoTrkNTrc')]")`. **MUST VERIFY:** Before clicking, verify the button has `onclick="gotoTrkNTrc()"` by checking: `onclick_attr = search_button.get_attribute("onclick"); if "gotoTrkNTrc" not in (onclick_attr or ""): # find another button`. **HUMAN-LIKE BUTTON CLICK:** Before clicking: (1) Scroll to button: `search_button.scroll_into_view_if_needed()`, (2) Wait: `time.sleep(random.uniform(0.5, 1.5))`, (3) Hover: `search_button.hover()` then `time.sleep(random.uniform(0.4, 0.9))`, (4) Small mouse movement: `page.mouse.move(random.randint(5, 30), random.randint(5, 30))`, (5) Then click: `search_button.click()`.
  - **CRITICAL - EXTRACTION INSTRUCTIONS:** After search button click, wait for results: `page.wait_for_load_state("load"); time.sleep(random.uniform(3.0, 5.0))`. **Check tabs:** `all_pages = context.pages; for p in all_pages: url = p.url; if "track" in url.lower() or "trace" in url.lower() or "result" in url.lower() or url != page.url: page = p; break`. **Extract using ALL methods:** (1) Get complete page text: `import re; full_text = page.inner_text("body"); print(full_text[:2000])` to see what's actually there. (2) **Broad regex patterns:** Search for voyage-like: `re.findall(r"(?i)(?:voyage|vessel|v\.?voyage|voy\.?)[\\s:]*([A-Z0-9]{{3,}}[A-Z0-9\\-\\s]{{0,10}})", full_text)` and arrival-like: `re.findall(r"(?i)(?:arrival|eta|arr\.?date|arrival date|arr\.? dt)[\\s:]*([\\d]{{1,2}}[/\\-\\s][\\d]{{1,2}}[/\\-\\s][\\d]{{2,4}}|[\\d]{{4}}[/\\-\\s][\\d]{{1,2}}[/\\-\\s][\\d]{{1,2}}|[A-Z][a-z]{{2,3}}[\\s]+[\\d]{{1,2}}[\\s,]+[\\d]{{4}})", full_text)`. (3) **Table extraction:** Try ALL table rows: `tables = page.locator("table"); for t_idx in range(tables.count()): rows = tables.nth(t_idx).locator("tr"); for r in range(rows.count()): row_text = rows.nth(r).inner_text(); if "voyage" in row_text.lower(): print(f"Found voyage row: {{row_text}}"); # parse from here`. (4) **Look for ANY elements with data:** `all_divs = page.locator("div, span, td, th"); for i in range(min(100, all_divs.count())): text = all_divs.nth(i).inner_text(); if any(kw in text.lower() for kw in ["voyage", "vessel", "arrival", "eta"]): print(f"Found: {{text}}")`. (5) **Last resort - get ALL text and manually search:** Extract from `page.evaluate("() => document.body.innerText")` or `page.content()`. **CRITICAL:** If ANY tracking data appears on the page (even if format is unexpected), extract voyage/arrival patterns and set: `known_data["voyage_number"] = "<value>"` and `known_data["arrival_date"] = "<value>"`. The automation stops when both are set.
  - Output only raw Python statements; do not wrap your reply in markdown fences or add commentary.
  - Prefer natural selectors (text, aria-label) over brittle XPath.

{tasks_section}{best_practices_section}{attempt_history_section}
- Stage status: {stage_status}

- Goal:
1. Use {target_site}
2. Find and open the HMM carrier page
3. On the carrier page, look for the eservices element using class selector FIRST (`div.e-service-container` or `[class*='e-service']`), then fall back to text-based search if needed
4. Click on the eservices element (may be a div with onclick, not necessarily a text link) to navigate to the tracking page
5. On the tracking page, find the booking ID input text field
6. Enter the booking ID ({booking_id}) in the input field
7. Submit the search (click search button or press Enter)
8. Extract the voyage number and arrival date from the search results

Current context:
- Step: {step}
- Last status: {last_status}
- Last message: {last_message}
- Known data so far: {known_data_json}
- Current URL: {current_url}
- DOM preview (truncated):
{dom_preview}

Write ONLY the Python code for the next step. Do not include explanations or comments outside the code.
"""


def reset_logs() -> None:
    LOG_DIR.mkdir(exist_ok=True)
    PIPELINE_LOG.write_text("", encoding="utf-8")


def render_best_practices(show: bool, selected: str | None, reason: str | None) -> str:
    if not show:
        return ""
    lines: List[str] = []
    for practice in BEST_PRACTICES:
        if selected and practice.strip().lower() == selected.strip().lower():
            note = f" [TRY NEXT]{f' — {reason.strip()}' if reason else ''}"
            lines.append(f" - {practice}{note}")
        else:
            lines.append(f" - {practice}")
    if not selected and reason:
        lines.append(f" - NOTE: {reason.strip()}")
    return "\n- Best practices for web automation:\n" + "\n".join(lines) + "\n"


def render_attempt_history(history: List[str]) -> str:
    if not history:
        return ""
    recent = history[-ATTEMPT_HISTORY_LIMIT:]
    lines = []
    for entry in recent:
        lines.append(f" - {textwrap.shorten(entry, width=160, placeholder=' ...')}")
    return "\n- Recent attempts (avoid repeating):\n" + "\n".join(lines) + "\n"


def call_recovery_planner(
    client: OpenAI,
    model: str,
    *,
    step: int,
    error_message: str,
    current_url: str,
    snippet_code: str,
    stdout_text: str,
    stderr_text: str,
    dom_preview: str,
) -> Tuple[str | None, str | None, str]:
    prompt = RECOVERY_PROMPT.format(
        best_practices="\n".join(f"- {bp}" for bp in BEST_PRACTICES),
        step=step,
        error_message=error_message,
        current_url=current_url or "",
        snippet_code=textwrap.shorten(snippet_code, width=800, placeholder=" ..."),
        stdout=textwrap.shorten(stdout_text.strip() or "<empty>", width=400, placeholder=" ..."),
        stderr=textwrap.shorten(stderr_text.strip() or "<empty>", width=400, placeholder=" ..."),
        dom_preview=textwrap.shorten(dom_preview.strip() or "<empty>", width=800, placeholder=" ..."),
    )

    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
    )
    raw_text = response.choices[0].message.content or ""

    parsed_practice: str | None = None
    parsed_reason: str | None = None
    try:
        candidate = raw_text.strip()
        if candidate:
            if candidate[0] != "{":
                start = candidate.find("{")
                end = candidate.rfind("}")
                if start != -1 and end != -1:
                    candidate = candidate[start : end + 1]
            data = json.loads(candidate)
            practice = data.get("practice")
            reason = data.get("reason")
            if isinstance(practice, str) and practice.strip():
                candidate_practice = practice.strip()
                canonical = None
                lowered = candidate_practice.lower()
                for bp in BEST_PRACTICES:
                    text_lower = bp.lower()
                    if lowered == text_lower or lowered in text_lower:
                        canonical = bp
                        break
                parsed_practice = canonical or candidate_practice
            if isinstance(reason, str) and reason.strip():
                parsed_reason = reason.strip()
    except Exception:
        parsed_practice = None
        parsed_reason = None

    return parsed_practice, parsed_reason, raw_text


def prompt_llm(client: OpenAI, model: str, history: List[dict], **kwargs) -> str:
    kwargs.setdefault("best_practices_section", "")
    kwargs.setdefault("tasks_section", "")
    kwargs.setdefault("attempt_history_section", "")
    prompt = PROMPT_TEMPLATE.format(**kwargs)
    log_event("llm_prompt", prompt=prompt, step=kwargs.get("step"))
    messages = history + [{"role": "user", "content": prompt}]
    response = client.chat.completions.create(
        model=model,
        messages=messages,
    )
    answer = response.choices[0].message.content or ""
    history.extend([
        {"role": "user", "content": prompt},
        {"role": "assistant", "content": answer},
    ])
    log_event("llm_response", response=answer[:5000], step=kwargs.get("step"))
    return answer


def normalize_snippet(code: str) -> str:
    stripped = code.strip()
    if not stripped:
        return ""
    return "\n".join(line.rstrip() for line in stripped.splitlines())


def execute_snippet(code: str, globals_dict: Dict[str, object]) -> Tuple[Dict[str, object], str, str]:
    stdout_capture = io.StringIO()
    stderr_capture = io.StringIO()
    try:
        compiled = compile(code, "<snippet>", "exec")
        with redirect_stdout(stdout_capture), redirect_stderr(stderr_capture):
            exec(compiled, globals_dict)
        result_obj = globals_dict.get("result")
        if not isinstance(result_obj, dict):
            result_obj = {"status": "error", "message": "Snippet did not set result dict."}
    except Exception:
        traceback_text = traceback.format_exc()
        stderr_capture.write(traceback_text)
        result_obj = {
            "status": "error",
            "message": "Exception while executing snippet.",
            "data": {"traceback": traceback_text},
        }
    return result_obj, stdout_capture.getvalue(), stderr_capture.getvalue()


def run_pipeline(payload: dict) -> None:
    reset_logs()

    load_dotenv()
    client = OpenAI()
    model = DEFAULT_MODEL

    intent, error = interpret(payload, client, model)
    if error:
        log_event("interpretation_failed", payload=payload, error=error.__dict__)
        print({"error": error.reason, "message": error.message})
        return

    history: List[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--disable-dev-shm-usage",
                "--no-sandbox",
            ]
        )
        context = browser.new_context(
            ignore_https_errors=True,
            viewport={"width": 1920, "height": 1080},
            user_agent=(
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            locale="en-US",
            timezone_id="America/Los_Angeles",
            java_script_enabled=True,
            extra_http_headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate, br",
                "Connection": "keep-alive",
                "Upgrade-Insecure-Requests": "1",
                "Sec-Fetch-Site": "none",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-User": "?1",
                "Cache-Control": "max-age=0",
                "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"macOS"',
            },
        )
        
        def _block_ads(route, request):
            url = request.url.lower()
            if any(token in url for token in AD_BLOCK_SUBSTRINGS):
                route.abort()
            else:
                route.continue_()

        context.route("**/*", _block_ads)
        page = context.new_page()
        
        # Inject anti-bot detection scripts
        page.add_init_script("""
            // Override navigator.webdriver
            Object.defineProperty(navigator, 'webdriver', {
                get: () => false,
            });
            
            // Add Chrome runtime
            window.chrome = {
                runtime: {},
            };
            
            // Override plugins to appear human
            Object.defineProperty(navigator, 'plugins', {
                get: () => [1, 2, 3, 4, 5],
            });
            
            // Override languages
            Object.defineProperty(navigator, 'languages', {
                get: () => ['en-US', 'en'],
            });
            
            // Override permissions
            const originalQuery = window.navigator.permissions.query;
            window.navigator.permissions.query = (parameters) => (
                parameters.name === 'notifications' ?
                    Promise.resolve({ state: Notification.permission }) :
                    originalQuery(parameters)
            );
        """)
        import random
        import time
        globals_dict = {
            "page": page,
            "context": context,
            "known_data": {},
            "result": {},
            "random": random,
            "time": time,
        }
        globals_dict["known_data"]["booking_id"] = intent.booking_id or DEFAULT_BOOKING_ID
        last_status = "start"
        last_message = "Beginning automation"
        show_best_practices = False
        highlighted_practice: str | None = None
        highlight_reason: str | None = None
        attempt_history: List[str] = []
        last_snippet_code: str | None = None

        for step in range(1, MAX_STEPS + 1):
            dom_html = ""
            try:
                dom_html = page.content()
            except Exception:
                dom_html = ""
            if DOM_PREVIEW_LIMIT and DOM_PREVIEW_LIMIT > 0:
                dom_preview = textwrap.shorten(dom_html, width=DOM_PREVIEW_LIMIT, placeholder=" ...")
            else:
                dom_preview = dom_html
            current_url = page.url if page.url else ""
            current_stage = detect_stage(current_url)
            carrier_domains = extract_carrier_domains(dom_html, current_url)
            if carrier_domains:
                globals_dict["known_data"]["candidate_carrier_domains"] = carrier_domains
            else:
                globals_dict["known_data"].pop("candidate_carrier_domains", None)
            if carrier_domains and current_url:
                host = urlparse(current_url).netloc.lower()
                host = host.removeprefix("www.")
                if host in carrier_domains:
                    current_stage = "carrier"
            stage_status = describe_stage(current_stage, current_url)
            globals_dict["known_data"]["current_stage"] = current_stage
            globals_dict["known_data"]["current_url"] = current_url
            update_active_tasks(globals_dict["known_data"])
            best_section = render_best_practices(show_best_practices, highlighted_practice, highlight_reason)
            tasks_section = render_remaining_tasks(globals_dict["known_data"].get("active_tasks", []))
            attempt_section = render_attempt_history(attempt_history)
            response_text = prompt_llm(
                client,
                model,
                history,
                step=step,
                last_status=last_status,
                last_message=last_message,
                known_data_json=json.dumps(globals_dict["known_data"], ensure_ascii=False),
                current_url=current_url,
                dom_preview=dom_preview,
                booking_id=intent.booking_id or DEFAULT_BOOKING_ID,
                target_site=TARGET_SITE,
                best_practices_section=best_section,
                tasks_section=tasks_section,
                attempt_history_section=attempt_section,
                stage_status=stage_status,
            )
            show_best_practices = False
            highlighted_practice = None
            highlight_reason = None

            code = response_text.strip()
            log_event("snippet_received", step=step, code=code[:5000])

            normalized_code = normalize_snippet(code)
            duplicate = bool(normalized_code) and (normalized_code == last_snippet_code)
            if duplicate:
                snippet_result = {
                    "status": "error",
                    "message": "Duplicate snippet detected; try a different tactic before repeating the same code.",
                }
                stdout_text = ""
                stderr_text = ""
            else:
                snippet_result, stdout_text, stderr_text = execute_snippet(code, globals_dict)
                if normalized_code:
                    last_snippet_code = normalized_code

            post_url = page.url if page.url else ""
            post_stage = detect_stage(post_url)
            post_carrier_domains = globals_dict["known_data"].get("candidate_carrier_domains", [])
            if post_carrier_domains and post_url:
                host = urlparse(post_url).netloc.lower()
                host = host.removeprefix("www.")
                if host in post_carrier_domains:
                    post_stage = "carrier"
            globals_dict["known_data"]["current_stage"] = post_stage
            globals_dict["known_data"]["current_url"] = post_url
            update_active_tasks(globals_dict["known_data"])

            if snippet_result.get("status") == "success" and post_stage != "carrier":
                snippet_result = {
                    "status": "error",
                    "message": f"Snippet reported success but current URL is still {post_url or 'unknown'}; reach the carrier page first.",
                }
                stdout_text = stdout_text
                stderr_text = stderr_text

            log_event(
                "snippet_executed",
                step=step,
                result=snippet_result,
                stdout=stdout_text[-2000:],
                stderr=stderr_text[-2000:],
            )

            last_status = snippet_result.get("status", "unknown")
            last_message = snippet_result.get("message", "")

            history_entry = f"Step {step}: {last_message or '(no message)'} [{last_status}] stage={post_stage} url={post_url or 'N/A'}"
            attempt_history.append(history_entry)
            if len(attempt_history) > ATTEMPT_HISTORY_LIMIT:
                attempt_history = attempt_history[-ATTEMPT_HISTORY_LIMIT:]

            # Check if we've successfully completed the task (voyage and arrival extracted)
            voyage_number = globals_dict["known_data"].get("voyage_number")
            arrival_date = globals_dict["known_data"].get("arrival_date")
            if voyage_number and arrival_date:
                last_status = "success"
                last_message = f"Successfully extracted voyage number: {voyage_number} and arrival date: {arrival_date}"
                break

            if last_status == "success":
                break
            if last_status == "error":
                show_best_practices = True
                practice = None
                reason = None
                try:
                    practice, reason, raw = call_recovery_planner(
                        client,
                        model,
                        step=step,
                        error_message=last_message,
                        current_url=post_url,
                        snippet_code=code,
                        stdout_text=stdout_text[-800:],
                        stderr_text=stderr_text[-800:],
                        dom_preview=dom_preview,
                    )
                except Exception as planner_error:
                    log_event(
                        "recovery_plan_failed",
                        step=step,
                        error=str(planner_error),
                    )
                else:
                    log_event(
                        "recovery_plan",
                        step=step,
                        practice=practice,
                        reason=reason,
                        raw_response=(raw[:2000] if raw else ""),
                    )
                if practice:
                    highlighted_practice = practice
                highlight_reason = reason
                globals_dict["result"] = {}
                continue
            globals_dict["result"] = {}

        browser.close()

    final_payload = {
        "booking_id": intent.booking_id,
        "known_data": globals_dict["known_data"],
        "status": last_status,
        "message": last_message,
    }
    log_event("final_result", payload=final_payload)
    print(json.dumps(final_payload, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--booking")
    parser.add_argument("--query")
    args = parser.parse_args()

    payload = {}
    if args.booking:
        payload["booking_id"] = args.booking
    if args.query:
        payload["query"] = args.query

    run_pipeline(payload)