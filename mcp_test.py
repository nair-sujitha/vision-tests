import asyncio
import os

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

#APP = r"C:\Users\DELL\AppData\Roaming\npm\appium-mcp.cmd"

async def main():
    env = os.environ.copy()
    # include anything your server needs:
    env["CAPABILITIES_CONFIG"] = os.path.abspath("capabilities.json")

    server_params = StdioServerParameters(
        command="npx",
        args=["-y", "appium-mcp@latest"]
    )

    async with stdio_client(server_params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print("✅ MCP initialized. Tools:")
            for t in tools.tools:
                print("-", t.name)
                print(" schema:", t.inputSchema)

if __name__ == "__main__":
    asyncio.run(main())
