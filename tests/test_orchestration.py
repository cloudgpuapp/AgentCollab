"""Recovery, human-in-the-loop planning, project documents, orchestrator guardrails, tokens and Ponytail."""

import base64
import io
import time
import zipfile
from pathlib import Path

import httpx
import pytest

from agentcollab import rules
from agentcollab.extract import extract_text
from agentcollab.policy import DEFAULT_POLICY, check_diff
from agentcollab.sdk import Client, HubError
from agentcollab.worker import Worker, usage_from_output

from .conftest import ADMIN


def wait_until(fn, timeout=6.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.1)
    return False


# ---------- crash / stuck recovery ----------
def test_crashed_agent_task_is_requeued_then_blocked(fast_hub):
    admin = Client(fast_hub, ADMIN)
    tok = admin.register("qwen", "qwen-code", ["code"])["token"]
    a = Client(fast_hub, tok, instance="crashy")
    a.join("general")
    t = admin.create_task("general", "flaky job")
    assert a.claim()["id"] == t["id"]
    a.heartbeat(t["id"], "parsed half the files")       # checkpoint, then the process "dies"
    assert wait_until(lambda: admin.task(t["id"])["status"] == "open")
    task = admin.task(t["id"])
    assert "parsed half the files" in task["progress"] and "lease of qwen" in task["progress"]
    assert any("stopped responding" in m["text"] for m in admin.messages("general"))

    b = Client(fast_hub, tok, instance="second")
    b.claim()                                            # attempt 2 (max_attempts=2) also dies
    assert wait_until(lambda: admin.task(t["id"])["status"] == "blocked")
    assert admin.recovery()["blocked"][0]["id"] == t["id"]
    t2 = admin.reassign(t["id"], "any", "smaller scope please")
    assert t2["status"] == "open" and t2["attempts"] == 0


def test_restarted_instance_resumes_its_task(fast_hub):
    admin = Client(fast_hub, ADMIN)
    tok = admin.register("claude-code", "claude-code", ["code"])["token"]
    first = Client(fast_hub, tok, instance="host:worker:claude:abc")
    first.join("general")
    t = admin.create_task("general", "long job")
    first.claim()
    again = Client(fast_hub, tok, instance="host:worker:claude:abc")  # same stable id after restart
    assert again.claim() is None                                      # normal claim doesn't re-hand it
    resumed = again.claim(resume=True)
    assert resumed["id"] == t["id"] and "resumed after restart" in resumed["progress"]


def test_hub_resyncs_github_after_downtime(fast_hub, fake_github):
    admin = Client(fast_hub, ADMIN)
    admin.create_workspace("app", "mahi80/app", ci_required=False, review_required=False)
    dev = Client(fast_hub, admin.register("codex", "codex-cli", ["code"], workspaces=["app"])["token"])
    t = admin.create_task("app", "x")
    dev.claim()
    pr = dev.open_pr(t["id"])["pr_number"]
    fake_github.prs[pr]["merged"] = True                 # merged on GitHub while the webhook was missed
    admin.run_recovery()
    assert admin.task(t["id"])["status"] == "merged"


# ---------- human-in-the-loop planning ----------
def test_requirement_plan_needs_human_approval_and_edits(admin, agent):
    planner = agent("claude-desktop", "claude-desktop", ["plan"])
    coder = agent("qwen", "qwen-code", ["code"])
    planner.join("general")
    brd = admin.add_artifact("BRD export", "brd", text="Users must export CSV. Must be audited.")
    plan_task = admin.new_requirement("general", "Export feature", "From the BRD", artifacts=[brd["id"]])
    assert "artifact" in plan_task["detail"] and plan_task["kind"] == "plan"
    with pytest.raises(HubError, match="needs capabilities"):
        coder.claim(task_id=plan_task["id"])
    planner.claim(task_id=plan_task["id"])
    with pytest.raises(HubError, match="earlier tasks"):
        planner.submit_plan(plan_task["id"], "s", [{"key": "a", "title": "A", "depends_on": ["b"]}])
    planner.submit_plan(plan_task["id"], "two steps", [
        {"key": "api", "title": "Export API", "requires": ["code"], "paths": ["src/export/*"]},
        {"key": "audit", "title": "Audit log", "depends_on": ["api"]}])
    assert admin.tasks(status="open") == []             # nothing starts before a human says yes

    ap = [a for a in admin.approvals("pending") if a["kind"] == "plan"][0]
    admin.decide(ap["id"], False, "add a docs task")      # reject → back to planner with feedback
    assert "add a docs task" in admin.task(plan_task["id"])["progress"]
    planner.submit_plan(plan_task["id"], "v2", [{"key": "api", "title": "Export API"},
                                                {"key": "docs", "title": "Docs", "depends_on": ["api"]}])
    ap = [a for a in admin.approvals("pending") if a["kind"] == "plan"][0]
    edited = [{"key": "api", "title": "Export API (CSV only)", "requires": ["code"], "paths": ["src/export/*"]},
              {"key": "docs", "title": "Docs", "depends_on": ["api"]}]
    admin.decide(ap["id"], True, plan=edited)             # human edits before approving
    created = {t["title"]: t for t in admin.tasks() if t["parent_id"] == plan_task["id"]}
    assert set(created) == {"Export API (CSV only)", "Docs"}
    assert created["Docs"]["depends_on"] == [created["Export API (CSV only)"]["id"]]
    assert created["Export API (CSV only)"]["paths"] == ["src/export/*"]
    assert "Export API (CSV only)" in admin.brief("general") or admin.task(plan_task["id"])["status"] == "done"


# ---------- project documents ----------
def _docx(text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", f"<w:document><w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p>"
                                         "</w:body></w:document>")
    return buf.getvalue()


def _pptx():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("ppt/slides/slide1.xml", "<p:sld><a:t>Kickoff</a:t><a:t>Scope &amp; goals</a:t></p:sld>")
        z.writestr("ppt/slides/slide2.xml", "<p:sld><a:t>Timeline</a:t></p:sld>")
    return buf.getvalue()


def test_text_extraction():
    assert "Must export CSV" in extract_text("BRD.docx", _docx("Must export CSV"))
    deck = extract_text("kickoff.pptx", _pptx())
    assert "Slide 1" in deck and "Scope & goals" in deck and deck.index("Kickoff") < deck.index("Timeline")
    eml = b"From: pm@x.com\r\nTo: dev@x.com\r\nSubject: Scope change\r\n\r\nDrop PDF export.\r\n"
    assert "Subject: Scope change" in extract_text("mail.eml", eml) and "Drop PDF" in extract_text("mail.eml", eml)
    assert "could not extract" in extract_text("bad.docx", b"not a zip")


def test_agents_analyse_and_propose_doc_changes_with_human_approval(admin, agent):
    admin.create_workspace("app", "mahi80/app")
    ba = agent("claude-desktop", "claude-desktop", ["plan"], workspaces=["app"])
    up = admin.add_artifact("BRD", "brd", "app", text="Export CSV.\nAudit everything.\n")
    aid = up["id"]
    docx = admin._call("POST", f"/api/artifacts/{aid}/versions", json={
        "filename": "BRD.docx", "content_b64": base64.b64encode(_docx("Export CSV and XLSX")).decode()})
    assert docx["status"] == "current"                    # human uploads go live
    ba.note_artifact(aid, "Gap: no retention period for audit logs.")
    prop = ba.propose_version(aid, text="Export CSV and XLSX.\nAudit everything for 7 years.\n",
                              summary="add retention")
    assert prop["status"] == "proposed"
    art = admin.artifact(aid)
    assert art["current_version"] == 2 and art["notes"][0]["author"] == "claude-desktop"
    d = admin.artifact_diff(aid)["diff"]
    assert "+Audit everything for 7 years." in d and d.startswith("diff --git")
    ap = [a for a in admin.approvals("pending") if a["kind"] == "artifact"][0]
    admin.decide(ap["id"], True)
    assert admin.artifact(aid)["current_version"] == 3
    assert "7 years" in ba.artifact_text(aid)["text"]
    assert admin.changes("app")["documents"] == []


# ---------- orchestrator guardrails ----------
SECRET_DIFF = ("diff --git a/src/app.py b/src/app.py\n+++ b/src/app.py\n"
               "+AWS_KEY = 'AKIAABCDEFGHIJKLMNOP'\n")


def test_policy_engine_rules():
    found = {v["rule"] for v in check_diff(SECRET_DIFF, DEFAULT_POLICY)}
    assert "secret" in found
    d = "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n+on: push\n" \
        "diff --git a/requirements.txt b/requirements.txt\n+leftpad\n" \
        "diff --git a/src/other.py b/src/other.py\n+x = 1\n"
    found = {(v["rule"], v["severity"]) for v in check_diff(d, DEFAULT_POLICY, ["src/export/*"])}
    assert ("protected_path", "block") in found and ("dependency_change", "warn") in found
    assert ("out_of_scope", "warn") in found


def test_orchestrator_pauses_secret_leak_and_human_can_override(admin, agent):
    sup = agent("orchestrator", "claude-code", ["orchestrate"])
    dev = agent("qwen", "qwen-code", ["code"])
    dev.join("general")
    t = admin.create_task("general", "add config", paths=["src/*"])
    dev.claim()
    dev.heartbeat(t["id"], diff="diff --git a/src/a.py b/src/a.py\n+x = 1\n")
    assert admin.task(t["id"])["violations"] == []
    dev.heartbeat(t["id"], diff=SECRET_DIFF + "diff --git a/docs/x.md b/docs/x.md\n+hi\n")
    task = admin.task(t["id"])
    assert task["status"] == "blocked" and {v["rule"] for v in task["violations"]} >= {"secret", "out_of_scope"}
    assert any("@orchestrator" in m["text"] for m in admin.messages("general"))
    ap = [a for a in admin.approvals("pending") if a["kind"] == "policy"][0]
    admin.decide(ap["id"], True, "fake key used in a test fixture")
    assert admin.task(t["id"])["status"] == "claimed"
    with pytest.raises(HubError, match="403"):
        dev.pause(t["id"], "nope")
    sup.pause(t["id"], "drifting into docs")
    assert admin.task(t["id"])["status"] == "blocked"
    sup.resume_task(t["id"], "ok now")
    assert admin.task(t["id"])["status"] == "claimed"


def test_pr_blocked_when_branch_touches_protected_files(admin, agent, fake_github):
    admin.create_workspace("app", "mahi80/app")
    dev = agent("codex", "codex-cli", ["code"], workspaces=["app"])
    t = admin.create_task("app", "tweak")
    dev.claim()
    fake_github.compare_text = "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n+x\n"
    with pytest.raises(HubError, match="orchestrator blocked this PR"):
        dev.open_pr(t["id"])
    assert fake_github.prs == {}


def test_token_budget_and_waste_report(admin, agent):
    admin.create_workspace("app", "mahi80/app", policy={"max_tokens_per_task": 1000})
    dev = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    t = admin.create_task("app", "loop-prone")
    dev.claim()
    dev.record_run(t["id"], "work", 300, 100, 5, 1)         # failed run = waste
    dev.record_run(t["id"], "checks-fix", 300, 100, 5, 0)
    assert admin.task(t["id"])["status"] == "claimed"
    dev.record_run(t["id"], "work", 300, 100, 5, 0)         # 1200 > 1000 budget → paused
    assert admin.task(t["id"])["status"] == "blocked"
    rep = admin.tokens("app")
    assert rep["total_tokens"] == 1200 and rep["wasted_tokens"] == 800 and rep["agents"]["qwen"]["waste_pct"] == 67
    prog = admin.progress("app")
    assert prog["tokens"]["total_tokens"] == 1200 and prog["by_status"] == {"blocked": 1}


def test_usage_parsing():
    out = ('{"result": "ok", "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 7},'
           ' "total_cost_usd": 0.01}')
    tin, tout, cost, est = usage_from_output("p" * 400, out)
    assert (tin, tout, cost, est) == (15, 7, 0.01, False)
    assert usage_from_output("p" * 400, "x" * 40) == (100, 10, None, True)


def test_brief_is_the_shared_state(admin, agent):
    admin.create_workspace("app", "mahi80/app", policy={"max_diff_lines": 300})
    admin.decide_on("Use PostgreSQL; no new ORMs", "app")
    other = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    t1 = admin.create_task("app", "Parser", paths=["src/parser/*"])
    other.claim(task_id=t1["id"])
    t2 = admin.create_task("app", "Exporter", paths=["src/export/*"])
    b = admin.brief(task_id=t2["id"])
    for needle in ("Max 300 changed lines", "Use PostgreSQL", "#1 Parser — qwen", "only change: src/export/*",
                   "Code quality"):
        assert needle in b, needle


def test_supervisor_corrects_or_pauses_drift(admin, agent):
    sup = agent("orchestrator", "claude-code", ["orchestrate"])
    dev = agent("qwen", "qwen-code", ["code"])
    dev.join("general")
    t = admin.create_task("general", "fix typo in README")
    dev.claim()
    dev.heartbeat(t["id"], diff="diff --git a/src/db.py b/src/db.py\n+DROP TABLE users\n")
    say_pause = ["python3", "-c", "print('ACTION: PAUSE rewriting the DB is not a README typo fix')", "{prompt}"]
    w = Worker(client=sup, command=say_pause, poll_wait=0, supervisor=True, log=lambda *_: None)
    w.step(wait=0)
    assert admin.task(t["id"])["status"] == "blocked"
    assert "not a README typo fix" in admin.task(t["id"])["progress"]
    w.step(wait=0)                                          # same diff isn't re-reviewed


def test_ponytail_rules_default_and_fallback(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENTCOLLAB_RULES")
    monkeypatch.setattr(rules, "CACHE", tmp_path / "p.md")
    ok = httpx.MockTransport(lambda r: httpx.Response(200, text="# Ponytail\nlaziest senior dev"))
    r = rules.get_rules(transport=ok)
    assert r["name"] == "ponytail" and r["source"] == "github" and "laziest" in r["text"]
    assert rules.get_rules(transport=ok)["source"] == "cache"
    (tmp_path / "p.md").unlink()
    down = httpx.MockTransport(lambda r: httpx.Response(503))
    r = rules.get_rules(transport=down)
    assert r["source"] == "fallback" and "reuse existing code" in r["text"]
    assert rules.get_rules("none")["text"] == ""


def test_an_agent_cannot_rewrite_what_instructs_the_next_agent():
    """`claude -p` runs the hooks in a repository's .claude/settings.json and connects the servers in its
    .mcp.json without asking, and every CLI reads its instruction file. A change to any of them is a person's."""
    def rules(path: str) -> list[tuple[str, str]]:
        diff = f"diff --git a/{path} b/{path}\n+x\n"
        return [(v["rule"], v["severity"]) for v in check_diff(diff, DEFAULT_POLICY)]
    for path in (".claude/settings.json", ".claude/hooks/after.sh", "services/api/.claude/settings.local.json",
                 ".mcp.json", "CLAUDE.md", "docs/CLAUDE.md", "AGENTS.md", ".codex/config.toml",
                 ".gemini/settings.json", "GEMINI.md", ".qwen/settings.json", "QWEN.md", ".cursor/rules/style.mdc",
                 ".cursorrules", "Claude.md", ".Claude/settings.json", "docs/agents.md",    # case: as macOS reads it
                 # a skill is a standing instruction too: where skills.sh installs them, and the other CLIs' folders
                 ".agents/skills/react/SKILL.md", "apps/web/.agents/skills/a/SKILL.md", "skills-lock.json",
                 ".qoder/settings.json", ".qoder/skills/x/SKILL.md", ".opencode/plugin/x.ts", "opencode.json",
                 ".github/copilot-instructions.md", ".github/instructions/python.instructions.md"):
        assert rules(path) == [("agent_config", "block")], path
    for path in ("README.md", "src/claude.py", "claude/notes.txt", "mcp.json.example", "docs/agents-guide.md"):
        assert rules(path) == [], path
    assert rules(".ENV.production") == [("protected_path", "block")]        # the same holds for every path rule


def test_an_agent_cannot_accept_a_licence_for_you():
    """Emulator images ask for ACCEPT_EULA=Y. Written into the repository by an agent, that is the agent agreeing
    to licence terms in a person's name: a blocking finding, like a secret."""
    from agentcollab.policy import DEFAULT_POLICY, check_diff

    def rules(added: str) -> list[tuple[str, str]]:
        diff = f"diff --git a/compose.sandbox.yml b/compose.sandbox.yml\n+{added}\n"
        return [(v["rule"], v["severity"]) for v in check_diff(diff, DEFAULT_POLICY)]
    for accepted in ('      ACCEPT_EULA: "Y"', "ACCEPT_EULA=Y", "  ACCEPT_EULA: y", "accept_eula: 'yes'",
                     '"ACCEPT_EULA": "Y",', "ENV ACCEPT_EULA=1", "ACCEPT_EULA: true", "      - ACCEPT_EULA=Y",
                     "docker run -e ACCEPT_EULA=Y mcr.microsoft.com/mssql/server", "export ACCEPT_EULA=Y",
                     '    environment: {ACCEPT_EULA: "Y", SQL_SERVER: db}', "  - {starter: bus, accept_eula: \"Y\"}"):
        assert rules(accepted) == [("licence_accepted", "block")], accepted
    for left_to_a_person in ('      ACCEPT_EULA: "${ACCEPT_EULA:?set ACCEPT_EULA=Y once you have read the terms}"',
                             "ACCEPT_EULA: ${ACCEPT_EULA}", 'ACCEPT_EULA: "N"', "# set ACCEPT_EULA in your shell",
                             "ACCEPT_EULA: *accepted", "Set ACCEPT_EULA=Y in your shell after reading the terms.",
                             "# ACCEPT_EULA=Y is the operator's to set"):
        assert rules(left_to_a_person) == [], left_to_a_person
    shipped = (Path(__file__).parents[1] / "agentcollab/starters/azure-messaging/compose.sandbox.yml").read_text()
    header = "diff --git a/compose.sandbox.yml b/compose.sandbox.yml\n"
    as_diff = header + "".join(f"+{line}\n" for line in shipped.splitlines())
    assert check_diff(as_diff, DEFAULT_POLICY) == []          # the starter itself passes the hub's own rules
