"""Conservative, deterministic readers for the local-only batch."""

import csv
import hashlib
import html
import io
import json
import posixpath
import re
import struct
import zipfile
from email import policy
from email.parser import BytesParser
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit
from xml.etree.ElementTree import ParseError

from bs4 import BeautifulSoup
from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from . import StreamInfo
from ._exceptions import _LocalReview as NeedsReview
from ._local_hwp import text_sections
from ._media import validate_members
from ._text import strict_text
from .converters import DocxConverter, HtmlConverter, HwpConverter, PptxConverter
from .document_inspection import inspect_pdf
from .ocr_triage import MAX_BYTES, MAX_XML_BYTES, _format, _zip_preflight, triage

_TEXT = {
    ".txt": "text",
    ".text": "text",
    ".log": "text",
    ".json": "json",
    ".jsonl": "json",
    ".xml": "xml",
    ".rss": "xml",
    ".atom": "xml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
    ".ini": "ini",
    ".srt": "text",
    ".vtt": "text",
    ".rst": "rst",
    ".adoc": "asciidoc",
}
_RASTER = {".png", ".jpg", ".jpeg", ".gif", ".bmp", ".tiff", ".tif", ".webp"}
_MEDIA = _RASTER | {
    ".heic",
    ".svg",
    ".ico",
    ".avif",
    ".mp3",
    ".wav",
    ".m4a",
    ".flac",
    ".ogg",
    ".opus",
    ".mp4",
    ".mov",
    ".avi",
    ".mkv",
    ".webm",
}
_LEGACY = {
    ".doc",
    ".ppt",
    ".xls",
    ".rtf",
    ".odt",
    ".ods",
    ".odp",
    ".msg",
    ".pages",
    ".numbers",
    ".key",
}
_OFFICE = {
    ".docx": ("word/document.xml", DocxConverter),
    ".pptx": ("ppt/presentation.xml", PptxConverter),
    ".xlsx": ("xl/workbook.xml", None),
    ".hwpx": ("Contents/content.hpf", HwpConverter),
}
_PACKAGE_MARKERS = {marker for marker, _ in _OFFICE.values()}
_XML_NODES = {
    ".docx": {
        "altChunk",
        "drawing",
        "object",
        "pict",
        "oMath",
        "sym",
        "del",
        "ins",
        "moveFrom",
        "moveTo",
        "gridSpan",
        "vMerge",
        "txbxContent",
        "fldSimple",
        "instrText",
        "commentRangeStart",
    },
    ".pptx": {
        "pic",
        "cxnSp",
        "oleObj",
        "timing",
        "custGeom",
        "fld",
        "audioFile",
        "videoFile",
    },
    ".xlsx": {
        "drawing",
        "legacyDrawing",
        "oleObjects",
        "mergeCells",
        "externalReferences",
        "hyperlinks",
        "conditionalFormatting",
    },
    ".hwpx": {"pic", "shape", "ole", "equation", "video", "chart"},
}
_READABLE_HTML = {
    "html",
    "head",
    "meta",
    "title",
    "body",
    "main",
    "article",
    "section",
    "header",
    "footer",
    "nav",
    "aside",
    "address",
    "div",
    "span",
    "p",
    "br",
    "hr",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "a",
    "strong",
    "b",
    "em",
    "i",
    "u",
    "s",
    "del",
    "blockquote",
    "pre",
    "code",
    "ul",
    "ol",
    "li",
    "table",
    "thead",
    "tbody",
    "tfoot",
    "tr",
    "td",
    "th",
}
_MAX_CELLS = 100_000
_MAX_COMBINED_TEXT = 32 * 1024**2
_MAX_ARCHIVE_DEPTH = 3
_MAX_ARCHIVE_ENTRIES = 1000
_MAX_ARCHIVE_BYTES = 512 * 1024**2
INVALID_FORMAT_ERRORS = (
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    LookupError,
    ParseError,
    DefusedXmlException,
    csv.Error,
    zipfile.BadZipFile,
    RecursionError,
    struct.error,
)


def fenced(text, language="text"):
    ticks = max((len(m.group()) for m in re.finditer(r"`+", text)), default=0)
    fence = "`" * max(3, ticks + 1)
    return (
        f"{fence}{language}\n{text}{'' if text.endswith(chr(10)) else chr(10)}{fence}"
    )


def _decode(data, charset):
    if charset is None:
        return strict_text(data)
    text = data.decode(charset, errors="strict")
    if any(
        ord(char) < 32 and char not in "\n\r\t" or 127 <= ord(char) <= 159
        for char in text
    ):
        raise ValueError("Control characters in text")
    return text


def _text_markdown(data, suffix, charset):
    try:
        text = _decode(data, charset)
    except (UnicodeError, ValueError):
        raise NeedsReview("encoding_or_binary") from None
    if not text.strip():
        raise NeedsReview("empty")
    if suffix in {".md", ".markdown"}:
        if re.search(r"!\s*\[|<[^>]+>|!\[\[", text):
            raise NeedsReview("linked_or_embedded_content")
        return text
    if suffix in {".csv", ".tsv"}:
        return _delimited(text, suffix)
    if suffix == ".jsonl":
        for line in text.splitlines():
            if line.strip():
                json.loads(line)
    if suffix == ".json":
        json.loads(text)
    if suffix in {".xml", ".rss", ".atom"}:
        ElementTree.fromstring(text)
    if suffix == ".ipynb":
        notebook = json.loads(text)
        if not isinstance(notebook, dict) or not isinstance(
            notebook.get("cells"), list
        ):
            raise ValueError("Invalid notebook")
        for cell in notebook["cells"]:
            if not isinstance(cell, dict):
                raise ValueError("Invalid notebook cell")
            if cell.get("attachments"):
                raise NeedsReview("notebook_media")
            for output in cell.get("outputs", []):
                if set(output.get("data", {})) - {
                    "text/plain",
                    "text/markdown",
                    "application/json",
                }:
                    raise NeedsReview("notebook_media")
        return fenced(text, "json")
    return fenced(text, _TEXT[suffix])


def _cell(value):
    value = html.escape(str(value), quote=False).replace("\\", "&#92;")
    value = re.sub(r"([|`*_\[\]~])", lambda match: f"&#{ord(match[0])};", value)
    return value.replace("\r\n", "<br>").replace("\r", "<br>").replace("\n", "<br>")


def _delimited(text, suffix):
    rows = csv.reader(
        io.StringIO(text, newline=""),
        delimiter="," if suffix == ".csv" else "\t",
        strict=True,
    )
    result = []
    width = 0
    for row in rows:
        if not result:
            width = len(row)
            if not width:
                return fenced(text, suffix[1:])
        if (
            len(row) != width
            or (len(result) + 1) * width > _MAX_CELLS
            or any(
                value != value.strip() or "\r" in value or "\n" in value
                for value in row
            )
        ):
            return fenced(text, suffix[1:])
        result.append("| " + " | ".join(map(_cell, row)) + " |")
    return "\n".join(
        [result[0], "| " + " | ".join(["---"] * width) + " |", *result[1:]]
    )


def _html_markdown(data, charset):
    text = _decode(data, charset)
    soup = BeautifulSoup(text, "html.parser")
    for tag in soup.find_all(True):
        if tag.name == "meta" and tag.get("http-equiv", "").lower() == "refresh":
            raise NeedsReview("html_redirect")
        if (
            tag.name not in _READABLE_HTML
            or (
                {"style", "colspan", "rowspan", "contenteditable", "hidden"}
                & tag.attrs.keys()
            )
            or any(attr.startswith("on") for attr in tag.attrs)
        ):
            raise NeedsReview("html_content_requires_review", detail=tag.name)
        if tag.name == "a" and re.match(
            r"\s*(?:javascript|data|vbscript):", tag.get("href", ""), re.I
        ):
            raise NeedsReview("html_active_link")
    result = _converted(HtmlConverter(), text.encode("utf-8"), ".html", charset="utf-8")
    if soup.title and soup.body:
        title = soup.title.get_text(" ", strip=True)
        if title:
            return f"# {_cell(title)}\n\n{result}"
    return result


def _bounded_xml(archive, name):
    item = archive.getinfo(name)
    if item.file_size > MAX_XML_BYTES:
        raise NeedsReview("inspection_limit", detail=name)
    return ElementTree.fromstring(archive.read(item))


def _local_tag(element):
    return element.tag.rsplit("}", 1)[-1]


def _unsupported_office_node(element, suffix, name):
    tag = _local_tag(element)
    if (
        suffix == ".pptx"
        and tag == "fld"
        and name.startswith(
            ("ppt/slideLayouts/", "ppt/slideMasters/", "ppt/notesMasters/")
        )
        and element.get("type") in {"slidenum", "datetimeFigureOut"}
    ):
        # Stock master placeholders do not represent text in an actual slide.
        return False
    if tag in _XML_NODES[suffix]:
        return True
    if suffix == ".hwpx" and tag == "cellSpan":
        return any(element.get(key, "1") != "1" for key in ("colSpan", "rowSpan"))
    if suffix == ".pptx" and tag == "graphicFrame":
        return not any(_local_tag(child) == "tbl" for child in element.iter())
    if suffix == ".pptx" and tag == "tc":
        return bool({"gridSpan", "rowSpan", "hMerge", "vMerge"} & element.attrib.keys())
    return False


def _zip(data):
    stream = io.BytesIO(data)
    _zip_preflight(stream)
    archive = zipfile.ZipFile(stream)
    try:
        try:
            validate_members(archive)
        except ValueError:
            raise NeedsReview("unsafe_archive_path") from None
        for item in archive.infolist():
            if item.flag_bits & 1:
                raise NeedsReview("protected", detail=item.filename)
            if (item.external_attr >> 16) & 0o170000 == 0o120000:
                raise NeedsReview("archive_link", detail=item.filename)
            if item.file_size > 1024**2 and item.file_size > 1000 * max(
                1, item.compress_size
            ):
                raise NeedsReview("inspection_limit", detail=item.filename)
        if sum(item.file_size for item in archive.infolist()) > _MAX_ARCHIVE_BYTES:
            raise NeedsReview("inspection_limit")
    except BaseException:
        archive.close()
        raise
    return archive


def _confirmed_media(report):
    if report["decision"] == "ocr_recommended":
        raise NeedsReview("ocr_required")
    if report["summary"]["image_occurrences"]:
        raise NeedsReview("embedded_media")
    if report["issues"] or report["coverage"]["state"] != "complete":
        issues = ", ".join(sorted({item["code"] for item in report["issues"]}))
        raise NeedsReview("coverage_unverified", detail=issues or None)


def _office(data, suffix):
    marker, converter = _OFFICE[suffix]
    with _zip(data) as archive:
        names = set(archive.namelist())
        if marker not in names:
            raise NeedsReview("format_mismatch")
        _confirmed_media(triage(io.BytesIO(data)))
        for name in sorted(names):
            lower = name.lower()
            if (
                any(
                    token in lower
                    for token in (
                        "vbaproject",
                        "/embeddings/",
                        "/activex/",
                        "/externallinks/",
                        "/charts/",
                        "/diagrams/",
                        "/comments",
                        "/header",
                        "/footer",
                        "/persons/",
                        "/threadedcomments/",
                        "docm",
                        "pptm",
                        "xlsm",
                    )
                )
                and name != "Contents/header.xml"
            ):
                raise NeedsReview("office_content_requires_review", detail=name)
            if not lower.endswith((".xml", ".rels")):
                continue
            root = _bounded_xml(archive, name)
            for element in root.iter():
                tag = _local_tag(element)
                if _unsupported_office_node(element, suffix, name):
                    raise NeedsReview(
                        "office_content_requires_review", detail=f"{name}: {tag}"
                    )
                if tag == "Relationship" and element.get("TargetMode") == "External":
                    raise NeedsReview("linked_or_embedded_content", detail=name)
    if converter is None:
        return _workbook(data)
    return _converted(converter(), data, suffix)


def _workbook(data):
    from openpyxl import load_workbook

    book = load_workbook(
        io.BytesIO(data), read_only=True, data_only=False, keep_links=False
    )
    result = []
    count = 0
    try:
        for sheet in book.worksheets:
            sheet.reset_dimensions()
            rows = []
            for row in sheet.iter_rows():
                count += max(1, len(row))
                if count > _MAX_CELLS:
                    raise NeedsReview(
                        "inspection_limit",
                        detail="Spreadsheet iteration exceeded the cell limit.",
                    )
                for cell in row:
                    if cell.value is not None:
                        if not isinstance(
                            cell.value, (str, int, float, bool)
                        ) and not hasattr(cell.value, "isoformat"):
                            raise NeedsReview(
                                "spreadsheet_cell_requires_review",
                                detail=cell.coordinate,
                            )
                        value = cell.value
                        if isinstance(value, str) and (
                            value != value.strip()
                            or any(char in value for char in "\n\r\t")
                        ):
                            value = json.dumps(value, ensure_ascii=False)
                        rows.append(f"| {cell.coordinate} | {_cell(value)} |")
            state = "" if sheet.sheet_state == "visible" else f" ({sheet.sheet_state})"
            result.append(
                f"## {_cell(sheet.title)}{state}\n\n| Cell | Value |\n| --- | --- |\n"
                + "\n".join(rows)
            )
        if len(book.worksheets) != len(book.sheetnames):
            raise NeedsReview("non_grid_spreadsheet_sheet")
    finally:
        book.close()
    return "\n\n".join(result)


def _epub(data, charset):
    with _zip(data) as archive:
        names = set(archive.namelist())
        if {"META-INF/encryption.xml", "META-INF/rights.xml"} & names:
            raise NeedsReview("protected")
        container = _bounded_xml(archive, "META-INF/container.xml")
        roots = [
            element.get("full-path")
            for element in container.iter()
            if _local_tag(element) == "rootfile"
        ]
        if len(roots) != 1 or not roots[0]:
            raise NeedsReview("epub_spine_unverified")
        package = _bounded_xml(archive, roots[0])
        manifest = {}
        for item in package.iter():
            if _local_tag(item) != "item":
                continue
            href = unquote(item.get("href", ""))
            uri = urlsplit(href)
            name = posixpath.normpath(
                posixpath.join(posixpath.dirname(roots[0]), uri.path)
            )
            if (
                uri.scheme
                or uri.netloc
                or name not in names
                or not item.get("id")
                or item.get("id") in manifest
            ):
                raise NeedsReview("epub_resource_unverified", detail=href)
            media_type = item.get("media-type")
            if media_type not in {
                "application/xhtml+xml",
                "text/html",
                "text/css",
                "application/x-dtbncx+xml",
            }:
                raise NeedsReview("epub_embedded_content", detail=href)
            manifest[item.get("id")] = (
                name,
                media_type,
                item.get("properties", "").split(),
            )
        spine = [
            item.get("idref")
            for item in package.iter()
            if _local_tag(item) == "itemref"
        ]
        if not spine or not set(spine) <= manifest.keys():
            raise NeedsReview("epub_spine_unverified")
        if any(
            identifier not in spine
            and media in {"application/xhtml+xml", "text/html"}
            and "nav" not in properties
            for identifier, (_, media, properties) in manifest.items()
        ):
            raise NeedsReview("epub_content_outside_spine")
        metadata = next(
            (node for node in package if _local_tag(node) == "metadata"), None
        )
        result = []
        if metadata is not None:
            result.append(
                "## Metadata\n\n"
                + fenced(ElementTree.tostring(metadata, encoding="unicode"), "xml")
            )
        for identifier in spine:
            name, media, _ = manifest[identifier]
            if (
                media not in {"application/xhtml+xml", "text/html"}
                or archive.getinfo(name).file_size > MAX_XML_BYTES
            ):
                raise NeedsReview("epub_chapter_unverified", detail=name)
            result.append(_html_markdown(archive.read(name), charset))
        return "\n\n".join(result)


def _email(data, charset):
    message = BytesParser(policy=policy.default).parsebytes(data)
    if message.defects or not message.keys():
        raise NeedsReview("email_structure_unverified")
    if (
        message.is_multipart()
        or message.get_content_type() != "text/plain"
        or message.get_filename()
    ):
        raise NeedsReview("email_embedded_content")
    body = message.get_payload(decode=True)
    headers = "\n".join(f"{name}: {value}" for name, value in message.items())
    if message.defects or any(
        getattr(value, "defects", ()) for value in message.values()
    ):
        raise NeedsReview("email_structure_unverified")
    return (
        "## Headers\n\n"
        + fenced(headers)
        + "\n\n## Body\n\n"
        + fenced(_decode(body, charset or message.get_content_charset()))
    )


def _converted(converter, data, suffix, *, charset=None):
    stream = io.BytesIO(data)
    info = StreamInfo(extension=suffix, charset=charset)
    if not converter.accepts(stream, info):
        raise NeedsReview("format_mismatch")
    result = converter.convert(stream, info)
    if result.image_content_omitted or result.unsupported_media:
        raise NeedsReview("embedded_media")
    if not result.markdown.strip():
        raise NeedsReview("empty")
    if re.search(r"!\s*\[|<(?:img|iframe|script|video|audio)\b", result.markdown, re.I):
        raise NeedsReview("linked_or_embedded_content")
    return result.markdown


def _archive(data, charset, depth, budget):
    if depth >= _MAX_ARCHIVE_DEPTH:
        raise NeedsReview(
            "inspection_limit", detail="ZIP nesting exceeds three levels."
        )
    output = []
    problems = []
    output_size = 0
    with _zip(data) as archive:
        if _PACKAGE_MARKERS & set(archive.namelist()):
            raise NeedsReview("format_mismatch")
        for item in archive.infolist():
            if item.is_dir():
                continue
            budget[0] += 1
            budget[1] += item.file_size
            if (
                budget[0] > _MAX_ARCHIVE_ENTRIES
                or budget[1] > _MAX_ARCHIVE_BYTES
                or item.file_size > MAX_BYTES
            ):
                raise NeedsReview("inspection_limit", member=item.filename)
            try:
                payload = archive.read(item)
                body = local_markdown(
                    payload,
                    PurePosixPath(item.filename).suffix.lower(),
                    charset=charset,
                    depth=depth + 1,
                    budget=budget,
                )
            except NeedsReview as error:
                for issue in error.members or [
                    dict(reason=error.reason, member=error.member, detail=error.detail)
                ]:
                    member = item.filename + (
                        f" / {issue['member']}" if issue["member"] else ""
                    )
                    problems.append(
                        dict(
                            reason=issue["reason"],
                            member=member,
                            detail=issue["detail"],
                            member_chain=[
                                item.filename,
                                *issue.get("member_chain", []),
                            ],
                            member_sha256=(
                                issue.get("member_sha256")
                                if error.members
                                else hashlib.sha256(payload).hexdigest()
                            ),
                        )
                    )
            except INVALID_FORMAT_ERRORS:
                problems.append(
                    dict(
                        reason="invalid_or_unverified_format",
                        member=item.filename,
                        detail=None,
                    )
                )
            else:
                output_size += len(body.encode("utf-8"))
                if output_size > _MAX_COMBINED_TEXT:
                    raise NeedsReview("inspection_limit", member=item.filename)
                output.append(f"## {_cell(item.filename)}\n\n{body}")
    if problems:
        raise NeedsReview("archive_members_require_review", members=problems)
    if not output:
        raise NeedsReview("empty")
    return "\n\n".join(output)


def local_markdown(data, suffix, *, charset=None, depth=0, budget=None):
    """Convert an immutable byte snapshot or give the caller a review reason."""
    if not data:
        raise NeedsReview("empty")
    signature = _format(data[:16])
    if (
        signature == "pdf"
        and suffix != ".pdf"
        or signature == "image"
        and suffix not in _MEDIA
    ):
        raise NeedsReview("format_mismatch")
    if suffix == ".pdf":
        if signature != "pdf":
            raise NeedsReview("format_mismatch")
        try:
            facts = inspect_pdf(data, include_text=True, stop_at_ocr=True)
        except ValueError as error:
            if str(error) == "Protected PDF":
                raise NeedsReview("protected") from None
            raise
        if facts["reason"] != "direct":
            raise NeedsReview(facts["reason"])
        return "\n\n".join(
            f"## Page {page['number']}\n\n" + fenced(page["text"])
            for page in facts["pages"]
        )
    if suffix in _MEDIA:
        raise NeedsReview(
            "ocr_required"
            if signature == "image"
            else "media_requires_external_processing"
        )
    if suffix in _TEXT or suffix in {".md", ".markdown", ".csv", ".tsv", ".ipynb"}:
        return _text_markdown(data, suffix, charset)
    if suffix in {".html", ".htm", ".xhtml"}:
        return _html_markdown(data, charset)
    if suffix == ".eml":
        return _email(data, charset)
    if suffix in _OFFICE:
        if signature == "hwp":
            import olefile

            with olefile.OleFileIO(io.BytesIO(data)) as compound:
                if compound.exists("EncryptionInfo") and compound.exists(
                    "EncryptedPackage"
                ):
                    raise NeedsReview("protected")
            raise NeedsReview("format_mismatch")
        return _office(data, suffix)
    if suffix == ".hwp":
        if signature != "hwp":
            raise NeedsReview("legacy_or_unverified")
        sections = text_sections(data)
        if not any(section.strip() for section in sections):
            raise NeedsReview("empty")
        return "\n\n".join(
            f"## Section {number}\n\n{fenced(section)}"
            for number, section in enumerate(sections, start=1)
        )
    if suffix == ".epub":
        return _epub(data, charset)
    if suffix == ".zip":
        return _archive(data, charset, depth, [0, 0] if budget is None else budget)
    if suffix in _LEGACY:
        raise NeedsReview("legacy_or_unverified")
    raise NeedsReview("unsupported")
