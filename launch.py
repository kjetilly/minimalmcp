"""Start the plugin with pip dependencies installed in its persistent data directory."""

import errno
import hashlib
import logging
import site
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

from plugin_logging import configure_logging, data_directory


REQUIREMENTS = Path(__file__).resolve().with_name("requirements.txt")
logger = logging.getLogger("remote_hello.install")


def install_dependencies() -> None:
    if sys.version_info < (3, 11):
        raise RuntimeError("Remote Hello requires Python 3.11 or newer.")
    digest = hashlib.sha256(REQUIREMENTS.read_bytes()).hexdigest()[:16]
    abi = sysconfig.get_config_var("SOABI") or sys.implementation.cache_tag
    packages = data_directory() / "packages"
    target = packages / f"{sysconfig.get_platform()}-{abi}-{digest}"
    if not target.is_dir():
        packages.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=packages) as workspace:
            staging = Path(workspace) / "site"
            logger.info("pip.install_started", extra={"fields": {"target": str(target)}})
            result = subprocess.run(
                [sys.executable, "-m", "pip", "--disable-pip-version-check", "--no-input",
                 "--cache-dir", str(packages.parent / "pip-cache"),
                 "install", "--quiet", "--target", str(staging), "-r", str(REQUIREMENTS)],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace",
            )
            if result.returncode:
                logger.error("pip.install_failed", extra={"fields": {
                    "exit_code": result.returncode, "diagnostic": result.stdout.strip(),
                }})
                raise RuntimeError(f"pip install exited with status {result.returncode}.")
            if result.stdout.strip():
                level = logging.ERROR if "ERROR:" in result.stdout else logging.WARNING
                logger.log(level, "pip.diagnostic", extra={"fields": {"diagnostic": result.stdout.strip()}})
            # Publish only a complete install. A concurrent launch may have finished first.
            try:
                staging.rename(target)
            except OSError as exc:
                if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY) or not target.is_dir():
                    raise
            logger.info("pip.install_completed", extra={"fields": {"target": str(target)}})
    # pywin32 uses a .pth file to expose win32/lib and initialize its DLL search path.
    site_dir = str(target.resolve())
    sys.path[:] = [site_dir] + [path for path in sys.path if path != site_dir]
    host_paths = set(sys.path[1:])
    site.addsitedir(site_dir)
    # addsitedir appends paths. Give the private install precedence over host packages.
    sys.path.sort(key=lambda path: path in host_paths)


if __name__ == "__main__":
    install_only = sys.argv[1:] == ["--install-only"]
    configure_logging("installer" if install_only else "server")
    if sys.argv[1:] and not install_only:
        raise ValueError("The only supported launcher option is --install-only.")
    install_dependencies()
    from server import run  # Verify runtime imports during preflight as well as startup.

    if not install_only:
        run()
