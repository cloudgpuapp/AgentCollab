"""In-memory stand-ins for the systems the hub talks to (used through httpx.MockTransport)."""

import base64
import json
import re
import uuid
import xml.etree.ElementTree as ET

import httpx

STATUS = {"new": "To Do", "indeterminate": "In Progress", "done": "Done"}
# the workflow of the Kanban project a new Jira Cloud site starts with: any status from any status
KANBAN = [("11", "To Do", "new"), ("21", "In Progress", "indeterminate"), ("31", "In Review", "indeterminate"),
          ("41", "Done", "done")]


def as_cloud_stores(storage: str) -> str:
    """What Confluence Cloud gives back for a page body: not what it was given. It keeps pages in its editor's
    format and writes the markup afresh (as a real site did in November 2026): a paragraph inside every list
    item and table cell, attributes on tables, lists and macros, its own spelling of empty elements."""
    s = re.sub(r"<(li|th|td)>(?!<p>)(.*?)(?=<ul>|<ol>|</\1>)", r"<\1><p>\2</p>", storage, flags=re.S)
    s = s.replace("<table>", '<table data-layout="default">').replace("<ol>", '<ol start="1">')
    s = s.replace("<hr/>", "<hr />").replace("<br/>", "<br />")
    return re.sub(r'<ac:structured-macro ac:name="([\w-]+)">', lambda m: (
        f'<ac:structured-macro ac:name="{m.group(1)}" ac:schema-version="1" ac:macro-id="{uuid.uuid4()}">'), s)


class FakeAtlassian:
    """Jira (REST v2) and Confluence. cloud=True: email + API token, /search/jql with page tokens, Confluence
    API v2 under /wiki. cloud=False (Data Center): bearer token, /search with offsets, /rest/api/content."""

    def __init__(self, cloud: bool = True, email: str = "bot@acme.test", token: str = "tok"):  # noqa: S107
        self.cloud, self.email, self.token = cloud, email, token
        self.issues: dict[str, dict] = {}
        self.comments: dict[str, list[dict]] = {}
        self.remote_links: dict[str, list[dict]] = {}
        self.issue_links: list[tuple[str, str]] = []
        self.pages: dict[str, dict] = {}
        self.spaces = {"ENG": "9001"}
        self.issue_types = {"Task", "Story", "Epic", "Bug"}
        self.labels_on_create_screen = True
        # workflow: from a status category, the transitions offered: (id, target category)
        self.workflow = {"new": [("11", "indeterminate"), ("31", "done")],
                         "indeterminate": [("21", "new"), ("31", "done")],
                         "done": [("11", "indeterminate")]}
        self.statuses: list[tuple[str, str, str]] = []   # set to KANBAN: named statuses, each reachable from all
        self.n = self.tick = 0
        self.cid, self.pid = 100, 5000
        self.down = False                 # every request answers 503
        self.lose_next_create = False     # the issue is created, but the answer never arrives
        self.edit_before_next_put = None  # (page id, storage, who): someone saves the page just before the hub does
        self.no_user_lookup = False       # Cloud: the account may not look up who an account id is
        self.writes: list[tuple[str, str]] = []
        self.auth_failures = 0

    # ----- what people do in the real tools -----
    def _touch(self, key: str) -> None:
        self.tick += 1
        self.issues[key]["fields"]["updated"] = f"2026-11-29T10:00:{self.tick:05d}.000+0000"

    def add_issue(self, summary: str, description: str = "", kind: str = "Task", labels=(), project: str = "APP",
                  status: str = "new") -> str:
        self.n += 1
        key = f"{project}-{self.n}"
        self.issues[key] = {"id": str(10000 + self.n), "key": key, "fields": {
            "summary": summary, "description": description or None, "issuetype": {"name": kind},
            "labels": list(labels), "project": {"key": project},
            "status": {"name": STATUS[status], "statusCategory": {"key": status}}}}
        self.comments[key] = []
        self._touch(key)
        return key

    def human_comment(self, key: str, text: str, who: str = "Asha") -> str:
        self.cid += 1
        self.comments[key].append({"id": str(self.cid), "body": text, "author": {"displayName": who}})
        self._touch(key)
        return str(self.cid)

    def human_move(self, key: str, status: str, name: str | None = None) -> None:
        self.issues[key]["fields"]["status"] = {"name": name or STATUS[status], "statusCategory": {"key": status}}
        self._touch(key)

    def status(self, key: str) -> str:
        return self.issues[key]["fields"]["status"]["name"]

    def human_edit(self, key: str, summary: str | None = None, description: str | None = None) -> None:
        f = self.issues[key]["fields"]
        f["summary"], f["description"] = summary or f["summary"], description or f["description"]
        self._touch(key)

    def category(self, key: str) -> str:
        return self.issues[key]["fields"]["status"]["statusCategory"]["key"]

    def bodies(self, key: str) -> list[str]:
        return [c["body"] for c in self.comments[key]]

    def add_page(self, title: str, storage: str, space: str = "ENG", parent: str | None = None,
                 who: str = "Asha") -> str:
        self.pid += 1
        self.pages[str(self.pid)] = {"id": str(self.pid), "title": title, "space": space, "parent": parent,
                                     "version": 1, "storage": storage, "by": who, "message": ""}
        return str(self.pid)

    def human_edit_page(self, page_id: str, storage: str, who: str = "Asha") -> None:
        p = self.pages[page_id]
        p.update(storage=storage, version=p["version"] + 1, by=who)

    # ----- the HTTP side -----
    def _page_json(self, p: dict) -> dict:
        if self.cloud:       # a version names its author by account id only
            return {"id": p["id"], "title": p["title"], "spaceId": self.spaces[p["space"]], "parentId": p["parent"],
                    "version": {"number": p["version"], "message": p["message"], "authorId": "id-of-" + p["by"]},
                    "body": {"storage": {"value": p["storage"], "representation": "storage"}},
                    "_links": {"webui": f"/spaces/{p['space']}/pages/{p['id']}/x",
                               "base": "https://acme.atlassian.net/wiki"}}
        return {"id": p["id"], "title": p["title"], "type": "page", "space": {"key": p["space"]},
                "version": {"number": p["version"], "by": {"displayName": p["by"]}},
                "body": {"storage": {"value": p["storage"], "representation": "storage"}},
                "_links": {"webui": f"/display/{p['space']}/{p['id']}", "base": "https://confluence.acme.test"}}

    def handler(self, req: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503, text="Service Unavailable")
        want = ("Basic " + base64.b64encode(f"{self.email}:{self.token}".encode()).decode() if self.cloud
                else f"Bearer {self.token}")
        if req.headers.get("authorization") != want:
            self.auth_failures += 1
            return httpx.Response(401, json={"errorMessages": ["You are not authenticated."]})
        m, path, q = req.method, req.url.path, dict(req.url.params)
        body = json.loads(req.content) if req.content else {}
        if m != "GET":
            self.writes.append((m, path))
        if path.startswith("/rest/api/2/"):
            return self._jira(m, path[len("/rest/api/2/"):], q, body)
        if self.cloud and path.startswith("/wiki/api/v2/"):
            return self._confluence_v2(m, path[len("/wiki/api/v2/"):], q, body)
        if self.cloud and path == "/wiki/rest/api/user" and m == "GET":
            if self.no_user_lookup:
                return httpx.Response(403, json={"message": "The user lookup is not permitted"})
            name = q.get("accountId", "").removeprefix("id-of-")
            return httpx.Response(200, json={"accountId": q.get("accountId"), "displayName": name, "publicName": name})
        if not self.cloud and path.startswith("/rest/api/content"):
            return self._confluence_v1(m, path[len("/rest/api/content"):].strip("/"), q, body)
        return httpx.Response(404, json={"errorMessages": [f"fake: no route {m} {path}"]})

    def _jira(self, m: str, path: str, q: dict, body: dict) -> httpx.Response:
        parts = path.split("/")
        if m == "POST" and path == "issue":
            f = body["fields"]
            if f["issuetype"]["name"] not in self.issue_types:
                return httpx.Response(400, json={"errorMessages": [], "errors": {
                    "issuetype": "Specify a valid issue type"}})
            if f.get("labels") and not self.labels_on_create_screen:
                return httpx.Response(400, json={"errorMessages": [], "errors": {
                    "labels": "Field 'labels' cannot be set. It is not on the appropriate screen, or unknown."}})
            key = self.add_issue(f["summary"], f.get("description") or "", f["issuetype"]["name"],
                                 f.get("labels") or [], f["project"]["key"])
            if self.lose_next_create:
                self.lose_next_create = False
                raise httpx.ReadTimeout("the answer never arrived")
            return httpx.Response(201, json={"id": self.issues[key]["id"], "key": key})
        if path in ("search", "search/jql"):
            if (path == "search/jql") != self.cloud:
                return httpx.Response(410 if self.cloud else 404, json={"errorMessages": ["no such search API here"]})
            found = self._search(q["jql"])
            size = int(q.get("maxResults", 50))
            start = int(q.get("nextPageToken") or q.get("startAt") or 0)
            fields = set(q.get("fields", "").split(","))
            page = [{"id": i["id"], "key": i["key"], "fields": {k: v for k, v in i["fields"].items() if k in fields}}
                    for i in found[start:start + size]]
            if self.cloud:
                more = {"nextPageToken": str(start + size)} if start + size < len(found) else {}
                return httpx.Response(200, json={"issues": page, **more})
            return httpx.Response(200, json={"issues": page, "startAt": start, "total": len(found)})
        if path == "issueLink" and m == "POST":
            self.issue_links.append((body["inwardIssue"]["key"], body["outwardIssue"]["key"]))
            return httpx.Response(201)
        if parts[0] == "issue" and len(parts) >= 2:
            key = parts[1]
            if key not in self.issues:
                return httpx.Response(404, json={"errorMessages": ["Issue does not exist"]})
            issue, rest = self.issues[key], "/".join(parts[2:])
            if rest == "" and m == "GET":
                return httpx.Response(200, json=issue)
            if rest == "transitions" and m == "GET" and self.statuses:
                return httpx.Response(200, json={"transitions": [
                    {"id": i, "name": name, "to": {"name": name, "statusCategory": {"key": c}}, "hasScreen": False}
                    for i, name, c in self.statuses]})
            if rest == "transitions" and m == "POST" and self.statuses:
                step = next((x for x in self.statuses if x[0] == body["transition"]["id"]), None)
                if not step:
                    return httpx.Response(400, json={"errorMessages": ["Transition is not valid"]})
                self.human_move(key, step[2], step[1])
                return httpx.Response(204)
            if rest == "transitions" and m == "GET":
                steps = self.workflow.get(self.category(key), [])
                return httpx.Response(200, json={"transitions": [
                    {"id": i, "name": STATUS[c], "to": {"name": STATUS[c], "statusCategory": {"key": c}}}
                    for i, c in steps]})
            if rest == "transitions" and m == "POST":
                target = dict(self.workflow.get(self.category(key), [])).get(body["transition"]["id"])
                if not target:
                    return httpx.Response(400, json={"errorMessages": ["Transition is not valid"]})
                self.human_move(key, target)
                return httpx.Response(204)
            if rest == "comment" and m == "POST":
                cid = self.human_comment(key, body["body"], who="AgentCollab Bot")
                return httpx.Response(201, json={"id": cid, "body": body["body"]})
            if rest == "comment" and m == "GET":
                start, size = int(q.get("startAt", 0)), int(q.get("maxResults", 50))
                return httpx.Response(200, json={"comments": self.comments[key][start:start + size],
                                                 "startAt": start, "total": len(self.comments[key])})
            if rest == "remotelink" and m == "POST":
                self.remote_links.setdefault(key, []).append(body["object"])
                return httpx.Response(201, json={"id": 1})
        return httpx.Response(404, json={"errorMessages": [f"fake: no Jira route {m} {path}"]})

    def _search(self, jql: str) -> list[dict]:
        import re
        out = list(self.issues.values())
        if m := re.search(r'project = "(\w+)"', jql):
            out = [i for i in out if i["fields"]["project"]["key"] == m.group(1)]
        if m := re.search(r'labels = "([\w.\-]+)"', jql):
            out = [i for i in out if m.group(1) in i["fields"]["labels"]]
        if "statusCategory != Done" in jql:
            out = [i for i in out if i["fields"]["status"]["statusCategory"]["key"] != "done"]
        assert re.sub(r'project = "\w+"|AND labels = "[\w.\-]+"|AND statusCategory != Done|AND updated >= "-\d+m"|'
                      r"ORDER BY \w+ ASC", "", jql).strip() == "", f"JQL the fake does not understand: {jql}"
        return out

    def _write_page(self, page_id: str | None, title: str, storage: str, number: int | None, message: str,
                    space: str | None = None, parent: str | None = None) -> httpx.Response:
        try:
            ET.fromstring(f"<r xmlns:ac='a' xmlns:ri='r'>{storage}</r>")   # noqa: S314 (refuse malformed storage)
        except ET.ParseError as exc:
            return httpx.Response(400, json={"message": f"Error parsing xhtml: {exc}"})
        if self.cloud:
            storage = as_cloud_stores(storage)
        if page_id is None:
            if any(p["title"] == title and p["space"] == space for p in self.pages.values()):
                return httpx.Response(400, json={"message": "A page with this title already exists"})
            page_id = self.add_page(title, storage, space, parent, who="AgentCollab Bot")
            return httpx.Response(200, json=self._page_json(self.pages[page_id]))
        if self.edit_before_next_put and self.edit_before_next_put[0] == page_id:
            _, new, who = self.edit_before_next_put
            self.edit_before_next_put = None
            self.human_edit_page(page_id, new, who)
        p = self.pages[page_id]
        if number != p["version"] + 1:
            return httpx.Response(409, json={"message": f"Version must be incremented on update. Current version "
                                                         f"is: {p['version']}"})
        p.update(title=title, storage=storage, version=number, by="AgentCollab Bot", message=message)
        return httpx.Response(200, json=self._page_json(p))

    def _confluence_v2(self, m: str, path: str, q: dict, body: dict) -> httpx.Response:
        if path == "spaces":
            return httpx.Response(200, json={"results": [{"id": i, "key": k} for k, i in self.spaces.items()
                                                         if k == q.get("keys")]})
        space_of = {i: k for k, i in self.spaces.items()}
        if path == "pages" and m == "GET":
            found = [p for p in self.pages.values()
                     if p["title"] == q.get("title") and self.spaces[p["space"]] == q.get("space-id")]
            return httpx.Response(200, json={"results": [self._page_json(p) for p in found]})
        if path == "pages" and m == "POST":
            return self._write_page(None, body["title"], body["body"]["value"], None, "",
                                    space_of[body["spaceId"]], body.get("parentId"))
        page_id = path.removeprefix("pages/")
        if page_id not in self.pages:
            return httpx.Response(404, json={"errors": [{"status": 404, "title": "Page not found"}]})
        if m == "GET":
            return httpx.Response(200, json=self._page_json(self.pages[page_id]))
        return self._write_page(page_id, body["title"], body["body"]["value"], body["version"]["number"],
                                body["version"].get("message", ""))

    def _confluence_v1(self, m: str, page_id: str, q: dict, body: dict) -> httpx.Response:
        if not page_id and m == "GET":
            found = [p for p in self.pages.values() if p["title"] == q.get("title") and p["space"] == q.get("spaceKey")]
            return httpx.Response(200, json={"results": [self._page_json(p) for p in found]})
        if not page_id and m == "POST":
            parent = (body.get("ancestors") or [{}])[0].get("id")
            return self._write_page(None, body["title"], body["body"]["storage"]["value"], None, "",
                                    body["space"]["key"], parent)
        if page_id not in self.pages:
            return httpx.Response(404, json={"message": "No content found"})
        if m == "GET":
            return httpx.Response(200, json=self._page_json(self.pages[page_id]))
        return self._write_page(page_id, body["title"], body["body"]["storage"]["value"], body["version"]["number"],
                                body["version"].get("message", ""))
