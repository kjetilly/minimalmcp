"""Stage the plugin and verify its stdio RPCs with a local SSH fixture and the configured server."""

import asyncio
import base64
import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from zipfile import ZipFile

from launch import BUNDLE_INFO, RUNTIME_FILES
from plugin_logging import JsonFormatter, data_directory
from ssh_config import load_ssh_config


ROOT = Path(__file__).resolve().parent
REVISION = "2026-07-28"
VERSION = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPS = "io.modelcontextprotocol/clientCapabilities"
CLIENT_INFO = "io.modelcontextprotocol/clientInfo"
SERVER_INFO = "io.modelcontextprotocol/serverInfo"
GREETING = "Hello from remote server"
PROCESS_GROUP = (
    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    if os.name == "nt" else {"start_new_session": True}
)

# Implement just remote echo and record the actual argv received from the server.
# The prefix lets the test distinguish SSH stdout from a hard-coded tool response.
LOCAL_SSH = '''
import json
import os
import shlex
import sys
import time
from pathlib import Path

def main():
    with (Path(os.environ["PLUGIN_DATA"]) / "ssh-calls.jsonl").open("a") as calls:
        print(json.dumps(sys.argv[1:]), file=calls)
    if marker := os.environ.get("REMOTE_HELLO_FIXTURE_WAIT"):
        waiting = Path(marker)
        waiting.touch()
        deadline = time.monotonic() + 15
        while waiting.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
    command = shlex.split(sys.argv[-1])
    if command[:1] != ["echo"]:
        sys.exit("The local SSH fixture only supports echo")
    print("local fixture | " + " ".join(command[1:]))
'''


def request(request_id, method, **params):
    params.setdefault("_meta", {
        VERSION: REVISION, CLIENT_CAPS: {}, CLIENT_INFO: {"name": "deployment-test", "version": "1.0"},
    })
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}


async def stop_process_tree(process):
    """Stop only this deployment's subprocess and its descendants before cleanup."""
    if process.returncode is None:
        if os.name == "nt":
            taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
            command = [str(taskkill), "/PID", str(process.pid), "/T", "/F"]
            killer = await asyncio.create_subprocess_exec(*command, stdout=subprocess.DEVNULL)
            status = await killer.wait()
            if status and process.returncode is None:
                raise subprocess.CalledProcessError(status, command)
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # The process exited as we cancelled it.
    await process.wait()


async def run_installer(command, *, cwd=None, env=None):
    seconds = os.environ.get("REMOTE_HELLO_INSTALL_TIMEOUT")
    if seconds is not None and (not seconds.isdecimal() or int(seconds) <= 0):
        raise ValueError("REMOTE_HELLO_INSTALL_TIMEOUT must be a positive whole number of seconds.")
    timeout = int(seconds) if seconds is not None else None
    process = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, **PROCESS_GROUP,
    )
    try:
        status = await asyncio.wait_for(process.wait(), timeout)
    except TimeoutError:
        raise subprocess.TimeoutExpired(command, timeout) from None
    finally:
        if process.returncode is None:
            await stop_process_tree(process)
    if status:
        raise subprocess.CalledProcessError(status, command)


def cleanup_deployment(temp):
    # Windows may briefly retain a file handle after taskkill reports success.
    for delay in (0.05, 0.2, 0.5, 1):
        try:
            temp.cleanup()
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)
    temp.cleanup()


def save_install_failure(log: Path, error: BaseException) -> None:
    record = logging.LogRecord("remote_hello.deployment", logging.ERROR, __file__, 0,
                               "deployment.install_failed", (), (type(error), error, error.__traceback__))
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix="remote-hello-install-", suffix=".jsonl", delete=False,
        ) as saved:
            if log.is_file():
                with log.open(encoding="utf-8") as source:
                    shutil.copyfileobj(source, saved)
            print(JsonFormatter("deployment").format(record), file=saved)
        error.add_note(f"Installer JSON log saved to {saved.name}")
    except OSError as save_error:
        error.add_note(f"Could not save the installer log: {save_error}")


async def install_ssh_fixture(home: Path, plugin: Path) -> tuple[Path, Path]:
    """Let pip generate a native console launcher (ssh.exe on Windows) offline."""
    name = "remote_hello_ssh_fixture"
    info = f"{name}-1.0.dist-info"
    wheel = home / f"{name}-1.0-py3-none-any.whl"
    files = {
        f"{name}.py": LOCAL_SSH,
        f"{info}/METADATA": "Metadata-Version: 2.1\nName: remote-hello-ssh-fixture\nVersion: 1.0\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: remote-hello-test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/entry_points.txt": f"[console_scripts]\nssh = {name}:main\n",
    }
    with ZipFile(wheel, "w") as archive:
        records = []
        for path, source in files.items():
            payload = source.encode("utf-8")
            digest = base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode().rstrip("=")
            records.append(f"{path},sha256={digest},{len(payload)}\n")
            archive.writestr(path, payload)
        archive.writestr(f"{info}/RECORD", "".join(records) + f"{info}/RECORD,,\n")

    packages = home / "fixture"
    env = None
    bundle = plugin / BUNDLE_INFO
    if bundle.is_file():
        sites = json.loads(bundle.read_bytes())["site_packages"]
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(str(plugin / site) for site in sites))
    await run_installer(
        [sys.executable, "-m", "pip", "--disable-pip-version-check", "--no-input", "install",
         "--quiet", "--no-index", "--no-cache-dir", "--no-deps", "--target", str(packages), str(wheel)],
        env=env,
    )
    executable, = packages.rglob("ssh.exe" if os.name == "nt" else "ssh")
    if not os.access(executable, os.X_OK):
        raise PermissionError(f"The local SSH fixture is not executable: {executable}")
    return executable.parent, packages


class StdioAssertions:
    async def exchange(self, process, frame, expected_id):
        wire = frame if isinstance(frame, bytes) else json.dumps(frame).encode()
        async with asyncio.timeout(45):
            process.stdin.write(wire + b"\n")
            await process.stdin.drain()
            while line := await process.stdout.readline():
                reply = json.loads(line)
                self.assertEqual(reply["jsonrpc"], "2.0")
                if "method" in reply and "id" not in reply:
                    continue  # A notification can precede the reply.
                if expected_id is None:
                    self.assertNotIn("id", reply, reply)
                else:
                    self.assertEqual(reply["id"], expected_id, reply)
                self.assertNotEqual("result" in reply, "error" in reply, reply)
                return reply
        self.fail(f"The deployed server closed stdout before replying to {expected_id!r}.")

    async def rpc(self, process, request_id, method, **params):
        reply = await self.exchange(process, request(request_id, method, **params), request_id)
        self.assertNotIn("error", reply, reply)
        result = reply["result"]
        self.assertEqual(result["resultType"], "complete")
        info = result["_meta"][SERVER_INFO]
        self.assertEqual({key: info[key] for key in self.server_info}, self.server_info)
        if method in ("server/discover", "tools/list"):
            self.assertIs(type(result["ttlMs"]), int)
            self.assertGreaterEqual(result["ttlMs"], 0)
            self.assertIn(result["cacheScope"], ("public", "private"))
        return result

    async def rpc_error(self, process, frame, expected_id, code):
        reply = await self.exchange(process, frame, expected_id)
        self.assertIn("error", reply, reply)
        self.assertEqual(reply["error"]["code"], code, reply)
        self.assertIsInstance(reply["error"]["message"], str)
        return reply["error"]

    @asynccontextmanager
    async def running_server(self, env):
        process = await asyncio.create_subprocess_exec(
            *self.command, cwd=self.plugin, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            **PROCESS_GROUP,
        )
        try:
            yield process
        finally:
            process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except TimeoutError:
                await stop_process_tree(process)
                self.fail("The MCP server did not exit after stdin closed.")
            self.assertEqual(process.returncode, 0)
            self.assertEqual(await process.stdout.read(), b"", "Unsolicited reply on shutdown")


class DeploymentTests(StdioAssertions, unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory(prefix="remote-hello-deployment-")
        cls.addClassCleanup(cleanup_deployment, temp)
        cls.plugin = Path(temp.name) / "installed plugin"
        cls.data = Path(temp.name) / "plugin data"
        cls.plugin.mkdir()
        cls.data.mkdir()
        for name in RUNTIME_FILES:
            shutil.copy2(ROOT / name, cls.plugin / name)
        bundled = (ROOT / BUNDLE_INFO).is_file()
        if bundled:
            shutil.copy2(ROOT / BUNDLE_INFO, cls.plugin / BUNDLE_INFO)
            shutil.copytree(ROOT / ".venv", cls.plugin / ".venv")

        manifest = json.loads((cls.plugin / "plugin.json").read_bytes())
        cls.server_info = {key: manifest[key] for key in ("name", "version")}
        config = json.loads((cls.plugin / "mcp.json").read_bytes())
        entry = config["mcpServers"][manifest["name"]]
        if entry["type"] != "stdio":
            raise ValueError("The deployment test requires a stdio server.")
        cls.command = [
            arg.replace("${PLUGIN_ROOT}", str(cls.plugin)).replace("${PLUGIN_DATA}", str(cls.data))
            for arg in [entry["command"], *entry["args"]]
        ]
        cls.host_env = dict(os.environ, PLUGIN_ROOT=str(cls.plugin), PLUGIN_DATA=str(cls.data))
        # Share downloaded wheels between runs. The installed packages are always fresh.
        cache = Path(os.environ.get("PIP_CACHE_DIR") or data_directory() / "pip-cache")
        cls.host_env["PIP_CACHE_DIR"] = str(cache.expanduser().resolve())
        log = cls.data / "logs" / "remote-hello.jsonl"
        step = "Checking the bundled virtualenv" if bundled else "Preparing dependencies with pip"
        try:
            cls.ssh = load_ssh_config(ROOT / "config.toml")
            if cls.ssh.keyfile is not None:
                # The temporary deployment and the local fixture's HOME both move.
                # Keep pointing at the identity selected by the original config.
                with (cls.plugin / "config.toml").open("w", encoding="utf-8") as staged:
                    for name, value in asdict(cls.ssh).items():
                        if value is not None:
                            literal = json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
                            print(f"{name} = {literal}", file=staged)
            print(f"{step}. Live JSON log at {log}", file=sys.stderr, flush=True)
            asyncio.run(run_installer([*cls.command, "--install-only"], cwd=cls.plugin, env=cls.host_env))
        except (Exception, KeyboardInterrupt) as exc:
            save_install_failure(log, exc)
            if isinstance(exc, KeyboardInterrupt):
                cleanup_deployment(temp)  # unittest skips class cleanup on Ctrl+C.
            raise

    async def test_protocol(self):
        async with self.running_server(self.host_env) as process:
            await self.rpc_error(process, b"invalid json", None, -32700)
            await self.rpc_error(process, {"jsonrpc": "1.0", "id": "bad", "method": "tools/list"}, "bad", -32600)
            await self.rpc_error(process, request(True, "tools/list"), None, -32600)
            await self.rpc_error(process, request(1, "server/discover", _meta={CLIENT_CAPS: {}}), 1, -32602)
            future = "2099-01-01"
            error = await self.rpc_error(
                process, request(2, "tools/list", _meta={VERSION: future, CLIENT_CAPS: {}}), 2, -32022,
            )
            self.assertEqual(error["data"]["requested"], future)
            self.assertIn(REVISION, error["data"]["supported"])

            # A client can begin with tools/list and omit optional clientInfo.
            await self.rpc(process, "first", "tools/list", _meta={VERSION: REVISION, CLIENT_CAPS: {}})
            await self.rpc_error(process, request(3, "tools/list", _meta={VERSION: REVISION}), 3, -32602)
            await self.rpc_error(process, request(4, "ping"), 4, -32601)
            await self.rpc_error(process, request(5, "tools/call", name="unknown"), 5, -32602)
            await self.rpc_error(process, request(6, "tools/call", name="say_hello_remote", arguments=None), 6, -32602)
            invalid = await self.rpc(process, 7, "tools/call", name="say_hello_remote", arguments={"host": "ignored"})
            self.assertIs(invalid["isError"], True)
            self.assertIn("no arguments", invalid["content"][0]["text"])
            log = self.data / "logs" / "remote-hello.jsonl"
            with log.open(encoding="utf-8") as stream:
                self.assertFalse(any(row["pid"] == process.pid and row["event"] == "tool.started"
                                     for row in map(json.loads, stream)), "Invalid request started SSH")
            await self.rpc(process, "recovered", "server/discover")

    async def verify_server(self, env, expected):
        async with self.running_server(env) as process:
            discovery = await self.rpc(process, 1, "server/discover")
            self.assertIn(REVISION, discovery["supportedVersions"])
            self.assertIn("tools", discovery["capabilities"])

            listing = await self.rpc(process, 2, "tools/list")
            tools = listing["tools"]
            self.assertEqual([tool["name"] for tool in tools], ["say_hello_remote"])
            self.assertEqual(tools[0]["inputSchema"]["type"], "object")
            self.assertEqual(tools[0]["inputSchema"].get("properties", {}), {})
            self.assertIs(tools[0]["inputSchema"]["additionalProperties"], False)
            self.assertEqual(tools[0]["outputSchema"]["properties"]["result"]["type"], "string")

            result = await self.rpc(process, 3, "tools/call", name="say_hello_remote", arguments={})
            self.assertFalse(result.get("isError", False), result)
            content = [(part["type"], part.get("text")) for part in result["content"]]
            self.assertEqual(content, [("text", expected)])
            self.assertEqual(result["structuredContent"], {"result": expected})

        log = self.data / "logs" / "remote-hello.jsonl"
        with log.open(encoding="utf-8") as stream:
            events = [row for row in map(json.loads, stream) if row["pid"] == process.pid]
        if (self.plugin / BUNDLE_INFO).is_file():
            self.assertTrue(any(row["event"] == "venv.loaded" for row in events))
            self.assertFalse((self.data / "packages").exists(), "Packaged launch installed dependencies")
        completed = [(row["server"], row["exit_code"]) for row in events if row["event"] == "tool.completed"]
        self.assertEqual(completed, [(self.ssh.servername, 0)])
        print(f"{self.ssh.servername} returned {expected!r} over MCP {REVISION}", flush=True)

    async def test_local_ssh(self):
        home = self.data / "fake home"
        home.mkdir()
        bin_dir, packages = await install_ssh_fixture(home, self.plugin)
        env = dict(self.host_env, HOME=str(home), USERPROFILE=str(home), PYTHONPATH=str(packages),
                   PATH=str(bin_dir) + os.pathsep + self.host_env.get("PATH", os.defpath))
        env.pop("SSH_AUTH_SOCK", None)
        await self.verify_server(env, "local fixture | " + GREETING)
        calls = (self.data / "ssh-calls.jsonl").read_text().splitlines()
        self.assertEqual(len(calls), 1)
        self.assertEqual(json.loads(calls[0]), [
            "-nT", "-o", "BatchMode=yes", *self.ssh.options(), "--",
            self.ssh.servername, 'echo "Hello from remote server"',
        ])
        await self.verify_cancellation(env)

    async def verify_cancellation(self, env):
        waiting = self.data / "ssh-waiting"
        log = self.data / "logs" / "remote-hello.jsonl"
        async with self.running_server(dict(env, REMOTE_HELLO_FIXTURE_WAIT=str(waiting))) as process:
            try:
                call = request("cancel-me", "tools/call", name="say_hello_remote")
                process.stdin.write(json.dumps(call).encode() + b"\n")
                await process.stdin.drain()
                async with asyncio.timeout(10):
                    while not waiting.exists():
                        await asyncio.sleep(0.05)
                cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled",
                          "params": {"requestId": "cancel-me"}}
                process.stdin.write(json.dumps(cancel).encode() + b"\n")
                await process.stdin.drain()
                await self.rpc(process, "after-cancel", "tools/list")
                async with asyncio.timeout(5):
                    while True:
                        with log.open(encoding="utf-8") as stream:
                            if any(row["pid"] == process.pid and row["event"] == "tool.cancelled"
                                   for row in map(json.loads, stream)):
                                break
                        await asyncio.sleep(0.05)
            finally:
                waiting.unlink(missing_ok=True)

    async def test_real_ssh(self):
        # A fresh process inherits the host's real PATH, SSH config, and SSH agent.
        self.assertIsNotNone(shutil.which("ssh", path=self.host_env.get("PATH")), "OpenSSH is required")
        await self.verify_server(self.host_env, GREETING)


if __name__ == "__main__":
    unittest.main(verbosity=2)
