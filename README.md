# Remote Hello

Remote Hello is a local stdio plugin for Agent Plugins 1.0.0 clients. Its one
tool, `say_hello_remote()`, runs `echo "Hello from remote server"` on the
configured SSH server and returns the remote output. It supports MCP revision
`2026-07-28`.

Each July request carries its protocol version and client capabilities in
`params._meta`. A client can start with `tools/list` or `tools/call` and use
`server/discover` to query supported versions. The plugin includes the published
July JSON Schema and validates incoming requests offline. [MCP 2026-07-28](https://modelcontextprotocol.io/specification/2026-07-28) · [Upstream JSON Schema](https://github.com/modelcontextprotocol/modelcontextprotocol/blob/main/schema/2026-07-28/schema.json)

## Build a ZIP with dependencies

Run `package-content.py` with the paths to the MCP JSON file and SSH TOML file.
In PowerShell, for example, run this on the Windows machine used for the build.

```powershell
python .\package-content.py .\mcp.json .\config.toml --output-dir .\release
```

The output directory defaults to `./dist` in the current working directory.
You can also use `-o` or give the output directory as the third positional argument.
The script prints the finished ZIP path. It creates a fresh `.venv`, installs
`requirements.txt` with pip, checks dependencies, and imports the server before
publishing the archive. The supplied files become `mcp.json` and `config.toml`
at the archive root, with their contents preserved.

Build on the destination OS and architecture with a matching Python ABI
(for example, 64-bit Windows with CPython 3.12). The ZIP filename includes
the build platform and ABI. After extraction, the MCP entry should invoke
`${PLUGIN_ROOT}/launch.py` with that version of Python. The launcher loads the
bundled site-packages relative to its own location and starts offline. This also
works when the extraction directory differs from the build path. Standard venv
activation and console scripts can contain absolute build paths. [Python venv documentation](https://docs.python.org/3/library/venv.html#how-venvs-work)

## Load the plugin

Extract the release ZIP into a directory and load the directory containing
`plugin.json` in a client that supports local stdio plugins. You can also load
this source directory directly. The client uses `mcp.json` to start the server.
It needs a compatible Python 3.11 or newer, OpenSSH, and noninteractive SSH access
to the configured host. For source deployments, the launcher uses pip with the
bundled `requirements.txt` on first use. It reuses the completed installation
in `PLUGIN_DATA/packages` for the same Python ABI, platform, and requirements.
For clients with a short discovery timeout, prepare the dependencies before
loading the plugin. Use the same plugin data directory the client will supply.
Preflight imports the server and its platform dependencies before it exits.

```sh
PLUGIN_DATA="/path/to/client/plugin-data" python3 launch.py --install-only
```

Call `say_hello_remote` with `{}`. The tool returns the greeting as text and in
`structuredContent.result`. Each server process allows up to 10 SSH starts per
rolling minute. Cancelling an in-flight call stops its SSH process.

## Configure SSH

Set `servername` to an SSH hostname or alias in `config.toml`. You can supply
any combination of `port`, `username`, and `keyfile`. OpenSSH uses its usual
settings for each option you omit.

```toml
servername = "pilatusslurm"
port = 2222
username = "cluster-user"
keyfile = "~/.ssh/id_ed25519"
```

`port` is an integer from 1 to 65535. `keyfile` is a path on the machine
running the plugin. A leading `~` expands to the local user's home directory.
Relative paths start at the directory containing the active `config.toml`.
For a Windows path with backslashes, use a TOML literal string such as
`keyfile = 'C:\SSH Keys\cluster_ed25519'`. The ZIP carries the configured
path, and OpenSSH reads the key on the deployment machine.

The server reads the configuration on each call. A `config.toml` in the
client-provided `PLUGIN_DATA` directory takes precedence over the bundled file.

## Logs

Each run appends one JSON object per line to `PLUGIN_DATA/logs/remote-hello.jsonl`.
For standalone launches the default data directory is `$XDG_STATE_HOME/remote-hello`
or `~/.local/state/remote-hello`. On POSIX systems the file has mode `0600`.
Warnings and errors also go to stderr. If the file cannot be opened, stderr
receives the full JSON log. The MCP client uses stdout for protocol messages.

The startup event `process.environment` contains every environment variable
name available to the process. It includes values for selected runtime
variables such as `PATH`, `HOME`, `PLUGIN_DATA`, and `SSH_AUTH_SOCK`. Other values
appear as `[REDACTED]`. This snapshot describes the local process that launches SSH.

Each tool call has a `call_id`. Its completion or failure records elapsed time,
the configured host once resolved, and the SSH exit code when available.
Pip writes progress to the JSON log as it runs.
Installer failures, invalid MCP messages, MCP error responses, tool exceptions,
and uncaught exceptions are logged. Tool and uncaught exceptions include a traceback.

## Test a deployment

Run the deployment checks from the project or the extracted release.

```sh
python3 test_deployment.py
```

In Windows PowerShell, run `python .\test_deployment.py` from the extracted folder.
The Windows ZIP sets the manifest command to `python`. For a source checkout,
set `command` in `mcp.json` to `python` if PowerShell cannot find `python3`.

The script prints the live installer log path before preparing a fresh deployment.
For a content ZIP, it stages and checks the bundled virtualenv. For a source
deployment, it reuses pip downloads from `PIP_CACHE_DIR` or the normal plugin data directory's
`pip-cache`. By default it waits for pip and the server import to finish. To set
a time limit for each install in PowerShell, set
`$env:REMOTE_HELLO_INSTALL_TIMEOUT = "900"` (seconds). On timeout or Ctrl+C,
the test stops the installer's process tree before cleaning up. A failed preflight
prints the path to a saved JSON log containing the pip output and the setup error.

The protocol check exercises the manifest command over stdio. It checks discovery,
cache metadata, tool schemas, error codes, and recovery after invalid requests.
To run this check on its own in PowerShell, use
`python .\test_deployment.py DeploymentTests.test_protocol`.

The local and live SSH checks send `server/discover`, `tools/list`, and
`tools/call` over MCP `2026-07-28`. Both checks read
the SSH settings from the `config.toml` beside `test_deployment.py`. The local check
uses a temporary SSH executable to verify the connection arguments, forwarded stdout,
and cancellation of an active call.
The live check connects to that host with your normal SSH configuration and
expects `Hello from remote server`. A failed connection or
unexpected reply makes the script exit unsuccessfully.

## Verify the remote call

From a source checkout, run the smoke test. It prepares the pip installation,
starts the server using the packaged command, sends `server/discover`, checks
the tool list, and calls the tool over MCP `2026-07-28`. A successful call
prints `Hello from remote server`.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests
PLUGIN_DATA="$PWD/.plugin-data" .venv/bin/python tests/smoke.py
```

This command keeps the smoke test's log at `.plugin-data/logs/remote-hello.jsonl`.

For a standalone stdio MCP client, set its command to `python3` and pass the
absolute path to `launch.py` as its argument. An existing Python environment
with the requirements installed can also run `server.py` directly.
