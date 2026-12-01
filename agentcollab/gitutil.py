"""Git helpers: find which project a directory belongs to, and manage per-task worktrees."""

from __future__ import annotations

import base64
import binascii
import json
import re
import shutil
import subprocess  # nosec B404
import zlib
from pathlib import Path

_REMOTE_RE = re.compile(r"github\.com[:/]+([^/]+)/([^/]+?)(?:\.git)?/?$")
PATCH_LIMIT = 8_000_000          # characters of an encoded patch one merge request may carry
PATCH_UNPACKED_LIMIT = 64_000_000   # bytes it may unpack to (a small upload must not turn into a huge one)
# A patch must apply on any machine, so nothing in the author's git settings may shape it.
_PATCH_FORMAT = ("--binary", "--full-index", "--no-color", "--no-ext-diff", "--no-textconv", "--no-relative",
                 "--submodule=short", "--unified=3", "--src-prefix=a/", "--dst-prefix=b/")


def git(*args: str, cwd: str | None = None, check: bool = True) -> str:
    # git from PATH with list args (no shell); args come from the worker, not from model output.
    # Output is for reading: bytes that are not UTF-8 show as U+FFFD instead of stopping the worker.
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, encoding="utf-8",  # noqa: S603, S607 # nosec B603 B607
                       errors="replace", check=False)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout.strip()


def git_bytes(*args: str, cwd: str | None = None) -> bytes:
    """Output exactly as git wrote it. A patch that lost a trailing blank line, a CR or a byte no longer applies."""
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)  # noqa: S603, S607 # nosec B603 B607
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {p.stderr.decode('utf-8', 'replace').strip()}")
    return p.stdout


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


def keep_out_of_git(wt: str, pattern: str) -> None:
    """Have git ignore a path in this clone and all its worktrees, without changing a file anybody tracks: a
    line in the clone's own info/exclude (never committed, never pushed)."""
    common = Path(git("rev-parse", "--git-common-dir", cwd=wt))
    exclude = (common if common.is_absolute() else Path(wt) / common) / "info" / "exclude"
    have = exclude.read_text(encoding="utf-8", errors="replace") if exclude.exists() else ""
    if pattern not in have.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(have + ("" if not have or have.endswith("\n") else "\n") + pattern + "\n",
                           encoding="utf-8")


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
    """Apply a diff that only exists as text (an older worker, or a model pasted it). Text is lossy: binary files,
    CRLF line ends and other encodings do not survive it, which is why merge requests carry a patch as well."""
    # as bytes: a text pipe would turn every line end into CR LF on Windows, and then nothing applies
    p = subprocess.run(["git", "apply", "--whitespace=nowarn", "-"], cwd=wt,  # noqa: S603, S607 # nosec B603 B607
                       input=(diff + "\n").encode(), capture_output=True, check=False)
    if p.returncode != 0:
        why = (p.stderr or p.stdout).decode("utf-8", "replace").strip()[:400]
        raise RuntimeError(f"the diff does not apply: {why}")


def apply_patch(wt: str, patch: bytes) -> None:
    """Apply a patch from branch_patch() to a worktree: every file comes out byte for byte as the author had it."""
    p = subprocess.run(["git", "apply", "--binary", "--whitespace=nowarn", "-"], cwd=wt, input=patch,  # noqa: S603, S607 # nosec B603 B607
                       capture_output=True, check=False)
    if p.returncode != 0:
        why = (p.stderr or p.stdout).decode("utf-8", "replace").strip()[:400]
        raise RuntimeError(f"the patch does not apply: {why}")


def commit_all(wt: str, message: str = "work in progress") -> None:
    """Commit everything in the worktree locally. Nothing is pushed."""
    git("add", "-A", cwd=wt, check=False)
    if git("status", "--porcelain", cwd=wt, check=False):
        git("commit", "-m", message, cwd=wt, check=False)


def branch_patch(wt: str, base: str) -> bytes:
    """Everything committed on this branch since it left origin/base, as bytes `git apply` takes on any machine:
    binary files included, line ends and encodings untouched."""
    return git_bytes("-c", "core.quotePath=false", "diff", *_PATCH_FORMAT, f"origin/{base}...HEAD", cwd=wt)


def readable(patch: bytes) -> str:
    """A patch as a person or a model reads it: the same lines, minus the encoded contents of binary files.
    Lines of a file always start with a space, + or -, so no file content can pass for a header here."""
    out: list[str] = []
    hidden = False
    for line in patch.decode("utf-8", "replace").split("\n"):
        if line.startswith("diff --git "):
            hidden = False
        if line == "GIT binary patch":
            hidden = True
            out.append("Binary file (contents not shown)")
        elif not hidden:
            out.append(line)
    return "\n".join(out)


def _path_of(block: list[str]) -> str | None:
    """The path a file block of a diff ends up at."""
    for line in block:
        if line.startswith("rename to "):
            return line[len("rename to "):]
    for line in block:
        if line.startswith("+++ b/"):
            return line[len("+++ b/"):]
    for line in block:
        if line.startswith("--- a/"):
            return line[len("--- a/"):]
    rest = block[0][len("diff --git a/"):]
    half = (len(rest) - 3) // 2                     # "P b/P": the same path twice
    return rest[:half] if rest[half:half + 3] == " b/" and rest[:half] == rest[half + 3:] else None


def _blocks(text: str) -> list[list[str]]:
    out: list[list[str]] = []
    for line in text.split("\n"):
        if line.startswith("diff --git a/"):
            out.append([line])
        elif out:
            out[-1].append(line)
    return out


def changed_blobs(patch: bytes) -> dict[str, str] | None:
    """Each file a patch changes, with the blob it leaves there ("deleted" for a removed file): what git, and
    GitHub's compare, say of the same change, binary files included. None when the patch does not name every
    blob (a file only renamed, or a patch made without --full-index)."""
    out: dict[str, str] = {}
    for block in _blocks(patch.decode("utf-8", "replace")):
        path = _path_of(block)
        index = next((x.split()[1] for x in block if x.startswith("index ") and ".." in x), None)
        if not path or not index:
            return None
        new = index.split("..")[1]
        if len(new) != 40:
            return None
        out[path] = "deleted" if set(new) == {"0"} or any(x.startswith("deleted file mode") for x in block) else new
    return out or None


def changed_lines(diff: str) -> str:
    """A diff as text, reduced to what it changes: each file's path and its added and removed lines, files in
    order. Two diffs of the same change agree on this whatever their context lines or index lines say."""
    import hashlib
    parts = []
    for block in _blocks(diff):
        lines = [x for x in block if x[:1] in ("+", "-") and not x.startswith(("+++ ", "--- "))]
        parts.append((_path_of(block) or block[0], lines))
    return hashlib.sha256(json.dumps(sorted(parts)).encode()).hexdigest()


def encode_patch(patch: bytes) -> str:
    """A patch as text that travels in JSON and sits in a database column."""
    return base64.b64encode(zlib.compress(patch, 6)).decode("ascii")


def decode_patch(text: str) -> bytes:
    """The bytes back from encode_patch(). ValueError for anything else, or for more than PATCH_UNPACKED_LIMIT."""
    try:
        unpacker = zlib.decompressobj()
        patch = unpacker.decompress(base64.b64decode(text, validate=True), PATCH_UNPACKED_LIMIT)
        if unpacker.unconsumed_tail or not unpacker.eof:
            raise ValueError("it is cut short or unpacks to more than a merge request may carry")
    except (binascii.Error, zlib.error, ValueError) as exc:
        raise ValueError(f"this is not a patch the hub can read: {exc}") from exc
    return patch


def cherry_pick(wt: str, sha: str) -> tuple[bool, str]:
    """Apply a commit (-x records its origin). Returns (clean, output); on conflict the pick is left in progress."""
    git("fetch", "origin", cwd=wt, check=False)
    p = subprocess.run(["git", "cherry-pick", "-x", "--mainline", "1", sha] if _is_merge(wt, sha)  # noqa: S603, S607 # nosec B603 B607
                       else ["git", "cherry-pick", "-x", sha], cwd=wt, capture_output=True, encoding="utf-8",
                       errors="replace", check=False)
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
