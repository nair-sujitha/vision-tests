import os
import asyncio
import base64
import json
import re
from typing import Tuple, List, Dict, Any, Optional

from google import genai
from google.genai import types

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

MODEL_ID = "gemini-2.5-computer-use-preview-10-2025"
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
if not GEMINI_API_KEY:
    raise RuntimeError("Missing GEMINI_API_KEY env var")

client = genai.Client(api_key=GEMINI_API_KEY)
CAPS_PATH = os.path.abspath("capabilities.json")

ANDROID_BUNDLE_ID = "com.thehomedepotca"  # <-- confirm this is correct for your installed app


# ----------------- misc helpers -----------------
def b64_to_png_bytes(b64_str: str) -> bytes:
    return base64.b64decode(b64_str)

def save_debug_screenshot_png(png_bytes: bytes, step: int) -> None:
    os.makedirs("automation_debug", exist_ok=True)
    path = os.path.join("automation_debug", f"step_{step}.png")
    with open(path, "wb") as f:
        f.write(png_bytes)
    print(f"📸 Saved {path}")

async def get_screen_size(session: ClientSession) -> Tuple[int, int]:
    # Parse [0,0][W,H] from page source if present
    try:
        r = await session.call_tool("get_page_source", {})
        xml = r.content[0].text if r.content else ""
        m = re.search(r'\[0,0\]\[(\d+),(\d+)\]', xml)
        if m:
            return int(m.group(1)), int(m.group(2))
    except Exception:
        pass
    return 1080, 2400

def to_px_maybe_norm(x: float, y: float, w: int, h: int) -> Tuple[int, int]:
    """
    If model gives 0..1000 coords, scale to px. Otherwise assume already px.
    """
    if 0 <= x <= 1000 and 0 <= y <= 1000:
        return int((x / 1000.0) * w), int((y / 1000.0) * h)
    return int(x), int(y)

def px_to_norm(x_px: float, y_px: float, w: int, h: int) -> Tuple[float, float]:
    xn = max(0.0, min(1.0, x_px / float(w)))
    yn = max(0.0, min(1.0, y_px / float(h)))
    return xn, yn

def w3c_tap_gesture(xn: float, yn: float) -> str:
    """
    Returns gestureDescription JSON string for a tap at normalized coords.
    """
    actions = [
        {
            "type": "pointer",
            "id": "f1",
            "parameters": {"pointerType": "touch"},
            "actions": [
                {"type": "pointerMove", "duration": 0, "x": xn, "y": yn},
                {"type": "pointerDown", "button": 0},
                {"type": "pause", "duration": 60},
                {"type": "pointerUp", "button": 0},
            ],
        }
    ]
    return json.dumps(actions)

def w3c_swipe_gesture(x1: float, y1: float, x2: float, y2: float, duration_ms: int = 350) -> str:
    """
    Swipe from (x1,y1) to (x2,y2) in normalized coords.
    """
    actions = [
        {
            "type": "pointer",
            "id": "f1",
            "parameters": {"pointerType": "touch"},
            "actions": [
                {"type": "pointerMove", "duration": 0, "x": x1, "y": y1},
                {"type": "pointerDown", "button": 0},
                {"type": "pointerMove", "duration": duration_ms, "x": x2, "y": y2},
                {"type": "pointerUp", "button": 0},
            ],
        }
    ]
    return json.dumps(actions)

def extract_calls(resp: types.GenerateContentResponse) -> List[types.FunctionCall]:
    parts = resp.candidates[0].content.parts
    return [p.function_call for p in parts if p.function_call]


# ----------------- MCP primitive actions (correct for your schema) -----------------
async def mcp_tap_xy(session: ClientSession, x_px: int, y_px: int, w: int, h: int) -> None:
    xn, yn = px_to_norm(x_px, y_px, w, h)
    gesture = w3c_tap_gesture(xn, yn)
    await session.call_tool("simulate_gesture", {"gestureDescription": gesture})
    print(f"🖱️ tap px({x_px},{y_px}) norm({xn:.3f},{yn:.3f})")

async def mcp_type(session: ClientSession, text: str, press_enter: bool) -> None:
    # gavrix tool list includes enter_text
    await session.call_tool("enter_text", {"text": text})
    print(f"⌨️ type '{text}'")
    if press_enter:
        # If your server has no keypress tool, you can often type "\n"
        try:
            await session.call_tool("enter_text", {"text": "\n"})
        except Exception:
            pass

async def mcp_scroll(session: ClientSession, direction: str) -> None:
    # simple center swipe
    # down = swipe up (finger moves up to scroll down)
    if direction.lower() == "down":
        g = w3c_swipe_gesture(0.5, 0.65, 0.5, 0.30)
    else:
        g = w3c_swipe_gesture(0.5, 0.30, 0.5, 0.65)
    await session.call_tool("simulate_gesture", {"gestureDescription": g})
    print(f"↕️ scroll {direction}")

async def find_element(session: ClientSession, strategy: str, selector: str) -> Optional[str]:
    """
    Your find_element returns something; typically content[0].text is JSON containing elementId,
    or it might directly be the elementId string. We'll handle both.
    """
    try:
        r = await session.call_tool("find_element", {"strategy": strategy, "selector": selector})
        raw = r.content[0].text if r.content else ""
        # try json first
        try:
            obj = json.loads(raw)
            # common patterns
            if isinstance(obj, dict):
                for k in ("elementId", "element_id", "id", "ELEMENT"):
                    if k in obj and isinstance(obj[k], str):
                        return obj[k]
            # sometimes it's already a string in JSON
            if isinstance(obj, str):
                return obj
        except Exception:
            pass
        # if not json, treat raw as elementId
        if raw and len(raw) < 200:
            return raw.strip()
    except Exception:
        return None
    return None

async def tap_element(session: ClientSession, element_id: str) -> None:
    await session.call_tool("tap_element", {"elementId": element_id})
    print(f"🖱️ tap_element {element_id}")

async def enter_text(session: ClientSession, element_id: str, text: str) -> None:
    await session.call_tool("enter_text", {"elementId": element_id, "text": text})
    print(f"⌨️ enter_text '{text}' into {element_id}")


# ----------------- semantic (low-maintenance) search-field logic -----------------
async def focus_search_field(session: ClientSession) -> Optional[str]:
    """
    Try a few stable-ish selectors using -android uiautomator.
    Returns elementId if found.
    """
    candidates = [
        # content-desc / accessibility
        'new UiSelector().descriptionContains("Search")',
        'new UiSelector().descriptionContains("search")',
        # text labels
        'new UiSelector().textContains("Search")',
        'new UiSelector().textContains("search")',
        # editable fields
        'new UiSelector().className("android.widget.EditText")',
    ]

    for sel in candidates:
        el = await find_element(session, "-android uiautomator", sel)
        if el:
            return el
    return None

async def try_submit_search(session: ClientSession) -> None:
    """
    Fallback submission: tap a likely Search button/icon.
    """
    candidates = [
        'new UiSelector().descriptionContains("Search")',
        'new UiSelector().textContains("Search")',
        'new UiSelector().textContains("SEARCH")',
    ]
    for sel in candidates:
        el = await find_element(session, "-android uiautomator", sel)
        if el:
            await tap_element(session, el)
            return


# ----------------- main loop -----------------
async def run_agentic_mcp(goal: str, max_turns: int = 20) -> None:
    mcp_env = os.environ.copy()
    mcp_env.update({
        "CAPABILITIES_CONFIG": CAPS_PATH,
        "NODE_NO_WARNINGS": "1",
    })

    # Use local installed binary if you have it in project
    server_params = StdioServerParameters(
        command=os.path.abspath(r".\node_modules\.bin\appium-mcp.cmd"),
        args=[],
        env=mcp_env,
    )

    print("🔌 Starting MCP server (stdio)...")
    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            print("✅ MCP session initialized")

            tools = await session.list_tools()
            print("🧰 Tools:", ", ".join([t.name for t in tools.tools]))

            await session.call_tool("start_session", {"platform": "android"})
            await session.call_tool("launch_app", {"bundleId": ANDROID_BUNDLE_ID})
            print("✅ App launched via MCP")

            # REQUIRED by this model
            tools_cfg = types.GenerateContentConfig(
                tools=[types.Tool(computer_use=types.ComputerUse(
                    environment=types.Environment.ENVIRONMENT_UNSPECIFIED
                ))]
            )

            history: List[types.Content] = []

            for turn in range(1, max_turns + 1):
                snap = await session.call_tool("get_screenshot", {})
                b64 = snap.content[0].text
                img_bytes = b64_to_png_bytes(b64)
                save_debug_screenshot_png(img_bytes, turn)

                w, h = await get_screen_size(session)
                print(f"📐 Screen {w}x{h}")

                prompt = (
                    f"Goal: {goal}\n"
                    f"Turn: {turn}\n"
                    f"Screen: {w}x{h}\n\n"
                    "Use Computer Use actions ONLY (click_at, type_text_at, scroll_document).\n"
                    "When typing, prefer type_text_at with press_enter if appropriate.\n"
                    "When you need to select first result, click_at on it.\n"
                )

                user_msg = types.Content(role="user", parts=[
                    types.Part(text=prompt),
                    types.Part.from_bytes(data=img_bytes, mime_type="image/png"),
                ])

                context = history[-6:]
                resp = client.models.generate_content(
                    model=MODEL_ID,
                    contents=context + [user_msg],
                    config=tools_cfg,
                )

                history.append(user_msg)
                history.append(resp.candidates[0].content)

                calls = extract_calls(resp)
                if not calls:
                    print("🏁 No more actions.")
                    print(resp.text)
                    break

                for call in calls:
                    name = call.name
                    args: Dict[str, Any] = dict(call.args or {})
                    print(f"🤖 Model action: {name} args={args}")

                    if name == "type_text_at":
                        text = str(args.get("text", ""))
                        press_enter = bool(args.get("press_enter", False))

                        # fallback: coordinate tap + gesture + then try to type into first EditText
                        x = float(args.get("x", 0))
                        y = float(args.get("y", 0))
                        x_px, y_px = to_px_maybe_norm(x, y, w, h)
                        await mcp_tap_xy(session, x_px, y_px, w, h)
                        await asyncio.sleep(0.25)

                        el2 = await focus_search_field(session)
                        if el2:
                            await enter_text(session, el2, text + ("\n" if press_enter else ""))
                            if press_enter:
                                await asyncio.sleep(0.5)
                                await try_submit_search(session)
                        else:
                            print("⚠️ Could not find an input field to type into.")

                        await mcp_tap(session, x_px, y_px, w, h)
                        await asyncio.sleep(0.4)
                        await mcp_type(session, text, press_enter)

                    elif name == "click_at":
                        x = float(args.get("x", 0))
                        y = float(args.get("y", 0))
                        x_px, y_px = to_px_maybe_norm(x, y, w, h)
                        await mcp_tap_xy(session, x_px, y_px, w, h)

                    elif name == "scroll_document":
                        direction = str(args.get("direction", "down"))
                        await mcp_scroll(session, direction)

                    else:
                        print(f"⚠️ Unhandled Computer Use action: {name}")

                await asyncio.sleep(2)

            await session.call_tool("end_session", {})
            print("✅ MCP session ended")


if __name__ == "__main__":
    goal = (
        "Search for 'hammer', select the first one in the search list, "
        "verify you navigated to the product details page, verify price is shown, "
        "and check if 'Add to Cart' is visible."
    )
    asyncio.run(run_agentic_mcp(goal))
