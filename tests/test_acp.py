"""An agent over the Agent Client Protocol: the adapter talks to a stand-in agent that speaks the protocol on
stdin and stdout. What the agent asks permission for goes to the hub; its plan shows as the task's steps."""

import json
import os
import sys
import time
from pathlib import Path

import pytest

from agentcollab.acp import Acp
from agentcollab.worker import Worker

from .conftest import Background

FAKE = str(Path(__file__).parent / "fake_acp_agent.py")


def agent_cmd(mode="work"):
    return [sys.executable, FAKE, mode]


def env_for(client, tmp_path, task=None, edits=True):
    return {**os.environ, "AGENTCOLLAB_URL": client.url, "AGENTCOLLAB_TOKEN": client.token,
            "AGENTCOLLAB_TASK": str(task["id"]) if task else "", "AGENTCOLLAB_EDITS": "1" if edits else "",
            "FAKE_ACP_LOG": str(tmp_path / "seen.json")}


def decide(admin, decision, message=""):
    def run():
        for _ in range(300):
            waiting = [a for a in admin.approvals("pending") if a["kind"] == "permission"]
            if waiting:
                return admin.decide_permission(waiting[0]["id"], decision, message)
            time.sleep(0.05)
        raise AssertionError("the agent asked for nothing")
    return Background(run)


def test_an_agent_over_acp_works_and_what_it_asks_goes_to_the_hub(admin, agent, tmp_path):
    gemini = agent("gemini", "gemini-cli")
    admin.create_room("shop", "")
    t = admin.create_task("shop", "Add the feature file", assignee="gemini")
    gemini.claim(task_id=t["id"])
    person = decide(admin, "allow_always")
    env = env_for(gemini, tmp_path, t)
    code, text, usage = Acp(agent_cmd(), wait=20).run("Add feature.txt", str(tmp_path), env, 30)
    person.finish()
    assert (code, text, usage) == (0, "wrote feature.txt; push done", None)
    assert (tmp_path / "feature.txt").read_text() == "feature\n"
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["client"]["protocolVersion"] == 1 and seen["client"]["clientInfo"]["name"] == "agentcollab"
    assert seen["client"]["clientCapabilities"] == {"fs": {"readTextFile": False, "writeTextFile": False},
                                                    "terminal": False}
    assert seen["session"] == {"cwd": str(tmp_path), "mcpServers": []}
    assert seen["prompt"] == [{"type": "text", "text": "Add feature.txt"}]
    assert seen["asked"] == {"read": "yes", "edit": "yes", "execute": "yes"}
    assert seen["files"]["code"] == -32601                  # it reads its own files: this client offers none
    asked = [a for a in admin.approvals() if a["kind"] == "permission"]
    assert len(asked) == 1                                  # reading and, in its own worktree, editing: not asked
    assert (asked[0]["action"], asked[0]["ref"], asked[0]["room"], asked[0]["task_id"], asked[0]["requester"]) == (
        "execute: git push origin t1", "execute", "shop", t["id"], "gemini")
    assert "gemini: Write feature.txt (1/3 done)" in admin.task(t["id"])["progress"]     # its plan, as a step
    # "always" was the person's answer: the same command is not asked about again
    code, text, _ = Acp(agent_cmd(), wait=20).run("Again", str(tmp_path), env_for(gemini, tmp_path, t), 30)
    assert code == 0 and len([a for a in admin.approvals() if a["kind"] == "permission"]) == 1


def test_where_it_may_not_edit_an_edit_is_asked_too(admin, agent, tmp_path):
    gemini = agent("gemini", "gemini-cli")
    asked = []

    def person():
        for decision in ("deny_once", "deny_once"):
            for _ in range(300):
                waiting = [a for a in admin.approvals("pending") if a["kind"] == "permission"]
                if waiting:
                    asked.append(waiting[0]["action"])
                    admin.decide_permission(waiting[0]["id"], decision)
                    break
                time.sleep(0.05)
    p = Background(person)
    env = env_for(gemini, tmp_path, edits=False)
    code, text, _ = Acp(agent_cmd(), wait=20).run("Review it", str(tmp_path), env, 30)
    p.finish()
    assert code == 0 and text == "was not allowed to write feature.txt; push not allowed"
    assert asked == ["edit: feature.txt", "execute: git push origin t1"] and not (tmp_path / "feature.txt").exists()
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["asked"] == {"read": "yes", "edit": "no", "execute": "no"}
    # nobody answers: a denial after the wait, not a hang
    code, text, _ = Acp(agent_cmd(), wait=0).run("Review it", str(tmp_path), env_for(gemini, tmp_path, edits=False), 30)
    assert code == 0 and "not allowed" in text


@pytest.mark.parametrize("mode, code, says", [
    ("auth", 1, "session/new failed: Authentication required (log in with the agent's own CLI first)"),
    ("crash", 1, "the agent exited during session/prompt. Traceback: model quota exhausted"),
    ("refuse", 1, "stopped: refusal"),
])
def test_what_goes_wrong_is_said(admin, agent, tmp_path, mode, code, says):
    gemini = agent("gemini", "gemini-cli")
    person = decide(admin, "allow_once") if mode == "refuse" else None
    got, text, _ = Acp(agent_cmd(mode), wait=20).run("Do it", str(tmp_path), env_for(gemini, tmp_path), 30)
    if person:
        person.finish()
    assert got == code and says in text


def test_an_agent_that_does_not_finish_is_told_and_stopped(admin, agent, tmp_path):
    gemini = agent("gemini", "gemini-cli")
    t0 = time.monotonic()
    code, text, _ = Acp(agent_cmd("slow")).run("Do it", str(tmp_path), env_for(gemini, tmp_path), 3)
    assert code == 124 and "did not finish in time" in text and time.monotonic() - t0 < 20
    assert Acp(["no-such-agent-cli", "--acp"]).run("x", str(tmp_path), env_for(gemini, tmp_path), 5)[0] == 127
    with pytest.raises(ValueError, match="ACP mode"):
        Acp([])


def test_a_worker_runs_its_agent_over_acp(admin, agent, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_ACP_LOG", str(tmp_path / "seen.json"))
    gemini = agent("gemini", "gemini-cli")
    t = admin.create_task("general", "Add the feature file", assignee="gemini")
    gemini.claim(task_id=t["id"])
    w = Worker(client=gemini, command=["acp"], adapter=Acp(agent_cmd(), mcp=True, wait=20), cwd=str(tmp_path))
    person = decide(admin, "deny_once", "the worker pushes, not you")
    code, out = w.run_cli("Add feature.txt", cwd=str(tmp_path), task_id=t["id"])
    person.finish()
    assert code == 0 and out == "wrote feature.txt; push not allowed"      # in its worktree: edits without asking
    seen = json.loads((tmp_path / "seen.json").read_text())
    server = seen["session"]["mcpServers"][0]                               # the hub's tools, handed to the agent
    assert server["name"] == "agentcollab" and server["args"] == ["-m", "agentcollab.mcp_server"]
    assert {"name": "AGENTCOLLAB_TASK", "value": str(t["id"])} in server["env"]
    assert [a["task_id"] for a in admin.approvals() if a["kind"] == "permission"] == [t["id"]]
