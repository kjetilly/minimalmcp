# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==2.3.0"]
# ///
"""Exercise the installed plugin over MCP 2026-07-28 and a real SSH connection."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import Client, StdioServerParameters


ROOT = Path(__file__).resolve().parents[1]
REVISION = "2026-07-28"


async def check_plugin(data_dir: str) -> None:
    config = json.loads((ROOT / "mcp.json").read_text(encoding="utf-8"))
    entry = config["mcpServers"]["remote-hello"]
    env = {key: value.replace("${PLUGIN_DATA}", data_dir) for key, value in entry["env"].items()}
    env.update(PLUGIN_ROOT=str(ROOT), PLUGIN_DATA=data_dir)
    if agent := os.environ.get("SSH_AUTH_SOCK"):
        env["SSH_AUTH_SOCK"] = agent
    server = StdioServerParameters(command=entry["command"], args=entry["args"], cwd=ROOT, env=env)

    async with Client(server, mode=REVISION, read_timeout_seconds=90) as client:
        discovery = await client.session.send_discover(REVISION)
        assert REVISION in discovery["supportedVersions"], discovery
        print(f"server/discover advertises {REVISION}", flush=True)

        tools = (await client.list_tools()).tools
        assert [tool.name for tool in tools] == ["say_hello_remote"], tools
        assert not tools[0].input_schema.get("properties"), tools[0].input_schema
        print("tools/list exposes only say_hello_remote()", flush=True)

        reply = await client.call_tool("say_hello_remote", {})
        texts = [part.text for part in reply.content if part.type == "text"]
        assert not reply.is_error and texts == ["Hello from remote server"], texts
        print(texts[0])


if __name__ == "__main__":
    with TemporaryDirectory(prefix="remote-hello-") as temp:
        asyncio.run(check_plugin(os.environ.get("PLUGIN_DATA") or temp))
