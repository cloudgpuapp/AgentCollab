"""Questions: an agent asks the people in a room, with choices or without; a person answers in the web UI,
the terminal or through the API; the agent that asked gets the answer."""

import asyncio
import json
import sqlite3

import pytest

from agentcollab import cli
from agentcollab.mcp_server import build
from agentcollab.sdk import HubError
from agentcollab.store import Store

from .conftest import ADMIN, Background


def test_an_agent_asks_and_a_person_answers(admin, agent):
    qwen = agent("qwen", "qwen-code")
    t = admin.create_task("general", "CSV export")
    q = qwen.ask("general", "Include cancelled orders?", ["Yes", "  ", "No, paid only"], "R2 does not say.", t["id"])
    assert q["kind"] == "question" and q["status"] == "pending" and q["requester"] == "qwen"
    assert q["options"] == ["Yes", "No, paid only"] and q["task_id"] == t["id"]    # a blank choice is no choice
    assert q["id"] in [a["id"] for a in admin.approvals("pending")]
    said = admin.messages("general")[-1]
    assert said["sender"] == "qwen" and "❓ Question" in said["text"] and "(Yes / No, paid only)" in said["text"]

    with pytest.raises(HubError, match="403"):                  # an agent does not answer for the people
        qwen.answer(q["id"], "Yes")
    with pytest.raises(HubError, match="is a question: answer it"):
        admin.decide(q["id"], True)                             # a question is answered, not approved
    a = admin.answer(q["id"], "  No, paid only  ")
    assert a["status"] == "answered" and a["reason"] == "No, paid only" and a["decided_by"] == "mahi"
    assert qwen.wait_for_approval(q["id"], 5)["reason"] == "No, paid only"
    told = admin.messages("general")[-1]
    assert told["text"] == f"💬 @qwen answer to #{q['id']}: No, paid only" and "qwen" in told["mentions"]
    assert [m for m in qwen.inbox() if "answer to" in m["text"]]            # it also arrives as a mention
    with pytest.raises(HubError, match="already answered"):
        admin.answer(q["id"], "Yes")
    assert {"question.asked", "question.answered"} <= {e["action"] for e in admin.audit()}


def test_what_a_question_refuses(admin, agent):
    qwen = agent("qwen", "qwen-code")
    with pytest.raises(HubError, match="no task 999"):
        qwen.ask("general", "About which task?", task_id=999)
    with pytest.raises(HubError, match="no room"):
        qwen.ask("nowhere", "Anyone?")
    with pytest.raises(HubError, match="422"):
        qwen.ask("general", "")
    with pytest.raises(HubError, match="422"):
        qwen.ask("general", "Which of these nine?", [str(n) for n in range(9)])
    q = qwen.ask("general", "Free text?")
    assert q["options"] == []
    with pytest.raises(HubError, match="422"):
        admin.answer(q["id"], "")
    with pytest.raises(HubError, match="needs some text"):
        admin.answer(q["id"], "   ")
    plain = qwen.request_approval("general", "deploy?")
    with pytest.raises(HubError, match=f"no question {plain['id']}"):
        admin.answer(plain["id"], "yes")
    with pytest.raises(HubError, match="no question 999"):
        admin.answer(999, "yes")


def test_a_waiting_agent_gets_the_answer_as_soon_as_it_is_given(admin, agent):
    qwen = agent("qwen", "qwen-code")
    q = qwen.ask("general", "Postgres or SQLite?", ["Postgres", "SQLite"])
    got = {}
    waiting = Background(lambda: got.update(qwen.wait_for_approval(q["id"], 20)))
    admin.answer(q["id"], "Postgres")
    waiting.finish(15)
    assert got["status"] == "answered" and got["reason"] == "Postgres"


def test_mcp_ask_human_and_get_answer(admin, agent):
    claude = agent("claude", "claude-desktop")
    server = build(claude)

    async def call(name, **args):
        res = await server.call_tool(name, args)
        if isinstance(res, tuple):
            res = res[0]
        return getattr(res, "content", res)[0].text

    async def run():
        assert {"ask_human", "get_answer"} <= {t.name for t in await server.list_tools()}
        asked = json.loads(await call("ask_human", room="general", question="Ship on Friday?",
                                      options=["Yes", "Wait for QA"], wait_seconds=0))
        assert asked["status"] == "pending" and asked["answer"] is None and asked["options"] == ["Yes", "Wait for QA"]
        await asyncio.to_thread(admin.answer, asked["question_id"], "Wait for QA")
        again = json.loads(await call("get_answer", question_id=asked["question_id"]))
        assert again == {**asked, "status": "answered", "answer": "Wait for QA", "answered_by": "mahi"}
        plain = await asyncio.to_thread(admin.request_approval, "general", "deploy?")
        assert "is not a question" in await call("get_answer", question_id=plain["id"])

    asyncio.run(run())


def test_answering_from_the_terminal(hub, admin, agent, capsys):
    qwen = agent("qwen", "qwen-code")
    a = qwen.ask("general", "Which region?", ["Singapore", "Frankfurt"], "Latency for India matters.")
    b = qwen.ask("general", "How many replicas?")
    cli.main(["--url", hub, "--token", ADMIN, "approvals"])
    listed = capsys.readouterr().out
    assert "[question] Which region?" in listed and "1. Singapore" in listed and "2. Frankfurt" in listed
    assert f"answer {a['id']} NUMBER |" in listed and f'answer {b["id"]} "your answer"' in listed
    assert "approve" not in listed                              # nothing here is approved or rejected
    cli.main(["--url", hub, "--token", ADMIN, "answer", str(a["id"]), "2"])
    assert f"question #{a['id']} answered: Frankfurt" in capsys.readouterr().out
    cli.main(["--url", hub, "--token", ADMIN, "answer", str(b["id"]), "3"])     # no choices: a number is a number
    assert admin.approval(b["id"])["reason"] == "3"
    c = qwen.ask("general", "Name of the service?", ["shop-api", "orders"])
    cli.main(["--url", hub, "--token", ADMIN, "answer", str(c["id"]), "call", "it", "storefront"])
    assert admin.approval(c["id"])["reason"] == "call it storefront"
    with pytest.raises(SystemExit, match="already answered"):
        cli.main(["--url", hub, "--token", ADMIN, "answer", str(c["id"]), "again"])


def test_a_database_from_before_questions_gains_the_choices_column(tmp_path):
    """Approvals made by an older hub have no `options`; they read as questions without choices would."""
    path = str(tmp_path / "old.db")
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute("alter table approvals drop column options")
    db.execute("insert into rooms(name, topic, created_by, created_at) values('general', '', 'mahi', 1)")
    db.execute("insert into approvals(room, requester, action, created_at) values('general', 'qwen', 'deploy?', 1)")
    db.commit()
    db.close()
    store = Store(path)
    assert store.migrated == ["approvals.options"]
    assert store.get_approval(1)["options"] == []
    q = store.request_approval("general", "qwen", "A or B?", kind="question", options=["A", "B"])
    assert store.answer(q["id"], "mahi", "B")["reason"] == "B"
    store.close()
