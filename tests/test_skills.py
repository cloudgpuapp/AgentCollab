"""Skills reach every sub-agent: a skill is a project document a person approves, every brief lists the approved
ones, an agent loads one by name, a worker lays them out in each task's worktree (out of git's sight), and
`agentcollab skill add` fetches one from GitHub or a folder on the operator's machine."""

import asyncio
import functools
import json
import subprocess
import sys

import httpx
import pytest

from agentcollab import cli, skills
from agentcollab.mcp_server import build
from agentcollab.sdk import HubError
from agentcollab.skills import SkillError
from agentcollab.worker import Worker

from .conftest import ADMIN
from .test_sandbox import git_project

HX = {"HX-Request": "true"}
SKILL = """---
name: api-review
description: How this team designs and reviews an HTTP API. Use before adding or changing an endpoint.
---

# API review

1. Version every route under /v1.
2. Errors are problem+json: see references/errors.md.
"""
OTHER = """---
name: "Commit Messages"
description: >
  One line under 72 characters, then why.
  Use when you commit.
metadata:
  author: mahi
---
Write the why, not the what.
"""


def test_a_skill_is_its_skill_md_and_the_files_it_refers_to(tmp_path):
    meta, body = skills.front_matter(OTHER)
    assert meta["name"] == "Commit Messages" and body.strip() == "Write the why, not the what."
    assert meta["description"] == "One line under 72 characters, then why. Use when you commit."
    assert skills.front_matter("no front matter") == ({}, "no front matter")
    assert skills.front_matter("---\nname: x\nnever closed") == ({}, "---\nname: x\nnever closed")
    assert skills.slug("Commit Messages") == "commit-messages" and skills.slug("ünï") == "n"

    text = skills.bundle({"references/errors.md": "Use problem+json.\n", "SKILL.md": SKILL, "scripts/check.py": "x=1"})
    assert text.startswith(SKILL) and "\n--- agentcollab-skill-file: references/errors.md ---\nUse problem" in text
    assert skills.unbundle(text) == [("SKILL.md", SKILL), ("references/errors.md", "Use problem+json.\n"),
                                     ("scripts/check.py", "x=1\n")]
    assert skills.check(text) == {
        "name": "api-review", "files": ["SKILL.md", "references/errors.md", "scripts/check.py"], "chars": len(text),
        "description": "How this team designs and reviews an HTTP API. Use before adding or changing an endpoint."}
    for wrong, why in (
            ("# just a readme", "front matter that gives it a `name` and a `description`"),
            ("---\nname: x\n---\nbody", "a `name` and a `description`"),
            ("---\nname: x\ndescription: y\n---\n", "needs instructions"),
            (SKILL + "--- agentcollab-skill-file: ../../.ssh/authorized_keys ---\nkey\n", "cannot be at"),
            (SKILL + "--- agentcollab-skill-file: /etc/passwd ---\nx\n", "cannot be at"),
            (SKILL + "--- agentcollab-skill-file: C:\\Windows\\x ---\nx\n", "cannot be at"),
            (SKILL + "--- agentcollab-skill-file: a.md ---\n1\n--- agentcollab-skill-file: a.md ---\n2\n", "two files"),
            (SKILL + "".join(f"--- agentcollab-skill-file: f{i}.md ---\nx\n" for i in range(200)), "at most 200 files"),
            (SKILL + "x" * 1_000_000, "at most 1,000,000 characters"),
            (SKILL.replace("api-review", "n" * 65), "at most 64 characters")):
        with pytest.raises(SkillError, match=why):
            skills.check(wrong)
    with pytest.raises(SkillError, match="needs a SKILL.md"):
        skills.bundle({"README.md": "x"})
    with pytest.raises(SkillError, match="tell a skill's files apart"):
        skills.bundle({"SKILL.md": SKILL, "a.md": "--- agentcollab-skill-file: b.md ---\n"})

    root = tmp_path / "wt" / ".agentcollab" / "skills"
    fetched = []

    def text_of(s):
        fetched.append(s["name"])
        return text
    one = {"name": "api-review", "id": 3, "version": 1}
    assert skills.lay_out(root, [one, {"name": "Commit Messages", "id": 4, "version": 1, "text": OTHER}], text_of) == [
        "api-review", "commit-messages"]
    assert (root / "api-review" / "references" / "errors.md").read_text(encoding="utf-8") == "Use problem+json.\n"
    assert (root / "commit-messages" / "SKILL.md").read_text(encoding="utf-8") == OTHER
    skills.lay_out(root, [one], text_of)
    assert fetched == ["api-review"] and not (root / "commit-messages").exists()     # up to date: not fetched again
    (root / "api-review" / "scripts" / "check.py").write_text("tampered", encoding="utf-8")
    skills.lay_out(root, [{**one, "version": 2, "text": SKILL}])                      # a new version: laid out afresh
    assert sorted(p.name for p in (root / "api-review").iterdir()) == [".version", "SKILL.md"]
    if sys.platform != "win32":
        (tmp_path / "elsewhere").mkdir()
        (tmp_path / "link").symlink_to(tmp_path / "elsewhere")
        with pytest.raises(SkillError, match="is a link"):
            skills.lay_out(tmp_path / "link", [one], text_of)


def test_a_persons_skill_is_in_every_brief_and_an_agents_waits_for_approval(admin, agent):
    admin.create_workspace("shop", "mahi80/shop")
    admin.create_workspace("blog", "mahi80/blog")
    qwen = agent("qwen", "qwen-code", ["code"], workspace="shop")
    qwen.join("shop")
    with_file = skills.bundle({"SKILL.md": SKILL, "references/errors.md": "Use problem+json.\n"})
    got = admin.add_skill(with_file, "shop", "from our handbook")
    assert (got["skill"], got["status"], got["version"], got["files"]) == (
        "api-review", "current", 1, ["SKILL.md", "references/errors.md"])
    listed = qwen.skills()
    assert [(s["name"], s["version"], s["workspace"], s["files"]) for s in listed] == [
        ("api-review", 1, "shop", ["SKILL.md", "references/errors.md"])]
    assert listed[0]["description"].startswith("How this team designs and reviews an HTTP API.")
    brief = qwen.brief("shop")
    assert "## Skills (read one before doing the work it covers" in brief
    assert "- api-review: How this team designs and reviews an HTTP API." in brief
    assert "SKILL api-review" not in brief and "## Project documents" not in brief    # how to work, not what to build
    loaded = qwen.skill("api-review")
    assert loaded["text"] == with_file and loaded["files"] == ["SKILL.md", "references/errors.md"]
    assert qwen.skill("api-review", file="references/errors.md")["text"] == "Use problem+json.\n"   # one file of it
    with pytest.raises(HubError, match="404: the skill api-review has no file 'nope.md'"):
        qwen.skill("api-review", file="nope.md")
    assert qwen.skill("API-Review")["version"] == 1                                    # by name, however it is typed
    with pytest.raises(HubError, match="404: no approved skill 'nope' in shop"):
        qwen.skill("nope")

    # an agent may propose one; it is nobody's instructions until a person says so
    proposed = qwen.add_skill(OTHER, "shop", "what I keep being told in review")
    assert proposed["status"] == "proposed" and [s["name"] for s in admin.skills("shop")] == ["api-review"]
    ask = next(a for a in admin.approvals("pending") if a["kind"] == "artifact")
    assert "Commit Messages" in ask["action"] and ask["requester"] == "qwen"
    admin.decide(ask["id"], True)
    assert [s["name"] for s in admin.skills("shop")] == ["api-review", "Commit Messages"]
    assert qwen.skill("commit-messages")["name"] == "Commit Messages"                  # by the name of its folder too

    # kept for every project, and a project's own of the same name goes before it
    admin.add_skill(SKILL.replace("Version every route under /v1.", "Version in a header."), None)
    assert [s["workspace"] for s in admin.skills("blog")] == [None]
    assert "Version in a header" in admin.skill("api-review", "blog")["text"]
    assert "Version every route under /v1" in admin.skill("api-review", "shop")["text"]
    assert "- api-review: How this team" in admin.brief("blog")
    again = admin.add_skill(SKILL + "3. Paginate lists.\n", "shop")
    assert again["version"] == 2 and "Paginate" in qwen.skill("api-review")["text"]

    for call, why in ((lambda: admin.add_skill("# no front matter"), "front matter"),
                      (lambda: admin.add_artifact("x", "skill", "shop", text="nope"), "front matter"),
                      (lambda: admin.propose_version(got["artifact"], text=OTHER), "409: this document is the skill"),
                      (lambda: admin.add_skill(SKILL, "nowhere"), "no workspace"),
                      (lambda: admin.add_skill(SKILL + "--- agentcollab-skill-file: ../x ---\ny\n"), "cannot be at")):
        with pytest.raises(HubError, match=why):
            call()
    admin.add_artifact("notes-skill", "notes", "shop", text="x")
    with pytest.raises(HubError, match="409: a document named 'notes-skill' is there already, and it is no skill"):
        admin.add_skill(SKILL.replace("api-review", "notes-skill"), "shop")
    made = admin.add_artifact("whatever name was typed", "skill", "blog", text=OTHER)  # kept under its own name
    assert made["name"] == "Commit Messages" and made["versions"][0]["filename"] == "SKILL.md"


def test_skills_are_laid_out_in_a_tasks_worktree_and_stay_out_of_the_change(tmp_path, monkeypatch, admin, agent):
    main = git_project(tmp_path, monkeypatch, {"app.py": "a\n"})
    admin.create_workspace("app", "mahi80/app", ci_required=False, review_required=False)
    admin.add_skill(skills.bundle({"SKILL.md": SKILL, "references/errors.md": "Use problem+json.\n"}), "app")
    admin.add_skill(OTHER)
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    asked = tmp_path / "asked.txt"
    program = ("import pathlib, sys; pathlib.Path(sys.argv[2]).write_text(sys.argv[1], encoding='utf-8'); "
               "ref = pathlib.Path('.agentcollab/skills/api-review/references/errors.md'); "
               "said = ref.read_text(encoding='utf-8'); "
               "pathlib.Path('feature.py').write_text('# ' + said, encoding='utf-8'); print('done')")
    worker = Worker(client=coder, command=[sys.executable, "-c", program, "{prompt}", str(asked)], repo=str(main),
                    workspace="app", poll_wait=0, log=lambda *_: None)
    t = admin.create_task("app", "Add an endpoint", requires=["code"])
    worker.step(0)
    done = admin.task(t["id"])
    assert done["pr_number"], done["result"]
    prompt = asked.read_text(encoding="utf-8")
    assert "## Skills (read one before doing the work it covers" in prompt and "- Commit Messages: One line" in prompt
    assert ("The project's skills (listed above) are in `.agentcollab/skills/` here, a folder each with its "
            "instructions in SKILL.md: `api-review`, `commit-messages`. Read a skill before") in prompt

    wt = main.parent / ".app-worktrees" / done["branch"].replace("/", "__")
    assert (wt / ".agentcollab" / "skills" / "api-review" / "SKILL.md").read_text(encoding="utf-8") == SKILL
    assert (wt / "feature.py").read_text(encoding="utf-8") == "# Use problem+json.\n"       # the agent could read it

    def git(*a):
        return subprocess.run(["git", *a], cwd=wt, check=True, capture_output=True, text=True).stdout
    assert git("show", "--name-only", "--format=", "HEAD").split() == ["feature.py"]         # the change: only its own
    assert git("status", "--porcelain") == ""                                                # nothing left to add
    assert "/.agentcollab/" in (main / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines()
    assert ".agentcollab" not in admin.diff(t["id"])["diff"]


def github(files: dict[str, bytes | str], truncated=False, status=200):
    """A GitHub that has one repository, vercel-labs/agent-skills, with these files on its main branch."""
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.url.host, req.url.path, req.headers.get("authorization", "")))
        if status != 200:
            return httpx.Response(status, json={"message": "no"})
        if req.url.path == "/repos/vercel-labs/agent-skills":
            return httpx.Response(200, json={"default_branch": "main"})
        if req.url.path == "/repos/vercel-labs/agent-skills/git/trees/main":
            return httpx.Response(200, json={"truncated": truncated, "tree": [
                {"path": p, "type": "blob", "size": len(c)} for p, c in files.items()] + [
                {"path": "skills", "type": "tree"}]})
        if req.url.host == "raw.githubusercontent.com":
            path = req.url.path.removeprefix("/vercel-labs/agent-skills/main/")
            if path in files:
                c = files[path]
                return httpx.Response(200, content=c if isinstance(c, bytes) else c.encode())
        return httpx.Response(404, json={"message": "Not Found"})
    return httpx.MockTransport(handler), seen


REPO = {"README.md": "# skills", "skills/api-review/SKILL.md": SKILL,
        "skills/api-review/references/errors.md": "Use problem+json.\n",
        "skills/api-review/assets/logo.png": b"\x89PNG\x00\x00", "skills/api-review/.env": "SECRET=1",
        "skills/api-review/big.md": "x" * 100_001, "skills/api-review/nested/SKILL.md": OTHER,
        "skills/api-review/nested/more.md": "more", "skills/commits/SKILL.md": OTHER,
        "skills/broken/SKILL.md": "# no front matter"}


def test_skills_are_found_on_github_without_running_or_cloning_anything():
    for source, parsed in (
            ("vercel-labs/agent-skills", ("github", "vercel-labs", "agent-skills", "", "")),
            ("https://github.com/vercel-labs/agent-skills.git", ("github", "vercel-labs", "agent-skills", "", "")),
            ("github.com/vercel-labs/agent-skills/tree/v2/skills/api-review/",
             ("github", "vercel-labs", "agent-skills", "v2", "skills/api-review"))):
        got = skills.parse_source(source)
        assert (got["kind"], got["owner"], got["repo"], got["ref"], got["under"]) == parsed
    assert skills.parse_source("./my-skills") == {"kind": "local", "path": "./my-skills"}
    with pytest.raises(SkillError, match="is not owner/repo, a GitHub URL or a folder"):
        skills.parse_source("just words here")

    transport, seen = github(REPO)
    found = skills.find_github("vercel-labs", "agent-skills", transport=transport, token="ghp_x")
    assert [(f["name"], f["folder"], f["origin"]) for f in found] == [
        ("api-review", "api-review", "github.com/vercel-labs/agent-skills@main:skills/api-review"),
        ("Commit Messages", "nested", "github.com/vercel-labs/agent-skills@main:skills/api-review/nested"),
        ("Commit Messages", "commits", "github.com/vercel-labs/agent-skills@main:skills/commits")]
    review = found[0]
    assert list(review["files"]) == ["SKILL.md", "references/errors.md"]             # its own text files, no more
    assert review["left_out"] == ["big.md (over 100 kB)", "assets/logo.png (not a text file this hub can hold)"]
    assert list(found[1]["files"]) == ["SKILL.md", "more.md"]
    assert all(auth == "Bearer ghp_x" for _, _, auth in seen)
    assert not [p for _, p, _ in seen if p.endswith((".env", "README.md"))]          # hidden and unrelated: not read

    transport, seen = github(REPO)
    only = skills.find_github("vercel-labs", "agent-skills", "main", only=["Commits"], transport=transport)
    assert [f["folder"] for f in only] == ["commits"]
    assert [p for h, p, _ in seen if h == "raw.githubusercontent.com"] == [
        "/vercel-labs/agent-skills/main/skills/commits/SKILL.md"]      # named by its folder: nothing else is read
    by_name = skills.find_github("vercel-labs", "agent-skills", only=["commit messages"], transport=github(REPO)[0])
    assert [f["folder"] for f in by_name] == ["nested", "commits"]                    # … or by the name at its top
    under = skills.find_github("vercel-labs", "agent-skills", "main", "skills/commits", transport=github(REPO)[0])
    assert [f["folder"] for f in under] == ["commits"]
    top = skills.find_github("vercel-labs", "agent-skills", transport=github({
        "SKILL.md": SKILL, "README.md": "x", "src/app.py": "x", "references/errors.md": "e"})[0])
    assert list(top[0]["files"]) == ["SKILL.md", "references/errors.md"] and top[0]["origin"].endswith("@main")

    for kw, why in (({"status": 404}, "not found \\(a private repository needs GITHUB_TOKEN set\\)"),
                    ({"status": 403}, "GitHub refused \\(403\\); set GITHUB_TOKEN"),
                    ({"status": 500}, "GitHub answered 500"), ({"truncated": True}, "too large to list")):
        with pytest.raises(SkillError, match=why):
            skills.find_github("vercel-labs", "agent-skills", transport=github(REPO, **kw)[0])


def test_adding_a_skill_from_the_command_line(admin, hub, tmp_path, monkeypatch, capsys):
    admin.create_workspace("shop", "mahi80/shop")
    folder = tmp_path / "our skills"
    for path, content in REPO.items():
        f = folder / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(content if isinstance(content, bytes) else content.encode())
    run = ["--url", hub, "--token", ADMIN, "skill"]

    def said():
        return capsys.readouterr().out
    cli.main(run + ["list", "--workspace", "shop"])
    assert "no skills for shop yet: agentcollab skill add OWNER/REPO --skill NAME --workspace shop" in said()
    cli.main(run + ["add", str(folder)])
    out = said()
    assert out.count("Commit Messages") == 2 and "api-review" in out and "3 skills there: name the ones" in out
    assert admin.skills("shop") == []                                # several and none named: nothing is added

    answers = iter(["n", "y"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    cli.main(run + ["add", str(folder), "--skill", "api-review", "--workspace", "shop", "--show"])
    out = said()
    assert "files: SKILL.md, references/errors.md (" in out and "1. Version every route under /v1." in out
    assert "left out big.md (over 100 kB)" in out.replace("\x1b[33m", "").replace("\x1b[0m", "")
    assert "not added (answer y, or pass --yes)" in out and admin.skills("shop") == []
    cli.main(run + ["add", str(folder / "skills" / "api-review"), "--workspace", "shop"])
    assert "agents of shop see it in their brief from now on" in said()
    assert admin.skills("shop")[0]["files"] == ["SKILL.md", "references/errors.md"]
    assert admin.artifacts("shop")[0]["versions"][0]["summary"].startswith("from ")

    if sys.platform != "win32":       # a link in a skill's folder is not followed out of it: not a file, not a folder
        secrets = tmp_path / "home" / "keys"
        secrets.mkdir(parents=True)
        (secrets / "id.txt").write_text("PRIVATE", encoding="utf-8")
        mine = folder / "skills" / "api-review"
        (mine / "linked").symlink_to(secrets, target_is_directory=True)
        (mine / "one.txt").symlink_to(secrets / "id.txt")
        found = skills.find_local(str(mine))
        assert list(found[0]["files"]) == ["SKILL.md", "references/errors.md"]
        assert "PRIVATE" not in skills.bundle(found[0]["files"])

    transport, _ = github(REPO)
    monkeypatch.setattr(skills, "find_github", functools.partial(skills.find_github, transport=transport))
    cli.main(run + ["add", "vercel-labs/agent-skills", "--list"])
    assert "github.com/vercel-labs/agent-skills@main:skills/commits" in said()
    cli.main(run + ["add", "vercel-labs/agent-skills", "--skill", "commits", "--yes"])        # for every project
    assert "agents of every project see it in their brief from now on" in said()
    cli.main(run + ["list", "--workspace", "shop"])
    out = said()
    assert "api-review" in out and "Commit Messages" in out and "every project, 1 file" in out
    cli.main(run + ["show", "commit messages"])
    assert "Write the why, not the what." in said()
    cli.main(run + ["show", "api-review", "--workspace", "shop", "--file", "references/errors.md"])
    assert said() == "Use problem+json.\n\n"
    for argv, why in ((["add", "vercel-labs/agent-skills", "--skill", "nope"], "no skill found in .* named nope"),
                      (["add", str(tmp_path / "missing")], "there is no folder"), (["show"], "which skill"),
                      (["add"], "from where"), (["add", "not a source at all"], "is not owner/repo")):
        with pytest.raises(SystemExit, match=why):
            cli.main(run + argv)


def test_skills_as_mcp_tools_and_in_the_web_ui(admin, agent, hub):
    admin.create_workspace("shop", "mahi80/shop")
    admin.add_skill(skills.bundle({"SKILL.md": SKILL, "references/errors.md": "Use problem+json.\n"}), "shop")
    qwen = agent("qwen", "qwen-code", workspace="shop")
    server = build(qwen)

    async def tools():
        async def call(tool, **args):
            res = await server.call_tool(tool, args)
            if isinstance(res, tuple):
                res = res[0]
            return getattr(res, "content", res)[0].text
        assert {"list_skills", "get_skill"} <= {t.name for t in await server.list_tools()}
        assert json.loads(await call("list_skills"))[0]["name"] == "api-review"
        assert (await call("get_skill", name="api-review")) == (
            SKILL + "\n\n---\nThis skill has 1 more file; load one with get_skill(name, file=…):\n"
                    "- references/errors.md")                                         # the SKILL.md, not the lot
        assert (await call("get_skill", name="api-review", file="references/errors.md")) == "Use problem+json.\n"
        assert "error: 404" in await call("get_skill", name="nope")
    asyncio.run(tools())

    c = httpx.Client(base_url=hub, follow_redirects=False)
    assert c.post("/ui/login", data={"token": ADMIN}).status_code == 303
    form = c.get("/ui/modal/upload-doc?room=shop").text
    assert "<option>skill</option>" in form and "🧩 A skill is a SKILL.md" in form
    r = c.post("/ui/docs?room=shop", headers=HX, data={"name": "typed name", "kind": "skill"},
               files={"file": ("SKILL.md", OTHER.encode(), "text/markdown")})
    assert "Added" in r.text and [s["name"] for s in admin.skills("shop")] == ["api-review", "Commit Messages"]
    r = c.post("/ui/docs?room=shop", headers=HX, data={"name": "x", "kind": "skill"},
               files={"file": ("notes.md", b"# not a skill", "text/markdown")})
    assert "front matter" in r.text
    docs = c.get("/ui/panel/docs?room=shop").text
    assert "🧩 api-review" in docs and '<span class="pill">skill</span>' in docs
