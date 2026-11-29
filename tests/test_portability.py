"""The same behaviour on any machine: Linux, macOS, Windows, a console in an older code page, a program that
prints bytes that are not UTF-8, a prompt longer than the operating system lets a program be started with."""

import ast
import os
import subprocess
import sys
from pathlib import Path

import agentcollab
from agentcollab import worker
from agentcollab.worker import Worker

from .conftest import ADMIN

PACKAGE = Path(agentcollab.__file__).parent
TEXT_FILES = ("NamedTemporaryFile", "TemporaryFile", "SpooledTemporaryFile")


def default_encoding(call: ast.Call) -> str | None:
    """What this call leaves to the machine's default text encoding (cp1252 on Windows), or None."""
    def given(name):
        return next((k.value for k in call.keywords if k.arg == name), None)

    def value(node):
        return node.value if isinstance(node, ast.Constant) else None
    f = call.func
    name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
    if given("encoding") is not None:
        return None
    if name in ("read_text", "write_text"):
        return name
    if name == "open" and isinstance(f, ast.Name):
        mode = value(given("mode")) if given("mode") is not None else value(call.args[1]) if len(call.args) > 1 else "r"
        return None if "b" in str(mode) else f"open(mode={mode!r})"
    if name in TEXT_FILES:
        mode = value(given("mode")) if given("mode") is not None else value(call.args[0]) if call.args else "w+b"
        return None if "b" in str(mode) else f"{name}(mode={mode!r})"
    if value(given("text")) or value(given("universal_newlines")):   # subprocess.run(..., text=True)
        return f"{name}(text=True)"
    return None


def test_nothing_in_the_package_is_left_to_the_machines_text_encoding():
    found = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if "starters" in path.parts:          # files copied into other projects, not code the hub runs
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and default_encoding(node):
                found.append(f"{path.relative_to(PACKAGE.parent).as_posix()}:{node.lineno} {default_encoding(node)}")
    assert not found, "say encoding=\"utf-8\" (and errors=\"replace\" for what another program printed):\n" + "\n".join(
        found)


def test_the_check_above_sees_what_it_is_for():
    def first(code: str) -> str | None:
        return next((default_encoding(n) for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Call)), None)
    assert first("p.read_text()") == "read_text" and first("p.write_text(x)") == "write_text"
    assert first("open(p)") == "open(mode='r')" and first("open(p, 'w')") == "open(mode='w')"
    assert first("subprocess.run(a, text=True)") == "run(text=True)"
    assert first("tempfile.NamedTemporaryFile('w+')") == "NamedTemporaryFile(mode='w+')"
    for fine in ("p.read_text(encoding='utf-8')", "open(p, 'rb')", "open(p, mode='wb')", "subprocess.run(a)",
                 "subprocess.run(a, encoding='utf-8')", "tempfile.NamedTemporaryFile()", "os.open(p, 0)"):
        assert first(fine) is None, fine


def test_the_command_line_prints_on_a_pipe_in_any_code_page(hub, admin):
    """An agent runs `agentcollab …` through its shell tool and reads the output from a pipe. On Windows (and in the
    C locale) that pipe is not UTF-8, and the arrow in this line used to end the command with a UnicodeEncodeError."""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONIOENCODING"}
    env.update(PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", LC_ALL="C", LANG="C")
    p = subprocess.run([sys.executable, "-m", "agentcollab.cli", "--url", hub, "--token", ADMIN, "workspace", "add",
                        "app", "mahi80/app", "--no-ci"], capture_output=True, env=env, check=False, timeout=60)
    assert p.returncode == 0, p.stderr.decode("utf-8", "replace")
    assert "workspace app → mahi80/app".encode() in p.stdout
    assert [w["name"] for w in admin.workspaces()] == ["app"]


def test_bytes_that_are_not_utf8_in_what_an_agent_prints_do_not_stop_the_worker(agent):
    cli_ = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'caf\\xe9 \\xff\\xfe done\\n')", "{prompt}"]
    w = Worker(client=agent("qwen", "qwen-code", ["code"]), command=cli_, poll_wait=0, log=lambda *_: None)
    assert w.run_cli("say something") == (0, "caf� �� done")


def test_a_program_that_cannot_be_started_is_an_outcome_for_the_worker(agent, tmp_path):
    client = agent("qwen", "qwen-code", ["code"])
    not_a_program = tmp_path / "agent.exe"          # there, but nothing this machine can start
    not_a_program.write_bytes(b"just some text\n")
    code, why = Worker(client=client, command=[str(not_a_program), "{prompt}"], poll_wait=0,
                       log=lambda *_: None).run_cli("hello")
    assert code == 126 and why.startswith(f"could not start {not_a_program}: ")
    code, why = Worker(client=client, command=[str(tmp_path / "nothing-here"), "{prompt}"], poll_wait=0,
                       log=lambda *_: None).run_cli("hello")
    assert code == 127 and "command not found" in why


def test_a_batch_file_is_never_handed_a_prompt(agent, tmp_path, monkeypatch):
    """On Windows an agent installed with npm is `name.cmd`. cmd.exe would read the prompt as command text."""
    ran = tmp_path / "ran.txt"
    batch = tmp_path / "agent.cmd"
    batch.write_bytes(f'@echo ran > "{ran}"\r\n'.encode())
    w = Worker(client=agent("qwen", "qwen-code", ["code"]), command=[str(batch), "-p", "{prompt}"], poll_wait=0,
               log=lambda *_: None)
    monkeypatch.setattr(worker, "WINDOWS", True)
    code, why = w.run_cli("fix the tests & del /q *")
    assert code == 126 and "agent.cmd is a batch file" in why and "WSL" in why
    assert not ran.exists()
    monkeypatch.setattr(worker, "WINDOWS", False)   # elsewhere a name ending in .cmd is a name like any other
    assert worker.batch_file(str(batch)) is None


def test_a_prompt_too_long_to_start_a_program_with_is_refused_before_anything_runs(agent, tmp_path):
    ran = tmp_path / "ran.txt"
    cli_ = [sys.executable, "-c", "import sys; open(sys.argv[2], 'w').write('ran')", "{prompt}", str(ran)]
    w = Worker(client=agent("qwen", "qwen-code", ["code"]), command=cli_, poll_wait=0, log=lambda *_: None)
    code, why = w.run_cli("é" * (worker.PROMPT_LIMIT // 2 + 1))            # counted in bytes, as the system counts
    assert code == worker.TOO_LONG
    assert f"more than a program can be started with on this machine ({worker.PROMPT_LIMIT:,})" in why
    assert not ran.exists()
    assert w.run_cli("é" * (worker.PROMPT_LIMIT // 2 - 200))[0] == 0 and ran.exists()   # just under it: runs


def test_a_change_too_long_for_one_prompt_is_not_approved_by_an_agent_that_read_part_of_it(admin, agent, tmp_path):
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    admin.workspace_settings("app", pre_push_review=True)
    coder = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    reviewer = agent("claude-code", "claude-code", ["review"], workspaces=["app"])
    t = admin.create_task("app", "Regenerate the fixtures", requires=["code"])
    coder.claim(task_id=t["id"])
    lines = (worker.PROMPT_LIMIT + 10_000) // 12
    coder.mr(t["id"], "diff --git a/data.txt b/data.txt\nnew file mode 100644\n--- /dev/null\n+++ b/data.txt\n"
                      f"@@ -0,0 +1,{lines} @@\n" + "+0123456789\n" * lines, "new fixtures", "0" * 40)
    ran = tmp_path / "ran.txt"
    approve = [sys.executable, "-c", "import sys; open(sys.argv[2], 'w').write('ran'); print('VERDICT: APPROVE')",
               "{prompt}", str(ran)]
    Worker(client=reviewer, command=approve, workspace="app", poll_wait=0, log=lambda *_: None).step(0)
    review = [x for x in admin.tasks() if x["kind"] == "review"][0]
    assert review["status"] == "blocked" and "too long for a reviewing agent" in review["result"]
    assert "A person reviews it, or it is split into smaller changes." in review["result"]
    assert not ran.exists() and not admin.task(t["id"])["mr_approved"]      # nobody approved what nobody read
