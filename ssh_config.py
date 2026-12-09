"""SSH connection settings shared by the server, packager, and deployment checks."""

import tomllib
from dataclasses import dataclass, replace
from pathlib import Path


@dataclass(frozen=True)
class SSHConfig:
    servername: str
    port: int | None = None
    username: str | None = None
    keyfile: str | None = None

    def options(self) -> list[str]:
        args = []
        if self.port is not None:
            args.extend(["-p", str(self.port)])
        if self.username is not None:
            args.extend(["-l", self.username])
        if self.keyfile is not None:
            args.extend(["-i", self.keyfile])
        return args


def parse_ssh_config(path: Path, content: bytes) -> SSHConfig:
    settings = tomllib.loads(content.decode("utf-8"))

    def text(name: str) -> str:
        value = settings.get(name)
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise ValueError(f"Set {name} in {path} to a nonempty string without NUL characters.")
        return value

    port = settings.get("port")
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise ValueError(f"Set port in {path} to an integer from 1 to 65535.")
    return SSHConfig(
        servername=text("servername").strip(),
        port=port,
        username=text("username").strip() if "username" in settings else None,
        keyfile=text("keyfile") if "keyfile" in settings else None,
    )


def load_ssh_config(path: Path) -> SSHConfig:
    config = parse_ssh_config(path, path.read_bytes())
    if config.keyfile is None:
        return config
    # Expand on the machine running SSH. Packaged TOML retains the supplied path.
    keyfile = path.absolute().parent / Path(config.keyfile).expanduser()
    return replace(config, keyfile=str(keyfile))
