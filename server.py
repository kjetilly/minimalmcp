import logging
import os
import subprocess
import time
from collections import deque
from pathlib import Path
from uuid import uuid4

from plugin_logging import configure_logging

# Capture startup exceptions even when a standalone client launches this file directly.
if __name__ == "__main__":
    configure_logging()

import anyio
from mcp import types
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools import Tool
from mcp.shared.exceptions import MCPError

from logged_stdio import LoggedMCPServer
from ssh_config import SSHConfig, load_ssh_config


logger = logging.getLogger("remote_hello.server")
SSH_TIMEOUT = 30
SSH_CALLS_PER_MINUTE = 10


def configured_ssh() -> SSHConfig:
    path = Path(__file__).resolve().with_name("config.toml")
    if data_dir := os.environ.get("PLUGIN_DATA"):
        override = Path(data_dir) / "config.toml"
        if override.is_file():
            path = override

    return load_ssh_config(path)


def say_hello_remote() -> str:
    """Run echo on the configured SSH server and return its greeting."""
    return anyio.run(_ssh_greeting)


async def _ssh_greeting() -> str:
    fields = {"tool": "say_hello_remote", "call_id": uuid4().hex}
    start = time.monotonic()
    logger.info("tool.started", extra={"fields": fields})
    try:
        config = configured_ssh()
        fields["server"] = config.servername
        with anyio.fail_after(SSH_TIMEOUT):
            result = await anyio.run_process(
                ["ssh", "-nT", "-o", "BatchMode=yes", *config.options(), "--",
                 config.servername, 'echo "Hello from remote server"'],
                stdin=subprocess.DEVNULL, check=False,
            )
        fields["exit_code"] = result.returncode
        diagnostic = result.stderr.decode("utf-8", errors="replace").strip()
        if result.returncode:
            raise RuntimeError(diagnostic or f"SSH exited with status {result.returncode}.")
        if diagnostic:
            logger.warning("ssh.stderr", extra={"fields": {**fields, "diagnostic": diagnostic}})
    except anyio.get_cancelled_exc_class():
        fields["duration_ms"] = round((time.monotonic() - start) * 1000)
        logger.info("tool.cancelled", extra={"fields": fields})
        raise
    except Exception as exc:
        fields["duration_ms"] = round((time.monotonic() - start) * 1000)
        logger.exception("tool.failed", extra={"fields": fields})
        if isinstance(exc, TimeoutError):
            raise RuntimeError(f"SSH timed out after {SSH_TIMEOUT} seconds.") from exc
        raise

    fields["duration_ms"] = round((time.monotonic() - start) * 1000)
    logger.info("tool.completed", extra={"fields": fields})
    text = result.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n").rstrip("\r\n")
    return "".join(ch for ch in text if ch.isprintable() or ch in "\n\t")


class RemoteHelloServer(LoggedMCPServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._ssh_starts = deque(maxlen=SSH_CALLS_PER_MINUTE)

    async def call_tool(self, name, arguments, context=None):
        if name != hello_tool.name:
            raise MCPError(types.INVALID_PARAMS, "Unknown tool")
        if arguments:
            raise ToolError("say_hello_remote takes no arguments.")
        now = time.monotonic()
        if len(self._ssh_starts) == self._ssh_starts.maxlen and now - self._ssh_starts[0] < 60:
            raise ToolError("SSH call rate limit reached. Retry in one minute.")
        self._ssh_starts.append(now)
        return await super().call_tool(name, arguments, context)


hello_tool = Tool.from_function(_ssh_greeting, name=say_hello_remote.__name__, description=say_hello_remote.__doc__)
hello_tool.parameters["additionalProperties"] = False
mcp = RemoteHelloServer("remote-hello", version="1.0.0", tools=[hello_tool])


def run() -> None:
    logger.info("server.started")
    mcp.run(transport="stdio")
    logger.info("server.stopped")


if __name__ == "__main__":
    run()
