"""Several people on one hub: what each kind of person may do, whose an agent and a laptop are, a person's own
tokens, a laptop's token, how many of the hub's agents a laptop takes, and who an admin lets in."""

import re
import subprocess
import sys

import httpx
import pytest

from agentcollab import cli, people
from agentcollab import daemon as daemons
from agentcollab.daemon import Daemon
from agentcollab.hub import create_app
from agentcollab.sdk import Client, HubError
from agentcollab.signin import CALLBACK, Google
from agentcollab.store import Store

from .conftest import ADMIN, _serve
from .test_signin import CLIENT_ID, FakeGoogle, start

HX = {"HX-Request": "true"}
SLEEPER = [sys.executable, "-c", "import time; time.sleep(120)"]


def person(hub, admin, name, access="developer") -> Client:
    """Somebody an admin added; the client is that person in a terminal."""
    return Client(hub, admin.register(name, kind="human", access=access)["token"])


def signed_in(hub, token):
    c = httpx.Client(base_url=hub, follow_redirects=False)
    assert c.post("/ui/login", data={"token": token}).status_code == 303
    return c


def refused(call, why):
    with pytest.raises(HubError, match=why):
        call()


def test_the_rules_in_one_place():
    dev = {"name": "ravi", "kind": "human", "access": "developer"}
    lead, admin = {**dev, "name": "lena", "access": "lead"}, {**dev, "name": "mahi", "access": "admin"}
    bot = {"name": "qwen", "kind": "agent", "owner": "ravi"}
    hubs, nobodys = {**bot, "owner": people.HUB}, {**bot, "owner": ""}
    assert (people.decides(dev), people.decides(lead), people.decides(admin), people.decides(bot)) == (
        False, True, True, False)
    assert (people.is_admin(lead), people.is_admin(admin), people.is_person(bot), people.is_person(None)) == (
        False, True, False, False)
    assert people.owns(dev, bot) and not people.owns(lead, bot) and not people.owns(bot, bot)
    # an agent is started, given a token and changed by its owner or an admin; a lead only one that is nobody's
    assert [people.may_run(p, bot) for p in (dev, lead, admin)] == [True, False, True]
    assert [people.may_run(lead, a) for a in (hubs, nobodys)] == [True, True] and not people.may_run(dev, hubs)
    assert people.trusted(["code", "role:devops", "orchestrate", "review"]) == ["orchestrate", "role:devops"]
    # anybody answers a question; a command on a laptop is for the agent's owner, that laptop's owner or a lead
    assert people.may_decide(dev, {"kind": "question"}) and not people.may_decide(bot, {"kind": "question"})
    ask = {"kind": "permission"}
    assert people.may_decide(dev, ask, bot) and people.may_decide(lead, ask, bot)
    other = {**dev, "name": "sam"}
    assert not people.may_decide(other, ask, bot) and people.may_decide(other, ask, bot, laptop_owner="sam")
    for kind in ("merge", "plan", "artifact", "stage", "team", "policy", "generic"):
        assert not people.may_decide(dev, {"kind": kind}) and people.may_decide(lead, {"kind": kind})
    assert people.who_decides({"kind": "merge"}) == "a lead or an admin"


def test_what_each_kind_of_person_may_do(hub, admin):
    admin.create_workspace("shop", "mahi80/shop")
    lena, ravi, sam = person(hub, admin, "lena", "lead"), person(hub, admin, "ravi"), person(hub, admin, "sam")
    assert [c.me()["access"] for c in (admin, lena, ravi)] == ["admin", "lead", "developer"]

    # a developer takes part: adds work, registers an agent that is then theirs
    t = ravi.create_task("shop", "Orders API", requires=["code"])
    qwen = Client(hub, ravi.register("ravi-qwen", "qwen-code", ["code"], workspaces=["shop"])["token"],
                  workspace="shop")
    assert next(a for a in admin.agents() if a["name"] == "ravi-qwen")["owner"] == "ravi"
    # ... and does not decide for the project, or about people, or give an agent a project's authority
    for call, why in (
            (lambda: ravi.create_workspace("blog", "mahi80/blog"), "only a lead or an admin can do this"),
            (lambda: ravi.workspace_settings("shop", merge_method="rebase"), "only a lead or an admin can do this"),
            (lambda: ravi.set_staffing("shop", max_agents=2), "only a lead or an admin can do this"),
            (lambda: ravi.propose_team("shop", [{"role": "backend"}]), "only a lead, an admin or an orchestrator"),
            (lambda: ravi.decide_on("Use PostgreSQL", "shop"), "only a lead, an admin or an orchestrator agent"),
            (lambda: ravi.deploy("shop", "staging"), "a lead, an admin or a devops agent deploys"),
            (lambda: ravi.run_recovery(), "only a lead or an admin can do this"),
            (lambda: ravi.register("arch", "claude-code", roles=["architect"]), "gives an agent orchestrate"),
            (lambda: ravi.register("ops", "qwen-code", roles=["devops"]), "gives an agent role:devops"),
            (lambda: ravi.set_capabilities("ravi-qwen", ["code", "orchestrate"]), "gives an agent orchestrate"),
            (lambda: ravi.add_team("feature", "shop", "x-"), "gives an agent orchestrate"),
            (lambda: ravi.register("zed", kind="human"), "only an admin adds a person"),
            (lambda: ravi.invite("zed@example.com"), "only an admin can do this"),
            (lambda: ravi.set_access("lena", "developer"), "only an admin can do this"),
            (lambda: ravi.remove_person("sam"), "only an admin can do this"),
            (lambda: ravi.set_owner("ravi-qwen", "sam"), "only an admin can do this")):
        refused(call, why)
    assert ravi.set_capabilities("ravi-qwen", ["code", "review"])["capabilities"] == ["code", "review"]

    # a lead decides for a project, not about people; another person's agent stays that person's
    lena.workspace_settings("shop", merge_method="rebase")
    assert lena.decide_on("Use PostgreSQL", "shop")["text"] == "Use PostgreSQL"
    assert lena.register("arch", "claude-code", roles=["architect"], workspaces=["shop"])["agent"]["owner"] == "lena"
    refused(lambda: lena.invite("zed@example.com"), "only an admin can do this")
    refused(lambda: lena.rotate_token("ravi-qwen"), "ravi-qwen is ravi's: its owner or an admin can do this")
    refused(lambda: sam.rotate_token("ravi-qwen"), "ravi-qwen is ravi's")
    refused(lambda: sam.set_agent_workspaces("ravi-qwen", []), "ravi-qwen is ravi's")
    refused(lambda: admin.rotate_token("ravi"), "ravi is a person: people make and revoke their own tokens")
    assert admin.rotate_token("ravi-qwen") != ravi.rotate_token("ravi-qwen")      # an admin, and its owner
    qwen = Client(hub, ravi.rotate_token("ravi-qwen"), workspace="shop")

    # a task: the person who made it and the owner of the agent that holds it act on it, and a lead on any
    assert qwen.claim(task_id=t["id"])["id"] == t["id"]
    mine = sam.create_task("shop", "Tidy the README")
    for call in (lambda: sam.pause(t["id"], "wait"), lambda: sam.complete(t["id"], "mine now", "open"),
                 lambda: sam.reassign(t["id"], "any"), lambda: ravi.pause(mine["id"], "not mine")):
        refused(call, "403")
    assert ravi.pause(t["id"], "the contract is not final")["status"] == "blocked"
    assert ravi.resume_task(t["id"], "it is now")["status"] == "claimed"
    assert lena.pause(t["id"], "stop")["status"] == "blocked" and lena.resume_task(t["id"], "go")["status"] == "claimed"
    assert sam.pause(mine["id"], "later")["status"] == "blocked"               # their own task
    assert ravi.complete(t["id"], "handing it back", "open")["status"] == "open"
    assert lena.reassign(t["id"], "ravi-qwen")["assignee"] == "ravi-qwen"

    # a lock is taken away from its holder by the person whose agent holds it, a lead or an admin
    qwen.lock("src/api/")
    refused(lambda: sam.unlock("src/api/"), "'src/api/' is locked by ravi-qwen")
    assert ravi.unlock("src/api/")["released"] is True
    qwen.lock("src/api/")
    assert lena.unlock("src/api/")["released"] is True

    # who is here: everybody sees names and access; an address is its owner's business and an admin's
    seen = {p["name"]: p for p in ravi.people()}
    assert seen["lena"]["access"] == "lead" and seen["ravi"]["agents"] == ["ravi-qwen"] and "emails" not in seen["lena"]
    assert "emails" in seen["ravi"] and all("emails" in p for p in admin.people())
    assert seen["mahi"]["operator"] is True and seen["lena"]["agents"] == ["arch"]


def test_a_person_decides_only_what_is_theirs_to_decide(hub, admin):
    admin.create_workspace("shop", "mahi80/shop", review_required=False, ci_required=False)
    lena, ravi, sam = person(hub, admin, "lena", "lead"), person(hub, admin, "ravi"), person(hub, admin, "sam")
    qwen = Client(hub, ravi.register("ravi-qwen", "qwen-code", ["code"], workspaces=["shop"])["token"],
                  workspace="shop")
    generic = qwen.request_approval("shop", "Drop the legacy table")
    question = qwen.ask("shop", "Include cancelled orders?", ["Yes", "No"])
    asked = qwen.request_permission("Bash", {"command": "git push origin main"}, room="shop")

    def mine(c):
        return sorted(a["id"] for a in c.approvals("pending", mine=True))
    assert mine(sam) == [question["id"]]                                  # anybody answers a question
    assert mine(ravi) == [question["id"], asked["id"]]                    # his agent asks him before it acts
    assert mine(lena) == mine(admin) == [generic["id"], question["id"], asked["id"]]
    flags = {a["id"]: a["can_decide"] for a in sam.approvals("pending")}
    assert flags == {generic["id"]: False, question["id"]: True, asked["id"]: False}
    assert all("can_decide" in a and a["can_decide"] is False for a in qwen.approvals("pending"))    # no agent decides

    refused(lambda: ravi.decide(generic["id"], True), "a lead or an admin decides this, not a developer")
    refused(lambda: sam.decide_permission(asked["id"], "allow_once"),
            "ravi-qwen is not your agent and does not run on your laptop")
    rule = ravi.decide_permission(asked["id"], "allow_always")["rule"]
    refused(lambda: sam.remove_permission_rule(rule["id"]), "ravi gave this standing answer")
    assert ravi.remove_permission_rule(rule["id"])["removed"] == rule["id"]
    assert sam.answer(question["id"], "No")["reason"] == "No"
    assert lena.decide(generic["id"], False, "keep it for the audit")["status"] == "rejected"

    # where a hub agent runs on somebody's laptop, the laptop's owner answers what it asks before it acts
    sam.machine_heartbeat("sam-mac", "sam-mac", "0.16.0", {"shop": "/code/shop"}, [], ["qwen"], accept=1)
    lena.set_staffing("shop", max_agents=1)
    lena.propose_team("shop", [{"role": "backend"}])
    admin.create_task("shop", "Export job", requires=["role:backend"])
    sam.machine_heartbeat("sam-mac", "sam-mac", "0.16.0", {"shop": "/code/shop"}, [], ["qwen"], accept=1)
    placed = next(f for f in admin.fleet()["agents"] if f["agent"] == "shop-backend")
    assert placed["machine"] == "sam-mac" and placed["managed"] is True
    worker = Client(hub, sam.machine_agent_token("sam-mac", "shop-backend"), workspace="shop")
    asked = worker.request_permission("Bash", {"command": "rm -rf build"}, room="shop")
    refused(lambda: ravi.decide_permission(asked["id"], "allow_once"), "does not run on your laptop")
    assert sam.decide_permission(asked["id"], "deny_once", "use make clean")["status"] == "rejected"

    # a document: a lead's version is current at once; a developer's waits for a lead, like an agent's
    by_lead = lena.add_artifact("BRD", "brd", "shop", text="Admins export orders as CSV.")
    assert by_lead["current_version"] == 1
    by_dev = ravi.add_artifact("Notes", "notes", "shop", text="The export is slow.")
    assert by_dev["current_version"] is None
    waits = next(a for a in lena.approvals("pending") if a["kind"] == "artifact")
    refused(lambda: ravi.decide(waits["id"], True), "a lead or an admin decides this")
    lena.decide(waits["id"], True)
    assert lena.artifact(by_dev["id"])["current_version"] == 1


def test_four_eyes_on_a_change(hub, admin, fake_github):
    admin.create_workspace("shop", "mahi80/shop", ci_required=False)
    lena, ravi, sam = person(hub, admin, "lena", "lead"), person(hub, admin, "ravi"), person(hub, admin, "sam")
    coder = Client(hub, ravi.register("ravi-qwen", "qwen-code", ["code"], workspaces=["shop"])["token"],
                   workspace="shop")
    Client(hub, sam.register("sam-claude", "claude-code", ["review"], workspaces=["shop"])["token"])
    t = admin.create_task("shop", "Orders API", requires=["code"])
    coder.claim(task_id=t["id"])
    coder.open_pr(t["id"], "Orders API")
    review = next(x for x in admin.tasks(room="shop") if x["kind"] == "review")
    # the person whose agent wrote a change is not the one who passes it; they can still send it back to it
    ravi.diff(review["id"])          # an approval is for the commit read
    refused(lambda: ravi.review(review["id"], "approve", "looks fine to me"),
            "ravi-qwen is your agent: somebody else approves what it wrote")
    sam.diff(review["id"])          # an approval is for the commit read
    assert sam.review(review["id"], "approve", "reads well")["status"] in ("approved", "review", "claimed", "done")
    merge = next(a for a in lena.approvals("pending") if a["kind"] == "merge")
    refused(lambda: sam.decide(merge["id"], True), "a lead or an admin decides this")
    asked = ravi.merge(t["id"])                             # a developer's "merge" is a request to a lead
    assert asked["approval"]["kind"] == "merge" and admin.task(t["id"])["status"] != "merged"
    lena.decide(merge["id"], True)
    assert admin.task(t["id"])["status"] == "merged" and fake_github.merged == [1]


def test_a_persons_own_tokens(hub, admin):
    ravi = person(hub, admin, "ravi")
    made = ravi.new_token("laptop terminal")
    assert made["token"].startswith("ac_pat_") and made["name"] == "laptop terminal"
    terminal = Client(hub, made["token"])
    assert terminal.me()["name"] == "ravi" and terminal.me()["access"] == "developer"       # it is him, no more
    refused(lambda: terminal.create_workspace("blog", "mahi80/blog"), "only a lead or an admin")
    listed = ravi.my_tokens()
    assert [t["name"] for t in listed] == ["laptop terminal"] and listed[0]["last_used"] and "token" not in listed[0]
    assert admin.my_tokens() == []                                                           # each sees their own
    refused(lambda: admin.revoke_token(made["id"]), "no token")
    assert made["token"] not in str(admin.audit(limit=200))                                  # nor is it logged
    # the web UI accepts it too (it is the person), and a second one can be told apart and revoked alone
    second = ravi.new_token("desktop")
    assert 'id="sidebar"' in signed_in(hub, second["token"]).get("/").text
    ravi.revoke_token(made["id"])
    assert httpx.get(f"{hub}/api/me", headers={"X-Agent-Token": made["token"]}).status_code == 401
    assert Client(hub, second["token"]).me()["name"] == "ravi"
    for _ in range(19):
        ravi.new_token()
    refused(lambda: ravi.new_token(), "20 tokens already")
    refused(lambda: Client(hub, admin.register("bot")["token"]).new_token(), "only a person can do this")
    assert {"token.new", "token.revoke"} <= {e["action"] for e in admin.audit(limit=200)}


@pytest.fixture
def laptops(hub, admin, tmp_path, monkeypatch):
    """Daemons whose "workers" are small programs they really start; make(owner_client, name, accept) -> daemon."""
    monkeypatch.setattr(daemons.shutil, "which", lambda program: f"/usr/bin/{program}")
    admin.create_workspace("shop", "mahi80/shop")
    made = []

    class Fake(Daemon):
        def spawn(self, argv, env, log_path):
            self.spawned.append((argv[3:], env["AGENTCOLLAB_TOKEN"]))
            return subprocess.Popen(SLEEPER)

    def make(client, name, accept=0, accept_in=(), repos=("shop",)):
        d = Fake(client, {w: str(tmp_path / name / w) for w in repos}, name=name, log_dir=tmp_path / "logs" / name,
                 log=lambda *_: None, accept=accept, accept_in=tuple(accept_in))
        d.spawned = []
        made.append(d)
        return d
    yield make
    for d in made:
        d.shutdown()


def test_a_laptops_own_token_serves_that_laptop_and_nothing_else(hub, admin, laptops):
    ravi, sam = person(hub, admin, "ravi"), person(hub, admin, "sam")
    made = ravi.add_machine("ravi-mac")
    assert made["token"].startswith("ac_mch_") and made["owner"] == "ravi" and made["online"] is False
    box = Client(hub, made["token"])
    assert box.machine_whoami() == {"name": "ravi-mac", "owner": "ravi"} and ravi.machine_whoami() is None
    assert box.machine_projects("ravi-mac") == [{"name": "shop", "repo": "mahi80/shop"}]
    # it is no person and no agent: everything else is closed to it
    for path in ("/api/me", "/api/agents", "/api/rooms", "/api/approvals", "/api/people", "/api/me/tokens"):
        assert httpx.get(f"{hub}{path}", headers={"X-Agent-Token": made["token"]}).status_code == 401, path
    refused(lambda: box.machine_projects("sam-mac"), "this token is the laptop ravi-mac's, not sam-mac's")
    refused(lambda: box.machine_heartbeat("sam-mac", "", "", {}, []), "this token is the laptop ravi-mac's")
    # a name is its first owner's; nobody else reports as it or takes a token for it
    refused(lambda: sam.add_machine("ravi-mac"), "the laptop 'ravi-mac' is ravi's")
    refused(lambda: sam.machine_heartbeat("ravi-mac", "", "", {}, []), "the laptop 'ravi-mac' is ravi's")
    agent = Client(hub, ravi.register("ravi-qwen", "qwen-code", ["code"], workspaces=["shop"])["token"])
    refused(lambda: agent.machine_heartbeat("x", "", "", {}, []), "a laptop reports with its own token")

    # the daemon runs with it: it starts the agent its owner started there, with a token nobody else holds
    d = laptops(box, "ravi-mac")
    d.step()
    assert [m["name"] for m in admin.machines() if m["online"]] == ["ravi-mac"]
    refused(lambda: sam.start_agent("ravi-qwen", "ravi-mac", "qwen"), "ravi-qwen is ravi's")
    sams = sam.register("sam-qwen", "qwen-code", ["code"], workspaces=["shop"])
    refused(lambda: sam.start_agent("sam-qwen", "ravi-mac", "qwen"),
            "ravi-mac is ravi's laptop: a worker is started on a laptop by its owner")
    refused(lambda: admin.start_agent("ravi-qwen", "ravi-mac", "qwen"), "ravi-mac is ravi's laptop")
    refused(lambda: box.machine_agent_token("ravi-mac", "ravi-qwen"), "ravi-qwen is not asked to run on ravi-mac")
    ravi.start_agent("ravi-qwen", "ravi-mac", "qwen")
    refused(lambda: box.machine_agent_token("ravi-mac", "sam-qwen"), "sam-qwen is not asked to run on ravi-mac")
    d.step()
    (argv, token), = d.spawned
    assert argv[:3] == ["worker", "--preset", "qwen"] and Client(hub, token).me()["name"] == "ravi-qwen"
    assert httpx.get(f"{hub}/api/me", headers={"X-Agent-Token": agent.token}).status_code == 401   # the old one
    assert Client(hub, sams["token"]).me()["name"] == "sam-qwen"                                    # untouched
    # stopping is for more people than starting: the owner of the laptop, of the agent, a lead or an admin
    refused(lambda: sam.stop_agent("ravi-qwen"), "ravi-qwen is not yours to stop")
    admin.stop_agent("ravi-qwen")
    d.step()
    d.step()
    assert not d.running
    # a new token for the laptop replaces the old one; forgetting the laptop ends it
    again = ravi.add_machine("ravi-mac")["token"]
    assert httpx.get(f"{hub}/api/machine", headers={"X-Agent-Token": made["token"]}).status_code == 401
    refused(lambda: sam.remove_machine("ravi-mac"), "its owner or an admin forgets it")
    assert admin.remove_machine("ravi-mac") == {"removed": "ravi-mac"}
    assert httpx.get(f"{hub}/api/machine", headers={"X-Agent-Token": again}).status_code == 401
    assert admin.machines() == [] and admin.fleet()["agents"] == []
    assert {"laptop.token", "laptop.remove", "agent.rotate_token"} <= {e["action"] for e in admin.audit(limit=200)}


def test_the_hub_starts_its_agents_only_where_a_laptops_owner_takes_them(hub, admin, laptops):
    ravi, sam = person(hub, admin, "ravi"), person(hub, admin, "sam")
    admin.create_workspace("blog", "mahi80/blog")
    admin.set_staffing("shop", max_agents=3)
    admin.propose_team("shop", [{"role": "backend", "count": 3}])
    tasks = [admin.create_task("shop", f"API {n}", requires=["role:backend"]) for n in (1, 2, 3)]

    def where():
        return {f["agent"]: f["machine"] for f in admin.fleet()["agents"] if f["desired"] == "run"}

    def attention():
        return {a["kind"]: a["text"] for a in admin.team("shop")["attention"]}
    # ravi's laptop runs the daemon without a number: the hub starts nothing there, and says what would help
    r = laptops(Client(hub, ravi.add_machine("ravi-mac")["token"]), "ravi-mac")
    r.step()
    assert r.spawned == [] and set(where().values()) == {""}
    assert "No laptop takes agents the hub starts for shop" in attention()["machine"]
    assert "agentcollab daemon --repo shop=/path/to/clone --accept 3" in attention()["machine"]
    view = admin.team("shop")
    assert view["machines"][0] == {"name": "ravi-mac", "online": True, "clis": sorted(daemons.KNOWN),
                                   "has_clone": True, "owner": "ravi", "accept": 0, "takes": False, "load": 0}
    assert {m["state"] for m in view["members"] if m["managed"] and m["roles"] == ["backend"]} == {
        "waiting for a machine"}

    # sam takes one: one starts there, the others wait, and the view says the laptops are full
    s = laptops(Client(hub, sam.add_machine("sam-mac")["token"]), "sam-mac", accept=1)
    s.step()
    s.step()
    assert len(s.spawned) == 1 and r.spawned == []
    assert sorted(where().values()) == ["", "", "sam-mac"]
    assert attention()["machine"] == ("Every laptop that takes the hub's agents for shop is full (sam-mac takes 1), "
                                      "so the rest wait. An owner can raise --accept, or another laptop can join.")
    # ravi says two, but only for another project: still nothing of shop's there
    r.accept, r.accept_in, r.repos = 2, ("blog",), {**r.repos, "blog": r.repos["shop"]}
    r.step()
    assert r.spawned == [] and sorted(where().values()) == ["", "", "sam-mac"]
    # ... and then for every project he has: the two that waited start on his laptop
    r.accept_in = ()
    r.step()
    r.step()
    assert len(r.spawned) == 2 and sorted(where().values()) == ["ravi-mac", "ravi-mac", "sam-mac"]
    assert "machine" not in attention()
    card = {m["name"]: m for m in admin.team("shop")["machines"]}
    assert (card["ravi-mac"]["accept"], card["ravi-mac"]["load"], card["sam-mac"]["load"]) == (2, 2, 1)
    # a worker the hub started gets its token from the laptop it was placed on, and only there
    refused(lambda: Client(hub, s.client.token).machine_agent_token("sam-mac", next(
        a for a, m in where().items() if m == "ravi-mac")), "is not asked to run on sam-mac")
    # ravi takes one fewer: the ones at work keep their place first, the other one leaves his laptop
    busy = next(a for a, m in where().items() if m == "ravi-mac")
    token = next(t for argv, t in r.spawned)
    worker = next(Client(hub, t, workspace="shop", client="worker:test", instance=f"i-{n}")
                  for n, (argv, t) in enumerate(r.spawned) if Client(hub, t).me()["name"] == busy)
    assert token and worker.claim(task_id=tasks[0]["id"])["claimed_by"] == busy
    r.accept = 1
    r.step()
    r.step()
    now = where()
    assert now[busy] == "ravi-mac" and sorted(now.values()) == ["", "ravi-mac", "sam-mac"]
    assert len(r.running) == 1 and next(iter(r.running.values())).agent == busy
    # the owner's own agents never count against what the laptop takes from the hub
    Client(hub, ravi.register("ravi-qwen", "qwen-code", ["code"], workspaces=["shop"])["token"])
    ravi.start_agent("ravi-qwen", "ravi-mac", "qwen")
    r.step()
    assert {x.agent for x in r.running.values()} == {busy, "ravi-qwen"}
    mine = next(m for m in ravi.machines() if m["name"] == "ravi-mac")
    assert (mine["accept"], mine["running"], mine["owner"]) == (1, 2, "ravi")


@pytest.fixture
def google():
    return FakeGoogle()


@pytest.fixture
def ghub(database, tmp_path, google):
    """A hub with Google sign-in set up, and only the operator on its own list."""
    app = create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files"), google=Google(
        CLIENT_ID, "s3cret", "mahi@gmail.com=mahi, old@example.com", transport=httpx.MockTransport(google.handler)))
    server, t, url = _serve(app)
    yield url
    server.should_exit = True
    t.join(5)


def sign_in(hub, google, sub, email, **claims):
    google.account = {"sub": sub, "email": email, "email_verified": True}
    google.claims = claims
    browser, state = start(hub, google)
    return browser, browser.get(CALLBACK, params={"code": "c", "state": state})


def test_an_admin_lets_people_in_and_takes_them_out(ghub, google):
    admin = Client(ghub, ADMIN)
    assert "ann@example.com is not on this hub&#39;s list. Ask an admin of it to invite the address." in sign_in(
        ghub, google, "g-1", "ann@example.com")[1].text
    for wrong in ("ann", "ann@example", "a b@x.com"):
        refused(lambda w=wrong: admin.invite(w), "give an address")
    refused(lambda: admin.invite("ann@example.com", "owner"), "access must be one of developer, lead, admin")
    refused(lambda: admin.invite("@corp.example", "developer", "everybody"), "a whole domain cannot be one person")
    invited = admin.invite("Ann@Example.com", "lead")
    assert invited["email"] == "ann@example.com" and invited["accepted_at"] is None
    refused(lambda: admin.invite("ann@example.com"), "is invited already")
    listed = admin.invites()
    assert listed["google"] is True and [i["email"] for i in listed["invites"]] == ["ann@example.com"]
    assert [i["email"] for i in listed["fixed"]] == ["mahi@gmail.com", "old@example.com"]

    browser, page = sign_in(ghub, google, "g-1", "ann@example.com")
    assert "Signed in as ann" in page.text
    ann = Client(ghub, browser.cookies["ac_token"])
    assert ann.me()["access"] == "lead" and ann.people()                       # with the access she was given
    assert admin.invites()["invites"][0]["accepted_by"] == "ann"
    refused(lambda: admin.uninvite(invited["id"]), "has signed in as ann: remove the person instead")
    # somebody on the operator's own list who is new comes in as a developer; a whole domain can be invited
    assert Client(ghub, sign_in(ghub, google, "g-2", "old@example.com")[0].cookies["ac_token"]).me()["access"] == \
        "developer"
    corp = admin.invite("@corp.example")
    assert "is not on this hub" in sign_in(ghub, google, "g-3", "eve@corp.example")[1].text    # not that domain's
    assert "Signed in as bob" in sign_in(ghub, google, "g-4", "bob@corp.example", hd="corp.example")[1].text
    assert admin.uninvite(corp["id"]) == {"removed": "@corp.example"}
    assert "is not on this hub" in sign_in(ghub, google, "g-5", "cy@corp.example", hd="corp.example")[1].text
    # an invite can say who the address is here
    admin.invite("dee@example.com", "developer", "dee-ops")
    assert "Signed in as dee-ops" in sign_in(ghub, google, "g-6", "dee@example.com")[1].text

    # access is an admin's to change, never one's own, never the operator's
    assert admin.set_access("ann", "developer")["access"] == "developer" and ann.me()["access"] == "developer"
    refused(lambda: admin.set_access("ann", "owner"), "access must be one of")
    refused(lambda: admin.set_access("mahi", "developer"), "mahi is this hub's operator and stays an admin")
    refused(lambda: admin.remove_person("mahi"), "mahi is this hub's operator and cannot be removed")
    admin.set_access("ann", "admin")
    refused(lambda: ann.set_access("ann", "lead"), "somebody else changes your access")
    refused(lambda: ann.remove_person("ann"), "you cannot remove yourself")

    # removing a person: nothing they hold works, their agents stay without a working token
    own = ann.new_token("terminal")["token"]
    bot = ann.register("ann-qwen", "qwen-code", ["code"])["token"]
    laptop = ann.add_machine("ann-mac")["token"]
    gone = admin.remove_person("ann")
    assert gone["disabled"] is True and gone["laptops"] == [] and gone["agents"] == ["ann-qwen"]
    for token, path in ((browser.cookies["ac_token"], "/api/me"), (own, "/api/me"), (bot, "/api/me"),
                        (laptop, "/api/machine")):
        assert httpx.get(f"{ghub}{path}", headers={"X-Agent-Token": token}).status_code == 401
    assert "ann@example.com was removed from this hub" in sign_in(ghub, google, "g-1", "ann@example.com")[1].text
    assert next(a for a in admin.agents() if a["name"] == "ann-qwen")["owner"] == "ann"
    assert admin.set_owner("ann-qwen", "mahi")["owner"] == "mahi"               # somebody takes it over
    # ... until an admin lets them back in
    assert admin.set_access("ann", "developer")["disabled"] is False
    assert "Signed in as ann" in sign_in(ghub, google, "g-1", "ann@example.com")[1].text
    acts = {e["action"] for e in admin.audit(limit=300)}
    assert {"person.invite", "person.uninvite", "person.access", "person.remove", "agent.owner"} <= acts


def test_people_from_before_there_was_access_keep_what_they_had(database, tmp_path):
    store = Store(database)
    store.register_agent("mahi", runtime="web", kind="human", token=ADMIN)
    store.register_agent("ann", runtime="web", kind="human")
    store.register_agent("qwen", runtime="qwen-code")
    store.machine_seen("laptop", "laptop", "0.15.0", {}, [])
    for table, column in (("agents", "access"), ("machines", "owner")):       # as an upgraded database has them
        store._x(f"update {table} set {column}=''")                            # noqa: S608
    store.close()
    app = create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files"))
    kept = app.state.store
    assert {p["name"]: p["access"] for p in kept.people()} == {"ann": "admin", "mahi": "admin"}
    assert kept.get_agent("qwen")["owner"] == "" and kept.get_agent("qwen")["access"] == ""
    assert kept.get_machine("laptop")["owner"] == "mahi"          # only the operator could run a daemon then
    kept.set_access("mahi", "developer")                          # the operator is an admin again at every start
    kept.close()
    again = create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files")).state.store
    assert again.get_agent("mahi")["access"] == "admin"
    again.close()


def test_the_pages_show_each_person_what_is_theirs(hub, admin, laptops):
    lena, ravi = person(hub, admin, "lena", "lead"), person(hub, admin, "ravi")
    ravi_token, lena_token = ravi.token, lena.token
    qwen = Client(hub, ravi.register("ravi-qwen", "qwen-code", ["code"], workspaces=["shop"])["token"],
                  workspace="shop")
    lena.register("lena-claude", "claude-code", ["review"], workspaces=["shop"])
    generic = qwen.request_approval("shop", "Drop the legacy table")
    question = qwen.ask("shop", "Include cancelled orders?")
    t = admin.create_task("shop", "Orders API", requires=["code"])
    qwen.claim(task_id=t["id"])
    d = laptops(Client(hub, ravi.add_machine("ravi-mac")["token"]), "ravi-mac", accept=1)
    d.step()

    r, lead_page = signed_in(hub, ravi_token), signed_in(hub, lena_token)
    home = r.get("/").text
    assert "New project" not in home and "New project" in lead_page.get("/").text
    assert '<span class="pill" title="developer: takes part' in home and ">developer</span>" in home
    needs = home.split('<section class="needs">')[1].split("</section>")[0]
    assert "Include cancelled orders?" in needs and "Drop the legacy table" not in needs
    assert 'Needs you <span class="badge">1</span>' in needs
    assert 'Needs you <span class="badge">2</span>' in lead_page.get("/").text
    # the Approvals tab shows everything, with who decides what he may not
    tab = r.get("/ui/panel/approvals?room=shop").text
    assert "Drop the legacy table" in tab and "⏳ Waits for a lead or an admin." in tab
    assert f"/ui/approval/{generic['id']}/decide" not in tab and f"/ui/question/{question['id']}/answer" in tab
    assert f"/ui/approval/{generic['id']}/decide" in lead_page.get("/ui/panel/approvals?room=shop").text
    assert r.post(f"/ui/approval/{generic['id']}/decide?approve=1&room=shop&back=approvals",
                  headers=HX).text.count("a lead or an admin decides this, not a developer") == 1
    # his agent is his to start, on his laptop; hers is not, and she has no laptop to start one on
    def row(page, name):
        return page.split(f">{name}<")[1].split('class="item who"')[0]
    side = r.get("/ui/sidebar?room=shop").text
    assert "👤 yours" in row(side, "ravi-qwen") and "▶ Start on ravi-mac" in row(side, "ravi-qwen")
    assert "👤 lena’s" in row(side, "lena-claude") and "Start" not in row(side, "lena-claude")
    assert "Start" not in row(lead_page.get("/ui/sidebar?room=shop").text, "lena-claude")
    tried = r.post("/ui/fleet/lena-claude/start?room=shop", headers=HX).text
    assert "⚠️ lena-claude is lena&#39;s: its owner or an admin can do this" in tried
    assert "⏹ Stop" in row(r.post("/ui/fleet/ravi-qwen/start?room=shop", headers=HX).text, "ravi-qwen")
    lead_side = row(lead_page.get("/ui/sidebar?room=shop").text, "ravi-qwen")
    assert "⏹ Stop" in lead_side and "▶ Start" not in lead_side          # a lead can stop it, not start it
    # the task his agent holds is his to pause; the team's limit is a lead's
    assert "/pause" in r.get(f"/ui/task/{t['id']}?room=shop").text
    other = admin.create_task("shop", "Somebody else's")
    Client(hub, admin.register("x-qwen", "qwen-code", ["code"], workspaces=["shop"])["token"]).claim(
        task_id=other["id"])
    assert "/pause" not in r.get(f"/ui/task/{other['id']}?room=shop").text
    work = r.get("/ui/panel/work?room=shop").text
    assert "Let the hub run the team" not in work and "A lead or an admin can let the hub run agents here." in work
    lead_work = lead_page.get("/ui/panel/work?room=shop").text
    assert "Let the hub run the team" in lead_work
    lead_page.post("/ui/workspace/shop/staffing?room=shop&back=work", headers=HX, data={"max_agents": "2"})
    assert "💻 <b>ravi-mac</b> (ravi’s): takes 1 of the hub’s agents, 0 now" in r.get(
        "/ui/panel/work?room=shop").text
    assert "⚠️ only a lead or an admin can do this" in r.post(
        "/ui/workspace/shop/staffing?room=shop&back=work", headers=HX, data={"max_agents": "9"}).text
    # the library: an agent that can decide for a project is a lead's to add
    lib = r.get("/ui/modal/library").text
    assert "🔒 It can decide for a project: a lead or an admin adds it." in lib
    assert "🔒 It has architect, which can decide for a project" in lib and "Add backend</button>" in lib
    assert "🔒" not in lead_page.get("/ui/modal/library").text
    assert "⏳ What you add waits for a lead or an admin" in r.get("/ui/modal/upload-doc?room=shop").text
    assert "⏳ What you add waits" not in lead_page.get("/ui/modal/upload-doc?room=shop").text

    # Tokens and laptops: made here, shown once
    page = r.get("/ui/modal/tokens").text
    assert "🔑 Tokens and laptops" in page and "<b>ravi-mac</b>" in page and "takes 1 of the hub’s agents" in page
    made = r.post("/ui/tokens", headers=HX, data={"name": "terminal"}).text
    token = re.search(r"<pre>(ac_pat_[\w-]+)</pre>", made).group(1)
    assert Client(hub, token).me()["name"] == "ravi" and "shown this once" in made
    assert token not in r.get("/ui/modal/tokens").text and "<b>terminal</b>" in r.get("/ui/modal/tokens").text
    tid = ravi.my_tokens()[0]["id"]
    assert "<b>terminal</b>" not in r.post(f"/ui/tokens/{tid}/revoke", headers=HX).text
    made = r.post("/ui/laptops", headers=HX, data={"name": "ravi-desk"}).text
    laptop = re.search(r"<pre>(ac_mch_[\w-]+)</pre>", made).group(1)
    assert Client(hub, laptop).machine_whoami()["name"] == "ravi-desk" and f"--token {laptop} daemon --accept 2" in made
    assert "<b>ravi-desk</b>" not in r.post("/ui/laptops/ravi-desk/remove", headers=HX).text
    assert "⚠️ the laptop" not in made and r.post("/ui/tokens", data={"name": "x"}).status_code == 403   # not ours

    # People: everybody sees who is here; only an admin changes it
    seen = r.get("/ui/modal/people").text
    assert "👥 People" in seen and "<b>lena</b>" in seen and "Invite" not in seen and "/ui/people/" not in seen
    a = signed_in(hub, ADMIN)
    people_page = a.get("/ui/modal/people").text
    assert "Sign-in with Google is not set up on this hub" in people_page
    assert 'hx-post="/ui/people/invite"' in people_page
    assert 'hx-post="/ui/people/ravi/access"' in people_page and 'hx-post="/ui/people/mahi/access"' not in people_page
    said = a.post("/ui/people/invite", headers=HX, data={"email": "sam@example.com", "access": "lead"}).text
    assert "✅ sam@example.com can sign in with Google now, as a lead." in said and "✉️ <b>sam@example.com</b>" in said
    assert "is invited already" in a.post("/ui/people/invite", headers=HX, data={"email": "sam@example.com"}).text
    iid = admin.invites()["invites"][0]["id"]
    assert "sam@example.com" not in a.post(f"/ui/invites/{iid}/remove", headers=HX).text
    assert "selected>lead</option>" in a.post("/ui/people/ravi/access", headers=HX, data={"access": "lead"}).text
    assert ravi.me()["access"] == "lead"
    gone = a.post("/ui/people/ravi/remove", headers=HX).text
    assert '<tr class="gone">' in gone and "Let back in" in gone
    assert r.get("/").status_code == 200 and 'id="sidebar"' not in r.get("/").text         # signed out by it
    assert "only an admin can do this" in lead_page.post("/ui/people/ravi/access", headers=HX,
                                                         data={"access": "admin"}).text


def test_people_tokens_and_laptops_in_the_terminal(hub, admin, tmp_path, monkeypatch, capsys):
    ravi = person(hub, admin, "ravi")
    admin.create_workspace("shop", "mahi80/shop")
    base = ["--url", hub, "--token", ADMIN]

    def out(args, token=ADMIN):
        cli.main(["--url", hub, "--token", token, *args])
        return re.sub(r"\x1b\[[0-9;]*m", "", capsys.readouterr().out)
    assert re.search(r"mahi +admin", out(["people"])) and re.search(r"ravi +developer", out(["people"]))
    assert "ravi is a lead now" in out(["people", "ravi", "--access", "lead"])
    with pytest.raises(SystemExit, match="say what they may do"):
        cli.main(base + ["people", "ravi"])
    said = out(["people", "--invite", "sam@example.com", "--access", "lead"])
    assert f"sam@example.com can sign in with Google now, as a lead. Send them: {hub}" in said
    listing = out(["people"])
    assert "invited sam@example.com as lead  not signed in yet" in listing
    assert "! Google sign-in is not set up on this hub" in listing
    assert "no longer invited: sam@example.com" in out(["people", "--uninvite", "sam@example.com"])
    with pytest.raises(SystemExit, match="is not invited"):
        cli.main(base + ["people", "--uninvite", "sam@example.com"])
    # a developer sees who is here, and is told what is not theirs to do
    assert "invited" not in out(["people"], ravi.token)

    token = out(["token", "new", "terminal"], ravi.token).splitlines()[0]
    assert token.startswith("ac_pat_") and Client(hub, token).me()["name"] == "ravi"
    listed = out(["token"], token)
    tid = re.search(r"(\d+)  terminal", listed).group(1)
    assert "last used:" in listed and f"token {tid} no longer works" in out(["token", "revoke", tid], ravi.token)
    with pytest.raises(SystemExit, match="say which"):
        cli.main(base + ["token", "revoke"])

    laptop = out(["laptop", "add", "ravi-mac"], ravi.token).splitlines()[0]
    assert laptop.startswith("ac_mch_")
    monkeypatch.setattr(daemons.shutil, "which", lambda program: None)
    clone = tmp_path / "shop"
    clone.mkdir()
    # the daemon runs with the laptop's token: it says which laptop it is, and how many of the hub's agents it takes
    said = out(["daemon", "--repo", f"shop={clone}", "--once", "--accept", "2", "--accept-in", "shop"], laptop)
    assert "[ravi-mac] daemon for shop" in said and "the hub starts no agents here" not in said
    mine = next(m for m in admin.machines() if m["name"] == "ravi-mac")
    assert (mine["owner"], mine["accept"], mine["accept_in"], mine["online"]) == ("ravi", 2, ["shop"], True)
    assert "the hub starts no agents here by itself: say how many it may with --accept N" in out(
        ["daemon", "--repo", f"shop={clone}", "--once"], laptop)
    with pytest.raises(SystemExit, match="this token is the laptop ravi-mac's"):
        cli.main(["--url", hub, "--token", laptop, "daemon", "--repo", f"shop={clone}", "--once", "--name", "other"])
    with pytest.raises(SystemExit, match="--accept-in blog: this daemon has no clone of it"):
        cli.main(["--url", hub, "--token", laptop, "daemon", "--repo", f"shop={clone}", "--once", "--accept-in",
                  "blog"])
    # ... or with its owner's token: the laptop is then named here, and is theirs
    out(["daemon", "--repo", f"shop={clone}", "--once", "--name", "ravi-desk"], token := ravi.new_token()["token"])
    assert next(m for m in admin.machines() if m["name"] == "ravi-desk")["owner"] == "ravi"
    shown = out(["laptop"])
    assert re.search(r"ravi-mac +ravi +online  0 running, takes none of the hub's agents", shown)
    assert "forgotten: ravi-desk" in out(["laptop", "remove", "ravi-desk"], token)
    assert "ravi is removed" in out(["people", "--remove", "ravi"])
    assert re.search(r"ravi +lead .*removed", out(["people"]))


def test_a_change_is_read_by_another_persons_agent_when_there_is_one(hub, admin):
    admin.create_workspace("shop", "mahi80/shop")
    ravi, sam = person(hub, admin, "ravi"), person(hub, admin, "sam")
    ravi.register("ravi-qwen", "qwen-code", ["code"])
    # his own second agent would be picked for its other vendor; another person's agent goes first
    ravi.register("ravi-claude", "claude-code", ["review"])
    sam.register("sam-qwen", "qwen-code", ["review"])
    coder = Client(hub, ravi.rotate_token("ravi-qwen"), workspace="shop")
    t = admin.create_task("shop", "Orders API", requires=["code"])
    coder.claim(task_id=t["id"])
    coder.open_pr(t["id"], "Orders API")
    assert next(x for x in admin.tasks(room="shop") if x["kind"] == "review")["assignee"] == "sam-qwen"


def test_a_token_in_a_script_is_slowed_down_and_a_browser_is_not(database, tmp_path):
    from starlette.testclient import TestClient
    app = create_app(database, ADMIN, "mahi", files_dir=str(tmp_path / "files"), rate_limit=5)
    with TestClient(app, client=("203.0.113.9", 50000)) as c:
        admin = {"X-Agent-Token": ADMIN}
        ravi = c.post("/api/agents", headers=admin, json={"name": "ravi", "kind": "human"}).json()["token"]
        token = c.post("/api/me/tokens", headers={"X-Agent-Token": ravi}, json={"name": "loop"}).json()["token"]
        codes = [c.get("/api/me", headers={"X-Agent-Token": token}).status_code for _ in range(8)]
        assert codes[:5] == [200] * 5 and 429 in codes[5:]
        assert all(c.get("/api/me", headers=admin).status_code == 200 for _ in range(12))       # the operator
        # what was done is for everybody to read; who signed in and who was invited is for an admin
        c.post("/api/invites", headers=admin, json={"email": "sam@example.com"})
        seen = {e["action"] for e in c.get("/api/audit", headers={"X-Agent-Token": ravi}).json()}
        assert "token.new" in seen and "person.invite" not in seen
        assert "person.invite" in {e["action"] for e in c.get("/api/audit", headers=admin).json()}
    app.state.store.close()


def test_an_agent_that_can_decide_for_a_project_runs_on_a_leads_laptop_only(hub, admin, laptops):
    lena, ravi = person(hub, admin, "lena", "lead"), person(hub, admin, "ravi")
    lena.set_staffing("shop", max_agents=2)
    lena.new_requirement("shop", "CSV export of orders", "Admins export what they see.")
    r = laptops(Client(hub, ravi.add_machine("ravi-mac")["token"]), "ravi-mac", accept=2)
    r.step()
    r.step()
    # whoever runs a worker holds its token, and the architect's can pause and hand out everybody's work
    view = admin.team("shop")
    assert {m["name"]: m["state"] for m in view["members"]} == {"shop-architect": "waiting for a machine"}
    assert r.spawned == [] and [a["text"] for a in view["attention"] if a["kind"] == "machine"] == [
        "shop-architect can decide for shop (plan, hand out work, deploy), so it runs only on a lead's or an "
        "admin's laptop, and none of those takes the hub's agents with room to spare. On one: agentcollab daemon "
        "--repo shop=/path/to/clone --accept 2"]
    lead_box = laptops(Client(hub, lena.add_machine("lena-mac")["token"]), "lena-mac", accept=1)
    lead_box.step()
    lead_box.step()
    (argv, token), = lead_box.spawned
    assert argv[:3] == ["worker", "--preset", "claude"] and Client(hub, token).me()["name"] == "shop-architect"
    assert next(f for f in admin.fleet()["agents"] if f["agent"] == "shop-architect")["machine"] == "lena-mac"
    assert not [a for a in admin.team("shop")["attention"] if a["kind"] == "machine"]
    # the plan's backends go where there is room: the developer's laptop takes those
    arch = Client(hub, token, workspace="shop", client="worker:test", instance="lena-mac:arch")
    plan = arch.claim()
    arch.submit_plan(plan["id"], "One API.", [{"key": "t1", "title": "Orders API", "role": "backend"}])
    lena.decide(next(a for a in lena.approvals("pending") if a["kind"] == "plan")["id"], True)
    r.step()
    r.step()
    assert [argv[2] for argv, _ in r.spawned] == ["qwen"]
    placed = {f["agent"]: f["machine"] for f in admin.fleet()["agents"] if f["desired"] == "run"}
    assert placed == {"shop-architect": "lena-mac", "shop-backend": "ravi-mac"}
    # demoted, her laptop no longer holds the architect: it waits for another lead's
    admin.set_access("lena", "developer")
    lead_box.step()
    lead_box.step()
    assert not [x for x in lead_box.running.values() if x.agent == "shop-architect"]
    refused(lambda: Client(hub, lead_box.client.token).machine_agent_token("lena-mac", "shop-architect"),
            "is not asked to run on lena-mac")
