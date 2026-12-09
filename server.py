import logging
import os
import subprocess
import time
from pathlib import Path
from uuid import uuid4

from plugin_logging import configure_logging

# Capture startup exceptions even when a standalone client launches this file directly.
if __name__ == "__main__":
    configure_logging()

import tomllib
from logged_stdio import LoggedMCPServer


mcp = LoggedMCPServer("remote-hello", version="1.0.0")
logger = logging.getLogger("remote_hello.server")


def configured_servername() -> str:
    path = Path(__file__).resolve().with_name("config.toml")
    if data_dir := os.environ.get("PLUGIN_DATA"):
        override = Path(data_dir) / "config.toml"
        if override.is_file():
            path = override

    with path.open("rb") as config:
        servername = tomllib.load(config).get("servername")
    if not isinstance(servername, str) or not servername.strip():
        raise ValueError(f"Set servername in {path} to an SSH hostname or alias.")
    return servername.strip()


@mcp.tool()
def say_hello_remote() -> str:
    """Run echo on the configured SSH server and return its greeting."""
    fields = {"tool": "say_hello_remote", "call_id": uuid4().hex}
    start = time.monotonic()
    logger.info("tool.started", extra={"fields": fields})
    try:
        servername = configured_servername()
        fields["server"] = servername
        result = subprocess.run(
            [
                "ssh", "-nT", "-o", "BatchMode=yes", "--",
                servername, 'echo "Hello from remote server"',
            ],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
        fields["exit_code"] = result.returncode
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or f"SSH exited with status {result.returncode}.")
        if result.stderr.strip():
            logger.warning("ssh.stderr", extra={"fields": {**fields, "diagnostic": result.stderr.strip()}})
    except Exception as exc:
        fields["duration_ms"] = round((time.monotonic() - start) * 1000)
        logger.exception("tool.failed", extra={"fields": fields})
        if isinstance(exc, subprocess.TimeoutExpired):
            raise RuntimeError(f"SSH to {servername} timed out after {exc.timeout} seconds.") from exc
        raise

    fields["duration_ms"] = round((time.monotonic() - start) * 1000)
    logger.info("tool.completed", extra={"fields": fields})
    return result.stdout.rstrip("\r\n")


def run() -> None:
    logger.info("server.started")
    mcp.run(transport="stdio")
    logger.info("server.stopped")


if __name__ == "__main__":
    run()
