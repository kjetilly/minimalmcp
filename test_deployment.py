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
import tomllib
import unittest
from pathlib import Path
from zipfile import ZipFile

from launch import BUNDLE_INFO, RUNTIME_FILES
from plugin_logging import JsonFormatter, data_directory


ROOT = Path(__file__).resolve().parent
REVISION = "2026-07-28"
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
from pathlib import Path

def main():
    with (Path(os.environ["PLUGIN_DATA"]) / "ssh-calls.jsonl").open("a") as calls:
        print(json.dumps(sys.argv[1:]), file=calls)
    command = shlex.split(sys.argv[-1])
    if command[:1] != ["echo"]:
        sys.exit("The local SSH fixture only supports echo")
    print("local fixture | " + " ".join(command[1:]))
'''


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


class DeploymentTests(unittest.IsolatedAsyncioTestCase):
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
            with (cls.plugin / "config.toml").open("rb") as config_file:
                host = tomllib.load(config_file).get("servername")
            if not isinstance(host, str) or not host.strip():
                raise ValueError(f"Set servername in {ROOT / 'config.toml'} to an SSH hostname or alias.")
            cls.servername = host.strip()
            print(f"{step}. Live JSON log at {log}", file=sys.stderr, flush=True)
            asyncio.run(run_installer([*cls.command, "--install-only"], cwd=cls.plugin, env=cls.host_env))
        except (Exception, KeyboardInterrupt) as exc:
            save_install_failure(log, exc)
            if isinstance(exc, KeyboardInterrupt):
                cleanup_deployment(temp)  # unittest skips class cleanup on Ctrl+C.
            raise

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

    async def verify_server(self, env, expected):
        process = await asyncio.create_subprocess_exec(
            *self.command, cwd=self.plugin, env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            **PROCESS_GROUP,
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
                await stop_process_tree(process)
                self.fail("The MCP server did not exit after stdin closed.")
        self.assertEqual(process.returncode, 0)

        log = self.data / "logs" / "remote-hello.jsonl"
        with log.open(encoding="utf-8") as stream:
            events = [row for row in map(json.loads, stream) if row["pid"] == process.pid]
        if (self.plugin / BUNDLE_INFO).is_file():
            self.assertTrue(any(row["event"] == "venv.loaded" for row in events))
            self.assertFalse((self.data / "packages").exists(), "Packaged launch installed dependencies")
        completed = [(row["server"], row["exit_code"]) for row in events if row["event"] == "tool.completed"]
        self.assertEqual(completed, [(self.servername, 0)])
        print(f"{self.servername} returned {expected!r} over MCP {REVISION}", flush=True)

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
        self.assertEqual(json.loads(calls[0])[-2:], [self.servername, 'echo "Hello from remote server"'])

    async def test_real_ssh(self):
        # A fresh process inherits the host's real PATH, SSH config, and SSH agent.
        self.assertIsNotNone(shutil.which("ssh", path=self.host_env.get("PATH")), "OpenSSH is required")
        await self.verify_server(self.host_env, GREETING)


if __name__ == "__main__":
    unittest.main(verbosity=2)
