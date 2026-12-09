# /// script
# requires-python = ">=3.11"
# dependencies = ["mcp==2.3.0"]
# ///
import os
import subprocess
import tomllib
from pathlib import Path

from mcp.server import MCPServer


mcp = MCPServer("remote-hello", version="1.0.0")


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
    servername = configured_servername()
    try:
        result = subprocess.run(
            [
                "ssh", "-nT", "-o", "BatchMode=yes", "--",
                servername, 'echo "Hello from remote server"',
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"SSH to {servername} timed out after {exc.timeout} seconds.") from exc

    if result.returncode:
        raise RuntimeError(result.stderr.strip() or f"SSH exited with status {result.returncode}.")
    return result.stdout.rstrip("\r\n")


if __name__ == "__main__":
    mcp.run(transport="stdio")
