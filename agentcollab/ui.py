"""HTMX web UI: server-rendered partials, live updates over SSE (htmx sse extension), no SPA.

Reads come straight from the store; every action goes through the JSON API (in-process), so the UI follows
exactly the same rules as agents and the CLI. Auth: the operator's token in an HttpOnly SameSite=Strict
cookie; state-changing requests must also carry htmx's HX-Request header.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from jinja2 import Environment, FileSystemLoader
from markupsafe import Markup, escape

from .signin import CALLBACK, NotListed, SignInError

COOKIE = "ac_token"
SIGNIN_COOKIE = "ac_signin"     # what a sign-in remembers while the browser is away at Google
# hub event type -> tabs whose content it changes
TAB_EVENTS = {
    "task": ("tasks", "changes", "progress", "twin"), "approval": ("approvals", "progress"),
    "artifact": ("docs", "changes", "approvals", "twin"), "diff": ("changes",), "agent": ("live",),
    "locks": ("locks",), "audit": ("audit",), "deploy": ("progress",), "workspace": ("progress", "twin"),
}
TABS = ["tasks", "approvals", "changes", "docs", "progress", "twin", "live", "locks", "audit"]
RUNTIMES = ["claude-code", "claude-desktop", "claude-code-ide", "codex-cli", "codex-app", "codex-ide", "qwen-code",
            "qoder", "qoder-cli", "gemini-cli", "cursor", "opencode", "claude-reasoning", "custom"]


def ago(t: float | None) -> str:
    if not t:
        return ""
    s = time.time() - t
    if s < 60:
        return "now"
    if s < 3600:
        return f"{int(s // 60)}m"
    if s < 86400:
        return f"{int(s // 3600)}h"
    return time.strftime("%Y-%m-%d", time.localtime(t))


def mentions(text: str) -> Markup:
    return Markup(re.sub(  # noqa: S704 # nosec B704 — text is escaped first
        r"@([A-Za-z0-9_.\-]+)", r'<span class="mention">@\1</span>', str(escape(text))))


def diff_html(text: str) -> Markup:
    """GitHub-style unified diff: per-file blocks, line numbers, +/- counts, collapsible."""
    if not (text or "").strip():
        return Markup(  # noqa: S704 # nosec B704 — constant
            '<p class="sub">No changes.</p>')
    files: list[dict] = []
    f = None
    old = new = 0
    for line in text.splitlines():
        if line.startswith("diff --git"):
            m = re.search(r" b/(.+)$", line)
            f = {"name": m.group(1) if m else line, "rows": [], "add": 0, "del": 0}
            files.append(f)
            continue
        if f is None:
            f = {"name": "(changes)", "rows": [], "add": 0, "del": 0}
            files.append(f)
        if re.match(r"^(index |--- |\+\+\+ |new file|deleted file|similarity|rename |old mode|new mode)", line):
            continue
        h = re.match(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        e = escape
        if h:
            old, new = int(h.group(1)), int(h.group(2))
            f["rows"].append(f'<tr class="hunk"><td class="n"></td><td class="n"></td><td>{e(line)}</td></tr>')
        elif line.startswith("+"):
            f["add"] += 1
            f["rows"].append(f'<tr class="add"><td class="n"></td><td class="n">{new}</td>'
                             f'<td class="c">{e(line[1:])}</td></tr>')
            new += 1
        elif line.startswith("-"):
            f["del"] += 1
            f["rows"].append(f'<tr class="del"><td class="n">{old}</td><td class="n"></td>'
                             f'<td class="c">{e(line[1:])}</td></tr>')
            old += 1
        elif line.startswith(" "):
            f["rows"].append(f'<tr class="ctx"><td class="n">{old}</td><td class="n">{new}</td>'
                             f'<td class="c">{e(line[1:])}</td></tr>')
            old += 1
            new += 1
    total_a, total_d = sum(x["add"] for x in files), sum(x["del"] for x in files)
    out = [f'<p class="sub">{len(files)} file(s) · <span class="add-n">+{total_a}</span> '
           f'<span class="del-n">−{total_d}</span></p>']
    for x in files:
        out.append(f'<details class="diff" open><summary class="fh"><b>{escape(x["name"])}</b><span class="st">'
                   f'<span class="add-n">+{x["add"]}</span> <span class="del-n">−{x["del"]}</span></span></summary>'
                   f'<table>{"".join(x["rows"])}</table></details>')
    return Markup("".join(out))  # noqa: S704 # nosec B704 — every value above is escaped


def mount_ui(app: FastAPI, store, events) -> None:  # noqa: C901 - one router, many small handlers
    env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
    env.filters.update(ago=ago, mentions=mentions, urlencode=lambda v: quote(str(v or ""), safe=""))

    def render(name: str, **ctx) -> str:
        return env.get_template(name).render(**ctx)

    def user(request: Request) -> dict | None:
        token = request.cookies.get(COOKIE)
        return store.agent_by_token(token) if token else None

    def secure(request: Request) -> bool:
        return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"

    def public_url(request: Request) -> str:
        """The address people reach this hub at: set by the operator (or by Render), else as this request came."""
        fixed = os.environ.get("AGENTCOLLAB_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL")
        if fixed:
            return fixed.rstrip("/")
        return f"{'https' if secure(request) else 'http'}://{request.headers.get('host') or request.url.netloc}"

    def login_page(request: Request, error: str | None = None, status: int = 200) -> HTMLResponse:
        return HTMLResponse(render("login.html", error=error, google=request.app.state.google.enabled),
                            status_code=status)

    def need(request: Request, mutate: bool = False) -> dict:
        me = user(request)
        if not me:
            raise HTTPException(401, "sign in")
        if mutate and request.headers.get("HX-Request") != "true":  # CSRF: only htmx (same-origin JS) may write
            raise HTTPException(403, "missing HX-Request header")
        return me

    async def api(request: Request, method: str, path: str, **kw) -> tuple[int, object]:
        transport = httpx.ASGITransport(app=request.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://ui") as c:
            r = await c.request(method, path, headers={"X-Agent-Token": request.cookies.get(COOKIE, "")}, **kw)
        try:
            body = r.json()
        except ValueError:
            body = r.text
        return r.status_code, body

    def err(status: int, body: object) -> str | None:
        if status < 400:
            return None
        return body.get("detail", str(body)) if isinstance(body, dict) else str(body)

    def kinds() -> dict:
        return {a["name"]: a["kind"] for a in store.list_agents()}

    def room_ws(room: str) -> str | None:
        r = store.get_room(room)
        return r["workspace"] if r else None

    async def panel_ctx(request: Request, me: dict, tab: str, room: str, error: str | None = None) -> dict:
        ws = room_ws(room)
        ctx: dict = {"me": me, "tab": tab, "tabs": TABS, "room": room, "error": error, "agents": store.list_agents(),
                     "pending": len(store.list_approvals("pending")), "ws": ws}
        if tab == "tasks":
            ctx["tasks"] = list(reversed(store.list_tasks(room=room)))
        elif tab == "approvals":
            aps = store.list_approvals()
            for a in aps:
                a["artifact"] = store.version_for_approval(a["id"]) if a["kind"] == "artifact" else None
            ctx["approvals"] = aps
        elif tab == "changes":
            _, ctx["changes"] = await api(request, "GET", "/api/changes", params={"workspace": ws} if ws else {})
        elif tab == "docs":
            ctx["docs"] = store.list_artifacts(ws)
        elif tab == "progress":
            from .sdlc import STAGE_KEYS
            ctx["p"] = store.progress(ws)
            ctx["sandbox"] = store.sandbox_summary(ws)
            ctx["stage_keys"] = STAGE_KEYS
            ctx["stage"] = (await api(request, "GET", f"/api/workspaces/{ws}/stage"))[1] if ws else None
            ctx["deploys"] = store.list_deployments(ws)[:8]
        elif tab == "twin":
            ctx["twin"] = (await api(request, "GET", f"/api/workspaces/{ws}/twin"))[1] if ws else None
        elif tab == "live":
            ctx["sessions"] = store.list_sessions()
        elif tab == "locks":
            ctx["locks"] = store.list_locks()
        elif tab == "audit":
            ctx["audit"] = store.list_audit(limit=100)
        return ctx

    async def panel(request: Request, me: dict, tab: str, room: str, error: str | None = None) -> HTMLResponse:
        if tab not in TABS:
            raise HTTPException(404, "no such tab")
        return HTMLResponse(render("panel.html", **await panel_ctx(request, me, tab, room, error)))

    # ---------- pages ----------
    @app.get("/", include_in_schema=False)
    async def index(request: Request, room: str = "general", tab: str = "tasks"):
        me = user(request)
        if not me:
            return login_page(request)
        room_obj = store.get_room(room) or store.require_room("general")
        room = room_obj["name"]
        ctx = await panel_ctx(request, me, tab if tab in TABS else "tasks", room)
        ctx.update(rooms=store.list_rooms(), room_obj=room_obj, messages=store.list_messages(room, limit=200),
                   kinds=kinds())
        return HTMLResponse(render("app.html", **ctx))

    @app.post("/ui/login", include_in_schema=False)
    async def login(request: Request, token: str = Form(...)):
        failures, address = request.app.state.failures, request.client.host if request.client else ""
        wait = failures.blocked(address)      # the same count as the API: wrong tokens per address
        if wait:
            request.app.state.counts[("refused", "auth")] += 1
            return login_page(request, f"Too many wrong tokens from this address. Try again in "
                                       f"{int(wait) + 1} seconds.", 429)
        if not store.agent_by_token(token.strip()):
            failures.failed(address)
            return login_page(request, "Invalid token", 401)
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, token.strip(), httponly=True, samesite="strict", secure=secure(request),
                        max_age=7 * 86400)
        return resp

    @app.post("/ui/logout", include_in_schema=False)
    async def logout(request: Request):
        if request.cookies.get(COOKIE):
            store.end_login(request.cookies[COOKIE])      # a Google sign-in ends here; a person's own token stays
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    # ---------- sign in with Google ----------
    @app.get("/ui/login/google", include_in_schema=False)
    async def google_start(request: Request):
        google = request.app.state.google
        if not google.enabled:
            raise HTTPException(404, "Google sign-in is not set up on this hub")
        url, kept = google.begin(public_url(request) + CALLBACK)
        resp = RedirectResponse(url, status_code=303)
        # Lax, not Strict: the browser has to send it when Google brings the person back
        resp.set_cookie(SIGNIN_COOKIE, base64.urlsafe_b64encode(json.dumps(kept).encode()).decode(), httponly=True,
                        samesite="lax", secure=secure(request), max_age=600, path="/ui/login/google")
        return resp

    @app.get(CALLBACK, include_in_schema=False)
    async def google_back(request: Request, code: str = "", state: str = "", error: str = ""):
        google = request.app.state.google
        if not google.enabled:
            raise HTTPException(404, "Google sign-in is not set up on this hub")
        try:
            kept = json.loads(base64.urlsafe_b64decode(request.cookies.get(SIGNIN_COOKIE, "") or "e30="))
        except ValueError:
            kept = {}
        try:
            if error or not code:
                raise SignInError("Google sign-in was cancelled." if error == "access_denied"
                                  else "Google sign-in did not finish. Start again.")
            who = await asyncio.to_thread(google.finish, code, state, kept)
            known = store.identity("google", who["subject"])
            person = store.get_agent(known["agent"]) if known else None
            if not person or person["kind"] != "human":
                person = store.person_for(who["wanted"], who["email"])
            store.link_identity("google", who["subject"], who["email"], person["name"])
            token = store.start_login(person["name"], "google", who["email"])
        except SignInError as e:
            if isinstance(e, NotListed):
                store.audit("hub", "signin.refused", e.email, {"via": "google"})
            resp = login_page(request, str(e), 403)
            resp.delete_cookie(SIGNIN_COOKIE, path="/ui/login/google")
            return resp
        store.audit(person["name"], "signin", who["email"], {"via": "google"})
        # A page, not a redirect: the session cookie is SameSite=Strict, and a browser does not send that along a
        # chain of redirects that began at Google. From this page the next request starts here.
        resp = HTMLResponse(render("signed_in.html", person=person["name"]))
        resp.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=secure(request), max_age=7 * 86400)
        resp.delete_cookie(SIGNIN_COOKIE, path="/ui/login/google")
        return resp

    @app.get("/ui/sidebar", include_in_schema=False)
    async def sidebar(request: Request, room: str = "general"):
        me = need(request)
        return HTMLResponse(render("sidebar.html", me=me, room=room, rooms=store.list_rooms(),
                                   agents=store.list_agents(), pending=len(store.list_approvals("pending"))))

    @app.get("/ui/panel/{tab}", include_in_schema=False)
    async def get_panel(request: Request, tab: str, room: str = "general"):
        return await panel(request, need(request), tab, room)

    # ---------- actions (all through the API) ----------
    @app.post("/ui/room/{room}/say", include_in_schema=False)
    async def say(request: Request, room: str, text: str = Form(...)):
        need(request, mutate=True)
        status, body = await api(request, "POST", f"/api/rooms/{room}/messages", json={"text": text})
        if status < 400:
            return Response(status_code=204)
        return HTMLResponse(str(escape(err(status, body))), status_code=status)

    @app.post("/ui/tasks", include_in_schema=False)
    async def new_task(request: Request, room: str, title: str = Form(...), detail: str = Form(""),
                       assignee: str = Form("any"), requires: str = Form(""), deps: str = Form(""),
                       paths: str = Form("")):
        me = need(request, mutate=True)
        def split(s: str) -> list[str]:
            return [x for x in re.split(r"[ ,]+", s) if x]
        status, body = await api(request, "POST", f"/api/rooms/{room}/tasks", json={
            "title": title, "detail": detail, "assignee": assignee, "requires": split(requires),
            "depends_on": [int(d) for d in split(deps) if d.isdigit()], "paths": split(paths)})
        return await panel(request, me, "tasks", room, err(status, body))

    @app.post("/ui/task/{tid}/{action}", include_in_schema=False)
    async def task_action(request: Request, tid: int, action: str, room: str = "general"):
        me = need(request, mutate=True)
        reason = request.headers.get("HX-Prompt") or f"{action} by {me['name']}"
        if action == "reopen":
            status, body = await api(request, "POST", f"/api/tasks/{tid}/complete",
                                     json={"result": f"reopened by {me['name']}", "status": "open"})
        elif action in ("pause", "resume"):
            status, body = await api(request, "POST", f"/api/tasks/{tid}/{action}", json={"reason": reason})
        else:
            raise HTTPException(404, "unknown action")
        return await panel(request, me, "tasks", room, err(status, body))

    @app.post("/ui/approval/{aid}/decide", include_in_schema=False)
    async def decide(request: Request, aid: int, approve: int, room: str = "general"):
        me = need(request, mutate=True)
        form = await request.form()
        payload: dict = {"approve": bool(approve), "reason": request.headers.get("HX-Prompt") or ""}
        if form.get("plan"):
            try:
                payload["plan"] = json.loads(str(form["plan"]))
            except json.JSONDecodeError as e:
                return HTMLResponse(f'<p style="color:var(--bad)">Plan is not valid JSON: {escape(str(e))}</p>')
            payload["reason"] = "approved with edits"
        status, body = await api(request, "POST", f"/api/approvals/{aid}/decide", json=payload)
        if form.get("plan"):  # came from the modal
            msg = err(status, body) or "Plan approved; tasks created."
            return HTMLResponse(f"<p>{escape(msg)}</p>")
        return await panel(request, me, "approvals", room, err(status, body))

    @app.post("/ui/unlock", include_in_schema=False)
    async def unlock(request: Request, resource: str, room: str = "general"):
        me = need(request, mutate=True)
        status, body = await api(request, "DELETE", "/api/locks", params={"resource": resource})
        return await panel(request, me, "locks", room, err(status, body))

    @app.post("/ui/workspace/{name}/twin", include_in_schema=False)
    async def twin_settings(request: Request, name: str, room: str = "general", jira_project: str = Form(""),
                            import_label: str = Form(""), space: str = Form(""), parent: str = Form("")):
        me = need(request, mutate=True)
        old, twin = store.require_workspace(name)["twin"] or {}, {}
        if jira_project.strip():
            twin["jira"] = {**(old.get("jira") or {}), "project": jira_project, "import_label": import_label.strip()}
        if space.strip():
            twin["confluence"] = {**(old.get("confluence") or {}), "space": space, "parent": parent}
        status, body = await api(request, "PUT", f"/api/workspaces/{name}", json={"twin": twin})
        return await panel(request, me, "twin", room, err(status, body))

    @app.post("/ui/workspace/{name}/twin/sync", include_in_schema=False)
    async def twin_sync(request: Request, name: str, room: str = "general"):
        me = need(request, mutate=True)
        status, body = await api(request, "POST", f"/api/workspaces/{name}/twin/sync")
        return await panel(request, me, "twin", room, err(status, body))

    @app.post("/ui/workspace/{name}/advance", include_in_schema=False)
    async def advance(request: Request, name: str, room: str = "general"):
        me = need(request, mutate=True)
        status, body = await api(request, "POST", f"/api/workspaces/{name}/advance")
        return await panel(request, me, "approvals" if status < 400 else "progress", room, err(status, body))

    @app.post("/ui/rooms", include_in_schema=False)
    async def new_room(request: Request, name: str = Form(...), topic: str = Form("")):
        need(request, mutate=True)
        status, body = await api(request, "POST", "/api/rooms", json={"name": name, "topic": topic})
        if status >= 400:
            return HTMLResponse(f'<p style="color:var(--bad)">{escape(err(status, body))}</p>')
        return HTMLResponse("", headers={"HX-Redirect": f"/?room={quote(name)}"})

    @app.post("/ui/agents", include_in_schema=False)
    async def new_agent(request: Request, name: str = Form(...), runtime: str = Form("custom"),
                        roles: str = Form(""), caps: str = Form(""), wss: str = Form("")):
        need(request, mutate=True)
        def split(s: str) -> list[str]:
            return [x.strip() for x in s.split(",") if x.strip()]
        status, body = await api(request, "POST", "/api/agents", json={
            "name": name, "runtime": runtime, "roles": split(roles), "capabilities": split(caps),
            "workspaces": split(wss)})
        if status >= 400:
            return HTMLResponse(f'<p style="color:var(--bad)">{escape(err(status, body))}</p>')
        return HTMLResponse(render("modal_agent_token.html", agent=body["agent"], token=body["token"]))

    @app.post("/ui/docs", include_in_schema=False)
    async def upload_doc(request: Request, file: UploadFile, room: str = "general", name: str = Form(...),
                         kind: str = Form("doc"), summary: str = Form("")):
        need(request, mutate=True)
        data = await file.read()
        status, body = await api(request, "POST", "/api/artifacts", json={
            "name": name, "kind": kind, "workspace": room_ws(room), "filename": file.filename,
            "content_b64": base64.b64encode(data).decode(), "summary": summary})
        return HTMLResponse(f'<p style="color:var(--bad)">{escape(err(status, body))}</p>' if status >= 400
                            else f"<p>Added “{escape(name)}”.</p>")

    # ---------- modals ----------
    @app.get("/ui/modal/{name}", include_in_schema=False)
    async def modal(request: Request, name: str, room: str = "general"):
        need(request)
        if name == "new-room":
            return HTMLResponse(render("modal_new_room.html"))
        if name == "new-agent":
            return HTMLResponse(render("modal_new_agent.html", runtimes=RUNTIMES))
        if name == "upload-doc":
            return HTMLResponse(render("modal_upload.html", room=room, ws=room_ws(room)))
        raise HTTPException(404, "no such modal")

    @app.get("/ui/modal/plan/{aid}", include_in_schema=False)
    async def plan_modal(request: Request, aid: int, room: str = "general"):
        need(request)
        a = store.get_approval(aid)
        if not a or a["kind"] != "plan":
            raise HTTPException(404, "no plan approval")
        t = store.require_task(a["task_id"])
        return HTMLResponse(render("modal_plan.html", a=a, room=room, summary=(t["plan"] or {}).get("summary", ""),
                                   plan=json.dumps((t["plan"] or {}).get("tasks", []), indent=2)))

    @app.get("/ui/diff/task/{tid}", include_in_schema=False)
    async def task_diff(request: Request, tid: int, source: str = "auto"):
        need(request)
        status, d = await api(request, "GET", f"/api/tasks/{tid}/diff", params={"source": source})
        if status >= 400:
            return HTMLResponse(render("modal_text.html", title=f"Task #{tid} changes", text=err(status, d)))
        meta = f"{d['source']} · ⎇ {d.get('branch') or '-'} → {d.get('base') or '-'}" + (
            f" · PR #{d['pr']}" if d.get("pr") else "") + (f" · {d['note']}" if d.get("note") else "")
        evidence = [  # the author's sandbox run, then the reviewer's own
            {"title": f"{who} sandbox run {run['status']} ({ago(run['created_at'])}, by {run['agent']}): "
                      f"{run['command'] or 'start only'} · {', '.join(run['services']) or 'no services'}",
             "output": run["output"][-3000:], "passed": run["status"] == "passed"}
            for who, run in (("Sandbox:", d.get("sandbox")), ("Reviewer's own", d.get("sandbox_review"))) if run]
        return HTMLResponse(render("modal_text.html", title=f"Task #{tid} changes", meta=meta,
                                   html=diff_html(d["diff"]), evidence=evidence))

    @app.get("/ui/diff/artifact/{aid}", include_in_schema=False)
    async def doc_diff(request: Request, aid: int, version: int | None = None, against: int | None = None):
        need(request)
        params = {k: v for k, v in {"version": version, "against": against}.items() if v}
        status, d = await api(request, "GET", f"/api/artifacts/{aid}/diff", params=params)
        if status >= 400:
            return HTMLResponse(render("modal_text.html", title="Document change", text=err(status, d)))
        return HTMLResponse(render("modal_text.html", title=f"Document v{d['from']} → v{d['to']}",
                                   html=diff_html(d["diff"])))

    @app.get("/ui/doc/{aid}", include_in_schema=False)
    async def read_doc(request: Request, aid: int):
        need(request)
        v = store.get_version(aid)
        return HTMLResponse(render("modal_text.html", title=f"{v['filename']} v{v['version']}", text=v["text"]))

    @app.get("/ui/doc/{aid}/history", include_in_schema=False)
    async def doc_history(request: Request, aid: int):
        need(request)
        return HTMLResponse(render("modal_history.html", a=store.require_artifact(aid)))

    # ---------- live updates (htmx sse extension) ----------
    def sse_events(type_: str, data) -> list[tuple[str, str]]:
        """Map a hub event to htmx SSE events. Each tab only refreshes for the events it shows, so an open
        panel isn't re-rendered (and clicks aren't lost) every time something unrelated happens."""
        if type_ == "message":
            return [(f"msg-{data['room']}", render("msg.html", m=data, kinds=kinds()))]
        out = [(f"refresh-{tab}", "") for tab in TAB_EVENTS.get(type_, ())]
        if type_ in ("agent", "room", "workspace", "approval"):
            out.append(("refresh-sidebar", ""))
        return out

    @app.get("/ui/events", include_in_schema=False)
    async def sse(request: Request):
        need(request)
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        events.queues.add(q)

        async def stream():
            try:
                yield ": connected\n\n"
                while not await request.is_disconnected():
                    try:
                        type_, data = await asyncio.wait_for(q.get(), 15)
                    except asyncio.TimeoutError:  # not the builtin TimeoutError on Python 3.10
                        yield ": ping\n\n"
                        continue
                    for name, html in sse_events(type_, data):
                        body = "\n".join(f"data: {line}" for line in (html or " ").splitlines())
                        yield f"event: {name}\n{body}\n\n"
            finally:
                events.queues.discard(q)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
