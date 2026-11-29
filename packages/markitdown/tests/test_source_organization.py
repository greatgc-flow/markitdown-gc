import hashlib
import json
from pathlib import Path

from markitdown.source_organization import organize_originals


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def candidate(source, relative, note=None):
    return {
        "source": str(source),
        "relative": relative,
        "sha256": digest(source),
        "notes": [{"path": str(note), "sha256": digest(note)}] if note else [],
    }


def test_preview_binds_checked_move_and_preserves_relative_dirs(tmp_path):
    root = tmp_path / "in"
    root.mkdir()
    source = root / "source.txt"
    source.write_text("original")
    note = tmp_path / "note.md"
    note.write_text("markdown")
    dest = tmp_path / "done"
    entries = [candidate(source, "contracts/2025/source.txt", note)]
    plan = organize_originals(entries, dest, move=True)
    assert plan["rows"][0]["status"] == "ready"
    assert not dest.exists()
    result = organize_originals(entries, dest, move=True, expected_plan=plan["plan"])
    assert result["rows"][0]["status"] == "moved"
    assert not source.exists()
    assert (dest / "contracts/2025/source.txt").read_text() == "original"
    assert note.read_text() == "markdown"
    assert "moved" in Path(result["journal"]).read_text().splitlines()[-1]


def test_changes_and_collisions_cannot_move_originals(tmp_path):
    source = tmp_path / "source.txt"
    note = tmp_path / "note.md"
    source.write_text("before")
    note.write_text("markdown")
    dest = tmp_path / "done"
    entries = [candidate(source, "source.txt", note)]
    plan = organize_originals(entries, dest, move=True)
    note.write_text("changed after preview")
    updated = organize_originals(entries, dest, move=True, expected_plan=plan["plan"])
    assert updated["status"] == "plan_changed"
    assert updated["rows"][0]["status"] == "note_changed"
    assert not dest.exists()
    assert source.exists()
    note.write_text("markdown")
    dest.mkdir()
    (dest / "source.txt").write_text("user file")
    assert (
        organize_originals(entries, dest, move=True)["rows"][0]["status"]
        == "destination_conflict"
    )
    assert source.read_text() == "before"
    assert (dest / "source.txt").read_text() == "user file"


def test_archive_member_copy_and_collision(tmp_path):
    import zipfile
    from io import BytesIO

    source = tmp_path / "outer.zip"
    inner = BytesIO()
    with zipfile.ZipFile(inner, "w") as archive:
        archive.writestr("docs/scan.png", b"sample")
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("where/inner.zip", inner.getvalue())
    entry = candidate(source, "outer.zip/where/inner.zip/docs/scan.png")
    entry["member"] = ["where/inner.zip", "docs/scan.png"]
    entry["member_sha256"] = hashlib.sha256(b"sample").hexdigest()
    dest = tmp_path / "ocr"
    original = digest(source)
    plan = organize_originals([entry], dest, move=True)
    assert plan["rows"][0]["operation"] == "copy"
    result = organize_originals([entry], dest, move=True, expected_plan=plan["plan"])
    assert result["rows"][0]["status"] == "copied"
    assert (dest / entry["relative"]).read_bytes() == b"sample"
    assert digest(source) == original


def test_cli_limits_ocr_transfer_to_its_reason_and_keeps_nested_members(
    tmp_path, capsys
):
    import struct
    from zipfile import ZipFile

    from markitdown._local_batch import main as batch
    from markitdown._organize_cli import main as source_transfer

    input_root = tmp_path / "input"
    source_folder = input_root / "contracts"
    source_folder.mkdir(parents=True)
    completed = source_folder / "original.txt"
    completed.write_text("Original readable text")
    other = source_folder / "unknown.bin"
    other.write_bytes(b"unknown")
    # A PNG signature suffices for the strict local batch to flag the raster for OCR.
    image = b"\x89PNG\r\n\x1a\n" + struct.pack("!II", 0, 0)
    archive = source_folder / "documents.zip"
    with ZipFile(archive, "w") as zipped:
        zipped.writestr("receipts/scan.png", image)
        zipped.writestr("receipts/note.txt", "Readable member")
    output = tmp_path / "notes"
    assert batch([str(input_root), "--full-paths", "-o", str(output)]) == 0
    capsys.readouterr()
    report = next(output.glob("Reports/*/results.json"))
    destination = tmp_path / "ocr"
    args = ["move-ocr", "--report", str(report), "-o", str(destination)]
    assert source_transfer(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert [row["operation"] for row in plan["rows"]] == ["copy"]
    assert not destination.exists()
    assert source_transfer([*args, "--apply", plan["plan"]]) == 0
    assert next(destination.rglob("scan.png")).read_bytes() == image
    assert archive.exists() and other.exists() and completed.exists()

    args = ["move-complete", "--report", str(report), "-o", str(tmp_path / "done")]
    capsys.readouterr()
    assert source_transfer(args) == 0
    plan = json.loads(capsys.readouterr().out)
    assert source_transfer([*args, "--apply", plan["plan"]]) == 0
    assert not completed.exists()
    assert (
        next((tmp_path / "done").rglob("original.txt")).read_text()
        == "Original readable text"
    )
    assert other.exists()


def test_move_leaves_original_when_new_destination_ancestor_cannot_be_synced(
    tmp_path, monkeypatch
):
    from markitdown import source_organization

    original = tmp_path / "source.txt"
    original.write_text("original data")
    journal = tmp_path / "journal"
    journal.mkdir()
    destination = tmp_path / "output" / "moved"
    entries = [candidate(original, "contracts/2025/source.txt")]
    preview = organize_originals(entries, destination, move=True)

    def cannot_sync_parent(path):
        if path == destination.parent:
            raise OSError("Could not sync a parent directory")

    monkeypatch.setattr(source_organization, "_sync_directory", cannot_sync_parent)
    applied = organize_originals(
        entries,
        destination,
        move=True,
        expected_plan=preview["plan"],
        journal_dir=journal,
    )
    assert applied["rows"][0]["status"] == "io_error"
    assert original.read_text() == "original data"
    assert '"event": "claim"' not in Path(applied["journal"]).read_text()
    retry = organize_originals(entries, destination, move=True)
    applied = organize_originals(
        entries,
        destination,
        move=True,
        expected_plan=retry["plan"],
        journal_dir=journal,
    )
    assert applied["rows"][0]["status"] == "io_error"
    assert original.read_text() == "original data"
