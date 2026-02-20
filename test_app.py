import asyncio
import os
import base64
from google import genai
from google.genai import types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import time
from datetime import datetime
from health_check import check_system_health
import re

# --- CONFIGURATION ---
GEMINI_API_KEY = "AIzaSyCnufRsLH5E8MyAqEgxu9ogp-DiinyOskQ"
MODEL_ID = "gemini-2.5-computer-use-preview-10-2025"
client = genai.Client(api_key=GEMINI_API_KEY)

# Point this to your capabilities file
CAPS_PATH = os.path.abspath("capabilities.json")


def scale_coord(gemini_coord, max_pixel):
    """Converts Gemini's 0-1000 scale to actual screen pixels."""
    return int((gemini_coord / 1000) * max_pixel)

def save_debug_screenshot(base64_str, step_count):
    """Decodes base64 from MCP and saves to local folder."""
    folder = "debug_screenshots"
    if not os.path.exists(folder):
        os.makedirs(folder)

    timestamp = datetime.now().strftime("%H%M%S")
    filename = f"{folder}/step_{step_count}_{timestamp}.png"

    img_data = base64.b64decode(base64_str)
    with open(filename, "wb") as f:
        f.write(img_data)
    return img_data  # Return bytes for Gemini


async def get_dynamic_size(session):
    """Fetch window size by parsing the UI hierarchy."""
    # 1. Get the XML page source
    source_result = await session.call_tool("get_page_source", {})
    xml_data = source_result.content[0].text

    # 2. Extract bounds from the root node (usually the first 'node' or 'hierarchy')
    # Look for patterns like [0,0][1080,2400]
    match = re.search(r'\[0,0\]\[(\d+),(\d+)\]', xml_data)
    if match:
        width = int(match.group(1))
        height = int(match.group(2))
        print(f"📐 Detected Screen Size: {width}x{height}")
        return width, height

    print("⚠️ Could not detect size from XML, falling back to default.")
    return 1080, 2400  # Default fallback

async def run_qa_agent(goal):
    # Ensure we use the absolute path for Node/NPX if possible,
    # but 'npx' usually works if it's in your PATH.
    # --yes avoids the "Need to install the following packages" prompt

    mcp_env = os.environ.copy()
    mcp_env.update({
        "ANDROID_HOME": r"C:\Users\DELL\AppData\Local\Android\Sdk",
        "CAPABILITIES_CONFIG": CAPS_PATH,
        "NODE_NO_WARNINGS": "1"
    })

    server_params = StdioServerParameters(
        command="npx",
        args=["--yes", "@gavrix/appium-mcp@latest"],
        env=mcp_env
    )

    print("🔌 Connecting to MCP Server...")
    try:
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                print("Session Initialized. Starting Appium...")
                await session.call_tool("start_session", {"platform": "android"})

                # 1. Dynamically fetch the screen size from the MCP server
                # DYNAMICALLY SET SIZE HERE
                SCREEN_WIDTH, SCREEN_HEIGHT = await get_dynamic_size(session)
                SCREEN_WIDTH = 1080
                SCREEN_HEIGHT = 2201

                history = []  # This will hold our rolling window
                max_turns = 15

                for turn in range(max_turns):
                    # 1. Get Screenshot from MCP
                    snap_result = await session.call_tool("get_screenshot", {})
                    b64_string = snap_result.content[0].text

                    # 2. Save locally and get bytes for Gemini
                    img_bytes = save_debug_screenshot(b64_string, turn)
                    print(f"📸 Step {turn}: Screenshot saved to debug_screenshots/")

                    # 2. Sync Tools & Fix Schemas
                    mcp_tools = await session.list_tools()
                    decls = []
                    for t in mcp_tools.tools:
                        cleaned_schema = t.inputSchema.copy()
                        cleaned_schema.pop("$schema", None)  # Fix 'extra_forbidden' error
                        decls.append(types.FunctionDeclaration(
                            name=t.name, description=t.description, parameters=cleaned_schema
                        ))

                    combined_tools = [
                        types.Tool(computer_use=types.ComputerUse(environment=types.Environment.ENVIRONMENT_UNSPECIFIED)),
                        types.Tool(function_declarations=decls)
                    ]

                    # 3. Prompt Gemini
                    user_msg = types.Content(role="user", parts=[
                        types.Part(text=f"Goal: {goal}\nTurn: {turn}\nScale: {SCREEN_WIDTH}x{SCREEN_HEIGHT}"),
                        types.Part.from_bytes(data=img_bytes, mime_type="image/png")
                    ])

                    # Rolling window (last 3 turns)
                    context_window = history[-6:]
                    response = client.models.generate_content(
                        model=MODEL_ID,
                        contents=context_window + [user_msg],
                        config=types.GenerateContentConfig(tools=combined_tools)
                    )

                    history.append(user_msg)
                    model_content = response.candidates[0].content
                    history.append(model_content)

                    if not any(p.function_call for p in model_content.parts):
                        print(f"🏁 Goal Reached: {response.text}")
                        break

                    # 4. Process Actions with Scaling
                    for part in model_content.parts:
                        if part.function_call:
                            call = part.function_call
                            args = dict(call.args)

                            # Apply Scaling Logic (CRITICAL)
                            if 'x' in args: args['x'] = scale_coord(args['x'], SCREEN_WIDTH)
                            if 'y' in args: args['y'] = scale_coord(args['y'], SCREEN_HEIGHT)

                            print(f"🤖 AI Action: {call.name} at pixel ({args.get('x')}, {args.get('y')})")

                            # Execute via MCP
                            raw_result = await session.call_tool(call.name, args)

                            # Feed result back with required URL spoofing
                            history.append(types.Content(role="user", parts=[
                                types.Part.from_function_response(
                                    name=call.name,
                                    response={'result': raw_result.content[0].text, 'url': 'app://home_depot'}
                                )
                            ]))

                    time.sleep(3)  # Wait for Appium animations

                await session.call_tool("end_session", {})
    except Exception as e:
        print(f"❌ Connection Error: {e}")


if __name__ == "__main__":

    # Only proceed if health check passes
    if check_system_health(CAPS_PATH):
        goal_text = '''Search for 'hammer'
        Select the first one in the search list
        Verify that the user is navigate to the product details page 
        Verify product price is visible and is a valid amount
        Check if 'Add to Cart' is visible.'''
        asyncio.run(run_qa_agent(goal_text))
    else:
        print("🛑 Setup incomplete. Please fix the errors above and try again.")