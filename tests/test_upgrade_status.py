"""Can this install be upgraded, and does the server say which build it is?

v1.17.125. Two things that cost a session to work out by hand:

  * a node served a build from months earlier while its checkout was
    current, and nothing in /v1/health could tell the two apart;
  * an install that reads a copy in site-packages cannot be upgraded by
    pulling, and the operator had no way to see that.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


class VersionTupleTests(unittest.TestCase):

    def test_parses_a_tag(self):
        from astor_memory._internal.upgrade import _version_tuple
        self.assertEqual(_version_tuple("1.17.124"), (1, 17, 124))
        self.assertEqual(_version_tuple("v1.17.9"), (1, 17, 9))

    def test_rejects_anything_else(self):
        from astor_memory._internal.upgrade import _version_tuple
        for bad in ("", "junk", "1.17", "1.17.124-rc1", None):
            self.assertIsNone(_version_tuple(bad), bad)

    def test_orders_numerically_not_lexically(self):
        from astor_memory._internal.upgrade import _version_tuple
        # "1.17.9" > "1.17.124" as strings would be wrong.
        self.assertGreater(_version_tuple("1.17.124"), _version_tuple("1.17.9"))


class LatestTagTests(unittest.TestCase):

    def test_picks_the_highest_tag_from_ls_remote_output(self):
        from astor_memory._internal import upgrade

        class R:
            returncode = 0
            stdout = (
                "aaa\trefs/tags/v1.17.9\n"
                "bbb\trefs/tags/v1.17.124\n"
                "ccc\trefs/tags/v1.17.120\n"
            )

        original = upgrade._run
        upgrade._run = lambda *a, **k: R()
        try:
            self.assertEqual(upgrade.latest_tag(Path(".")), "1.17.124")
        finally:
            upgrade._run = original

    def test_a_failed_ls_remote_is_none_not_an_exception(self):
        from astor_memory._internal import upgrade

        class R:
            returncode = 128
            stdout = ""

        original = upgrade._run
        upgrade._run = lambda *a, **k: R()
        try:
            self.assertIsNone(upgrade.latest_tag(Path(".")))
        finally:
            upgrade._run = original


class StatusTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="astor_upgrade_")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_non_git_install_reports_that_a_pull_cannot_reach_it(self):
        from astor_memory._internal import upgrade
        original = upgrade.repo_root
        upgrade.repo_root = lambda: None
        try:
            out = upgrade.status()
        finally:
            upgrade.repo_root = original
        self.assertEqual(out["install"], "package")
        self.assertFalse(out["update_available"])
        self.assertIn("git checkout", out["error"])

    def test_a_dirty_checkout_is_reported(self):
        from astor_memory._internal import upgrade
        root = Path(self.tmp)
        (root / ".git").mkdir()

        calls = []

        def fake_run(args, cwd, timeout):
            calls.append(args)
            if args[0] == "rev-parse":
                return type("R", (), {"returncode": 0, "stdout": "abc1234\n"})()
            if args[0] == "status":
                return type("R", (), {"returncode": 0, "stdout": " M server.py\n"})()
            return type("R", (), {"returncode": 0, "stdout": ""})()

        orig_root, orig_run = upgrade.repo_root, upgrade._run
        upgrade.repo_root = lambda: root
        upgrade._run = fake_run
        try:
            out = upgrade.status()
        finally:
            upgrade.repo_root, upgrade._run = orig_root, orig_run
        self.assertTrue(out["dirty"])
        self.assertEqual(out["commit"], "abc1234")

    def test_an_untracked_file_does_not_block_the_upgrade(self):
        """185's case: only `?? uv.lock`, no tracked edit, no upgrade button.

        A fast-forward pull ignores untracked files, so the gate must too.
        """
        from astor_memory._internal import upgrade
        root = Path(self.tmp)
        (root / ".git").mkdir()

        seen = []

        def fake_run(args, cwd, timeout):
            seen.append(args)
            if args[0] == "rev-parse":
                return type("R", (), {"returncode": 0, "stdout": "abc1234\n"})()
            if args[0] == "status":
                # Real git: untracked files only appear without the flag.
                if "--untracked-files=no" in args:
                    return type("R", (), {"returncode": 0, "stdout": ""})()
                return type("R", (), {"returncode": 0, "stdout": "?? uv.lock\n"})()
            return type("R", (), {"returncode": 0, "stdout": ""})()

        orig_root, orig_run = upgrade.repo_root, upgrade._run
        upgrade.repo_root = lambda: root
        upgrade._run = fake_run
        try:
            out = upgrade.status()
        finally:
            upgrade.repo_root, upgrade._run = orig_root, orig_run
        # The gate must ask git to skip untracked files, not filter after.
        status_call = [a for a in seen if a[0] == "status"][0]
        self.assertIn("--untracked-files=no", status_call)
        self.assertFalse(out["dirty"])

    def test_an_unreachable_upstream_is_not_up_to_date(self):
        """A failed ls-remote must say so, not hide the bar.

        This is the 185 case: version 1.17.129, a real git checkout, and
        no upgrade prompt at all -- because "could not ask upstream" and
        "nothing to upgrade to" both produced latest=None and error=None.
        """
        from astor_memory._internal import upgrade
        root = Path(self.tmp)
        (root / ".git").mkdir()

        def fake_run(args, cwd, timeout):
            if args[0] == "rev-parse":
                return type("R", (), {"returncode": 0, "stdout": "abc1234\n"})()
            if args[0] == "status":
                return type("R", (), {"returncode": 0, "stdout": ""})()
            # ls-remote: no origin remote, or no network.
            return type("R", (), {"returncode": 128, "stdout": ""})()

        orig_root, orig_run = upgrade.repo_root, upgrade._run
        upgrade.repo_root = lambda: root
        upgrade._run = fake_run
        try:
            out = upgrade.status()
        finally:
            upgrade.repo_root, upgrade._run = orig_root, orig_run
        self.assertIsNone(out["latest"])
        self.assertFalse(out["update_available"])
        self.assertIsNotNone(
            out["error"],
            "an unreachable upstream must not read as up to date")
        self.assertIn("ls-remote", out["error"])

    def test_a_repo_with_no_tags_is_still_up_to_date(self):
        """Reaching upstream and finding nothing is a real answer."""
        from astor_memory._internal import upgrade
        root = Path(self.tmp)
        (root / ".git").mkdir()

        def fake_run(args, cwd, timeout):
            if args[0] == "rev-parse":
                return type("R", (), {"returncode": 0, "stdout": "abc1234\n"})()
            if args[0] == "status":
                return type("R", (), {"returncode": 0, "stdout": ""})()
            return type("R", (), {"returncode": 0, "stdout": ""})()

        orig_root, orig_run = upgrade.repo_root, upgrade._run
        upgrade.repo_root = lambda: root
        upgrade._run = fake_run
        try:
            out = upgrade.status()
        finally:
            upgrade.repo_root, upgrade._run = orig_root, orig_run
        self.assertIsNone(out["error"])
        self.assertFalse(out["update_available"])


class ApplyTests(unittest.TestCase):

    def test_a_dirty_checkout_refuses_to_pull(self):
        from astor_memory._internal import upgrade
        root = Path(tempfile.mkdtemp(prefix="astor_upgrade_apply_"))
        (root / ".git").mkdir()

        def fake_run(args, cwd, timeout):
            return type("R", (), {"returncode": 0, "stdout": " M x.py\n",
                                  "stderr": ""})()

        orig_root, orig_run = upgrade.repo_root, upgrade._run
        upgrade.repo_root = lambda: root
        upgrade._run = fake_run
        try:
            out = upgrade.apply()
        finally:
            upgrade.repo_root, upgrade._run = orig_root, orig_run
            shutil.rmtree(root, ignore_errors=True)
        self.assertFalse(out["ok"])
        self.assertIn("local changes", out["error"])

    def test_a_package_install_cannot_be_pulled(self):
        from astor_memory._internal import upgrade
        original = upgrade.repo_root
        upgrade.repo_root = lambda: None
        try:
            out = upgrade.apply()
        finally:
            upgrade.repo_root = original
        self.assertFalse(out["ok"])

    def test_a_clean_pull_reports_that_a_restart_is_still_needed(self):
        from astor_memory._internal import upgrade
        root = Path(tempfile.mkdtemp(prefix="astor_upgrade_ok_"))
        (root / ".git").mkdir()

        def fake_run(args, cwd, timeout):
            if args[0] == "status":
                return type("R", (), {"returncode": 0, "stdout": "",
                                      "stderr": ""})()
            return type("R", (), {"returncode": 0,
                                  "stdout": "Updating abc..def\n",
                                  "stderr": ""})()

        orig_root, orig_run = upgrade.repo_root, upgrade._run
        upgrade.repo_root = lambda: root
        upgrade._run = fake_run
        try:
            out = upgrade.apply()
        finally:
            upgrade.repo_root, upgrade._run = orig_root, orig_run
            shutil.rmtree(root, ignore_errors=True)
        self.assertTrue(out["ok"])
        self.assertTrue(out["restart_required"])


class RunningBuildTests(unittest.TestCase):

    def test_the_server_reports_a_start_time_and_a_commit(self):
        import astor_memory.server as srv
        self.assertTrue(srv._PROCESS_STARTED_AT)
        self.assertIn("T", srv._PROCESS_STARTED_AT)
        # commit may be None on a non-git install, but the call must not raise
        srv._running_commit()


if __name__ == "__main__":
    unittest.main(verbosity=2)
