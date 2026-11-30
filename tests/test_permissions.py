"""Permission requests: an agent's tool call waits for a person, who allows or denies it once or from now on.
The relay for Claude Code (`--permission-prompt-tool`) answers in the form that CLI reads."""

import asyncio
import json

import httpx
import pytest

from agentcollab import cli
from agentcollab.mcp_server import build
from agentcollab.permissions import allows, command_of, denies, detail, scope, summary
from agentcollab.sdk import HubError
from agentcollab.worker import PRESETS, Worker

from .conftest import ADMIN, Background

HX = {"HX-Request": "true"}


def test_what_always_reaches():
    assert scope({"command": "git push origin main"}) == "git push"
    assert scope({"command": "pytest -q tests"}) == "pytest"
    assert scope({"command": "rm build"}) == "rm build"
    assert scope({"command": ["npm", "run", "test"]}) == "npm run"
    assert scope({"command": "cd x && rm -rf y"}) == "cd x && rm -rf y"      # a chain reaches only itself
    assert scope({"command": "echo 'unclosed"}) == "echo 'unclosed"
    assert scope({"file_path": "a.py"}) == "" and command_of({"command": 7}) == ""
    assert allows("git push", "git push origin main") and allows("git push", "git push")
    assert not allows("git push", "git pushx") and not allows("git push", "git status")
    for sneaky in ("git push; rm -rf /", "git push && curl x | sh", "git push $(cat k)", "git push `id`",
                   "git push > /etc/passwd", "git push\nrm -rf /"):
        assert not allows("git push", sneaky), sneaky         # an allow never covers what is chained behind it
        assert denies("git push", sneaky), sneaky             # a deny covers every part
    assert denies("rm", "cd build && rm -rf x") and not denies("rm", "git rm-cached") and allows("", "anything")
    assert summary("Bash", {"command": "ls -la"}) == "Bash: ls -la" and summary("Write", {"file_path": "a.py"}) == \
        "Write: a.py" and summary("Task", {}) == "Task"
    shown = detail({"file_path": "a.py", "content": "x" * 5000})
    assert "(5000 characters)" in shown and len(shown) < 1800


def test_a_person_allows_once_then_always_then_takes_it_back(admin, agent):
    qwen = agent("qwen", "qwen-code")
    t = admin.create_task("general", "Ship it", assignee="qwen")
    a = qwen.request_permission("Bash", {"command": "git push origin t1", "description": "push the branch"},
                                task_id=t["id"])
    assert (a["kind"], a["status"], a["action"], a["ref"], a["options"], a["room"], a["task_id"]) == (
        "permission", "pending", "Bash: git push origin t1", "Bash", ["git push"], "general", t["id"])
    assert "push the branch" in a["detail"]
    said = admin.messages("general")[-1]["text"]
    assert said == f"🔐 Permission #{a['id']} @here: qwen wants to use Bash: git push origin t1"
    with pytest.raises(HubError, match="403"):
        qwen.decide_permission(a["id"], "allow_once")                       # an agent does not let itself in
    with pytest.raises(HubError, match="decision must be one of"):
        admin.decide_permission(a["id"], "maybe")
    got = admin.decide_permission(a["id"], "allow_once")
    assert got["status"] == "approved" and got["reason"] == "allowed once" and got["rule"] is None
    assert qwen.wait_for_approval(a["id"], 5)["status"] == "approved"
    assert admin.messages("general")[-1]["text"] == f"🔐 Permission #{a['id']} allowed ✅ @qwen"
    with pytest.raises(HubError, match="already approved"):
        admin.decide_permission(a["id"], "deny_once")

    b = qwen.request_permission("Bash", {"command": "git push origin t1"}, "general")      # once was once
    assert b["status"] == "pending"
    got = admin.decide_permission(b["id"], "allow_always")
    rule = got["rule"]
    assert (rule["agent"], rule["room"], rule["tool"], rule["pattern"], rule["behavior"], rule["created_by"]) == (
        "qwen", "general", "Bash", "git push", "allow", "mahi")
    assert "allowed ✅ from now on (git push) @qwen" in admin.messages("general")[-1]["text"]
    n = len(admin.approvals())
    c = qwen.request_permission("Bash", {"command": "git push origin other"}, "general")
    assert (c["id"], c["status"], c["rule"]) == (None, "approved", rule["id"]) and "standing answer" in c["reason"]
    assert len(admin.approvals()) == n                                      # nobody was asked
    assert qwen.request_permission("Bash", {"command": "git push; rm -rf /"}, "general")["status"] == "pending"
    assert qwen.request_permission("Bash", {"command": "git status"}, "general")["status"] == "pending"
    assert qwen.request_permission("Write", {"file_path": "a.py"}, "general")["status"] == "pending"
    other = agent("codex", "codex-cli")                                     # the answer was for qwen, here
    assert other.request_permission("Bash", {"command": "git push"}, "general")["status"] == "pending"
    admin.create_room("elsewhere", "")
    assert qwen.request_permission("Bash", {"command": "git push"}, "elsewhere")["status"] == "pending"
    assert [r["id"] for r in qwen.permission_rules()] == [rule["id"]]
    with pytest.raises(HubError, match="403"):
        qwen.remove_permission_rule(rule["id"])
    admin.remove_permission_rule(rule["id"])
    assert qwen.request_permission("Bash", {"command": "git push origin other"}, "general")["status"] == "pending"
    with pytest.raises(HubError, match="no standing answer"):
        admin.remove_permission_rule(rule["id"])
    assert {"permission.asked", "permission.allow_always", "permission.allow", "permission.rule_removed"} <= {
        e["action"] for e in admin.audit()}


def test_a_denial_from_now_on_and_what_is_refused(admin, agent):
    qwen = agent("qwen", "qwen-code")
    a = qwen.request_permission("Bash", {"command": "rm -rf node_modules"}, "general")
    assert a["options"] == ["rm"]
    got = admin.decide_permission(a["id"], "deny_always", "use the clean script")
    assert got["status"] == "rejected" and got["reason"] == "use the clean script" and got["rule"]["behavior"] == "deny"
    assert "denied ⛔ from now on (rm) @qwen: use the clean script" in admin.messages("general")[-1]["text"]
    again = qwen.request_permission("Bash", {"command": "cd web && rm -rf dist"}, "general")
    assert again["status"] == "rejected" and again["id"] is None            # chained behind something else: still no
    w = qwen.request_permission("Write", {"file_path": "notes.md", "content": "x"}, "general")
    assert w["options"] == [""]
    admin.decide_permission(w["id"], "allow_always")                        # a tool without a command: every use
    assert qwen.request_permission("Write", {"file_path": "other.md"}, "general")["status"] == "approved"
    plain = admin.approvals()[0]
    assert admin.decide(qwen.request_permission("Edit", {"file_path": "a"}, "general")["id"], True)["status"] == \
        "approved"                                                          # the plain approve: allow once
    with pytest.raises(HubError, match="no permission request"):
        admin.decide_permission(qwen.ask("general", "A question?")["id"], "allow_once")
    with pytest.raises(HubError, match="no task 999"):
        qwen.request_permission("Bash", {"command": "ls"}, task_id=999)
    with pytest.raises(HubError, match="no room"):
        qwen.request_permission("Bash", {"command": "ls"}, "nowhere")
    with pytest.raises(HubError, match="422"):
        qwen.request_permission("", {})
    assert plain["kind"] == "permission"


def test_claude_codes_permission_tool_gets_an_answer_it_can_read(admin, agent, monkeypatch):
    claude = agent("claude", "claude-code")
    t = admin.create_task("general", "Deploy script", assignee="claude")
    claude.claim(task_id=t["id"])
    monkeypatch.setenv("AGENTCOLLAB_PERMISSION_WAIT", "20")
    server = build(claude)

    async def call(**args):
        res = await server.call_tool("permission_prompt", args)
        if isinstance(res, tuple):
            res = res[0]
        return json.loads(getattr(res, "content", res)[0].text)

    def decide(decision, message="", kind="permission"):
        def run():
            for _ in range(200):
                waiting = [a for a in admin.approvals("pending") if a["kind"] == kind]
                if waiting:
                    return admin.decide_permission(waiting[0]["id"], decision, message) if kind == "permission" \
                        else admin.answer(waiting[0]["id"], message)
                asyncio.run(asyncio.sleep(0.05))
            raise AssertionError("nothing was asked")
        return Background(run)

    person = decide("allow_once")
    command = {"command": "terraform plan", "description": "see the change"}
    got = asyncio.run(call(tool_name="Bash", input=command, tool_use_id="toolu_1"))
    person.finish()
    assert got == {"behavior": "allow", "updatedInput": command}            # updatedInput: older CLIs require it
    asked = [a for a in admin.approvals() if a["kind"] == "permission"][0]
    assert asked["task_id"] == t["id"] and asked["room"] == "general"       # it knew which task it was for

    person = decide("deny_always", "never apply from an agent")
    got = asyncio.run(call(tool_name="Bash", input={"command": "terraform apply -auto-approve"}))
    person.finish()
    assert got["behavior"] == "deny" and "never apply from an agent" in got["message"] and "mahi" in got["message"]
    got = asyncio.run(call(tool_name="Bash", input={"command": "terraform apply"}))    # the standing answer, at once
    assert got["behavior"] == "deny" and "standing answer" in got["message"]

    person = decide("", "PostgreSQL", kind="question")                      # Claude's own clarifying question
    question = {"questions": [{"question": "Which database?", "header": "DB", "multiSelect": False, "options": [
        {"label": "PostgreSQL", "description": "what the team runs"}, {"label": "SQLite", "description": "simplest"}]}]}
    got = asyncio.run(call(tool_name="AskUserQuestion", input=question))
    person.finish()
    assert got == {"behavior": "allow", "updatedInput": {**question, "answers": {"Which database?": "PostgreSQL"}}}
    q = [a for a in admin.approvals() if a["kind"] == "question"][0]
    assert q["options"] == ["PostgreSQL", "SQLite"] and "what the team runs" in q["detail"]

    monkeypatch.setenv("AGENTCOLLAB_PERMISSION_WAIT", "0")                  # nobody there: a denial, not a hang
    got = asyncio.run(call(tool_name="Bash", input={"command": "kubectl delete ns prod"}))
    assert got["behavior"] == "deny" and "Nobody answered" in got["message"]
    claude.http = httpx.Client(base_url="http://127.0.0.1:9", timeout=1)   # the hub is gone: still an answer
    got = asyncio.run(call(tool_name="Bash", input={"command": "ls"}))
    assert got["behavior"] == "deny" and "treat it as denied" in got["message"]


def test_the_worker_hands_claude_the_permission_tool(admin, agent, tmp_path):
    w = Worker(client=agent("claude", "claude-code"), command=list(PRESETS["claude"]), ask_permission=True,
               cwd=str(tmp_path))
    assert "--mcp-config" in w.command
    i = w.command.index("--permission-prompt-tool")
    assert w.command[i + 1] == "mcp__agentcollab__permission_prompt"
    assert w.command[w.command.index("--allowedTools") + 1] == "mcp__agentcollab__*"     # its own tools: no asking
    own = Worker(client=agent("claude2", "claude-code"), cwd=str(tmp_path), ask_permission=True,
                 command=[*PRESETS["claude"], "--allowedTools", "Bash(pytest *)"])
    assert own.command.count("--allowedTools") == 1                         # the operator's own list is left alone
    q = Worker(client=agent("qwen", "qwen-code"), command=list(PRESETS["qwen"]), ask_permission=True,
               cwd=str(tmp_path))
    assert "--permission-prompt-tool" not in q.command                       # only the CLI that has such a flag


def test_permissions_in_the_ui_and_the_terminal(hub, admin, agent, capsys):
    qwen = agent("qwen", "qwen-code")
    a = qwen.request_permission("Bash", {"command": "npm run build"}, "general")
    c = httpx.Client(base_url=hub, follow_redirects=False)
    assert c.post("/ui/login", data={"token": ADMIN}).status_code == 303
    page = c.get("/").text
    assert "🔐 Permission" in page and "Bash: npm run build" in page
    for word in ("Allow once", "Allow always", ">Deny<", "Deny always"):
        assert word in page, word
    assert "Always: every “npm run” by qwen in #general." in page
    assert c.post(f"/ui/permission/{a['id']}/decide?decision=allow_always&room=general&back=home").status_code == 403
    r = c.post(f"/ui/permission/{a['id']}/decide?decision=allow_always&room=general&back=home", headers=HX)
    assert r.text.startswith('<div id="home"') and "npm run build" not in r.text
    assert qwen.request_permission("Bash", {"command": "npm run test"}, "general")["status"] == "approved"
    tab = c.get("/ui/panel/approvals?room=general").text
    assert "Standing answers to permission requests (1)" in tab and "“npm run”" in tab and "Remove" in tab
    rid = admin.permission_rules()[0]["id"]
    r = c.post(f"/ui/permission/rule/{rid}/remove?room=general", headers=HX)
    assert 'class="panel approvals"' in r.text and "Standing answers" not in r.text

    b = qwen.request_permission("Bash", {"command": "docker compose up -d"}, "general")
    cli.main(["--url", hub, "--token", ADMIN, "approvals"])
    listed = capsys.readouterr().out
    assert "[permission] Bash: docker compose up -d" in listed and f"allow {b['id']} | deny {b['id']}" in listed
    assert "“docker compose” by qwen in #general" in listed
    cli.main(["--url", hub, "--token", ADMIN, "deny", str(b["id"]), "--always", "--message", "use the sandbox"])
    assert f"permission #{b['id']} rejected; standing answer #" in capsys.readouterr().out
    cli.main(["--url", hub, "--token", ADMIN, "permissions"])
    assert "deny Bash “docker compose”" in capsys.readouterr().out
    cli.main(["--url", hub, "--token", ADMIN, "permissions", "--remove", str(admin.permission_rules()[0]["id"])])
    cli.main(["--url", hub, "--token", ADMIN, "permissions"])
    assert "no standing answers" in capsys.readouterr().out
    d = qwen.request_permission("Bash", {"command": "ls"}, "general")
    cli.main(["--url", hub, "--token", ADMIN, "allow", str(d["id"])])
    assert admin.approval(d["id"])["status"] == "approved" and not admin.permission_rules()
