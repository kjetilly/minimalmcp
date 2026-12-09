import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]


class LauncherTests(unittest.TestCase):
    def test_cleanup_retries_windows_sharing_errors_and_reports_a_persistent_lock(self):
        from test_deployment import cleanup_deployment

        locked = PermissionError("Directory still in use")
        locked.winerror = 32
        temp = Mock()
        with patch("test_deployment.time.sleep"):
            temp.cleanup.side_effect = [locked, None]
            cleanup_deployment(temp)
            self.assertEqual(temp.cleanup.call_count, 2)
            temp.cleanup.side_effect = locked
            with self.assertRaises(PermissionError):
                cleanup_deployment(temp)

    def test_deployment_timeout_stops_nested_pip_and_keeps_its_log(self):
        from test_deployment import RUNTIME_FILES

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source"
            source.mkdir()
            for name in (*RUNTIME_FILES, "test_deployment.py"):
                shutil.copy2(ROOT / name, source / name)
            manifest = source / "mcp.json"
            config = json.loads(manifest.read_text())
            config["mcpServers"]["remote-hello"]["command"] = sys.executable
            manifest.write_text(json.dumps(config))

            # This pip stand-in starts a child that holds a cross-platform file lock.
            database = root / "in-use.db"
            child = (
                "import os, sqlite3, time\n"
                "connection = sqlite3.connect(os.environ['LOCK_DATABASE'])\n"
                "connection.execute('BEGIN EXCLUSIVE')\n"
                "print('installer child holds the lock', flush=True)\n"
                "time.sleep(30)\n"
            )
            (root / "pip.py").write_text(
                "import subprocess, sys\n"
                f"subprocess.run([sys.executable, '-c', {child!r}], check=True)\n"
            )
            env = dict(os.environ, TMPDIR=temp, TEMP=temp, TMP=temp, PYTHONPATH=temp,
                       LOCK_DATABASE=str(database), REMOTE_HELLO_INSTALL_TIMEOUT="5")
            result = subprocess.run([sys.executable, str(source / "test_deployment.py")],
                                    cwd=source, env=env, capture_output=True, text=True, timeout=45)
            self.assertNotEqual(result.returncode, 0, result.stderr)
            self.assertIn("TimeoutExpired", result.stderr)
            self.assertIn("FAILED (errors=1)", result.stderr)
            self.assertEqual(list(root.glob("remote-hello-deployment-*")), [])
            saved, = root.glob("remote-hello-install-*.jsonl")
            self.assertIn(str(saved), result.stderr)
            rows = [json.loads(line) for line in saved.read_text().splitlines()]
            self.assertIn("installer child holds the lock", [row.get("diagnostic") for row in rows])
            self.assertEqual(rows[-1]["event"], "deployment.install_failed")
            self.assertEqual(rows[-1]["exception_type"], "TimeoutExpired")
            connection = sqlite3.connect(database, timeout=1)
            try:
                connection.execute("BEGIN EXCLUSIVE")
            finally:
                connection.close()

    def test_cached_target_processes_pth_before_preflight_and_serving(self):
        with tempfile.TemporaryDirectory() as temp:
            plugin = Path(temp) / "installed plugin"
            data = Path(temp) / "plugin data"
            plugin.mkdir()
            for name in ("launch.py", "plugin_logging.py"):
                shutil.copy2(ROOT / name, plugin / name)
            (plugin / "requirements.txt").write_text("")
            server = plugin / "server.py"
            server.write_text("def run(): pass\n")
            env = dict(os.environ, PLUGIN_DATA=str(data), PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull)
            command = [sys.executable, str(plugin / "launch.py")]

            def launch(*options):
                return subprocess.run([*command, *options], env=env, capture_output=True,
                                      text=True, timeout=30)

            prepared = launch("--install-only")
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            target, = (data / "packages").iterdir()
            nested = target / "win32" / "lib"
            nested.mkdir(parents=True)
            (target / "probe.pth").write_text("win32/lib\nimport deployment_probe_bootstrap\n")
            (target / "deployment_probe_status.py").write_text('status = "yes"\n')
            (nested / "deployment_probe_bootstrap.py").write_text(
                'import os\nfrom deployment_probe_status import status\n'
                'os.environ["DEPLOYMENT_PROBE_READY"] = status\n'
            )
            (nested / "deployment_probe_types.py").write_text('origin = "plugin"\n')
            # A host copy must not take precedence over the pip target's .pth paths.
            host = Path(temp) / "host packages"
            host.mkdir()
            (host / "deployment_probe_status.py").write_text('status = "host"\n')
            (host / "deployment_probe_types.py").write_text('origin = "host"\n')
            env["PYTHONPATH"] = str(host)
            server.write_text(
                'import os\nfrom pathlib import Path\nfrom deployment_probe_types import origin\n'
                'ready = origin + ":" + os.environ["DEPLOYMENT_PROBE_READY"]\n'
                '(Path(os.environ["PLUGIN_DATA"]) / "ready").write_text(ready)\n'
                'def run(): print(ready)\n'
            )

            preflight = launch("--install-only")
            self.assertEqual(preflight.returncode, 0, preflight.stderr)
            self.assertEqual(preflight.stdout, "")
            self.assertTrue((data / "ready").is_file(), "Preflight did not import the server")
            self.assertEqual((data / "ready").read_text(), "plugin:yes")
            serving = launch()
            self.assertEqual(serving.returncode, 0, serving.stderr)
            self.assertEqual(serving.stdout.strip(), "plugin:yes")

            server.write_text("import missing_deployment_probe_module\n")
            broken = launch("--install-only")
            self.assertNotEqual(broken.returncode, 0)
            self.assertIn("ModuleNotFoundError", broken.stderr)
