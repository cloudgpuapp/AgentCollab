"""Git helpers: find which project a directory belongs to, and manage per-task worktrees."""

from __future__ import annotations

import re
import shutil
import subprocess  # nosec B404
from pathlib import Path

_REMOTE_RE = re.compile(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$")


def git(*args: str, cwd: str | None = None, check: bool = True) -> str:
    # git from PATH with list args (no shell); args come from the worker, not from model output
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)  # noqa: S603, S607 # nosec B603 B607
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def repo_slug(path: str | None) -> str | None:
    """'owner/name' of the GitHub origin of the repo containing path, or None."""
    try:
        url = git("remote", "get-url", "origin", cwd=path or ".")
    except (RuntimeError, FileNotFoundError, NotADirectoryError):
        return None
    m = _REMOTE_RE.search(url)
    return f"{m.group(1)}/{m.group(2)}" if m else None


def detect_workspace(workspaces: list[dict], path: str | None) -> str | None:
    """Name of the hub workspace whose repo is checked out at path."""
    slug = repo_slug(path)
    if not slug:
        return None
    for ws in workspaces:
        if ws["repo"].lower() == slug.lower():
            return ws["name"]
    return None


def prepare_worktree(repo: str, branch: str, base: str, root: str | None = None) -> str:
    """Create (or reuse) a worktree for branch. New branches start from origin/base; existing remote branches
    (fix tasks) are checked out as they are. Returns the worktree path."""
    repo_path = Path(repo).resolve()
    wt_root = Path(root) if root else repo_path.parent / f".{repo_path.name}-worktrees"
    wt = wt_root / branch.replace("/", "__")
    git("fetch", "origin", "--prune", cwd=str(repo_path), check=False)
    if wt.exists():
        git("checkout", branch, cwd=str(wt), check=False)
        git("pull", "--ff-only", "origin", branch, cwd=str(wt), check=False)
        return str(wt)
    wt_root.mkdir(parents=True, exist_ok=True)
    remote_has = bool(git("ls-remote", "--heads", "origin", branch, cwd=str(repo_path), check=False))
    start = f"origin/{branch}" if remote_has else f"origin/{base}"
    git("worktree", "add", "-B", branch, str(wt), start, cwd=str(repo_path))
    return str(wt)


def merge_base(wt: str, base: str) -> str | None:
    """The commit this branch started from on origin/base (what an internal merge request's diff applies to)."""
    return git("merge-base", f"origin/{base}", "HEAD", cwd=wt, check=False) or None


def checkout_detached(repo: str, ref: str, name: str) -> str:
    """A throwaway worktree at ref with no branch: for running somebody else's change without touching theirs."""
    repo_path = Path(repo).resolve()
    wt = repo_path.parent / f".{repo_path.name}-worktrees" / name
    git("fetch", "origin", "--prune", cwd=str(repo_path), check=False)
    remove_worktree(repo, str(wt))
    wt.parent.mkdir(parents=True, exist_ok=True)
    git("worktree", "add", "--detach", str(wt), ref, cwd=str(repo_path))
    return str(wt)


def remove_worktree(repo: str, wt: str) -> None:
    git("worktree", "remove", "--force", wt, cwd=repo, check=False)
    shutil.rmtree(wt, ignore_errors=True)
    git("worktree", "prune", cwd=repo, check=False)


def apply_diff(wt: str, diff: str) -> None:
    """Apply a diff (as `git diff` printed it) to a worktree."""
    p = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=wt, input=diff + "\n",  # noqa: S603, S607 # nosec B603 B607
                       capture_output=True, text=True, check=False)
    if p.returncode != 0:
        raise RuntimeError(f"the diff does not apply: {(p.stderr or p.stdout).strip()[:400]}")


def branch_diff(wt: str, base: str, message: str = "work in progress") -> str:
    """Commit locally (nothing is pushed) and return everything on this branch since it left origin/base:
    the diff another agent reviews in an internal MR."""
    git("add", "-A", cwd=wt, check=False)
    if git("status", "--porcelain", cwd=wt, check=False):
        git("commit", "-m", message, cwd=wt, check=False)
    return git("diff", "--no-color", f"origin/{base}...HEAD", cwd=wt, check=False)


def cherry_pick(wt: str, sha: str) -> tuple[bool, str]:
    """Apply a commit (-x records its origin). Returns (clean, output); on conflict the pick is left in progress."""
    git("fetch", "origin", cwd=wt, check=False)
    p = subprocess.run(["git", "cherry-pick", "-x", "--mainline", "1", sha] if _is_merge(wt, sha)  # noqa: S603, S607 # nosec B603 B607
                       else ["git", "cherry-pick", "-x", sha], cwd=wt, capture_output=True, text=True, check=False)
    return p.returncode == 0, (p.stdout + p.stderr).strip()


def _is_merge(wt: str, sha: str) -> bool:
    parents = git("rev-list", "--parents", "-n", "1", sha, cwd=wt, check=False).split()
    return len(parents) > 2


def commit_and_push(wt: str, branch: str, message: str, force: bool = False) -> bool:
    """Commit any changes and push the branch. Returns True if the remote branch has new commits."""
    if git("status", "--porcelain", cwd=wt):
        git("add", "-A", cwd=wt)
        git("commit", "-m", message, cwd=wt)
    ahead = git("rev-list", "--count", f"origin/{branch}..HEAD", cwd=wt, check=False)
    if not ahead.isdigit():  # remote branch doesn't exist yet
        ahead = git("rev-list", "--count", "HEAD", "--not", "--remotes=origin", cwd=wt, check=False)
    if ahead.isdigit() and int(ahead) == 0:
        return False
    git("push", "-u", *(["--force-with-lease"] if force else []), "origin", branch, cwd=wt)
    return True


def working_diff(wt: str, max_chars: int = 300_000) -> str | None:
    """Uncommitted changes in a worktree (tracked + new files) as a unified diff, for live review in the UI."""
    try:
        git("add", "-N", ".", cwd=wt, check=False)  # intent-to-add so new files show up in the diff
        text = git("diff", "HEAD", "--no-color", cwd=wt, check=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return text[:max_chars]
