"""Data directory: moving settings and backups out of an old checkout, and the restore command shown in the UI."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from skillmgr import config, server


class DataDirTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.checkout = self.base / "checkout"
        self.data = self.base / "data"
        backup = self.checkout / ".backups" / "20260101-000000_aaaaaa"
        backup.mkdir(parents=True)
        (backup / "manifest.json").write_text('{"id": "a"}', encoding="utf-8")
        (backup / "dangling").symlink_to("nowhere")
        self._write_config(self.checkout, ["/old"])
        patcher = mock.patch.object(config, "DEFAULT_DATA_DIR", self.data)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _write_config(self, folder: Path, roots: list[str]) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "skill_manager_config.json").write_text(json.dumps({"scan_roots": roots}), encoding="utf-8")

    def _open(self, **kwargs) -> tuple[config.ConfigStore, str]:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            return config.open_store(**kwargs), err.getvalue()

    def test_checkout_data_is_copied_once_and_originals_stay(self) -> None:
        store, msg = self._open(checkout_dir=self.checkout)
        self.assertIn("originals kept", msg)
        self.assertEqual(store.load()["scan_roots"], ["/old"])
        copied = self.data / ".backups" / "20260101-000000_aaaaaa"
        self.assertTrue((copied / "manifest.json").is_file())
        self.assertTrue((copied / "dangling").is_symlink())
        self.assertTrue((self.checkout / ".backups" / copied.name / "manifest.json").is_file())
        self.assertTrue((self.checkout / "skill_manager_config.json").is_file())

        # A backup pruned later must not come back on the next start.
        (copied / "manifest.json").unlink()
        (copied / "dangling").unlink()
        copied.rmdir()
        _, msg = self._open(checkout_dir=self.checkout)
        self.assertEqual(msg, "")
        self.assertFalse(copied.exists())

    def test_existing_settings_win_but_backups_still_come_over(self) -> None:
        self._write_config(self.data, ["/new"])
        store, msg = self._open(checkout_dir=self.checkout)
        self.assertIn("were not copied", msg)
        self.assertEqual(store.load()["scan_roots"], ["/new"])
        self.assertTrue((self.data / ".backups" / "20260101-000000_aaaaaa").is_dir())

    def test_interrupted_copy_is_retried(self) -> None:
        with mock.patch.object(config.shutil, "copytree", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self._open(checkout_dir=self.checkout)
        self.assertEqual(list((self.data / ".backups").iterdir()), [])
        store, _ = self._open(checkout_dir=self.checkout)
        self.assertEqual(store.load()["scan_roots"], ["/old"])

    def test_installed_or_fresh_checkout_uses_data_dir_without_copying(self) -> None:
        fresh = self.base / "fresh"
        fresh.mkdir()
        for kwargs in ({}, {"checkout_dir": fresh}):
            store, msg = self._open(**kwargs)
            self.assertEqual((store.base_dir, msg), (self.data, ""))
        self.assertFalse(self.data.exists())

    def test_restore_command_from_checkout_and_installed(self) -> None:
        self.assertEqual(server.restore_command(), f'python3 "{ROOT / "skill_restore.py"}"')
        with mock.patch.object(server, "__file__", str(self.base / "site-packages" / "skillmgr" / "server.py")):
            self.assertEqual(server.restore_command(), f'"{sys.executable}" -m skillmgr.restore_cli')


if __name__ == "__main__":
    unittest.main(verbosity=2)
