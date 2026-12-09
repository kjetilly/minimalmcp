# Remote Hello

Remote Hello is a local stdio plugin for Agent Plugins 1.0.0 clients. Its one
tool, `say_hello_remote()`, runs `echo "Hello from remote server"` on
`pilatusslurm` over SSH and returns the remote output. It supports MCP revision
`2026-07-28`.

## Load the plugin

Extract the release ZIP into a directory and load the directory containing
`plugin.json` in a client that supports local stdio plugins. You can also load
this source directory directly. The client uses `mcp.json` to start the server.
It needs `uv`, OpenSSH, and noninteractive SSH access to the configured host.
On first launch, `uv` installs the Python dependency in the plugin data directory.

Call `say_hello_remote` with `{}`. To change the host, set `servername` in
`config.toml`. An installed plugin also accepts a `config.toml` in its
client-provided `PLUGIN_DATA` directory. That file takes precedence on each call.

## Verify the remote call

From the plugin directory, run the smoke test. It starts the server using the
packaged command, sends `server/discover`, checks the tool list, and calls the
tool over MCP `2026-07-28`. A successful call prints `Hello from remote server`.

```sh
uv run tests/smoke.py
```

To use the server with a standalone stdio MCP client, set its command to `uv`
and pass `run` and the absolute path to `server.py` as separate arguments.
