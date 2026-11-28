import csv
import io
import json
import socket
import struct
import sys
import zipfile
import zlib

import pytest
from openpyxl import Workbook

from markitdown.__main__ import main
from markitdown._local_batch import main as batch
from markitdown._local_formats import NeedsReview, local_markdown


def _zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_public_cli_preview_does_not_fetch_or_write(tmp_path, monkeypatch, capsys):
    def offline(*args, **kwargs):
        pytest.fail("A local batch attempted to open a socket.")

    monkeypatch.setattr(socket, "socket", offline)
    html = tmp_path / "page.html"
    html.write_text("<html><body><h1>Saved content</h1></body></html>")
    monkeypatch.setattr(
        sys, "argv", ["markitdown-gc", "--local-only", "--dry-run", str(tmp_path)]
    )
    with pytest.raises(SystemExit) as reported:
        main()
    assert reported.value.code == 0
    row = json.loads(capsys.readouterr().out)["files"][0]
    assert (row["status"], row["output"]) == ("eligible", None)
    assert list(tmp_path.iterdir()) == [html]


@pytest.mark.parametrize(
    "value", ["https://example.com/test", "file:///image", r"\\server\share"]
)
def test_url_and_unc_are_rejected(value, capsys):
    with pytest.raises(SystemExit) as reported:
        batch(["--dry-run", value])
    assert reported.value.code == 2
    assert "local filesystem path" in capsys.readouterr().err


def test_report_and_exclusive_rerun(tmp_path):
    inputs = tmp_path / "in"
    inputs.mkdir()
    (inputs / "plan.txt").write_text("Mechanical test.")
    (inputs / "movie.mp4").write_bytes(b"video")
    (inputs / "plain.zip").write_bytes(_zip({"readme.txt": "inside"}))
    (inputs / "mixed.zip").write_bytes(
        _zip({"good.txt": "inside", "bad.mp4": "video", "other.abc": "unsupported"})
    )
    output = inputs / "generated"
    selection = tmp_path / "inputs.json"
    selection.write_text(json.dumps([str(inputs), str(inputs / "plan.txt")]))
    args = ["--input-list", str(selection), "-o", str(output)]
    assert batch(args) == 0
    report_dir = next((output / "Reports").iterdir())
    report = json.loads((report_dir / "results.json").read_text())
    assert report["counts"] == dict(eligible=0, saved=2, reused=0, review=2, error=0)
    with (report_dir / "exceptions.csv").open(
        encoding="utf-8-sig", newline=""
    ) as stream:
        exceptions = list(csv.DictReader(stream))
    assert len(exceptions) == 3
    assert {row["member"] for row in exceptions if row["member"]} == {
        "bad.mp4",
        "other.abc",
    }
    converted = next((output / "Complete").rglob("plan.txt.md"))
    converted.write_text("Owner edit")
    assert batch(args) == 0
    assert converted.read_text() == "Owner edit"
    reports = [
        json.loads(path.read_text())
        for path in (output / "Reports").glob("*/results.json")
    ]
    rerun = next(run for run in reports if run["counts"]["reused"])
    assert rerun["counts"]["review"] == 3
    assert {row["reason"] for row in rerun["files"]} >= {
        "output_conflict",
        "archive_members_require_review",
    }


def test_pdf_atomic_exclusion(tmp_path):
    from ._pdf_builder import pdf

    mixed = tmp_path / "mixed.pdf"
    mixed.write_bytes(
        pdf([{"text": "Visible text"}] * 99 + [{"images": [(0, 0, 100, 100)]}])
    )
    out = tmp_path / "output"
    assert batch([str(mixed), "-o", str(out)]) == 0
    assert not list((out / "Complete").rglob("*.md"))
    rows = json.loads(next(out.glob("Reports/*/results.json")).read_text())["files"]
    assert (rows[0]["status"], rows[0]["reason"]) == ("review", "ocr_required")


def test_workbook_retains_formula_and_cell_address():
    book = Workbook()
    book.active["C7"] = "=1+2"
    book.active["B2"] = "value"
    data = io.BytesIO()
    book.save(data)
    result = local_markdown(data.getvalue(), ".xlsx")
    assert "| C7 | =1+2 |" in result
    assert "| B2 | value |" in result


def test_pptx_stock_placeholders_allow_text_and_simple_tables():
    from pptx import Presentation
    from pptx.oxml.xmlchemy import OxmlElement
    from pptx.util import Inches

    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[5])
    slide.shapes.title.text = "Text slide"
    placement = (Inches(1), Inches(1), Inches(4), Inches(2))
    table = slide.shapes.add_table(2, 2, *placement).table
    table.cell(0, 0).text = "Name"
    table.cell(1, 0).text = "Data"
    data = io.BytesIO()
    presentation.save(data)
    result = local_markdown(data.getvalue(), ".pptx")
    assert "Text slide" in result and "| Data" in result

    active_field = OxmlElement("a:fld")
    active_field.set("type", "slidenum")
    slide.shapes.title.text_frame.paragraphs[0]._p.append(active_field)
    data = io.BytesIO()
    presentation.save(data)
    with pytest.raises(NeedsReview, match="office_content_requires_review"):
        local_markdown(data.getvalue(), ".pptx")


def test_local_html_and_email_require_separate_handling_for_media():
    assert "# Hello" in local_markdown(b"<h1>Hello</h1>", ".html")
    with pytest.raises(NeedsReview, match="html_content_requires_review"):
        local_markdown(
            b'<p>Visible</p><img src="https://example.com/image.png">', ".html"
        )
    message = b"From: example@example.com\r\nSubject: Test\r\n\r\nPlain email"
    assert "Subject: Test" in local_markdown(message, ".eml")
    assert "Plain email" in local_markdown(message, ".eml")
    with pytest.raises(NeedsReview, match="email_embedded_content"):
        local_markdown(
            b"Subject: Test\r\nContent-Type: text/html\r\n\r\n<p>Email</p>", ".eml"
        )


def test_untrusted_archive_members_never_become_output_files():
    with pytest.raises(NeedsReview, match="unsafe_archive_path"):
        local_markdown(_zip({"../outside.txt": "source"}), ".zip")


def test_explicit_legacy_charset_and_lossless_ragged_csv():
    raw = "한글 텍스트".encode("cp949")
    with pytest.raises(NeedsReview, match="encoding_or_binary"):
        local_markdown(raw, ".txt")
    assert "한글 텍스트" in local_markdown(raw, ".txt", charset="cp949")
    assert 'a,b\n"c",d,e' in local_markdown(b'a,b\n"c",d,e', ".csv")


def test_text_hwp5_and_unknown_body_records():
    from ._hwp5_builder import build_hwp5

    # Reuse the compound-file fixture's stream allocation for a text section.
    source = bytearray(build_hwp5(b""))
    directory = 2 * 512
    header = 4 * 512
    section = 12 * 512
    for index, name in [(2, "BodyText"), (3, "Section0")]:
        offset = directory + 128 * index
        encoded = (name + "\0").encode("utf-16-le")
        source[offset : offset + 64] = encoded.ljust(64, b"\0")
        struct.pack_into("<H", source, offset + 64, len(encoded))
    struct.pack_into("<I", source, directory + 3 * 128 + 72, 0xFFFFFFFF)
    struct.pack_into("<I", source, header + 36, 0)
    text = "한글 본문 🙂\r".encode("utf-16-le")
    first = struct.pack("<I", len(text) << 20 | 67) + text
    padding = 4096 - len(first) - 4
    source[section : section + 4096] = (
        first + struct.pack("<I", padding << 20 | 69) + b"\0" * padding
    )
    assert "한글 본문 🙂" in local_markdown(bytes(source), ".hwp")
    struct.pack_into("<I", source, section + len(first), padding << 20 | 77)
    with pytest.raises(NeedsReview, match="hwp_content_requires_review"):
        local_markdown(bytes(source), ".hwp")


def test_hwp_raw_deflate_trailer_must_match():
    from markitdown._local_hwp import _inflate

    body = b"layout"
    compressor = zlib.compressobj(wbits=-15)
    compressed = compressor.compress(body) + compressor.flush()
    trailer = struct.pack("<II", zlib.crc32(body), len(body))
    assert _inflate(compressed + trailer, 100) == body
    with pytest.raises(NeedsReview, match="invalid_or_unverified_format"):
        _inflate(compressed + trailer[:-1], 100)
