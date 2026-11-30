"""Skills: instructions a team's agents load when the work calls for them.

A skill is a folder with a SKILL.md (front matter with `name` and `description`, then the instructions) and,
often, files it refers to: the layout skills.sh and the agent CLIs share. On the hub a skill is a project document
of kind `skill`: one text, the SKILL.md followed by its other text files, each under a marker line. A person's
own upload counts at once; an agent's needs a person's approval, like any document. Every brief lists the
approved skills, an agent loads one by name, and a worker lays them out in each task's worktree.

Fetching a skill (from GitHub or a folder) happens on the machine of the person who runs `agentcollab skill add`,
never on the hub; nothing in a skill is run while it is fetched, uploaded or laid out."""

from __future__ import annotations

import posixpath
import re
import shutil
from pathlib import Path
from urllib.parse import quote

import httpx

MAX_FILES = 200             # files in one skill, its SKILL.md included
MAX_FILE = 100_000          # bytes of one file
MAX_TOTAL = 1_000_000       # characters of a whole skill
MARK = "--- agentcollab-skill-file: {} ---"
MARK_RE = re.compile(r"^--- agentcollab-skill-file: (.+?) ---[ \t]*\n?", re.M)
ROOT_FOLDERS = ("references", "scripts", "assets", "examples", "templates", "resources")
API, RAW = "https://api.github.com", "https://raw.githubusercontent.com"


class SkillError(ValueError):
    """Something that is not a skill, or one this hub does not take; the message says which and why."""


def front_matter(text: str) -> tuple[dict[str, str], str]:
    """The `key: value` lines between the two `---` at the top of a SKILL.md, and the text after them. Enough of
    YAML for what skills use there: plain and quoted values, and a value that runs on over indented lines."""
    lines = text.lstrip("﻿").splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, text
    meta: dict[str, str] = {}
    key = None
    for line in lines[1:end]:
        top = re.match(r"^([A-Za-z0-9_-]+):(.*)$", line)
        if top:
            key, value = top.group(1), top.group(2).strip()
            if re.fullmatch(r"[>|][+-]?", value):       # the value follows, on the indented lines below
                value = ""
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            meta[key] = value
        elif key and line[:1] in (" ", "\t") and line.strip():
            meta[key] = f"{meta[key]} {line.strip()}".strip()
    return meta, "\n".join(lines[end + 1:])


def safe_path(path: str) -> str:
    """A file's place inside its skill's folder, or SkillError: nothing absolute, nothing that climbs out."""
    p = posixpath.normpath(str(path).strip().replace("\\", "/"))
    climbs = p.startswith(("/", "..")) or "/../" in f"/{p}/" or p == "."
    if climbs or len(p) > 200 or not re.fullmatch(r"[A-Za-z0-9 _.,+@()\[\]/-]+", p):   # no drive letters either
        raise SkillError(f"a skill's file cannot be at {path!r}")
    return p


def slug(name: str) -> str:
    """The folder a skill is laid out in: its name, as a file name any system takes."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:64] or "skill"


def bundle(files: dict[str, str]) -> str:
    """One text for a skill: its SKILL.md, then each other file under a line that names it."""
    if "SKILL.md" not in files:
        raise SkillError("a skill needs a SKILL.md")
    parts = [files["SKILL.md"].rstrip("\n") + "\n"]
    for path in sorted(p for p in files if p != "SKILL.md"):
        if MARK_RE.search(files[path]):
            raise SkillError(f"{path} contains a line this hub uses to tell a skill's files apart")
        parts.append(MARK.format(safe_path(path)) + "\n" + files[path].rstrip("\n") + "\n")
    return "\n".join(parts)


def unbundle(text: str) -> list[tuple[str, str]]:
    """A skill's files from its one text: SKILL.md first."""
    pieces = MARK_RE.split(text)
    files = [("SKILL.md", pieces[0].rstrip("\n") + "\n")]
    for path, body in zip(pieces[1::2], pieces[2::2]):   # noqa: B905  split gives a path and a body each time
        files.append((safe_path(path), body.rstrip("\n") + "\n"))
    return files


def check(text: str) -> dict:
    """What a text has to be to count as a skill here. Returns its name, description and files."""
    if len(text) > MAX_TOTAL:
        raise SkillError(f"a skill is at most {MAX_TOTAL:,} characters with all its files; this one has {len(text):,}")
    files = unbundle(text)
    if len(files) > MAX_FILES:
        raise SkillError(f"a skill has at most {MAX_FILES} files; this one has {len(files)}")
    seen = [p for p, _ in files]
    if len(set(seen)) != len(seen):
        raise SkillError("a skill cannot have two files at the same place")
    meta, body = front_matter(files[0][1])
    name, description = meta.get("name", "").strip(), meta.get("description", "").strip()
    if not name or not description:
        raise SkillError("a skill starts with front matter that gives it a `name` and a `description` "
                         "(--- / name: … / description: … / ---)")
    if len(name) > 64 or len(description) > 1024 or "\n" in name:
        raise SkillError("a skill's name is at most 64 characters and its description at most 1024")
    if not body.strip():
        raise SkillError("a skill needs instructions after its front matter")
    return {"name": name, "description": description, "files": seen, "chars": len(text)}


def lay_out(root: Path, skills: list[dict], text_of=None) -> list[str]:
    """Write the skills (each {name, id, version}, with its `text` or fetched by `text_of(skill)` when its
    folder is not up to date) as folders under `root`, as the agent CLIs expect to find them:
    <root>/<slug>/SKILL.md and its files. What is there and no longer among them is removed. Files are only
    written, never run. Returns the folder names."""
    if root.is_symlink():       # a link here could point anywhere on the machine: nothing is written through it
        raise SkillError(f"{root} is a link; skills are not laid out through one")
    root.mkdir(parents=True, exist_ok=True)
    kept = []
    for s in skills:
        folder = root / slug(s["name"])
        if folder.is_symlink():
            folder.unlink()
        stamp = folder / ".version"
        want = f"{s.get('id', '')}:{s.get('version', '')}"
        kept.append(folder.name)
        if stamp.exists() and stamp.read_text(encoding="utf-8") == want:
            continue
        shutil.rmtree(folder, ignore_errors=True)
        for path, body in unbundle(s["text"] if s.get("text") is not None else text_of(s)):
            target = folder / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8", newline="\n")
        stamp.write_text(want, encoding="utf-8")
    for old in root.iterdir():
        if old.is_dir() and old.name not in kept:
            shutil.rmtree(old, ignore_errors=True)
    return kept


# ---------- finding skills, on the machine of the person who adds them ----------
def _text(data: bytes) -> str | None:
    """A file's text when it is text this hub can hold: UTF-8, no NUL bytes, not too long."""
    if len(data) > MAX_FILE or b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _found(origin: str, raw: dict[str, bytes], too_big: list[str]) -> dict | None:
    """A skill from its folder's files (path -> bytes), or None when its SKILL.md is not one."""
    files: dict[str, str] = {}
    left_out = [f"{p} (over {MAX_FILE // 1000} kB)" for p in too_big]
    for path in sorted(raw, key=lambda p: (p != "SKILL.md", p)):
        text = _text(raw[path])
        try:
            if text is None or MARK_RE.search(text):
                raise SkillError("not text")
            safe_path(path)
        except SkillError:
            left_out.append(f"{path} (not a text file this hub can hold)")
            continue
        if len(files) >= MAX_FILES or sum(map(len, files.values())) + len(text) > MAX_TOTAL - 4000:
            left_out.append(f"{path} (the skill is full)")
            continue
        files[path] = text
    if "SKILL.md" not in files:
        return None
    meta, _ = front_matter(files["SKILL.md"])
    if not meta.get("name") or not meta.get("description"):
        return None
    folder = re.split(r"[/\\:]", origin.rstrip("/\\"))[-1]
    return {"name": meta["name"].strip(), "description": meta["description"].strip(), "origin": origin,
            "folder": folder, "files": files, "left_out": left_out}


def find_local(path: str) -> list[dict]:
    """The skills in a folder: the folder itself when it has a SKILL.md, else every folder below it that has."""
    start = Path(path).expanduser()
    if start.is_file():
        start = start.parent
    if not start.is_dir():
        raise SkillError(f"there is no folder {path}")
    roots = [start] if (start / "SKILL.md").is_file() else sorted(
        p.parent for p in start.rglob("SKILL.md") if ".git" not in p.parts and "node_modules" not in p.parts)
    out = []
    for root in roots[:200]:
        raw, too_big = {}, []
        real = root.resolve()
        for f in sorted(root.rglob("*")):
            rel = f.relative_to(root).as_posix()
            if not f.is_file() or f.is_symlink() or any(part.startswith(".") for part in rel.split("/")):
                continue        # hidden files are no part of a skill; a link may point anywhere
            if not f.resolve().is_relative_to(real):
                continue        # … and so may a linked folder on the way to the file
            if any((q / "SKILL.md").is_file() for q in f.parents if q != root and root in q.parents):
                continue        # a skill of its own, further down
            if f.stat().st_size > MAX_FILE:
                too_big.append(rel)
            elif len(raw) < MAX_FILES * 3:
                raw[rel] = f.read_bytes()
        found = _found(str(root), raw, too_big)
        if found:
            out.append(found)
    return out


def parse_source(source: str) -> dict:
    """owner/repo, a GitHub URL (optionally …/tree/<branch>/<folder>), or a folder on this machine."""
    s = source.strip()
    m = re.fullmatch(r"(?:https?://)?github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?(?:/tree/([^/]+)(?:/(.+?))?)?/?", s)
    if m:
        return {"kind": "github", "owner": m.group(1), "repo": m.group(2), "ref": m.group(3) or "",
                "under": (m.group(4) or "").strip("/")}
    if Path(s).expanduser().exists() or s.startswith((".", "/", "~")) or re.match(r"^[A-Za-z]:[\\/]", s):
        return {"kind": "local", "path": s}
    m = re.fullmatch(r"([\w.-]+)/([\w.-]+)", s)
    if m:
        return {"kind": "github", "owner": m.group(1), "repo": m.group(2), "ref": "", "under": ""}
    raise SkillError(f"{source!r} is not owner/repo, a GitHub URL or a folder")


def find_github(owner: str, repo: str, ref: str = "", under: str = "", only: list[str] | None = None,
                token: str = "", transport=None) -> list[dict]:
    """The skills in a GitHub repository: every folder with a SKILL.md. `only`: just the ones so named (by the
    folder or by the `name` in the front matter). Reads through GitHub's API; clones and runs nothing."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "agentcollab"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    where = f"github.com/{owner}/{repo}"

    def get(http: httpx.Client, url: str, **kw) -> httpx.Response:
        try:
            r = http.get(url, **kw)
        except httpx.HTTPError as e:
            raise SkillError(f"could not reach GitHub: {e}") from e
        if r.status_code == 404:
            raise SkillError(f"{where}: not found (a private repository needs GITHUB_TOKEN set)")
        if r.status_code in (403, 429):
            raise SkillError(f"{where}: GitHub refused ({r.status_code}); set GITHUB_TOKEN, or wait and try again")
        if r.status_code >= 400:
            raise SkillError(f"{where}: GitHub answered {r.status_code}")
        return r

    with httpx.Client(headers=headers, timeout=30, transport=transport, follow_redirects=True) as http:
        if not ref:
            ref = get(http, f"{API}/repos/{owner}/{repo}").json()["default_branch"]
        tree = get(http, f"{API}/repos/{owner}/{repo}/git/trees/{quote(ref, safe='')}",
                   params={"recursive": "1"}).json()
        if tree.get("truncated"):
            raise SkillError(f"{where} is too large to list; give the skill's own folder: "
                             f"https://github.com/{owner}/{repo}/tree/{ref}/<folder>")
        blobs = {e["path"]: int(e.get("size") or 0) for e in tree.get("tree", []) if e.get("type") == "blob"}
        inside = f"{under}/" if under else ""
        folders = sorted({posixpath.dirname(p) for p in blobs if posixpath.basename(p) == "SKILL.md"
                          and (p.startswith(inside) or posixpath.dirname(p) == under)})
        every = list(folders)
        wanted = {w.lower() for w in only or []}
        if wanted and {posixpath.basename(f).lower() for f in folders} >= wanted:
            folders = [f for f in folders if posixpath.basename(f).lower() in wanted]   # no need to read the rest

        def raw(path: str) -> bytes:
            return get(http, f"{RAW}/{owner}/{repo}/{quote(ref, safe='')}/{quote(path)}").content
        out = []
        for folder in folders[:200]:
            pre = f"{folder}/" if folder else ""
            head = raw(f"{pre}SKILL.md")
            meta, _ = front_matter(_text(head) or "")
            if wanted and not {posixpath.basename(folder).lower(), meta.get("name", "").strip().lower()} & wanted:
                continue
            files, too_big = {"SKILL.md": head}, []
            for path in sorted(blobs):
                rel = path[len(pre):]
                if not path.startswith(pre) or rel == "SKILL.md":
                    continue
                if any(f != folder and path.startswith(f"{f}/") and f.startswith(pre) for f in every):
                    continue    # a skill of its own, further down
                if any(part.startswith(".") for part in rel.split("/")):
                    continue    # hidden files are no part of a skill
                if not folder and rel.split("/")[0] not in ROOT_FOLDERS:
                    continue    # a skill at the top of a repository: not the repository's other files
                if blobs[path] > MAX_FILE:
                    too_big.append(rel)
                elif len(files) < MAX_FILES * 3:
                    files[rel] = raw(path)
            found = _found(f"{where}@{ref}" + (f":{folder}" if folder else ""), files, too_big)
            if found:
                out.append(found)
        return out
