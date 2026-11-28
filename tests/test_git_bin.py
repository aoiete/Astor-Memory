"""find_git() must return a git that actually runs.

The failure this guards against is specific: a host whose PATH lists
several git.exe files, where the FIRST one -- the one shutil.which()
returns -- cannot start. The caller then sees

    PermissionError: [WinError 5] Access is denied

raised by CreateProcess, before git ever runs. It looks like a
permissions bug in the caller; it is actually a broken git on PATH.

2026-11-28.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from astor_memory._internal.git_bin import find_git, git  # noqa: E402


def test_the_git_we_return_actually_runs():
    exe = find_git()
    r = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, (
        f"find_git() returned {exe!r} and it does not run: "
        f"{(r.stderr or r.stdout).strip()[:200]}"
    )
    assert "git version" in (r.stdout or "").lower()


def test_git_helper_runs_a_subcommand():
    """The helper is the thing callers use, so exercise it."""
    r = git("rev-parse", "--is-inside-work-tree", cwd=REPO)
    assert r.returncode == 0, (
        f"git helper failed: {(r.stderr or '').strip()[:200]}"
    )
    assert (r.stdout or "").strip() == "true"


def test_a_broken_git_on_path_is_skipped():
    """Put a git.exe that cannot start at the FRONT of PATH.

    shutil.which() would return this one; find_git() must not.
    """
    import os
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        # The broken git has to be broken the way THIS platform breaks
        # one, or the test proves nothing: a Windows git.exe that cannot
        # start, a POSIX script that exits non-zero. (The first version
        # of this test hard-coded git.exe and wrote garbage bytes, so on
        # Linux shutil.which() never saw it and the test failed in
        # setup -- across all four CI Python versions.)
        if os.name == "nt":
            broken = Path(td) / "git.exe"
            broken.write_bytes(b"not a real executable")
        else:
            broken = Path(td) / "git"
            broken.write_text("#!/bin/sh\nexit 1\n")
            broken.chmod(0o755)
        old_path = os.environ["PATH"]
        os.environ["PATH"] = td + os.pathsep + old_path
        try:
            # The broken one is what shutil.which() sees now.
            which = shutil.which("git")
            assert which and Path(which).name.lower() in ("git", "git.exe"), (
                "test setup failed: the broken git is not first on PATH "
                f"(which={which})"
            )
            import astor_memory._internal.git_bin as gb
            gb._cached = None          # the cache would hide the change
            exe = gb.find_git()
            assert Path(exe).resolve() != broken.resolve(), (
                "find_git() returned the broken git"
            )
            r = subprocess.run([exe, "--version"], capture_output=True,
                               text=True, timeout=30)
            assert r.returncode == 0
        finally:
            os.environ["PATH"] = old_path
            import astor_memory._internal.git_bin as gb
            gb._cached = None


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))
