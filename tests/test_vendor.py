import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

from tests.helpers import ROOT, temp_env


class DependenciesTest(unittest.TestCase):
    def test_vendor_refresh_retries_interrupted_cleanup(self):
        from scripts import vendor
        with temp_env() as env:
            dest = env.home / "claudalyst" / "vendor"
            previous = dest.with_name(".vendor-previous")
            dest.mkdir(parents=True)
            (dest / "VENDORED.json").write_text("[]", encoding="utf-8")
            (dest / "old.py").touch()
            remove = vendor.shutil.rmtree

            def interrupt_cleanup(path, *args, **kwargs):
                if path == previous:
                    (previous / "VENDORED.json").unlink()
                    raise OSError("cleanup interrupted")
                return remove(path, *args, **kwargs)

            with mock.patch.object(vendor, "__file__", str(env.home / "scripts" / "vendor.py")), \
                    mock.patch.object(vendor, "PACKAGES", ()), mock.patch.object(vendor.subprocess, "run"):
                with mock.patch.object(vendor.shutil, "rmtree", side_effect=interrupt_cleanup), \
                        self.assertRaises(OSError):
                    vendor.refresh()
                self.assertTrue((previous / "old.py").is_file())
                vendor.refresh()
            self.assertTrue((dest / "VENDORED.json").is_file())
            self.assertFalse(previous.exists())

    def test_vendor_refresh_restores_the_previous_tree_when_publication_fails(self):
        from scripts import vendor
        with temp_env() as env:
            dest = env.home / "claudalyst" / "vendor"
            dest.mkdir(parents=True)
            existing = dest / "existing.py"
            existing.write_text("available = True", encoding="utf-8")
            rename = Path.rename

            def publish(source, target):
                if Path(target) == dest and (Path(source) / "VENDORED.json").exists():
                    raise OSError("publication failed")
                return rename(source, target)

            with mock.patch.object(vendor, "__file__", str(env.home / "scripts" / "vendor.py")), \
                    mock.patch.object(vendor, "PACKAGES", ()), mock.patch.object(vendor.subprocess, "run"):
                with mock.patch.object(Path, "rename", publish), \
                        mock.patch.object(vendor.shutil, "copytree", side_effect=OSError("copy failed")), \
                        self.assertRaises(OSError):
                    vendor.refresh()
                self.assertEqual(existing.read_text(encoding="utf-8"), "available = True")
                vendor.refresh()
            self.assertTrue((dest / "VENDORED.json").is_file())
            self.assertFalse(existing.exists())

    def test_vendored_manifest_matches_the_folder(self):
        vendor = ROOT / "claudalyst" / "vendor"
        manifest = json.loads((vendor / "VENDORED.json").read_text())
        self.assertEqual({p.name for p in vendor.iterdir() if not p.name.endswith(".dist-info")} - {"LICENSES", "VENDORED.json", "__pycache__"},
                         {entry["module"] for entry in manifest})
        for entry in manifest:
            self.assertTrue(list((vendor / "LICENSES" / entry["name"]).iterdir()))

    def test_hooks_and_worker_never_import_vendored_packages(self):
        with temp_env() as env:
            code = ("import sys; sys.path.insert(0,sys.argv[1]); "
                    "from claudalyst import hook,worker,cli; assert cli.main(['status'])==0; "
                    "assert not set(sys.argv[2:]).intersection(sys.modules)")
            manifest = json.loads((ROOT / "claudalyst/vendor/VENDORED.json").read_text())
            subprocess.run([sys.executable, "-I", "-S", "-c", code, str(ROOT),
                            *(entry["module"] for entry in manifest)], env=env.env,
                           cwd=str(env.home), stdout=subprocess.DEVNULL, check=True)

    def test_the_ui_module_imports_on_this_python(self):
        with temp_env():
            from claudalyst.app.ui import InteractiveUi
            ui = InteractiveUi()
            self.assertTrue(ui.interactive)
            for name in ("questions", "console", "theme"):  # each imports a pinned library
                self.assertIsNotNone(getattr(ui, name))

