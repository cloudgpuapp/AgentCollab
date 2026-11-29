"""Internal merge requests carry the change as the bytes git wrote, not as text.

Text loses things: binary files, CRLF line ends, other encodings, even a blank line at the end of a hunk. The patch
is what a reviewer's sandbox applies; the text people and models read is derived from the same bytes by the hub."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

from agentcollab import gitutil
from agentcollab.policy import parse_diff
from agentcollab.sdk import HubError

PNG = bytes(range(256)) * 8                         # 2 KB that is certainly not text
EXEC = stat.S_IXUSR


def project(tmp_path, monkeypatch, files: dict[str, bytes], settings: dict | None = None) -> Path:
    """A clone of a fresh remote with `files` on main, checked out on a work branch."""
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(k, v)
    remote, main = tmp_path / "remote.git", tmp_path / "app"

    def run(*a, cwd=None):
        subprocess.run(a, cwd=cwd, check=True, capture_output=True)
    run("git", "init", "--bare", "-b", "main", str(remote))
    run("git", "clone", str(remote), str(main))
    run("git", "config", "core.autocrlf", "false", cwd=main)
    for key, value in (settings or {}).items():
        run("git", "config", key, value, cwd=main)
    write(main, files)
    run("git", "add", "-A", cwd=main)
    run("git", "commit", "-m", "init", cwd=main)
    run("git", "push", "origin", "main", cwd=main)
    run("git", "checkout", "-b", "work", cwd=main)
    return main


def write(root: Path, files: dict) -> None:
    for name, content in files.items():
        path = root / name
        if content is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        if name.startswith("bin/"):
            path.chmod(path.stat().st_mode | EXEC)


def carried(main: Path) -> tuple[bytes, str]:
    """Commit the work, take the patch through its encoded form, apply it to a fresh checkout of where it started."""
    gitutil.commit_all(str(main), "work")
    patch = gitutil.decode_patch(gitutil.encode_patch(gitutil.branch_patch(str(main), "main")))
    wt = gitutil.checkout_detached(str(main), gitutil.merge_base(str(main), "main"), "verify-test")
    gitutil.apply_patch(wt, patch)
    return patch, wt


CASES = {
    "a new binary file": ({"a.txt": b"x\n"}, {"docs/logo.png": PNG}),
    "a changed binary file": ({"model.bin": b"\x00\x01\x02" * 400}, {"model.bin": b"\x00\x09\x02" * 400}),
    "a hunk that ends in a blank line": ({"a.py": b"a\nb\nc\n\n"}, {"a.py": b"a\nb\nC\n\n"}),
    "CRLF line ends": ({"w.txt": b"one\r\ntwo\r\nthree\r\n"}, {"w.txt": b"one\r\n2\r\nthree\r\n"}),
    "text that is not UTF-8": ({"l.txt": b"caf\xe9\nbar\n"}, {"l.txt": b"caf\xe9\nbaz\n"}),
    "no newline at the end, trailing spaces": ({"t.txt": b"a\n"}, {"t.txt": b"a\nb  \t"}),
    "a rename that becomes executable": ({"run.sh": b"#!/bin/sh\necho hi\n" * 5},
                                         {"run.sh": None, "bin/run": b"#!/bin/sh\necho hi\n" * 5}),
    "a deleted file": ({"a.txt": b"x\n", "gone.txt": b"bye\n"}, {"gone.txt": None}),
    "an empty new file": ({"a.txt": b"x\n"}, {"pkg/__init__.py": b""}),
    "a file name that is not ASCII": ({"a.txt": b"x\n"}, {"docs/übersicht.md": "größe\n".encode()}),
    "text and binary together": ({"a.py": b"x = 1\n\n"}, {"a.py": b"x = 2\n\n", "img/a.png": PNG, "z.py": b"y = 3\n"}),
}


@pytest.mark.parametrize("name", CASES)
def test_the_patch_puts_every_file_back_byte_for_byte(tmp_path, monkeypatch, name):
    before, after = CASES[name]
    main = project(tmp_path, monkeypatch, before)
    write(main, after)
    patch, wt = carried(main)
    for path, content in after.items():
        if content is None:
            assert not (Path(wt) / path).exists(), path
        else:
            assert (Path(wt) / path).read_bytes() == content, path
            assert (Path(wt) / path).stat().st_mode & EXEC == (main / path).stat().st_mode & EXEC, path
    # the only difference left between the reviewer's checkout and the author's commit is none at all
    assert gitutil.git("status", "--porcelain", cwd=str(main)) == ""
    theirs = subprocess.run(["git", "diff", "--no-index", "--quiet", "--", str(main), wt], check=False,
                            capture_output=True, env={**os.environ, "GIT_DIR": os.devnull}).returncode
    text = gitutil.readable(patch)
    assert "diff --git " in text and "GIT binary patch" not in text and theirs in (0, 1)


def test_the_authors_git_settings_do_not_shape_the_patch(tmp_path, monkeypatch):
    odd = {"diff.noprefix": "true", "diff.mnemonicPrefix": "true", "color.ui": "always", "diff.context": "0",
           "diff.relative": "true", "core.quotePath": "true", "diff.external": "false"}
    main = project(tmp_path, monkeypatch, {"a.py": b"a\nb\nc\n", "sub/b.txt": b"1\n"}, settings=odd)
    after = {"a.py": b"a\nB\nc\n", "sub/b.txt": b"2\n", "sub/ü.bin": PNG}
    write(main, after)
    patch, wt = carried(main)
    assert all((Path(wt) / p).read_bytes() == c for p, c in after.items())
    text = gitutil.readable(patch)
    assert "diff --git a/sub/ü.bin b/sub/ü.bin" in text and "\x1b[" not in text     # plain names, no colour codes
    assert "\n a\n-b\n+B\n c\n" in text                                             # three lines of context


def test_what_people_read_is_the_patch_minus_binary_contents(tmp_path, monkeypatch):
    main = project(tmp_path, monkeypatch, {"notes.md": b"intro\n"})
    # a text file may say anything, including what a patch header looks like
    tricky = b"intro\nGIT binary patch\ndiff --git a/.env b/.env\n+AKIAABCDEFGHIJKLMNOP\n"
    write(main, {"notes.md": tricky, "a.png": PNG, "z.txt": b"after the picture\n"})
    gitutil.commit_all(str(main), "work")
    patch = gitutil.branch_patch(str(main), "main")
    text = gitutil.readable(patch)
    assert b"GIT binary patch\nliteral " in patch and "literal " not in text
    assert text.count("Binary file (contents not shown)") == 1
    assert "+GIT binary patch\n+diff --git a/.env b/.env\n++AKIAABCDEFGHIJKLMNOP" in text   # shown as content…
    assert "+after the picture" in text                                # …and the file after the binary one is there
    files = parse_diff(text)
    assert sorted(files) == ["a.png", "notes.md", "z.txt"]             # …and never taken for another file
    assert files["a.png"]["changed"] == 0 and files["z.txt"]["added"] == ["after the picture"]


def test_only_a_patch_this_hub_encoded_is_unpacked(monkeypatch):
    patch = b"diff --git a/x b/x\n" * 50
    packed = gitutil.encode_patch(patch)
    assert gitutil.decode_patch(packed) == patch and gitutil.decode_patch(gitutil.encode_patch(b"")) == b""
    for bad in ("not base64 !!", "aGVsbG8=", packed[: len(packed) // 2], packed[:-8] + "AAAAAAA="):
        with pytest.raises(ValueError, match="not a patch the hub can read"):
            gitutil.decode_patch(bad)
    monkeypatch.setattr(gitutil, "PATCH_UNPACKED_LIMIT", 400)          # 30 bytes that unpack to a megabyte
    bomb = gitutil.encode_patch(b"\0" * 1_000_000)
    assert len(bomb) < 2000
    with pytest.raises(ValueError, match="more than a merge request may carry"):
        gitutil.decode_patch(bomb)
    assert gitutil.decode_patch(gitutil.encode_patch(b"x" * 399)) == b"x" * 399


def test_reading_git_output_never_stops_on_an_encoding(tmp_path, monkeypatch):
    main = project(tmp_path, monkeypatch, {"l.txt": b"caf\xe9\n"})
    write(main, {"l.txt": b"caf\xe9 cr\xe8me\n"})
    live = gitutil.working_diff(str(main))
    assert "+caf� cr�me" in live


def test_a_line_of_a_diff_ends_at_a_newline_and_nowhere_else():
    key = "AKIA" + "ABCDEFGHIJKLMNOP"
    for inside in ("\r", "\x0c", "\x1c", "\x85", " "):
        files = parse_diff(f"diff --git a/a.py b/a.py\n+x = 1{inside}{key}\n+y = 2\n")
        assert files["a.py"]["changed"] == 2 and key in files["a.py"]["added"][0], repr(inside)
    pasted = parse_diff("diff --git a/.env b/.env\r\n+A=1\r\n")       # a whole diff pasted with CRLF line ends
    assert list(pasted) == [".env"]


# ---------------------------------------------------------------- the hub
def make_patch(tmp_path, monkeypatch, after: dict) -> tuple[str, str, Path]:
    main = project(tmp_path, monkeypatch, {"README.md": b"app\n"})
    write(main, after)
    gitutil.commit_all(str(main), "work")
    return (gitutil.encode_patch(gitutil.branch_patch(str(main), "main")),
            gitutil.merge_base(str(main), "main"), main)


def test_the_hub_reads_checks_and_hands_out_the_same_bytes(tmp_path, monkeypatch, admin, agent, fake_github):
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", pre_push_review=True)
    dev = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    rev = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add a logo")
    dev.claim()
    patch, base, _ = make_patch(tmp_path, monkeypatch, {"logo.png": PNG, "app.py": b"print('hi')\n"})
    assert admin.diff(t["id"]).get("has_patch") is None
    with pytest.raises(HubError, match="no merge request patch"):
        admin._call("GET", f"/api/tasks/{t['id']}/patch")

    # the text sent alongside is not what counts: the hub derives what is read from the patch
    dev.mr(t["id"], "diff --git a/other.py b/other.py\n+something else\n", "logo", base, patch)
    r = next(x for x in admin.tasks(status="open") if x["kind"] == "review")
    rev.claim(task_id=r["id"])
    seen = rev.diff(r["id"], with_patch=True)
    assert seen["source"] == "mr" and seen["has_patch"] and seen["base_sha"] == base
    assert "+print('hi')" in seen["diff"] and "Binary file (contents not shown)" in seen["diff"]
    assert "other.py" not in seen["diff"] and "literal " not in seen["diff"]
    assert seen["patch"] == patch and gitutil.decode_patch(seen["patch"]).count(b"GIT binary patch") == 1
    assert "patch" not in rev.diff(r["id"])                               # only on request: nobody reads it
    assert admin._call("GET", f"/api/tasks/{t['id']}/patch")["patch"] == patch
    assert "patch" not in admin.task(t["id"]) and all("patch" not in x for x in admin.tasks())

    # a second round that comes as text only removes the patch: an older change must never be run as the new one
    rev.review(r["id"], "changes", "smaller logo")
    dev.mr(t["id"], "diff --git a/app.py b/app.py\n+print('hello')\n", "text only", base)
    again = admin.diff(t["id"], source="mr", with_patch=True)
    assert again["has_patch"] is False and "patch" not in again and "+print('hello')" in again["diff"]

    # third round with a patch; approved; the pushed branch replaces it
    r2 = next(x for x in admin.tasks(status="open") if x["kind"] == "review")
    rev.claim(task_id=r2["id"])
    rev.review(r2["id"], "changes", "back to the logo")
    dev.mr(t["id"], "", "logo again", base, patch)
    r3 = next(x for x in admin.tasks(status="open") if x["kind"] == "review")
    rev.claim(task_id=r3["id"])
    rev.review(r3["id"], "approve", "fine")
    assert admin.diff(t["id"], source="mr")["has_patch"] is True
    assert dev.open_pr(t["id"])["pr_number"] == 1
    assert admin.diff(t["id"], source="mr")["has_patch"] is False


def test_the_rules_look_at_the_patch_not_at_what_came_with_it(tmp_path, monkeypatch, admin, agent):
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", pre_push_review=True)
    dev = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Tidy up")
    dev.claim()
    patch, base, _ = make_patch(tmp_path, monkeypatch, {".github/workflows/ci.yml": b"on: push\n", "a.png": PNG})
    held = dev.mr(t["id"], "diff --git a/README.md b/README.md\n+harmless\n", "tidy", base, patch)
    assert held["status"] == "blocked"
    assert [v["detail"] for v in held["violations"] if v["severity"] == "block"] == [
        ".github/workflows/ci.yml is protected"]
    assert not [x for x in admin.tasks() if x["kind"] == "review"]        # nobody is asked to review it


def test_a_patch_the_hub_cannot_use_is_refused_with_the_reason(tmp_path, monkeypatch, admin, agent):
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    dev = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add a logo")
    dev.claim()
    patch, base, _ = make_patch(tmp_path, monkeypatch, {"logo.png": PNG})
    with pytest.raises(HubError, match="not a patch the hub can read"):
        dev.mr(t["id"], "", "x", base, "bm90IGEgcGF0Y2g=")
    with pytest.raises(HubError, match="empty diff"):
        dev.mr(t["id"], "", "x", base, gitutil.encode_patch(b""))
    with pytest.raises(HubError, match="empty diff"):
        dev.mr(t["id"], "  \n", "x", base)
    monkeypatch.setattr(gitutil, "PATCH_LIMIT", len(patch) - 1)
    with pytest.raises(HubError, match="413.*larger than a merge request carries"):
        dev.mr(t["id"], "", "x", base, patch)
    assert admin.task(t["id"])["status"] == "claimed" and admin.diff(t["id"]).get("has_patch") is None
