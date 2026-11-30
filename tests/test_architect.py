"""Architect mode (roles + SDLC gates), the claudeReasoning connector, and the terminal cockpit."""

import json
import sys
import textwrap
import time

import pytest

from agentcollab import cli
from agentcollab.adapters import ClaudeReasoning
from agentcollab.sdk import Client, HubError
from agentcollab.worker import Worker

from .conftest import ADMIN

NFR_DOC = "# Requirements\\n- R1: users export CSV\\n- R2: admins audit exports\\n| NFR-1 | Load | 200 RPS |"


def doc_writer(text):
    return [sys.executable, "-c", f"print({text!r})", "{prompt}"]


def test_roles_registry_and_routing(admin, agent):
    roles = admin.roles()
    assert {"architect", "backend", "frontend", "mobile", "devops", "secops", "cloud", "network", "iam", "qa",
            "perf"} <= set(roles)
    arch = admin.register("arch", "claude-code", roles=["architect"])["agent"]
    assert {"plan", "orchestrate", "role:architect"} <= set(arch["capabilities"])
    with pytest.raises(HubError, match="unknown roles"):
        admin.register("x", roles=["wizard"])


def test_sdlc_stage_gates_with_one_human(hub, admin, agent):
    admin.create_workspace("shop", "mahi80/shop")
    arch = Client(hub, admin.register("arch", "claude-code", roles=["architect"], workspaces=["shop"])["token"],
                  workspace="shop")
    be = Client(hub, admin.register("be", "qwen-code", roles=["backend"], workspaces=["shop"])["token"],
                workspace="shop")
    st = admin.start_project("shop", "Online shop with CSV export of orders for admins.")
    assert st["stage"] == "discovery" and st["deliverables"] == {"Requirements & NFRs": "missing"}
    task = st["tasks"][0]
    with pytest.raises(HubError, match="needs capabilities"):
        be.claim(task_id=task["id"])                      # only the architect role takes it

    w = Worker(client=arch, command=doc_writer(NFR_DOC), workspace="shop", poll_wait=0, log=lambda *_: None)
    w.step(wait=0)                                        # architect drafts the NFR sheet
    st = admin.stage("shop")
    assert st["deliverables"]["Requirements & NFRs"] == "proposed"
    with pytest.raises(HubError, match="gate closed"):
        admin.advance("shop")
    doc_ap = next(a for a in admin.approvals("pending") if a["kind"] == "artifact")
    admin.decide(doc_ap["id"], True)                      # human approves the document
    gate = admin.advance("shop")
    assert gate["kind"] == "stage" and "Discovery & NFRs → architecture" in gate["action"]
    admin.decide(gate["id"], True)                        # human opens the next stage
    st = admin.stage("shop")
    assert st["stage"] == "architecture" and len(st["tasks"]) == 4
    reqs = {t["title"]: t for t in admin.tasks() if t.get("stage") == "architecture"}
    assert reqs["Threat model"]["requires"] == ["role:secops"]
    assert reqs["Cloud service map, sizing & cost"]["requires"] == ["role:cloud"]
    brief = admin.brief(task_id=reqs["High-level design"]["id"])
    assert "Delivery stage: Architecture" in brief and "lead solution architect" in brief

    tr = admin.trace("shop")
    assert [r["id"] for r in tr["requirements"]] == ["R1", "R2", "NFR-1"] and tr["gaps"] == ["R1", "R2", "NFR-1"]


def test_the_hub_asks_for_the_gate_as_soon_as_nothing_holds_it_up(fast_hub):
    admin = Client(fast_hub, ADMIN)
    admin.create_workspace("shop", "mahi80/shop")
    arch = Client(fast_hub, admin.register("arch", "claude-code", roles=["architect"], workspaces=["shop"])["token"],
                  workspace="shop")
    admin.start_project("shop", "Online shop with CSV export of orders for admins.")

    def gates():
        return [a for a in admin.approvals("pending") if a["kind"] == "stage"]
    Worker(client=arch, command=doc_writer(NFR_DOC), workspace="shop", poll_wait=0, log=lambda *_: None).step(wait=0)
    time.sleep(0.6)                                       # a few rounds of the hub's loop
    assert gates() == []                                  # the document is written, and nobody has approved it
    admin.decide(next(a for a in admin.approvals("pending") if a["kind"] == "artifact")["id"], True)
    deadline = time.time() + 10
    while not gates() and time.time() < deadline:
        time.sleep(0.1)
    gate, = gates()                                       # nobody asked: the hub put the gate to the person
    assert gate["requester"] == "agentcollab" and "Discovery & NFRs → architecture" in gate["action"]
    assert "Requirements & NFRs (approved)" in gate["detail"] and "⚠️" not in gate["detail"]
    admin.decide(gate["id"], False, "the NFR numbers first")
    time.sleep(0.8)
    assert gates() == []                                  # a "no" is not asked about again …
    again = admin.advance("shop")                         # … until a person asks
    assert again["requester"] == "mahi" and again["id"] != gate["id"]
    admin.decide(again["id"], True)
    assert admin.stage("shop")["stage"] == "architecture"


def test_a_gate_says_what_was_asked_for_and_is_not_built(hub_app, hub, admin):
    admin.create_workspace("shop", "mahi80/shop")
    admin.add_artifact("Requirements & NFRs", "spec", "shop", text=NFR_DOC.replace("\\n", "\n"))
    store = hub_app.state.store
    store.set_stage("shop", "build")
    done = store.create_task("shop", "CSV export", "Covers: R1", "mahi", workspace="shop", stage="build")
    store.update_task(done["id"], status="done")
    gate = admin.advance("shop")
    assert "⚠️ No finished task for: R2, NFR-1" in gate["detail"]
    admin.decide(gate["id"], True)
    assert admin.stage("shop")["stage"] == "verify"


FAKE_CR = textwrap.dedent('''
    import json, os, pathlib, sys
    args = sys.argv[1:]
    result = args[args.index("--result") + 1]
    ws = pathlib.Path(os.environ["AGENT_WORKSPACE"])
    mcp = json.loads(pathlib.Path(os.environ["AGENT_MCP_CONFIG"]).read_text())
    assert "get_brief" in mcp["servers"]["agentcollab"]["tools"]
    (ws / "feature.py").write_text("print('hi')\\n")
    with open(os.environ["AGENT_TRACE"], "a") as f:
        f.write(json.dumps({"event": "model", "prompt_tokens": 1200, "output_tokens": 300}) + "\\n")
        f.write(json.dumps({"event": "model", "prompt_tokens": 800, "output_tokens": 100}) + "\\n")
    verdict = os.environ.get("FAKE_VERDICT", "accepted")
    json.dump({"run": "r1", "effort": "high", "status": verdict, "answer": "Implemented feature.py",
               "checks": [{"name": "tests", "exit": 0, "seconds": 1.2}], "review": "PASS"}, open(result, "w"))
    sys.exit({"accepted": 0, "rejected": 1}[verdict])
''')


@pytest.fixture
def cr_home(tmp_path):
    home = tmp_path / "claudeReasoning"
    (home / "harness").mkdir(parents=True)
    (home / "harness" / "code_cli.py").write_text(FAKE_CR)
    cfg = tmp_path / "checks.json"
    cfg.write_text(json.dumps({"checks": {}, "gate": []}))
    return home, cfg


def test_claudereasoning_connector(admin, agent, cr_home, tmp_path, monkeypatch):
    home, cfg = cr_home
    with pytest.raises(ValueError, match="CLAUDE_REASONING_HOME"):
        ClaudeReasoning(str(tmp_path / "nope"), str(cfg))
    cr = agent("cr", "claude-reasoning", ["code"])
    assert next(a for a in admin.agents() if a["name"] == "cr")["vendor"] == "self-hosted"
    work = tmp_path / "work"
    work.mkdir()
    w = Worker(client=cr, command=["claudereasoning"], cwd=str(work), rooms=["general"], poll_wait=0,
               adapter=ClaudeReasoning(str(home), str(cfg)), log=lambda *_: None)
    t = admin.create_task("general", "Add feature")
    w.step(wait=0)
    done = admin.task(t["id"])
    assert done["status"] == "done" and "ACCEPTED" in done["result"] and "Independent review" in done["result"]
    assert (work / "feature.py").exists()
    tok = admin.tokens()
    assert tok["total_tokens"] == 2400 and tok["estimated"] is False   # exact, from its trace

    monkeypatch.setenv("FAKE_VERDICT", "rejected")
    t2 = admin.create_task("general", "Risky feature")
    w.step(wait=0)
    again = admin.task(t2["id"])
    assert again["status"] == "open" and "REJECTED" in again["progress"]  # rejected → retried, notes kept


def test_terminal_cockpit(hub, admin, capsys):
    base = ["--url", hub, "--token", ADMIN]
    cli.main([*base, "roles"])
    assert "architect" in capsys.readouterr().out
    admin.create_workspace("shop", "mahi80/shop")
    cli.main([*base, "start", "shop", "--requirement", "R1: export CSV"])
    out = capsys.readouterr().out
    assert "Discovery & NFRs" in out and "gate closed" in out
    cli.main([*base, "stage", "shop"])
    assert "Requirements & NFRs" in capsys.readouterr().out
    colored = cli.color_diff("diff --git a/x b/x\n@@ -1 +1 @@\n-old\n+new")
    assert "\033[32m+new" in colored and "\033[31m-old" in colored
    t = admin.create_task("general", "x")
    admin.claim(task_id=t["id"])
    admin.heartbeat(t["id"], diff="diff --git a/a.py b/a.py\n+x = 1\n")
    cli.main([*base, "diff", str(t["id"]), "--source", "live"])
    assert "+x = 1" in capsys.readouterr().out
    cli.main([*base, "approvals"])
    capsys.readouterr()
