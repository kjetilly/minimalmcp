import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from launch import BUNDLE_INFO, ROOT, RUNTIME_FILES


class PackagingTests(unittest.TestCase):
    def test_selected_files_and_bundled_import_survive_relocation(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "builder"
            source.mkdir()
            for name in (*RUNTIME_FILES, "README.md", "package-content.py", "test_deployment.py"):
                shutil.copy2(ROOT / name, source / name)
            # Use pip, which venv seeds offline, as a probe for the extracted site-packages.
            (source / "requirements.txt").write_text("")
            (source / "server.py").write_text(
                "from pathlib import Path\nimport pip\n"
                "def run(): print(Path(pip.__file__).resolve())\n"
            )
            mcp = root / "custom manifest.json"
            mcp.write_bytes((ROOT / "mcp.json").read_bytes() + b"\n")
            config = root / "other host.toml"
            config.write_bytes(b'# selected configuration\r\nservername = "test-host"\r\n'
                               b'port = 2222\r\nusername = "tester"\r\nkeyfile = "my key"\r\n')
            (root / "my key").write_text("test fixture")
            env = dict(os.environ, PLUGIN_DATA=str(root / "logs"), PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull)
            built = subprocess.run([sys.executable, str(source / "package-content.py"), mcp.name, config.name],
                                   cwd=root, env=env, capture_output=True, text=True)
            self.assertEqual(built.returncode, 0, built.stderr)
            archive = Path(built.stdout.strip())
            self.assertEqual(archive.parent, (root / "dist").resolve())
            moved = root / "different install location"
            with ZipFile(archive) as bundle:
                self.assertEqual(bundle.read("mcp.json"), mcp.read_bytes())
                self.assertEqual(bundle.read("config.toml"), config.read_bytes())
                self.assertNotIn("my key", bundle.namelist())
                self.assertIn(".venv/pyvenv.cfg", bundle.namelist())
                bundle.extractall(moved)

            command = [sys.executable, "-E", "-S", str(moved / "launch.py")]
            ready = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=30)
            self.assertEqual(ready.returncode, 0, ready.stderr)
            self.assertTrue(Path(ready.stdout.strip()).is_relative_to((moved / ".venv").resolve()))
            info_file = moved / BUNDLE_INFO
            info = json.loads(info_file.read_bytes())
            info["runtime"] = "incompatible-runtime"
            info_file.write_text(json.dumps(info), encoding="utf-8")
            mismatch = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True, timeout=30)
            self.assertNotEqual(mismatch.returncode, 0)
            self.assertIn("incompatible-runtime", mismatch.stderr)
            self.assertFalse((root / "logs" / "packages").exists())
