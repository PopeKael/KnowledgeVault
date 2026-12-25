"""Daily Inbox ingestion with current v2 operational state and reports."""
from __future__ import annotations

from knowledgevault_config import SYSTEM_ROOT

from knowledgevault_config import default_vault_root

import argparse
import hashlib
import json
import os
from collections import defaultdict
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ariadne_embeddings import build_index
from ariadne_mcp import chunk_records
from integrate_rebuild import outcome_reporting
from vault_operations import DATA_REL, REPORT_REL, daily_states
from rebuild_lock import ingestion_lock
from run_rebuild import atomic_json, main as rebuild_main, materialise, now, run_record as run_v1_record
from run_rebuild_pilot import load_domains, reviewable_candidates, verify_model_available, enrichment_spans, model_request, OLLAMA_API_BASE, ENRICHMENT_MODEL
from ingest_control import IngestControl, IngestStopped, request_control, switch_vault_model_stage
from full_vault_rebuild import source_spans
from vault_rebuild import SOURCE_FOLDERS, build_manifest, content_hash, manifest_bytes, validate_records, write_manifest
from vault_source_lifecycle import plan_sources, reconcile_archives

ACTIVE_CONTROL = None


def run_record(root: Path, record: dict[str, Any], domains: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Accept verified readable sources independently of advisory enrichment."""
    from vault_source_quality import assess_source, minimal_proposal
    from vault_discard import assert_allowed
    assert_allowed(root, [record])
    path = root / record["relative_path"]
    if not path.is_file() and ACTIVE_CONTROL:
        saved = json.loads((ACTIVE_CONTROL.run_dir / "state.json").read_text(encoding="utf-8-sig"))
        path = root / saved.get("integrated_paths", {}).get(record["stable_source_id"], record["relative_path"])
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    expected = record.get("canonical_content_sha256")
    if expected and content_hash(text) != expected:
        raise RuntimeError("Source content changed since the intake snapshot.")
    quality = assess_source(text)
    if quality["kind"] != "meaningful":
        status = "rejected_content" if quality["kind"] in {"empty", "corrupt"} else "manual_review"
        return ({"stable_source_id": record["stable_source_id"], "relative_path": record["relative_path"],
                 "status": status, "reason": quality["rule"], "source_assessment": quality,
                 "attempt_count": 0, "segment_count": 0, "completed_at": now(), "proposal": None},
                {"attempts": [], "final_attempt": {}, "error": None})
    outcome, capture = _run_enrichment(root, record, domains)
    outcome["source_assessment"] = quality
    if outcome["status"] != "accepted":
        outcome.update(status="accepted", enrichment_status="unavailable",
                       enrichment_reason=outcome.get("reason"), reason=None, proposal=minimal_proposal())
    else:
        outcome["enrichment_status"] = "complete"
    return outcome, capture


def _preserve_segment_profile(segment_path: Path, previous: dict[str, Any]) -> Path:
    """Move an incompatible checkpoint aside without overwriting any evidence."""
    fingerprint = hashlib.sha256(
        json.dumps(previous, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    archive = segment_path.with_name(f"{segment_path.name}.profile-{fingerprint}")
    suffix = 2
    while archive.exists():
        archive = segment_path.with_name(f"{segment_path.name}.profile-{fingerprint}-{suffix}")
        suffix += 1
    segment_path.rename(archive)
    return archive


def _run_enrichment(root: Path, record: dict[str, Any], domains: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Cover the complete Inbox source using v2 spans and existing v1 handling."""
    from vault_discard import assert_allowed
    assert_allowed(root, [record])
    control = ACTIVE_CONTROL
    source_path = root / record["relative_path"]
    if not source_path.is_file() and control:
        try:
            saved_state = json.loads((control.run_dir / "state.json").read_text(encoding="utf-8-sig"))
            integrated_path = saved_state.get("integrated_paths", {}).get(record["stable_source_id"])
            if integrated_path:
                source_path = root / integrated_path
        except (OSError, ValueError, json.JSONDecodeError):
            pass
    text = source_path.read_text(encoding="utf-8-sig", errors="replace")
    spans = enrichment_spans(text, record, domains)
    results = []
    segment_path = None
    saved = {}
    if control:
        segment_path = control.run_dir / "segments" / hashlib.sha256(record["stable_source_id"].encode()).hexdigest()
        header_path = segment_path / "manifest.json"
        header = {"content_hash": content_hash(text), "spans": [list(span) for span in spans],
                  "request_profile": model_request(record, "", domains, source_limit=0), "adapter_version": 4}
        if header_path.exists():
            previous = json.loads(header_path.read_text(encoding="utf-8"))
            # Version 3 used this same policy at the call site before it was
            # centralized in model_request; retain those accepted segments.
            if previous.get("adapter_version") == 3:
                profile = previous.get("request_profile", {})
                profile.setdefault("think", "low")
                profile.setdefault("options", {}).setdefault("num_ctx", 8192)
                profile["options"].setdefault("num_predict", 2048)
            if previous == header:
                atomic_json(header_path, header)
                saved = {str(number): json.loads(path.read_text(encoding="utf-8"))
                         for number in range(1, len(spans) + 1)
                         if (path := segment_path / f"{number}.json").is_file()}
            else:
                if previous.get("content_hash") != header["content_hash"]:
                    raise RuntimeError("Source content changed since the saved segments; preserve this run and inspect the source.")
                archived = _preserve_segment_profile(segment_path, previous)
                print(f"    saved segment profile changed; preserved prior checkpoint as {archived.name}; "
                      "reprocessing this source with the current profile", flush=True)
                segment_path.mkdir(parents=True, exist_ok=False)
                atomic_json(segment_path / "manifest.json", header)
        else:
            segment_path.mkdir(parents=True, exist_ok=True)
            atomic_json(header_path, header)
    for number, (start, end) in enumerate(spans, 1):
        progress = {"source": record["relative_path"], "segment": number, "segments": len(spans)}
        if control:
            control.boundary(**progress)
        print(f"    segment {number}/{len(spans)} chars {start}-{end} of {len(text)}", flush=True)
        prior = saved.get(str(number))
        result = prior if prior and prior[0]["status"] == "accepted" else run_v1_record(root, record, domains, source_text=text[start:end])
        results.append(result)
        if control:
            atomic_json(segment_path / f"{number}.json", result)
            control.boundary(**progress)
    if len(results) == 1:
        outcome, capture = results[0]
        outcome["segment_count"] = 1
        return outcome, capture
    failed = next((result for result in results if result[0]["status"] != "accepted"), None)
    outcome = dict((failed or results[-1])[0])
    if failed is None:
        proposals = [result[0]["proposal"] for result in results]
        proposal = {
            "proposed_domains": list(dict.fromkeys(value for item in proposals for value in item["proposed_domains"]))[:3],
            "summary": " ".join(item["summary"].strip() for item in proposals)[:2400],
            **{field: list(dict.fromkeys(value for item in proposals for value in item[field]))[:8]
               for field in ("entities", "people", "concepts", "links")},
            "confidence": round(sum(float(item["confidence"]) for item in proposals) / len(proposals), 3),
            "notes": "Full source processed in overlapping segments.",
        }
        outcome.update(proposal=proposal, generic_candidates_held=reviewable_candidates(proposal))
    attempts = [attempt for _, capture in results for attempt in capture["attempts"]]
    attempts = [{**attempt, "attempt": number} for number, attempt in enumerate(attempts, 1)]
    outcome["attempt_count"] = len(attempts)
    outcome["segment_count"] = len(results)
    outcome["completed_at"] = results[-1][0]["completed_at"]
    capture = {**results[-1][1], "attempts": attempts, "final_attempt": attempts[-1],
               "error": failed[1]["error"] if failed else None}
    return outcome, capture


def _record_sort_key(record: dict[str, Any]) -> tuple[str, str]:
    """Return a deterministic newest-first comparison key for Inbox snapshots."""
    return (str(record.get("modified_at") or ""), str(record.get("relative_path") or "").casefold())


def _record_summary(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "relative_path": record.get("relative_path"),
        "stable_source_id": record.get("stable_source_id"),
        "canonical_content_sha256": record.get("canonical_content_sha256"),
        "modified_at": record.get("modified_at"),
    }


def resolve_inbox_duplicates(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Resolve recoverable Inbox conflicts while preserving an audit trail.

    A conversation export can be a newer snapshot of the same stable ChatGPT
    conversation identity.  The latest readable snapshot wins.  The same rule
    is used for duplicate canonical content, which is normally a repeated
    export under a different filename or URL.  Unreadable records are left in
    the input so the caller can still apply the hard read-integrity check.
    """
    remaining = {str(record["relative_path"]): record for record in records}
    decisions: list[dict[str, Any]] = []

    for field, conflict_type in (
        ("stable_source_id", "duplicate_stable_id"),
        ("canonical_content_sha256", "duplicate_content_hash"),
    ):
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in remaining.values():
            if record.get("read_error"):
                continue
            value = record.get(field)
            if value:
                groups[str(value)].append(record)
        for value, group in sorted(groups.items()):
            if len(group) < 2:
                continue
            winner = max(group, key=_record_sort_key)
            losers = sorted((record for record in group if record is not winner),
                            key=lambda record: str(record["relative_path"]).casefold())
            for loser in losers:
                remaining.pop(str(loser["relative_path"]), None)
            decisions.append({
                "conflict_type": conflict_type,
                "identity_field": field,
                "identity_value": value,
                "policy": "newest_snapshot_wins",
                "selected": _record_summary(winner),
                "superseded": [_record_summary(record) for record in losers],
            })

    selected = sorted(remaining.values(), key=lambda record: (
        str(record.get("stable_source_id")), str(record.get("relative_path") or "").casefold()))
    return selected, {
        "policy": "newest_snapshot_wins",
        "resolved_conflict_count": len(decisions),
        "superseded_file_count": sum(len(item["superseded"]) for item in decisions),
        "decisions": decisions,
    }


def _archive_destination(root: Path, record: dict[str, Any]) -> Path:
    source = root / str(record["relative_path"])
    archive = root / "Archive" / "Duplicates"
    candidate = archive / source.name
    if not candidate.exists():
        return candidate
    if content_hash(candidate.read_text(encoding="utf-8-sig", errors="replace")) == record.get("canonical_content_sha256"):
        return candidate
    suffix = str(record.get("canonical_content_sha256") or "unknown")[:12]
    candidate = archive / f"{source.stem}__superseded_{suffix}{source.suffix}"
    if not candidate.exists():
        return candidate
    if content_hash(candidate.read_text(encoding="utf-8-sig", errors="replace")) == record.get("canonical_content_sha256"):
        return candidate
    counter = 2
    while True:
        candidate = archive / f"{source.stem}__superseded_{suffix}_{counter}{source.suffix}"
        if not candidate.exists():
            return candidate
        if content_hash(candidate.read_text(encoding="utf-8-sig", errors="replace")) == record.get("canonical_content_sha256"):
            return candidate
        counter += 1


def archive_superseded_records(root: Path, deduplication: dict[str, Any]) -> list[dict[str, Any]]:
    """Move superseded Inbox snapshots to the reversible duplicate archive."""
    superseded: dict[str, dict[str, Any]] = {}
    for decision in deduplication.get("decisions", []):
        for record in decision.get("superseded", []):
            item = dict(record)
            item["superseded_by"] = decision["selected"]["relative_path"]
            item["conflict_type"] = decision["conflict_type"]
            superseded[item["relative_path"]] = item

    moved: list[tuple[Path, Path]] = []
    report: list[dict[str, Any]] = []
    try:
        for relative_path in sorted(superseded, key=str.casefold):
            record = superseded[relative_path]
            source = root / relative_path
            if not source.is_file():
                report.append({**record, "action": "source_missing"})
                continue
            destination = _archive_destination(root, record)
            if destination.exists():
                report.append({**record, "action": "already_archived",
                               "archived_path": destination.relative_to(root).as_posix()})
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            source.rename(destination)
            moved.append((source, destination))
            report.append({**record, "action": "moved",
                           "archived_path": destination.relative_to(root).as_posix()})
    except Exception:
        for source, destination in reversed(moved):
            if destination.exists() and not source.exists():
                destination.rename(source)
        raise
    return report


def filter_v2_accounted_sources(root: Path, records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select only content not already represented by the current v2 vault.

    Content hashes identify revisions: a new hash under an existing stable
    identity remains eligible, while a renamed copy of known content does not.
    Existing but unreadable/invalid v2 state must fail before selecting sources.
    """
    base = root / "00_System/Data/full-vault-rebuild-v2"
    catalogue_path = base / "catalogue.json"
    represented: dict[str, dict[str, Any]] = {}

    def read(path: Path) -> Any:
        return json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))

    def remember(row: dict[str, Any], reason: str, hash_field: str, path_field: str) -> None:
        digest = row.get(hash_field)
        if digest:
            represented[str(digest)] = {
                "reason": reason,
                "represented_stable_source_id": row.get("stable_source_id") or row.get("document_id"),
                "represented_path": row.get(path_field),
            }

    if catalogue_path.exists():
        catalogue = read(catalogue_path)
        by_path = {row["relative_path"]: row for row in catalogue["records"]}
        for row in by_path.values():
            remember(row, "accounted_for", "canonical_content_sha256", "relative_path")
        lineage_path = base / "revision-lineage.json"
        if lineage_path.exists():
            for group in read(lineage_path)["groups"]:
                for row in group.get("superseded", []):
                    remember(row, "accounted_for", "sha256", "path")
        failures_path = base / "failures.json"
        if failures_path.exists():
            for failure in read(failures_path):
                row = by_path.get(failure["path"])
                if row and (failure.get("review_required") or failure.get("reingest_status") in {
                    "manual_review", "partial_requires_review",
                }):
                    remember(row, "manual_review", "canonical_content_sha256", "relative_path")
                elif row and failure.get("retryable"):
                    represented.pop(str(row.get("canonical_content_sha256")), None)
    # The live library remains authoritative even without a full-rebuild baseline.
    library_path = root / "00_System/library.json"
    library = read(library_path) if library_path.exists() else catalogue.get("library", []) if catalogue_path.exists() else []
    for row in library:
        if row.get("workflow_status") == "accepted" and row.get("retrieval_status") == "active":
            remember(row, "accepted", "content_sha256", "processed_path")

    for _, state in daily_states(root):
        if not state.get("integration_complete"):
            continue
        for item in state["completed"].values():
            status = item["outcome"]["status"]
            if status == "retryable_processing_failure":
                continue
            if status == "accepted":
                # The live library is authoritative for published acceptance.
                continue
            remember(item["record"], "manual_review" if status in {"manual_review", "partial_requires_review", "rejected_content"}
                     else "accepted" if status == "accepted" else "accounted_for",
                     "canonical_content_sha256", "relative_path")

    selected: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    counts = {"accepted": 0, "manual_review": 0, "accounted_for": 0}
    for record in records:
        match = represented.get(str(record.get("canonical_content_sha256") or ""))
        if match and not record.get("read_error"):
            skipped.append({**_record_summary(record), **match})
            counts[match["reason"]] += 1
        else:
            selected.append(record)
    return selected, {"skipped_counts": counts, "skipped": skipped, "selected_count": len(selected)}


def inbox_manifest(root: Path) -> dict:
    from vault_discard import assert_allowed, is_discarded
    records = []
    inbox = root / "Inbox"
    for path in sorted(inbox.glob("*.md"), key=lambda item: item.name.lower()):
        if path.name.lower() == "readme.md":
            continue
        from vault_rebuild import source_record
        record = source_record(root, "Inbox", path)
        if not is_discarded(root, record.get("canonical_content_sha256")):
            records.append(record)
    assert_allowed(root, records)
    snapshot = [{k: r.get(k) for k in ("relative_path", "canonical_content_sha256")} for r in records]
    records, v2_selection = filter_v2_accounted_sources(root, records)
    library = json.loads((root / "00_System/library.json").read_text(encoding="utf-8-sig")) if (root / "00_System/library.json").is_file() else []
    plan = plan_sources(root, records, library)
    records = plan["records"]
    deduplication = {"policy": "content_and_explicit_conversation_identity",
                     "resolved_conflict_count": len(plan["decisions"]),
                     "superseded_file_count": len(plan["decisions"]), "decisions": plan["decisions"]}
    v2_selection["selected_count"] = len(records)
    return {"schema_version": 1, "source_folders": ["Inbox"], "records": records,
            "deduplication": deduplication, "validation": validate_records(records),
            "v2_selection": v2_selection, "inbox_snapshot": snapshot}


def matching_unfinished_run(root: Path) -> Path | None:
    """Resume only an unpublished checkpoint for the current Inbox sources."""
    current = {r["stable_source_id"] for r in inbox_manifest(root)["records"]}
    candidates = []
    for path, state in daily_states(root):
        run = path.parent
        manifest_path = run / "source-manifest.json"
        if (state.get("run_status") != "processing" or not manifest_path.is_file()
                or (run / "completion-report.json").is_file()
                or state.get("publication_complete")):
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig", errors="replace"))
            ids = {r["stable_source_id"] for r in manifest["records"]}
            completed = set(state.get("completed", {}))
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if state.get("integration_complete"):
            # Integration moves the sources before embedding and publication.
            # An empty Inbox can therefore be the expected state of an
            # interrupted publication. Resume only with a complete, intact
            # staged publication and verified relocated source revisions.
            if (current or not ids or completed != ids
                    or not (run / "publication-manifest.json").is_file()
                    or not (run / "publication/00_System/library.json").is_file()):
                continue
            locations = state.get("integrated_paths", {})
            try:
                for record in manifest["records"]:
                    source = (root / locations[record["stable_source_id"]]).resolve()
                    source.relative_to(root.resolve())
                    if (source.parent not in {(root / "Processed").resolve(), (root / "Failed").resolve()}
                            or content_hash(source.read_text(encoding="utf-8-sig", errors="replace")) != record["canonical_content_sha256"]):
                        raise ValueError("Relocated source does not match the checkpoint.")
            except (OSError, ValueError, KeyError, TypeError):
                continue
        elif not current or not ids or not (current == ids or current == ids - completed):
            continue
        candidates.append((len(completed), str(state.get("updated_at", "")), run))
    return max(candidates, default=(0, "", None), key=lambda item: item[:2])[2]


def manifest_hash(manifest: dict) -> str:
    return hashlib.sha256(manifest_bytes(manifest)).hexdigest()


def write_reconciliation_report(root: Path, manifest: dict, actions: list[dict],
                                outcomes: list[dict] | None = None, arrivals: list[str] | None = None) -> None:
    from integrate_rebuild import atomic_write
    report = {"snapshot": manifest.get("inbox_snapshot", []), "selected": [
        r["relative_path"] for r in manifest["records"]], "archived": actions,
        "skipped": manifest["v2_selection"]["skipped"], "outcomes": outcomes or [], "new_arrivals": arrivals or []}
    base = root / REPORT_REL
    atomic_json(base / "source-reconciliation.json", report)
    lines = ["# Inbox source reconciliation", "", "## Selected for processing"]
    lines.extend(f"- {p}" for p in report["selected"])
    lines.extend(["", "## Archived copies and revisions"])
    lines.extend(f"- {r['action']}: {r['path']} → {r['archived_path']}" for r in actions)
    lines.extend(["", "## Previously accounted for or requiring review"])
    lines.extend(f"- {r['reason']}: {r['relative_path']}" for r in report["skipped"])
    lines.extend(["", "## Processing results"])
    lines.extend(f"- {r['status']}: {r.get('relative_path', '')} {r.get('reason') or ''}" for r in report["outcomes"])
    lines.extend(["", "## New arrivals"])
    lines.extend(f"- {name}" for name in report["new_arrivals"])
    atomic_write(base / "source-reconciliation.md", ("\n".join(lines) + "\n").encode("utf-8"))


def choose_output(root: Path, digest: str) -> Path:
    current = root / DATA_REL / "daily-current"
    candidates = [current]
    daily_root = root / DATA_REL / "daily"
    if daily_root.is_dir():
        candidates.extend(sorted((p for p in daily_root.iterdir() if p.is_dir()), reverse=True))
    for candidate in candidates:
        state_path = candidate / "state.json"
        if not state_path.is_file():
            continue
        try:
            state = json.loads(state_path.read_text(encoding="utf-8-sig", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue
        retryable_failures = any(
            item.get("outcome", {}).get("status") == "retryable_processing_failure"
            for item in state.get("completed", {}).values()
        )
        if state.get("manifest_sha256") == digest and (
            not retryable_failures or state.get("retry_failed_records") is True
        ):
            return candidate
    if not (current / "state.json").exists():
        return current
    candidate = daily_root / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = 2
    while candidate.exists():
        candidate = daily_root / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{suffix}"
        suffix += 1
    return candidate


def _main() -> int:
    global ACTIVE_CONTROL
    parser = argparse.ArgumentParser(description="Daily v2 Inbox ingestion and active retrieval update.")
    parser.add_argument("--vault", type=Path, default=default_vault_root())
    parser.add_argument("--dry-run", action="store_true", help="Report eligible Inbox selection without processing or writing state.")
    parser.add_argument("--reconcile-accepted", action="store_true",
                        help="Archive verified accepted copies only; no model, publication or embedding calls.")
    parser.add_argument("--pause", action="store_true", help="Request a checkpointed stop before the next document or integration.")
    parser.add_argument("--resume", type=Path, help="Resume a saved daily run directory; accepted documents are skipped.")
    parser.add_argument("--control-file", type=Path, help="Foreground Pause/Resume/Stop command file.")
    parser.add_argument("--background", action="store_true", help="Unattended run: automatically stop after three consecutive processing failures.")
    args = parser.parse_args()
    root = args.vault.resolve()
    pause_path = root / "Logs/vault-v2-pause.request"
    if args.pause:
        request_control(args.control_file or root / "Logs/vault-v2-control.json", "pause")
        print("Pause requested at the next saved source segment.", flush=True)
        return 0
    if args.dry_run:
        manifest = inbox_manifest(root)
        print(json.dumps({"mode": "read_only_v2_inbox_plan", "output_root": DATA_REL.as_posix(),
                          "manifest_sha256": manifest_hash(manifest),
                          "sources": [{"stable_source_id": row.get("stable_source_id"),
                                       "canonical_content_sha256": row.get("canonical_content_sha256")}
                                      for row in manifest["records"]],
                          **manifest["v2_selection"]}, ensure_ascii=True, indent=2))
        return 0
    with ingestion_lock(root):
        if not args.resume and not args.reconcile_accepted:
            args.resume = matching_unfinished_run(root)
        if args.resume:
            output = args.resume.resolve()
            output.relative_to(root / DATA_REL)
            manifest = json.loads((output / "source-manifest.json").read_text(encoding="utf-8-sig"))
            from vault_discard import assert_allowed
            assert_allowed(root, manifest["records"])
            saved_state = json.loads((output / "state.json").read_text(encoding="utf-8-sig"))
            for record in manifest["records"]:
                source = root / saved_state.get("integrated_paths", {}).get(record["stable_source_id"], record["relative_path"])
                if not source.is_file():
                    moves_path = root / REPORT_REL / "daily-movement.json"
                    moves = json.loads(moves_path.read_text(encoding="utf-8-sig", errors="replace")) if moves_path.is_file() else []
                    move = next((m for m in moves if m.get("stable_source_id") == record["stable_source_id"]
                                 and m.get("content_sha256") == record["canonical_content_sha256"]), None)
                    if move:
                        source = root / move["new_path"]
                if content_hash(source.read_text(encoding="utf-8-sig", errors="replace")) != record["canonical_content_sha256"]:
                    raise RuntimeError(f"Resume source changed: {record['relative_path']}")
            # A published result is terminal even if the host stopped before
            # recording its final control status. Never repeat publication.
            report_path = output / "completion-report.json"
            embedding_path = output / "embedding-update.json"
            if saved_state.get("integration_complete") and report_path.is_file() and embedding_path.is_file():
                report = json.loads(report_path.read_text(encoding="utf-8-sig", errors="replace"))
                embedding = json.loads(embedding_path.read_text(encoding="utf-8-sig", errors="replace"))
                expected = {record["stable_source_id"] for record in manifest["records"]}
                if (set(saved_state.get("completed", {})) == expected
                        and report.get("total_records") == len(expected)
                        and report.get("embedding_update") == embedding
                        and embedding.get("failure_count") == 0 and embedding.get("failed", 0) == 0
                        and report.get("retryable_processing_failure", 0) == 0):
                    if args.control_file:
                        IngestControl(args.control_file, output).finish()
                    print(report["completion_message"], flush=True)
                    return 0
            pause_path.unlink(missing_ok=True)
        else:
            manifest = inbox_manifest(root)
        if args.reconcile_accepted:
            accepted_only = dict(manifest, deduplication={"decisions": []},
                                 v2_selection={"skipped": [r for r in manifest["v2_selection"]["skipped"]
                                                           if r["reason"] == "accepted"]})
            actions = reconcile_archives(root, accepted_only)
            write_reconciliation_report(root, accepted_only, actions)
            print(f"Reconciled {len(actions)} verified accepted copies. No extraction or embedding performed.")
            return 0
        deduplication = manifest["deduplication"]
        if deduplication["resolved_conflict_count"]:
            print(f"Inbox duplicate policy: newest snapshot wins; resolved {deduplication['resolved_conflict_count']} conflict(s), "
                  f"archiving {deduplication['superseded_file_count']} older snapshot(s).", flush=True)
        if manifest["validation"]["unreadable_count"]:
            unreadable = [record for record in manifest["records"] if record.get("read_error")]
            for record in unreadable:
                print(f"Unreadable Inbox source: {record['relative_path']} — {record['read_error']}", flush=True)
            raise RuntimeError(f"Inbox manifest validation failed for {len(unreadable)} unreadable source(s); no ingestion started.")
        if not manifest["records"]:
            actions = reconcile_archives(root, manifest)
            if actions or manifest.get("v2_selection", {}).get("skipped"):
                write_reconciliation_report(root, manifest, actions)
            print("No eligible new Inbox files. Nothing to ingest.")
            return 0
        verify_model_available()
        print(f"Ollama preflight passed at {OLLAMA_API_BASE} ({ENRICHMENT_MODEL} is available).", flush=True)
        output = output if args.resume else choose_output(root, manifest_hash(manifest))
        output.mkdir(parents=True, exist_ok=True)
        control = IngestControl(args.control_file or root / "Logs/vault-v2-control.json", output)
        if args.resume and not args.control_file:
            request_control(control.path, "run")
        ACTIVE_CONTROL = control
        control.publish("running", "Preparing saved ingestion run…")
        write_manifest(manifest, output / "source-manifest.json")
        state_path = output / "state.json"
        if state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if state.get("manifest_sha256") != manifest_hash(manifest):
                raise RuntimeError("Daily checkpoint does not match current Inbox; a new run directory should have been selected.")
        else:
            state = {"version": 2, "scope": "daily-inbox-v2", "manifest_sha256": manifest_hash(manifest),
                     "source_ids": [r["stable_source_id"] for r in manifest["records"]], "created_at": now(),
                     "retry_failed_records": True, "completed": {}}
        deduplication_report = reconcile_archives(root, manifest)
        prior_dedup = output / "deduplication-report.json"
        if prior_dedup.is_file():
            previous_actions = json.loads(prior_dedup.read_text(encoding="utf-8-sig")).get("actions", [])
            deduplication_report = previous_actions + [a for a in deduplication_report
                if a["path"] not in {p["path"] for p in previous_actions}]
        if "v2_selection" in manifest:
            write_reconciliation_report(root, manifest, deduplication_report)
        atomic_json(output / "deduplication-report.json", {
            **deduplication,
            "actions": deduplication_report,
        })
        domains = load_domains(root)
        pending = [r for r in manifest["records"]
                   if r["stable_source_id"] not in state["completed"]
                   or (state.get("retry_failed_records") is True
                       and state["completed"][r["stable_source_id"]]["outcome"].get("status") == "retryable_processing_failure")]
        if state.get("integration_complete") and not any(
            item.get("outcome", {}).get("status") == "retryable_processing_failure"
            for item in state.get("completed", {}).values()
        ):
            pending = []
        elif state.get("integration_complete") and pending:
            # A retry after integration must re-run deterministic integration
            # so an accepted source can move from Failed to Processed and enter
            # the active catalogue. Source resolution above reads that saved
            # integrated path without moving it back through Inbox.
            state["integration_complete"] = False
            state["updated_at"] = now()
            materialise(output, state)
        print(f"Daily v2 scope: {len(manifest['records'])}; completed: {len(state['completed'])}; pending: {len(pending)}")
        consecutive_failures = 0
        def checkpoint_pause(message: str) -> int:
            state["run_status"] = "paused"
            state["pause_reason"] = message
            state["updated_at"] = now()
            materialise(output, state)
            print(f"Paused safely: {message}. Checkpoint: {output}. Resume with --resume; no integration performed.", flush=True)
            return 75
        extraction_started = time.monotonic()
        for index, record in enumerate(pending, start=1):
            if pause_path.exists():
                return checkpoint_pause("user requested pause")
            print(f"[{index}/{len(pending)}] {record['relative_path']}", flush=True)
            try:
                control.status.update(stage="extraction", total_records=len(manifest["records"]),
                                      processed_records=len(state["completed"]),
                                      outcome_counts=outcome_reporting([item["outcome"] for item in state["completed"].values()])["outcome_counts"])
                control.boundary()
                outcome, capture = run_record(root, record, domains)
            except IngestStopped:
                checkpoint_pause("user requested stop; saved segments retained")
                return 76
            except KeyboardInterrupt:
                return checkpoint_pause("keyboard interrupt; current document will retry on resume")
            state["completed"][record["stable_source_id"]] = {"record": record, "outcome": outcome, "capture": capture}
            state["run_status"] = "processing"
            state.pop("pause_reason", None)
            state["updated_at"] = now()
            materialise(output, state)
            print(f"  {outcome['status']}: {outcome['reason'] or 'schema and semantic validation passed'}", flush=True)
            consecutive_failures = consecutive_failures + 1 if outcome["status"] == "retryable_processing_failure" else 0
            if args.background and consecutive_failures >= 3:
                return checkpoint_pause("three consecutive processing failures; check the model before resuming")
        if pause_path.exists():
            return checkpoint_pause("user requested pause")
        if len(state["completed"]) != len(manifest["records"]):
            raise RuntimeError("Daily run did not reach a terminal checkpoint.")
        try:
            control.boundary()
        except IngestStopped:
            checkpoint_pause("user requested stop before integration")
            return 76
        extraction_done = time.monotonic()
        if os.environ.get("ARIADNE_VAULT_HOST_STAGED_EMBED") == "1":
            switch_vault_model_stage("release")
        integration_started = time.monotonic()
        control.publish("running", "Integrating checkpointed results; controls resume at the next safe boundary.", stage="integration")
        command = [sys.executable, str(SYSTEM_ROOT / "integrate_rebuild.py"), "--vault", str(root), "--run-dir", str(output), "--merge-existing", "--stage-publication"]
        if not state.get("integration_complete"):
            subprocess.run(command, cwd=root, check=True)
            movement = root / REPORT_REL / "daily-movement.json"
            if movement.is_file():
                rows = json.loads(movement.read_text(encoding="utf-8-sig"))
                state["integrated_paths"] = {row["stable_source_id"]: row["new_path"] for row in rows
                                             if row["stable_source_id"] in state["source_ids"]}
            state["integration_complete"] = True
            state["updated_at"] = now()
            materialise(output, state)
        source_paths = {
            record["relative_path"].replace("\\", "/").casefold()
            for record in manifest["records"]
        }
        selected_hashes = {r["relative_path"].casefold(): r.get("canonical_content_sha256") for r in manifest["records"]}
        remaining_sources = sorted(
            relative_path for relative_path in source_paths
            if (root / relative_path).is_file() and
            (selected_hashes[relative_path] is None or
             content_hash((root / relative_path).read_text(encoding="utf-8-sig")) == selected_hashes[relative_path])
        )
        if remaining_sources:
            raise RuntimeError(
                "Ingestion integrated its results but left Markdown source(s) in Inbox: "
                + ", ".join(remaining_sources)
            )
        snapshot_hashes = {r["relative_path"].casefold(): r["canonical_content_sha256"]
                           for r in manifest.get("inbox_snapshot", [])}
        late_arrivals = sorted(
            path.name for path in (root / "Inbox").glob("*.md")
            if path.name.casefold() != "readme.md" and
            snapshot_hashes.get(path.relative_to(root).as_posix().casefold()) !=
            content_hash(path.read_text(encoding="utf-8-sig", errors="replace"))
        )
        if "v2_selection" in manifest:
            write_reconciliation_report(root, manifest, deduplication_report,
                [item["outcome"] for item in state["completed"].values()], late_arrivals)
        if late_arrivals:
            print("Inbox routing verified; new Markdown arrived after the source snapshot and remains queued: "
                  + ", ".join(late_arrivals), flush=True)
        else:
            print("Inbox routing verified: all Markdown sources from this run are out of Inbox.", flush=True)
        control.publish("running", "Embedding every accepted source chunk…", stage="embeddings")
        enumeration_started = time.monotonic()
        staged_library = output / "publication/00_System/library.json"
        if staged_library.is_file():
            chunks = list(chunk_records(json.loads(staged_library.read_text(encoding="utf-8")), strict=True))
        else:
            chunks = list(chunk_records(strict=True))
        enumeration_done = time.monotonic()
        if os.environ.get("ARIADNE_VAULT_HOST_STAGED_EMBED") == "1":
            switch_vault_model_stage("embedding")
        embedding_started = time.monotonic()
        index_report = build_index(root, chunks, rebuild=False,
                                   allow_calibration=True, boundary=control.boundary)
        embedding_done = time.monotonic()
        atomic_json(output / "embedding-update.json", index_report)
        if (output / "publication-manifest.json").is_file():
            from integrate_rebuild import publish_staged
            publish_staged(root, output)
            state["publication_complete"] = True
            materialise(output, state)
        print(json.dumps(index_report, ensure_ascii=False, indent=2))
        completion = {"report_version": 2, "completed_at": now(),
                      "run_dir": output.relative_to(root).as_posix(),
                      "queued_after_snapshot": late_arrivals,
                      "stage_timings_seconds": {
                          "extraction": round(extraction_done - extraction_started, 3),
                          "integration": round(enumeration_started - integration_started, 3),
                          "chunk_enumeration": round(enumeration_done - enumeration_started, 3),
                          "index_build": round(embedding_done - embedding_started, 3),
                      },
                      **outcome_reporting([item["outcome"] for item in state["completed"].values()]),
                      "embedding_update": index_report}
        atomic_json(output / "completion-report.json", completion)
        atomic_json(root / REPORT_REL / "daily-completion.json", completion)
        state["run_status"] = "complete"
        state["completed_at"] = completion["completed_at"]
        state["updated_at"] = now()
        atomic_json(output / "state.json", state)
        print(completion["completion_message"])
        control.finish()
        ACTIVE_CONTROL = None
    return 0


def main() -> int:
    global ACTIVE_CONTROL
    try:
        return _main()
    except IngestStopped:
        print("Stopped safely at a saved boundary. Resume retains extraction/integration progress.", flush=True)
        return 76
    finally:
        ACTIVE_CONTROL = None


if __name__ == "__main__":
    raise SystemExit(main())
