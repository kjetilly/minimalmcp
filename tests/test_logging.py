import asyncio
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
TOKEN = "synthetic-secret-for-redaction-test"


class LoggingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.log = self.data / "logs" / "remote-hello.jsonl"
        self.env = {"PATH": os.defpath, "HOME": temp.name, "PLUGIN_DATA": str(self.data),
                    "REMOTE_HELLO_TOKEN": TOKEN}

    def records(self, text):
        self.assertNotIn(TOKEN, text)
        return [json.loads(line) for line in text.splitlines()]

    def test_failed_pip_install_is_logged_and_retryable(self):
        env = dict(self.env, PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull)
        result = subprocess.run([sys.executable, str(ROOT / "launch.py")], env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        for text in (result.stderr, self.log.read_text()):
            events = {record["event"]: record for record in self.records(text)}
            self.assertNotEqual(events["pip.install_failed"]["exit_code"], 0)
            self.assertTrue(events["process.unhandled_exception"]["traceback"])
        self.assertEqual(list((self.data / "packages").iterdir()), [])

    def test_logging_fallback_captures_startup_import_error(self):
        bad_dir = self.root / "regular-file"
        bad_dir.touch()
        result = subprocess.run([sys.executable, "-S", str(ROOT / "server.py")],
                                env=dict(self.env, PLUGIN_DATA=str(bad_dir)),
                                capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        events = {record["event"]: record for record in self.records(result.stderr)}
        self.assertIn("log.open_failed", events)
        self.assertEqual(events["process.environment"]["environment"]["REMOTE_HELLO_TOKEN"], "[REDACTED]")
        self.assertEqual(events["process.unhandled_exception"]["exception_type"], "ModuleNotFoundError")

    def test_ssh_start_and_timeout_errors_are_logged(self):
        import server

        (self.data / "config.toml").write_text('servername = "test-host"\n')
        for error in (FileNotFoundError("ssh"), TimeoutError()):
            with self.subTest(error=type(error).__name__), (
                patch.dict(os.environ, PLUGIN_DATA=str(self.data))
            ), patch.object(server.anyio, "run_process", side_effect=error):
                with self.assertLogs("remote_hello.server", "ERROR") as logs:
                    with self.assertRaises((FileNotFoundError, RuntimeError)):
                        server.say_hello_remote()
                self.assertEqual(logs.records[0].msg, "tool.failed")
                self.assertIs(logs.records[0].exc_info[1], error)

    @unittest.skipUnless(os.name == "posix", "uses a POSIX SSH test executable")
    def test_protocol_and_tool_failures_are_json_logged(self):
        ssh = self.root / "ssh"
        ssh.write_text('#!/bin/sh\necho "$REMOTE_HELLO_TOKEN" >&2\nexit 37\n')
        ssh.chmod(0o700)
        env = dict(self.env, PATH=str(self.root) + os.pathsep + os.defpath)
        stderr_path = self.root / "stderr.jsonl"
        config = self.data / "config.toml"

        async def exercise():
            with stderr_path.open("wb") as stderr:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, str(ROOT / "server.py"), env=env, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=stderr,
                )

                async def request(request_id, method, **params):
                    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                       "io.modelcontextprotocol/clientCapabilities": {}}
                    frame = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
                    proc.stdin.write((json.dumps(frame) + "\n").encode())
                    await proc.stdin.drain()
                    while line := await asyncio.wait_for(proc.stdout.readline(), 10):
                        response = json.loads(line)
                        if response.get("id") == request_id:
                            return response
                    self.fail("MCP server exited before replying")

                try:
                    proc.stdin.write(b"invalid json\n")
                    self.assertIn("result", await request(1, "server/discover"))
                    self.assertIn("error", await request(2, "unknown/method"))
                    self.assertIn("result", await request(3, "tools/list"))
                    config.write_text("servername = 0\n")
                    reply = await request(4, "tools/call", name="say_hello_remote", arguments={})
                    self.assertTrue(reply["result"]["isError"])
                    config.write_text('servername = "test-host"\n')
                    reply = await request(5, "tools/call", name="say_hello_remote", arguments={})
                    self.assertTrue(reply["result"]["isError"])
                finally:
                    proc.stdin.close()
                    await asyncio.wait_for(proc.wait(), 10)

        asyncio.run(exercise())
        records = self.records(self.log.read_text())
        snapshot = next(row["environment"] for row in records if row["event"] == "process.environment")
        self.assertEqual(snapshot["PATH"], env["PATH"])
        self.assertEqual(snapshot["REMOTE_HELLO_TOKEN"], "[REDACTED]")
        self.assertEqual(self.log.stat().st_mode & 0o777, 0o600)
        for rows in (records, self.records(stderr_path.read_text())):
            errors = [row for row in rows if row["level"] == "ERROR"]
            reasons = {row["event"] for row in errors}
            self.assertTrue({"mcp.invalid_frame", "mcp.request_failed", "mcp.tool_error_response"} <= reasons)
            failures = [row for row in errors if row["event"] == "tool.failed"]
            self.assertEqual([row["exception_type"] for row in failures], ["ValueError", "RuntimeError"])
            self.assertEqual(failures[1]["server"], "test-host")
            self.assertEqual(failures[1]["exit_code"], 37)
            self.assertIn("[REDACTED]", failures[1]["traceback"])
