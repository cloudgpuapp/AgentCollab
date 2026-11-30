"""Project documents as agents read them. A BRD usually arrives as a PDF: its text has to be there."""

from agentcollab.extract import extract_text


def tiny_pdf(lines: list[str]) -> bytes:
    """A one-page PDF with these lines of text, built by hand (objects, then the table that says where they are)."""
    show = " ".join(f"({line}) Tj 0 -20 Td" for line in lines)
    stream = f"BT /F1 14 Tf 20 120 Td {show} ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 160] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, where = b"%PDF-1.4\n", []
    for n, body in enumerate(objects, 1):
        where.append(len(out))
        out += str(n).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 " + str(len(objects) + 1).encode() + b"\n0000000000 65535 f \n"
    out += b"".join(f"{w:010d} 00000 n \n".encode() for w in where)
    return out + (b"trailer\n<< /Size " + str(len(objects) + 1).encode() + b" /Root 1 0 R >>\nstartxref\n"
                  + str(xref).encode() + b"\n%%EOF\n")


def test_a_pdf_brd_is_read(admin, agent, tmp_path):
    pdf = tmp_path / "BRD.pdf"
    pdf.write_bytes(tiny_pdf(["R1 customers browse and buy", "R2 admins export orders as CSV", "NFR-1 300 RPS"]))
    doc = admin.add_artifact("BRD - Online shop", "brd", path=str(pdf))
    text = agent("qwen", "qwen-code").artifact_text(doc["id"])["text"]       # as a sub-agent reads it
    assert "--- Page 1 ---" in text and "R2 admins export orders as CSV" in text and "NFR-1 300 RPS" in text
    assert "pip install" not in text                        # the hub can read a PDF as it is installed


def test_what_has_no_text_says_so():
    assert extract_text("scan.pdf", tiny_pdf([])).strip() == "--- Page 1 ---"       # a page, nothing to read on it
    assert extract_text("broken.pdf", b"%PDF-1.4 not really").startswith("(could not extract text:")
    assert extract_text("old.doc", b"\xd0\xcf\x11\xe0\x00\x00binary") == "(binary .doc file: no text extracted)"
    assert extract_text("notes.md", b"# Kickoff\n- R1") == "# Kickoff\n- R1"
