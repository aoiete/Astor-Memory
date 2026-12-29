"""Is a newer astor available, and can this install be upgraded in place?

Two questions the operator cannot answer from /v1/health today:

  * which code is running -- the version string says 1.17.124, not which
    commit, and a server started before the last pull reports the old
    version while the checkout on disk is new;
  * whether an upgrade is even possible -- an editable install reads the
    checkout, so `git pull` is the upgrade; a non-editable install reads a
    copy in site-packages that no pull will ever touch.

`git ls-remote --tags` answers "what exists upstream" without fetching, so
the check costs one network round trip and touches nothing on disk.
"""
from __future__ import annotations

import re
from pathlib import Path

_TAG = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def _version_tuple(v: str) -> tuple[int, ...] | None:
    m = _TAG.match((v or "").strip())
    return tuple(int(x) for x in m.groups()) if m else None


def repo_root() -> Path | None:
    """The checkout this process is running from, if it is one."""
    import astor_memory
    root = Path(astor_memory.__file__).resolve().parent.parent
    return root if (root / ".git").exists() else None


def _run(args: list[str], cwd: Path, timeout: int):
    import subprocess
    from .git_bin import find_git
    return subprocess.run([find_git(), *args], cwd=str(cwd),
                          capture_output=True, text=True, timeout=timeout)


def _latest_tag_and_state(root: Path) -> tuple[str | None, bool]:
    """(newest tag, whether upstream could be asked at all).

    The two are not the same answer. A node with no network, no `origin`
    remote or no git cannot reach upstream; a node that reaches a repo
    with no matching tags genuinely has nothing to upgrade to. Returning
    one value for both made "the check did not run" indistinguishable
    from "you are up to date" -- and the dashboard hid the bar for both.
    """
    try:
        r = _run(["ls-remote", "--tags", "--refs", "origin"], root, 45)
    except Exception:
        return None, False
    if r.returncode != 0:
        return None, False
    best, best_v = None, None
    for line in (r.stdout or "").splitlines():
        name = line.split("refs/tags/")[-1].strip()
        v = _version_tuple(name)
        if v and (best_v is None or v > best_v):
            best, best_v = name.lstrip("v"), v
    return best, True


def latest_tag(root: Path) -> str | None:
    """Newest released tag upstream, without fetching.

    None means "not known", which covers both an unreachable upstream and
    a repo with no matching tags. Callers that must tell those apart use
    _latest_tag_and_state.
    """
    return _latest_tag_and_state(root)[0]


def status() -> dict:
    """Everything the dashboard needs to say "you can upgrade"."""
    from astor_memory import __version__ as current

    root = repo_root()
    out = {
        "current": current,
        "latest": None,
        "update_available": False,
        "install": "git" if root else "package",
        "dirty": None,
        "commit": None,
        "error": None,
    }
    if root is None:
        out["error"] = ("the running code is not inside a git checkout, so a "
                        "pull cannot reach it -- sync it from your source "
                        "checkout instead")
        return out
    try:
        r = _run(["rev-parse", "--short", "HEAD"], root, 20)
        if r.returncode == 0:
            out["commit"] = (r.stdout or "").strip()
        # v1.17.134: untracked files do not block a fast-forward pull, so
        # they must not block the button either. A stray uv.lock or a
        # scratch file made a healthy checkout look dirty and hid the
        # upgrade. If an untracked file really would be overwritten by an
        # incoming path, `git pull --ff-only` says so itself and apply()
        # reports git's own message -- the gate does not need to guess.
        r = _run(["status", "--porcelain", "--untracked-files=no"], root, 30)
        if r.returncode == 0:
            out["dirty"] = bool((r.stdout or "").strip())
    except Exception:
        # Keep this one line: the dashboard shows it verbatim.
        out["error"] = ("git not found on this host, upgrade check disabled -- "
                        "set the ASTOR_GIT env var if git lives somewhere unusual")
        return out

    latest, reachable = _latest_tag_and_state(root)
    out["latest"] = latest
    if not reachable:
        # v1.17.133: this used to leave error=None, so the dashboard hid
        # the bar and "the check could not run" looked exactly like "you
        # are up to date".
        out["error"] = ("could not reach the upstream tags (git ls-remote "
                        "failed) -- check the network, the `origin` remote "
                        "and that git is on PATH")
        return out
    cur_v, lat_v = _version_tuple(current), _version_tuple(latest or "")
    if cur_v and lat_v:
        out["update_available"] = lat_v > cur_v
    return out


def apply() -> dict:
    """Fast-forward the checkout. Never restarts the server.

    Refuses a dirty tree: a pull that would overwrite local edits either
    aborts or silently keeps them, and both leave the operator unsure
    which code is running.

    "Dirty" means edits to tracked files. Untracked files are left to git:
    a fast-forward pull ignores them, and the one case where it does not
    -- an incoming path colliding with an untracked file -- git reports in
    its own words, which is more useful than a guess made here.
    """
    root = repo_root()
    if root is None:
        return {"ok": False, "error": "not a git checkout; cannot pull"}
    try:
        r = _run(["status", "--porcelain", "--untracked-files=no"], root, 30)
    except Exception:
        return {"ok": False, "error": "git not found on this host; "
                                       "cannot pull"}
    if r.returncode != 0:
        return {"ok": False, "error": (r.stderr or "git status failed").strip()}
    if (r.stdout or "").strip():
        return {"ok": False, "error": "the checkout has local changes; "
                                      "commit or stash them first"}

    try:
        r = _run(["pull", "--ff-only"], root, 120)
    except Exception as exc:
        return {"ok": False, "error": f"git pull failed: {exc}"}
    if r.returncode != 0:
        return {"ok": False, "error": (r.stderr or r.stdout or "pull failed").strip()}
    return {
        "ok": True,
        "output": (r.stdout or "").strip()[-2000:],
        "restart_required": True,
        "detail": "code pulled; restart the server to run it",
    }
