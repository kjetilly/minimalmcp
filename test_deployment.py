"""Stage the plugin and verify its stdio RPCs with local SSH and with pilatusslurm."""

import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent
REVISION = "2026-07-28"
GREETING = "Hello from remote server"
RUNTIME_FILES = (
    "plugin.json", "mcp.json", "config.toml", "requirements.txt",
    "launch.py", "server.py", "logged_stdio.py", "plugin_logging.py",
)

# Implement just remote echo and record the actual argv received from the server.
# The prefix lets the test distinguish SSH stdout from a hard-coded tool response.
LOCAL_SSH = '''#!/usr/bin/env python3
import json
import os
import shlex
import sys
from pathlib import Path

with (Path(os.environ["PLUGIN_DATA"]) / "ssh-calls.jsonl").open("a") as calls:
    print(json.dumps(sys.argv[1:]), file=calls)
command = shlex.split(sys.argv[-1])
if command[:1] != ["echo"]:
    sys.exit("The local SSH fixture only supports echo")
print("local fixture | " + " ".join(command[1:]))
'''


class DeploymentTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="remote-hello-deployment-")
        cls.addClassCleanup(temp.cleanup)
        cls.plugin = Path(temp.name) / "installed plugin"
        cls.data = Path(temp.name) / "plugin data"
        cls.plugin.mkdir()
        cls.data.mkdir()
        for name in RUNTIME_FILES:
            shutil.copy2(ROOT / name, cls.plugin / name)

        manifest = json.loads((cls.plugin / "plugin.json").read_text())
        config = json.loads((cls.plugin / "mcp.json").read_text())
        entry = config["mcpServers"][manifest["name"]]
        if entry["type"] != "stdio":
            raise ValueError("The deployment test requires a stdio server.")
        args = [
            arg.replace("${PLUGIN_ROOT}", str(cls.plugin)).replace("${PLUGIN_DATA}", str(cls.data))
            for arg in entry["args"]
        ]
        cls.command = [entry["command"], *args]
        cls.host_env = dict(os.environ, PLUGIN_ROOT=str(cls.plugin), PLUGIN_DATA=str(cls.data))
        subprocess.run(
            [*cls.command, "--install-only"], cwd=cls.plugin, env=cls.host_env,
            stdin=subprocess.DEVNULL, check=True, timeout=240,
        )

    async def rpc(self, process, request_id, method, **params):
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": REVISION,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        async with asyncio.timeout(45):
            process.stdin.write((json.dumps(frame) + "\n").encode())
            await process.stdin.drain()
            while line := await process.stdout.readline():
                reply = json.loads(line)
                self.assertEqual(reply["jsonrpc"], "2.0")
                if "method" in reply and "id" not in reply:
                    continue  # A notification can precede the reply.
                self.assertEqual(reply["id"], request_id, reply)
                self.assertNotIn("error", reply, reply)
                return reply["result"]
        self.fail(f"The deployed server closed stdout before replying to {method}.")

    async def verify_server(self, env, host, expected):
        (self.data / "config.toml").write_text(f'servername = "{host}"\n')
        process = await asyncio.create_subprocess_exec(
            *self.command, cwd=self.plugin, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        )
        try:
            discovery = await self.rpc(process, 1, "server/discover")
            self.assertIn(REVISION, discovery["supportedVersions"])
            self.assertIn("tools", discovery["capabilities"])

            listing = await self.rpc(process, 2, "tools/list")
            tools = listing["tools"]
            self.assertEqual([tool["name"] for tool in tools], ["say_hello_remote"])
            self.assertEqual(tools[0]["inputSchema"].get("properties", {}), {})

            result = await self.rpc(process, 3, "tools/call", name="say_hello_remote", arguments={})
            self.assertFalse(result.get("isError", False), result)
            content = [(part["type"], part.get("text")) for part in result["content"]]
            self.assertEqual(content, [("text", expected)])
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except TimeoutError:
                process.kill()
                await process.wait()
                self.fail("The MCP server did not exit after stdin closed.")
        self.assertEqual(process.returncode, 0)

        log = self.data / "logs" / "remote-hello.jsonl"
        events = (json.loads(line) for line in log.read_text().splitlines())
        completed = [(row["server"], row["exit_code"]) for row in events
                     if row["pid"] == process.pid and row["event"] == "tool.completed"]
        self.assertEqual(completed, [(host, 0)])
        print(f"{host} returned {expected!r} over MCP {REVISION}", flush=True)

    @unittest.skipUnless(os.name == "posix", "the local SSH fixture is a POSIX executable")
    async def test_local_ssh(self):
        host = "deployment-test.invalid"
        home = self.data / "fake home"
        bin_dir = home / "bin"
        bin_dir.mkdir(parents=True)
        ssh = bin_dir / "ssh"
        ssh.write_text(LOCAL_SSH)
        ssh.chmod(0o700)
        env = {
            "HOME": str(home), "PATH": str(bin_dir) + os.pathsep + self.host_env.get("PATH", os.defpath),
            "PLUGIN_ROOT": str(self.plugin), "PLUGIN_DATA": str(self.data),
        }
        await self.verify_server(env, host, "local fixture | " + GREETING)
        calls = (self.data / "ssh-calls.jsonl").read_text().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0])[-2:], [host, 'echo "Hello from remote server"'])

    async def test_real_pilatusslurm(self):
        # A fresh process inherits the host's real PATH, SSH config, and SSH agent.
        self.assertIsNotNone(shutil.which("ssh", path=self.host_env.get("PATH")), "OpenSSH is required")
        await self.verify_server(self.host_env, "pilatusslurm", GREETING)


if __name__ == "__main__":
    unittest.main(verbosity=2)
