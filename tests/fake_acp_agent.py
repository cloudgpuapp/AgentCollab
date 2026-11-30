"""A stand-in coding agent that speaks ACP on stdin and stdout, for the adapter's tests. How it behaves is its
first argument: work (default), auth, crash, slow, refuse. What it saw goes to the file named by FAKE_ACP_LOG."""

import json
import os
import sys
import time

MODE = sys.argv[1] if len(sys.argv) > 1 else "work"
LOG = os.environ.get("FAKE_ACP_LOG", "")
seen: dict = {"asked": {}, "cancelled": False}


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def save() -> None:
    if LOG:
        with open(LOG, "w", encoding="utf-8") as f:
            json.dump(seen, f)


def ask(request_id: str, method: str, params: dict) -> dict:
    """A request to the client; the client's reply."""
    send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    while True:
        reply = json.loads(sys.stdin.readline())
        if reply.get("id") == request_id and "method" not in reply:
            return reply


def update(session: str, body: dict) -> None:
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": session, "update": body}})


def permit(session: str, call_id: str, kind: str, title: str, raw: dict) -> str:
    reply = ask(call_id, "session/request_permission", {
        "sessionId": session, "toolCall": {"toolCallId": call_id, "title": title, "kind": kind, "rawInput": raw},
        "options": [{"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "no", "name": "Reject", "kind": "reject_once"}]})
    outcome = reply["result"]["outcome"]
    seen["asked"][kind] = outcome.get("optionId", outcome["outcome"])
    return seen["asked"][kind]


def prompt(session: str, cwd: str) -> str:
    update(session, {"sessionUpdate": "plan", "entries": [
        {"content": "Read the task", "priority": "high", "status": "completed"},
        {"content": "Write feature.txt", "priority": "high", "status": "in_progress"},
        {"content": "Publish the branch", "priority": "medium", "status": "pending"}]})
    update(session, {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "Reading README.md", "kind": "read",
                     "status": "pending"})
    permit(session, "c1", "read", "Reading README.md", {"path": "README.md"})
    seen["files"] = ask("f1", "fs/read_text_file", {"sessionId": session, "path": "README.md"}).get("error", {})
    if MODE == "crash":
        sys.stderr.write("Traceback: model quota exhausted\n")
        sys.stderr.flush()
        sys.exit(3)
    if MODE == "slow":
        time.sleep(60)
    if permit(session, "c2", "edit", "Write feature.txt", {"path": "feature.txt"}) == "yes":
        with open(os.path.join(cwd, "feature.txt"), "w", encoding="utf-8") as f:
            f.write("feature\n")
        update(session, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "wrote "}})
        update(session, {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "feature.txt; "}})
    else:
        update(session, {"sessionUpdate": "agent_message_chunk",
                         "content": {"type": "text", "text": "was not allowed to write feature.txt; "}})
    pushed = permit(session, "c3", "execute", "git push origin t1", {"command": "git push origin t1"})
    update(session, {"sessionUpdate": "agent_message_chunk",
                     "content": {"type": "text", "text": "push " + ("done" if pushed == "yes" else "not allowed")}})
    return "refusal" if MODE == "refuse" else "end_turn"


print("Loaded cached credentials.")       # agents print things that are not protocol; a client has to cope
sys.stdout.flush()
cwd = ""
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        seen["client"] = msg["params"]
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"protocolVersion": 1, "agentCapabilities": {},
                                                           "authMethods": []}})
    elif method == "session/new":
        if MODE == "auth":
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": "Authentication required"}})
            continue
        cwd, seen["session"] = msg["params"]["cwd"], msg["params"]
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"sessionId": "sess-1"}})
    elif method == "session/prompt":
        seen["prompt"] = msg["params"]["prompt"]
        reason = prompt(msg["params"]["sessionId"], cwd)
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"stopReason": reason}})
    elif method == "session/cancel":
        seen["cancelled"] = True
    save()
save()
