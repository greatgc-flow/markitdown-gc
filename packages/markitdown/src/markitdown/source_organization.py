"""Preview and apply checked, local transfers of original documents."""

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import unicodedata
import zipfile
from collections import Counter
from pathlib import Path, PurePosixPath

from ._exceptions import _LocalReview

MAX_ITEMS = 10_000
MAX_MANIFEST_BYTES = 64 * 1024**2
_CHUNK = 1024 * 1024
_READY = {"ready", "identical_destination"}


def _absolute(value):
    path = Path(value)
    if (
        str(value).startswith(("//", "\\\\"))
        or not path.is_absolute()
        or os.path.abspath(path) != str(path)
    ):
        raise ValueError("Use a canonical absolute path.")
    return path


def _relative(value):
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or not path.parts
        or ".." in path.parts
        or path.as_posix() != value
        or not all(not re.search(r"[\x00-\x1f\\:]", part) for part in path.parts)
    ):
        raise ValueError("Invalid relative path.")
    return path


def _safe(path):
    return path.resolve() == path and not any(
        p.is_symlink() or getattr(p, "is_junction", lambda: False)()
        for p in (path, *path.parents)
    )


def _digest(path):
    if not _safe(path) or not stat.S_ISREG(path.stat().st_mode):
        raise OSError("Path is not a regular local file.")
    value = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_CHUNK), b""):
            value.update(block)
    return value.hexdigest()


def _matches(path, expected):
    try:
        return _digest(path) == expected
    except (OSError, ValueError, RuntimeError):
        return False


def _hash(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Expected a SHA-256 digest.")
    return value


def _entry(item, root, move):
    source = _absolute(item["source"])
    relative = _relative(item["relative"])
    target = root.joinpath(*relative.parts)
    member = item.get("member") or []
    if (
        not isinstance(member, list)
        or len(member) > 3
        or any(not isinstance(name, str) for name in member)
    ):
        raise ValueError("Expected a bounded archive member chain.")
    for name in member:
        _relative(name)
    source_sha = _hash(item["sha256"])
    target_sha = _hash(item["member_sha256"]) if member else source_sha
    notes = [
        {"path": str(_absolute(note["path"])), "sha256": _hash(note["sha256"])}
        for note in item.get("notes", ())
    ]
    return {
        "source": str(source),
        "target": str(target),
        "relative": relative.as_posix(),
        "sha256": source_sha,
        "target_sha256": target_sha,
        "notes": notes,
        "member": member,
        "operation": "move" if move and not member else "copy",
    }


def _notes_match(row):
    return all(_matches(Path(note["path"]), note["sha256"]) for note in row["notes"])


def _status(row):
    source, target = Path(row["source"]), Path(row["target"])
    if source == target or source in target.parents or not _safe(target):
        return "destination_conflict"
    if not _matches(source, row["sha256"]):
        return "source_changed"
    if not _notes_match(row):
        return "note_changed"
    if target.exists():
        return (
            "identical_destination"
            if _matches(target, row["target_sha256"])
            else "destination_conflict"
        )
    if any(parent.exists() and not parent.is_dir() for parent in target.parents):
        return "destination_conflict"
    return "ready"


def _record(handle, event):
    handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    handle.flush()
    os.fsync(handle.fileno())


def _sync_directory(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _sync_directory_chain(path):
    # A durable file link also needs its parent entries to survive a crash.
    # Check the full tree on retries after an interrupted directory creation.
    device = path.stat().st_dev
    for directory in (path, *path.parents):
        if directory.stat().st_dev != device:
            break
        _sync_directory(directory)


def _copy_payload(row, stream):
    source = Path(row["source"])
    if row["member"]:
        from ._local_formats import _zip
        from .ocr_triage import MAX_BYTES

        with source.open("rb") as handle:
            payload = handle.read(MAX_BYTES + 1)
        if (
            len(payload) > MAX_BYTES
            or hashlib.sha256(payload).hexdigest() != row["sha256"]
        ):
            raise OSError("Archive changed.")
        for name in row["member"]:
            with _zip(payload) as archive:
                info = archive.getinfo(name)
                if info.file_size > MAX_BYTES:
                    raise OSError("Archive member exceeds the read bound.")
                payload = archive.read(info)
        stream.write(payload)
    else:
        with source.open("rb") as handle:
            shutil.copyfileobj(handle, stream, _CHUNK)


def _copy(row):
    target = Path(row["target"])
    target.parent.mkdir(parents=True, exist_ok=True)
    if not _safe(target):
        return "destination_conflict"
    if target.exists():
        return (
            "already_present"
            if _matches(target, row["target_sha256"])
            else "destination_conflict"
        )
    with tempfile.TemporaryDirectory(
        prefix=".markitdown-copy-", dir=target.parent
    ) as tmp:
        staged = Path(tmp) / "payload"
        with staged.open("xb") as handle:
            _copy_payload(row, handle)
            if row["member"]:
                os.chmod(staged, 0o600)
            else:
                shutil.copystat(row["source"], staged, follow_symlinks=False)
            handle.flush()
            os.fsync(handle.fileno())
        if not _matches(staged, row["target_sha256"]):
            return "source_changed"
        if not _safe(target):
            return "destination_conflict"
        try:
            os.link(staged, target)
        except FileExistsError:
            return (
                "already_present"
                if _matches(target, row["target_sha256"])
                else "destination_conflict"
            )
    return "copied"


def _finish_move(row, journal):
    source, target = Path(row["source"]), Path(row["target"])
    hold_dir = Path(tempfile.mkdtemp(prefix=".markitdown-hold-", dir=source.parent))
    held = hold_dir / source.name
    try:
        _record(
            journal,
            {
                "event": "claim",
                "source": str(source),
                "held": str(held),
                "target": str(target),
            },
        )
        if not _safe(source):
            return {"status": "source_changed"}
        source.rename(held)
        if (
            _matches(held, row["sha256"])
            and _notes_match(row)
            and _matches(target, row["target_sha256"])
        ):
            held.unlink()
            return {"status": "moved"}
        try:
            os.link(held, source)
            held.unlink()
            return {"status": "move_reverted"}
        except OSError:
            return {"status": "recovery_needed", "recovery_path": str(held)}
    finally:
        if not held.exists() and not held.is_symlink():
            hold_dir.rmdir()


def _apply(row, journal):
    if row["status"] not in _READY:
        return row
    try:
        status = _status(row)
        if status not in _READY:
            return {**row, "status": status}
        copied = _copy(row)
        if copied not in {"copied", "already_present"} or row["operation"] == "copy":
            return {**row, "status": copied}
        target = Path(row["target"])
        if copied == "already_present" and os.name != "nt":
            with target.open("rb") as handle:
                os.fsync(handle.fileno())
        _sync_directory_chain(target.parent)
        return {**row, **_finish_move(row, journal)}
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        _LocalReview,
        zipfile.BadZipFile,
    ):
        return {**row, "status": "io_error"}


def organize_originals(
    items, destination, *, move, expected_plan=None, journal_dir=None
):
    """Return a read-only plan, or apply it when the caller supplies its exact identifier.

    Each item describes one file or an explicitly selected archive member. A move
    copies verified bytes to the destination before claiming the source path.
    A JSON Lines record stores a claim before each source rename.
    """
    root = _absolute(destination)
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise ValueError(f"Select up to {MAX_ITEMS} originals per operation.")
    entries = [_entry(item, root, move) for item in items]
    keys = [unicodedata.normalize("NFC", row["relative"]).casefold() for row in entries]
    collisions = Counter(keys)
    targets = set(keys)
    source_paths = {os.path.normcase(row["source"]) for row in entries}
    rows = [
        {
            **row,
            "status": (
                "destination_conflict"
                if collisions[key] > 1
                or os.path.normcase(row["target"]) in source_paths
                or any(
                    parent.as_posix() in targets
                    for parent in PurePosixPath(key).parents
                )
                else _status(row)
            ),
        }
        for row, key in zip(entries, keys)
    ]
    token = hashlib.sha256(
        json.dumps([str(root), move, rows], sort_keys=True).encode()
    ).hexdigest()
    if expected_plan is None or expected_plan != token:
        return {
            "status": "preview" if expected_plan is None else "plan_changed",
            "plan": token,
            "rows": rows,
        }
    if not any(row["status"] in _READY for row in rows):
        return {"status": "nothing_to_do", "plan": token, "rows": rows}
    journal_root = (
        _absolute(journal_dir) if journal_dir else root / ".markitdown-transfers"
    )
    if not _safe(journal_root):
        raise ValueError("Unsafe journal directory.")
    journal_root.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        prefix="originals-",
        suffix=".jsonl",
        dir=journal_root,
        delete=False,
    ) as handle:
        _record(handle, {"event": "start", "plan": token, "count": len(rows)})
        _sync_directory_chain(journal_root)
        applied = []
        for row in rows:
            result = _apply(row, handle)
            applied.append(result)
            _record(handle, result)
    return {"status": "applied", "plan": token, "rows": applied, "journal": handle.name}
