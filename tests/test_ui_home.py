"""The web UI's front door: Home (every room as a card, one list of what waits for a person), a room's Work tab
(needs your response, the board, who is doing what, the plan) and its Chat tab."""

import re
import time

import httpx
import pytest

from agentcollab.ui import face_of, lanes, mentions, since, steps

from .conftest import ADMIN

HX = {"HX-Request": "true"}


def signed_in(hub, token=ADMIN):
    c = httpx.Client(base_url=hub, follow_redirects=False)
    assert c.post("/ui/login", data={"token": token}).status_code == 303
    return c


def between(page: str, start: str, end: str) -> str:
    return page.split(start, 1)[1].split(end, 1)[0]


def test_home_is_every_room_and_everything_that_waits(hub, admin, agent):
    qwen = agent("qwen", "qwen-code", ["role:backend"])
    admin.create_workspace("shop", "mahi80/shop")
    t = admin.create_task("shop", "Cart API", requires=["role:backend"])
    done = admin.create_task("shop", "Repo bootstrap")
    admin.claim(task_id=done["id"])
    admin.complete(done["id"], "ok")
    qwen.claim(task_id=t["id"])
    q = qwen.ask("shop", "Tax included in <prices>?", ["Yes", "No"], task_id=t["id"])
    plain = qwen.request_approval("general", "Rotate the staging key?")
    admin.say("general", "hello @here")

    c = signed_in(hub)
    page = c.get("/").text
    assert 'id="home"' in page and 'id="sidebar" hx-disinherit="*"' in page and 'hx-ext="sse"' in page
    assert 'id="panel"' not in page                                         # Home is not a room
    needs = between(page, '<section class="needs">', "</section>")
    assert "🔔 Needs you" in needs and needs.count("<article") == 2
    assert "Tax included in &lt;prices&gt;?" in needs and "Rotate the staging key?" in needs     # escaped
    assert needs.index("Tax included") < needs.index("Rotate the staging key")       # the longest wait first
    assert "❓ Question" in needs and "🛂 Approval" in needs and 'href="/?room=shop"' in needs
    assert needs.count("Send answer") == 1 and needs.count(">Approve<") == 1
    assert "&#34;answer&#34;: &#34;Yes&#34;" in needs or '"answer": "Yes"' in needs      # one button per choice
    cards = {between(x, 'href="/?room=', '"'): x for x in
             between(page, '<div class="wall">', "</section>").split('<a class="roomcard')[1:]}
    assert list(cards) == ["general", "shop"]               # somebody waits in both; general spoke last
    shop, general = cards["shop"], cards["general"]
    assert "🔔 Needs your input" in shop and "1 of 2 done, 1 in progress" in shop and "qwen working" in shop
    assert "project" in shop and "No tasks yet" in general and "hello" not in shop
    assert 'hello <span class="mention">@here</span>' in general and "Tax included" in shop    # each room's last line

    # answer one from Home, approve the other: each comes back as Home without it
    r = c.post(f"/ui/question/{q['id']}/answer?room=shop&back=home", data={"answer": "No"})
    assert r.status_code == 403                                             # a write needs htmx's header
    r = c.post(f"/ui/question/{q['id']}/answer?room=shop&back=home", data={"answer": "No"}, headers=HX)
    assert r.status_code == 200 and r.text.startswith('<div id="home"') and "Tax included" not in between(
        r.text, '<section class="needs">', "</section>")
    assert admin.approval(q["id"])["reason"] == "No"
    r = c.post(f"/ui/approval/{plain['id']}/decide?approve=1&room=general&back=home", headers=HX)
    assert "✅ Nothing is waiting for you" in r.text and admin.approval(plain["id"])["status"] == "approved"
    assert c.get("/ui/home").text.startswith('<div id="home"')
    assert httpx.get(f"{hub}/ui/home").status_code == 401                   # not without signing in
    assert 'id="home"' in c.get("/?room=no-such-room").text                 # an unknown room: the front page


def test_a_page_asks_for_its_stylesheet_by_content(hub):
    """A browser keeps a stylesheet for a while. A new version's page must not be dressed in the old one."""
    import hashlib
    import re
    from pathlib import Path

    import agentcollab
    page = httpx.get(hub).text                              # the sign-in page already does
    static = Path(agentcollab.__file__).parent / "static"
    for name in ("app.css", "htmx.min.js", "sse.min.js"):
        digest = hashlib.sha256((static / name).read_bytes()).hexdigest()[:12]
        assert f'"/static/{name}?v={digest}"' in page, name
        assert httpx.get(f"{hub}/static/{name}?v={digest}").status_code == 200
    assert len(set(re.findall(r"\?v=([0-9a-f]{12})", page))) == 3


def test_work_from_home_as_one_task_or_planned_first(hub, admin, agent):
    agent("architect", "claude-code", ["plan"])
    admin.create_room("shop", "the shop")
    c = signed_in(hub)
    r = c.post("/ui/tasks?back=home", headers=HX, data={"title": "Invoice PDF", "in_room": "shop",
                                                         "assignee": "any", "how": "task"})
    assert r.text.startswith('<div id="home"') and "0 of 1 done" in r.text
    assert [(t["title"], t["kind"]) for t in admin.tasks(room="shop")] == [("Invoice PDF", "work")]
    r = c.post("/ui/tasks?back=home", headers=HX, data={"title": "Checkout flow", "in_room": "shop",
                                                         "assignee": "architect", "how": "plan"})
    plan = admin.tasks(room="shop")[-1]
    assert (plan["title"], plan["kind"], plan["assignee"], plan["requires"]) == (
        "Plan: Checkout flow", "plan", "architect", ["plan"])
    r = c.post("/ui/tasks?back=home", headers=HX, data={"title": "Nowhere", "in_room": "gone"})
    assert "⚠️ There is no room “gone”." in r.text and r.text.startswith('<div id="home"')
    assert "⚠️ Pick a room for it." in c.post("/ui/tasks?back=home", headers=HX, data={"title": "Nowhere"}).text
    assert len(admin.tasks()) == 2                                          # and nothing was created


def test_a_room_opens_on_its_work_when_there_is_any(hub, admin, agent):
    qwen = agent("qwen", "qwen-code")
    c = signed_in(hub)
    quiet = c.get("/?room=general").text
    assert 'class="panel chat"' in quiet and 'sse-swap="msg-general"' in quiet and 'id="msgs"' in quiet
    assert 'sse-swap="chat-general"' not in quiet                           # no "new messages" mark on the open chat
    admin.create_task("general", "First task")
    busy = c.get("/?room=general").text
    assert 'class="panel work"' in busy and "First task" in busy and 'id="msgs"' not in busy
    assert 'sse-swap="chat-general" hx-target="this"' in busy     # a new line marks the Chat tab, and only that
    assert 'class="panel chat"' in c.get("/?room=general&tab=chat").text    # asked for by name
    assert 'class="panel tasks"' in c.get("/?room=general&tab=tasks").text
    assert c.get("/ui/panel/work?room=general").status_code == 200
    assert c.get("/ui/panel/chat?room=general").status_code == 200
    assert c.get("/ui/panel/nope?room=general").status_code == 404
    admin.create_room("empty", "")
    qwen.ask("empty", "Anything to do here?")
    assert 'class="panel work"' in c.get("/?room=empty").text               # something waits: that is work too


def test_the_board_puts_each_task_in_the_lane_its_state_says(hub, admin, agent, fake_github):
    admin.create_workspace("app", "mahi80/app", ci_required=False)
    qwen = agent("qwen", "qwen-code", ["code"], workspaces=["app"])
    agent("claude", "claude-code", ["review"], workspaces=["app"])
    todo = admin.create_task("app", "Write the docs")
    admin.create_task("app", "Publish the docs", depends_on=[todo["id"]])
    doing = admin.create_task("app", "Cart API", assignee="qwen")
    qwen.claim(task_id=doing["id"])
    qwen.heartbeat(doing["id"], "models done")
    qwen.heartbeat(doing["id"], "<endpoints> next")
    c = signed_in(hub)
    page = c.get("/ui/panel/work?room=app").text
    board = between(page, '<section class="board"', "</section>")
    assert [x.split('"')[0] for x in board.split('class="lane ')[1:]] == ["todo", "doing", "review", "done"]

    def lane(key, html=None):               # that lane's part of the board: up to where the next lane starts
        return (html or board).split(f'class="lane {key}"')[1].split('<div class="lane ')[0]
    assert "Write the docs" in lane("todo") and "Publish the docs" in lane("todo")
    assert f"⏳ after #{todo['id']}" in lane("todo") and "Add a task" in lane("todo")
    assert "Cart API" in lane("doing") and "qwen" in lane("doing") and "Cart API" not in lane("todo")
    assert f'hx-get="/ui/task/{doing["id"]}?room=app"' in lane("doing")
    work = between(page, "<h3>Agents at work</h3>", "<h3>Plan</h3>")
    assert "<b>qwen</b>" in work and "<li>models done</li><li>&lt;endpoints&gt; next</li>" in work

    qwen.open_pr(doing["id"])                               # review: its own task is not a second strip
    page = c.get("/ui/panel/work?room=app").text
    board = between(page, '<section class="board"', "</section>")
    assert "Cart API" in lane("review", board) and board.count("Cart API") == 1 and "PR #1" in lane("review", board)
    assert "Review PR" not in board and "Review" in admin.tasks(status="open")[-1]["title"]
    admin.pause(todo["id"], "waiting for the brand guide")
    page = c.get("/ui/panel/work?room=app").text
    board = between(page, '<section class="board"', "</section>")
    assert "⛔ Blocked" in board and "Write the docs" in lane("blocked", board)
    assert "⛔ blocked" in lane("blocked", board)

    modal = c.get(f"/ui/task/{doing['id']}?room=app").text  # a strip opens the task: its card and its log
    assert "Cart API" in modal and "📜 Progress" in modal and "qwen: models done" in modal
    assert f"/ui/task/{todo['id']}/resume?room=app&back=work" in c.get(f"/ui/task/{todo['id']}?room=app").text
    r = c.post(f"/ui/task/{todo['id']}/resume?room=app&back=work", headers=HX)
    assert 'class="panel work"' in r.text and "⛔ Blocked" not in r.text    # and back to the board it was opened from
    r = c.post(f"/ui/task/{todo['id']}/pause?room=app", headers=HX)
    assert 'class="panel tasks"' in r.text                                  # from the Tasks tab: back to Tasks


def test_needs_your_response_in_a_room(hub, admin, agent):
    qwen = agent("qwen", "qwen-code")
    admin.create_room("shop", "")
    here = qwen.ask("shop", "Dark mode in v1?", ["Yes", "Later"])
    other = qwen.ask("general", "Unrelated?")
    c = signed_in(hub)
    page = c.get("/?room=shop").text
    needs = between(page, '<section class="needs">', "</section>")
    assert "🔔 Needs your response" in needs and "Dark mode in v1?" in needs and "Unrelated?" not in needs
    assert "in <a" not in needs                                             # no need to say which room
    tabs = between(page, '<nav class="tabs"', "</nav>")
    assert 'Work <span class="badge">1</span>' in tabs and 'Approvals <span class="badge">2</span>' in tabs
    r = c.post(f"/ui/question/{here['id']}/answer?room=shop&back=work", data={"text": "  "}, headers=HX)
    assert "⚠️ Pick one of the choices or type an answer." in r.text and "Dark mode in v1?" in r.text
    r = c.post(f"/ui/question/{here['id']}/answer?room=shop&back=work", data={"text": "Later, after launch"},
               headers=HX)
    assert 'class="panel work"' in r.text and "Dark mode in v1?" not in r.text
    assert admin.approval(here["id"])["reason"] == "Later, after launch"
    # the Approvals tab lists every room's; a question there is answered, and the tab stays on this room
    tab = c.get("/ui/panel/approvals?room=shop").text
    assert "Unrelated?" in tab and "Send answer" in tab and "Answer: Later, after launch" in tab
    r = c.post(f"/ui/question/{other['id']}/answer?room=shop&back=approvals", data={"text": "No"}, headers=HX)
    assert 'class="panel approvals"' in r.text and 'hx-get="/ui/panel/approvals?room=shop"' in r.text
    assert admin.approval(other["id"])["status"] == "answered"


def test_the_web_pages_are_for_people_not_for_an_agents_token(hub, admin, agent):
    """An agent works through the API, where its project limits hold; its token does not open the pages."""
    qwen = agent("qwen", "qwen-code")
    c = httpx.Client(base_url=hub, follow_redirects=False)
    r = c.post("/ui/login", data={"token": qwen.token})
    assert r.status_code == 403 and "This is an agent" in r.text and "set-cookie" not in r.headers
    c.cookies.set("ac_token", qwen.token)            # a cookie set by hand opens nothing either
    assert c.get("/").status_code in (200, 303) and "Sign in" in c.get("/", follow_redirects=True).text


def test_a_plan_and_a_stage_beside_the_board(hub, admin, agent):
    arch = agent("architect", "claude-code", ["plan", "role:architect"])
    admin.create_workspace("shop", "mahi80/shop")
    c = signed_in(hub)
    assert "No plan yet." in c.get("/ui/panel/work?room=shop").text
    t = admin.new_requirement("shop", "CSV export", planner="architect")
    assert "not started" in c.get("/ui/panel/work?room=shop").text
    arch.claim(task_id=t["id"])
    arch.submit_plan(t["id"], "Two small tasks.",
                     [{"title": "Export endpoint", "role": "backend"}, {"title": "Download button"}])
    plan = between(c.get("/ui/panel/work?room=shop").text, "<h3>Plan</h3>", "</section>")
    assert "Plan: CSV export" in plan and "🔔 waiting for you" in plan and "Two small tasks." in plan
    assert "<span>Export endpoint</span>" in plan and "role:backend" in plan and "anyone" in plan
    admin.decide(admin.approvals("pending")[0]["id"], True)
    page = c.get("/ui/panel/work?room=shop").text
    assert "✅ approved" in between(page, "<h3>Plan</h3>", "</section>") and "Export endpoint" in between(
        page, '<section class="board"', "</section>")
    admin.create_workspace("big", "mahi80/big")
    admin.start_project("big", "A big thing.")
    page = c.get("/ui/panel/work?room=big").text
    stage = between(page, "<h3>Plan</h3>", "</section>")
    assert "🚦 Stage: Discovery" in stage and "Before the next gate" in stage
    rail = between(page, '<ol class="rail"', "</ol>")             # the stages are in the room's head, on every tab
    assert '<li class="on" aria-current="step">Discovery</li><li>Architecture</li>' in rail
    assert '<ol class="rail"' in c.get("/ui/panel/chat?room=big").text
    assert '<ol class="rail"' not in c.get("/ui/panel/work?room=shop").text     # no stages yet: nothing to show


def test_everybody_has_a_face(hub, admin, agent):
    """Colour says who: each role has an emoji on its tint, the same in the list, on a task and in the chat."""
    assert face_of({"kind": "agent", "roles": ["backend"]}) == ("⚙️", "green")
    assert face_of({"kind": "agent", "capabilities": ["code", "role:qa"]}) == ("🧪", "peach")       # a role comes first
    assert face_of({"kind": "agent", "capabilities": ["review"]}) == ("🔎", "pink")
    assert face_of({"kind": "human", "roles": ["backend"]}) == ("🙂", "sun")
    assert face_of("role:architect role:lead") == ("🏛️", "violet") and face_of("role:unheard-of") == ("🤖", "plain")
    assert face_of({"kind": "agent"}) == face_of(None) == face_of("") == ("🤖", "plain")
    qwen = agent("qwen", "qwen-code", ["role:backend"])
    admin.create_workspace("shop", "mahi80/shop")
    mine = admin.create_task("shop", "Cart API", requires=["role:backend"])
    admin.create_task("shop", "Test plan", requires=["role:qa"])
    admin.create_task("shop", "Tidy the readme")
    qwen.claim(task_id=mine["id"])
    qwen.say("shop", "on it")
    c = signed_in(hub)
    page = c.get("/?room=shop&tab=work").text
    backend, tester, person, nobody = ('<span class="av t-green{}" aria-hidden="true">⚙️</span>',
                                       '<span class="av t-peach{}" aria-hidden="true">🧪</span>',
                                       '<span class="av t-sun{}" aria-hidden="true">🙂</span>',
                                       '<span class="av t-plain{}" aria-hidden="true">🤖</span>')
    side = between(page, '<aside id="sidebar"', "</aside>")
    assert backend.format("") + '<span class="dot ' in side and person.format("") in side
    board = between(page, '<section class="board"', "</section>")
    assert backend.format(" sm") + "<span>qwen</span>" in board               # whose it is
    assert tester.format(" sm") + "<span>role:qa</span>" in board             # whom it still waits for
    assert nobody.format(" sm") + "<span>anyone</span>" in board
    assert backend.format("") + "<b>qwen</b>" in between(page, "<h3>Agents at work</h3>", "<h3>Plan</h3>")
    chat = c.get("/ui/panel/chat?room=shop").text
    assert backend.format(" sm") + '<div class="said-by"><span class="who ">qwen</span>' in chat
    assert backend.format(" sm") in between(c.get("/").text, '<div class="wall">', "</section>")    # on the room's card


def test_the_frame_a_phone_and_a_keyboard_can_use(hub, admin):
    admin.create_room("shop", "")
    c = signed_in(hub)
    page = c.get("/?room=shop").text
    dock = between(page, '<nav class="dock"', "</nav>")              # a phone's way to Home, the rooms, the agents, you
    for part in ("side-rooms", "side-agents", "side-you"):
        assert f'data-go="{part}"' in dock and f'<h2 id="{part}">' in page
    assert '<a href="/">' in dock and 'data-go="side-rooms" class="on"' in dock
    assert '<a href="/" class="on" aria-current="page">' in between(c.get("/").text, '<nav class="dock"', "</nav>")
    tabs = between(page, '<nav class="tabs"', "</nav>")              # a tab is a link: the keyboard reaches it
    assert 'href="/?room=shop&amp;tab=tasks"' in tabs and tabs.count("<a ") == tabs.count(" href=") == 11
    assert 'class="active" href="/?room=shop&amp;tab=chat" aria-current="page"' in tabs
    # a tab says which it is, so the page's script can keep its place when it is drawn again; and a list is held
    # back only while a field in it is being typed in, not because a button in it was the last thing clicked
    assert 'class="panel chat" data-tab="chat"' in page and "now.dataset.tab === place.tab" in page
    assert 'sel + " input:focus, " + sel + " textarea:focus, " + sel + " select:focus"' in page
    assert '" :focus"' not in page
    # every file the pages and the stylesheet name is served by the hub itself: nothing comes from elsewhere
    css = c.get("/static/app.css").text
    names = set(re.findall(r'url\("(/static/[^"]+)"\)', css)) | set(re.findall(r'href="(/static/[^"?]+)', page))
    assert len(names) >= 4 and all(n.endswith(".woff2") for n in names if "app.css" not in n)
    for name in names:
        assert c.get(name).status_code == 200, name
    assert "http://" not in css and "https://" not in css and "@import" not in css


def test_sse_tells_home_and_the_work_tab(hub, admin):
    c = signed_in(hub)
    got = []
    with c.stream("GET", "/ui/events", timeout=10) as r:
        admin.say("general", "live @here")
        admin.create_task("general", "x")
        for line in r.iter_lines():
            got.append(line)
            if line == "event: refresh-work":
                break
    assert "event: msg-general" in got and "event: chat-general" in got and "event: refresh-home" in got
    assert got.index("event: msg-general") < got.index("event: refresh-work")


def test_board_helpers():
    def task(i, status, kind="work", updated=0.0, progress="", who=None):
        return {"id": i, "status": status, "kind": kind, "updated_at": updated, "progress": progress,
                "claimed_by": who}
    got = lanes([task(1, "open"), task(2, "claimed"), task(3, "mr_review"), task(4, "review"),
                 task(5, "changes_requested"), task(6, "approved"), task(7, "blocked"), task(8, "failed"),
                 task(9, "done", updated=1), task(10, "merged", updated=2), task(11, "open", kind="review"),
                 task(12, "something-new")])
    assert {k: [t["id"] for t in v] for k, v in got.items()} == {
        "todo": [1, 12], "doing": [2], "review": [3, 4, 5, 6], "blocked": [7, 8], "done": [10, 9]}
    log = "[2026-11-30 10:00Z] qwen: one\n\n[2026-11-30 10:05Z] qwen: two\n[2026-11-30 10:09Z] mahi paused: wait\nfour"
    assert steps(task(1, "claimed", progress=log, who="qwen")) == ["two", "mahi paused: wait", "four"]
    assert steps(task(1, "open")) == []
    now = time.time()
    assert [since(now - s) for s in (5, 180, 2 * 3600, 86400, 3 * 86400)] == [
        "just now", "3 min ago", "2 h ago", "1 day ago", "3 days ago"]
    assert since(None) == "" and since(now - 40 * 86400)[:2] == "20"
    assert str(mentions("**Stage <b>** for @qwen")) == (
        '<b>Stage &lt;b&gt;</b> for <span class="mention">@qwen</span>')


@pytest.mark.parametrize("path", ["/ui/question/1/answer", "/ui/tasks?back=home"])
def test_writes_need_a_person_signed_in(hub, path):
    assert httpx.post(f"{hub}{path}", data={"title": "x", "text": "x"}, headers=HX).status_code == 401


def test_the_library_adds_one_agent_or_a_whole_team(hub, admin, agent, capsys):
    from agentcollab import cli
    from agentcollab.roles import ROLES, TEAMS
    from agentcollab.sdk import Client, HubError
    lib = admin.library()
    assert [a["role"] for a in lib["agents"]] == list(ROLES) and len(lib["agents"]) == 17
    assert [t["key"] for t in lib["teams"]] == list(TEAMS) and len(lib["teams"]) == 6
    for t in lib["teams"]:                                  # every member's roles exist and its CLI is known
        for m in t["members"]:
            assert set(m["roles"]) <= set(ROLES) and m["preset"] in lib["presets"], (t["key"], m)
    c = signed_in(hub)
    home = c.get("/").text
    assert "Start with a team" in home and 'hx-get="/ui/modal/library"' in home     # nobody registered yet
    modal = c.get("/ui/modal/library").text
    assert "Feature squad" in modal and "Code reviewer" in modal and modal.count('hx-post="/ui/library/team"') == 6

    admin.create_workspace("shop", "mahi80/shop")
    r = c.post("/ui/library/team", data={"team": "feature", "ws": "shop", "prefix": "shop-"}, headers=HX)
    assert "4 agents registered" in r.text and "export AGENTCOLLAB_URL=" + hub in r.text
    assert "agentcollab worker --preset claude --repo . --workspace shop --ask-permission &amp;" in r.text
    assert "agentcollab worker --preset qwen --repo . --workspace shop &amp;" in r.text
    team = {a["name"]: a for a in admin.agents() if a["name"].startswith("shop-")}
    assert sorted(team) == ["shop-architect", "shop-backend", "shop-frontend", "shop-qa"]
    assert team["shop-architect"]["runtime"] == "claude-code" and "plan" in team["shop-architect"]["capabilities"]
    assert team["shop-backend"]["workspaces"] == ["shop"] and "role:backend" in team["shop-backend"]["capabilities"]
    assert "shop-qa" in next(r for r in admin.rooms() if r["name"] == "shop")["members"]
    token = r.text.split("AGENTCOLLAB_TOKEN=")[1].split(" ")[0]                     # a token that works
    assert Client(hub, token).me()["name"] == "shop-architect"
    assert "Start with a team" not in c.get("/").text
    r = c.post("/ui/library/team", data={"team": "feature", "ws": "shop", "prefix": "shop-"}, headers=HX)
    assert "⚠️ already registered: shop-architect" in r.text and len(admin.agents()) == 5   # all or none
    r = c.post("/ui/library/agent", data={"role": "reviewer", "name": "rev", "preset": "codex", "ws": ""},
               headers=HX)
    assert "1 agent registered" in r.text and "--preset codex --repo ." in r.text and "&amp;" not in r.text
    rev = next(a for a in admin.agents() if a["name"] == "rev")
    assert rev["runtime"] == "codex-cli" and "review" in rev["capabilities"] and rev["roles"] == ["reviewer"]
    assert c.post("/ui/library/team", data={"team": "pair"}).status_code == 403     # a write needs htmx's header

    with pytest.raises(HubError, match="403"):
        agent("x").add_team("pair")                                                 # the operator's to do
    with pytest.raises(HubError, match="no team"):
        admin.add_team("nope")
    with pytest.raises(HubError, match="unknown CLI"):
        admin.add_team("pair", presets={"coder": "emacs"})
    made = admin.add_team("pair", prefix="p-", presets={"coder": "gemini"})
    assert [(m["agent"]["name"], m["preset"]) for m in made["agents"]] == [("p-coder", "gemini"),
                                                                           ("p-reviewer", "claude")]
    cli.main(["--url", hub, "--token", ADMIN, "team"])
    listed = capsys.readouterr().out
    assert "hardening" in listed and "Security and performance pass: " in listed and "perf on qwen" in listed
    cli.main(["--url", hub, "--token", ADMIN, "team", "hardening", "--workspace", "shop", "--prefix", "h-"])
    out = capsys.readouterr().out
    assert out.count("agentcollab worker --preset") == 3 and out.strip().endswith("wait")
    assert "team.add" in {e["action"] for e in admin.audit()}


def test_a_project_in_one_go_from_the_ui(hub, admin, agent):
    agent("planner", "claude-code", ["plan"])
    c = signed_in(hub)
    assert 'hx-get="/ui/modal/new-project"' in c.get("/").text
    form = c.get("/ui/modal/new-project").text
    assert "Feature squad: 4 agents" in form and 'name="requirement"' in form and "Start the team on" not in form
    r = c.post("/ui/projects", headers=HX, data={"name": "shop", "repo": "not a repo", "team": "pair",
                                                 "requirement": "CSV export"})
    assert "⚠️" in r.text and 'value="shop"' in r.text and "CSV export</textarea>" in r.text    # nothing is lost
    assert admin.workspaces() == []
    r = c.post("/ui/projects", headers=HX, data={
        "name": "shop", "repo": "mahi80/shop", "team": "pair", "ci": "1",
        "requirement": "Admins export orders as CSV\nStreamed, with a test."})
    assert "2 agents registered" in r.text and "Project #shop is ready." in r.text and 'href="/?room=shop"' in r.text
    assert "agentcollab worker --preset qwen --repo . --workspace shop" in r.text
    ws = admin.workspaces()[0]
    assert (ws["name"], ws["repo"], ws["ci_required"]) == ("shop", "mahi80/shop", True)
    assert {a["name"] for a in admin.agents()} >= {"shop-coder", "shop-reviewer"}
    plan = admin.tasks(room="shop")[0]
    assert (plan["kind"], plan["title"], plan["workspace"]) == ("plan", "Plan: Admins export orders as CSV", "shop")
    assert "Streamed, with a test." in plan["detail"]
    r = c.post("/ui/projects", headers=HX, data={"name": "bare", "repo": "mahi80/bare"})    # no team, no CI
    assert r.headers["HX-Redirect"] == "/?room=bare" and admin.workspaces()[0]["ci_required"] is False
    r = c.post("/ui/projects", headers=HX, data={"name": "shop", "repo": "mahi80/shop"})
    assert "⚠️" in r.text and "already" in r.text
    assert c.post("/ui/projects", data={"name": "x", "repo": "a/b"}).status_code == 403
    page = c.get("/").text                                    # the waiting count for the tab's title, opt-in notice
    assert "function waitingCount()" in page and "🔔 Notify me" in page


def test_the_claude_code_plugin_names_only_tools_that_exist():
    """The plugin is text for another program to read. What can be checked here: its files parse, its version
    is this version, and every hub tool its commands and skill name is one the MCP server has."""
    import asyncio
    import json
    import re
    from pathlib import Path

    import agentcollab
    from agentcollab.mcp_server import build
    root = Path(agentcollab.__file__).parent.parent
    market = json.loads((root / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    assert market["name"] == "agentcollab" and market["owner"]["name"] and len(market["plugins"]) == 1
    entry = market["plugins"][0]
    plugin = root / entry["source"]
    manifest = json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["name"] == entry["name"] == "agentcollab"
    assert manifest["version"] == ".".join(agentcollab.__version__.split(".")[:2]) + ".0"
    server = json.loads((plugin / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["agentcollab"]
    assert (server["command"], server["args"]) == ("agentcollab", ["mcp"])
    assert server["env"]["AGENTCOLLAB_TOKEN"] == "${AGENTCOLLAB_TOKEN}"       # from the environment, never written down
    tools = {t.name for t in asyncio.run(build(None).list_tools())}
    texts = sorted(plugin.glob("commands/*.md")) + sorted(plugin.glob("skills/*/SKILL.md"))
    assert [p.stem for p in texts[:5]] == ["ask", "handoff", "inbox", "join", "next"] and len(texts) == 6
    for path in texts:
        text = path.read_text(encoding="utf-8")
        assert text.startswith("---\n") and "\ndescription: " in text.split("---")[1], path.name
        named = set(re.findall(r"`([a-z]+(?:_[a-z]+)*)`", text)) - {"approve", "changes"}    # two verdicts
        assert named and named <= tools, (path.name, sorted(named - tools))
    readme = (plugin / "README.md").read_text(encoding="utf-8")
    for path in texts[:5]:
        assert f"/agentcollab:{path.stem}" in readme


def test_copilot_and_qoder_presets():
    from agentcollab.roles import PRESET_RUNTIME
    from agentcollab.store import RUNTIMES
    from agentcollab.worker import PRESETS, edit_flags
    assert PRESETS["copilot"][:3] == ["copilot", "-p", "{prompt}"] and "--no-ask-user" in PRESETS["copilot"]
    assert edit_flags(PRESETS["copilot"]) == ["--allow-tool=write"]
    assert edit_flags([*PRESETS["copilot"], "--allow-tool=write, shell(npm:*)"]) == []       # the operator's own say
    assert edit_flags([*PRESETS["copilot"], "--allow-all-tools"]) == []
    assert PRESETS["qoder"][0] == "qodercli" and edit_flags(PRESETS["qoder"]) == ["--permission-mode", "accept_edits"]
    assert edit_flags([*PRESETS["qoder"], "--permission-mode", "default"]) == []
    assert set(PRESET_RUNTIME.values()) <= set(RUNTIMES)                    # every CLI is a runtime the hub knows
    assert RUNTIMES["copilot-cli"] == ("github", "terminal")
