import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import test_deployment as deployment


class DeploymentConfigTests(unittest.TestCase):
    def test_options_can_be_set_independently_in_the_active_config(self):
        import server

        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            data = home / "plugin data"
            data.mkdir()
            with patch.dict(os.environ, PLUGIN_DATA=str(data), HOME=str(home), USERPROFILE=str(home)):
                for setting, expected in (
                    ("", []),
                    ("port = 1", ["-p", "1"]),
                    ("port = 65535", ["-p", "65535"]),
                    ("username = 'cluster-user'", ["-l", "cluster-user"]),
                    ("keyfile = 'keys/my key'", ["-i", str(data / "keys" / "my key")]),
                    ("keyfile = '~/.ssh/my key'", ["-i", str(home / ".ssh" / "my key")]),
                ):
                    with self.subTest(setting=setting):
                        (data / "config.toml").write_text(f'servername = "alias"\n{setting}\n')
                        self.assertEqual(server.configured_ssh().options(), expected)

    def test_invalid_options_are_logged_before_ssh_is_started(self):
        import server

        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict(os.environ, PLUGIN_DATA=temp),
            patch.object(server.anyio, "run_process") as ssh,
        ):
            for setting in ("port = 0", "port = 65536", "port = true", "port = '22'",
                            "username = '  '", "username = 42", "keyfile = ''", "keyfile = []"):
                with self.subTest(setting=setting):
                    (Path(temp) / "config.toml").write_text(f'servername = "alias"\n{setting}\n')
                    with self.assertLogs("remote_hello.server", "ERROR") as logs:
                        with self.assertRaisesRegex(ValueError, setting.split()[0]):
                            server.say_hello_remote()
                    self.assertEqual(logs.records[0].msg, "tool.failed")
            ssh.assert_not_awaited()

    def test_both_checks_use_the_supplied_ssh_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            for name in (*deployment.RUNTIME_FILES, "test_deployment.py"):
                shutil.copy2(deployment.ROOT / name, root / name)
            keyfile = root / "SSH keys" / "cluster identity"
            (root / "config.toml").write_bytes(
                b"servername = ' alternate-host.invalid '\r\nport = 2207\r\n"
                b"username = 'deployment-user'\r\nkeyfile = 'SSH keys/cluster identity'\r\n"
            )
            # Run the deployed server with the SDK already installed in the test interpreter.
            (root / "requirements.txt").write_text("")
            manifest = root / "mcp.json"
            config = json.loads(manifest.read_bytes())
            config["mcpServers"]["remote-hello"]["command"] = sys.executable
            manifest.write_text(json.dumps(config), encoding="utf-8")

            # Check the live branch's exact argv independently of the plugin parser.
            expected = ["-nT", "-o", "BatchMode=yes", "-p", "2207", "-l", "deployment-user",
                        "-i", str(keyfile), "--", "alternate-host.invalid", 'echo "Hello from remote server"']
            ssh = (f"import sys\nEXPECTED = {expected!r}\ndef main():\n"
                   "    if sys.argv[1:] != EXPECTED:\n"
                   "        sys.exit(f'Unexpected SSH arguments {sys.argv[1:]}')\n"
                   "    print('Hello from remote server')\n")
            with patch.object(deployment, "LOCAL_SSH", ssh):
                bin_dir, packages = asyncio.run(deployment.install_ssh_fixture(root, root))
            env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ.get("PATH", os.defpath),
                       PYTHONPATH=str(packages), PLUGIN_DATA=str(root / "data"), PIP_NO_INDEX="1")
            result = subprocess.run([sys.executable, str(root / "test_deployment.py")], cwd=root, env=env,
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("alternate-host.invalid returned "), 2)
