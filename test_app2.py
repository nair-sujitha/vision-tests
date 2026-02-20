import asyncio
import os
import re
import subprocess
from datetime import datetime
from google import genai
from google.genai import types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


# --- COLORS FOR DEBUGGING ---
class Colors:
    VISUAL = '\033[95m'  # Pink
    TECHNICAL = '\033[94m'  # Blue
    HEADER = '\033[92m'  # Green
    ENDC = '\033[0m'


# --- CONFIGURATION ---
MODEL_ID = "gemini-2.5-computer-use-preview-10-2025"
API_KEY = os.getenv("GEMINI_API_KEY")
DEBUG_DIR = "automation_debug"
ACTION_CALLS = {"click_at", "type_text_at", "scroll_document"}
os.makedirs(DEBUG_DIR, exist_ok=True)
SYSTEM_PROMPT = """
You are an expert mobile QA agent. 
Use 'computer_use' for navigation and 'appium_mcp' tools for technical verification.

RULES:
- If a visual click doesn't change the screen, use 'appium_get_page_source' to see the technical UI state.
- If you are stuck, use 'appium_get_orientation' to verify the connection is still alive.
"""


# --- UTILS ---
def get_emulator_size():
    output = subprocess.check_output(["adb", "shell", "wm", "size"]).decode("utf-8")
    match = re.search(r"(\d+)x(\d+)", output)
    return (int(match.group(1)), int(match.group(2))) if match else (1080, 2400)


def capture_screenshot(step):
    filename = f"{DEBUG_DIR}/step_{step}.png"
    subprocess.run(["adb", "shell", "screencap", "-p", "/sdcard/screen.png"], check=True)
    subprocess.run(["adb", "pull", "/sdcard/screen.png", filename], capture_output=True, check=True)
    with open(filename, "rb") as f:
        return f.read()


def scale_coords(gemini_x, gemini_y, real_w, real_h):
    return int((gemini_x / 1000) * real_w), int((gemini_y / 1000) * real_h)


# --- HYBRID AUTOMATION LOOP ---
async def run_hybrid_agent(goal):
    width, height = get_emulator_size()
    client = genai.Client(api_key=API_KEY)

    # Official MCP Server
    server_params = StdioServerParameters(command="npx", args=["-y", "appium-mcp@latest"])

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            print(f"{Colors.HEADER}🚀 Hybrid Agent Online. Width: {width}, Height: {height}{Colors.ENDC}")

            print(f"{Colors.TECHNICAL}🔧 Creating Technical Appium Session...{Colors.ENDC}")
            try:
                # This connects the MCP server to your actual device
                await session.call_tool("create_session", {
                    "platform": "android",
                    "capabilities": {
                        "platformName": "Android",
                        "appium:automationName": "UiAutomator2",
                        "appium:deviceName": "emulator-5554",
                        "appium:noReset": True,
                        "appium:ensureWebviewsHavePages": True
                    }
                })
            except Exception as e:
                print(f"⚠️ Session init warning: {e}. (It might already exist)")

            # --- STEP 1.5: LAUNCH THE APP ---
            print(f"{Colors.HEADER}🚀 Launching Home Depot Canada...{Colors.ENDC}")
            package_name = "com.thehomedepotca"  # Verify this via 'adb shell pm list packages'
            try:
                # Force-stop first to ensure a clean state, then launch
                subprocess.run(["adb", "shell", "am", "force-stop", package_name], check=True)
                await asyncio.sleep(1)

                # Launch the main activity
                subprocess.run([
                    "adb", "shell", "monkey",
                    "-p", package_name,
                    "-c", "android.intent.category.LAUNCHER", "1"
                ], check=True)

                print("⏳ Waiting for app splash screen to clear...")
                await asyncio.sleep(7)  # Give it time to load the home screen
            except Exception as e:
                print(f"❌ Failed to launch app: {e}")

            # Register tools: Vision + Technical MCP tools
            # --- FIX: Sanitized Tool Registration ---
            mcp_tools = await session.list_tools()

            def sanitize_schema(schema):
                """Removes metadata fields like $schema that Gemini's SDK rejects."""
                if not isinstance(schema, dict):
                    return schema

                # Fields that Gemini/Pydantic hates in the top-level parameters
                forbidden_keys = ["$schema", "additionalProperties"]

                # Create a clean copy
                clean = {k: v for k, v in schema.items() if k not in forbidden_keys}

                # Recursively clean nested properties if they exist
                if "properties" in clean:
                    clean["properties"] = {
                        k: sanitize_schema(v) for k, v in clean["properties"].items()
                    }
                return clean

            gemini_tools = [
                types.Tool(computer_use=types.ComputerUse(environment=types.Environment.ENVIRONMENT_BROWSER)),
                types.Tool(function_declarations=[
                    types.FunctionDeclaration(
                        name=t.name,
                        description=t.description,
                        parameters=sanitize_schema(t.inputSchema)  # Use the sanitized schema here
                    ) for t in mcp_tools.tools if t.name.startswith("appium_get") or t.name == "appium_handle_alert"
                ])
            ]

            history = []
            for turn in range(20):
                # Keep history lean to avoid 429 errors
                if len(history) > 6:  # Keep roughly the last 3 turns (User + Model = 2 parts per turn)
                    history = history[-6:]
                img_bytes = capture_screenshot(turn)
                # Turn the current state into a User Turn
                current_user_turn = types.Content(role="user", parts=[
                    types.Part(text=f"Turn {turn}. Goal: {goal}"),
                    types.Part.from_bytes(data=img_bytes, mime_type="image/png")
                ])



                try:
                    response = client.models.generate_content(
                        model=MODEL_ID,
                        contents=history + [current_user_turn],
                        config=types.GenerateContentConfig(
                            system_instruction=SYSTEM_PROMPT,
                            tools=gemini_tools,
                            temperature=0.0  # Keep it precise
                        )
                    )
                except Exception as e:
                    if "429" in str(e):
                        print(f"🛑 Quota hit. Sleeping 30s...")
                        await asyncio.sleep(30)
                        continue
                    raise e



                history.append(current_user_turn)
                model_content = response.candidates[0].content
                history.append(model_content)

                found_action = False
                for part in model_content.parts:
                    if part.text:
                        print(f"🧠 Gemini Thought: {part.text}")

                    if part.function_call:
                        found_action = True
                        call = part.function_call



                        # --- BRANCH A: VISION-BASED ACTIONS (ADB) ---
                        if call.name in ACTION_CALLS:
                            x, y = scale_coords(call.args.get('x', 0), call.args.get('y', 0), width, height)
                            # Execute the physical ADB action
                            action_desc = ""
                            if "click" in call.name:
                                print(f"{Colors.VISUAL}🖱️ VISUAL ACTION: Tapping ({x}, {y}){Colors.ENDC}")
                                subprocess.run(["adb", "shell", "input", "tap", str(x), str(y)])
                                action_desc = f"Clicked at ({x}, {y})"
                            elif "type_text_at" in call.name:
                                print(
                                    f"{Colors.VISUAL}⌨️ VISUAL ACTION: Typing '{call.args['text']}' at ({x}, {y}){Colors.ENDC}")
                                subprocess.run(["adb", "shell", "input", "tap", str(x), str(y)])
                                await asyncio.sleep(0.5)
                                subprocess.run(["adb", "shell", "input", "text", call.args['text']])
                                if call.args.get('press_enter'):
                                    subprocess.run(["adb", "shell", "input", "keyevent", "66"])
                                action_desc = f"Typed '{call.args['text']}'"
                            elif "scroll_document" in call.name:
                                direction = call.args.get('direction', 'down')
                                # Swipe logic: Start center, move up to pull page down
                                sx, sy = width // 2, height // 2
                                ex, ey = width // 2, (height // 4 if direction == 'down' else height * 3 // 4)
                                print(f"{Colors.VISUAL}↕️ VISUAL ACTION: Swiping {direction}...{Colors.ENDC}")
                                subprocess.run(["adb", "shell", "input", "swipe", str(sx), str(sy), str(ex), str(ey), "400"])
                                print(f"↕️ Action: Scrolled {direction}")
                                action_desc = f"Scrolled '{direction}'"
                            # CRITICAL FIX: Add a dummy tool response for visual actions
                            history.append(types.Content(role="tool", parts=[
                                types.Part.from_function_response(
                                    name=call.name,
                                    response={"result": action_desc}
                                )
                            ]))

                        # --- BRANCH B: TECHNICAL ACTIONS (MCP) ---
                        elif call.name.startswith("appium_"):
                            print(f"{Colors.TECHNICAL}🔍 MCP TECHNICAL PIVOT: Calling {call.name}{Colors.ENDC}")
                            try:
                                mcp_result = await session.call_tool(call.name, call.args)

                                # Log what we found technically
                                log_text = mcp_result.content[0].text if mcp_result.content else "No content returned"
                                print(f"{Colors.TECHNICAL}📊 Technical Result: {log_text[:100]}...{Colors.ENDC}")

                                # Feed the info back to Gemini
                                history.append(types.Content(role="tool", parts=[
                                    types.Part.from_function_response(name=call.name,
                                                                      response={"result": str(mcp_result)})
                                ]))
                            except Exception as e:
                                print(f"{Colors.TECHNICAL}❌ MCP Tool Error: {str(e)}{Colors.ENDC}")
                                # Tell Gemini the tool failed so it can try a different way
                                history.append(types.Content(role="tool", parts=[
                                    types.Part.from_function_response(name=call.name, response={
                                        "error": f"Tool failed or does not exist: {str(e)}"})
                                ]))

                # --- THE IMPROVED STOP CONDITION ---
                if not found_action:
                    print(f"\n{Colors.HEADER}🏁 Goal reached or no actions left. Generating report...{Colors.ENDC}")

                    # Pass the full history + a targeted verification prompt
                    verification_prompt = (
                        f"Goal: {goal}\n\n"
                        "You have finished your actions. Review your history above and provide a final summary: "
                        "1. Did you successfully complete the goal? "
                        "2. What was the final state of the app? "
                        "3. List any obstacles or interesting technical details you observed."
                    )

                    try:
                        final_check = client.models.generate_content(
                            model=MODEL_ID,
                            contents=history + [types.Part(text=verification_prompt)],
                            config=types.GenerateContentConfig(
                                # Ensure the tool is still registered so it knows the context
                                tools=gemini_tools,
                                temperature=0.0
                            )
                        )

                        report = final_check.text
                        print(f"\n{Colors.VISUAL}✨ FINAL VERIFICATION REPORT:{Colors.ENDC}")
                        print(f"{'═' * 40}\n{report}\n{'═' * 40}")

                    except Exception as e:
                        print(f"⚠️ Verification failed: {e}")

                    break

                # Standard cooldown for UI animations
                await asyncio.sleep(4)


if __name__ == "__main__":
    goal = (
        "Search for 'hammer', select the first one in the search list, "
        "verify you navigated to the product details page, verify price is shown, "
        "and check if 'Add to Cart' is visible."
    )
    asyncio.run(run_hybrid_agent(goal))