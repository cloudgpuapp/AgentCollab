"""HTMX web UI: server-rendered partials, live updates over SSE (htmx sse extension), no SPA.

Three places: Home (every room as a card, and everything that waits for a person), a room's Work tab (what
needs a response, the board, who is doing what, the plan) and its Chat tab; the detailed tabs follow them.
Who somebody is shows as a face: an emoji on the tint of their role (FACES), the same wherever they appear.

Reads come straight from the store; every action goes through the JSON API (in-process), so the UI follows
exactly the same rules as agents and the CLI. Auth: the operator's token in an HttpOnly SameSite=Strict
cookie; state-changing requests must also carry htmx's HX-Request header.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from jinja2 import Environment, FileSystemLoader, pass_context
from markupsafe import Markup, escape

from .people import ACCESS, TRUSTED, decides, is_admin, may_run, who_decides
from .signin import CALLBACK, NotListed, SignInError

COOKIE = "ac_token"
SIGNIN_COOKIE = "ac_signin"     # what a sign-in remembers while the browser is away at Google
# hub event type -> tabs whose content it changes
TAB_EVENTS = {
    "task": ("work", "tasks", "changes", "progress", "twin"), "approval": ("work", "approvals", "progress"),
    "artifact": ("docs", "changes", "approvals", "twin"), "diff": ("changes",), "agent": ("live", "work"),
    "locks": ("locks",), "audit": ("audit",), "deploy": ("progress",), "workspace": ("work", "progress", "twin"),
}
HOME_EVENTS = ("task", "approval", "room", "workspace", "message")     # what changes a card on the front page
TABS = ["work", "chat", "changes", "docs", "progress", "tasks", "approvals", "twin", "live", "locks", "audit"]
# The board: its columns, which column a task's status puts it in, and how many tasks a column shows.
BOARD = (("todo", "To do"), ("doing", "In progress"), ("review", "In review"), ("blocked", "Blocked"),
         ("done", "Done"))
LANE = {"open": "todo", "claimed": "doing", "mr_review": "review", "review": "review",
        "changes_requested": "review", "approved": "review", "blocked": "blocked", "failed": "blocked",
        "done": "done", "merged": "done"}
SHOWN = {"done": 6}
KIND_WORDS = {"question": "❓ Question", "merge": "🔀 Merge", "plan": "🗺️ Plan", "stage": "🚦 Stage gate",
              "policy": "⚠️ Policy", "artifact": "📄 Document", "generic": "🛂 Approval",
              "permission": "🔐 Permission", "team": "👥 Team"}
RUNTIMES = ["claude-code", "claude-desktop", "claude-code-ide", "codex-cli", "codex-app", "codex-ide", "qwen-code",
            "qoder", "qoder-cli", "gemini-cli", "copilot-cli", "cursor", "opencode", "claude-reasoning", "custom"]


# A face for everybody: an emoji for the role, on the tint of the kind of work it is. Colour says who, so the
# same agent looks the same in the list, on its task and in the chat.
FACES = {"architect": ("🏛️", "violet"), "ml": ("🧠", "violet"), "writer": ("✍️", "violet"),
         "backend": ("⚙️", "green"), "dba": ("🗄️", "green"), "data": ("📊", "green"),
         "frontend": ("🎨", "blue"), "mobile": ("📱", "blue"), "ux": ("✏️", "blue"), "cloud": ("☁️", "blue"),
         "network": ("🌐", "blue"), "qa": ("🧪", "peach"), "perf": ("⏱️", "peach"), "devops": ("🚀", "peach"),
         "reviewer": ("🔎", "pink"), "secops": ("🛡️", "pink"), "iam": ("🪪", "pink")}
# an agent that names no role, by what it says it can do
ABLE = {"review": FACES["reviewer"], "plan": FACES["architect"], "orchestrate": FACES["architect"],
        "code": FACES["backend"], "test": FACES["qa"]}
PERSON, NOBODY = ("🙂", "sun"), ("🤖", "plain")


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


def since(t: float | None) -> str:
    """How long ago, in words: for a line that says when somebody asked or last spoke."""
    if not t:
        return ""
    s = time.time() - t
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)} min ago"
    if s < 86400:
        return f"{int(s // 3600)} h ago"
    if s < 14 * 86400:
        days = int(s // 86400)
        return f"{days} day{'s' if days > 1 else ''} ago"
    return time.strftime("%Y-%m-%d", time.localtime(t))


def face_of(who: dict | str | None) -> tuple[str, str]:
    """The emoji and the tint for an agent, a person, or a bare "role:backend"."""
    if isinstance(who, str):
        return FACES.get(who.removeprefix("role:").split()[0] if who.strip() else "", NOBODY)
    if not who:
        return NOBODY
    if who.get("kind") == "human":
        return PERSON
    can = list(who.get("capabilities") or [])
    roles = list(who.get("roles") or []) + [c.removeprefix("role:") for c in can if c.startswith("role:")]
    return next((FACES[r] for r in roles if r in FACES), next((ABLE[c] for c in can if c in ABLE), NOBODY))


def lanes(tasks: list[dict]) -> dict[str, list[dict]]:
    """Tasks by board column. A review is a step of the task it reviews, and that one is already 'In review'."""
    out: dict[str, list[dict]] = {key: [] for key, _ in BOARD}
    for t in tasks:
        if t["kind"] != "review":
            out[LANE.get(t["status"], "todo")].append(t)
    out["done"].sort(key=lambda t: t["updated_at"], reverse=True)       # the latest finished first
    return out


def steps(task: dict, n: int = 3) -> list[str]:
    """The last lines of a task's progress log, without their timestamps."""
    lines = [re.sub(r"^\[[^\]]*\]\s*", "", x).strip() for x in (task.get("progress") or "").splitlines()]
    mine = f"{task.get('claimed_by')}: "            # the card already says whose task it is
    return [x.removeprefix(mine) for x in lines if x][-n:]


def mentions(text: str) -> Markup:
    """A chat line as HTML: @names marked, and the **bold** the hub's own notices use."""
    html = re.sub(r"@([A-Za-z0-9_.\-]+)", r'<span class="mention">@\1</span>', str(escape(text)))
    return Markup(re.sub(  # noqa: S704 # nosec B704 — text is escaped first
        r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", html))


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
    env.filters.update(ago=ago, since=since, mentions=mentions, urlencode=lambda v: quote(str(v or ""), safe=""))
    # A page asks for its stylesheet and scripts by what is in them, so a browser that kept the files of an
    # older version does not dress a new page in the old stylesheet.
    static = Path(__file__).parent / "static"
    env.globals["asset"] = {f.name: f"/static/{f.name}?v={hashlib.sha256(f.read_bytes()).hexdigest()[:12]}"
                            for f in static.iterdir() if f.suffix in (".css", ".js")}

    @pass_context
    def face(ctx, who: dict | str | None, size: str = "") -> Markup:
        """An avatar: for an agent or a person, a member of a team, a name (found among everybody the page
        knows, or looked up when the page did not say), or a bare "role:qa" a task still waits for."""
        if isinstance(who, str) and not who.startswith("role:"):
            known = ctx.get("faces")
            emoji, tint = (known.get(who) if known is not None else face_of(store.get_agent(who))) or NOBODY
        else:
            emoji, tint = face_of(who)
        return Markup(  # noqa: S704 # nosec B704 — nothing of the caller's goes in: the table's emoji, a class
            f'<span class="av t-{tint}{" sm" if size == "sm" else ""}" aria-hidden="true">{emoji}</span>')
    env.filters["face"] = face

    def faces(everyone: list[dict]) -> dict[str, tuple[str, str]]:
        return {a["name"]: face_of(a) for a in everyone}

    def rail(ws: str | None) -> list[tuple[str, str]]:
        """A project's stages as the header shows them: the ones behind it, the one it is at, the ones ahead."""
        from .sdlc import STAGE_KEYS
        at = ((store.get_workspace(ws) or {}).get("stage") or "") if ws else ""
        if at not in STAGE_KEYS:
            return []
        i = STAGE_KEYS.index(at)
        return [(k, "past" if n < i else "on" if n == i else "") for n, k in enumerate(STAGE_KEYS)]

    def render(name: str, **ctx) -> str:
        return env.get_template(name).render(**ctx)

    def user(request: Request) -> dict | None:
        """Who is signed in, with what the pages ask about them: do they decide for a project, are they an
        admin, which agents are theirs (people.py says what follows from each)."""
        token = request.cookies.get(COOKIE)
        me = store.agent_by_token(token) if token else None
        if me and me["kind"] != "human":    # the pages are for people; an agent uses the API, fenced to its projects
            me = None
        if me:
            me["decides"], me["admin"] = decides(me), is_admin(me)
            me["mine"] = {a["name"] for a in store.list_agents()
                          if me["kind"] == "human" and a["owner"] == me["name"]}
        return me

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

    def my_laptops(me: dict) -> list[dict]:
        """This person's laptops that are reporting now: where they can start a worker."""
        return [m for m in store.list_machines() if m["online"] and m["owner"] == me["name"]]

    def side_ctx(me: dict, side_error: str | None = None) -> dict:
        """What the list of agents shows beside each: whose it is, where it is asked to run and how that is
        going, and whether this person may start or stop it. A worker is started on a laptop by its owner."""
        view = store.fleet_view()
        fleet_of = {f["agent"]: f for f in view["agents"]}
        owner_of = {m["name"]: m["owner"] for m in view["machines"]}
        mine = [m for m in view["machines"] if m["online"] and m["owner"] == me["name"]]
        everyone = store.list_agents()
        agents = [a for a in everyone if not a["disabled"]]                 # a removed person is not listed
        for a in agents:
            f = fleet_of.get(a["name"])
            a["can_start"] = bool(mine) and may_run(me, a)
            a["can_stop"] = bool(f) and (may_run(me, a) or me["decides"] or owner_of.get(f["machine"]) == me["name"])
        return {"fleet_of": fleet_of, "side_error": side_error, "machines_online": mine, "agents": agents,
                "people": {p["name"]: p for p in store.people()}, "faces": faces(everyone)}

    def side(me: dict, room: str, side_error: str | None = None) -> HTMLResponse:
        return HTMLResponse(render("sidebar.html", me=me, room=room, rooms=store.list_rooms(),
                                   pending=len(waiting(me)), **side_ctx(me, side_error)))

    def waiting(me: dict, room: str | None = None, everything: bool = False) -> list[dict]:
        """What waits for this person, the longest wait first: the approvals, questions and permission requests
        they may answer, here or everywhere. `everything`: also what waits for somebody else."""
        can = app.state.can_decide
        out = [a for a in reversed(store.list_approvals("pending")) if not room or a["room"] == room]
        for a in out:
            a["artifact"] = store.version_for_approval(a["id"]) if a["kind"] == "artifact" else None
            a["word"] = KIND_WORDS.get(a["kind"], KIND_WORDS["generic"])
            a["can_decide"] = can(me, a)
            a["who_decides"] = who_decides(a)
        return out if everything else [a for a in out if a["can_decide"]]

    def home_ctx(me: dict, error: str | None = None) -> dict:
        """The front page: one card per room, and one list of everything that waits for a person."""
        needs = waiting(me)
        by_room: dict[str, list[dict]] = {}
        for t in store.list_tasks():
            by_room.setdefault(t["room"], []).append(t)
        stages = {w["name"]: w["stage"] for w in store.list_workspaces()}
        rooms, cards = store.list_rooms(), []
        for r in rooms:
            tasks = by_room.get(r["name"], [])
            lane = lanes(tasks)
            last = store.list_messages(r["name"], limit=1)
            cards.append({
                "name": r["name"], "topic": r["topic"], "workspace": r["workspace"],
                "stage": stages.get(r["workspace"]) or "", "waiting": sum(1 for a in needs if a["room"] == r["name"]),
                "total": sum(len(v) for v in lane.values()), **{k: len(v) for k, v in lane.items()},
                "agents": sorted({t["claimed_by"] for t in tasks if t["status"] == "claimed" and t["claimed_by"]}),
                "last": last[-1] if last else None})
        # a room where somebody waits for you comes first, then the one that moved last
        cards.sort(key=lambda c: (-c["waiting"], -(c["last"]["created_at"] if c["last"] else 0), c["name"]))
        return {"me": me, "home": True, "room": "", "error": error, "rooms": rooms, "cards": cards,
                "waiting": needs, "pending": len(needs), **side_ctx(me)}

    async def work_ctx(request: Request, me: dict, room: str, ws: str | None) -> dict:
        tasks = store.list_tasks(room=room)
        by_id = {t["id"]: t for t in tasks}
        for t in tasks:     # an open task that waits for another one says so on its strip
            t["after"] = [d for d in t["depends_on"] if t["status"] == "open"
                          and (by_id.get(d) or store.get_task(d) or {}).get("status") not in ("done", "merged")]
        columns, lane = [], lanes(tasks)
        for key, title in BOARD:
            found = lane[key]
            if found or key != "blocked":       # nothing blocked: no column for it
                n = SHOWN.get(key, 12)
                columns.append({"key": key, "title": title, "total": len(found), "tasks": found[:n],
                                "more": max(0, len(found) - n)})
        working = sorted((t for t in tasks if t["status"] == "claimed"), key=lambda t: -t["updated_at"])
        for t in working:
            t["steps"] = steps(t)
        plans = [t for t in tasks if t["kind"] == "plan"]
        return {"waiting": waiting(me, room), "columns": columns, "working": working, "any_tasks": bool(tasks),
                "plan": plans[-1] if plans else None,
                "stage": (await api(request, "GET", f"/api/workspaces/{ws}/stage"))[1] if ws else None,
                "team": (await api(request, "GET", f"/api/workspaces/{ws}/team"))[1] if ws else None}

    async def panel_ctx(request: Request, me: dict, tab: str, room: str, error: str | None = None) -> dict:
        ws = room_ws(room)
        pending = waiting(me)       # what this person may answer: the numbers beside Work and Approvals
        everyone = store.list_agents()
        ctx: dict = {"me": me, "tab": tab, "tabs": TABS, "room": room, "error": error, "agents": everyone,
                     "pending": len(pending), "here": sum(1 for a in pending if a["room"] == room), "ws": ws,
                     "faces": faces(everyone), "rail": rail(ws)}
        if tab == "work":
            ctx.update(await work_ctx(request, me, room, ws))
        elif tab == "chat":
            ctx.update(room_obj=store.require_room(room), messages=store.list_messages(room, limit=200),
                       kinds=kinds())
        elif tab == "tasks":
            ctx["tasks"] = list(reversed(store.list_tasks(room=room)))
        elif tab == "approvals":
            ctx["rules"] = store.list_rules()
            aps = store.list_approvals()
            for a in aps:
                a["artifact"] = store.version_for_approval(a["id"]) if a["kind"] == "artifact" else None
                a["can_decide"] = app.state.can_decide(me, a)
                a["who_decides"] = who_decides(a)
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
            ctx["machines"] = store.list_machines()
        elif tab == "locks":
            ctx["locks"] = store.list_locks()
        elif tab == "audit":
            ctx["audit"] = app.state.audit_for(me, store.list_audit(limit=100))
        return ctx

    async def panel(request: Request, me: dict, tab: str, room: str, error: str | None = None) -> HTMLResponse:
        if tab not in TABS:
            raise HTTPException(404, "no such tab")
        return HTMLResponse(render("panel.html", **await panel_ctx(request, me, tab, room, error)))

    async def back_to(request: Request, me: dict, back: str, room: str, error: str | None,
                      otherwise: str) -> HTMLResponse:
        """What to draw again after an action: the front page, or the tab the person was on."""
        if back == "home":
            return HTMLResponse(render("home.html", **home_ctx(me, error)))
        return await panel(request, me, back if back in TABS else otherwise, room, error)

    # ---------- pages ----------
    @app.get("/", include_in_schema=False)
    async def index(request: Request, room: str = "", tab: str = ""):
        me = user(request)
        if not me:
            return login_page(request)
        room_obj = store.get_room(room) if room else None
        if not room_obj:                    # no room asked for, or one that is not there: the front page
            return HTMLResponse(render("app.html", **home_ctx(me)))
        if tab not in TABS:                 # a room opens on its work when there is any, else on its chat
            busy = store.list_tasks(room=room) or any(a["room"] == room for a in store.list_approvals("pending"))
            tab = "work" if busy else "chat"
        ctx = await panel_ctx(request, me, tab, room)
        ctx.update(rooms=store.list_rooms(), room_obj=room_obj, **side_ctx(me))
        return HTMLResponse(render("app.html", **ctx))

    @app.get("/ui/home", include_in_schema=False)
    async def home(request: Request):
        return HTMLResponse(render("home.html", **home_ctx(need(request))))

    @app.post("/ui/login", include_in_schema=False)
    async def login(request: Request, token: str = Form(...)):
        failures, address = request.app.state.failures, request.client.host if request.client else ""
        wait = failures.blocked(address)      # the same count as the API: wrong tokens per address
        if wait:
            request.app.state.counts[("refused", "auth")] += 1
            return login_page(request, f"Too many wrong tokens from this address. Try again in "
                                       f"{int(wait) + 1} seconds.", 429)
        who = store.agent_by_token(token.strip())
        if not who:
            failures.failed(address)
            return login_page(request, "Invalid token", 401)
        if who["kind"] != "human":
            return login_page(request, "This is an agent's token. Sign in with your own token: an admin gives you "
                                       "one (agentcollab people --invite), or create one under 🔑 Tokens.", 403)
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
            who = await asyncio.to_thread(google.finish, code, state, kept, False)
            # Who may come in: the operator's list, or somebody an admin invited (with the access they then get)
            invite = store.invite_for(who["email"], who["domain"])
            if not who["listed"] and not invite:
                raise NotListed(who["email"])
            known = store.identity("google", who["subject"])
            person = store.get_agent(known["agent"]) if known else None
            if not person or person["kind"] != "human":
                wanted = who["wanted"] or (invite["name"] if invite and not invite["email"].startswith("@") else "")
                person = store.person_for(wanted or None, who["email"],
                                          access=invite["access"] if invite else "developer")
            if person["disabled"]:
                raise NotListed(who["email"], f"{who['email']} was removed from this hub. An admin of it can let "
                                              "you back in.")
            if invite:
                store.accept_invite(invite["id"], person["name"])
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
    async def sidebar(request: Request, room: str = ""):
        return side(need(request), room)

    @app.post("/ui/fleet/{agent}/{action}", include_in_schema=False)
    async def fleet_action(request: Request, agent: str, action: str, room: str = ""):
        """Start or Stop beside an agent: ask a machine's daemon to run its worker, or to stop running it."""
        from .roles import PRESET_RUNTIME
        me = need(request, mutate=True)
        view = store.fleet_view()
        row = next((f for f in view["agents"] if f["agent"] == agent), None)
        who = store.get_agent(agent) or {}
        online = [m["name"] for m in my_laptops(me)]        # a worker is started on a laptop by its owner
        preset = (row or {}).get("preset") or next((p for p, r in PRESET_RUNTIME.items() if r == who.get("runtime")),
                                                   None)
        machine = (row["machine"] if row and (action == "stop" or row["machine"] in online)
                   else (online or [""])[0])
        if action not in ("start", "stop"):
            raise HTTPException(404, "unknown action")
        if not preset:
            return side(me, room, f"{agent} runs on {who.get('runtime', 'a tool')} that a worker cannot start. "
                                  "Add it from the library to say which CLI it runs.")
        if not machine:
            return side(me, room, "None of your laptops runs the daemon. On the laptop with the code: "
                                  "agentcollab daemon --repo . (its token: 🔑 Tokens and laptops)")
        status, body = await api(request, "PUT", f"/api/fleet/{quote(agent, safe='')}", json={
            "machine": machine, "preset": preset, "desired": "run" if action == "start" else "stop",
            "parallel": (row or {}).get("parallel", 1),
            "ask_permission": row["ask_permission"] if row else preset == "claude"})
        return side(me, room, err(status, body))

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
    async def new_task(request: Request, room: str = "", back: str = "tasks", title: str = Form(...),
                       detail: str = Form(""), assignee: str = Form("any"), requires: str = Form(""),
                       deps: str = Form(""), paths: str = Form(""), in_room: str = Form(""),
                       how: str = Form("task")):
        me = need(request, mutate=True)
        def split(s: str) -> list[str]:
            return [x for x in re.split(r"[ ,]+", s) if x]
        room = room or in_room              # the front page's form says which room; a room's own form is in one
        if not store.get_room(room):        # no page of a room to go back to: say it on the front page
            return await back_to(request, me, "home", room,
                                 f"There is no room “{room}”." if room else "Pick a room for it.", "tasks")
        if how == "plan":                   # a requirement: an agent that can plan drafts the tasks, a person approves
            status, body = await api(request, "POST", "/api/requirements", json={
                "room": room, "title": title, "detail": detail, "planner": assignee, "workspace": room_ws(room)})
        else:
            status, body = await api(request, "POST", f"/api/rooms/{quote(room, safe='')}/tasks", json={
                "title": title, "detail": detail, "assignee": assignee, "requires": split(requires),
                "depends_on": [int(d) for d in split(deps) if d.isdigit()], "paths": split(paths)})
        return await back_to(request, me, back, room, err(status, body), "tasks")

    @app.get("/ui/task/{tid}", include_in_schema=False)
    async def task_modal(request: Request, tid: int, room: str = "general", back: str = "work"):
        me = need(request)
        return HTMLResponse(render("modal_task.html", t=store.require_task(tid), me=me, room=room, back=back))

    @app.post("/ui/task/{tid}/{action}", include_in_schema=False)
    async def task_action(request: Request, tid: int, action: str, room: str = "general", back: str = "tasks"):
        me = need(request, mutate=True)
        reason = request.headers.get("HX-Prompt") or f"{action} by {me['name']}"
        if action == "reopen":
            status, body = await api(request, "POST", f"/api/tasks/{tid}/complete",
                                     json={"result": f"reopened by {me['name']}", "status": "open"})
        elif action in ("pause", "resume"):
            status, body = await api(request, "POST", f"/api/tasks/{tid}/{action}", json={"reason": reason})
        else:
            raise HTTPException(404, "unknown action")
        return await back_to(request, me, back, room, err(status, body), "tasks")

    @app.post("/ui/question/{aid}/answer", include_in_schema=False)
    async def answer_question(request: Request, aid: int, room: str = "general", back: str = "work",
                              answer: str = Form(""), text: str = Form("")):
        """One of the question's choices (its button), or what the person typed."""
        me = need(request, mutate=True)
        said = answer.strip() or text.strip()
        if not said:
            return await back_to(request, me, back, room, "Pick one of the choices or type an answer.", "work")
        status, body = await api(request, "POST", f"/api/questions/{aid}/answer", json={"answer": said})
        return await back_to(request, me, back, room, err(status, body), "work")

    @app.post("/ui/permission/{aid}/decide", include_in_schema=False)
    async def decide_permission(request: Request, aid: int, decision: str, room: str = "general",
                                back: str = "work"):
        me = need(request, mutate=True)
        status, body = await api(request, "POST", f"/api/permissions/{aid}/decide", json={
            "decision": decision, "message": request.headers.get("HX-Prompt") or ""})
        return await back_to(request, me, back, room, err(status, body), "work")

    @app.post("/ui/permission/rule/{rid}/remove", include_in_schema=False)
    async def remove_rule(request: Request, rid: int, room: str = "general"):
        me = need(request, mutate=True)
        status, body = await api(request, "DELETE", f"/api/permissions/rules/{rid}")
        return await panel(request, me, "approvals", room, err(status, body))

    @app.post("/ui/approval/{aid}/decide", include_in_schema=False)
    async def decide(request: Request, aid: int, approve: int, room: str = "general", back: str = "approvals"):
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
        return await back_to(request, me, back, room, err(status, body), "approvals")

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
    async def advance(request: Request, name: str, room: str = "general", back: str = ""):
        me = need(request, mutate=True)
        status, body = await api(request, "POST", f"/api/workspaces/{name}/advance")
        return await back_to(request, me, back, room, err(status, body), "approvals" if status < 400 else "progress")

    @app.post("/ui/workspace/{name}/staffing", include_in_schema=False)
    async def staffing_(request: Request, name: str, room: str = "general", back: str = "work",
                        max_agents: str = Form(""), supervise: str = Form(""), supervised: str = Form("")):
        """How many agents the hub may run for a project at once, and whether its architect supervises."""
        me = need(request, mutate=True)
        change: dict = {}
        if max_agents.strip():
            if not max_agents.strip().isdigit():
                return await back_to(request, me, back, room, "Give the number of agents as digits.", "work")
            change["max_agents"] = int(max_agents)
        if supervised:      # the form that carries the checkbox: unticked, it sends nothing for it
            change["supervise"] = bool(supervise)
        status, body = await api(request, "PUT", f"/api/workspaces/{quote(name, safe='')}/staffing", json=change)
        return await back_to(request, me, back, room, err(status, body), "work")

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

    async def started(request: Request, made: list[dict], ws: str, machine: str = "",
                      project: str = "") -> HTMLResponse:
        """What registering agents ends with: a machine's daemon starts their workers, or (no daemon) their
        tokens and the commands that start them."""
        if machine:     # the daemon gets each its own token, so the ones made here are not shown
            for m in made:
                await api(request, "PUT", f"/api/fleet/{quote(m['agent']['name'], safe='')}", json={
                    "machine": machine, "preset": m["preset"], "ask_permission": m["preset"] == "claude"})
            return HTMLResponse(render("modal_team.html", made=made, url="", error=None, machine=machine,
                                       project=project))
        for m in made:
            m["start"] = (f"AGENTCOLLAB_TOKEN={m['token']} agentcollab worker --preset {m['preset']} --repo ."
                          + (f" --workspace {ws}" if ws else "")
                          + (" --ask-permission" if m["preset"] == "claude" else ""))
        return HTMLResponse(render("modal_team.html", made=made, url=public_url(request), error=None,
                                   project=project))

    @app.post("/ui/projects", include_in_schema=False)
    async def new_project(request: Request, name: str = Form(...), repo: str = Form(...), team: str = Form(""),
                          start: str = Form(""), requirement: str = Form(""), ci: str = Form(""),
                          max_agents: str = Form("")):
        """A project in one go: its repository and room, a team if one was picked, and what it should build."""
        from .roles import library
        me = need(request, mutate=True)
        name, repo, requirement = name.strip(), repo.strip(), requirement.strip()

        def again(why: str) -> HTMLResponse:
            return HTMLResponse(render(
                "modal_new_project.html", lib=library(), error=why,
                v={"name": name, "repo": repo, "team": team, "requirement": requirement,
                   "max_agents": max_agents},
                machines=my_laptops(me)))
        status, body = await api(request, "POST", "/api/workspaces", json={"name": name, "repo": repo,
                                                                          "ci_required": bool(ci)})
        if status >= 400:
            return again(err(status, body))
        made = []
        if team:
            status, body = await api(request, "POST", "/api/library/team", json={
                "team": team, "workspace": name, "prefix": f"{name}-"})
            if status >= 400:       # the project is there; say what did not happen
                return again(f"Project {name} was created, but its team was not: {err(status, body)}")
            made = body["agents"]
        if max_agents.strip().isdigit() and int(max_agents):   # the hub staffs it: first an architect, to plan
            status, body = await api(request, "PUT", f"/api/workspaces/{quote(name, safe='')}/staffing",
                                     json={"max_agents": int(max_agents)})
            if status >= 400:
                return again(f"Project {name} was created, but the hub was not let to run its agents: "
                             f"{err(status, body)}")
        if requirement:
            title = requirement.splitlines()[0][:80]
            await api(request, "POST", "/api/requirements", json={"room": name, "title": title,
                                                                 "detail": requirement, "workspace": name})
        if made and not start:      # nobody starts them for you: here is how, with the way into the project
            return await started(request, made, name, project=name)
        if made:
            await started(request, made, name, start)
        return HTMLResponse("", headers={"HX-Redirect": f"/?room={quote(name)}"})

    @app.post("/ui/library/team", include_in_schema=False)
    async def library_team(request: Request, team: str = Form(...), ws: str = Form(""), prefix: str = Form(""),
                           start: str = Form("")):
        need(request, mutate=True)
        status, body = await api(request, "POST", "/api/library/team", json={
            "team": team, "workspace": ws or None, "prefix": prefix.strip()})
        if status >= 400:
            return HTMLResponse(render("modal_team.html", made=[], error=err(status, body)))
        return await started(request, body["agents"], ws, start)

    @app.post("/ui/library/agent", include_in_schema=False)
    async def library_agent(request: Request, role: str = Form(...), name: str = Form(...),
                            preset: str = Form("qwen"), ws: str = Form(""), start: str = Form("")):
        from .roles import PRESET_RUNTIME
        need(request, mutate=True)
        status, body = await api(request, "POST", "/api/agents", json={
            "name": name.strip(), "runtime": PRESET_RUNTIME.get(preset, "custom"), "roles": [role],
            "workspaces": [ws] if ws else []})
        if status >= 400:
            return HTMLResponse(render("modal_team.html", made=[], error=err(status, body)))
        return await started(request, [{**body, "preset": preset}], ws, start)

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
        me = need(request)
        if name == "new-room":
            return HTMLResponse(render("modal_new_room.html"))
        if name == "new-agent":
            return HTMLResponse(render("modal_new_agent.html", runtimes=RUNTIMES))
        if name == "upload-doc":
            return HTMLResponse(render("modal_upload.html", room=room, ws=room_ws(room), me=me))
        if name == "new-project":
            from .roles import library
            return HTMLResponse(render("modal_new_project.html", lib=library(), error=None, v={},
                                       machines=my_laptops(me)))
        if name == "library":
            from .roles import ROLES, library, role_capabilities
            # roles that carry a project's authority (an architect, a devops): a lead's or an admin's to add
            lead_roles = sorted(r for r in ROLES if set(role_capabilities([r])) & set(TRUSTED))
            return HTMLResponse(render("modal_library.html", lib=library(), workspaces=store.list_workspaces(),
                                       machines=my_laptops(me), me=me, lead_roles=lead_roles))
        if name == "tokens":
            return await tokens_modal(request, me)
        if name == "people":
            return await people_modal(request, me)
        raise HTTPException(404, "no such modal")

    # ---------- your own tokens and laptops; for an admin, who is here ----------
    async def tokens_modal(request: Request, me: dict, made: dict | None = None,
                           error: str | None = None) -> HTMLResponse:
        """A person's own tokens and laptops. `made`: a token that was just made, shown this once."""
        if me["kind"] != "human":
            raise HTTPException(403, "only a person has tokens and laptops of their own")
        laptops = [m for m in (await api(request, "GET", "/api/machines"))[1] if m["owner"] == me["name"]]
        return HTMLResponse(render("modal_tokens.html", me=me, tokens=store.list_person_tokens(me["name"]),
                                   laptops=laptops, made=made, error=error, url=public_url(request),
                                   projects=[w["name"] for w in store.list_workspaces()]))

    @app.post("/ui/tokens", include_in_schema=False)
    async def new_token(request: Request, name: str = Form("")):
        me = need(request, mutate=True)
        status, body = await api(request, "POST", "/api/me/tokens", json={"name": name.strip()})
        if status >= 400:
            return await tokens_modal(request, me, error=err(status, body))
        return await tokens_modal(request, me, made={"kind": "token", **body})

    @app.post("/ui/tokens/{tid}/revoke", include_in_schema=False)
    async def revoke_token(request: Request, tid: int):
        me = need(request, mutate=True)
        status, body = await api(request, "DELETE", f"/api/me/tokens/{tid}")
        return await tokens_modal(request, me, error=err(status, body))

    @app.post("/ui/laptops", include_in_schema=False)
    async def new_laptop(request: Request, name: str = Form(...)):
        me = need(request, mutate=True)
        status, body = await api(request, "POST", "/api/machines", json={"name": name.strip()})
        if status >= 400:
            return await tokens_modal(request, me, error=err(status, body))
        return await tokens_modal(request, me, made={"kind": "laptop", **body})

    @app.post("/ui/laptops/{name}/remove", include_in_schema=False)
    async def remove_laptop(request: Request, name: str):
        me = need(request, mutate=True)
        status, body = await api(request, "DELETE", f"/api/machines/{quote(name, safe='')}")
        return await tokens_modal(request, me, error=err(status, body))

    async def people_modal(request: Request, me: dict, error: str | None = None,
                           said: str | None = None) -> HTMLResponse:
        status, people = await api(request, "GET", "/api/people")
        if status >= 400:
            raise HTTPException(status, err(status, people))
        invites = (await api(request, "GET", "/api/invites"))[1] if me["admin"] else None
        return HTMLResponse(render("modal_people.html", me=me, people=people, invites=invites, error=error,
                                   said=said, url=public_url(request), access=ACCESS))

    @app.post("/ui/people/invite", include_in_schema=False)
    async def invite_person(request: Request, email: str = Form(...), access: str = Form("developer"),
                            name: str = Form("")):
        me = need(request, mutate=True)
        status, body = await api(request, "POST", "/api/invites", json={
            "email": email.strip(), "access": access, "name": name.strip()})
        if status >= 400:
            return await people_modal(request, me, error=err(status, body))
        return await people_modal(request, me, said=f"{body['email']} can sign in with Google now, as a "
                                                    f"{body['access']}. Send them this hub's address.")

    @app.post("/ui/invites/{iid}/remove", include_in_schema=False)
    async def remove_invite(request: Request, iid: int):
        me = need(request, mutate=True)
        status, body = await api(request, "DELETE", f"/api/invites/{iid}")
        return await people_modal(request, me, error=err(status, body))

    @app.post("/ui/people/{name}/access", include_in_schema=False)
    async def person_access(request: Request, name: str, access: str = Form(...)):
        me = need(request, mutate=True)
        status, body = await api(request, "PUT", f"/api/people/{quote(name, safe='')}", json={"access": access})
        return await people_modal(request, me, error=err(status, body))

    @app.post("/ui/people/{name}/remove", include_in_schema=False)
    async def person_remove(request: Request, name: str):
        me = need(request, mutate=True)
        status, body = await api(request, "DELETE", f"/api/people/{quote(name, safe='')}")
        return await people_modal(request, me, error=err(status, body))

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
        if type_ == "message":      # the line itself for an open chat; a mark on the Chat tab for the other tabs
            return [(f"msg-{data['room']}", render("msg.html", m=data, kinds=kinds())),
                    (f"chat-{data['room']}", ' <span title="New messages">💬</span>'), ("refresh-home", "")]
        out = [(f"refresh-{tab}", "") for tab in TAB_EVENTS.get(type_, ())]
        if type_ in ("agent", "room", "workspace", "approval"):
            out.append(("refresh-sidebar", ""))
        if type_ in HOME_EVENTS:
            out.append(("refresh-home", ""))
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
