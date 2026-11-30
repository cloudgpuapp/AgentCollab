"""The twin: the hub mirrors the delivery process into the systems a team already works in, and back.

    hub task (work, plan, doc, cherry-pick)  <->  Jira issue        status, milestones, comments, edits
    project document (approved version)      <->  Confluence page   edits made there return as proposals

It is a reconciler, not a stream of events: each pass compares what the hub holds with what each link last
pushed or saw (`links.synced`) and makes the calls that close the gap. So a crash, a restart or an Atlassian
outage loses nothing: the next pass simply still finds the gap. Rules that keep it safe:

- an issue is created at most once per task: the link is written first and the issue carries its marker label
- the hub never fights a person: a status someone set in Jira is not pushed back
- a human decides: issues that arrive as requirements go through the plan approval, and edits made in
  Confluence become proposed versions that wait for the same approval as an agent's edit
- nobody's page is overwritten by accident: an existing page with the same title is not adopted silently
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any

from .atlassian import AtlassianError, Confluence, Jira, category, from_storage, from_wiki, to_storage, to_wiki
from .store import Store, StoreError, slug

TASK_KINDS = ("work", "plan", "doc", "cherry-pick")       # reviews and fixes are activity on their parent's issue
FINAL = ("done", "merged", "failed")
PLAN_TYPES = ("epic", "story", "feature", "initiative")   # issue types that arrive as a requirement (plan first)
REVIEWING = ("mr_review", "review", "approved")           # work that waits for its reviewer or for the merge
REVIEW_STATUS = re.compile(r"review", re.I)               # a workflow's status for such work: "In Review"
PAGE_NOTE = "Published from AgentCollab"
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,19}$")
LABEL_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,60}$")
TYPE_RE = re.compile(r"^[\w .\-]{1,40}$")
SPACE_RE = re.compile(r"^~?[A-Za-z0-9_.\-]{1,200}$")


def desired_category(status: str) -> str:
    """The Jira status category that matches a hub task status."""
    return {"open": "new", "merged": "done", "done": "done"}.get(status, "indeterminate")


def check_config(new: dict, old: dict | None = None) -> dict:
    """Validate and normalise a workspace's twin settings. Values end up in JQL and URLs, so they are strict."""
    old, out = old or {}, {}
    j = new.get("jira") or {}
    if j.get("project"):
        project = str(j["project"]).strip().upper()
        if not KEY_RE.match(project):
            raise StoreError("twin.jira.project must be a Jira project key like APP")
        for k, default in (("issue_type", "Task"), ("requirement_type", "Story")):
            if not TYPE_RE.match(str(j.get(k, default))):
                raise StoreError(f"twin.jira.{k} must be an issue type name")
        label, import_label = str(j.get("label", "agentcollab")), str(j.get("import_label", "agent-ready"))
        if not LABEL_RE.match(label) or (import_label and not LABEL_RE.match(import_label)):
            raise StoreError("twin.jira labels may only contain letters, digits, '.', '_' and '-'")
        if j.get("import_as", "auto") not in ("auto", "task", "requirement"):
            raise StoreError("twin.jira.import_as must be auto, task or requirement")
        before = old.get("jira") or {}
        out["jira"] = {"project": project, "issue_type": str(j.get("issue_type", "Task")),
                       "requirement_type": str(j.get("requirement_type", "Story")), "label": label,
                       "import_label": import_label, "import_as": j.get("import_as", "auto"),
                       # tasks that were already finished before the twin was switched on stay out of Jira
                       "since": before.get("since") if before.get("project") == project else time.time()}
    c = new.get("confluence") or {}
    if c.get("space"):
        space, parent = str(c["space"]).strip(), str(c.get("parent") or "").strip()
        if not SPACE_RE.match(space):
            raise StoreError("twin.confluence.space must be a Confluence space key like ENG")
        if parent and not parent.isdigit():
            raise StoreError("twin.confluence.parent must be a page id (the number in the page's URL)")
        out["confluence"] = {"space": space, "parent": parent, "publish": bool(c.get("publish", True))}
    return out


def page_id_of(ref: str) -> str:
    """The page id in a Confluence page URL (…/pages/12345/Title or …?pageId=12345), or the id itself."""
    ref = str(ref).strip()
    m = re.search(r"/pages/(\d+)", ref) or re.search(r"pageId=(\d+)", ref) or re.fullmatch(r"(\d+)", ref)
    if not m:
        raise StoreError("give the Confluence page id or the page's URL")
    return m.group(1)


def _text(value: Any) -> str:
    """Issue text as Jira gives it (API v2 gives a string in Jira's markup; a rich-text document is flattened)."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get("text") or "\n".join(filter(None, (_text(c) for c in value.get("content") or [])))
    return ""


def _md(value: Any) -> str:
    """Issue text for the hub and its agents: Markdown."""
    return from_wiki(_text(value)).strip()


def _first_line(text: str | None, limit: int = 300) -> str:
    return (text or "").strip().split("\n")[0][:limit]


def _facts(t: dict) -> dict:
    return {"status": t["status"], "claimed_by": t["claimed_by"], "ci": t["ci_status"],
            "review": t["review_verdict"], "pr": t["pr_url"]}


def _digest(fields: dict) -> str:
    text = f"{fields.get('summary') or ''}\n{_text(fields.get('description'))}"
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class Twin:
    def __init__(self, store: Store, jira: Jira, confluence: Confluence, *, human: str,
                 say: Callable[..., Awaitable[dict]], task_changed: Callable[[dict], Awaitable[dict]],
                 save_version: Callable[..., Awaitable[dict]],
                 interval: float = 60, page_interval: float = 300, settle: float = 0.5, patience: float = 90):
        self.store, self.jira, self.confluence, self.human = store, jira, confluence, human
        self.say, self.task_changed, self.save_version = say, task_changed, save_version
        self.interval, self.page_interval, self.settle = interval, page_interval, settle
        self.patience = patience                 # after an unanswered create: wait this long before creating again
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.pull_now = True                     # look at the other side on the next pass (start, webhook, button)
        self.pulled: dict[str, float] = {}       # workspace -> when Jira was last asked what changed
        self.paged: dict[str, float] = {}        # workspace -> when Confluence pages were last compared
        self.last: dict[str, dict] = {}          # workspace -> summary of the last pass (for the UI)

    @property
    def enabled(self) -> bool:
        return self.jira.enabled or self.confluence.enabled

    def poke(self, pull: bool = False) -> None:
        """Something changed: run a pass soon. `pull` also asks Jira and Confluence what changed there."""
        self.pull_now = self.pull_now or pull
        self.wake.set()

    async def run(self) -> None:
        self.wake.set()                            # first pass right after the hub starts
        while True:
            try:
                await asyncio.wait_for(self.wake.wait(), self.interval)
                await asyncio.sleep(self.settle)   # let a burst of changes land in one comment
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            try:
                await self.sync()
            except Exception as exc:               # the loop must survive anything a pass can throw
                print(f"twin sync error: {exc!r}", flush=True)

    async def _io(self, fn: Callable, *args):
        return await asyncio.to_thread(fn, *args)  # HTTP off the event loop: a slow Jira must not stall the hub

    async def sync(self, workspace: str | None = None, pull: bool = False) -> dict:
        """One pass over every configured workspace (or one). Returns what it did, per workspace."""
        async with self.lock:
            pull, self.pull_now = pull or self.pull_now, False
            report = {}
            for ws in self.store.list_workspaces():
                if workspace and ws["name"] != workspace:
                    continue
                cfg, r = ws["twin"] or {}, {"created": 0, "updated": 0, "imported": 0, "errors": []}
                if self.jira.enabled and (cfg.get("jira") or {}).get("project"):
                    await self._guard(self._jira(ws, cfg["jira"], r, pull), r, "Jira")
                if self.confluence.enabled and (cfg.get("confluence") or {}).get("space"):
                    await self._guard(self._confluence(ws, cfg["confluence"], r, pull), r, "Confluence")
                if cfg:
                    self.last[ws["name"]] = {**r, "at": time.time()}
                    report[ws["name"]] = r
            return report

    @staticmethod
    async def _guard(work: Awaitable, r: dict, what: str) -> None:
        try:
            await work
        except AtlassianError as exc:
            r["errors"].append(str(exc))
        except StoreError as exc:
            r["errors"].append(f"{what}: {exc}")
        except Exception as exc:   # an unexpected answer from the other side must not stop the other workspaces
            r["errors"].append(f"{what}: unexpected {exc!r}")

    def _fail(self, link: dict, r: dict, exc: Exception) -> None:
        self.store.update_link(link["id"], error=str(exc)[:500])
        r["errors"].append(f"{link['kind']} {link['local_id']}: {exc}")

    # ------------------------------------------------------------------ Jira
    async def _jira(self, ws: dict, cfg: dict, r: dict, pull: bool) -> None:
        name = ws["name"]
        links = [x for x in self.store.list_links(name, "jira") if x["kind"] == "task"]
        for link in links:                                   # 1. creations that were cut short
            if link["remote_id"].startswith("pending:"):
                await self._create_issue(cfg, link, r, look_first=True)
        linked = {x["local_id"] for x in links}
        for t in self.store.list_tasks():                    # 2. tasks without an issue
            if t["workspace"] != name or t["kind"] not in TASK_KINDS or t["id"] in linked:
                continue
            if t["status"] in FINAL and t["created_at"] < (cfg.get("since") or 0):
                continue
            link = self.store.add_link("jira", "task", t["id"], "pending:" + secrets.token_hex(5), workspace=name)
            await self._create_issue(cfg, link, r)
        for link in self.store.list_links(name, "jira"):     # 3. hub -> Jira
            if link["kind"] == "task" and not link["remote_id"].startswith("pending:"):
                await self._push_issue(link, r)
        if pull or time.time() - self.pulled.get(name, 0) >= self.interval:   # 4. Jira -> hub
            await self._pull_issues(ws, cfg, r)

    async def _create_issue(self, cfg: dict, link: dict, r: dict, look_first: bool = False) -> None:
        t = self.store.get_task(link["local_id"])
        if not t:
            self.store.delete_link(link["id"])
            return
        marker = "ac-" + link["remote_id"].split(":", 1)[1]
        try:
            issue = None
            if look_first:   # a create whose answer never arrived may have gone through: find it by its marker
                found = await self._io(self.jira.search, f'project = "{cfg["project"]}" AND labels = "{marker}"', 2)
                issue = found[0] if found else None
            if issue is None and look_first and time.time() - link["updated_at"] < self.patience:
                return   # Jira's search can lag behind a create: give the first attempt time to show up
            if issue is None:
                kind = cfg["requirement_type"] if t["kind"] == "plan" else cfg["issue_type"]
                text = (f"{to_wiki(t['detail'] or '')}\n\n----\nAgentCollab task #{t['id']} ({t['kind']}) in room "
                        f"{t['room']}, created by {t['created_by']}.").strip()
                title, labels = t["title"].removeprefix("Plan: "), [cfg["label"], marker]
                for _ in range(3):
                    try:
                        issue = await self._io(self.jira.create_issue, cfg["project"], title, text, kind, labels)
                        break
                    except AtlassianError as exc:   # adapt to the project instead of failing on its set-up
                        if "issuetype" in str(exc) and kind != cfg["issue_type"]:
                            kind = cfg["issue_type"]            # no such requirement type here
                        elif "labels" in str(exc) and labels:
                            labels = []                         # labels are not on this project's create screen
                        else:
                            raise
                if issue is None:
                    raise AtlassianError("Jira refused the issue with and without labels and requirement type")
        except AtlassianError as exc:
            self._fail(link, r, exc)
            return
        key, url = issue["key"], self.jira.browse_url(issue["key"])
        self.store.update_link(link["id"], remote_id=key, url=url, error="", synced={
            "desired": "new", "remote": "new", "facts": {}, "own": [], "last_comment": 0, "text": ""})
        await self.task_changed(self.store.update_task(t["id"], jira_key=key, jira_url=url))
        r["created"] += 1
        parent = self.store.get_task(t["parent_id"]) if t["parent_id"] else None
        if parent and parent.get("jira_key"):
            try:
                await self._io(self.jira.relate, key, parent["jira_key"])
            except AtlassianError:
                pass   # a nicety: projects without the "Relates" link type still get the issue

    def _planned(self, t: dict) -> list[dict]:
        """The tasks a requirement's approved plan created."""
        return [c for c in self.store.list_tasks(parent_id=t["id"]) if c["kind"] in TASK_KINDS]

    def _wanted(self, t: dict) -> str:
        """The Jira status category a task should be in. A requirement's issue stays in progress until the work
        planned for it is finished: its approved plan is the start of the work, not the end."""
        if t["kind"] == "plan" and t["status"] == "done" and any(
                c["status"] not in ("done", "merged") for c in self._planned(t)):
            return "indeterminate"
        return desired_category(t["status"])

    def _milestones(self, t: dict, old: dict) -> list[str]:
        new, lines = _facts(t), []
        if new["claimed_by"] and new["claimed_by"] != old.get("claimed_by"):
            runtime = (self.store.get_agent(new["claimed_by"]) or {}).get("runtime")
            lines.append(f"Picked up by {new['claimed_by']}" + (f" ({runtime})" if runtime else "")
                         + (f" on branch {t['branch']}" if t["branch"] else ""))
        if new["pr"] and new["pr"] != old.get("pr"):
            lines.append(f"Pull request opened: {new['pr']}")
        if new["ci"] in ("success", "failure") and new["ci"] != old.get("ci"):
            lines.append("CI passed" if new["ci"] == "success"
                         else "CI failed" + (f": {t['ci_url']}" if t["ci_url"] else ""))
        if new["review"] and new["review"] != old.get("review"):
            lines.append("Review: approved" if new["review"] == "approve" else "Review: changes requested")
        if new["status"] != old.get("status"):
            why = _first_line(t["result"])
            if new["status"] == "merged":
                lines.append("Merged" + (f" as {t['merge_sha'][:10]}" if t["merge_sha"] else ""))
            elif new["status"] == "done" and t["kind"] == "plan" and self._planned(t):
                kids = self._planned(t)
                lines.append(f"Plan approved, {len(kids)} tasks: "
                             + ", ".join(c["jira_key"] or f"#{c['id']}" for c in kids))
            elif new["status"] == "done":
                lines.append("Done" + (f": {why}" if why else ""))
            elif new["status"] in ("failed", "blocked"):
                lines.append(f"{new['status'].capitalize()}: {why or 'needs a person'}")
            elif new["status"] == "open" and old.get("status") not in (None, "open"):
                lines.append("Back in the queue (released or reassigned)")
        return lines

    async def _push_issue(self, link: dict, r: dict) -> None:
        t = self.store.get_task(link["local_id"])
        if not t:
            return
        key, s = link["remote_id"], dict(link["synced"])
        lines, want = self._milestones(t, s.get("facts") or {}), self._wanted(t)
        stage = "review" if want == "indeterminate" and t["status"] in REVIEWING else "work"
        if t["kind"] == "plan" and want == "done" and s.get("desired") == "indeterminate" and not lines:
            lines.append("All the work planned for this is finished.")
        new_pr = bool(t["pr_url"]) and s.get("pr") != t["pr_url"]
        if not lines and not new_pr and want == s.get("desired") and stage == s.get("stage", "work"):
            return
        try:
            if new_pr:
                await self._io(self.jira.remote_link, key, t["pr_url"], f"Pull request #{t['pr_number']}")
                s["pr"] = t["pr_url"]
                self.store.update_link(link["id"], synced=s)
            if lines:
                c = await self._io(self.jira.comment, key,
                                   f"AgentCollab task #{t['id']}\n" + to_wiki("\n".join(lines)))
                s["own"], s["facts"] = ((s.get("own") or []) + [str(c["id"])])[-50:], _facts(t)
                self.store.update_link(link["id"], synced=s)
            wrote, placed = new_pr or bool(lines), False
            if want != s.get("desired"):
                s["problem"] = ""
                if s.get("remote") != want:
                    if await self._move(key, want, stage):
                        s["remote"], wrote, placed = want, True, True
                    else:   # not an outage, and retrying will not help: say so on the link until the status moves
                        s["problem"] = f"the Jira workflow offers no step to '{want}' from where {key} is now"
                s["desired"] = want
            if stage != s.get("stage", "work"):   # into review or back to work: the board's column for it
                if want == "indeterminate" and s.get("remote") == want and not placed:
                    wrote = await self._restage(key, stage) or wrote
                s["stage"] = stage
            self.store.update_link(link["id"], synced=s, error="")
            r["updated"] += wrote
        except AtlassianError as exc:
            self._fail(link, r, exc)

    @staticmethod
    def _for_review(step: dict) -> bool:
        return bool(REVIEW_STATUS.search((step.get("to") or {}).get("name") or ""))

    async def _restage(self, key: str, stage: str) -> bool:
        """Within "in progress": to the workflow's status for work under review and back to the one for work,
        where a workflow has both (a new Jira board does: In Progress, In Review). Any other workflow is left."""
        steps = [x for x in await self._io(self.jira.transitions, key)
                 if ((x.get("to") or {}).get("statusCategory") or {}).get("key") == "indeterminate"]
        fits = [x for x in steps if self._for_review(x) == (stage == "review")]
        if not fits:
            return False
        now = ((await self._io(self.jira.get_issue, key)).get("fields") or {}).get("status") or {}
        if bool(REVIEW_STATUS.search(now.get("name") or "")) == (stage == "review"):
            return False                                      # somebody put it there already
        await self._io(self.jira.transition, key, fits[0]["id"])
        return True

    async def _move(self, key: str, want: str, stage: str = "work") -> bool:
        """Take the workflow step(s) that land in the wanted status category."""
        stepped = False
        for _ in range(2):
            steps = await self._io(self.jira.transitions, key)

            def into(cat: str, steps=steps) -> list[dict]:
                found = [x for x in steps if ((x.get("to") or {}).get("statusCategory") or {}).get("key") == cat]
                return sorted(found, key=lambda x: self._for_review(x) != (stage == "review"))   # the fitting first
            if into(want):
                await self._io(self.jira.transition, key, into(want)[0]["id"])
                return True
            if want != "done" or stepped or not into("indeterminate"):
                return False
            await self._io(self.jira.transition, key, into("indeterminate")[0]["id"])   # To Do → In Progress → Done
            stepped = True
        return False

    async def _pull_issues(self, ws: dict, cfg: dict, r: dict) -> None:
        name, project = ws["name"], cfg["project"]
        if cfg["import_label"]:
            ready = await self._io(self.jira.search, f'project = "{project}" AND labels = "{cfg["import_label"]}" '
                                                     "AND statusCategory != Done ORDER BY created ASC", 50)
            for issue in ready:
                if not self.store.link_by_remote("jira", issue["key"]):
                    await self._import_issue(ws, cfg, issue, r)
        idle = time.time() - self.pulled.get(name, 0)
        minutes = min(7 * 24 * 60, int(idle / 60) + 5)   # after a restart: catch up on the last week
        changed = await self._io(self.jira.search, f'project = "{project}" AND updated >= "-{minutes}m" '
                                                   "ORDER BY updated ASC", 200)
        for issue in changed:
            link = self.store.link_by_remote("jira", issue["key"])
            if link and link["kind"] == "task" and (issue["fields"].get("updated") != link["synced"].get("updated")):
                try:
                    await self._refresh_issue(link, issue, r)
                except AtlassianError as exc:
                    self._fail(link, r, exc)
        self.pulled[name] = time.time()

    async def _import_issue(self, ws: dict, cfg: dict, issue: dict, r: dict) -> None:
        f, key, url, room = issue["fields"], issue["key"], self.jira.browse_url(issue["key"]), ws["name"]
        kind = ((f.get("issuetype") or {}).get("name") or "").lower()
        plan = cfg["import_as"] == "requirement" or (cfg["import_as"] == "auto" and kind in PLAN_TYPES)
        detail = f"{_md(f.get('description'))}\n\nJira: {key} ({url})".strip()
        history = await self._io(self.jira.comments, key)   # earlier comments are history, not new instructions
        if plan:
            t = self.store.create_task(room, f"Plan: {f['summary']}", detail, self.human, "any", requires=["plan"],
                                       workspace=ws["name"], kind="plan")
        else:
            t = self.store.create_task(room, f["summary"], detail, self.human, workspace=ws["name"])
        # task, key and link are written together (no await in between): a crash cannot leave half an import
        t = self.store.update_task(t["id"], jira_key=key, jira_url=url)
        link = self.store.add_link("jira", "task", t["id"], key, url, ws["name"], synced={
            "desired": self._wanted(t), "remote": category(issue), "facts": _facts(t), "own": [],
            "last_comment": max([int(c["id"]) for c in history if str(c["id"]).isdigit()] or [0]),
            "text": _digest(f), "updated": f.get("updated")})
        await self.task_changed(t)
        await self.say(room, f"📥 Jira {key} → " + (f"plan task #{t['id']} for a planner (a person approves the "
                                                    f"plan): " if plan else f"task #{t['id']}: ") + f["summary"])
        r["imported"] += 1
        try:
            c = await self._io(self.jira.comment, key, f"AgentCollab picked this up as task #{t['id']}"
                               + (": an agent drafts a plan and a person approves it before work starts."
                                  if plan else "."))
            s = dict(link["synced"])
            s["own"] = [str(c["id"])]
            self.store.update_link(link["id"], synced=s)
        except AtlassianError as exc:
            self._fail(link, r, exc)

    async def _refresh_issue(self, link: dict, issue: dict, r: dict) -> None:
        t = self.store.get_task(link["local_id"])
        if not t:
            return
        f, key, s, room = issue["fields"], link["remote_id"], dict(link["synced"]), t["room"]
        active, news = t["status"] not in FINAL, False
        whom = f" @{t['claimed_by']}" if t["claimed_by"] and active else ""
        person = f" @{self.human}"    # decisions go to the person, not to every agent in the room
        seen, own = int(s.get("last_comment") or 0), set(s.get("own") or [])
        for c in await self._io(self.jira.comments, key):          # what people wrote on the issue
            if not str(c["id"]).isdigit() or int(c["id"]) <= seen:
                continue
            seen = int(c["id"])
            if str(c["id"]) in own:
                continue
            who, body = (c.get("author") or {}).get("displayName") or "someone", _md(c.get("body"))
            await self.say(room, f"💬 Jira {key} (task #{t['id']}) · {who}: {body[:1500]}{whom}")
            self.store.note(t["id"], f"Jira comment by {who}: {body[:500]}")
            news = True
        s["last_comment"] = seen
        digest = _digest(f)
        news = news or (bool(s.get("text")) and digest != s["text"]) or category(issue) != s.get("remote")
        if s.get("text") and digest != s["text"]:                  # the issue itself was rewritten
            detail = f"{_md(f.get('description'))}\n\nJira: {key} ({link['url']})".strip()
            if t["status"] == "open":
                title = ("Plan: " if t["kind"] == "plan" else "") + (f.get("summary") or t["title"])
                t = await self.task_changed(self.store.update_task(t["id"], title=title, detail=detail))
                await self.say(room, f"✏️ Jira {key} was edited → task #{t['id']} updated")
            else:
                self.store.note(t["id"], f"Jira {key} was edited after work started. It now reads:\n{detail[:1500]}")
                await self.say(room, f"⚠️ Jira {key} was edited after work started on task #{t['id']}"
                                     f"{whom or person}: check the new text (it is in the task's notes)")
        s["text"] = digest
        cat = category(issue)
        if cat != s.get("remote"):                                 # someone moved it in Jira
            if cat == "done" and active:
                if t["pr_number"] and t["status"] in ("review", "approved", "changes_requested"):
                    await self.say(room, f"⚠️ Jira {key} was closed while PR #{t['pr_number']} of task #{t['id']} "
                                         f"is open{person}: merge the PR or close it")
                else:
                    t = await self.task_changed(self.store.update_task(
                        t["id"], status="done", result=f"Closed in Jira ({key})", lease_expires=None))
                    s["facts"], s["desired"] = _facts(t), "done"
                    await self.say(room, f"☑️ Jira {key} was closed → task #{t['id']} closed{whom}")
            elif cat != "done" and t["status"] in ("done", "merged"):
                await self.say(room, f"↩️ Jira {key} was reopened, but task #{t['id']} is finished here{person}: "
                                     "add a follow-up task if more work is needed")
            s["remote"] = cat
            if cat == s.get("desired"):
                s["problem"] = ""
        s["updated"] = f.get("updated")
        self.store.update_link(link["id"], synced=s, error="")
        r["updated"] += news

    async def link_issue(self, task_id: int, key: str) -> dict:
        """Tie an existing Jira issue to an existing task (a person asked for it)."""
        t = self.store.require_task(task_id)
        key = key.strip().upper()
        if not re.match(r"^[A-Z][A-Z0-9_]{1,19}-\d+$", key):
            raise StoreError("give the issue key, like APP-12")
        async with self.lock:   # not in the middle of a pass that may be creating an issue for this task
            if self.store.link_by_remote("jira", key) or self.store.get_link("jira", "task", task_id):
                raise StoreError("that task or issue is already linked", 409)
            try:
                issue = await self._io(self.jira.get_issue, key)
                history = await self._io(self.jira.comments, key)
            except AtlassianError as exc:
                raise StoreError(str(exc), 502) from exc
            url = self.jira.browse_url(key)
            self.store.add_link("jira", "task", task_id, key, url, t["workspace"], synced={
                "desired": "", "remote": category(issue), "facts": {}, "own": [], "text": _digest(issue["fields"]),
                "last_comment": max([int(c["id"]) for c in history if str(c["id"]).isdigit()] or [0]),
                "updated": issue["fields"].get("updated")})
            t = self.store.update_task(task_id, jira_key=key, jira_url=url)
        await self.task_changed(t)
        self.poke()
        return t

    # ------------------------------------------------------------------ Confluence
    def _page_body(self, art: dict, version: dict) -> str:
        note = (f"{PAGE_NOTE}: {art['kind'].upper()} “{art['name']}”, version {version['version']} by "
                f"{version['author']}. Changes made on this page go back to the hub as a proposal.")
        return f"<p><em>{html.escape(note, quote=False)}</em></p><hr/>" + to_storage(version["text"] or "")

    @staticmethod
    def _page_text(storage: str) -> str:
        text = from_storage(storage)
        first, _, rest = text.partition("\n")
        if not first.startswith(PAGE_NOTE):
            return text
        return rest.lstrip("\n").removeprefix("---").lstrip("\n")   # without the note and the rule under it

    async def _confluence(self, ws: dict, cfg: dict, r: dict, pull: bool) -> None:
        name = ws["name"]
        links = {x["local_id"]: x for x in self.store.list_links(name, "confluence") if x["kind"] == "artifact"}
        look = pull or time.time() - self.paged.get(name, 0) >= self.page_interval
        for art in self.store.list_artifacts(name):
            link = links.get(art["id"])
            try:
                if link and look:
                    link = await self._pull_page(art, link, r)
                current = art["current_version"]
                if not current or (link is None and not cfg["publish"]):
                    continue
                if link and link["synced"].get("version") == current:
                    continue
                await self._publish(cfg, art, link, r)
            except AtlassianError as exc:
                if link:
                    self._fail(link, r, exc)
                else:
                    r["errors"].append(f"document “{art['name']}”: {exc}")
        if look:
            self.paged[name] = time.time()

    async def _pull_page(self, art: dict, link: dict, r: dict) -> dict:
        """An edit made in Confluence becomes a proposed version: the same human approval as an agent's edit."""
        s = dict(link["synced"])
        page = await self._io(self.confluence.get_page, link["remote_id"])
        if page["version"] <= (s.get("page_version") or 0):
            return link
        text = self._page_text(page["body"])
        shown = None
        if art["current_version"]:
            shown = self._page_text(self._page_body(art, self.store.get_version(art["id"], art["current_version"])))
        if text.strip() != (shown or "").strip():          # a real change, not Confluence re-saving our markup
            who = page["editor"] or "someone"
            v = await self.save_version(
                self.store.require_artifact(art["id"]), f"{slug(art['name'])}-confluence.md", text.encode(),
                f"Edited in Confluence by {who} (page version {page['version']})",
                {"name": "confluence", "kind": "agent"}, None)
            s["imported"] = {**(s.get("imported") or {}), str(v["version"]): page["version"]}
            r["imported"] += 1
        s["page_version"] = page["version"]
        return self.store.update_link(link["id"], synced=s, error="")

    async def _publish(self, cfg: dict, art: dict, link: dict | None, r: dict) -> None:
        current = art["current_version"]
        version = self.store.get_version(art["id"], current)
        if link is None:
            existing = await self._io(self.confluence.find_page, cfg["space"], art["name"])
            if existing and PAGE_NOTE not in from_storage(existing["body"])[:400]:
                raise AtlassianError(f"space {cfg['space']} already has a page titled “{art['name']}” that the hub "
                                     "did not publish: import that page, or rename the document")
            if existing:   # ours, from a create whose answer never arrived
                link = self.store.add_link("confluence", "artifact", art["id"], existing["id"], existing["url"],
                                           art["workspace"], synced={"page_version": existing["version"]})
            else:
                page = await self._io(self.confluence.create_page, cfg["space"], art["name"],
                                      self._page_body(art, version), cfg["parent"] or None)
                self.store.add_link("confluence", "artifact", art["id"], page["id"], page["url"], art["workspace"],
                                    synced={"version": current, "page_version": page["version"], "imported": {}})
                r["created"] += 1
                return
        s = dict(link["synced"])
        if (s.get("imported") or {}).get(str(current)) == s.get("page_version"):
            s["version"] = current            # this version came from the page, and the page still shows it
            self.store.update_link(link["id"], synced=s, error="")
            return
        for attempt in (1, 2):
            try:
                page = await self._io(self.confluence.update_page, link["remote_id"], art["name"],
                                      self._page_body(art, version), (s.get("page_version") or 1) + 1,
                                      f"AgentCollab v{current}: {_first_line(version['summary'], 150)}")
                break
            except AtlassianError as exc:
                if "→ 409" not in str(exc) or attempt == 2:
                    raise
                # edited in Confluence since we last looked: keep that edit as a proposal, then publish over it
                s = dict((await self._pull_page(art, link, r))["synced"])
        s.update(version=current, page_version=page["version"])
        self.store.update_link(link["id"], synced=s, error="", url=page["url"] or link["url"])
        r["updated"] += 1

    async def import_page(self, workspace: str, ref: str, kind: str, by: str, artifact_id: int | None = None) -> dict:
        """Bring an existing Confluence page in as a project document; later edits flow both ways. With
        `artifact_id` the page is tied to that existing document instead: its text then arrives as a proposal."""
        page_id = page_id_of(ref)
        async with self.lock:
            if self.store.link_by_remote("confluence", page_id):
                raise StoreError("that page is already linked to a document", 409)
            if artifact_id is not None:
                art = self.store.require_artifact(artifact_id)
                if art["workspace"] != workspace:
                    raise StoreError("that document belongs to another project", 400)
                try:
                    page = await self._io(self.confluence.get_page, page_id)
                except AtlassianError as exc:
                    raise StoreError(str(exc), 502) from exc
                self.store.add_link("confluence", "artifact", art["id"], page_id, page["url"], workspace,
                                    synced={"version": art["current_version"], "page_version": 0})
                self.poke(pull=True)
                return art
            try:
                page = await self._io(self.confluence.get_page, page_id)
            except AtlassianError as exc:
                raise StoreError(str(exc), 502) from exc
            name = re.sub(r"[/\\]+", "-", page["title"]).strip().lstrip(".")[:200] or f"page-{page_id}"
            art = self.store.create_artifact(workspace, name, kind, by)
            # the link exists before the version does, so no pass can publish the document as a second page
            link = self.store.add_link("confluence", "artifact", art["id"], page_id, page["url"], workspace,
                                       synced={"page_version": page["version"]})
            v = await self.save_version(art, f"{slug(name)}-confluence.md", self._page_text(page["body"]).encode(),
                                        f"Imported from Confluence: {page['url']}",
                                        {"name": by, "kind": "human", "access": "lead"},    # a lead asked for it
                                        None)
            self.store.update_link(link["id"], synced={
                "version": v["version"], "page_version": page["version"],
                "imported": {str(v["version"]): page["version"]}})
        return self.store.get_artifact(art["id"])

    # ------------------------------------------------------------------ for the API and the UI
    def status(self, workspace: str) -> dict:
        ws = self.store.require_workspace(workspace)
        cfg, rows = ws["twin"] or {}, []
        for link in self.store.list_links(workspace):
            if link["kind"] == "task":
                t = self.store.get_task(link["local_id"]) or {}
                local, state = f"task #{link['local_id']}: {t.get('title', '(deleted)')}", t.get("status", "")
            else:
                a = self.store.get_artifact(link["local_id"], with_versions=False) or {}
                local, state = f"{a.get('kind', 'doc').upper()} “{a.get('name', '(deleted)')}”", (
                    f"v{a.get('current_version') or '-'}")
            rows.append({"system": link["system"], "local": local, "state": state, "kind": link["kind"],
                         "local_id": link["local_id"], "remote": link["remote_id"], "url": link["url"],
                         "error": link["error"] or link["synced"].get("problem") or "",
                         "updated_at": link["updated_at"],
                         "pending": link["remote_id"].startswith("pending:")})
        for t in self.store.list_tasks():
            if t["workspace"] == workspace and t["pr_url"]:
                rows.append({"system": "github", "local": f"task #{t['id']}: {t['title']}", "state": t["status"],
                             "kind": "task", "local_id": t["id"], "remote": f"PR #{t['pr_number']}",
                             "url": t["pr_url"], "error": "", "updated_at": t["updated_at"], "pending": False})
        return {"workspace": workspace, "config": cfg, "links": rows, "last": self.last.get(workspace),
                "jira": {"connected": self.jira.enabled, "site": self.jira.url if self.jira.enabled else ""},
                "confluence": {"connected": self.confluence.enabled,
                               "site": self.confluence.url if self.confluence.enabled else ""}}
