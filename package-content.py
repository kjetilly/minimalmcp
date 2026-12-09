"""Build an offline Remote Hello plugin ZIP for this Python and platform."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import tomllib
import venv
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from launch import BUNDLE_INFO, ROOT, RUNTIME_FILES, run_pip, runtime_tag
from plugin_logging import configure_logging


def build_package(mcp_json: Path, config_toml: Path, output_dir: Path) -> Path:
    settings = {
        "mcp.json": mcp_json.expanduser().read_bytes(),
        "config.toml": config_toml.expanduser().read_bytes(),
    }
    mcp = json.loads(settings["mcp.json"])
    if not isinstance(mcp, dict) or not isinstance(mcp.get("mcpServers"), dict):
        raise ValueError(f"{mcp_json} must contain an mcpServers object.")
    host = tomllib.loads(settings["config.toml"].decode("utf-8")).get("servername")
    if not isinstance(host, str) or not host.strip():
        raise ValueError(f"{config_toml} must contain a nonempty servername string.")

    output_dir = output_dir.expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((ROOT / "plugin.json").read_bytes())
    archive_name = f"{manifest['name']}-{manifest['version']}-{runtime_tag()}.zip"
    with tempfile.TemporaryDirectory(prefix=".remote-hello-", dir=output_dir) as temp:
        work = Path(temp)
        stage = work / "content"
        stage.mkdir()
        for name in (*RUNTIME_FILES, "test_deployment.py", "package-content.py", "README.md"):
            if name in settings:
                (stage / name).write_bytes(settings[name])
            else:
                shutil.copy2(ROOT / name, stage / name)

        environment = stage / ".venv"
        print(f"Installing dependencies into a fresh virtualenv for {runtime_tag()}", file=sys.stderr, flush=True)
        venv.EnvBuilder(with_pip=True, symlinks=False).create(environment)
        python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        run_pip(python, "install", "--no-user", "--no-compile", "--progress-bar", "off",
                "-r", str(stage / "requirements.txt"), isolated=True)
        run_pip(python, "check", isolated=True)

        layout = sysconfig.get_paths("venv", vars={"base": str(environment), "platbase": str(environment)})
        # Some platforms use lib64 as a symlink. Record the actual directories inside the archive.
        sites = sorted({Path(layout[key]).resolve().relative_to(stage.resolve()).as_posix()
                        for key in ("purelib", "platlib") if Path(layout[key]).is_dir()})
        info = {"runtime": runtime_tag(), "site_packages": sites}
        (stage / BUNDLE_INFO).write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")

        # Import the server using only the bundled packages, with no host site-packages.
        subprocess.run([sys.executable, "-E", "-S", "-B", str(stage / "launch.py"), "--install-only"],
                       cwd=stage, env=dict(os.environ, PLUGIN_DATA=str(work / "check-data"), PIP_NO_INDEX="1"),
                       stdin=subprocess.DEVNULL, check=True)
        staged_zip = work / "content.zip"
        with ZipFile(staged_zip, "w", ZIP_DEFLATED, strict_timestamps=False) as archive:
            for path in sorted(stage.rglob("*")):
                relative = path.relative_to(stage)
                if "__pycache__" not in relative.parts and path.is_file():
                    archive.write(path, relative)
        destination = output_dir / archive_name
        staged_zip.replace(destination)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mcp_json", type=Path, help="MCP configuration to include as mcp.json")
    parser.add_argument("config_toml", type=Path, help="SSH configuration to include as config.toml")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("directory", nargs="?", type=Path, help="Output directory (default: ./dist)")
    output.add_argument("-o", "--output-dir", type=Path, help="Output directory")
    args = parser.parse_args()
    configure_logging("packager")
    print(build_package(args.mcp_json, args.config_toml, args.output_dir or args.directory or Path("dist")))
