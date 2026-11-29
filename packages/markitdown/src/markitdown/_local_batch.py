"""Local batch discovery, publication, and follow-up reports."""

import argparse
import csv
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import uuid
import unicodedata
from collections import Counter
from pathlib import Path

from ._exceptions import MissingDependencyException
from ._local_formats import INVALID_FORMAT_ERRORS, NeedsReview, local_markdown
from .ocr_triage import MAX_BYTES, _ZipLimit

_COLUMNS = (
    "source",
    "status",
    "reason",
    "member",
    "detail",
    "next_action",
    "sha256",
    "output",
)
_ACTIONS = {
    "ocr_required": "Send the original to an OCR workflow of your choice.",
    "protected": "Open or export an unlocked copy with your authorized reader.",
    "encoding_or_binary": "Supply the exact encoding with --charset, or check that this is a text file.",
    "legacy_or_unverified": "Export from the source application to a supported format and review the export.",
    "output_conflict": "Keep the existing note or choose a different output directory.",
    "output_name_collision": "Select the colliding files separately or give them distinct names.",
    "source_changed": "Retry once the original has stopped changing.",
    "io_error": "Check the input and output paths and their permissions.",
    "inspection_limit": "Split the input or prepare a smaller copy and retry.",
    "missing_dependency": "Install the required document reader in this environment and retry.",
}


def _with_action(record):
    record["next_action"] = _ACTIONS.get(
        record["reason"],
        "Review the original or export to a supported format before retrying.",
    )


def _path(value):
    if re.match(
        r"^[a-z][a-z0-9+.-]*://|^(?:file|data):", value, re.I
    ) or value.startswith(("\\\\", "//")):
        raise ValueError(
            "Use a local filesystem path. URLs and UNC paths are unavailable."
        )
    return Path(os.path.abspath(value))


def _inside(path, directory):
    return directory is not None and path.is_relative_to(directory)


def _link(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _walk(root, excluded):
    if any(_inside(root, directory) for directory in excluded):
        return
    if _link(root) or any(_link(parent) for parent in root.parents):
        yield root, "symlink_or_junction"
    elif not root.is_dir():
        yield root, None
    else:
        problems = []
        for folder, dirs, names in os.walk(root, onerror=problems.append):
            current = Path(folder)
            for name in sorted(dirs):
                directory = current / name
                if name.startswith((".markitdown-hold-", ".markitdown-copy-")) or any(
                    _inside(directory, value) for value in excluded
                ):
                    dirs.remove(name)
                elif _link(directory):
                    dirs.remove(name)
                    yield directory, "symlink_or_junction"
            dirs.sort()
            for name in sorted(names):
                yield current / name, None
        for error in problems:
            yield Path(error.filename or root), "read_error"


def _discovered(inputs, excluded):
    seen = set()
    for root in sorted(set(inputs), key=lambda item: (len(item.parts), str(item))):
        parent = root if root.is_dir() and not _link(root) else root.parent
        code = hashlib.sha256(os.fsencode(str(parent))).hexdigest()[:16]
        for path, skip in _walk(root, excluded):
            if path in seen or any(_inside(path, directory) for directory in excluded):
                continue
            seen.add(path)
            relative = path.relative_to(parent)
            yield path, Path(f"{parent.name or 'root'}-{code}", relative), skip


def _snapshot(path):
    if _link(path):
        raise NeedsReview("symlink_or_junction")
    entry = path.stat()
    if not stat.S_ISREG(entry.st_mode):
        raise NeedsReview("not_regular_file")
    if entry.st_size > MAX_BYTES:
        raise NeedsReview("inspection_limit")
    with path.open("rb") as source:
        if not os.path.samestat(entry, os.fstat(source.fileno())):
            raise NeedsReview("source_changed")
        data = source.read(MAX_BYTES + 1)
    after = path.stat()
    if not os.path.samestat(entry, after) or (after.st_mtime_ns, after.st_size) != (
        entry.st_mtime_ns,
        entry.st_size,
    ):
        raise NeedsReview("source_changed")
    if len(data) > MAX_BYTES:
        raise NeedsReview("inspection_limit")
    return data


def _check_destination(path, output):
    if not path.is_relative_to(output) or path.resolve() != path:
        raise NeedsReview("unsafe_output_path")


def _publish(output, relative, markdown):
    target = output / "Complete" / relative
    target = target.with_name(target.name + ".md")
    _check_destination(target, output)
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent, prefix=".markitdown-", delete=False
        ) as temp:
            staged = Path(temp.name)
            payload = (markdown if markdown.endswith("\n") else markdown + "\n").encode(
                "utf-8"
            )
            temp.write(payload)
            temp.flush()
            os.fsync(temp.fileno())
        try:
            os.link(staged, target)
        except FileExistsError:
            _check_destination(target, output)
            if (
                not target.is_file()
                or target.stat().st_size != len(payload)
                or target.read_bytes() != payload
            ):
                raise NeedsReview("output_conflict") from None
            return (
                "reused",
                target.relative_to(output).as_posix(),
                hashlib.sha256(payload).hexdigest(),
            )
        return (
            "saved",
            target.relative_to(output).as_posix(),
            hashlib.sha256(payload).hexdigest(),
        )
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def _row(path, relative, skip, output, charset, full_paths):
    record = dict.fromkeys(_COLUMNS)
    record["source"] = relative.as_posix()
    if full_paths:
        record["source_path"] = str(path)
    try:
        if skip == "read_error":
            raise OSError()
        if skip:
            raise NeedsReview(skip)
        data = _snapshot(path)
        record["sha256"] = hashlib.sha256(data).hexdigest()
        markdown = local_markdown(data, path.suffix.lower(), charset=charset)
        record.update(status="eligible", reason="complete")
        if output is not None:
            status, note, note_hash = _publish(output, relative, markdown)
            record.update(status=status, output=note, output_sha256=note_hash)
    except NeedsReview as error:
        record.update(
            status="review",
            reason=error.reason,
            member=error.member,
            detail=error.detail,
        )
        if error.members:
            record["members"] = error.members
    except (ImportError, MissingDependencyException):
        record.update(status="review", reason="missing_dependency")
    except _ZipLimit:
        record.update(status="review", reason="inspection_limit")
    except INVALID_FORMAT_ERRORS:
        record.update(status="review", reason="invalid_or_unverified_format")
    except OSError as error:
        record.update(status="error", reason="io_error", detail=type(error).__name__)
    except Exception as error:
        record.update(
            status="error", reason="conversion_error", detail=type(error).__name__
        )
    if record["status"] in {"review", "error"}:
        _with_action(record)
        for member in record.get("members", []):
            _with_action(member)
    return record


def _csv_cell(value):
    if isinstance(value, str) and (
        value.lstrip().startswith(("=", "+", "-", "@"))
        or value.startswith(("\r", "\t", "\n"))
    ):
        return "'" + value
    return value


def _report(output, result, full_paths):
    base = output / "Reports"
    _check_destination(base, output)
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".markitdown-", dir=base) as work:
        stage = Path(work) / "report"
        stage.mkdir()
        (stage / "results.json").write_text(
            json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        with (stage / "exceptions.csv").open(
            "w", encoding="utf-8-sig", newline=""
        ) as handle:
            columns = (*_COLUMNS, "source_path") if full_paths else _COLUMNS
            writer = csv.DictWriter(handle, fieldnames=columns)
            writer.writeheader()
            for row in result["files"]:
                if row["status"] in {"review", "error"}:
                    for item in row.get("members") or [row]:
                        writer.writerow(
                            {key: _csv_cell(item.get(key, row[key])) for key in columns}
                        )
        return stage.rename(base / uuid.uuid4().hex)


def main(argv):
    parser = argparse.ArgumentParser(
        prog="markitdown-gc --local-only",
        description="Convert complete local inputs and list files that need separate handling.",
    )
    parser.add_argument("paths", nargs="*", metavar="FILE_OR_FOLDER")
    parser.add_argument(
        "-o", "--output-dir", help="Output directory for Complete/ and Reports/."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Write a JSON report to stdout without creating files.",
    )
    parser.add_argument(
        "--input-list", help="UTF-8 JSON file containing an array of local paths."
    )
    parser.add_argument(
        "--charset", help="Explicit encoding for text inputs, for example cp949."
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Exclude a local path from discovery.",
    )
    parser.add_argument(
        "--full-paths", action="store_true", help="Include full local source paths."
    )
    args = parser.parse_args(argv)
    try:
        paths = args.paths
        if args.input_list:
            list_path = _path(args.input_list)
            raw = _snapshot(list_path)
            items = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(items, list) or any(
                not isinstance(item, str) or not item for item in items
            ):
                raise ValueError(
                    "The input list must be a JSON array of nonempty path strings."
                )
            paths = [*paths, *items]
        if not paths:
            raise ValueError("Provide at least one local file or folder.")
        if args.dry_run == bool(args.output_dir):
            raise ValueError("Choose either --dry-run or --output-dir.")
        if args.charset:
            b"".decode(args.charset)
        inputs = [_path(path) for path in paths]
        excluded = [_path(path) for path in args.exclude]
        output = _path(args.output_dir) if args.output_dir else None
        if output:
            _check_destination(output, output)
            if any(path.is_relative_to(output) for path in inputs):
                raise ValueError(
                    "The output directory cannot contain a selected input."
                )
    except (ValueError, LookupError, OSError, NeedsReview) as error:
        parser.error(str(error))
    discovered = list(_discovered(inputs, [output, *excluded]))

    def key(relative):
        return unicodedata.normalize("NFC", relative.as_posix()).casefold()

    destinations = Counter(key(relative) for _, relative, _ in discovered)
    rows = [
        _row(
            path,
            relative,
            skip
            or ("output_name_collision" if destinations[key(relative)] > 1 else None),
            output,
            args.charset,
            args.full_paths,
        )
        for path, relative, skip in discovered
    ]
    counts = {
        status: sum(row["status"] == status for row in rows)
        for status in ("eligible", "saved", "reused", "review", "error")
    }
    result = {
        "schema": 1,
        "mode": "preview" if output is None else "convert",
        "counts": counts,
        "files": rows,
    }
    if output is None:
        print(json.dumps(result, ensure_ascii=False))
    else:
        try:
            report = _report(output, result, args.full_paths)
        except (OSError, NeedsReview):
            parser.exit(
                2,
                "Could not publish the batch report. Completed notes can be reused on retry.\n",
            )
        print(
            f"Saved {counts['saved']}, reused {counts['reused']}, review {counts['review']}, errors {counts['error']}"
        )
        print(f"Report: {report}")
    return 2 if counts["error"] else 0
