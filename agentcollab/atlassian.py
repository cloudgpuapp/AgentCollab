"""Small Jira and Confluence REST clients for the twin (see twin.py), for Atlassian Cloud and Data Center.

    JIRA_URL=https://your-domain.atlassian.net   JIRA_EMAIL=you@example.com   JIRA_TOKEN=<API token>     (Cloud)
    JIRA_URL=https://jira.example.com            JIRA_TOKEN=<personal access token>                      (Data Center)
    CONFLUENCE_URL / CONFLUENCE_EMAIL / CONFLUENCE_TOKEN default to the Jira values (Cloud: <JIRA_URL>/wiki)

Jira is spoken to through REST API v2 on both: issue text is plain text there, and Cloud keeps v2 next to v3.
The two differ in sign-in (email + API token, or a bearer token), in search (`/search/jql` with page tokens on
Cloud, `/search` with offsets on Data Center) and in the Confluence API (v2 on Cloud, `/rest/api/content` on
Data Center). The hub holds these credentials; agents never see them.
"""

from __future__ import annotations

import base64
import html
import os
import re
from html.parser import HTMLParser
from urllib.parse import urlparse

import httpx


class AtlassianError(Exception):
    pass


def _env(*names: str) -> str:
    return next((os.environ[n] for n in names if os.environ.get(n)), "")


class _Client:
    system = "Atlassian"

    def __init__(self, url: str, email: str, token: str, transport: httpx.BaseTransport | None = None):
        self.url, self.email, self.token = url.rstrip("/"), email, token
        self.cloud = bool(email) or (urlparse(self.url).hostname or "").endswith(".atlassian.net")
        self.enabled = bool(self.url and self.token)
        headers = {"Accept": "application/json", "User-Agent": "agentcollab"}
        if self.token:
            headers["Authorization"] = ("Basic " + base64.b64encode(f"{email}:{token}".encode()).decode()
                                        if email else f"Bearer {token}")
        kw: dict = {"base_url": self.url or "http://unset.invalid", "timeout": 20, "headers": headers}
        if transport is not None:
            kw["transport"] = transport
        self.http = httpx.Client(**kw)

    def call(self, method: str, path: str, **kw):
        try:
            r = self.http.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise AtlassianError(f"{self.system} unreachable ({type(exc).__name__})") from exc
        if r.status_code >= 400:
            why = _why(r)
            raise AtlassianError(f"{self.system} {method} {path.split('?')[0]} → {r.status_code}"
                                 + (f": {why[:300]}" if why else ""))
        return r.json() if r.content else None


def _why(r: httpx.Response) -> str:
    """The reason in an Atlassian error body (Jira and Confluence each have their own shapes)."""
    try:
        p = r.json()
    except ValueError:
        return ""
    if not isinstance(p, dict):
        return ""
    parts = [str(x) for x in p.get("errorMessages") or []]
    errors = p.get("errors")
    if isinstance(errors, dict):
        parts += [f"{k}: {v}" for k, v in errors.items()]
    elif isinstance(errors, list):
        parts += [str(e.get("title") or e.get("detail") or e) if isinstance(e, dict) else str(e) for e in errors]
    return "; ".join(parts) or str(p.get("message") or p.get("title") or "")


class Jira(_Client):
    system = "Jira"
    FIELDS = "summary,description,status,issuetype,labels,updated"

    def __init__(self, url: str | None = None, email: str | None = None, token: str | None = None,
                 transport: httpx.BaseTransport | None = None):
        url = re.sub(r"/rest/api/(2|3|latest)/?$", "", (url if url is not None else _env("JIRA_URL")).rstrip("/"))
        super().__init__(url, email if email is not None else _env("JIRA_EMAIL"),
                         token if token is not None else _env("JIRA_TOKEN", "JIRA_API_TOKEN"), transport)

    def browse_url(self, key: str) -> str:
        return f"{self.url}/browse/{key}"

    def create_issue(self, project: str, summary: str, description: str, issue_type: str = "Task",
                     labels: list[str] | None = None) -> dict:
        fields = {"project": {"key": project}, "summary": summary[:250], "description": description[:30000],
                  "issuetype": {"name": issue_type}, "labels": labels or []}
        return self.call("POST", "/rest/api/2/issue", json={"fields": fields})

    def get_issue(self, key: str) -> dict:
        return self.call("GET", f"/rest/api/2/issue/{key}", params={"fields": self.FIELDS})

    def search(self, jql: str, limit: int = 100) -> list[dict]:
        """Issues matching the JQL, oldest page first, at most `limit`."""
        out: list[dict] = []
        token, start = None, 0
        while len(out) < limit:
            params = {"jql": jql, "fields": self.FIELDS, "maxResults": min(50, limit - len(out))}
            if self.cloud:
                if token:
                    params["nextPageToken"] = token
                page = self.call("GET", "/rest/api/2/search/jql", params=params)
            else:
                params["startAt"] = start
                page = self.call("GET", "/rest/api/2/search", params=params)
            issues = page.get("issues") or []
            out += issues
            token, start = page.get("nextPageToken"), start + len(issues)
            if not issues or (self.cloud and not token) or (not self.cloud and start >= page.get("total", 0)):
                break
        return out[:limit]

    def transitions(self, key: str) -> list[dict]:
        return self.call("GET", f"/rest/api/2/issue/{key}/transitions").get("transitions") or []

    def transition(self, key: str, transition_id: str) -> None:
        self.call("POST", f"/rest/api/2/issue/{key}/transitions", json={"transition": {"id": transition_id}})

    def comment(self, key: str, text: str) -> dict:
        return self.call("POST", f"/rest/api/2/issue/{key}/comment", json={"body": text[:30000]})

    def comments(self, key: str) -> list[dict]:
        out: list[dict] = []
        while True:
            page = self.call("GET", f"/rest/api/2/issue/{key}/comment", params={"startAt": len(out), "maxResults": 100})
            got = page.get("comments") or []
            out += got
            if not got or len(out) >= page.get("total", 0):
                return out

    def remote_link(self, key: str, url: str, title: str) -> None:
        self.call("POST", f"/rest/api/2/issue/{key}/remotelink", json={"object": {"url": url, "title": title}})

    def relate(self, key: str, other: str) -> None:
        self.call("POST", "/rest/api/2/issueLink", json={"type": {"name": "Relates"}, "inwardIssue": {"key": key},
                                                         "outwardIssue": {"key": other}})


def category(issue: dict) -> str:
    """Jira's status category of an issue: new (to do), indeterminate (in progress) or done."""
    return ((((issue.get("fields") or {}).get("status") or {}).get("statusCategory") or {}).get("key") or "new")


class Confluence(_Client):
    system = "Confluence"

    def __init__(self, url: str | None = None, email: str | None = None, token: str | None = None,
                 transport: httpx.BaseTransport | None = None):
        if url is None:
            url = _env("CONFLUENCE_URL")
            jira = re.sub(r"/rest/api/(2|3|latest)/?$", "", _env("JIRA_URL").rstrip("/"))
            if not url and (urlparse(jira).hostname or "").endswith(".atlassian.net"):
                url = jira + "/wiki"          # one Cloud site serves both
        parsed = urlparse(url)
        if (parsed.hostname or "").endswith(".atlassian.net") and not parsed.path.rstrip("/").endswith("/wiki"):
            url = url.rstrip("/") + "/wiki"
        super().__init__(url, email if email is not None else _env("CONFLUENCE_EMAIL", "JIRA_EMAIL"),
                         token if token is not None else _env("CONFLUENCE_TOKEN", "JIRA_TOKEN", "JIRA_API_TOKEN"),
                         transport)
        self._spaces: dict[str, str] = {}

    def _page(self, p: dict) -> dict:
        links = p.get("_links") or {}
        version = p.get("version") or {}
        return {"id": str(p["id"]), "title": p.get("title", ""), "version": int(version.get("number") or 1),
                "body": (((p.get("body") or {}).get("storage") or {}).get("value")) or "",
                "editor": ((version.get("by") or {}).get("displayName")) or "",
                "url": (links.get("base") or self.url) + (links.get("webui") or "")}

    def space_id(self, key: str) -> str:
        if key not in self._spaces:
            found = self.call("GET", "/api/v2/spaces", params={"keys": key}).get("results") or []
            if not found:
                raise AtlassianError(f"Confluence has no space {key!r} (or this account cannot see it)")
            self._spaces[key] = str(found[0]["id"])
        return self._spaces[key]

    def get_page(self, page_id: str) -> dict:
        if self.cloud:
            return self._page(self.call("GET", f"/api/v2/pages/{page_id}", params={"body-format": "storage"}))
        return self._page(self.call("GET", f"/rest/api/content/{page_id}", params={"expand": "body.storage,version"}))

    def find_page(self, space: str, title: str) -> dict | None:
        if self.cloud:
            found = self.call("GET", "/api/v2/pages", params={"space-id": self.space_id(space), "title": title,
                                                              "body-format": "storage"}).get("results") or []
        else:
            params = {"spaceKey": space, "title": title, "type": "page", "expand": "body.storage,version"}
            found = self.call("GET", "/rest/api/content", params=params).get("results") or []
        return self._page(found[0]) if found else None

    def create_page(self, space: str, title: str, storage: str, parent: str | None = None) -> dict:
        if self.cloud:
            body = {"spaceId": self.space_id(space), "status": "current", "title": title,
                    "body": {"representation": "storage", "value": storage}}
            if parent:
                body["parentId"] = str(parent)
            return self._page(self.call("POST", "/api/v2/pages", json=body))
        body = {"type": "page", "title": title, "space": {"key": space},
                "body": {"storage": {"value": storage, "representation": "storage"}}}
        if parent:
            body["ancestors"] = [{"id": str(parent)}]
        return self._page(self.call("POST", "/rest/api/content", json=body))

    def update_page(self, page_id: str, title: str, storage: str, version: int, message: str = "") -> dict:
        """Write the page as version `version` (the current number + 1); Confluence refuses a stale number."""
        if self.cloud:
            body = {"id": str(page_id), "status": "current", "title": title,
                    "body": {"representation": "storage", "value": storage},
                    "version": {"number": version, "message": message[:200]}}
            return self._page(self.call("PUT", f"/api/v2/pages/{page_id}", json=body))
        body = {"type": "page", "title": title, "version": {"number": version, "message": message[:200]},
                "body": {"storage": {"value": storage, "representation": "storage"}}}
        return self._page(self.call("PUT", f"/rest/api/content/{page_id}", json=body))


# ---------- document text <-> Confluence storage format (XHTML) ----------
_INLINE = re.compile(r"`([^`\n]+)`|\*\*([^*\n]+)\*\*|\[([^\]\n]+)\]\((https?://[^\s)]+)\)")


def _inline(text: str) -> str:
    out, pos = [], 0
    for m in _INLINE.finditer(text):
        out.append(html.escape(text[pos:m.start()], quote=False))
        if m.group(1) is not None:
            out.append(f"<code>{html.escape(m.group(1), quote=False)}</code>")
        elif m.group(2) is not None:
            out.append(f"<strong>{html.escape(m.group(2), quote=False)}</strong>")
        else:
            out.append(f'<a href="{html.escape(m.group(4))}">{html.escape(m.group(3), quote=False)}</a>')
        pos = m.end()
    out.append(html.escape(text[pos:], quote=False))
    return "".join(out)


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def to_storage(text: str) -> str:
    """Markdown-ish document text as Confluence storage format. Covers headings, paragraphs, bullet and numbered
    lists, tables, fenced code, bold, inline code and links; everything else is kept as escaped text, so the
    result is always well-formed."""
    text = "".join(ch for ch in text if ch in "\n\t" or (ord(ch) >= 32 and not 0xD800 <= ord(ch) <= 0xDFFF
                                                         and ord(ch) not in (0xFFFE, 0xFFFF)))  # must be valid XML
    lines, out, i = text.replace("\r\n", "\n").split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if stripped.startswith("```"):
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            out.append("<pre>" + html.escape("\n".join(lines[i + 1:j]), quote=False) + "</pre>")
            i = j + 1
        elif m := re.match(r"(#{1,6})\s+(.*)", stripped):
            out.append(f"<h{len(m.group(1))}>{_inline(m.group(2).strip())}</h{len(m.group(1))}>")
            i += 1
        elif (stripped.startswith("|") and i + 1 < len(lines)
              and re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", lines[i + 1].strip())):
            rows = ["<tr>" + "".join(f"<th>{_inline(c)}</th>" for c in _cells(stripped)) + "</tr>"]
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in _cells(lines[i])) + "</tr>")
                i += 1
            out.append("<table><tbody>" + "".join(rows) + "</tbody></table>")
        elif re.fullmatch(r"-{3,}|\*{3,}|_{3,}", stripped):
            out.append("<hr/>")
            i += 1
        elif m := re.match(r"([-*]|\d+[.)])\s+", stripped):
            tag, item = ("ul", r"[-*]\s+(.*)") if m.group(1) in "-*" else ("ol", r"\d+[.)]\s+(.*)")
            items = []
            while i < len(lines) and (mm := re.match(item, lines[i].strip())):
                items.append(f"<li>{_inline(mm.group(1))}</li>")
                i += 1
            out.append(f"<{tag}>" + "".join(items) + f"</{tag}>")
        elif not stripped:
            i += 1
        else:
            para = []
            while i < len(lines) and lines[i].strip() and not re.match(r"(#{1,6}\s|```|[-*]\s|\d+[.)]\s|\|)",
                                                                      lines[i].strip()):
                para.append(_inline(lines[i].strip()))
                i += 1
            if not para:                      # a line that only looks like a block start (e.g. a lone "|")
                para.append(_inline(stripped))
                i += 1
            out.append("<p>" + "<br/>".join(para) + "</p>")
    return "".join(out)


class _StorageText(HTMLParser):
    BLOCK = {"p", "div", "tr", "table", "ul", "ol", "pre", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}
    VOID = {"br", "hr", "img", "col"}
    HIDDEN = {"ac:parameter", "ri:attachment", "ri:page", "ri:user", "ri:space", "ri:url"}  # settings, not text

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.lists: list[list] = []
        self.hrefs: list[str] = []

    def handle_startendtag(self, tag, attrs):
        if tag == "br" and not self.skip:
            self.out.append("\n")

    def handle_starttag(self, tag, attrs):
        if tag in self.VOID:
            self.handle_startendtag(tag, attrs)
        elif self.skip or tag in self.HIDDEN:
            self.skip += 1
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.out.append("\n\n" + "#" * int(tag[1]) + " ")
        elif tag in ("ul", "ol"):
            self.lists.append([tag, 0])
            self.out.append("\n")
        elif tag == "li":
            kind = self.lists[-1] if self.lists else ["ul", 0]
            kind[1] += 1
            self.out.append("\n" + ("- " if kind[0] == "ul" else f"{kind[1]}. "))
        elif tag in ("td", "th"):
            self.out.append(" | ")
        elif tag in self.BLOCK:
            self.out.append("\n\n" if tag != "tr" else "\n")
        elif tag in ("strong", "b"):
            self.out.append("**")
        elif tag == "code":
            self.out.append("`")
        elif tag == "a":
            self.hrefs.append(dict(attrs).get("href") or "")
            self.out.append("[" if self.hrefs[-1] else "")

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        if self.skip:
            self.skip -= 1
        elif tag in ("ul", "ol") and self.lists:
            self.lists.pop()
            self.out.append("\n")
        elif tag in ("strong", "b"):
            self.out.append("**")
        elif tag == "code":
            self.out.append("`")
        elif tag == "a" and self.hrefs:
            href = self.hrefs.pop()
            self.out.append(f"]({href})" if href else "")
        elif tag == "tr":
            self.out.append(" |")
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.out.append(data)


def from_storage(storage: str) -> str:
    """Readable text of a Confluence page body (storage format). Formatting beyond headings, lists, tables and
    emphasis is dropped, so this is for reading and diffing, not for writing the page back."""
    parser = _StorageText()
    # code macros keep their text in CDATA sections, which the HTML parser would drop
    parser.feed(re.sub(r"<!\[CDATA\[(.*?)\]\]>", lambda m: html.escape(m.group(1)), storage or "", flags=re.S))
    parser.close()
    text = "".join(parser.out).replace("\xa0", " ")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"
