"""Local JSON-lines logging shared by the installer, server, and MCP SDK."""

import json
import logging
import os
import re
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path


REDACTED = "[REDACTED]"
# List every environment variable, but only expose values useful for diagnostics.
VISIBLE_ENV = frozenset({
    "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "PLUGIN_DATA",
    "PLUGIN_ROOT", "PWD", "PYTHONPATH", "SHELL", "SSH_AUTH_SOCK", "TEMP",
    "TERM", "TMP", "TMPDIR", "TZ", "USER", "VIRTUAL_ENV", "XDG_STATE_HOME",
})
CREDENTIAL_NAME = re.compile(r"password|passwd|secret|token|credential|cookie|auth|key", re.I)
URL_USERINFO = re.compile(r"(\b[a-z][\w+.-]*://)[^/\s@]+@", re.I)
AUTH_HEADER = re.compile(r"(\b(?:Bearer|Basic)\s+)\S+", re.I)
CREDENTIAL_PARAM = re.compile(r"([?&](?:access_token|token|password|api[_-]?key|sig|signature)=)[^&#\s]+", re.I)


def data_directory() -> Path:
    if location := os.environ.get("PLUGIN_DATA"):
        return Path(location)
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(state) / "remote-hello"


class JsonFormatter(logging.Formatter):
    def __init__(self, component: str):
        super().__init__()
        self.component = component
        self.secrets = sorted({
            value for key, value in os.environ.items()
            if value and key not in VISIBLE_ENV and CREDENTIAL_NAME.search(key)
        }, key=len, reverse=True)

    def redact(self, text: str) -> str:
        for secret in self.secrets:
            text = text.replace(secret, REDACTED)
        text = URL_USERINFO.sub(r"\g<1>[REDACTED]@", text)
        text = CREDENTIAL_PARAM.sub(r"\g<1>[REDACTED]", text)
        return AUTH_HEADER.sub(r"\g<1>[REDACTED]", text)

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "component": self.component,
            "logger": record.name,
            "pid": record.process,
            "event": self.redact(record.getMessage()),
        }
        for key, value in getattr(record, "fields", {}).items():
            entry[key] = self.redact(value) if isinstance(value, str) else value
        if record.exc_info and record.exc_info[0]:
            entry["exception_type"] = record.exc_info[0].__name__
            entry["traceback"] = self.redact(self.formatException(record.exc_info))
        return json.dumps(entry, ensure_ascii=True, allow_nan=False)


class FileLogHandler(logging.StreamHandler):
    def handleError(self, record):
        # A full disk or lost mount can fail after startup. Preserve both events.
        failure = logging.LogRecord("remote_hello", logging.ERROR, __file__, 0,
                                    "log.write_failed", (), sys.exc_info())
        sys.stderr.write(self.format(failure) + "\n" + self.format(record) + "\n")
        sys.stderr.flush()


def configure_logging(component: str = "server") -> None:
    if any(isinstance(handler.formatter, JsonFormatter) for handler in logging.getLogger().handlers):
        return
    formatter = JsonFormatter(component)
    stderr = logging.StreamHandler(sys.stderr)
    stderr.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[stderr], force=True)
    logger = logging.getLogger("remote_hello")

    def uncaught(exc_type, exc, tb):
        logger.critical("process.unhandled_exception", exc_info=(exc_type, exc, tb))

    sys.excepthook = uncaught
    threading.excepthook = lambda args: uncaught(args.exc_type, args.exc_value, args.exc_traceback)
    sys.unraisablehook = lambda args: uncaught(args.exc_type, args.exc_value, args.exc_traceback)
    logging.captureWarnings(True)
    try:
        directory = data_directory() / "logs"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(directory / "remote-hello.jsonl", flags, 0o600)
        log_stream = os.fdopen(fd, "a", encoding="utf-8")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        handler = FileLogHandler(log_stream)
        handler.setFormatter(formatter)
        logging.getLogger().addHandler(handler)
        stderr.setLevel(logging.WARNING)
    except (OSError, ValueError):
        logger.exception("log.open_failed")

    environment = {
        key: formatter.redact(value) if key in VISIBLE_ENV else REDACTED
        for key, value in sorted(os.environ.items())
    }
    logger.info("process.environment", extra={"fields": {
        "environment": environment, "python": sys.executable, "python_version": sys.version,
    }})
