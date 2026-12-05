"""Targeted regressions for Stage 1 classification; real Git, simulated FTP."""
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("scan", Path(__file__).with_name("scan_remote_vs_local.py"))
scan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scan)


class ScanHistoryTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "staging")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "CRD test")
        self.path = self.repo / "file.txt"
        self.path.write_bytes(b"older content\n")
        self.git("add", "file.txt")
        self.git("commit", "-m", "old")
        self.old = self.git("rev-parse", "HEAD").strip()
        self.path.write_bytes(b"current content\n")
        self.git("commit", "-am", "current")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, stderr=subprocess.PIPE).decode()

    def run_scan(self, remote, *extra):
        class Session:
            reconnects = 0

            def __init__(self, *args, **kwargs):
                pass

            def retrbinary_to_bytes(self, path):
                return remote

            def quit(self):
                pass

        output = io.StringIO()
        with patch.object(scan, "load_ftp_config", return_value={"remote_root": "/"}), \
             patch.object(scan, "FtpSession", Session), \
             patch.object(scan, "walk_remote", return_value=([("file.txt", len(remote), None)], {"nlst_dirs": 0})), \
             patch.object(scan, "get_remote_mtime", return_value="2026-12-05 00:00:00"), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(io.StringIO()):
            code = scan.main(["--ftp-config", "unused.json", "--working-dir", str(self.repo),
                              "--crd-root", str(self.root / "crd"), "--ref", "staging", "--json", *extra])
        self.assertEqual(0, code)
        return json.loads(output.getvalue())

    def test_current_whitespace_match_does_not_search_history(self):
        with patch.object(scan, "historical_match", side_effect=AssertionError("unneeded history search")):
            result = self.run_scan(b"current\tcontent\r\n")
        self.assertEqual(1, result["matched_count"])
        self.assertEqual([], result["stale_remote"])

    def test_historical_copy_is_not_pulled_or_captured_as_conflict(self):
        result = self.run_scan(b"older content\r\n", "--pull-modified")
        self.assertEqual(self.old, result["stale_remote"][0]["history_commit"])
        self.assertEqual([], result["modified"])
        self.assertEqual([], result["pulled_modified"])
        self.assertIsNone(result["suggested_new_watermark"])
        self.assertEqual(b"current content\n", self.path.read_bytes())
        self.assertFalse((self.root / "crd" / "backups").exists())

    def test_unknown_edit_keeps_conflict_backup(self):
        result = self.run_scan(b"server-only content\n")
        self.assertEqual([], result["stale_remote"])
        self.assertEqual(b"server-only content\n", Path(result["modified"][0]["backup"]).read_bytes())
        self.assertIsNone(result["suggested_new_watermark"])

    def test_history_match_is_not_whitespace_stripped(self):
        result = self.run_scan(b"oldercontent\n")
        self.assertEqual([], result["stale_remote"])
        self.assertEqual(1, len(result["modified"]))

    def test_unknown_edit_can_still_be_pulled_on_clean_mirror(self):
        result = self.run_scan(b"server-only content\n", "--pull-modified")
        self.assertEqual(1, len(result["pulled_modified"]))
        self.assertEqual(b"server-only content\n", self.path.read_bytes())

    def test_failed_history_check_never_pull_replaces(self):
        with patch.object(scan, "merge_history_module", side_effect=ImportError("missing companion skill")):
            result = self.run_scan(b"older content\n", "--pull-modified")
        self.assertIn("ImportError", result["modified"][0]["history_error"])
        self.assertEqual([], result["pulled_modified"])
        self.assertEqual(b"current content\n", self.path.read_bytes())

    def test_unmerged_branch_does_not_prove_staleness(self):
        self.git("checkout", "-b", "other")
        self.path.write_bytes(b"other branch content\n")
        self.git("commit", "-am", "other")
        self.git("checkout", "staging")
        result = self.run_scan(b"other branch content\n")
        self.assertEqual([], result["stale_remote"])
        self.assertEqual(1, len(result["modified"]))
        result = self.run_scan(b"other branch content\n", "--history-ref", "other")
        self.assertEqual(1, len(result["stale_remote"]))


if __name__ == "__main__":
    unittest.main()
