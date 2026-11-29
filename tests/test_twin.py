"""The twin: hub tasks <-> Jira issues, project documents <-> Confluence pages (against in-memory Jira/Confluence)."""

import hashlib
import hmac
import time
import xml.etree.ElementTree as ET

import httpx
import pytest

from agentcollab.atlassian import Confluence, Jira, from_storage, to_storage
from agentcollab.github import GitHub, verify_signature
from agentcollab.hub import create_app
from agentcollab.sdk import HubError
from agentcollab.twin import page_id_of

from .conftest import ADMIN, WEBHOOK_SECRET
from .fakes import FakeAtlassian

JIRA_SECRET = "jira-whsec"


@pytest.fixture
def atlassian():
    return FakeAtlassian(cloud=True)


@pytest.fixture
def hub_app(request, database, tmp_path, fake_github, atlassian):
    """The hub wired to the fake Jira/Confluence (overrides the plain hub for this module). Passes run only when
    a test asks for one, so their reports are exact; tests marked `live_twin` keep the automatic ones."""
    transport = httpx.MockTransport(atlassian.handler)
    if atlassian.cloud:
        jira = Jira("https://acme.atlassian.net", atlassian.email, atlassian.token, transport)
        confluence = Confluence("https://acme.atlassian.net/wiki", atlassian.email, atlassian.token, transport)
    else:
        jira = Jira("https://jira.acme.test", "", atlassian.token, transport)
        confluence = Confluence("https://confluence.acme.test", "", atlassian.token, transport)
    gh = GitHub(token="ghtest", transport=httpx.MockTransport(fake_github.handler))
    app = create_app(database, ADMIN, "mahi", github=gh, webhook_secret=WEBHOOK_SECRET,
                     files_dir=str(tmp_path / "files"), jira=jira, confluence=confluence,
                     jira_webhook_secret=JIRA_SECRET, twin_interval=3600)
    app.state.twin.settle = app.state.twin.patience = 0
    if not request.node.get_closest_marker("live_twin"):
        app.state.events.listeners.clear()
        app.state.twin.poke = lambda pull=False: None
    return app


@pytest.fixture
def project(admin):
    admin.create_workspace("app", "mahi80/app")
    admin.workspace_settings("app", twin={"jira": {"project": "app"}, "confluence": {"space": "ENG", "parent": "77"}})
    return "app"


def sync(admin, ws="app") -> dict:
    """One full pass, both directions. A pass must never report an error in these tests unless one is expected."""
    return admin.twin_sync(ws)["report"]


def clean_sync(admin, ws="app") -> dict:
    report = sync(admin, ws)
    assert report["errors"] == [], report
    return report


def messages(admin, room="app") -> list[str]:
    return [m["text"] for m in admin.messages(room, limit=200)]


# ---------------------------------------------------------------- Jira: hub -> Jira
def test_a_task_becomes_an_issue_that_follows_the_whole_pipeline(hub, admin, agent, project, atlassian, fake_github):
    author = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    reviewer = agent("qwen", "qwen-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Add CSV export", "endpoint + tests", requires=["code"])
    assert clean_sync(admin)["created"] == 1

    task = admin.task(t["id"])
    assert task["jira_key"] == "APP-1" and task["jira_url"] == "https://acme.atlassian.net/browse/APP-1"
    issue = atlassian.issues["APP-1"]["fields"]
    assert issue["summary"] == "Add CSV export" and issue["issuetype"]["name"] == "Task"
    assert "endpoint + tests" in issue["description"] and f"AgentCollab task #{t['id']}" in issue["description"]
    assert "agentcollab" in issue["labels"] and atlassian.category("APP-1") == "new"
    assert atlassian.bodies("APP-1") == []                         # nothing to report yet

    claimed = author.claim(task_id=t["id"])
    assert claimed["branch"].startswith(f"agent/codex/APP-1-t{t['id']}-")   # Jira links branches by issue key
    assert "Jira issue: APP-1" in author.brief(task_id=t["id"])
    clean_sync(admin)
    assert atlassian.category("APP-1") == "indeterminate"
    assert "Picked up by codex (codex-cli) on branch agent/codex/APP-1-" in atlassian.bodies("APP-1")[-1]

    author.open_pr(t["id"], body="adds /export")
    assert fake_github.prs[1]["title"] == "APP-1 Add CSV export"   # …and pull requests by their title
    clean_sync(admin)
    assert atlassian.remote_links["APP-1"] == [{"url": "https://github.com/mahi80/app/pull/1",
                                                "title": "Pull request #1"}]
    assert "Pull request opened: https://github.com/mahi80/app/pull/1" in atlassian.bodies("APP-1")[-1]

    review = [x for x in admin.tasks() if x["kind"] == "review"][0]
    reviewer.claim(task_id=review["id"])
    reviewer.review(review["id"], "approve", "LGTM")
    fake_github.ci[claimed["branch"]] = "success"
    admin.merge(t["id"])
    for a in admin.approvals("pending"):
        admin.decide(a["id"], True)
    assert admin.task(t["id"])["status"] == "merged"
    clean_sync(admin)
    assert atlassian.category("APP-1") == "done"
    said = "\n".join(atlassian.bodies("APP-1"))
    assert "Review: approved" in said and "Merged" in said
    assert len(atlassian.issues) == 1                              # the review is activity on the issue, not an issue

    # a pass with nothing new writes nothing: no repeated comments, no status ping-pong
    before = (list(atlassian.writes), atlassian.bodies("APP-1"))
    clean_sync(admin)
    clean_sync(admin)
    assert (atlassian.writes, atlassian.bodies("APP-1")) == before
    links = admin.twin("app")["links"]
    assert {(x["system"], x["remote"]) for x in links} == {("jira", "APP-1"), ("github", "PR #1")}
    assert all(not x["error"] for x in links)


@pytest.mark.live_twin
def test_changes_reach_jira_without_anyone_asking(admin, agent, project, atlassian):
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add CSV export")

    def eventually(check) -> bool:
        deadline = time.time() + 5
        while time.time() < deadline and not check():
            time.sleep(0.02)
        return check()

    assert eventually(lambda: admin.task(t["id"])["jira_key"] == "APP-1")
    dev.claim(task_id=t["id"])
    assert eventually(lambda: atlassian.category("APP-1") == "indeterminate")
    admin.add_artifact("BRD", "brd", "app", text=BRD)
    assert eventually(lambda: len(atlassian.pages) == 1)
    time.sleep(0.3)                                    # and it settles: one issue, one page, one comment
    assert len(atlassian.issues) == 1 and len(atlassian.pages) == 1 and len(atlassian.bodies("APP-1")) == 1


def test_requirements_and_subtasks(admin, agent, project, atlassian):
    plan = admin.new_requirement("app", "Checkout flow", "cards + UPI", workspace="app")
    clean_sync(admin)
    assert atlassian.issues["APP-1"]["fields"]["issuetype"]["name"] == "Story"
    assert atlassian.issues["APP-1"]["fields"]["summary"] == "Checkout flow"       # without the "Plan: " prefix

    atlassian.issue_types.discard("Story")                         # a project without that type: fall back, don't fail
    atlassian.labels_on_create_screen = False                      # …and one that takes no labels on create
    admin.new_requirement("app", "Refunds", workspace="app")
    clean_sync(admin)
    assert atlassian.issues["APP-2"]["fields"]["issuetype"]["name"] == "Task"
    assert atlassian.issues["APP-2"]["fields"]["labels"] == []
    atlassian.labels_on_create_screen = True

    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    parent = admin.create_task("app", "Payment service")
    clean_sync(admin)
    dev.claim(task_id=parent["id"])
    dev.split(parent["id"], ["Card adapter", "UPI adapter"])
    clean_sync(admin)
    keys = {i["fields"]["summary"]: k for k, i in atlassian.issues.items()}
    assert sorted(atlassian.issue_links) == sorted([(keys["Card adapter"], keys["Payment service"]),
                                                    (keys["UPI adapter"], keys["Payment service"])])
    assert admin.task(plan["id"])["jira_key"] == "APP-1"


def test_a_requirement_stays_in_progress_until_its_planned_work_is_done(admin, agent, project, atlassian):
    planner = agent("claude-desktop", "claude-desktop", ["plan"], workspaces=["app"])
    story = atlassian.add_issue("Checkout flow", "cards + UPI", "Story", ["agent-ready"])
    clean_sync(admin)
    plan = [t for t in admin.tasks() if t["kind"] == "plan"][0]
    planner.claim(task_id=plan["id"])
    planner.submit_plan(plan["id"], "two adapters", [{"key": "card", "title": "Card adapter"},
                                                     {"key": "upi", "title": "UPI adapter", "depends_on": ["card"]}])
    clean_sync(admin)
    assert atlassian.category(story) == "indeterminate" and len(atlassian.issues) == 1   # nothing before approval
    admin.decide([a for a in admin.approvals("pending") if a["kind"] == "plan"][0]["id"], True)
    clean_sync(admin)
    kids = {t["title"]: t for t in admin.tasks() if t["parent_id"] == plan["id"]}
    card, upi = kids["Card adapter"]["jira_key"], kids["UPI adapter"]["jira_key"]
    assert admin.task(plan["id"])["status"] == "done" and atlassian.category(story) == "indeterminate"
    assert f"Plan approved, 2 tasks: {card}, {upi}" in atlassian.bodies(story)[-1]
    assert sorted(atlassian.issue_links) == sorted([(card, story), (upi, story)])

    admin.complete(kids["Card adapter"]["id"], "done")
    clean_sync(admin)
    assert atlassian.category(card) == "done" and atlassian.category(story) == "indeterminate"
    admin.complete(kids["UPI adapter"]["id"], "done")
    clean_sync(admin)
    assert atlassian.category(story) == "done"
    assert atlassian.bodies(story)[-1].endswith("All the work planned for this is finished.")
    before = list(atlassian.writes)
    clean_sync(admin)
    assert atlassian.writes == before


def test_an_issue_is_created_once_even_when_the_answer_is_lost(admin, project, atlassian):
    admin.create_task("app", "Rate limiter")
    atlassian.lose_next_create = True                  # Jira creates the issue, the hub never hears back
    report = sync(admin)
    assert report["created"] == 0 and "unreachable" in report["errors"][0]
    link = admin.twin("app")["links"][0]
    assert link["pending"] and "unreachable" in link["error"]

    assert clean_sync(admin)["created"] == 1           # found by its marker label, not created again
    assert list(atlassian.issues) == ["APP-1"]
    assert [m for m, p in atlassian.writes if p.endswith("/issue")] == ["POST"]
    assert admin.tasks()[0]["jira_key"] == "APP-1" and not admin.twin("app")["links"][0]["error"]


def test_a_jira_outage_delays_the_mirror_and_never_the_work(hub_app, admin, agent, project, atlassian):
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    atlassian.down = True
    t = admin.create_task("app", "Cache layer")
    dev.claim(task_id=t["id"])                         # the hub keeps working without Jira
    report = sync(admin)
    assert report["errors"] and "503" in report["errors"][0]
    assert admin.twin("app")["last"]["errors"]

    atlassian.down = False
    hub_app.state.twin.patience = 90                   # right after an unanswered create the hub waits: Jira's
    clean_sync(admin)                                  # search may not show an issue it has just created
    assert atlassian.issues == {} and admin.twin("app")["links"][0]["pending"]
    hub_app.state.twin.patience = 0
    clean_sync(admin)
    assert atlassian.category("APP-1") == "indeterminate" and "Picked up by codex" in atlassian.bodies("APP-1")[-1]


def test_workflows_without_a_direct_step(admin, project, atlassian):
    atlassian.workflow = {"new": [("11", "indeterminate")], "indeterminate": [("31", "done")], "done": []}
    t = admin.create_task("app", "One-liner")
    clean_sync(admin)
    admin.complete(t["id"], "done by hand")
    clean_sync(admin)
    assert atlassian.category("APP-1") == "done"       # To Do → In Progress → Done
    assert "Done: done by hand" in atlassian.bodies("APP-1")[-1]

    atlassian.workflow = {"new": [], "indeterminate": [], "done": []}
    t2 = admin.create_task("app", "Stuck in a strict workflow")
    clean_sync(admin)
    admin.complete(t2["id"], "ok")
    clean_sync(admin)                                  # not an outage: recorded on the link, shown in the UI
    link = [x for x in admin.twin("app")["links"] if x["remote"] == "APP-2"][0]
    assert "offers no step to 'done'" in link["error"] and atlassian.category("APP-2") == "new"
    writes = len(atlassian.writes)
    clean_sync(admin)
    assert len(atlassian.writes) == writes             # and not retried on every pass


def test_tasks_finished_before_the_twin_was_switched_on_stay_out_of_jira(admin, atlassian):
    admin.create_workspace("app", "mahi80/app")
    old = admin.create_task("app", "Ancient history")
    admin.complete(old["id"], "long ago")
    still_open = admin.create_task("app", "Still to do")
    time.sleep(0.05)
    admin.workspace_settings("app", twin={"jira": {"project": "APP", "import_label": ""}})
    clean_sync(admin)
    assert [i["fields"]["summary"] for i in atlassian.issues.values()] == ["Still to do"]
    assert admin.task(still_open["id"])["jira_key"] == "APP-1" and admin.task(old["id"])["jira_key"] is None


# ---------------------------------------------------------------- Jira -> hub
def test_labelled_issues_arrive_as_tasks_and_stories_as_plans(admin, agent, project, atlassian):
    bug = atlassian.add_issue("Fix login redirect", "Users land on /404 after SSO.", "Bug", ["agent-ready"])
    atlassian.human_comment(bug, "old discussion that must not be replayed")
    story = atlassian.add_issue("Checkout flow", "As a buyer I pay by card or UPI.", "Story", ["agent-ready"])
    atlassian.add_issue("Not for agents", "", "Task")
    atlassian.add_issue("Already done", "", "Task", ["agent-ready"], status="done")
    assert clean_sync(admin)["imported"] == 2

    tasks = {t["title"]: t for t in admin.tasks()}
    assert set(tasks) == {"Fix login redirect", "Plan: Checkout flow"}
    fix, plan = tasks["Fix login redirect"], tasks["Plan: Checkout flow"]
    assert fix["kind"] == "work" and fix["workspace"] == "app" and fix["jira_key"] == bug
    assert "Users land on /404" in fix["detail"]
    assert f"Jira: {bug} (https://acme.atlassian.net/browse/{bug})" in fix["detail"]
    assert plan["kind"] == "plan" and plan["requires"] == ["plan"]     # a planner drafts, a person approves
    assert plan["jira_key"] == story
    assert f"picked this up as task #{fix['id']}" in atlassian.bodies(bug)[-1]
    assert "a person approves it" in atlassian.bodies(story)[-1]
    assert not any("old discussion" in m for m in messages(admin))

    assert clean_sync(admin) == {"created": 0, "updated": 0, "imported": 0, "errors": []}
    assert len(admin.tasks()) == 2 and len(atlassian.issues) == 4   # no duplicates in either direction


def test_what_people_do_in_jira_reaches_the_agents(admin, agent, project, atlassian):
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add CSV export", "endpoint + tests")
    clean_sync(admin)
    dev.claim(task_id=t["id"])
    clean_sync(admin)
    dev.inbox()

    atlassian.human_comment("APP-1", "Please keep the column order stable.", who="Asha")
    clean_sync(admin)
    said = [m for m in messages(admin) if "💬 Jira APP-1" in m]
    assert said == [f"💬 Jira APP-1 (task #{t['id']}) · Asha: Please keep the column order stable. @codex"]
    assert any("column order" in m["text"] for m in dev.inbox())            # the working agent is told
    assert "Jira comment by Asha: Please keep the column order stable." in admin.task(t["id"])["progress"]
    clean_sync(admin)
    assert len([m for m in messages(admin) if "💬 Jira APP-1" in m]) == 1   # once, and our own comments never echo

    atlassian.human_edit("APP-1", description="endpoint + tests + XLSX as well")
    clean_sync(admin)
    assert any("⚠️ Jira APP-1 was edited after work started" in m and "@codex" in m for m in messages(admin))
    task = admin.task(t["id"])
    assert task["detail"] == "endpoint + tests" and "XLSX as well" in task["progress"]   # scope is not changed silently

    atlassian.human_move("APP-1", "done")                          # someone closes the issue in Jira
    writes = len(atlassian.writes)
    clean_sync(admin)
    task = admin.task(t["id"])
    assert task["status"] == "done" and task["result"] == "Closed in Jira (APP-1)"
    assert any("☑️ Jira APP-1 was closed" in m for m in messages(admin))
    clean_sync(admin)
    assert len(atlassian.writes) == writes                         # the hub does not answer back or move it again

    atlassian.human_move("APP-1", "indeterminate")
    clean_sync(admin)
    assert any("↩️ Jira APP-1 was reopened" in m and "@mahi" in m and "@here" not in m for m in messages(admin))
    assert admin.task(t["id"])["status"] == "done" and atlassian.category("APP-1") == "indeterminate"


def test_an_issue_closed_while_its_pull_request_is_open_is_left_to_a_person(admin, agent, project, atlassian):
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    t = admin.create_task("app", "Add CSV export")
    clean_sync(admin)
    dev.claim(task_id=t["id"])
    dev.open_pr(t["id"])
    clean_sync(admin)
    atlassian.human_move("APP-1", "done")
    clean_sync(admin)
    assert admin.task(t["id"])["status"] == "review"
    assert any("was closed while PR #1" in m and "@mahi" in m for m in messages(admin))    # a person decides
    clean_sync(admin)
    assert atlassian.category("APP-1") == "done"                   # and the hub does not reopen it


def test_an_edit_before_work_starts_updates_the_task(admin, project, atlassian):
    t = admin.create_task("app", "Add CSV export", "endpoint")
    key = atlassian.add_issue("Search page", "v1", "Task", ["agent-ready"])
    clean_sync(admin)
    clean_sync(admin)
    atlassian.human_edit(key, summary="Search page with filters", description="v2: add filters")
    atlassian.human_edit("APP-2", description="endpoint, streaming")       # the issue the hub created for t
    clean_sync(admin)
    tasks = {x["jira_key"]: x for x in admin.tasks()}
    assert tasks[key]["title"] == "Search page with filters" and tasks[key]["detail"].startswith("v2: add filters")
    assert tasks["APP-2"]["id"] == t["id"] and tasks["APP-2"]["detail"].startswith("endpoint, streaming")


@pytest.mark.live_twin
def test_the_webhook_needs_a_valid_signature_and_makes_changes_arrive_at_once(hub, admin, project, atlassian):
    t = admin.create_task("app", "Add CSV export")
    clean_sync(admin)
    body = b'{"webhookEvent":"comment_created","issue":{"key":"APP-1"}}'
    good = "sha256=" + hmac.new(JIRA_SECRET.encode(), body, hashlib.sha256).hexdigest()
    assert httpx.post(f"{hub}/api/jira/webhook", content=body).status_code == 401
    assert httpx.post(f"{hub}/api/jira/webhook", content=body,
                      headers={"X-Hub-Signature": "sha256=" + "0" * 64}).status_code == 401
    assert httpx.post(f"{hub}/api/jira/webhook", content=body + b" ",
                      headers={"X-Hub-Signature": good}).status_code == 401

    atlassian.human_comment("APP-1", "Ship it behind a flag.", who="Ravi")
    assert httpx.post(f"{hub}/api/jira/webhook", content=body, headers={"X-Hub-Signature": good}).json() == {"ok": True}
    deadline = time.time() + 5                                     # no manual sync: the webhook woke the twin
    while time.time() < deadline and not any("Ship it behind a flag" in m for m in messages(admin)):
        time.sleep(0.05)
    assert any(f"(task #{t['id']}) · Ravi: Ship it behind a flag." in m for m in messages(admin))
    assert verify_signature("", body, good) is False               # no secret configured: nothing is accepted


def test_link_an_existing_issue_to_an_existing_task(admin, agent, atlassian):
    admin.create_workspace("app", "mahi80/app")                    # no Jira project set yet: nothing is created
    key = atlassian.add_issue("Export feature", "from the roadmap", "Story")
    atlassian.human_comment(key, "history that must not be replayed")
    t = admin.create_task("app", "Add CSV export")
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    with pytest.raises(HubError, match="403"):
        dev.link_issue(t["id"], key)                               # a person decides what is tied to what
    with pytest.raises(HubError, match="issue key"):
        admin.link_issue(t["id"], "not a key")
    with pytest.raises(HubError, match="404"):
        admin.link_issue(t["id"], "APP-999")
    assert admin.link_issue(t["id"], key.lower())["jira_key"] == key
    with pytest.raises(HubError, match="already linked"):
        admin.link_issue(t["id"], key)

    admin.workspace_settings("app", twin={"jira": {"project": "APP", "import_label": ""}})
    dev.claim(task_id=t["id"])
    clean_sync(admin)
    assert list(atlassian.issues) == [key]                         # the existing issue is used, no second one
    assert atlassian.category(key) == "indeterminate" and "Picked up by codex" in atlassian.bodies(key)[-1]
    assert not any("history" in m for m in messages(admin))


def test_settings_are_validated(admin, agent):
    admin.create_workspace("app", "mahi80/app")
    for bad in ({"jira": {"project": 'APP" OR project = "HR'}}, {"jira": {"project": "APP", "label": "has space"}},
                {"jira": {"project": "APP", "import_as": "everything"}},
                {"confluence": {"space": "ENG", "parent": "../7"}}, {"confluence": {"space": 'E"NG'}}):
        with pytest.raises(HubError, match="400"):
            admin.workspace_settings("app", twin=bad)
    ws = admin.workspace_settings("app", twin={"jira": {"project": "app"}})
    assert ws["twin"]["jira"]["project"] == "APP" and ws["twin"]["jira"]["import_label"] == "agent-ready"
    since = ws["twin"]["jira"]["since"]
    again = admin.workspace_settings("app", twin={"jira": {"project": "APP", "label": "robots"}})
    assert again["twin"]["jira"]["since"] == since and again["twin"]["jira"]["label"] == "robots"
    assert admin.workspace_settings("app", twin={})["twin"] == {}          # switched off again
    with pytest.raises(HubError, match="403"):
        agent("codex", "codex-cli").workspace_settings("app", twin={"jira": {"project": "APP"}})
    assert page_id_of("https://acme.atlassian.net/wiki/spaces/ENG/pages/5123/BRD") == "5123"
    assert page_id_of("https://confluence.acme.test/pages/viewpage.action?pageId=77") == "77"


def test_without_credentials_the_twin_is_off_and_says_so(database, tmp_path):
    from fastapi.testclient import TestClient
    app = create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files"), jira=Jira("", "", ""),
                     confluence=Confluence("", "", ""))
    with TestClient(app) as c:
        h = {"X-Agent-Token": ADMIN}
        assert c.get("/healthz").json()["jira"] is False
        c.post("/api/workspaces", json={"name": "app", "repo": "mahi80/app"}, headers=h)
        r = c.post("/api/workspaces/app/twin/sync", headers=h)
        assert r.status_code == 409 and "JIRA_URL" in r.json()["detail"]
        assert c.post("/api/jira/webhook", content=b"{}").status_code == 503
        assert c.get("/api/workspaces/app/twin", headers=h).json()["jira"] == {"connected": False, "site": ""}


# ---------------------------------------------------------------- Confluence
BRD = "# Export\n\nUsers must export **CSV**.\n\n- audited\n- under 5 s for <10k rows & no timeouts\n"


def page_of(atlassian, title="BRD"):
    return next(p for p in atlassian.pages.values() if p["title"] == title)


def test_approved_documents_are_published_and_page_edits_come_back_as_proposals(admin, agent, project, atlassian):
    ba = agent("claude-desktop", "claude-desktop", ["plan"], workspaces=["app"])
    doc = admin.add_artifact("BRD", "brd", "app", text=BRD)
    assert clean_sync(admin)["created"] == 1
    page = page_of(atlassian)
    assert page["space"] == "ENG" and page["parent"] == "77" and page["version"] == 1
    assert "<h1>Export</h1>" in page["storage"] and "<strong>CSV</strong>" in page["storage"]
    assert "&lt;10k rows &amp; no timeouts" in page["storage"] and "Published from AgentCollab" in page["storage"]

    # an agent's edit is a proposal: nothing reaches Confluence until a person approves it
    ba.propose_version(doc["id"], text=BRD + "- XLSX too\n", summary="add XLSX")
    clean_sync(admin)
    assert page["version"] == 1 and "XLSX" not in page["storage"]
    admin.decide(admin.approvals("pending")[0]["id"], True)
    assert clean_sync(admin)["updated"] == 1
    assert page["version"] == 2 and "XLSX too" in page["storage"] and page["message"] == "AgentCollab v2: add XLSX"

    # someone edits the page in Confluence: it comes back as a proposed version awaiting the same approval
    edited = page["storage"].replace("XLSX too", "XLSX too, and PDF")
    atlassian.human_edit_page(page["id"], edited, who="Asha")
    assert clean_sync(admin)["imported"] == 1
    art = admin.artifact(doc["id"])
    assert art["current_version"] == 2 and art["versions"][-1]["status"] == "proposed"
    assert "Edited in Confluence" in art["versions"][-1]["summary"]
    text = admin.artifact_text(doc["id"], version=3)["text"]
    assert "XLSX too, and PDF" in text and "Published from AgentCollab" not in text
    pending = admin.approvals("pending")
    assert len(pending) == 1 and pending[0]["kind"] == "artifact"
    clean_sync(admin)
    assert page["version"] == 3 and page["storage"] == edited      # their page is not overwritten meanwhile
    assert len(admin.artifact(doc["id"])["versions"]) == 3         # and not proposed twice

    admin.decide(pending[0]["id"], True)                           # approved: the page already shows it
    writes = len(atlassian.writes)
    clean_sync(admin)
    assert admin.artifact(doc["id"])["current_version"] == 3
    assert len(atlassian.writes) == writes and page["storage"] == edited

    ba.propose_version(doc["id"], text="# Export\n\nRewritten.\n", summary="rewrite")
    admin.decide(admin.approvals("pending")[0]["id"], True)
    clean_sync(admin)
    assert page["version"] == 4 and "Rewritten." in page["storage"]
    assert all(ET.fromstring(f"<r>{p['storage']}</r>") is not None for p in atlassian.pages.values())  # noqa: S314


def test_a_rejected_page_edit_is_not_reverted_and_not_adopted(admin, agent, project, atlassian):
    doc = admin.add_artifact("BRD", "brd", "app", text=BRD)
    clean_sync(admin)
    page = page_of(atlassian)
    atlassian.human_edit_page(page["id"], "<p>Scope cut: no export at all.</p>")
    clean_sync(admin)
    admin.decide(admin.approvals("pending")[0]["id"], False, "not agreed")
    clean_sync(admin)
    art = admin.artifact(doc["id"])
    assert art["current_version"] == 1 and art["versions"][-1]["status"] == "rejected"
    assert page["storage"] == "<p>Scope cut: no export at all.</p>"        # the hub does not rewrite their page
    v = admin.propose_version(doc["id"], text=BRD + "- one more\n")       # the next approved version takes over
    assert v["status"] == "current"
    clean_sync(admin)
    assert "one more" in page["storage"] and page["version"] == 3


def test_a_page_edited_at_the_same_moment_is_kept_as_a_proposal(admin, project, atlassian):
    doc = admin.add_artifact("BRD", "brd", "app", text=BRD)
    clean_sync(admin)
    page = page_of(atlassian)
    admin.propose_version(doc["id"], text=BRD + "- hub edit\n")           # v2 (a person's upload is current at once)
    atlassian.edit_before_next_put = (page["id"], "<p>Asha's concurrent edit</p>", "Asha")
    report = clean_sync(admin)
    assert report["imported"] == 1 and report["updated"] == 1
    assert "hub edit" in page["storage"] and page["version"] == 3         # the approved version is published…
    art = admin.artifact(doc["id"])
    assert art["versions"][-1]["status"] == "proposed"                     # …and her edit waits for a decision
    assert "Asha's concurrent edit" in admin.artifact_text(doc["id"], version=3)["text"]
    admin.decide(admin.approvals("pending")[0]["id"], True)
    clean_sync(admin)
    assert "concurrent edit" in page["storage"] and page["version"] == 4  # approved: now the page shows it again


def test_a_page_somebody_else_wrote_is_never_overwritten(admin, project, atlassian):
    theirs = atlassian.add_page("BRD", "<p>The team's own BRD page.</p>")
    doc = admin.add_artifact("BRD", "brd", "app", text=BRD)
    report = sync(admin)
    assert "already has a page titled “BRD”" in report["errors"][0]
    assert atlassian.pages[theirs]["storage"] == "<p>The team's own BRD page.</p>" and len(atlassian.pages) == 1

    # a person ties the two together: the page's text arrives as a proposal, like any other edit made there
    admin.import_page("app", theirs, artifact=doc["id"])
    assert clean_sync(admin)["imported"] == 1
    assert atlassian.pages[theirs]["version"] == 1
    assert "The team's own BRD page." in admin.artifact_text(doc["id"], version=2)["text"]
    with pytest.raises(HubError, match="already linked"):
        admin.import_page("app", theirs)


def test_import_an_existing_page_as_a_document(admin, agent, project, atlassian):
    storage = ('<h1>Runbook</h1><p>Restart with&nbsp;<code>systemctl restart app</code>.</p>'
               '<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">bash</ac:parameter>'
               '<ac:plain-text-body><![CDATA[curl -f localhost:8080/healthz && echo ok]]></ac:plain-text-body>'
               '</ac:structured-macro><ul><li>page <a href="https://status.acme.test">status</a></li></ul>')
    pid = atlassian.add_page("Ops / Runbook", storage)
    art = admin.import_page("app", f"https://acme.atlassian.net/wiki/spaces/ENG/pages/{pid}/Runbook", kind="doc")
    assert art["name"] == "Ops - Runbook" and art["current_version"] == 1
    text = admin.artifact_text(art["id"])["text"]
    assert "# Runbook" in text and "`systemctl restart app`" in text
    assert "curl -f localhost:8080/healthz && echo ok" in text and "bash" not in text
    assert "[status](https://status.acme.test)" in text
    writes = len(atlassian.writes)
    clean_sync(admin)
    assert len(atlassian.writes) == writes and len(atlassian.pages) == 1   # imported, not published back as a copy

    dev = agent("codex", "codex-cli", workspaces=["app"])
    with pytest.raises(HubError, match="403"):
        dev.import_page("app", pid)
    with pytest.raises(HubError, match="page id"):
        admin.import_page("app", "the runbook")
    with pytest.raises(HubError, match="404"):
        admin.import_page("app", "999999")


def test_publishing_can_be_switched_off_per_project(admin, atlassian):
    admin.create_workspace("app", "mahi80/app")
    admin.workspace_settings("app", twin={"confluence": {"space": "ENG", "publish": False}})
    admin.add_artifact("BRD", "brd", "app", text=BRD)
    clean_sync(admin)
    assert atlassian.pages == {}


def test_twin_from_the_terminal(hub, admin, atlassian, capsys):
    from agentcollab import cli
    base = ["--url", hub, "--token", ADMIN]
    admin.create_workspace("app", "mahi80/app")
    t = admin.create_task("app", "Add CSV export")
    cli.main([*base, "twin", "app", "--jira-project", "app", "--import-label", "", "--confluence-space", "ENG",
              "--confluence-parent", "77", "--sync"])
    out = capsys.readouterr().out
    assert "jira        https://acme.atlassian.net" in out and "sync: 1 created, 0 updated, 0 imported" in out
    assert "APP-1" in out and f"task #{t['id']}: Add CSV export" in out
    ws = admin.workspaces()[0]["twin"]
    assert ws["jira"]["import_label"] == "" and ws["confluence"] == {"space": "ENG", "parent": "77", "publish": True}

    key = atlassian.add_issue("Old ticket", "", "Task")
    admin.workspace_settings("app", twin={"confluence": {"space": "ENG"}})     # Jira mirroring off for a moment
    t2 = admin.create_task("app", "Docs")
    pid = atlassian.add_page("Runbook", "<p>restart it</p>")
    cli.main([*base, "twin", "app", "--link", str(t2["id"]), key, "--import-page", pid, "--kind", "notes"])
    out = capsys.readouterr().out
    assert "imported “Runbook” as document" in out and f"task #{t2['id']} ↔ {key}" in out
    assert admin.artifacts("app")[0]["kind"] == "notes"
    cli.main([*base, "twin", "app", "--off"])
    assert "not set for this project" in capsys.readouterr().out and admin.workspaces()[0]["twin"] == {}
    with pytest.raises(SystemExit, match="no workspace nope"):
        cli.main([*base, "twin", "nope"])


def test_twin_tab_in_the_ui(hub, admin, project, atlassian):
    c = httpx.Client(base_url=hub)
    c.post("/ui/login", data={"token": ADMIN})
    hx = {"HX-Request": "true"}
    t = admin.create_task("app", "Add <b>CSV</b> export")
    admin.add_artifact("BRD", "brd", "app", text=BRD)
    assert c.post("/ui/workspace/app/twin/sync?room=app").status_code == 403           # CSRF guard
    page = c.post("/ui/workspace/app/twin/sync?room=app", headers=hx).text
    assert "https://acme.atlassian.net/browse/APP-1" in page and ">APP-1</a>" in page
    assert f"task #{t['id']}: Add &lt;b&gt;CSV&lt;/b&gt; export" in page and "BRD “BRD”" in page
    assert "project <b>APP</b>" in page and "space <b>ENG</b>" in page and "Last sync" in page
    assert "Jira APP-1" in c.get("/ui/panel/tasks?room=app").text                      # the key is on the task card
    page = c.post("/ui/workspace/app/twin?room=app", headers=hx,
                  data={"jira_project": "ops", "import_label": "", "space": "ENG", "parent": "77"}).text
    assert "project <b>OPS</b>" in page and admin.workspaces()[0]["twin"]["jira"]["import_label"] == ""
    bad = c.post("/ui/workspace/app/twin?room=app", headers=hx, data={"jira_project": "not a key!"}).text
    assert "must be a Jira project key" in bad
    assert "Open a project room" in c.get("/ui/panel/twin?room=general").text


# ---------------------------------------------------------------- Data Center flavour and the clients themselves
@pytest.mark.parametrize("cloud", [True, False])
def test_both_atlassian_flavours(cloud):
    fake = FakeAtlassian(cloud=cloud)
    transport = httpx.MockTransport(fake.handler)
    email = fake.email if cloud else ""
    jira = Jira("https://acme.atlassian.net" if cloud else "https://jira.acme.test/rest/api/3/", email, "tok",
                transport)
    assert jira.url.endswith(("acme.test", "atlassian.net")) and jira.cloud is cloud and jira.enabled
    for i in range(120):
        fake.add_issue(f"issue {i}", labels=["agent-ready"] if i % 2 else [])
    found = jira.search('project = "APP" AND labels = "agent-ready" ORDER BY created ASC', limit=200)
    assert len(found) == 60 and found[0]["fields"]["summary"] == "issue 1"       # paged: tokens or offsets
    assert len(jira.search('project = "APP" ORDER BY created ASC', limit=70)) == 70
    for _ in range(130):
        fake.human_comment("APP-1", "x")
    assert len(jira.comments("APP-1")) == 130
    created = jira.create_issue("APP", "s" * 400, "d", "Task", ["a"])
    assert len(fake.issues[created["key"]]["fields"]["summary"]) == 250

    conf = Confluence("https://acme.atlassian.net" if cloud else "https://confluence.acme.test", email, "tok",
                      transport)
    assert conf.url.endswith("/wiki") is cloud
    page = conf.create_page("ENG", "Design", to_storage("# HLD\n\ntext"), parent="42")
    assert fake.pages[page["id"]]["parent"] == "42" and page["version"] == 1 and page["url"].startswith("https://")
    assert conf.find_page("ENG", "Design")["id"] == page["id"] and conf.find_page("ENG", "Nope") is None
    assert conf.update_page(page["id"], "Design", "<p>v2</p>", 2, "msg")["version"] == 2
    with pytest.raises(Exception, match="409"):
        conf.update_page(page["id"], "Design", "<p>stale</p>", 2)
    with pytest.raises(Exception, match="400"):
        conf.update_page(page["id"], "Design", "<p>not closed", 3)
    assert conf.get_page(page["id"])["body"] == "<p>v2</p>"
    assert fake.auth_failures == 0
    with pytest.raises(Exception, match="401"):
        Jira(jira.url, email, "wrong", transport).get_issue("APP-1")


def test_twin_on_data_center(database, tmp_path, fake_github):
    from fastapi.testclient import TestClient
    fake = FakeAtlassian(cloud=False)
    transport = httpx.MockTransport(fake.handler)
    app = create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files"),
                     jira=Jira("https://jira.acme.test", "", "tok", transport),
                     confluence=Confluence("https://confluence.acme.test", "", "tok", transport), twin_interval=3600)
    with TestClient(app) as c:
        h = {"X-Agent-Token": ADMIN}
        c.post("/api/workspaces", json={"name": "app", "repo": "mahi80/app"}, headers=h)
        c.put("/api/workspaces/app", json={"twin": {"jira": {"project": "APP"}, "confluence": {"space": "ENG"}}},
              headers=h)
        fake.add_issue("From the backlog", "do it", "Task", ["agent-ready"])
        c.post("/api/rooms/app/tasks", json={"title": "Hub task"}, headers=h)
        c.post("/api/artifacts", json={"name": "HLD", "kind": "spec", "workspace": "app", "text": "# HLD\n"}, headers=h)
        report = c.post("/api/workspaces/app/twin/sync", headers=h).json()["report"]
        assert report == {"created": 2, "updated": 0, "imported": 1, "errors": []}
        assert {i["fields"]["summary"] for i in fake.issues.values()} == {"From the backlog", "Hub task"}
        page = next(iter(fake.pages.values()))
        fake.human_edit_page(page["id"], "<h1>HLD</h1><p>edited on Data Center</p>", who="Priya")
        assert c.post("/api/workspaces/app/twin/sync", headers=h).json()["report"]["imported"] == 1
        arts = c.get("/api/artifacts", params={"workspace": "app"}, headers=h).json()
        assert "Edited in Confluence by Priya" in arts[0]["versions"][-1]["summary"]
        assert fake.auth_failures == 0


@pytest.mark.parametrize("text", [
    BRD, "", "plain", "a < b && c > d", "**unclosed bold and `tick", "| a | b |\n|---|---|\n| 1 | <2> |\n| only one",
    "```\n<script>alert('x')</script>\n```", "```unterminated\ncode", "1. one\n2) two\n- three\n* four\n\n---\n___",
    "# h1\n## h2\n####### seven hashes", "[x](https://e.test/?a=1&b=\"2\")", "ctrl\x00\x07\x1b chars \ud800 ￾",
    "tab\there\r\nwindows line", "|\n|\n|", "- \n-\n1.\n", "&amp; &lt; already escaped"])
def test_anything_becomes_well_formed_storage(text):
    storage = to_storage(text)
    ET.fromstring(f"<r>{storage}</r>")                 # noqa: S314 (Confluence refuses what is not well-formed)
    assert isinstance(from_storage(storage), str)
    for word in ("alert", "unclosed", "windows", "already"):
        if word in text:
            assert word in from_storage(storage)
