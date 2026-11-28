"""Read HWP5 body sections when they contain only text and page properties."""

import io
import re
import struct
import zlib

import olefile

from ._exceptions import _LocalReview as NeedsReview
from .ocr_triage import MAX_XML_BYTES

# HWP5 BodyText tags for paragraph and page properties. Other tags can carry content.
_FORMAT_TAGS = {66, 68, 69, 73, 74, 75}
_STRUCTURAL_CONTROLS = {b"dces", b"dloc"}
_KNOWN_STREAMS = {
    "FileHeader",
    "DocInfo",
    "PrvText",
    "PrvImage",
    "\x05HwpSummaryInformation",
}
_PROTECTED_FLAGS = (1 << 1) | (1 << 2) | (1 << 4) | (1 << 8) | (1 << 10)


def text_sections(data):
    with olefile.OleFileIO(io.BytesIO(data)) as file:
        if not file.exists("FileHeader"):
            raise NeedsReview("format_mismatch")
        with file.openstream("FileHeader") as header:
            info = header.read(40)
        if (
            len(info) != 40
            or not info.startswith(b"HWP Document File")
            or info[35] != 5
        ):
            raise NeedsReview("legacy_or_unverified")
        flags = struct.unpack_from("<I", info, 36)[0]
        if flags & _PROTECTED_FLAGS:
            raise NeedsReview("protected")
        if flags & ~1:
            raise NeedsReview(
                "hwp_content_requires_review", detail="Document properties"
            )
        sections = {}
        remaining = 32 * 1024**2
        for path in file.listdir():
            if len(path) == 1 and path[0] in _KNOWN_STREAMS:
                continue
            if path[0] == "BinData":
                raise NeedsReview("embedded_media", detail="/".join(path))
            section = re.fullmatch(r"Section(0|[1-9][0-9]{0,3})", path[-1])
            if len(path) != 2 or path[0] != "BodyText" or not section:
                raise NeedsReview("hwp_content_requires_review", detail="/".join(path))
            size = file.get_size(path)
            if size > MAX_XML_BYTES or size > remaining:
                raise NeedsReview("inspection_limit")
            with file.openstream(path) as stream:
                payload = stream.read(size)
            if flags & 1:
                payload = _inflate(payload, min(MAX_XML_BYTES, remaining))
            remaining -= len(payload)
            sections[int(section[1])] = _section(payload)
        if sorted(sections) != list(range(len(sections))):
            raise NeedsReview(
                "hwp_content_requires_review", detail="Missing body section"
            )
        return [sections[index] for index in range(len(sections))]


def _inflate(data, limit):
    inflater = zlib.decompressobj(-15)
    try:
        payload = inflater.decompress(data, limit + 1)
    except zlib.error:
        raise NeedsReview("invalid_or_unverified_format") from None
    if len(payload) > limit:
        raise NeedsReview("inspection_limit")
    # Standard HWP writers may append a CRC-32 and uncompressed size to the raw
    # stream. Accept the trailer only when it describes these exact bytes.
    trailer = struct.pack("<II", zlib.crc32(payload), len(payload))
    if not inflater.eof or inflater.unused_data not in (b"", trailer):
        raise NeedsReview("invalid_or_unverified_format")
    return payload


def _section(data):
    stream = io.BytesIO(data)
    text = []
    while stream.tell() < len(data):
        header = struct.unpack("<I", stream.read(4))[0]
        tag = header & 0x3FF
        size = header >> 20
        if size == 0xFFF:
            size = struct.unpack("<I", stream.read(4))[0]
        if size > len(data) - stream.tell():
            raise NeedsReview("invalid_or_unverified_format")
        record = stream.read(size)
        if tag == 67:
            text.append(_paragraph(record))
        elif tag == 71 and record[:4] in _STRUCTURAL_CONTROLS:
            continue
        elif tag not in _FORMAT_TAGS:
            raise NeedsReview(
                "hwp_content_requires_review", detail=f"Body record {tag}"
            )
    return "\n".join(paragraph.removesuffix("\r") for paragraph in text)


def _paragraph(data):
    if len(data) % 2:
        raise NeedsReview("invalid_or_unverified_format")
    output = bytearray()
    offset = 0
    while offset < len(data):
        char = struct.unpack_from("<H", data, offset)[0]
        if (
            char == 2
            and data[offset + 14 : offset + 16] == b"\x02\x00"
            and (data[offset + 2 : offset + 6] in _STRUCTURAL_CONTROLS)
        ):
            offset += 16
            continue
        if char < 32 and char not in {10, 13}:
            raise NeedsReview("hwp_content_requires_review", detail="Paragraph control")
        output.extend(data[offset : offset + 2])
        offset += 2
    return output.decode("utf-16-le", errors="strict")
