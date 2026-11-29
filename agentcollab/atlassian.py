"""Small Jira and Confluence REST clients for the twin (see twin.py), for Atlassian Cloud and Data Center.

    JIRA_URL=https://your-domain.atlassian.net   JIRA_EMAIL=you@example.com   JIRA_TOKEN=<API token>     (Cloud)
    JIRA_URL=https://jira.example.com            JIRA_TOKEN=<personal access token>                      (Data Center)
    CONFLUENCE_URL / CONFLUENCE_EMAIL / CONFLUENCE_TOKEN default to the Jira values (Cloud: <JIRA_URL>/wiki)

Jira is spoken to through REST API v2 on both: issue text is Jira's own markup there (see to_wiki), and Cloud
keeps v2 next to v3.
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
        self._people: dict[str, str] = {}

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
            raw = self.call("GET", f"/api/v2/pages/{page_id}", params={"body-format": "storage"})
            return {**self._page(raw), "editor": self.person((raw.get("version") or {}).get("authorId") or "")}
        return self._page(self.call("GET", f"/rest/api/content/{page_id}", params={"expand": "body.storage,version"}))

    def person(self, account_id: str) -> str:
        """The name behind an account id: Cloud's page versions carry only the id. Empty when it cannot be had."""
        if account_id and account_id not in self._people:
            try:
                who = self.call("GET", "/rest/api/user", params={"accountId": account_id}) or {}
            except AtlassianError:
                return ""
            self._people[account_id] = str(who.get("displayName") or who.get("publicName") or "")
        return self._people.get(account_id, "")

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
_ITEM = re.compile(r"^(\s*)([-*]|\d+[.)])\s+(.*)$")
# fence names -> the code macro's language ids that Cloud and Data Center both know; anything else is shown plain
_LANGUAGES = {"python": "py", "py": "py", "bash": "bash", "sh": "bash", "shell": "bash", "javascript": "js",
              "js": "js", "java": "java", "sql": "sql", "xml": "xml", "html": "xml", "css": "css", "ruby": "ruby",
              "rb": "ruby", "php": "php", "perl": "perl", "c": "cpp", "cpp": "cpp", "c++": "cpp", "diff": "diff",
              "powershell": "powershell", "scala": "scala", "groovy": "groovy"}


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
    line = line.strip().removeprefix("|")
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def _code_macro(code: str, language: str) -> str:
    """A code block the way Confluence itself stores one (a <pre> is not kept as code by the Cloud editor)."""
    known = _LANGUAGES.get(language.strip().lower(), "")
    return ('<ac:structured-macro ac:name="code">'
            + (f'<ac:parameter ac:name="language">{known}</ac:parameter>' if known else "")
            + "<ac:plain-text-body><![CDATA[" + code.replace("]]>", "]]]]><![CDATA[>")
            + "]]></ac:plain-text-body></ac:structured-macro>")


def _lists(items: list[tuple[int, bool, str]]) -> str:
    """Bullet and numbered items (indent, numbered, text) as lists; a deeper indent nests under the item before."""
    def build(pos: int) -> tuple[str, int]:
        indent, numbered = items[pos][0], items[pos][1]
        tag, out = ("ol" if numbered else "ul"), []
        while pos < len(items) and items[pos][0] >= indent:
            if items[pos][0] > indent:
                inner, pos = build(pos)
                out[-1] = out[-1].removesuffix("</li>") + inner + "</li>"
            elif items[pos][1] != numbered:
                break                                      # the other kind of list starts here
            else:
                out.append(f"<li>{_inline(items[pos][2])}</li>")
                pos += 1
        return f"<{tag}>" + "".join(out) + f"</{tag}>", pos

    out, pos = [], 0
    while pos < len(items):
        part, pos = build(pos)
        out.append(part)
    return "".join(out)


def to_storage(text: str) -> str:
    """Markdown-ish document text as Confluence storage format. Covers headings, paragraphs, bullet and numbered
    lists (nested by indent), tables, fenced code, quotes, bold, inline code and links; everything else is kept
    as escaped text, so the result is always well-formed."""
    text = "".join(ch for ch in text if ch in "\n\t" or (ord(ch) >= 32 and not 0xD800 <= ord(ch) <= 0xDFFF
                                                         and ord(ch) not in (0xFFFE, 0xFFFF)))  # must be valid XML
    lines, out, i = text.replace("\r\n", "\n").split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if m := re.match(r"(`{3,})(.*)", stripped):
            j = i + 1
            while j < len(lines) and not re.fullmatch(m.group(1) + "`*", lines[j].strip()):
                j += 1
            out.append(_code_macro("\n".join(lines[i + 1:j]), m.group(2)))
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
        elif _ITEM.match(line):
            items = []
            while i < len(lines) and (mm := _ITEM.match(lines[i].expandtabs(4))):
                items.append((len(mm.group(1)), mm.group(2) not in ("-", "*"), mm.group(3)))
                i += 1
            out.append(_lists(items))
        elif stripped.startswith(">"):
            quoted = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quoted.append(lines[i].strip()[1:].removeprefix(" "))
                i += 1
            out.append(f"<blockquote>{to_storage(chr(10).join(quoted))}</blockquote>")
        elif not stripped:
            i += 1
        else:
            para = []
            while i < len(lines) and lines[i].strip() and not re.match(r"(#{1,6}\s|```|[-*]\s|\d+[.)]\s|\||>)",
                                                                      lines[i].strip()):
                para.append(_inline(lines[i].strip()))
                i += 1
            if not para:                      # a line that only looks like a block start (e.g. a lone "|")
                para.append(_inline(stripped))
                i += 1
            out.append("<p>" + "<br/>".join(para) + "</p>")
    return "".join(out)


class _Node:
    __slots__ = ("attrs", "kids", "tag")

    def __init__(self, tag: str, attrs=()) -> None:
        self.tag, self.attrs, self.kids = tag, {k: v or "" for k, v in attrs}, []

    def child(self, tag: str) -> _Node | None:
        return next((k for k in self.kids if isinstance(k, _Node) and k.tag == tag), None)

    def param(self, name: str) -> str:
        return next((_raw(k).strip() for k in self.kids if isinstance(k, _Node) and k.tag == "ac:parameter"
                     and k.attrs.get("ac:name") == name), "")


class _Tree(HTMLParser):
    VOID = {"br", "hr", "img", "col"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("root")
        self.open = [self.root]

    def handle_startendtag(self, tag, attrs):
        self.open[-1].kids.append(_Node(tag, attrs))

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs)
        self.open[-1].kids.append(node)
        if tag not in self.VOID:
            self.open.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.open) - 1, 0, -1):
            if self.open[i].tag == tag:
                del self.open[i:]
                return

    def handle_data(self, data):
        self.open[-1].kids.append(data)


_BLOCKS = {"p", "div", "ul", "ol", "table", "pre", "blockquote", "hr", "h1", "h2", "h3", "h4", "h5", "h6",
           "ac:task-list", "ac:rich-text-body", "ac:layout", "ac:layout-section", "ac:layout-cell"}
_UNSEEN = {"ac:parameter", "ac:task-id", "ac:task-uuid", "ac:task-status", "ac:placeholder", "ri:user", "colgroup",
           "style", "script"}          # settings and ids, not text


def _raw(node: _Node) -> str:
    return "".join(k if isinstance(k, str) else _raw(k) for k in node.kids)


def _tidy(text: str) -> str:
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)


def _is_block(node: _Node) -> bool:
    if node.tag == "ac:structured-macro":       # with a body it is a block (code, panel); without, a word (status)
        return node.child("ac:rich-text-body") is not None or node.child("ac:plain-text-body") is not None
    return node.tag in _BLOCKS


def _word(k: _Node | str) -> str:
    """One piece of running text."""
    if isinstance(k, str):
        return re.sub(r"\s+", " ", k)
    tag = k.tag
    if tag in _UNSEEN:
        return ""
    if tag == "br":
        return "\n"
    if tag in ("strong", "b"):
        inner = _words(k.kids).strip()
        return f"**{inner}**" if inner else ""
    if tag == "code":
        return f"`{_raw(k)}`" if _raw(k) else ""
    if tag == "a":
        inner, href = _words(k.kids).strip(), k.attrs.get("href", "")
        return f"[{inner}]({href})" if inner and href else inner or href
    if tag == "time":
        return k.attrs.get("datetime") or _words(k.kids)
    if tag == "ac:structured-macro":
        return k.param("title") if k.attrs.get("ac:name") == "status" else k.param("key")
    if tag == "ac:link":
        body, page, file = k.child("ac:plain-text-link-body") or k.child("ac:link-body"), k.child("ri:page"), \
            k.child("ri:attachment")
        return ((_words(body.kids).strip() if body else "") or (page.attrs.get("ri:content-title", "") if page else "")
                or (file.attrs.get("ri:filename", "") if file else ""))
    if tag == "ac:image":
        file, url = k.child("ri:attachment"), k.child("ri:url")
        name = (file.attrs.get("ri:filename", "") if file else "") or (url.attrs.get("ri:value", "") if url else "")
        return f"(image: {name})" if name else ""
    if tag == "ac:emoticon":
        return k.attrs.get("ac:emoji-fallback", "")
    if _is_block(k):
        return " " + _line([k]) + " "
    return _words(k.kids)


def _words(kids: list) -> str:
    return "".join(_word(k) for k in kids)


def _line(kids: list) -> str:
    """What a list item or a table cell holds, on one line (Confluence wraps their text in paragraphs)."""
    parts, run = [], []

    def flush() -> None:
        text = _tidy("".join(run)).replace("\n", " ")
        run.clear()
        if text:
            parts.append(text)

    for k in kids:
        if isinstance(k, _Node) and _is_block(k):
            flush()
            for block in _block(k):
                if block.startswith("```"):
                    block = "`" + " ".join(block.split("\n")[1:-1]) + "`"
                parts.append(block.replace("\n", " "))
        else:
            run.append(_word(k))
    flush()
    return " ".join(parts)


def _list_lines(node: _Node, depth: int) -> list[str]:
    lines, n = [], int(node.attrs.get("start") or 1) - 1 if (node.attrs.get("start") or "1").isdigit() else 0
    for item in node.kids:
        if not isinstance(item, _Node) or item.tag != "li":
            continue
        n += 1
        inner = [k for k in item.kids if isinstance(k, _Node) and k.tag in ("ul", "ol")]
        text = _line([k for k in item.kids if not (isinstance(k, _Node) and k.tag in ("ul", "ol"))])
        lines.append("  " * depth + ("- " if node.tag == "ul" else f"{n}. ") + text)
        for sub in inner:
            lines += _list_lines(sub, depth + 1)
    return lines


def _table(node: _Node) -> list[str]:
    rows = []
    for part in node.kids:
        if not isinstance(part, _Node):
            continue
        for row in [part] if part.tag == "tr" else part.kids if part.tag in ("thead", "tbody", "tfoot") else []:
            if isinstance(row, _Node) and row.tag == "tr":
                cells = [_line(c.kids).replace("|", "\\|") for c in row.kids
                         if isinstance(c, _Node) and c.tag in ("td", "th")]
                if cells:
                    rows.append(cells)
    if not rows:
        return []
    width = max(map(len, rows))

    def line(cells: list[str]) -> str:
        return "| " + " | ".join(cells + [""] * (width - len(cells))) + " |"
    return ["\n".join([line(rows[0]), line(["---"] * width)] + [line(r) for r in rows[1:]])]


def _fence(code: str, language: str) -> str:
    code, ticks = code.strip("\n"), "```"
    while ticks in code:
        ticks += "`"
    return f"{ticks}{language}\n{code}\n{ticks}"


def _block(k: _Node) -> list[str]:
    tag = k.tag
    if tag == "p":
        text = _tidy(_words(k.kids))
        return [text] if text else []
    if re.fullmatch(r"h[1-6]", tag):
        text = _tidy(_words(k.kids)).replace("\n", " ")
        return ["#" * int(tag[1]) + " " + text] if text else []
    if tag in ("ul", "ol"):
        lines = _list_lines(k, 0)
        return ["\n".join(lines)] if lines else []
    if tag == "table":
        return _table(k)
    if tag == "pre":
        return [_fence(_raw(k), "")]
    if tag == "hr":
        return ["---"]
    if tag == "blockquote":
        inner = "\n\n".join(_blocks(k))
        return ["\n".join(("> " + line).rstrip() for line in inner.split("\n"))] if inner else []
    if tag == "ac:task-list":
        tasks = []
        for task in k.kids:
            if isinstance(task, _Node) and task.tag == "ac:task":
                status, body = task.child("ac:task-status"), task.child("ac:task-body")
                done = status is not None and _raw(status).strip() == "complete"
                tasks.append(f"- [{'x' if done else ' '}] " + (_line(body.kids) if body else ""))
        return ["\n".join(tasks)] if tasks else []
    if tag == "ac:structured-macro":
        plain, rich, title = k.child("ac:plain-text-body"), k.child("ac:rich-text-body"), k.param("title")
        if plain is not None:                       # code and noformat: the text as it is
            return [_fence(_raw(plain), k.param("language"))]
        return ([f"**{title}**"] if title else []) + (_blocks(rich) if rich is not None else [])
    return _blocks(k)                               # div, layouts, a panel's body: what is inside them


def _blocks(node: _Node) -> list[str]:
    out, run = [], []

    def flush() -> None:
        text = _tidy("".join(run))
        run.clear()
        if text:
            out.append(text)

    for k in node.kids:
        if isinstance(k, _Node) and _is_block(k):
            flush()
            out += _block(k)
        else:
            run.append(_word(k))
    flush()
    return out


def from_storage(storage: str) -> str:
    """A Confluence page body (storage format) as document text: the Markdown that to_storage understands.
    Confluence rewrites what it is given (paragraphs inside list items and table cells, code blocks as macros,
    ids on everything), so this reads the structure, not the markup. Layouts, colours, mentions and most macros
    are dropped; their text is kept."""
    parser = _Tree()
    # code macros keep their text in CDATA sections, which the HTML parser would drop
    parser.feed(re.sub(r"<!\[CDATA\[(.*?)\]\]>", lambda m: html.escape(m.group(1)), storage or "", flags=re.S))
    parser.close()
    return "\n\n".join(_blocks(parser.root)).replace("\xa0", " ").strip() + "\n"


# ---------- task text (Markdown) <-> Jira's own markup ----------
# API v2 takes issue text and comments in Jira's markup and gives them back in it, on Cloud and on Data Center:
# sent as it is, Markdown shows its backticks, turns "# Title" into a numbered list and "[x](url)" into a broken
# link; read as it is, agents get {{code}} and h2. lines. The forms below are the ones a real Cloud site returns.
_CODE_LANGUAGES = {"python": "python", "py": "python", "bash": "bash", "sh": "bash", "shell": "bash",
                   "javascript": "javascript", "js": "javascript", "json": "json", "java": "java", "sql": "sql",
                   "xml": "xml", "html": "html", "yaml": "yaml", "yml": "yaml", "go": "go", "ruby": "ruby",
                   "rb": "ruby", "c": "c", "cpp": "c++", "c++": "c++", "css": "css", "php": "php", "perl": "perl",
                   "scala": "scala", "groovy": "groovy", "swift": "swift", "lua": "lua"}
_MD_INLINE = re.compile(r"`([^`\n]+)`|\*\*([^*\n]+)\*\*|\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_WIKI_INLINE = re.compile(r"\{\{(.+?)\}\}(?!\})"                                      # {{code}}
                          r"|\[([^\]|\n]+)\|((?:https?://|mailto:)[^\]|\s]+)(?:\|[^\]\n]*)?\]"   # [text|url]
                          r"|\[(https?://[^\]|\s]+)\]"                                # [url]
                          r"|(?<![\w*])\*(\S(?:[^*\n]*\S)?)\*(?![\w*])")              # *bold*
_WIKI_ITEM = re.compile(r"^([*#]+|-) (.*)$")


def _wiki_inline(text: str) -> str:
    def one(m: re.Match) -> str:
        code, bold, label, url = m.groups()
        return "{{" + code + "}}" if code is not None else f"*{bold}*" if bold is not None else f"[{label}|{url}]"
    return _MD_INLINE.sub(one, text)      # braces and brackets stay as they are: Jira writes them so itself


def to_wiki(text: str) -> str:
    """Markdown as Jira markup: headings, lists (nested by indent), tables, fenced code, quotes, rules, bold,
    inline code and links. Text without any of these comes out as it went in."""
    lines, out, i = (text or "").replace("\r\n", "\n").split("\n"), [], 0
    nest: list[tuple[int, str]] = []                 # the open list levels: (indent, "*" or "#")
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        item = _ITEM.match(line.expandtabs(4))
        if not item:
            nest.clear()
        if m := re.match(r"(`{3,})(.*)", stripped):
            j = i + 1
            while j < len(lines) and not re.fullmatch(m.group(1) + "`*", lines[j].strip()):
                j += 1
            known = _CODE_LANGUAGES.get(m.group(2).strip().lower())
            tag = f"{{code:{known}}}" if known else "{noformat}"       # a bare {code} is coloured as Java
            out.append(tag + "\n".join(lines[i + 1:j]) + tag.split(":")[0].rstrip("}") + "}")
            i = j + 1
        elif m := re.match(r"(#{1,6})\s+(.*)", stripped):
            out.append(f"h{len(m.group(1))}. {_wiki_inline(m.group(2).strip())}")
            i += 1
        elif (stripped.startswith("|") and i + 1 < len(lines)
              and re.fullmatch(r"\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?", lines[i + 1].strip())):
            out.append("||" + "||".join(_wiki_inline(c) or " " for c in _cells(stripped)) + "||")
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                out.append("|" + "|".join(_wiki_inline(c) or " " for c in _cells(lines[i])) + "|")
                i += 1
        elif re.fullmatch(r"-{3,}|\*{3,}|_{3,}", stripped):
            out.append("----")
            i += 1
        elif item:
            indent, mark = len(item.group(1)), "*" if item.group(2) in ("-", "*") else "#"
            while nest and nest[-1][0] > indent:
                nest.pop()
            if nest and nest[-1][0] == indent:
                nest[-1] = (indent, mark)
            else:
                nest.append((indent, mark))
            out.append("".join(c for _, c in nest) + " " + _wiki_inline(item.group(3)))
            i += 1
        elif stripped.startswith(">"):
            quoted = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quoted.append(lines[i].strip()[1:].removeprefix(" "))
                i += 1
            out.append("{quote}" + to_wiki("\n".join(quoted)) + "{quote}")
        else:
            out.append(_wiki_inline(line.rstrip()))
            i += 1
    return "\n".join(out)


def _md_inline(text: str) -> str:
    def one(m: re.Match) -> str:
        code, label, url, bare, bold = m.groups()
        if code is not None:
            return f"`{code}`"
        if label is not None:
            return url if label == url else f"[{label}]({url})"
        return bare if bare is not None else f"**{bold}**"
    return _WIKI_INLINE.sub(one, text)


def _wiki_cells(row: str) -> list[str]:
    """The cells of a |table|row|; a pipe inside {{code}} or a [link|url] does not end a cell."""
    row = row.strip()
    head = row.startswith("||")
    body = row.strip("|")
    parts = re.split(r"(\{\{.+?\}\}(?!\})|\[[^\]\n]*\])", body)
    cells, cell = [], ""
    for n, part in enumerate(parts):
        if n % 2:                                   # code or a link: all of it belongs to this cell
            cell += part
            continue
        pieces = part.split("||" if head else "|")
        cell += pieces[0]
        for piece in pieces[1:]:
            cells.append(cell)
            cell = piece
    cells.append(cell)
    return [_md_inline(c.strip()).replace("|", "\\|") for c in cells]


def from_wiki(text: str) -> str:
    """Jira markup as Markdown (the reverse of to_wiki, for what people write in Jira). Macros it does not know
    are left as they are."""
    kept: list[str] = []

    def keep(block: str) -> str:
        kept.append(block)
        return f"\n\n\x00{len(kept) - 1}\x00\n\n"

    def code(m: re.Match) -> str:
        settings = [p.strip() for p in (m.group(1) or "").split("|") if p.strip()]
        language = next((p.split("=", 1)[1] for p in settings if p.startswith("language=")),
                        next((p for p in settings if "=" not in p), ""))
        return keep(_fence(m.group(2), language))

    text = (text or "").replace("\r\n", "\n")
    # not {{code}}, which is the word "code" in monospace
    text = re.sub(r"(?<!\{)\{code(?::([^}\n]*))?\}(?!\})(.*?)(?<!\{)\{code\}(?!\})", code, text, flags=re.S)
    text = re.sub(r"(?<!\{)\{noformat\}(?!\})(.*?)(?<!\{)\{noformat\}(?!\})",
                  lambda m: keep(_fence(m.group(1), "")), text, flags=re.S)
    text = re.sub(r"(?<!\{)\{quote\}(?!\})(.*?)(?<!\{)\{quote\}(?!\})", lambda m: keep("\n".join(
        ("> " + line).rstrip() for line in from_wiki(m.group(1)).strip("\n").split("\n"))), text, flags=re.S)
    lines, out, i, counts = text.split("\n"), [], 0, {}
    while i < len(lines):
        line = lines[i]
        if m := re.fullmatch(r"\x00(\d+)\x00", line.strip()):
            out.append(kept[int(m.group(1))])
        elif m := re.match(r"h([1-6])\. (.*)", line):
            out.append("#" * int(m.group(1)) + " " + _md_inline(m.group(2)))
        elif re.fullmatch(r"-{4,}", line.strip()):
            out.append("---")
        elif m := re.match(r"bq\. (.*)", line):
            out.append("> " + _md_inline(m.group(1)))
        elif m := _WIKI_ITEM.match(line):
            marks = m.group(1)
            depth = len(marks)
            counts = {d: n for d, n in counts.items() if d <= depth}
            counts[depth] = counts.get(depth, 0) + 1
            indent = "".join("   " if c == "#" else "  " for c in marks[:-1])
            out.append(indent + (f"{counts[depth]}. " if marks[-1] == "#" else "- ") + _md_inline(m.group(2)))
            i += 1
            continue
        elif line.strip().startswith("|") and line.strip().endswith("|") and len(line.strip()) > 1:
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                rows.append(_wiki_cells(lines[i]))
                i += 1
            width = max(map(len, rows))
            rows = [r + [""] * (width - len(r)) for r in rows]
            out += ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
            out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
            counts = {}
            continue
        else:
            out.append(_md_inline(line))
        counts = {}
        i += 1
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip("\n")
