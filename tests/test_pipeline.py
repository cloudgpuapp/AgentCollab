"""Capability routing, multi-project instances, and the GitHub PR → review → CI → merge pipeline."""

import hashlib
import hmac
import json
import subprocess
import sys

import httpx
import pytest

from agentcollab.sdk import Client, HubError
from agentcollab.worker import Worker

from .conftest import WEBHOOK_SECRET


def hook(hub, event, payload, secret=WEBHOOK_SECRET):
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return httpx.post(f"{hub}/api/github/webhook", content=body,
                      headers={"X-GitHub-Event": event, "X-Hub-Signature-256": sig})


def suite(repo, branch, conclusion, sha="abc12345"):
    return {"action": "completed", "repository": {"full_name": repo},
            "check_suite": {"head_branch": branch, "head_sha": sha, "conclusion": conclusion,
                            "html_url": f"https://github.com/{repo}/actions/1"}}


def test_runtime_vendor_surface_and_capability_routing(admin, agent):
    desk = agent("claude-desktop", "claude-desktop", ["plan", "review"])
    codex = agent("codex", "codex-cli", ["code"])
    roster = {a["name"]: a for a in admin.agents()}
    assert (roster["claude-desktop"]["vendor"], roster["claude-desktop"]["surface"]) == ("anthropic", "desktop")
    assert (roster["codex"]["vendor"], roster["codex"]["surface"]) == ("openai", "terminal")
    for c in (desk, codex):
        c.join("general")
    t = admin.create_task("general", "Implement parser", requires=["code"])
    assert desk.claim() is None                       # desktop planner lacks 'code'
    with pytest.raises(HubError, match="needs capabilities"):
        desk.claim(task_id=t["id"])
    assert codex.claim()["id"] == t["id"]


def test_multiple_projects_each_instance_stays_in_its_own(hub, admin, agent):
    admin.create_workspace("siemens-rag", "mahi80/siemens-rag")
    admin.create_workspace("agentcollab", "mahi80/AgentCollab")
    token = admin.register("claude-code", "claude-code", ["code"],
                           workspaces=["siemens-rag", "agentcollab"])["token"]
    # the same agent, started in two repos + once with no repo (e.g. a desktop chat)
    in_rag = Client(hub, token, workspace="siemens-rag", instance="tab-rag")
    in_ac = Client(hub, token, workspace="agentcollab", instance="tab-ac")
    roaming = Client(hub, token, instance="desk")
    assert set(in_rag.me()["rooms"]) >= {"siemens-rag", "agentcollab"}  # joined both project rooms

    t_rag = admin.create_task("siemens-rag", "Tune retriever")     # room → workspace inferred
    t_ac = admin.create_task("agentcollab", "Add webhook docs")
    assert t_rag["workspace"] == "siemens-rag"
    assert in_ac.claim()["id"] == t_ac["id"]
    assert in_ac.claim() is None                     # won't take the other project's task
    got = in_rag.claim()
    assert got["id"] == t_rag["id"] and got["branch"].startswith(f"agent/claude-code/t{t_rag['id']}-")

    admin.say("siemens-rag", "@claude-code reindex please")
    assert [m["room"] for m in in_rag.inbox()] == ["siemens-rag"]
    assert in_ac.inbox() == []                       # the other instance stays quiet
    assert len(roaming.inbox()) == 1                 # an unscoped instance sees everything

    sess = {s["instance"]: s["workspace"] for s in admin.sessions()}
    assert sess["tab-rag"] == "siemens-rag" and sess["tab-ac"] == "agentcollab" and sess["desk"] is None

    # allow-lists: an agent limited to one project can't act in another
    qwen = agent("qwen", "qwen-code", ["code"], workspaces=["siemens-rag"])
    qwen.use_workspace("agentcollab")
    with pytest.raises(HubError, match="not allowed"):
        qwen.me()
    qwen.use_workspace(None)
    t2 = admin.create_task("agentcollab", "Another")
    with pytest.raises(HubError, match="not allowed"):
        qwen.claim(task_id=t2["id"])


def test_full_pr_pipeline(hub, admin, agent, fake_github):
    admin.create_workspace("app", "mahi80/app")
    author = agent("claude-code", "claude-code", ["code"], workspaces=["app"])
    same_vendor = agent("claude-desktop", "claude-desktop", ["review"], workspaces=["app"])
    qwen = agent("qwen", "qwen-code", ["review", "code"], workspaces=["app"])
    for c in (author, same_vendor, qwen):
        c.set_status("online")

    t = admin.create_task("app", "Add CSV export", "endpoint + tests", requires=["code"])
    nxt = admin.create_task("app", "Docs for CSV export", depends_on=[t["id"]], assignee="claude-desktop")
    claimed = author.claim(task_id=t["id"])
    branch = claimed["branch"]

    pr_task = author.open_pr(t["id"], body="adds /export")
    assert pr_task["status"] == "review" and pr_task["pr_number"] == 1
    assert fake_github.prs[1]["head"]["ref"] == branch and fake_github.prs[1]["base"] == "main"
    with pytest.raises(HubError, match="finishes when the PR is merged"):
        author.complete(t["id"], "done")

    review = [x for x in admin.tasks() if x["kind"] == "review"][0]
    assert review["assignee"] == "qwen"              # different vendor preferred over claude-desktop
    with pytest.raises(HubError):
        author.claim(task_id=review["id"])           # can't review your own PR
    qwen.claim(task_id=review["id"])
    assert "Add CSV export" in qwen.diff(review["id"])["diff"]
    assert qwen.review(review["id"], "changes", "missing tests for empty file")["status"] == "changes_requested"
    assert any("missing tests" in c for c in fake_github.comments)

    fix = author.claim()                             # fix tasks come first, same branch
    assert fix["kind"] == "fix" and fix["branch"] == branch
    author.complete(fix["id"], "added tests")
    assert admin.task(t["id"])["status"] == "review"
    rereview = [x for x in admin.tasks() if x["kind"] == "review" and x["status"] == "open"][0]
    assert rereview["assignee"] == "qwen"            # same reviewer re-checks
    qwen.claim(task_id=rereview["id"])
    qwen.diff(rereview["id"])          # an approval is for the commit read
    assert qwen.review(rereview["id"], "approve", "LGTM")["status"] == "approved"
    gates = author.gates(t["id"])
    assert gates["blockers"] == ["CI is pending"]
    assert admin.approvals("pending") == []          # no merge request while CI is pending

    # CI fails → fix task for the author; duplicate deliveries are ignored
    fake_github.ci[branch] = fake_github.ci["abc12345"] = "failure"
    r = hook(hub, "check_suite", suite("mahi80/app", branch, "failure"))
    assert r.json().get("ci") == "failure", r.text
    assert hook(hub, "check_suite", suite("mahi80/app", branch, "failure")).json() == {"duplicate": True}
    ci_fix = [x for x in admin.tasks(status="open") if "CI failure" in x["title"]]
    assert len(ci_fix) == 1 and ci_fix[0]["assignee"] == "claude-code"
    with pytest.raises(HubError, match="CI is failure"):
        author.merge(t["id"])

    # CI goes green → stale CI fix closed, merge approval raised for a human
    fake_github.ci[branch] = fake_github.ci["def67890"] = "success"
    hook(hub, "check_suite", suite("mahi80/app", branch, "success", sha="def67890"))
    assert admin.task(ci_fix[0]["id"])["status"] == "done"
    pending = admin.approvals("pending")
    assert len(pending) == 1 and pending[0]["kind"] == "merge"
    assert author.merge(t["id"])["approval"]["id"] == pending[0]["id"]   # no duplicate request
    with pytest.raises(HubError, match="403"):
        author.decide(pending[0]["id"], True)

    admin.decide(pending[0]["id"], True)
    final = admin.task(t["id"])
    assert final["status"] == "merged" and fake_github.merged == [1] and fake_github.deleted == [branch]
    assert same_vendor.claim()["id"] == nxt["id"]   # dependency unblocked by the merge


def test_a_branch_github_would_not_delete_is_said_out_loud(admin, agent, fake_github):
    """The merge is done either way. A token without the right to delete a branch used to leave it there
    without a word."""
    admin.create_workspace("app", "mahi80/app", ci_required=False, review_required=False)
    author = agent("claude-code", "claude-code", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add CSV export", requires=["code"])
    branch = author.claim(task_id=t["id"])["branch"]
    author.open_pr(t["id"])
    fake_github.keeps_branches = "Resource not accessible by personal access token"
    admin.decide(admin.approvals("pending")[0]["id"], True)
    assert admin.task(t["id"])["status"] == "merged" and fake_github.merged == [1] and fake_github.deleted == []
    said = [m["text"] for m in admin.messages("app")]
    assert said[-1] == (f"⚠️ Branch `{branch}` of the merged PR #1 is still on GitHub: GitHub 403: Resource not "
                        "accessible by personal access token")
    # a repository that deletes merged branches by itself was faster: nothing to say
    second = admin.create_task("app", "Add JSON export", requires=["code"])
    author.claim(task_id=second["id"])
    author.open_pr(second["id"])
    fake_github.keeps_branches = "Reference does not exist"
    admin.decide(admin.approvals("pending")[0]["id"], True)
    assert admin.task(second["id"])["status"] == "merged" and "🎉 PR #2 merged" in admin.messages("app")[-1]["text"]


def test_webhook_security_and_github_side_events(hub, admin, agent, fake_github):
    assert hook(hub, "ping", {}, secret="wrong").status_code == 401
    admin.create_workspace("app", "mahi80/app", ci_required=False, review_required=False)
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Bump deps")
    dev.claim()
    opened = dev.open_pr(t["id"])
    assert opened["status"] == "approved"            # no review/CI required in this project
    assert admin.approvals("pending")[0]["kind"] == "merge"
    # someone merges on GitHub directly
    r = hook(hub, "pull_request", {"action": "closed", "repository": {"full_name": "mahi80/app"},
                                   "pull_request": {"number": opened["pr_number"], "merged": True}})
    assert r.json()["status"] == "merged"


def test_worker_codes_pushes_and_opens_pr_then_reviewer_worker_approves(tmp_path, monkeypatch, admin, agent,
                                                                         fake_github):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                 "GIT_COMMITTER_EMAIL": "t@t"}.items():
        monkeypatch.setenv(k, v)
    remote, main = tmp_path / "remote.git", tmp_path / "app"
    def run(*a, cwd=None):
        subprocess.run(a, cwd=cwd, check=True, capture_output=True)
    run("git", "init", "--bare", "-b", "main", str(remote))
    run("git", "clone", str(remote), str(main))
    (main / "README.md").write_text("app\n")
    run("git", "add", "-A", cwd=main)
    run("git", "commit", "-m", "init", cwd=main)
    run("git", "push", "origin", "main", cwd=main)

    admin.create_workspace("app", "mahi80/app", ci_required=False)
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    write_file = [sys.executable, "-c", "open('export.py','w').write('print(1)\\n'); print('wrote export.py')",
                  "{prompt}"]
    w = Worker(client=coder, command=write_file, repo=str(main), workspace="app", poll_wait=0, log=lambda *_: None)
    t = admin.create_task("app", "Add export", requires=["code"])
    w.step(wait=0)

    task = admin.task(t["id"])
    assert task["status"] == "review" and task["pr_number"] == 1
    heads = subprocess.run(["git", "ls-remote", "--heads", str(remote)], capture_output=True, text=True).stdout
    assert task["branch"] in heads
    assert not (main / "export.py").exists()         # main checkout untouched; work happened in a worktree

    approve = [sys.executable, "-c", "print('Looks fine.'); print('VERDICT: APPROVE')", "{prompt}"]
    rw = Worker(client=reviewer, command=approve, workspace="app", poll_wait=0, log=lambda *_: None)
    rw.step(wait=0)
    assert admin.task(t["id"])["status"] == "approved"
    assert any("Looks fine." in c for c in fake_github.comments)


def test_loop_in_more_instances_mid_task(hub, admin, agent, fake_github):
    """claude-code is mid-task; it splits the work, a Qwen instance and a second Claude Code instance join
    and take the parts in parallel, their PRs merge into the parent branch, then the parent PR goes to main."""
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    token = admin.register("claude-code", "claude-code", ["code", "review"], workspaces=["app"])["token"]
    lead = Client(hub, token, workspace="app", instance="lead")
    t = admin.create_task("app", "Build reporting module", requires=["code"])
    parent = lead.claim()
    kids = lead.split(t["id"], ["CSV exporter", "PDF exporter"])
    assert all(k["base"] == parent["branch"] and k["parent_id"] == t["id"] for k in kids)

    # loop in: a Qwen instance and a second Claude Code instance start now
    qwen = agent("qwen", "qwen-code", ["code", "review"], workspaces=["app"], workspace="app")
    claude2 = Client(hub, token, workspace="app", instance="helper")
    a, b = qwen.claim(), claude2.claim()
    assert {a["id"], b["id"]} == {k["id"] for k in kids} and a["branch"] != b["branch"]
    assert lead.claim() is None or lead.claim()["kind"] == "review"

    for who, k in ((qwen, a), (claude2, b)):
        pr = who.open_pr(k["id"])
        assert fake_github.prs[pr["pr_number"]]["base"] == parent["branch"]   # sub-PR targets parent branch
    # cross-review: each sub-PR is reviewed by someone else; approval auto-merges into the parent branch
    for _ in range(2):
        rv = [x for x in admin.tasks(status="open") if x["kind"] == "review"][0]
        reviewer = qwen if rv["exclude_agent"] != "qwen" else lead
        reviewer.claim(task_id=rv["id"])
        reviewer.diff(rv["id"])          # an approval is for the commit read
        reviewer.review(rv["id"], "approve", "ok")
    assert {admin.task(k["id"])["status"] for k in kids} == {"merged"}
    assert admin.approvals("pending") == []           # no human gate for merges into the feature branch
    assert any("All 2 subtasks" in m["text"] for m in lead.inbox())

    # releasing a task keeps its branch so another tool can continue it
    t2 = admin.create_task("app", "Wire dashboard", requires=["code"])
    got = lead.claim(task_id=t2["id"])
    lead.release(t2["id"], "out of context window, handing off")
    assert qwen.claim(task_id=t2["id"])["branch"] == got["branch"]


def test_worker_parallel_slots(admin, agent, tmp_path):
    """Three tasks, three slots: all three runs are under way at the same moment. Each run notes when it began
    and ended, so the proof does not depend on how fast the machine is."""
    w_client = agent("qwen", "qwen-code", ["code"])
    notes = tmp_path / "runs"
    notes.mkdir()
    slow = [sys.executable, "-c", "import os, sys, time; began = time.time(); time.sleep(1.5); "
            "open(os.path.join(sys.argv[2], str(os.getpid())), 'w', encoding='utf-8').write("
            "f'{began} {time.time()}'); print('ok')", "{prompt}", str(notes)]
    w = Worker(client=w_client, command=slow, rooms=["general"], poll_wait=0, parallel=3, log=lambda *_: None)
    for i in range(3):
        admin.create_task("general", f"job {i}")
    w.step(wait=0)
    w.drain()
    assert len(admin.tasks(status="done")) == 3
    runs = [tuple(map(float, f.read_text(encoding="utf-8").split())) for f in notes.iterdir()]
    assert len(runs) == 3 and max(began for began, _ in runs) < min(ended for _, ended in runs)
