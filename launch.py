"""Start the plugin with bundled dependencies or a pip installation in its data directory."""

import errno
import hashlib
import json
import logging
import os
import site
import subprocess
import sys
import sysconfig
import tempfile
from collections import deque
from pathlib import Path

from plugin_logging import configure_logging, data_directory


ROOT = Path(__file__).resolve().parent
REQUIREMENTS = ROOT / "requirements.txt"
BUNDLE_INFO = "bundled-venv.json"
RUNTIME_FILES = (
    "plugin.json", "mcp.json", "config.toml", "requirements.txt",
    "launch.py", "server.py", "ssh_config.py", "logged_stdio.py", "plugin_logging.py",
    "mcp-2026-07-28.schema.json", "MCP-SCHEMA-LICENSE.txt",
)
logger = logging.getLogger("remote_hello.install")


def runtime_tag() -> str:
    abi = sysconfig.get_config_var("SOABI") or sys.implementation.cache_tag
    return f"{sysconfig.get_platform()}-{abi}"


def run_pip(python: str | Path, operation: str, *options: str, isolated: bool = False) -> None:
    command = [str(python)]
    if isolated:
        command.append("-I")
    command.extend(["-u", "-m", "pip", "--disable-pip-version-check", "--no-input", operation, *options])
    tail = deque(maxlen=12)
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, errors="replace") as pip:
        for line in pip.stdout:
            diagnostic = line.rstrip()
            if not diagnostic:
                continue
            tail.append(diagnostic)
            prefix = diagnostic.lstrip().partition(":")[0].upper()
            level = {"ERROR": logging.ERROR, "WARNING": logging.WARNING}.get(prefix, logging.INFO)
            logger.log(level, "pip.diagnostic", extra={"fields": {"diagnostic": diagnostic}})
        status = pip.wait()
    if status:
        logger.error(f"pip.{operation}_failed", extra={"fields": {
            "exit_code": status, "diagnostic": "\n".join(tail),
        }})
        raise RuntimeError(f"pip {operation} exited with status {status}.")


def activate_packages(directories: list[Path]) -> None:
    # pywin32 exposes win32/lib and initializes its DLL search path through a .pth file.
    paths = [str(directory.resolve()) for directory in directories]
    host_paths = set(sys.path).difference(paths)
    sys.path[:] = paths + [path for path in sys.path if path in host_paths]
    for path in paths:
        site.addsitedir(path)
    # addsitedir appends .pth entries. Keep them ahead of any host packages as well.
    sys.path.sort(key=lambda path: path in host_paths)


def install_dependencies() -> None:
    if sys.version_info < (3, 11):
        raise RuntimeError("Remote Hello requires Python 3.11 or newer.")
    bundle = ROOT / BUNDLE_INFO
    if bundle.is_file():
        info = json.loads(bundle.read_text(encoding="utf-8"))
        if info["runtime"] != runtime_tag():
            raise RuntimeError(f"This ZIP requires {info['runtime']}. This Python is {runtime_tag()}. "
                               "Rebuild with package-content.py using the destination's Python.")
        directories = [ROOT / name for name in info["site_packages"]]
        if not directories or not all(path.is_dir() for path in directories):
            raise FileNotFoundError("The bundled virtualenv is incomplete. Extract the entire ZIP.")
        activate_packages(directories)
        logger.info("venv.loaded", extra={"fields": {"runtime": info["runtime"]}})
        return

    digest = hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()[:16]
    packages = data_directory() / "packages"
    target = packages / f"{runtime_tag()}-{digest}"
    if not target.is_dir():
        packages.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=packages) as workspace:
            staging = Path(workspace) / "site"
            logger.info("pip.install_started", extra={"fields": {"target": str(target)}})
            cache_dir = Path(os.environ.get("PIP_CACHE_DIR") or packages.parent / "pip-cache")
            run_pip(sys.executable, "install", "--cache-dir", str(cache_dir), "--progress-bar", "off",
                    "--target", str(staging), "-r", str(REQUIREMENTS))
            # Publish only a complete install. A concurrent launch may have finished first.
            try:
                staging.rename(target)
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not target.is_dir():
                    raise
            logger.info("pip.install_completed", extra={"fields": {"target": str(target)}})
    activate_packages([target])


if __name__ == "__main__":
    install_only = sys.argv[1:] == ["--install-only"]
    configure_logging("installer" if install_only else "server")
    if sys.argv[1:] and not install_only:
        raise ValueError("The only supported launcher option is --install-only.")
    install_dependencies()
    from server import run  # Verify runtime imports during preflight as well as startup.

    if not install_only:
        run()
