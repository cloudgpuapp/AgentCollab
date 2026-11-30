"""Text extraction for project artifacts so agents can read them: BRDs, review docs, emails, notes, decks.

Dependency-free for docx/pptx/xlsx/eml/text (Office files are zip + XML; we pull text runs with regexes rather
than parsing untrusted XML). PDF uses pypdf (a scanned PDF is pictures: it has no text to read).
"""

from __future__ import annotations

import email
import email.policy
import html
import io
import re
import zipfile

MAX_TEXT = 400_000
TEXT_EXTS = ("md", "txt", "csv", "json", "yaml", "yml", "rst", "py", "sql", "xml", "")
_TAG = re.compile(r"<[^>]+>")


def _xml_runs(xml: str, tag: str) -> str:
    """Join the text of <tag>…</tag> runs, with paragraph breaks."""
    xml = re.sub(r"</(?:w|a):p>", "\n", xml)
    parts = re.findall(rf"<{tag}(?:\s[^>]*)?>(.*?)</{tag}>|(\n)", xml, flags=re.S)
    text = "".join(html.unescape(a) if a else b for a, b in parts)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _zip(data: bytes) -> zipfile.ZipFile:
    zf = zipfile.ZipFile(io.BytesIO(data))
    if sum(i.file_size for i in zf.infolist()) > 200_000_000:  # zip bomb guard
        raise ValueError("archive too large when uncompressed")
    return zf


def _docx(data: bytes) -> str:
    with _zip(data) as zf:
        return _xml_runs(zf.read("word/document.xml").decode("utf8", "replace"), "w:t")


def _pptx(data: bytes) -> str:
    with _zip(data) as zf:
        slides = sorted((n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.findall(r"\d+", n)[-1]))
        out = []
        for i, n in enumerate(slides, 1):
            out.append(f"--- Slide {i} ---\n" + _xml_runs(zf.read(n).decode("utf8", "replace"), "a:t"))
            notes = n.replace("slides/slide", "notesSlides/notesSlide")
            if notes in zf.namelist():
                out.append("Notes: " + _xml_runs(zf.read(notes).decode("utf8", "replace"), "a:t"))
        return "\n".join(out)


def _xlsx(data: bytes) -> str:
    with _zip(data) as zf:
        if "xl/sharedStrings.xml" not in zf.namelist():
            return ""
        return _xml_runs(zf.read("xl/sharedStrings.xml").decode("utf8", "replace"), "t").replace("\n", " | ")


def _eml(data: bytes) -> str:
    msg = email.message_from_bytes(data, policy=email.policy.default)
    head = "\n".join(f"{h}: {msg[h]}" for h in ("From", "To", "Cc", "Date", "Subject") if msg[h])
    body = msg.get_body(preferencelist=("plain", "html"))
    text = body.get_content() if body else ""
    if body and body.get_content_type() == "text/html":
        text = html.unescape(_TAG.sub(" ", text))
    atts = [p.get_filename() for p in msg.iter_attachments() if p.get_filename()]
    return f"{head}\n\n{text.strip()}" + (f"\n\nAttachments: {', '.join(atts)}" if atts else "")


def _pdf(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        return "(PDF text extraction needs `pip install pypdf`)"
    reader = PdfReader(io.BytesIO(data))
    return "\n\n".join(f"--- Page {i} ---\n{p.extract_text() or ''}" for i, p in enumerate(reader.pages, 1))


def extract_text(filename: str, data: bytes) -> str:
    """Best-effort plain text of a file, truncated to MAX_TEXT chars. Never raises."""
    ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
    try:
        if ext == "docx":
            text = _docx(data)
        elif ext == "pptx":
            text = _pptx(data)
        elif ext == "xlsx":
            text = _xlsx(data)
        elif ext == "eml":
            text = _eml(data)
        elif ext == "pdf":
            text = _pdf(data)
        elif ext in ("html", "htm"):
            text = html.unescape(_TAG.sub(" ", data.decode("utf8", "replace")))
        elif ext in TEXT_EXTS or b"\0" not in data[:4096]:
            text = data.decode("utf8", "replace")
        else:
            text = f"(binary .{ext} file: no text extracted)"
    except Exception as e:  # corrupt or unsupported file: say so instead of failing the upload
        text = f"(could not extract text: {e})"
    return text[:MAX_TEXT]
