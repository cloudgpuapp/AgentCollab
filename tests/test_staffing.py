"""The architect sizes the team; the hub runs it within the limit a person set: it registers the agents the team
lacks, has a machine's daemon start a worker when there is work for it and stop one that has had none for a
while, and tells a person (and the architect) what waits and why."""

import asyncio
import json
import re
import subprocess
import sys
import time

import httpx
import pytest

from agentcollab import cli, staffing
from agentcollab import daemon as daemons
from agentcollab.daemon import Daemon
from agentcollab.mcp_server import build
from agentcollab.sdk import Client, HubError
from agentcollab.store import StoreError
from agentcollab.worker import Worker

from .conftest import ADMIN

SLEEPER = [sys.executable, "-c", "import time; time.sleep(120)"]
PLAN = [{"key": "t1", "title": "Orders API", "role": "backend"},
        {"key": "t2", "title": "Export job", "role": "backend"},
        {"key": "t3", "title": "Wire the export button", "role": "backend", "depends_on": ["t1", "t2"]}]


@pytest.fixture
def machine(admin, hub, tmp_path, monkeypatch):
    """A daemon whose "workers" are small programs it really starts and stops. `has` is what is on its PATH."""
    has = {"claude", "qwen", "codex", "gemini"}
    monkeypatch.setattr(daemons.shutil, "which", lambda program: f"/usr/bin/{program}" if program in has else None)
    admin.create_workspace("shop", "mahi80/shop")
    started = []

    class Fake(Daemon):
        def spawn(self, argv, env, log_path):
            started.append(argv[3:])
            return subprocess.Popen(SLEEPER)

        def as_agent(self, name):
            """The agent as its worker on this machine would talk to the hub."""
            return Client(hub, self.tokens[name], workspace="shop", client="worker:test", instance=f"laptop:{name}")
    d = Fake(admin, {"shop": str(tmp_path / "shop")}, name="laptop", log_dir=tmp_path / "logs", log=lambda *_: None,
             accept=16)
    d.started, d.has = started, has
    yield d
    d.shutdown()


def states(view):
    return {m["name"]: m["state"] for m in view["members"]}


def test_a_team_is_checked_and_can_be_worked_out_from_a_plan():
    team, left_out = staffing.check_team([{"role": "Backend", "count": 2}, {"role": "backend", "preset": "codex"},
                                          {"role": "qa", "count": 0}, {"role": "reviewer"}])
    assert team == [{"role": "backend", "count": 3, "preset": "codex"},
                    {"role": "reviewer", "count": 1, "preset": ""}] and left_out == []
    assert staffing.words(team) == "3 backend (codex), 1 reviewer"
    for wrong, why in (([{"role": "wizard"}], "no role 'wizard'"), ([{"role": "qa", "count": 9}], "at most 6"),
                       ([{"role": "qa", "preset": "emacs"}], "unknown CLI"), ("two of each", "a list of"),
                       ([{"role": "qa", "count": "many"}], "must be a number"),
                       ([{"role": r, "count": 6} for r in ("qa", "ml", "ux", "dba", "iam")], "at most 24 agents")):
        with pytest.raises(StoreError, match=why):
            staffing.check_team(wrong)
    # a model wrote it into its plan: what is wrong is left out and named, the rest is kept
    team, left_out = staffing.check_team([{"role": "wizard"}, {"role": "qa", "count": 9, "preset": "emacs"}, "x"],
                                         strict=False)
    assert team == [{"role": "qa", "count": 6, "preset": ""}] and len(left_out) == 4

    tasks = [{"key": "a", "requires": ["role:backend"]}, {"key": "b", "requires": ["role:backend"]},
             {"key": "c", "requires": ["role:frontend"], "depends_on": ["a"]},
             {"key": "d", "requires": ["code"], "depends_on": ["a", "b"]}, {"key": "e", "requires": ["role:wizard"]}]
    # two backend tasks can run side by side; the third (no role named) comes after them, so two are enough
    assert staffing.team_for(tasks) == [{"role": "backend", "count": 2, "preset": ""},
                                        {"role": "frontend", "count": 1, "preset": ""},
                                        {"role": "reviewer", "count": 1, "preset": ""}]
    assert staffing.team_for(tasks, review=False)[-1]["role"] == "frontend"
    assert staffing.team_for([{"key": str(i), "requires": ["role:qa"]} for i in range(9)], False) == [
        {"role": "qa", "count": 3, "preset": ""}]                       # never more than three by itself
    assert staffing.team_for([{"key": "a", "requires": ["role:architect"]}]) == [
        {"role": "architect", "count": 1, "preset": ""}]                # an architect can review


def test_the_hub_staffs_a_project_within_the_limit(machine, admin, hub_app):
    with pytest.raises(HubError, match="less than or equal to 16"):
        admin.set_staffing("shop", max_agents=40)
    view = admin.set_staffing("shop", max_agents=2)
    # nobody can plan yet, so the team is led by an architect; it is not started while there is nothing to do
    assert view["limit"] == 2 and view["team"] == [{"role": "architect", "count": 1, "preset": ""}]
    assert states(view) == {"shop-architect": "stopped"} and view["members"][0]["managed"]
    machine.step()
    assert machine.started == []

    plan = admin.new_requirement("shop", "CSV export of orders", "Admins export what they see.")
    machine.step()                                                   # work for the architect: its worker starts
    assert machine.started == [["worker", "--preset", "claude", "--repo", machine.repos["shop"], "--workspace",
                                "shop", "--ask-permission"]]
    arch = machine.as_agent("shop-architect")
    assert arch.claim()["id"] == plan["id"]
    arch.submit_plan(plan["id"], "Two APIs, then the button.", PLAN,
                     team=[{"role": "backend", "count": 2}, {"role": "reviewer"}, {"role": "wizard"}])
    ask = next(a for a in admin.approvals("pending") if a["kind"] == "plan")
    assert "👥 Team: 2 backend, 1 reviewer" in ask["detail"] and "no role 'wizard'" in ask["detail"]
    admin.decide(ask["id"], True)

    # the team is registered; two may run: the architect (it leads while work is open) and one backend
    view = admin.team("shop")
    assert states(view) == {"shop-architect": "starting", "shop-backend": "starting", "shop-backend-2": "stopped",
                            "shop-reviewer": "stopped"}          # "starting" until its machine says it runs
    assert view["size"] == 4 and view["running"] == 2 and [m["managed"] for m in view["members"]] == [True] * 4
    t1, t2, t3 = (t for t in admin.tasks("shop") if t["kind"] == "work")
    assert view["waiting"] == [{"id": t2["id"], "title": "Export job", "kind": "work", "needs": "role:backend",
                                "why": "limit", "able": ["shop-backend", "shop-backend-2"]}]
    assert [a["kind"] for a in view["attention"]] == ["limit"]
    assert "1 task waits: 2 agents may run at once here and all are busy" in view["attention"][0]["text"]
    more = next(a for a in admin.approvals("pending") if a["kind"] == "team")
    assert more["id"] == view["ask"] and more["requester"] == "shop-architect"
    assert more["action"] == "Let the hub run up to 4 agents for shop (now 2)"
    assert "Team: 1 architect, 2 backend, 1 reviewer." in more["detail"] and "For plan #" in more["detail"]
    assert f"1 task waits (#{t2['id']}): 2 may run at once and all are busy." in more["detail"]
    assert "Approve: up to 4 of the team run at once." in more["detail"]
    machine.step()
    assert [a[2] for a in machine.started] == ["claude", "qwen"]
    machine.step()
    assert states(admin.team("shop"))["shop-architect"] == "idle" and states(admin.team("shop"))[
        "shop-backend"] == "idle"

    admin.decide(more["id"], True)                                   # a person raises the limit: the rest starts
    assert admin.team("shop")["limit"] == 4
    machine.step()
    assert [a[2] for a in machine.started] == ["claude", "qwen", "qwen"]
    machine.step()
    view = admin.team("shop")
    assert states(view)["shop-backend-2"] == "idle" and view["waiting"] == [] and view["ask"] is None

    b1, b2 = machine.as_agent("shop-backend"), machine.as_agent("shop-backend-2")
    assert b1.claim()["id"] == t1["id"] and b2.claim()["id"] == t2["id"]
    view = admin.team("shop")
    assert states(view)["shop-backend"] == "working" and view["members"][1]["tasks"][0]["title"] == "Orders API"
    b1.complete(t1["id"], "done")
    b2.complete(t2["id"], "done")
    assert b1.claim()["id"] == t3["id"]
    b1.complete(t3["id"], "done")

    # nothing left: the count to being stopped starts, and 15 minutes later the workers are stopped
    machine.step()
    assert {r.agent for r in machine.running.values()} == {"shop-architect", "shop-backend", "shop-backend-2"}
    hub_app.state.staffing.clock = lambda: time.time() + 16 * 60
    machine.step()
    machine.step()
    assert not machine.running and set(states(admin.team("shop")).values()) == {"stopped"}
    said = [m["text"] for m in admin.messages("shop", limit=100)]
    assert "👥 On the team now: shop-backend, shop-backend-2, shop-reviewer. Each is started when there is work " \
           "for it." in said
    assert f"▶️ Starting shop-backend for #{t1['id']} on laptop" in said
    assert "💤 Stopped shop-backend-2: nothing for it for 15 min" in said
    assert {"team.limit", "team.set", "team.enlist", "team.start", "team.stop"} <= {e["action"] for e in admin.audit()}

    hub_app.state.staffing.clock = time.time                         # new work: the one that can take it starts
    again = admin.create_task("shop", "Fix the export encoding", requires=["role:backend"])
    machine.step()
    assert [(r.agent, r.state) for r in machine.running.values()] == [("shop-backend", "running")]
    admin.set_staffing("shop", max_agents=0)                         # the hub runs nobody here any more
    machine.step()
    machine.step()
    assert not machine.running and admin.team("shop")["waiting"][0]["id"] == again["id"]


def test_a_team_beyond_the_limit_is_put_to_a_person_once(admin, agent, hub):
    admin.create_workspace("shop", "mahi80/shop")
    admin.create_workspace("blog", "mahi80/blog")
    lead = Client(hub, admin.register("lead", "claude-code", roles=["architect"], workspaces=["shop"])["token"])
    coder = agent("coder", "qwen-code", workspaces=["shop"])
    team = [{"role": "backend", "count": 2}, {"role": "qa"}]
    with pytest.raises(HubError, match="only a lead, an admin or an orchestrator of shop"):
        coder.propose_team("shop", team)
    with pytest.raises(HubError, match="lead is not allowed in workspace blog"):     # not its project at all
        lead.propose_team("blog", team)
    with pytest.raises(HubError, match="no role 'wizard'"):
        lead.propose_team("shop", [{"role": "wizard"}])
    with pytest.raises(HubError, match="403"):
        lead.set_staffing("shop", max_agents=9)                      # the limit is a person's to set

    view = lead.propose_team("shop", team, "Two APIs in parallel, then tests.")
    # the hub runs nobody here (limit 0): the team is kept as what the architect asks for, nothing is registered
    assert view["limit"] == 0 and view["asked_for"] == [{"role": "backend", "count": 2, "preset": ""},
                                                         {"role": "qa", "count": 1, "preset": ""}]
    assert states(view) == {"lead": "online", "coder": "online"} and view["size"] == 3   # sessions, not workers
    ask = admin.approval(view["ask"])
    assert ask["action"] == "Let the hub run up to 3 agents for shop" and ask["kind"] == "team"
    assert "Two APIs in parallel" in ask["detail"] and "you add and start agents yourself" in ask["detail"]
    admin.decide(ask["id"], False, "I start them myself")
    assert lead.propose_team("shop", team)["ask"] is None            # the same question is not put again
    assert lead.propose_team("shop", [{"role": "backend"}])["ask"] is None
    bigger = lead.propose_team("shop", team + [{"role": "frontend"}])["ask"]     # a bigger team is a new question
    newer = lead.propose_team("shop", team + [{"role": "frontend", "count": 2}])["ask"]
    assert [a["id"] for a in admin.approvals("pending")] == [newer] and admin.approval(bigger)["status"] == "rejected"
    admin.decide(newer, True)
    view = admin.team("shop")
    assert view["limit"] == 5 and set(states(view)) == {
        "lead", "coder", "shop-backend", "shop-backend-2", "shop-qa", "shop-frontend", "shop-frontend-2"}
    # a person's own word needs no approval, and only shapes the team: what may run at once is the limit
    view = admin.propose_team("shop", [{"role": "backend", "count": 6}, {"role": "qa", "count": 2}])
    assert view["ask"] is None and view["limit"] == 5 and view["size"] == 8 and len(view["members"]) == 12
    assert admin.workspaces()[1]["staffing"]["team_by"] == "mahi"


def test_a_plan_whose_tasks_are_all_merged_says_so(admin, agent, hub):
    admin.create_workspace("shop", "mahi80/shop", ci_required=False, review_required=False)
    lead = Client(hub, admin.register("lead", "claude-code", roles=["architect"], workspaces=["shop"])["token"],
                  workspace="shop")
    dev = Client(hub, admin.register("be", "qwen-code", roles=["backend"], workspaces=["shop"])["token"],
                 workspace="shop")
    for who in (lead, dev):
        who.join("shop")
    plan = admin.new_requirement("shop", "CSV export")
    lead.claim(task_id=plan["id"])
    lead.submit_plan(plan["id"], "", PLAN[:2])
    admin.decide(next(a for a in admin.approvals("pending") if a["kind"] == "plan")["id"], True)
    for _ in range(2):
        t = dev.claim()
        dev.open_pr(t["id"])
        admin.merge(t["id"])
    said = [m["text"] for m in admin.messages("shop", limit=50)]
    assert f"🏁 All 2 tasks of plan #{plan['id']} are done: CSV export @here" in said
    assert not [s for s in said if "subtasks of" in s]              # a plan has no branch for anybody to finish


def test_the_orchestrator_hands_out_the_projects_work(admin, agent, hub):
    admin.create_workspace("shop", "mahi80/shop")
    lead = Client(hub, admin.register("lead", "claude-code", roles=["architect"], workspaces=["shop"])["token"])
    be = Client(hub, admin.register("be", "qwen-code", roles=["backend"], workspaces=["shop"])["token"])
    agent("other", "codex-cli", workspaces=[])
    t = admin.create_task("shop", "Orders API", requires=["role:backend"])
    loose = admin.create_task("general", "Tidy the wiki")
    with pytest.raises(HubError, match="only a lead, an admin or an orchestrator of shop"):
        be.reassign(t["id"], "be")
    with pytest.raises(HubError, match="other is not on the team of shop"):
        lead.reassign(t["id"], "other")
    with pytest.raises(HubError, match="belongs to no project"):
        lead.reassign(loose["id"], "be")
    got = lead.reassign(t["id"], "be", "you know the orders schema")
    assert got["assignee"] == "be" and got["status"] == "open"
    assert "lead: you know the orders schema" in admin.task(t["id"])["progress"]
    assert lead.reassign(t["id"], "any")["assignee"] == "any"
    assert admin.reassign(loose["id"], "other")["assignee"] == "other"   # a person hands out anything


def test_a_machine_gets_a_cli_it_has_and_work_waits_for_a_machine(machine, admin):
    machine.has.clear()
    machine.has.update({"claude"})                                   # qwen is not on this machine
    admin.set_staffing("shop", max_agents=3)
    admin.propose_team("shop", [{"role": "backend"}, {"role": "mobile", "preset": "gemini"}])
    t = admin.create_task("shop", "Orders API", requires=["role:backend"])
    orphan = admin.create_task("shop", "Threat model", requires=["role:secops"])
    view = admin.team("shop")
    # no daemon has reported yet: the worker is wanted and waits for a machine, and the view says what to do
    assert states(view)["shop-backend"] == "waiting for a machine" and view["machines"] == []
    kinds = {a["kind"]: a["text"] for a in view["attention"]}
    assert kinds["nobody"] == f"Nobody on the team can take role:secops work: #{orphan['id']}"
    assert "agentcollab daemon --repo shop=/path/to/clone" in kinds["machine"]
    with pytest.raises(HubError, match="no machine 'desk' has reported"):
        admin.set_staffing("shop", machine="desk")

    machine.step()
    assert machine.started == [["worker", "--preset", "claude", "--repo", machine.repos["shop"], "--workspace",
                                "shop", "--ask-permission"]]
    assert next(a for a in admin.agents() if a["name"] == "shop-backend")["runtime"] == "claude-code"
    said = [m["text"] for m in admin.messages("shop", limit=50)]
    assert f"▶️ Starting shop-backend for #{t['id']} on laptop, with claude (qwen is not on that machine)" in said
    view = admin.team("shop")
    assert view["machines"] == [{"name": "laptop", "online": True, "clis": ["claude"], "has_clone": True,
                                 "owner": "mahi", "accept": 16, "takes": True, "load": 1}]
    assert "machine" not in {a["kind"] for a in view["attention"]}
    assert admin.set_staffing("shop", machine="laptop")["machine"] == "laptop"

    machine.as_agent("shop-backend").claim()
    admin.propose_team("shop", [{"role": "mobile"}])                 # the team has no backend any more
    machine.step()
    assert len(machine.running) == 1                                 # … but it finishes what it is working on
    machine.as_agent("shop-backend").complete(t["id"], "done")
    machine.step()
    machine.step()
    assert not machine.running
    assert "💤 Stopped shop-backend: the team no longer has a place for it" in [
        m["text"] for m in admin.messages("shop", limit=50)]


def test_a_person_runs_some_and_the_hub_the_rest(machine, admin, hub):
    own = Client(hub, admin.register("be", "qwen-code", roles=["backend"], workspaces=["shop"])["token"],
                 workspace="shop", client="worker:qwen", instance="desk:be")
    admin.register("lead", "claude-code", roles=["architect"], workspaces=["shop"])
    admin.set_staffing("shop", max_agents=2, supervise=True)
    view = admin.propose_team("shop", [{"role": "backend", "count": 2}])
    # one backend is there already, so one is added; a person's architect leads, so the hub adds none
    assert set(states(view)) == {"be", "lead", "shop-backend"} and view["size"] == 1
    assert view["team"] == [{"role": "backend", "count": 2, "preset": ""}]
    a, b = admin.create_task("shop", "A", requires=["role:backend"]), admin.create_task(
        "shop", "B", requires=["role:backend"])
    machine.step()
    assert [x[2] for x in machine.started] == ["qwen"]               # nobody's own worker is asking: the hub's starts
    own.join("shop")
    assert own.claim()["id"] == a["id"]                              # a person's own worker takes one
    view = admin.team("shop")
    assert states(view)["be"] == "working" and not view["members"][0]["managed"]
    assert machine.as_agent("shop-backend").claim()["id"] == b["id"]
    assert admin.team("shop")["waiting"] == []
    with pytest.raises(HubError, match="invalid machine name"):
        admin.start_agent("be", "", "qwen")                          # only the hub's own may wait for a machine


def test_work_that_waits_for_an_agent_nobody_runs_is_said(admin, agent):
    admin.create_workspace("shop", "mahi80/shop")
    admin.register("be", "qwen-code", roles=["backend"], workspaces=["shop"])
    admin.register("be2", "codex-cli", roles=["backend"], workspaces=["shop"])
    admin.register("lead", "claude-code", roles=["architect"], workspaces=["shop"])
    a = admin.create_task("shop", "Orders API", requires=["role:backend"])
    b = admin.create_task("shop", "High-level design", assignee="lead")
    view = admin.team("shop")
    assert states(view) == {"lead": "not running", "be": "not running", "be2": "not running"}
    assert [(w["id"], w["why"], w["able"]) for w in view["waiting"]] == [
        (a["id"], "away", ["be", "be2"]), (b["id"], "away", ["lead"])]
    assert [x["text"] for x in view["attention"]] == [
        f"#{a['id']} waits for be or be2: none of them has a worker running",
        f"#{b['id']} waits for lead, which has no worker running"]


def test_the_architect_can_supervise_and_is_started_for_it(machine, admin):
    admin.set_staffing("shop", max_agents=3, supervise=True)
    t = admin.create_task("shop", "Orders API", requires=["role:backend"])
    admin.propose_team("shop", [{"role": "backend"}])
    machine.step()
    assert sorted(a[0] + ":" + a[2] for a in machine.started) == ["orchestrate:claude", "worker:claude", "worker:qwen"]
    assert ["orchestrate", "--preset", "claude", "--repo", machine.repos["shop"], "--workspace", "shop"] in \
        machine.started
    machine.step()
    lead = next(m for m in admin.team("shop")["members"] if m["name"] == "shop-architect")
    assert (lead["state"], lead["supervisor"], lead["leads"]) == ("idle", "running", True)
    row = next(f for f in admin.fleet()["agents"] if f["agent"] == "shop-architect")
    assert row["supervise"] and row["managed"] and row["supervisor"] == "running" and row["state"] == "running"
    admin.set_staffing("shop", supervise=False)                      # no longer: only the supervisor is stopped
    machine.step()
    assert sorted(len(k) for k in machine.running) == [2, 2]
    machine.as_agent("shop-backend").claim()
    machine.as_agent("shop-backend").complete(t["id"], "done")


def stand_in(tmp_path, reply):
    """An agent CLI that answers `reply` whatever it is asked, and keeps what it was asked."""
    asked, said = tmp_path / "asked.txt", tmp_path / "reply.txt"
    said.write_text(reply, encoding="utf-8")
    program = ("import sys, pathlib; f = open(sys.argv[2], 'a', encoding='utf-8'); f.write(sys.argv[1] + '\\f'); "
               "sys.stdout.write(pathlib.Path(sys.argv[3]).read_text(encoding='utf-8'))")
    return [sys.executable, "-c", program, "{prompt}", str(asked), str(said)], asked


def test_the_planner_is_asked_for_a_team_and_its_answer_reaches_the_plan(admin, hub, tmp_path):
    admin.create_workspace("shop", "mahi80/shop")
    arch = Client(hub, admin.register("arch", "claude-code", roles=["architect"], workspaces=["shop"])["token"],
                  workspace="shop")
    arch.join("shop")
    reply = ('{"summary": "API first", "tasks": [{"key": "t1", "title": "Orders API", "role": "backend"}], '
             '"team": [{"role": "backend", "count": 2}, {"role": "qa"}]}')
    command, asked = stand_in(tmp_path, reply)
    worker = Worker(client=arch, command=command, workspace="shop", poll_wait=0, log=lambda *_: None)
    admin.new_requirement("shop", "CSV export of orders")
    worker.step(wait=0)
    prompt = asked.read_text(encoding="utf-8")
    assert "You decide the shape of the team. A person is asked before the hub starts any agent for this project." \
        in prompt and "Roles: architect, backend, frontend" in prompt and '"team": [{"role": "backend"' in prompt
    ask = next(a for a in admin.approvals("pending") if a["kind"] == "plan")
    assert "👥 Team: 2 backend, 1 qa" in ask["detail"]
    admin.decide(ask["id"], True, plan=[{"key": "t1", "title": "Orders API v2", "role": "backend"}])
    # a person edited the tasks; the team is still the architect's, and (the hub runs nobody here) it is asked for
    team = next(a for a in admin.approvals("pending") if a["kind"] == "team")
    assert team["action"] == "Let the hub run up to 3 agents for shop" and team["requester"] == "arch"
    assert admin.team("shop")["asked_for"] == [{"role": "backend", "count": 2, "preset": ""},
                                               {"role": "qa", "count": 1, "preset": ""}]

    admin.decide(team["id"], True)
    asked.write_text("")
    admin.new_requirement("shop", "Audit log")
    worker.step(wait=0)
    assert "The hub starts agents for this project by itself, 3 at once at most." in asked.read_text(encoding="utf-8")


def test_a_plan_without_a_team_gets_one_worked_out_where_the_hub_staffs(admin, hub):
    admin.create_workspace("shop", "mahi80/shop")
    admin.create_workspace("blog", "mahi80/blog")
    leads = {ws: Client(hub, admin.register(f"{ws}-lead", "claude-code", roles=["architect"],
                                            workspaces=[ws])["token"], workspace=ws) for ws in ("shop", "blog")}
    admin.set_staffing("shop", max_agents=4)                         # a person's architect leads: the hub adds none
    for ws, lead in leads.items():
        lead.join(ws)
        plan = admin.new_requirement(ws, "CSV export")
        lead.claim(task_id=plan["id"])
        lead.submit_plan(plan["id"], "", PLAN + [{"key": "t4", "title": "Export page", "role": "frontend"}])
    shop, blog = sorted((a for a in admin.approvals("pending") if a["kind"] == "plan"), key=lambda a: a["room"],
                        reverse=True)
    assert "👥 Team, worked out from the tasks: 2 backend, 1 frontend, 1 reviewer" in shop["detail"]
    assert "👥" not in blog["detail"]                                 # the hub runs nobody there: no team is made up
    admin.decide(shop["id"], True)
    admin.decide(blog["id"], True)
    view = admin.team("shop")
    assert view["team_by"] == "agentcollab" and view["ask"] is None and view["team_why"].startswith("Worked out")
    assert set(states(view)) == {"shop-lead", "shop-backend", "shop-backend-2", "shop-frontend", "shop-reviewer"}
    assert admin.team("blog")["asked_for"] == [] and set(states(admin.team("blog"))) == {"blog-lead"}
    assert [a for a in admin.approvals("pending") if a["kind"] == "team"] == []
    # a second plan only ever adds to the team
    plan = admin.new_requirement("shop", "Mobile app")
    lead = Client(hub, admin.rotate_token("shop-lead"), workspace="shop")
    lead.claim(task_id=plan["id"])
    lead.submit_plan(plan["id"], "", [{"key": "m1", "title": "App shell", "role": "mobile"}])
    admin.decide(next(a for a in admin.approvals("pending") if a["kind"] == "plan")["id"], True)
    assert admin.team("shop")["asked_for"] == [
        {"role": "backend", "count": 2, "preset": ""}, {"role": "frontend", "count": 1, "preset": ""},
        {"role": "reviewer", "count": 1, "preset": ""}, {"role": "mobile", "count": 1, "preset": ""}]


def test_the_orchestrator_decides_what_the_team_view_puts_to_it(admin, hub, tmp_path):
    admin.create_workspace("shop", "mahi80/shop")
    lead = Client(hub, admin.register("lead", "claude-code", roles=["architect"], workspaces=["shop"])["token"],
                  workspace="shop", client="orchestrate:test", instance="desk:lead")
    be = Client(hub, admin.register("be", "qwen-code", roles=["backend"], workspaces=["shop"])["token"],
                workspace="shop", client="worker:qwen", instance="desk:be")
    be.join("shop")
    stuck = admin.create_task("shop", "Orders API", requires=["role:backend"])
    be.claim(task_id=stuck["id"])
    be.complete(stuck["id"], "the orders table has no export column", "blocked")
    app = admin.create_task("shop", "App shell", requires=["role:mobile"])
    plain = admin.create_task("shop", "Export job", requires=["role:backend"])
    view = admin.team("shop")
    assert {a["key"]: a["text"] for a in view["attention"]} == {
        "nobody:role:mobile": f"Nobody on the team can take role:mobile work: #{app['id']}",
        f"blocked:{stuck['id']}": f"#{stuck['id']} Orders API is blocked: the orders table has no export column"}

    reply = (f"I looked at the team.\nTEAM backend=1 mobile=1\nWHY the app needs a mobile build\n"
             f"ASSIGN #{plain['id']} @be\nRESUME {stuck['id']} add the column in a migration first\n"
             f"SAY Please let the hub run the mobile agent.\nASSIGN 99999 be\nASSIGN {plain['id']} mahi\n")
    command, asked = stand_in(tmp_path, reply)
    notes = []
    worker = Worker(client=lead, command=command, workspace="shop", poll_wait=0, supervisor=True, log=notes.append)
    assert worker.lead_once() == 4                                   # the two it may not do are left, and said
    assert len(notes) == 2 and "ASSIGN 99999 be was not done" in notes[0] and "not on the team" in notes[1]
    prompt = asked.read_text(encoding="utf-8")
    assert "You are the ORCHESTRATOR of project shop" in prompt and "- be [backend] idle" in prompt
    assert f"- Nobody on the team can take role:mobile work: #{app['id']}" in prompt
    assert "the hub starts none of them; a person does, or lets the hub" in prompt

    assert admin.task(plain["id"])["assignee"] == "be"
    again = admin.task(stuck["id"])
    assert again["status"] == "claimed" and "lead resumed: add the column in a migration first" in again["progress"]
    assert "🧭 Please let the hub run the mobile agent." in [m["text"] for m in admin.messages("shop", limit=20)]
    ask = next(a for a in admin.approvals("pending") if a["kind"] == "team")
    assert ask["action"] == "Let the hub run up to 1 agent for shop" and "the app needs a mobile build" in ask["detail"]
    assert worker.lead_once() == 0 and prompt == asked.read_text(encoding="utf-8")   # nothing new: no model run
    admin.decide(ask["id"], True)
    assert "shop-mobile" in states(admin.team("shop"))


def test_the_team_from_the_command_line_and_as_mcp_tools(admin, hub, capsys):
    admin.create_workspace("shop", "mahi80/shop")
    run = ["--url", hub, "--token", ADMIN, "staff", "shop"]
    cli.main(run)
    assert ": the hub starts nobody here: you do (give it a limit with --max N)" in capsys.readouterr().out
    cli.main(run + ["--max", "3", "--team", "backend=2", "reviewer", "--why", "two APIs side by side", "--supervise"])
    out = re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    assert "shop: the hub runs up to 3 at once (0 now), on any machine with its clone" in out
    assert "team: 1 architect, 2 backend, 1 reviewer  mahi: two APIs side by side" in out
    assert re.search(r"shop-backend-2 +backend +qwen +stopped +run by the hub", out)
    assert admin.team("shop")["supervise"] is True
    t = admin.create_task("shop", "Threat model", requires=["role:secops"])
    cli.main(run + ["--no-supervise", "--idle", "30"])
    out = re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    assert f"waits #{t['id']} Threat model (role:secops): nobody on the team can take it" in out
    assert f"! Nobody on the team can take role:secops work: #{t['id']}" in out
    view = admin.team("shop")
    assert (view["supervise"], view["idle_minutes"]) == (False, 30)
    with pytest.raises(SystemExit, match="ROLE=COUNT"):
        cli.main(run + ["--team", "backend=two"])

    lead = Client(hub, admin.rotate_token("shop-architect"), workspace="shop")
    server = build(lead)

    async def tools():
        async def call(name, **args):
            res = await server.call_tool(name, args)
            if isinstance(res, tuple):
                res = res[0]
            return getattr(res, "content", res)[0].text
        assert {"team_status", "propose_team", "assign_task"} <= {x.name for x in await server.list_tools()}
        seen = json.loads(await call("team_status"))
        assert seen["limit"] == 3 and seen["attention"][0]["kind"] == "nobody"
        after = json.loads(await call("propose_team", reason="the threat model needs its specialist", team=[
            {"role": "backend", "count": 2}, {"role": "reviewer", "count": 1}, {"role": "secops", "count": 1}]))
        assert "shop-secops" in {m["name"] for m in after["members"]} and after["waiting"] == []
        assert json.loads(await call("assign_task", task_id=t["id"], agent="shop-secops", note="yours"))[
            "assignee"] == "shop-secops"
        assert "is not on the team of shop" in await call("assign_task", task_id=t["id"], agent="mahi")
    asyncio.run(tools())
    # five on the team and three may run at once: nobody is asked while no work waits because of it …
    assert [a for a in admin.approvals("pending") if a["kind"] == "team"] == []
    for title, role in (("Orders API", "backend"), ("Export job", "backend"), ("Review the API", "reviewer")):
        last = admin.create_task("shop", title, requires=[f"role:{role}"])
    view = admin.set_staffing("shop")                                # (any round of the hub's does this)
    assert [(w["id"], w["why"]) for w in view["waiting"]] == [(last["id"], "limit")]
    ask = admin.approval(view["ask"])                                # … and then a person is, with what waits
    assert ask["action"] == "Let the hub run up to 5 agents for shop (now 3)" and ask["requester"] == "shop-architect"
    assert "the threat model needs its specialist" in ask["detail"] and "3 run at once at most" in ask["detail"]
    assert f"1 task waits (#{last['id']}): 3 may run at once and all are busy." in ask["detail"]
    admin.decide(ask["id"], False, "three is what this machine can take")
    assert admin.set_staffing("shop")["ask"] is None                 # a "no" stands: the same is not asked again
    newer = lead.propose_team("shop", [{"role": "backend", "count": 2}, {"role": "reviewer"}, {"role": "secops"},
                                       {"role": "qa"}])["ask"]       # a bigger team is a new question
    assert newer and admin.approval(newer)["action"] == "Let the hub run up to 6 agents for shop (now 3)"
    view = admin.set_staffing("shop", max_agents=4)                  # a person who sets the number has answered it
    assert view["ask"] is None and view["waiting"] == [] and admin.approval(newer)["status"] == "rejected"
    assert admin.approval(newer)["reason"] == "the limit was set to 4 by mahi"


HX = {"HX-Request": "true"}


def signed_in(hub, token=ADMIN):
    c = httpx.Client(base_url=hub, follow_redirects=False)
    assert c.post("/ui/login", data={"token": token}).status_code == 303
    return c


def test_the_team_on_the_work_tab(machine, admin, hub):
    c = signed_in(hub)
    page = c.get("/ui/panel/work?room=shop").text
    assert "👥 Team" in page and "You start the agents here" in page and "Let the hub run the team" in page
    assert "Nobody is on this project yet." in page and 'name="max_agents" min="0" max="16" value="0"' in page
    assert "👥 Team" not in c.get("/ui/panel/work?room=general").text      # a room that is no project has no team

    url = "/ui/workspace/shop/staffing?room=shop&back=work"
    r = c.post(url, headers=HX, data={"max_agents": "2", "supervised": "1", "supervise": "1"})
    assert "🤖 The hub runs up to 2 at once" in r.text and "0 running now" in r.text
    assert "<b>shop-architect</b>" in r.text and "stopped: starts when there is work for it" in r.text
    assert admin.team("shop")["supervise"] is True
    assert "⚠️ Give the number of agents as digits." in c.post(url, headers=HX, data={"max_agents": "two"}).text
    assert "⚠️" in c.post(url, headers=HX, data={"max_agents": "99"}).text and admin.team("shop")["limit"] == 2
    c.post(url, headers=HX, data={"supervised": "1"})                     # the box unticked; the number untouched
    assert (admin.team("shop")["supervise"], admin.team("shop")["limit"]) == (False, 2)
    assert c.post(url, data={"max_agents": "5"}).status_code == 403       # not from a page of ours
    assert httpx.post(f"{hub}{url}", headers=HX, data={"max_agents": "5"}).status_code == 401

    for title, role in (("Orders API", "backend"), ("Export job", "backend"), ("Test plan", "qa")):
        admin.create_task("shop", title, requires=[f"role:{role}"])
    orphan = admin.create_task("shop", "Threat model", requires=["role:secops"])
    lead = Client(hub, admin.rotate_token("shop-architect"), workspace="shop")
    lead.propose_team("shop", [{"role": "backend", "count": 2}, {"role": "qa"}], "APIs side by side, then tests")
    machine.step()
    machine.step()
    page = c.get("/ui/panel/work?room=shop").text
    card = page.split('<article class="card team">')[1].split("</article>")[0]
    assert "2 backend, 1 qa" in card and "asked for by shop-architect: APIs side by side, then tests" in card
    assert '<li class="idle"><span class="avwrap">' in card and '<span class="dot online"></span></span>' in card
    assert '<span class="av t-green sm" aria-hidden="true">⚙️</span>' in card and "backend, qwen on laptop" in card
    assert "🤖 hub</span>" in card and "🔔 The team needs more agents than may run" in card
    assert f"#{orphan['id']} Threat model" in card and "nobody on the team can take it" in card
    needs = page.split('<section class="needs">')[1].split("</section>")[0]
    assert "👥 Team" in needs and "Let the hub run up to 4 agents for shop (now 2)" in needs
    ask = admin.team("shop")["ask"]
    r = c.post(f"/ui/approval/{ask}/decide?approve=1&room=shop&back=work", headers=HX)
    assert "🤖 The hub runs up to 4 at once" in r.text and "The team needs more agents" not in r.text
    side = c.get("/ui/sidebar?room=shop").text
    row = side.split("shop-backend-2")[1].split('class="item who"')[0]
    assert "🤖 run by the hub" in row and "/ui/fleet/" not in row                # the hub starts it, not a button
    assert "👥 Team" not in c.get("/").text                                       # nothing waits for the person now

    machine.has.clear()                                                         # the machine lost its CLIs
    admin.machine_heartbeat("laptop", "laptop", "0.15.0", machine.repos, [
        {"agent": "shop-backend", "workspace": "", "command": "worker", "state": "cannot run", "restarts": 0,
         "error": "`qwen` is not on this machine's PATH"}], [], accept=16)
    card = c.get("/ui/panel/work?room=shop").text.split('<article class="card team">')[1]
    assert '<li class="cannot-run"><span class="avwrap">' in card and '<span class="dot bad"></span></span>' in card
    assert "⚠️ cannot run: `qwen` is not on this machine&#39;s PATH" in card
    assert "⚠️ shop-backend cannot run on laptop: `qwen` is not on this machine&#39;s PATH" in card


def test_a_project_the_hub_staffs_from_its_first_minute(hub, admin):
    c = signed_in(hub)
    form = c.get("/ui/modal/new-project").text
    assert 'name="max_agents" min="0" max="16" value="0"' in form and "an architect plans the work" in form
    r = c.post("/ui/projects", headers=HX, data={"name": "shop", "repo": "mahi80/shop", "max_agents": "3",
                                                 "requirement": "Admins export orders as CSV"})
    assert r.headers["HX-Redirect"] == "/?room=shop"
    view = admin.team("shop")
    # an architect is on the project and wanted for the plan; it waits for a machine, and the page says how
    assert view["limit"] == 3 and states(view) == {"shop-architect": "waiting for a machine"}
    page = c.get("/?room=shop").text
    assert "⏳ waiting for a machine that runs the daemon" in page
    assert "agentcollab daemon --repo shop=/path/to/clone" in page
    said = [m["text"] for m in admin.messages("shop", limit=20)]
    assert "👥 On the team now: shop-architect. Each is started when there is work for it." in said
    r = c.post("/ui/projects", headers=HX, data={"name": "blog", "repo": "mahi80/blog", "max_agents": "0"})
    assert admin.team("blog")["limit"] == 0 and admin.team("blog")["members"] == []
