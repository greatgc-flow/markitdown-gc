"""Organize originals identified by an explicit local batch report."""

import argparse
import json
from pathlib import Path

from ._local_batch import _path
from .source_organization import MAX_MANIFEST_BYTES, organize_originals

MODES = ("move-complete", "move-ocr", "copy-ocr", "move-pending")


def _candidates(report, files, mode):
    output = report.parents[2]
    for row in files:
        sha = row.get("sha256")
        source = row.get("source_path")
        if not sha or not source:
            continue
        item = {"source": source, "relative": row["source"], "sha256": sha}
        if mode == "move-complete":
            if row["status"] in {"saved", "reused"} and row.get("output_sha256"):
                note = output / row["output"]
                if not note.is_relative_to(output / "Complete"):
                    raise ValueError("Report contains an invalid Markdown destination.")
                yield {
                    **item,
                    "notes": [{"path": str(note), "sha256": row["output_sha256"]}],
                }
            continue
        if row["status"] not in {"review", "error"}:
            continue
        if row["reason"] == "archive_members_require_review":
            for member in row.get("members", ()):
                if member["reason"] == "ocr_required" and member.get("member_sha256"):
                    yield {
                        **item,
                        "relative": "/".join(
                            [item["relative"], *member["member_chain"]]
                        ),
                        "member": member["member_chain"],
                        "member_sha256": member["member_sha256"],
                    }
        elif mode == "move-pending" or row["reason"] == "ocr_required":
            yield item


def main(argv):
    parser = argparse.ArgumentParser(
        prog="markitdown-gc --organize-originals",
        description="Preview or apply a local transfer of original files.",
    )
    parser.add_argument("mode", choices=MODES)
    parser.add_argument(
        "--report",
        required=True,
        help="Local batch results.json written with --full-paths.",
    )
    parser.add_argument("-o", "--destination", required=True)
    parser.add_argument(
        "--apply",
        metavar="PLAN",
        help="Apply the identifier from an unchanged preview.",
    )
    args = parser.parse_args(argv)
    try:
        report = _path(args.report)
        if report.name != "results.json" or report.parent.parent.name != "Reports":
            raise ValueError("Select the original Reports/<run>/results.json file.")
        with report.open("rb") as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ValueError("The report exceeds the maximum supported size.")
        data = json.loads(raw)
        files = data["files"]
        if (
            data["schema"] != 1
            or data["mode"] != "convert"
            or not isinstance(files, list)
        ):
            raise ValueError("Select a local conversion report.")
        if files and not all("source_path" in row for row in files):
            raise ValueError("Create a new conversion report with --full-paths.")
        result = organize_originals(
            list(_candidates(report, files, args.mode)),
            _path(args.destination),
            move=args.mode != "copy-ocr",
            expected_plan=args.apply,
        )
    except (OSError, ValueError, KeyError, IndexError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False))
    if result["status"] == "plan_changed" or any(
        row["status"]
        not in {"ready", "identical_destination", "copied", "moved", "already_present"}
        for row in result["rows"]
    ):
        return 2
    return 0
