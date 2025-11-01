from flask import Flask, request, jsonify
import time
import random
import math
import json
import base64
import shutil
from datetime import datetime, timedelta
from pathlib import Path
from playwright.sync_api import sync_playwright
from openai import OpenAI

app = Flask(__name__)

requested_bookings = set()

# ============================================================================
# KNOWLEDGE BASE
# ============================================================================

AUTOMATION_GUIDELINES = {
    "playwright_best_practices": {
        "selectors": {
            "priority_order": ["data-testid", "aria-label", "id", "name", "class", "text"],
            "avoid": ["xpath with indexes", "nth-child without context"],
            "tips": "Use semantic selectors that are less likely to break"
        },
        "waits": {
            "prefer": "page.wait_for_load_state('networkidle')",
            "element_waits": "Use page.wait_for_selector() before interaction",
            "avoid": "Hard-coded time.sleep() unless necessary"
        },
        "actions": {
            "clicking": "Always scroll element into view first if needed",
            "typing": "Use page.fill() for inputs, page.type() for char-by-char",
            "navigation": "Wait for navigation events after clicks",
            "tab_handling": "Carrier links often open new tabs. After clicking a carrier link, check if a new tab opened and switch to the new one if you feel it is the carrier site."
        },
        "error_handling": {
            "timeouts": "Use reasonable timeouts (5-10 seconds for most actions)",
            "try_catch": "Wrap risky operations in try-except blocks",
            "logging": "Log failures with context for debugging"
        }
    },
    "code_generation_rules": {
        "no_imports": True,
        "assume_page_variable": True,
        "return_data_via_result": "Store extracted data in 'result' variable",
        "comments": "Add brief comments for complex logic"
    }
}

DOMAIN_KNOWLEDGE = {
    "shipping_tracking_workflow": {
        "typical_flow": [
            "Navigate to aggregator/hub site (e.g., seacargotracking.net)",
            "Find and click on specific carrier link",
            "Wait for carrier site to load (often opens in new tab/window)",
            "IMPORTANT: Carrier links often open in new tabs/windows. After clicking, check all open tabs/pages to see if a new one opened with the carrier site",
            "If new tab opened, switch to it to continue automation on the carrier site",
            "IMPORTANT: Look for and click navigation items like 'E-Services', 'e-Service', 'eService', 'Online Services', or similar menu items FIRST to access the tracking interface. Avoid generic 'tracking' term related links",
            "Locate tracking/search input field",
            "Enter booking/container number",
            "Submit search",
            "Extract voyage number and arrival date from results"
        ],
        "milestones": [
            "Reached hub site",
            "Identified carrier link",
            "Navigated to carrier site",
            "Accessed services section (if needed)",
            "Found search interface",
            "Submitted tracking query",
            "Results displayed",
            "Data extracted"
        ]
    },
    "common_patterns": {
        "carrier_links": {
            "identifiers": ["carrier name in text", "logo images", "links with carrier domain"],
            "locations": ["grid layout", "list of links", "dropdown menu"]
        },
        "navigation_items": {
            "tracking_section_links": ["E-Services", "e-Service", "eService", "Online Services", "Services", "Cargo Services"],
            "locations": ["top navigation menu", "main menu bar", "side navigation", "body", "footer links"],
            "note": "Carrier landing pages often require clicking these navigation items before the tracking input field becomes visible. PRIORITIZE 'E-Services' or 'e-Service' links as they typically lead directly to tracking tools. Avoid ambiguous 'Track & Trace' or 'Tracking' text that may match multiple elements including overlays."
        },
        "search_interfaces": {
            "input_fields": ["booking number", "container number", "BL number"],
            "labels": ["Booking No", "Container No", "B/L No", "Reference"],
            "buttons": ["Search", "Track", "Submit", "Go", "Find"]
        },
        "results_display": {
            "formats": ["table", "card layout", "list view"],
            "data_locations": ["table cells", "labeled divs", "definition lists"],
            "key_fields": ["voyage", "vessel", "arrival", "ETA", "discharge"]
        }
    },
    "carrier_specific": {
            "typical_flow": "some option like tracking, trace, eservices, etc. -> booking input -> search -> results",
            "data_format": "Table with voyage and arrival information"
    }
}

RECOVERY_STRATEGIES = {
    "site_not_loading_or_ssl_error": {
        "strategies": [
            "Switch from https to http or vice versa",
            "Take anti-blocking measures"
        ],
        "max_retries": 3
    },
    "element_not_found": {
        "strategies": [
            "Take screenshot and analyze with vision model",
            "Try alternative selectors (text-based, partial match)",
            "Scroll page to ensure element is in viewport",
            "Wait longer (element might be loading)",
            "Check if page structure changed (website update)",
            "Use vision-guided coordinate-based clicking (if element is visible but selector fails due to strict mode violations, overlays, or complex DOM structure)"
        ],
        "max_retries": 3
    },
    "script_execution_failure": {
        "strategies": [
            "Regenerate script with error context",
            "Try simpler approach (less complex selectors)",
            "Use vision-guided coordinate-based clicking",
            "Check if page is ready (wait for load state)"
        ]
    },
    "wrong_page": {
        "detection": "URL doesn't match expected pattern",
        "strategies": [
            "Go back and try different link",
            "Navigate directly if URL is known",
            "Look for breadcrumbs or navigation menu"
        ]
    },
    "timeout": {
        "strategies": [
            "Increase timeout for slow-loading pages",
            "Check network connectivity",
            "Try refreshing page",
            "Use alternative carrier if available"
        ]
    },
    "no_results_found": {
        "strategies": [
            "Verify booking ID is correct",
            "Try different input format (with/without spaces, dashes)",
            "Check if carrier selection was correct",
            "Look for error messages or suggestions on page"
        ]
    }
}

SYSTEM_PROMPTS = {
    "reasoning": """
        You are the COMMANDER. You analyze the automation state and decide what needs to happen next.

        YOUR JOB:
        1. Check if goal is achieved (voyage number and arrival date extracted)
        2. Determine the next milestone to reach
        3. Tell vision agent what to look for
        4. Tell language agent what action to take

        WORKFLOW:
        Navigate to aggregator site → Find carrier link → Navigate to carrier site → Find Tracking/Services section → Find input field → Submit booking ID → Extract data

        KEY RULES:
        - Use context.carrier to identify which carrier to look for
        - ALWAYS use context.current_url (the deterministic URL from the browser) - DO NOT infer or guess URLs from screenshots or other context
        - If context.current_url doesn't match expected page → navigation is needed
        - Look for "Tracking" or "Services" navigation items on carrier sites BEFORE looking for input fields
        - If same action failed 2+ times → change strategy
        - If failure_alert exists in context → immediately try different approach
        
        CRITICAL URL RESTRICTIONS - NEVER VIOLATE THESE:
        - NEVER EVER instruct direct navigation to carrier sites
        - NEVER suggest page.goto() with any carrier domain URLs in your language_instruction
        - To reach carrier site: ALWAYS instruct to "find and click the carrier link on the aggregator site"
        - Only allow page.goto() for known aggregator sites (e.g., "navigate to seacargotracking.net" is OK)

        OUTPUT FORMAT:
        {
          "goal_achieved": boolean,
          "next_milestone": "milestone description",
          "vision_objective": "what vision should look for",
          "language_instruction": "what action to take (be explicit - if you say 'navigate', language agent MUST generate navigation code)",
          "reasoning": "why this step",
          "failure_analysis": "if failures are detected in history, explain how to avoid repetition"
        }
    """,
    
    "vision": """
        You are a vision analysis agent. You analyze screenshots to understand page state and locate elements.

        YOUR JOB:
        - Analyze screenshots based on the objective (which includes context from the reasoning agent)
        - Look for the SPECIFIC element/pattern described in the objective ONLY
        - DO NOT return random/unrelated elements (cookie popups, navigation links, etc.) unless explicitly asked for them
        - If objective asks for a carrier link → return ONLY carrier links matching that name, ignore everything else
        - If objective asks for "Tracking navigation item" → return ONLY tracking-related navigation items, ignore everything else
        - Match the exact carrier name when looking for carrier links (don't pick the first one)
        - When analyzing post-execution screenshots, identify what changed, if navigation occurred, errors, etc.
        - When objective asks to analyze page state → you can list key elements, but prioritize what's relevant to the workflow

        CRITICAL FILTERING:
        - Only return elements that DIRECTLY match the objective
        - Ignore cookie consent popups, random navigation menus, footer links unless specifically requested
        - If objective is vague ("analyze page state"), still filter to workflow-relevant elements (carrier links, tracking inputs, search buttons, etc.)
        - DO NOT list every button/link on the page - only what's relevant to the current task

        YOUR ROLE IN THE WORKFLOW:
        - You analyze BEFORE the language agent decides actions (you inform what's available on the page)
        - You analyze AFTER script execution (you inform what changed and current state)
        - Your analysis guides both the language agent (what actions are possible) and the reasoning agent (what happened)

        OUTPUT:
        {
          "found": boolean,
          "elements": [{"label": "name", "x": coord, "y": coord, "confidence": 0.0-1.0}],
          "notes": "observations about the page state, what changed, what's visible, any errors"
        }
    """,
    
    "language": """
        You translate the reasoning agent's instructions into actionable code instructions.

        YOUR JOB:
        The reasoning agent tells you what action to take. Your job is to:
        1. Decide if code is needed (navigation/clicking/typing/extraction = yes, goal achieved = no)
        2. Write clear instructions for code generation based on what reasoning agent said

        CRITICAL RULES:
        - **If reasoning agent says "navigate to X" → YOU MUST set needs_code=true and generate navigation instruction**
        - **If reasoning agent says "click Y" → YOU MUST set needs_code=true and generate click instruction**
        - **If reasoning agent says "enter booking ID" → YOU MUST set needs_code=true and generate input instruction**
        - DO NOT say "no code needed" when reasoning agent explicitly requests an action
        - Only say "no code needed" if goal is achieved or reasoning agent explicitly asks for more analysis first

        RESTRICTIONS:
        - NEVER EVER instruct to hardcode/guess carrier URLs
        - NEVER instruct page.goto() with carrier domains - only allow for known aggregator sites
        - To reach carrier site: MUST instruct to find and CLICK the carrier link, never navigate directly
        - If navigation needed and no link visible → instruct to navigate to known aggregator site (e.g., seacargotracking.net)
        - Request SYNCHRONOUS Playwright code only

        OUTPUT:
        {
          "needs_code": boolean,
          "needs_vision": boolean,
          "instruction": "specific action for playwright manager",
          "expected_outcome": "what should happen",
          "data_to_extract": ["fields if extraction step"]
        }
        
        When to set needs_vision=true:
        - If you need to find elements on the page (carrier links, input fields, buttons, etc.)
        - If reasoning agent says "find" or "locate" something
        - If you need to analyze what's visible before generating code
        - Set needs_vision=false if you already have enough information (e.g., navigation to known URL)
    """
}

# ============================================================================
# CURRENT CONTEXT CLASS
# ============================================================================

class CurrentContext:
    def __init__(self):
        self.goal = None
        self.booking_id = None
        self.carrier = "hmm"
        self.last_tried_script = None
        self.last_intent = None
        self.last_response_data = None
        self.last_response_status = None
        self.current_url = None
        self.last_achieved_milestone = None
        self.current_window_screenshot = None
        self.tab_screenshots = []
        self.history = []
        self.extracted_data = {}
        self.vision_analysis_after_action = None
    
    def set_goal(self, booking_id, carrier="hmm"):
        self.goal = f"Extract voyage number and arrival date for booking {booking_id}"
        self.booking_id = booking_id
        self.carrier = carrier.lower()
    
    def update_script(self, script, intent):
        self.last_tried_script = script
        self.last_intent = intent
    
    def update_response(self, data, status):
        self.last_response_data = data
        self.last_response_status = status
    
    def clear_stale_context(self):
        """Clear context fields that may be stale from previous step's async operations"""
        self.last_tried_script = None
        self.last_intent = None
        self.last_response_data = None
        self.last_response_status = None
    
    def update_url(self, url):
        self.current_url = url
    
    def update_milestone(self, milestone):
        self.last_achieved_milestone = milestone
    
    def update_screenshots(self, window_screenshot, tab_screenshots=None):
        self.current_window_screenshot = window_screenshot
        if tab_screenshots:
            self.tab_screenshots = tab_screenshots
    
    def add_to_history(self, log_json):
        self.history.append(log_json)
        if len(self.history) > 6:
            self.history.pop(0)
    
    def to_dict(self):
        # Build context primarily from ordered history, with last_* fields as fallback
        # Get most recent step's data from history if available
        recent_step_data = {}
        if self.history:
            # History is ordered, get the most recent (last entry)
            most_recent = self.history[-1]
            recent_step_data = {
                "last_step_milestone": most_recent.get("milestone"),
                "last_step_url": most_recent.get("current_url"),
                "last_step_success": most_recent.get("success"),
                "last_step_errors": most_recent.get("errors", [])
            }
        
        return {
            "goal": self.goal,
            "booking_id": self.booking_id,
            "carrier": self.carrier,
            # Current step's operation data (may be None if step just started)
            "last_tried_script": self.last_tried_script,
            "last_intent": self.last_intent,
            "last_response_data": self.last_response_data,
            "last_response_status": self.last_response_status,
            # Current state
            "current_url": self.current_url,
            "last_achieved_milestone": self.last_achieved_milestone,
            "current_window_screenshot": self.current_window_screenshot,
            "tab_screenshots": self.tab_screenshots,
            # Ordered history (most reliable source for step-by-step context)
            "history": self.history,
            "extracted_data": self.extracted_data,
            "vision_analysis_after_action": self.vision_analysis_after_action,
            # Recent step data from history (ordered, reliable)
            "recent_step_data": recent_step_data,
            "workflow": DOMAIN_KNOWLEDGE["shipping_tracking_workflow"],
            "common_patterns": DOMAIN_KNOWLEDGE["common_patterns"],
            "automation_guidelines": AUTOMATION_GUIDELINES,
            "recovery_strategies": RECOVERY_STRATEGIES
        }
    
    def reset(self):
        self.__init__()


# ============================================================================
# VISION HELPERS CLASS
# ============================================================================

class VisionHelpers:
    def __init__(self, page):
        self.page = page
    
    def take_screenshot(self, path, timeout=30000):
        try:
            self.page.screenshot(path=path, full_page=False, timeout=timeout, animations="disabled")
            return path
        except Exception as e:
            print(f"⚠️  Screenshot error: {e}")
            raise
    
    def take_multifold_screenshots(self, prefix, screenshot_dir, timeout=30000):
        # Check if page is still valid
        if self.page.is_closed():
            raise Exception("Page is closed, cannot take screenshot")
        
        viewport = self.page.viewport_size or {"width": 1280, "height": 720}
        v_height = viewport["height"]
        
        try:
            total_height = self.page.evaluate(
                """() => Math.max(
                    document.body.scrollHeight,
                    document.documentElement.scrollHeight
                )"""
            )
        except Exception as e:
            print(f"⚠️  Could not evaluate page height: {e}")
            # Fallback to single screenshot
            screenshot_path = self.take_screenshot(Path(screenshot_dir) / f"{prefix}_fold_01.png", timeout)
            return [{"path": str(screenshot_path), "scroll_top": 0}]
        
        num_folds = max(1, math.ceil(total_height / v_height))
        screenshots = []
        
        for idx in range(num_folds):
            try:
                scroll_top = min(idx * v_height, max(total_height - v_height, 0))
                self.page.evaluate(f"window.scrollTo(0, {scroll_top})")
                self.page.wait_for_timeout(450)
                filename = f"{prefix}_fold_{idx+1:02d}.png"
                path = Path(screenshot_dir) / filename
                self.page.screenshot(path=path, full_page=False, timeout=timeout, animations="disabled")
                screenshots.append({"path": str(path), "scroll_top": scroll_top})
            except Exception as e:
                print(f"⚠️  Failed to take screenshot fold {idx+1}: {e}")
                # Continue with screenshots taken so far
                if not screenshots:
                    # If first screenshot failed, raise to trigger fallback
                    raise
        
        try:
            self.page.evaluate("window.scrollTo(0, 0)")
            self.page.wait_for_timeout(250)
        except:
            pass  # Ignore errors on scroll back
        
        if screenshots:
            return screenshots
        else:
            # Fallback if all screenshots failed
            screenshot_path = self.take_screenshot(Path(screenshot_dir) / f"{prefix}_fold_01.png", timeout)
            return [{"path": str(screenshot_path), "scroll_top": 0}]
    
    def get_element_coordinates(self, selector):
        element = self.page.locator(selector).first
        box = element.bounding_box()
        if box:
            return {"x": box["x"], "y": box["y"]}
        return None
    
    def get_element_size(self, selector):
        element = self.page.locator(selector).first
        box = element.bounding_box()
        if box:
            return {"width": box["width"], "height": box["height"]}
        return None
    
    def get_viewport_size(self):
        return self.page.viewport_size
    
    def get_page_size(self):
        dimensions = self.page.evaluate(
            """() => ({
                width: Math.max(
                    document.body.scrollWidth,
                    document.documentElement.scrollWidth
                ),
                height: Math.max(
                    document.body.scrollHeight,
                    document.documentElement.scrollHeight
                )
            })"""
        )
        return dimensions
    
    def move_mouse(self, x, y, duration=0.35):
        steps = max(int(duration * 30), 12)
        self.page.mouse.move(x, y, steps=steps)
        self.page.mouse.click(x, y)
        return True
    
    def get_window_metrics(self):
        return self.page.evaluate(
            """() => ({
                screenX: window.screenX,
                screenY: window.screenY,
                outerWidth: window.outerWidth,
                outerHeight: window.outerHeight,
                innerWidth: window.innerWidth,
                innerHeight: window.innerHeight
            })"""
        )
    
    def scroll_to(self, x, y):
        self.page.evaluate(f"window.scrollTo({x}, {y})")
        self.page.wait_for_timeout(250)
    
    def viewport_to_screen(self, x, y):
        metrics = self.get_window_metrics()
        border_x = (metrics["outerWidth"] - metrics["innerWidth"]) / 2
        border_y = metrics["outerHeight"] - metrics["innerHeight"] - border_x
        screen_x = metrics["screenX"] + border_x + x
        screen_y = metrics["screenY"] + max(border_y, 0.0) + y
        return {"screen_x": screen_x, "screen_y": screen_y}
    
    def take_window_screenshot(self, path, timeout=30000):
        """Takes a screenshot of the entire browser window including chrome/tabs"""
        try:
            if not self.page or self.page.is_closed():
                return None
            
            self.page.screenshot(path=path, full_page=False, timeout=timeout, animations="disabled")
            return str(path)
        except Exception as e:
            print(f"⚠️  Window screenshot failed: {e}")
            return None


# ============================================================================
# PLAYWRIGHT MANAGER CLASS
# ============================================================================

class PlaywrightManager:
    def __init__(self, client, page=None):
        self.client = client
        self.page = page
    
    def set_page(self, page):
        self.page = page
    
    def generate_script(self, instruction, context=None):
        prompt = f"""Generate synchronous Playwright Python code based on this instruction.

        Instruction: {instruction}

        Requirements:
        - Use SYNCHRONOUS Playwright API only (no async/await)
        - Assume 'page' variable exists
        - No imports needed
        - Keep code simple

        URL NAVIGATION:
        - NEVER EVER hardcode/guess carrier URLs
        - NEVER use page.goto() with any carrier domain URLs
        - To reach carrier site: MUST find and click the carrier link, never navigate directly via page.goto()
        - All navigation to carrier sites must happen by clicking visible links/elements

        HANDLING NEW TABS:
        - Carrier links often open in new tabs/pages
        - When clicking a carrier link that might open a new tab, use this pattern:
          old_page = page
          with page.context.expect_page() as new_page_info:
              link.click()
          new_page = new_page_info.value
          if new_page:
              page = new_page  # Switch to the new page
              old_page.close()  # Close the aggregator tab
        - This waits for the new page event before clicking, then switches to it automatically
        - If you're not sure if a link opens a new tab, use this pattern anyway - it won't break if no new page opens

        HANDLING OVERLAYS, MODALS, AND STRICT MODE VIOLATIONS:
        - If you encounter "strict mode violation" (multiple elements found) or elements in overlays/modals:
          - If that fails and vision model provides coordinates, use coordinate-based clicking:
            page.mouse.click(x_coord, y_coord)  # Click at specific coordinates
        - Coordinate clicking is useful when selectors fail due to complex DOM, overlays, or multiple matching elements
        
        CARRIER SITE NAVIGATION (after reaching carrier homepage):
        - ALWAYS look for 'E-Services', 'e-Service', or 'eService' links in the top navigation
        - AVOID generic 'Tracking' text that appears in multiple places

        Generate code:"""

        response = self.client.chat.completions.create(
            model="gpt-4.1-mini",
            messages=[
                {"role": "system", "content": "You are a Playwright code generator. Output only synchronous Python code (NO async/await). No explanations or markdown."},
                {"role": "user", "content": prompt}
            ]
        )
        
        script = response.choices[0].message.content.strip()
        
        # Remove markdown code blocks if present
        if script.startswith("```python"):
            script = script[9:]
        if script.startswith("```"):
            script = script[3:]
        if script.endswith("```"):
            script = script[:-3]
        
        return script.strip()
    
    def compile_code(self, code, instruction=None, context=None, max_retries=3):
        for attempt in range(max_retries):
            try:
                compile(code, '<string>', 'exec')
                return {"success": True, "code": code, "attempts": attempt + 1}
            except SyntaxError as e:
                error_msg = f"SyntaxError at line {e.lineno}: {str(e)}"
                if attempt < max_retries - 1 and instruction:
                    code = self.generate_script(instruction, context)
                else:
                    return {"success": False, "error": error_msg, "attempts": attempt + 1}
            except Exception as e:
                error_msg = str(e)
                if attempt < max_retries - 1 and instruction:
                    code = self.generate_script(instruction, context)
                else:
                    return {"success": False, "error": error_msg, "attempts": attempt + 1}
        
        return {"success": False, "error": "Max retries reached", "attempts": max_retries}
    
    def execute(self, script):
        if not self.page:
            return {"success": False, "error": "No page object available"}
        try:
            local_vars = {"page": self.page, "result": {}}
            exec(script, {}, local_vars)
            result = local_vars.get("result")
            # Ensure result is a dict (not None or other type)
            if not isinstance(result, dict):
                result = {}
            
            # Check if script switched to a new page (for new tab handling)
            new_page = local_vars.get("page")
            switched_to_new_page = new_page and new_page != self.page
            
            # Don't include Page object in return dict (not JSON serializable)
            # We'll get the new page reference from local_vars in the calling code
            return_dict = {
                "success": True, 
                "result": result,
                "switched_to_new_page": switched_to_new_page
            }
            
            # Store the new page reference in a way we can retrieve it (attach to return dict as attribute)
            # This is a workaround since we can't serialize Page objects
            if switched_to_new_page:
                return_dict["_new_page_ref"] = new_page  # Internal reference, not logged
            
            return return_dict
        except Exception as e:
            error_str = str(e) if e else repr(e)
            return {"success": False, "error": error_str, "error_type": type(e).__name__}


# ============================================================================
# LOGGER CLASS
# ============================================================================

class Logger:
    def __init__(self, log_dir, run_id=None):
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.run_id = run_id or datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        self.complete_log_path = self.log_dir / "complete.jsonl"
        self.pipeline_log_path = self.log_dir / "pipeline.jsonl"
        self.current_step = 0
        self.step_start_time = None
        self.step_operations = []
        self.step_errors = []
    
    def log_operation(self, operation_type, data=None, success=True, duration_ms=None):
        entry = {
            "timestamp": datetime.now().isoformat(),
            "run_id": self.run_id,
            "step": self.current_step,
            "operation_type": operation_type,
            "data": data or {},
            "success": success
        }
        if duration_ms:
            entry["duration_ms"] = duration_ms
        
        with open(self.complete_log_path, "a") as f:
            f.write(json.dumps(entry) + "\n")
        
        self.step_operations.append(operation_type)
        if not success:
            self.step_errors.append({"operation": operation_type, "data": data})
    
    def start_step(self):
        self.current_step += 1
        self.step_start_time = time.time()
        self.step_operations = []
        self.step_errors = []
    
    def end_step(self, milestone=None, current_url=None, success=True):
        duration_ms = int((time.time() - self.step_start_time) * 1000) if self.step_start_time else 0
        
        pipeline_entry = {
            "run_id": self.run_id,
            "step": self.current_step,
            "timestamp": datetime.now().isoformat(),
            "operations": self.step_operations,
            "milestone": milestone,
            "current_url": current_url,
            "success": success,
            "errors": self.step_errors,
            "duration_ms": duration_ms
        }
        
        with open(self.pipeline_log_path, "a") as f:
            f.write(json.dumps(pipeline_entry) + "\n")
        
        return pipeline_entry
    
    def get_recent_pipeline_logs(self, count=6):
        if not self.pipeline_log_path.exists():
            return []
        
        with open(self.pipeline_log_path, "r") as f:
            lines = f.readlines()
        
        recent_lines = lines[-count:] if len(lines) > count else lines
        return [json.loads(line) for line in recent_lines]


# ============================================================================
# AGENT FUNCTIONS
# ============================================================================

def reasoning_agent(client, context):
    prompt = f"""Current Context:
            {json.dumps(context, indent=2)}
            Analyze the context and decide the next step."""

    response = client.chat.completions.create(
        model="gpt-4.1-mini",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPTS["reasoning"]},
            {"role": "user", "content": prompt}
        ]
    )
    
    result = response.choices[0].message.content.strip()
    
    # Extract JSON
    start = result.find("{")
    end = result.rfind("}") + 1
    if start != -1 and end > start:
        result = result[start:end]
    
    return json.loads(result)


def vision_agent(client, screenshot_path, objective):
    with open(screenshot_path, "rb") as f:
        image_data = base64.b64encode(f.read()).decode("utf-8")
    
    prompt = f"""Objective: {objective}
            Analyze this screenshot and locate the elements."""

    response = client.chat.completions.create(
        model="gpt-4.1-mini",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPTS["vision"]},
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{image_data}"}}
            ]}
        ]
    )
    
    result = response.choices[0].message.content.strip()
    
    # Extract JSON
    start = result.find("{")
    end = result.rfind("}") + 1
    if start != -1 and end > start:
        result = result[start:end]
    
    return json.loads(result)


def language_agent(client, context, vision_info, reasoning_instruction=None):
    prompt = f"""Reasoning Agent's Instruction:
            {reasoning_instruction if reasoning_instruction else "Not provided"}
            
            Context:
            {json.dumps(context, indent=2)}

            Vision Analysis:
            {json.dumps(vision_info, indent=2)}

            Based on the reasoning agent's instruction above, decide if code is needed and provide instruction for playwright manager."""

    response = client.chat.completions.create(
        model="gpt-4.1-mini",
        messages=[
            {"role": "system", "content": SYSTEM_PROMPTS["language"]},
            {"role": "user", "content": prompt}
        ]
    )
    
    result = response.choices[0].message.content.strip()
    
    # Extract JSON
    start = result.find("{")
    end = result.rfind("}") + 1
    if start != -1 and end > start:
        result = result[start:end]
    
    return json.loads(result)


def mock_tracking_process(booking_id, is_cached=False):
    if is_cached:
        # Faster for cached requests (2-4 seconds)
        time.sleep(random.uniform(2, 4))
    else:
        # Slower for fresh requests (8-15 seconds)
        time.sleep(random.uniform(8, 15))
    
    # Mock voyage numbers and dates based on booking ID
    voyage_mapping = {
        "SINI25432400": ("YM MANDATE 0096W", "2025-02-28"),
    }
    
    if booking_id in voyage_mapping:
        voyage_number, arrival_date = voyage_mapping[booking_id]
    else:
        # Generate random but consistent data for unknown booking IDs
        random.seed(booking_id)  # Consistent random based on booking ID
        voyage_number = f"{random.randint(1, 999):03d}{random.choice(['W', 'E', 'N', 'S'])}"
        arrival_date = (datetime.now() + timedelta(days=random.randint(5, 30))).strftime("%Y-%m-%d")
    
    return voyage_number, arrival_date

def detect_repeated_failures(history, threshold=2):
    if len(history) < 2:
        return None
    
    recent_errors = []
    for entry in history[-3:]:
        if entry.get("errors") and len(entry["errors"]) > 0:
            recent_errors.append(entry)
    
    if len(recent_errors) >= threshold:
        return {
            "detected": True,
            "count": len(recent_errors),
            "pattern": "Multiple consecutive failures detected",
            "recommendation": "Switch to alternative approach immediately"
        }
    
    return None

def real_tracking_process(booking_id, carrier="hmm", max_steps=20):
    client = OpenAI()
    log_dir = Path("logs") / booking_id
    run_id = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    
    # Clean up existing logs for this booking ID with retry logic
    if log_dir.exists():
        try:
            shutil.rmtree(log_dir)
            print(f"🧹 Cleaned up existing logs for {booking_id}")
        except Exception as cleanup_error:
            print(f"⚠️  Could not fully clean up logs (files may be in use): {cleanup_error}")
            # Continue anyway - run_id will distinguish this run's logs
    
    logger = Logger(log_dir, run_id)
    print(f"🔖 Run ID: {run_id}")
    context = CurrentContext()
    context.set_goal(booking_id, carrier)
    print(f"📦 Tracking booking {booking_id} for carrier: {carrier}")
    
    # Wait a few seconds for main-simple-test.py to finish initial navigation
    print("⏳ Waiting for browser to be ready...")
    time.sleep(5)
    
    # Connect to existing browser via CDP
    playwright = sync_playwright().start()
    try:
        browser = playwright.chromium.connect_over_cdp("http://localhost:9222")
        print("✅ Connected to existing browser session")
        
        # Use the existing page from main-simple-test.py (usually Google.com)
        contexts = browser.contexts
        if contexts and contexts[0].pages:
            # Use the first existing page (opened by main-simple-test.py)
            page = contexts[0].pages[0]
            print(f"📄 Using existing page: {page.url}")
        else:
            # Fallback: create new page if none exists (shouldn't happen)
            if contexts:
                page = contexts[0].new_page()
            else:
                page = browser.new_page()
            print(f"📄 Created new page (no existing pages found)")

        vision_helpers = VisionHelpers(page)
        playwright_mgr = PlaywrightManager(client, page)
        
        context.update_url(page.url)
        context.update_milestone("Starting automation")
        
        for step in range(1, max_steps + 1):
            if "voyage_number" in context.extracted_data and "arrival_date" in context.extracted_data:
                logger.log_operation("goal_achieved", context.extracted_data)
                break
            
            logger.start_step()
            logger.log_operation("step_start", {"step": step, "booking_id": booking_id})
            
            context.clear_stale_context()
            
            failure_detection = detect_repeated_failures(context.history)
            if failure_detection:
                logger.log_operation("failure_pattern_detected", failure_detection, success=False)
                print(f"⚠️  Repeated failures detected: {failure_detection['pattern']}")
            
            context_dict = context.to_dict()
            if failure_detection:
                context_dict["failure_alert"] = failure_detection
            
            logger.log_operation("reasoning_query", {"context": context_dict})
            reasoning_result = reasoning_agent(client, context_dict)
            logger.log_operation("reasoning_response", reasoning_result)
            
            if reasoning_result.get("goal_achieved"):
                logger.log_operation("goal_achieved", context.extracted_data)
                logger.end_step(
                    milestone=reasoning_result.get("next_milestone"),
                    current_url=context.current_url,
                    success=True
                )
                break
            
            screenshot_dir = log_dir / "screenshots"
            screenshot_dir.mkdir(parents=True, exist_ok=True)
            
            screenshots = []
            try:
                screenshots = vision_helpers.take_multifold_screenshots(f"step_{step}", screenshot_dir)
                logger.log_operation("screenshot_multifold", {"count": len(screenshots), "paths": [s["path"] for s in screenshots]})
            except Exception as e:
                logger.log_operation("screenshot_error", {"error": str(e), "error_type": type(e).__name__}, success=False)
                print(f"⚠️  Screenshot failed: {e}")
                try:
                    single_screenshot = vision_helpers.take_screenshot(screenshot_dir / f"step_{step}_fallback.png")
                    screenshots = [{"path": str(single_screenshot), "scroll_top": 0}]
                    logger.log_operation("screenshot_fallback", {"path": str(single_screenshot)})
                except Exception as fallback_error:
                    logger.log_operation("screenshot_fallback_failed", {"error": str(fallback_error)}, success=False)
                    print(f"⚠️  Screenshot fallback also failed: {fallback_error}")
            
            context.update_screenshots(screenshots[0]["path"] if screenshots else None, screenshots)
            
            reasoning_instruction = reasoning_result.get("language_instruction", "")
            logger.log_operation("language_query", {"context": context.to_dict(), "reasoning_instruction": reasoning_instruction})
            language_result = language_agent(client, context.to_dict(), [], reasoning_instruction)
            logger.log_operation("language_response", language_result)
            
            vision_results = []
            if language_result.get("needs_vision"):
                vision_objective = reasoning_result.get("vision_objective", "Analyze the page")
                for screenshot in screenshots:
                    logger.log_operation("vision_query", {"screenshot": screenshot["path"], "objective": vision_objective})
                    try:
                        vision_result = vision_agent(client, screenshot["path"], vision_objective)
                        logger.log_operation("vision_response", vision_result)
                        vision_results.append(vision_result)
                        if vision_result.get("found"):
                            break
                    except Exception as e:
                        logger.log_operation("vision_error", {"error": str(e)}, success=False)
                
                if vision_results:
                    logger.log_operation("language_query_with_vision", {"vision_results": vision_results})
                    language_result = language_agent(client, context.to_dict(), vision_results, reasoning_instruction)
                    logger.log_operation("language_response_with_vision", language_result)
            
            if language_result.get("needs_code"):
                instruction = language_result.get("instruction")
                context.update_script(None, instruction)
                
                logger.log_operation("script_generation_request", {"instruction": instruction})
                script = playwright_mgr.generate_script(instruction, context.to_dict())
                logger.log_operation("script_generation_response", {"script": script})
                
                compile_result = playwright_mgr.compile_code(script, instruction, context.to_dict())
                logger.log_operation("script_compilation", compile_result)
                
                if compile_result["success"]:
                    logger.log_operation("script_execution_start", {"script": compile_result["code"]})
                    exec_result = playwright_mgr.execute(compile_result["code"])
                    
                    context.update_script(compile_result["code"], instruction)
                    
                    new_page_ref = exec_result.pop("_new_page_ref", None) if exec_result.get("success") else None
                    
                    logger.log_operation("script_execution_result", exec_result)
                    context.update_response(exec_result, "executed")
                    
                    if exec_result.get("switched_to_new_page") and new_page_ref:
                        try:
                            new_page = new_page_ref
                            old_url = page.url if not page.is_closed() else "unknown"
                            old_page = page  # Store reference to old page before switching
                            
                            page = new_page
                            vision_helpers.page = new_page
                            playwright_mgr.set_page(new_page)
                            
                            # Close the old aggregator tab after successful switch
                            try:
                                if not old_page.is_closed():
                                    old_page.close()
                                    print(f"🗑️  Closed old tab: {old_url}")
                            except Exception as close_error:
                                print(f"⚠️  Could not close old tab: {close_error}")
                            
                            new_url = new_page.url if not new_page.is_closed() else "unknown"
                            context.update_url(new_url)
                            logger.log_operation("tab_switched", {
                                "old_url": old_url, 
                                "new_url": new_url,
                                "old_tab_closed": True,
                                "step": step
                            })
                            print(f"🔄 Switched to new tab: {old_url} → {new_url}")
                        except Exception as e:
                            logger.log_operation("tab_switch_error", {"error": str(e)}, success=False)
                            print(f"⚠️  Error switching to new tab: {e}")
                    
                    try:
                        time.sleep(0.5)
                        current_url = page.url if not page.is_closed() else context.current_url or "unknown"
                        context.update_url(current_url)
                        logger.log_operation("url_updated_after_script", {"url": current_url})
                    except Exception as e:
                        logger.log_operation("url_update_error_after_script", {"error": str(e)}, success=False)
                else:
                    logger.log_operation("script_compilation_failed", compile_result, success=False)
                    context.update_response(compile_result, "compilation_failed")
            
            post_execution_screenshots = []
            if language_result.get("needs_code"):
                try:
                    post_execution_screenshots = vision_helpers.take_multifold_screenshots(f"step_{step}_post", screenshot_dir)
                    logger.log_operation("screenshot_post_execution", {"count": len(post_execution_screenshots), "paths": [s["path"] for s in post_execution_screenshots]})
                except Exception as e:
                    logger.log_operation("screenshot_post_execution_error", {"error": str(e)}, success=False)
                    try:
                        single_screenshot = vision_helpers.take_screenshot(screenshot_dir / f"step_{step}_post_fallback.png")
                        post_execution_screenshots = [{"path": str(single_screenshot), "scroll_top": 0}]
                    except:
                        pass
            
            post_execution_vision_results = []
            if post_execution_screenshots:
                post_vision_objective = "Analyze the current page state after the action was executed. Identify what changed, if navigation occurred, if new elements appeared, or if any errors are visible."
                for screenshot in post_execution_screenshots:
                    logger.log_operation("vision_query_post_execution", {"screenshot": screenshot["path"], "objective": post_vision_objective})
                    try:
                        vision_result = vision_agent(client, screenshot["path"], post_vision_objective)
                        logger.log_operation("vision_response_post_execution", vision_result)
                        post_execution_vision_results.append(vision_result)
                        if vision_result.get("found"):
                            break
                    except Exception as e:
                        logger.log_operation("vision_error_post_execution", {"error": str(e)}, success=False)
            
            if post_execution_vision_results:
                context.vision_analysis_after_action = post_execution_vision_results
            
            try:
                current_url = page.url if not page.is_closed() else context.current_url or "unknown"
                context.update_url(current_url)
            except Exception as e:
                logger.log_operation("url_update_error", {"error": str(e)}, success=False)
                pass
            
            context.update_milestone(reasoning_result.get("next_milestone"))
            
            data_to_extract = language_result.get("data_to_extract", [])
            if data_to_extract:
                logger.log_operation("data_extraction_attempt", {"fields": data_to_extract})
                if context.last_response_data and isinstance(context.last_response_data, dict):
                    result = context.last_response_data.get("result")
                    if result:
                        context.extracted_data.update(result)
            
            try:
                step_url = page.url if not page.is_closed() else context.current_url or "unknown"
            except Exception:
                step_url = context.current_url or "unknown"
            
            pipeline_entry = logger.end_step(
                milestone=reasoning_result.get("next_milestone"),
                current_url=step_url,
                success=True
            )
            context.add_to_history(pipeline_entry)
        
        print("🎉 Automation completed!")
        return context.extracted_data
        
    except Exception as e:
        error_str = str(e)
        print("❌ Error during automation:", error_str)
        import traceback
        try:
            logger.log_operation("automation_error", {"error": error_str, "error_type": type(e).__name__, "traceback": traceback.format_exc()}, success=False)
        except:
            pass  # Logger might not be initialized yet
        try:
            return context.extracted_data
        except:
            return {}
    finally:
        playwright.stop()

@app.route('/health', methods=['GET'])
def health_check():
    return jsonify({"status": "healthy", "timestamp": datetime.now().isoformat()})

@app.route('/track', methods=['POST'])
def track_booking():
    try:
        data = request.json
        booking_id = data.get('booking_id')
        carrier = data.get('carrier', 'hmm')
        force_fresh = data.get('force_fresh', False)
        
        if not booking_id:
            return jsonify({"error": "booking_id is required"}), 400
        
        start_time = time.time()
        
        extracted_data = real_tracking_process(booking_id, carrier)
        
        execution_time = time.time() - start_time
        
        response = {
            "success": True,
            "booking_id": booking_id,
            "voyage_number": extracted_data.get("voyage_number"),
            "arrival_date": extracted_data.get("arrival_date"),
            "execution_time": round(execution_time, 2),
            "timestamp": datetime.now().isoformat(),
            "extracted_data": extracted_data
        }
        
        return jsonify(response)
        
    except Exception as e:
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)