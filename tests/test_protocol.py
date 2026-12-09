import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jsonschema import Draft202012Validator
from mcp.server.mcpserver.exceptions import ToolError

import server
from test_deployment import GREETING, REVISION, ROOT, StdioAssertions, install_ssh_fixture, request


class ProtocolTests(StdioAssertions, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.plugin = ROOT
        self.command = [sys.executable, str(ROOT / "server.py")]
        self.env = dict(os.environ, PLUGIN_DATA=str(self.data))

    async def test_wire_responses_match_published_schema(self):
        definitions = json.loads((ROOT / f"mcp-{REVISION}.schema.json").read_bytes())["$defs"]
        bin_dir, packages = await install_ssh_fixture(self.data, self.plugin)
        env = dict(self.env, PYTHONPATH=str(packages), PATH=str(bin_dir) + os.pathsep + os.defpath)
        async with self.running_server(env) as process:
            async def validate(frame, request_id, shape):
                reply = await self.exchange(process, frame, request_id)
                Draft202012Validator({"$defs": definitions, "$ref": f"#/$defs/{shape}"}).validate(reply)
                return reply

            call = await validate(request("hello", "tools/call", name="say_hello_remote"), "hello", "CallToolResultResponse")
            await validate(request(1, "server/discover"), 1, "DiscoverResultResponse")
            listing = await validate(request(2, "tools/list"), 2, "ListToolsResultResponse")
            tool, = listing["result"]["tools"]
            output = call["result"]["structuredContent"]
            Draft202012Validator(tool["outputSchema"]).validate(output)
            self.assertEqual(output, {"result": "local fixture | " + GREETING})
            await validate(b"invalid json", None, "JSONRPCErrorResponse")
            await validate(request(3, "tools/call", name="missing"), 3, "JSONRPCErrorResponse")
            future = request(4, "tools/list")
            future["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] = "2099-01-01"
            await validate(future, 4, "UnsupportedProtocolVersionError")

    async def test_legacy_initialize_still_negotiates(self):
        async with self.running_server(self.env) as process:
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "compatibility-test", "version": "1.0"},
            }}
            reply = await self.exchange(process, init, 1)
            self.assertEqual(reply["result"]["protocolVersion"], "2025-11-25")
            process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            reply = await self.exchange(process, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, 2)
            self.assertEqual([tool["name"] for tool in reply["result"]["tools"]], ["say_hello_remote"])

    async def test_ssh_rate_limit_expires(self):
        instance = server.RemoteHelloServer("test", tools=[server.hello_tool])
        with patch.object(server, "time") as clock, patch.object(server.LoggedMCPServer, "call_tool") as dispatch:
            clock.monotonic.return_value = 100
            for _ in range(server.SSH_CALLS_PER_MINUTE):
                await instance.call_tool("say_hello_remote", {})
            with self.assertRaisesRegex(ToolError, "rate limit"):
                await instance.call_tool("say_hello_remote", {})
            clock.monotonic.return_value += 60
            await instance.call_tool("say_hello_remote", {})
            self.assertEqual(dispatch.await_count, server.SSH_CALLS_PER_MINUTE + 1)
