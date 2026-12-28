"""Find a git executable that actually runs.

shutil.which() only checks that a file exists and looks executable. On a
host whose PATH lists several git.exe files -- a portable git under an
agent's tool directory, a Git-for-Windows install, a shim -- the FIRST
match wins, and that first match may fail to start at all:

    subprocess.run(["git", "log", ...])
    -> PermissionError: [WinError 5] Access is denied

CreateProcess fails before git ever runs, so the caller sees an
opaque OS error instead of git's own message. The bash shell on the
same host is unaffected: MSYS resolves PATH differently and lands on
the working Git-for-Windows install.

This module picks a git that answers `--version`.

2026-11-28.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

# Set to a git executable to bypass the search entirely.
GIT_ENV_VAR = "ASTOR_GIT"

_cached: str | None = None


def _works(exe: str) -> bool:
    """Does this executable actually run git?"""
    try:
        r = subprocess.run([exe, "--version"], capture_output=True, timeout=20)
        return r.returncode == 0
    except Exception:
        return False


def _candidates() -> list[str]:
    """Every plausible git on this host, best guess first."""
    out: list[str] = []
    env = os.environ.get(GIT_ENV_VAR)
    if env:
        out.append(env)
    which = shutil.which("git")
    if which:
        out.append(which)
    # PATH sweep: a later entry may be the one that runs.
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        for name in ("git.exe", "git.cmd", "git"):
            p = Path(entry) / name
            if p.is_file():
                out.append(str(p))
    # Common install locations, in case PATH does not cover them.
    for p in (
        Path(r"D:\Program Files\Git\cmd\git.exe"),
        Path(r"C:\Program Files\Git\cmd\git.exe"),
        Path(r"C:\Program Files (x86)\Git\cmd\git.exe"),
    ):
        if p.is_file():
            out.append(str(p))
    # Per-user install (Git for Windows installs to LOCALAPPDATA by default
    # since 2.28). A scheduled-task context often has no git on PATH at all,
    # so these locations are where the lookup actually has to work.
    local = os.environ.get("LOCALAPPDATA")
    if local:
        p = Path(local) / "Programs" / "Git" / "cmd" / "git.exe"
        if p.is_file():
            out.append(str(p))
    seen: set[str] = set()
    uniq: list[str] = []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


def find_git() -> str:
    """Return a git executable that answers `--version`.

    Falls back to the bare name "git" when nothing on PATH starts, so
    the caller still gets git's own error message rather than an
    unrelated OS error.
    """
    global _cached
    if _cached:
        return _cached
    for exe in _candidates():
        if _works(exe):
            _cached = exe
            return exe
    return "git"


def git(*args: str, cwd: str | Path | None = None, check: bool = False,
        capture: bool = True, text: bool = True):
    """Run git with a known-good executable."""
    exe = find_git()
    return subprocess.run(
        [exe, *args],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=capture,
        text=text,
        check=check,
    )


if __name__ == "__main__":
    exe = find_git()
    ok = _works(exe)
    print(f"git: {exe} (runs: {ok})")
    sys.exit(0 if ok else 1)
