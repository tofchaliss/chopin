"""Keep chopin's state directory in a git repository, so a task outlives the machine.

A cloud session's machine is reclaimed when it sits idle, and a design task lasts
days. With ``CHOPIN_STATE_REPO`` set (a git URL; keep it private: the state holds
the owner's feedback and every review), each command first brings the state
directory up to date from that repository and, when it ends, commits and pushes
what changed. One branch per project: ``CHOPIN_STATE_BRANCH``, else the state
directory's name (``themis-platform``). Unset, nothing changes: the laptop keeps
its state in ``~/.chopin`` as before.

The state has one writer at a time (the owner runs one command at a time), so a
pull is fast-forward only; a state that diverged stops the command rather than
merging two histories of the same task.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ENV = "CHOPIN_STATE_REPO"
BRANCH_ENV = "CHOPIN_STATE_BRANCH"
_IDENTITY = ["-c", "user.name=chopin", "-c", "user.email=chopin@localhost"]


class StateSyncError(RuntimeError):
    pass


def enabled() -> bool:
    return bool(os.environ.get(REPO_ENV, "").strip())


def _branch(state_dir: Path) -> str:
    return os.environ.get(BRANCH_ENV, "").strip() or state_dir.name


def _git(state_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["git", *_IDENTITY, *args], cwd=state_dir, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise StateSyncError(f"git {' '.join(args)}: {(proc.stderr or proc.stdout).strip()[:500]}")
    return proc


def pull(state_dir: Path) -> None:
    """Bring the state directory up to date from the state repository."""
    url, branch = os.environ[REPO_ENV].strip(), _branch(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    if not (state_dir / ".git").exists():
        _git(state_dir, "init", "-q", "-b", branch)
        _git(state_dir, "remote", "add", "origin", url)
    else:
        _git(state_dir, "remote", "set-url", "origin", url)
    fetched = _git(state_dir, "fetch", "-q", "origin", branch, check=False)
    if fetched.returncode != 0:
        if "couldn't find remote ref" in fetched.stderr or "not found" in fetched.stderr.lower():
            return  # a new project: its branch appears on the first push
        raise StateSyncError(f"fetching state branch {branch}: {fetched.stderr.strip()[:500]}")
    unborn = _git(state_dir, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode != 0
    if unborn:
        # Local files left by an earlier run on this machine are kept where the
        # remote has none; the remote's version wins where both exist.
        _git(state_dir, "checkout", "-q", "-f", "-B", branch, "FETCH_HEAD")
        return
    _commit(state_dir, "chopin: local state before pull")
    merged = _git(state_dir, "merge", "-q", "--ff-only", "FETCH_HEAD", check=False)
    if merged.returncode != 0:
        ahead = _git(state_dir, "merge-base", "--is-ancestor", "FETCH_HEAD", "HEAD", check=False)
        if ahead.returncode != 0:
            raise StateSyncError(f"state branch {branch} diverged from this machine's state in "
                                 f"{state_dir}; reconcile it by hand before running chopin")


def _commit(state_dir: Path, message: str) -> bool:
    _git(state_dir, "add", "-A")
    if _git(state_dir, "diff", "--cached", "--quiet", check=False).returncode == 0:
        return False
    _git(state_dir, "commit", "-q", "-m", message)
    return True


def push(state_dir: Path, message: str) -> None:
    """Commit what changed and push it to the state branch."""
    branch = _branch(state_dir)
    _commit(state_dir, message)
    if _git(state_dir, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode != 0:
        return  # nothing was ever written
    pushed = _git(state_dir, "push", "-q", "origin", f"HEAD:refs/heads/{branch}", check=False)
    if pushed.returncode != 0:
        raise StateSyncError(f"pushing state branch {branch}: {pushed.stderr.strip()[:500]}")


def warn(error: Exception) -> None:
    print(f"state sync: {error}", file=sys.stderr)
