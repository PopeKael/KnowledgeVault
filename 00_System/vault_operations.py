"""Current v2 operational paths and read-only unresolved-state projection."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DATA_REL = Path("00_System/Data/vault-v2")
REPORT_REL = Path("Reports/vault-v2")
REVIEW_REL = Path("Review/vault-v2-human-review.json")
REBUILD_REL = Path("00_System/Data/full-vault-rebuild-v2")


def read_json(path: Path, default: Any = None) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else default


def daily_states(root: Path) -> list[tuple[Path, dict]]:
    base = root / DATA_REL
    paths = [base / "daily-current/state.json", *sorted((base / "daily").glob("*/state.json"))]
    states = [(path, read_json(path)) for path in paths if path.is_file()]
    return sorted(states, key=lambda item: (item[1].get("updated_at") or item[1].get("created_at") or "", str(item[0])))


def current_unresolved(root: Path) -> list[dict[str, Any]]:
    """Combine the rebuild baseline with newer daily outcomes; never read v1 audits."""
    base = root / REBUILD_REL
    catalogue = read_json(base / "catalogue.json", {"records": []})
    records = {row["relative_path"]: row for row in catalogue["records"]}
    lineage = read_json(base / "revision-lineage.json", {"groups": []})
    active_paths = {group["active_path"] for group in lineage["groups"]}
    latest: dict[str, dict] = {}
    for failure in read_json(base / "failures.json", []):
        record = records.get(failure["path"])
        if not record or (active_paths and failure["path"] not in active_paths):
            continue
        sid = record["stable_source_id"]
        status = failure.get("reingest_status") or failure["status"]
        latest[sid] = {**failure, "stable_source_id": sid, "outcome_status": status,
                       "canonical_content_sha256": record["canonical_content_sha256"],
                       "state_reference": (base / "failures.json").relative_to(root).as_posix()}
    baseline_time = read_json(base / "checkpoint.json", {}).get("updated_at", "")
    moves = {row["stable_source_id"]: row for row in read_json(root / REPORT_REL / "daily-movement.json", [])}
    for path, state in daily_states(root):
        if baseline_time and (state.get("updated_at") or state.get("created_at") or "") <= baseline_time:
            continue
        for sid, item in state["completed"].items():
            outcome, record = item["outcome"], item["record"]
            status = outcome["status"]
            if status == "accepted" or (status == "rejected_content" and
                    outcome.get("source_assessment", {}).get("kind") in {"empty", "corrupt"}):
                latest.pop(sid, None)
                continue
            move = moves.get(sid, {})
            current_path = (move.get("new_path") if move.get("content_sha256") == record["canonical_content_sha256"]
                            else None) or record["relative_path"]
            latest[sid] = {"stable_source_id": sid, "path": current_path,
                           "canonical_content_sha256": record["canonical_content_sha256"],
                           "reason": outcome.get("reason"), "outcome_status": status,
                           "retryable": status == "retryable_processing_failure",
                           "review_required": status in {"manual_review", "partial_requires_review"},
                           "state_reference": path.relative_to(root).as_posix()}
    accepted_hashes = {row.get("content_sha256") for row in read_json(root / "00_System/library.json", [])
                       if row.get("workflow_status") == "accepted" and row.get("retrieval_status") == "active"}
    return sorted((row for row in latest.values() if row["canonical_content_sha256"] not in accepted_hashes),
                  key=lambda row: (row["path"].casefold(), row["stable_source_id"]))
