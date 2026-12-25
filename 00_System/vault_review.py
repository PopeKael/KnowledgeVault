"""Human decisions for v2 ingestion exceptions. Source files are never deleted."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from vault_operations import current_unresolved, read_json
from vault_rebuild import content_hash
from run_rebuild import atomic_json

HISTORY = Path("00_System/Data/vault-v2/review-decisions")
TERMINAL = {"retain", "archive", "retry", "discard", "quarantine"}


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def key(row):
    return hashlib.sha256((row["stable_source_id"] + "\n" + row["canonical_content_sha256"]).encode()).hexdigest()


def source_file(root, row):
    path = (root / row["path"]).resolve()
    path.relative_to(root.resolve())
    if path.relative_to(root.resolve()).parts[0] not in {"Failed", "Processed", "Inbox"}:
        raise ValueError("Source is outside the managed source folders.")
    if not path.is_file() or content_hash(path.read_text(encoding="utf-8-sig", errors="replace")) != row["canonical_content_sha256"]:
        raise ValueError("Source is missing or changed. Inspect its provenance before resolving.")
    return path


def history(root):
    folder = root / HISTORY
    return sorted((read_json(p) for p in folder.glob("*.json")), key=lambda e: (e["at"], e["event_id"]))


def record_event(root, row, action, **extra):
    event = {"event_id": uuid.uuid4().hex, "at": timestamp(), "key": key(row),
             "stable_source_id": row["stable_source_id"], "content_sha256": row["canonical_content_sha256"],
             "source_path": row["path"], "action": action, **extra}
    atomic_json(root / HISTORY / (event["event_id"] + ".json"), event)
    return event


def queue(root):
    from vault_discard import blocks, pending_rows
    decisions = {}
    for event in history(root):
        if event["action"] in TERMINAL:
            decisions[event["key"]] = event
    blocked = blocks(root)
    rows = [dict(row, key=key(row)) for row in current_unresolved(root)
            if key(row) not in decisions and row["canonical_content_sha256"] not in blocked]
    rows.extend(dict(row, key=key(row), discard_pending=True) for row in pending_rows(root))
    # Recent daily exceptions appear first, with stable ordering within each run.
    return sorted(rows, key=lambda r: (r["state_reference"], r["path"]), reverse=True)


def source_record(root, row):
    state_path = (root / row["state_reference"]).resolve()
    state_path.relative_to(root.resolve())
    state = read_json(state_path, {})
    if isinstance(state, list):
        catalogue = read_json(root / "00_System/Data/full-vault-rebuild-v2/catalogue.json", {"records": []})
        record = next((r for r in catalogue["records"] if r.get("stable_source_id") == row["stable_source_id"]), {})
        return record, {}, {}
    item = state.get("completed", {}).get(row["stable_source_id"], {})
    return item.get("record", {}), item.get("outcome", {}), item.get("capture", {})


def detail(root, row):
    if row.get("discard_pending"):
        return dict(row, title=Path(row["path"]).stem, date=None, ingestion_at=None,
                    source="Discard is pending. The source may already be in Failed/Discarded.",
                    processing_status="Discard cleanup pending", explanation="A previous discard was interrupted.",
                    recommendation="Continue discard to finish verified cleanup.",
                    assessment={"layer": "cleanup", "problem": "A previous discard was interrupted.",
                    "source_note": "The revision is blocked from processing.", "recommendation": "Continue discard cleanup.",
                    "recommendation_reason": "Cleanup must finish before the review is resolved.",
                    "alternative": "Inspect the cleanup error before retrying.", "uncertainty": "Source availability may have changed.",
                    "evidence_summary": "A durable discard block exists."},
                    evidence={"retrieval_status": "Cleanup pending"})
    path = source_file(root, row)
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    record, outcome, capture = source_record(root, row)
    import re
    match = re.search(r'^title:\s*(.+)$', text[:4096], re.M)
    title = record.get("title") or (match.group(1).strip().strip('"') if match else path.stem)
    reason = row.get("reason") or outcome.get("reason") or "Unspecified validation result"
    explanation = {
        "policy_refusal_or_non_enrichment": "The generated summary matched a refusal phrase. This can also be a description of a refusal in the source. Inspect the source and captured summary.",
        "source_context_mismatch": "The summary may describe missing conversation context instead of the supplied source. Inspect the original.",
        "summary_too_short": "The generated summary was too short for the quality check.",
        "empty_model_response": "The model returned no final content.",
        "invalid_json_in_model_response": "The model returned invalid structured data.",
    }.get(reason, "The pipeline held this record for inspection. See the diagnostic reason below.")
    attempt = capture.get("final_attempt") or {}
    final_content = str(attempt.get("message_content") or "")
    source_body = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", text, count=1, flags=re.S)
    catalogue = read_json(root / "00_System/library.json", [])
    active = next((item for item in catalogue
                   if item.get("document_id") == row["stable_source_id"]
                   and item.get("content_sha256") == row["canonical_content_sha256"]), None)
    attempts = capture.get("attempts") or []
    prior_attempts = [{"attempt": item.get("attempt"), "error": item.get("error"),
                       "final_content": str(item.get("message_content") or "")[:1200],
                       "latency_ms": (item.get("metrics") or {}).get("latency_ms")}
                      for item in attempts[-8:]]
    evidence = {"reason": reason, "status": row.get("outcome_status"), "state_reference": row["state_reference"],
                "attempt_count": outcome.get("attempt_count"), "final_content": attempt.get("message_content"),
                "error": capture.get("error"), "previous_attempts": prior_attempts,
                "retrieval_status": active.get("retrieval_status") if active else "not active in catalogue",
                "processed_path": active.get("processed_path") if active else None}
    created = record.get("created") or record.get("published")
    if not created:
        created_match = re.search(r'^created:\s*(.+)$', text[:4096], re.M)
        created = created_match.group(1).strip().strip('"') if created_match else None
    layer = "validation" if reason in {"invalid_entities", "invalid_people", "invalid_domain_proposal"} else \
            "extraction" if reason in {"policy_refusal_or_non_enrichment", "empty_model_response", "invalid_json_in_model_response", "model_output_truncated"} else "pipeline classification"
    from vault_source_quality import assess_source
    quality = assess_source(text)
    kind = quality["kind"]
    recommended = "retain" if kind == "meaningful" else "quarantine" if kind in {"empty", "corrupt"} else None
    explanation = {
        "source_context_mismatch": "An enrichment summary matched a keyword rule for missing conversation context. The rule did not establish a source defect.",
        "policy_refusal_or_non_enrichment": "The generated summary matched a refusal check. The source may itself describe a refusal.",
        "summary_too_short": "The generated summary was shorter than the enrichment quality threshold.",
        "invalid_domain_proposal": "The model proposed a domain outside the allowed list.",
        "invalid_json_in_model_response": "The model response could not be parsed as the required JSON.",
    }.get(reason, "The recorded enrichment or validation stage did not produce an accepted proposal.")
    assessment = {
        "problem": explanation, "layer": "enrichment validation", "rule": reason,
        "source_kind": kind, "source_note": quality["evidence"],
        "recommended_action": recommended,
        "recommendation": "Retain and index the original without AI enrichment." if recommended == "retain" else
                          "Quarantine a preserved copy outside retrieval." if recommended == "quarantine" else
                          "Inspect the original and choose a disposition.",
        "confidence": "High" if recommended == "quarantine" else "Supported" if recommended == "retain" else "Uncertain",
        "recommendation_reason": ("The source hash matches and readable text is present. Enrichment failure does not invalidate the source."
                                 if recommended == "retain" else quality["evidence"]),
        "evidence_summary": "Recorded reason: " + str(reason) + ". Source check: " + quality["rule"] + ".",
        "alternative": "Inspect the original or defer the decision.",
        "uncertainty": "The source check establishes readability, not factual accuracy or topic quality.",
    }
    if any(item.get("document_id") == row["stable_source_id"] and
           item.get("content_sha256") != row["canonical_content_sha256"] for item in catalogue):
        assessment.update(recommended_action="defer", confidence="Uncertain",
                          recommendation="Defer while the conflicting active revision is inspected.",
                          recommendation_reason="The same source identity already has a different active content hash.")
    return dict(row, title=title, date=created, ingestion_at=outcome.get("completed_at"), source=text, explanation=explanation,
                processing_status=outcome.get("status", row.get("outcome_status", "historical status unavailable")),
                evidence=evidence,
                assessment=assessment, recommendation=assessment["recommendation"])


def copy_preserved(source, dest, expected):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if content_hash(dest.read_text(encoding="utf-8-sig", errors="replace")) != expected:
            raise ValueError("Destination collision; source was preserved.")
        return
    with dest.open("xb") as out, source.open("rb") as inp:
        shutil.copyfileobj(inp, out)
    if content_hash(dest.read_text(encoding="utf-8-sig", errors="replace")) != expected:
        raise ValueError("Copied source failed integrity verification.")


def require_outstanding(root, row):
    from vault_discard import assert_allowed
    assert_allowed(root, [row])
    if any(event["key"] == key(row) and event["action"] in TERMINAL for event in history(root)):
        raise ValueError("This source has already been resolved. Refresh the queue.")


def publish(root, row, proposal, mode):
    # Use the same incremental index and catalogue builder as ingestion.
    from integrate_rebuild import build_library
    from ariadne_embeddings import build_index, load_index, DEFAULT_MODEL
    from ariadne_mcp import chunk_records
    from rebuild_lock import ingestion_lock
    with ingestion_lock(root, operation="review"):
        require_outstanding(root, row)
        source = source_file(root, row)
        record, _, _ = source_record(root, row)
        if not record:
            raise ValueError("Original record metadata is unavailable.")
        library_path = root / "00_System/library.json"
        existing = read_json(library_path, [])
        prior_active = next((r for r in existing if r.get("document_id") == row["stable_source_id"]
                             and r.get("content_sha256") == row["canonical_content_sha256"]
                             and r.get("retrieval_status") == "active"), None)
        if prior_active:
            verified = retrieval_verification(root, row["stable_source_id"], row["canonical_content_sha256"])
            if not verified["verified"]:
                raise RuntimeError("A matching catalogue record exists, but its retrieval index could not be verified.")
            destination = prior_active.get("processed_path")
            if not destination:
                raise RuntimeError("The active catalogue record has no verified source path.")
            published_source = (root / destination).resolve()
            published_source.relative_to(root.resolve())
            if not published_source.is_file() or content_hash(published_source.read_text(encoding="utf-8-sig", errors="replace")) != row["canonical_content_sha256"]:
                raise RuntimeError("The active catalogue source file is missing or has changed.")
            record_event(root, row, mode, destination=destination,
                         index_report={"already_published": True}, retrieval=verified)
            return {"destination": destination, "index_report": {"already_published": True},
                    "retrieval": verified, "already_published": True}
        if any(r.get("document_id") == row["stable_source_id"] or
               r.get("content_sha256") == row["canonical_content_sha256"] for r in existing):
            raise ValueError("A conflicting active source exists. Refresh the queue and inspect its identity.")
        old_index = load_index(root)
        if old_index is None or old_index.get("model") != DEFAULT_MODEL:
            raise ValueError("A compatible existing index is required for incremental publication.")
        del old_index
        dest = root / "Processed" / source.name
        if dest.exists() and content_hash(dest.read_text(encoding="utf-8-sig", errors="replace")) != row["canonical_content_sha256"]:
            dest = dest.with_name(dest.stem + "--" + key(row)[:12] + dest.suffix)
        relative = dest.relative_to(root).as_posix()
        record_event(root, row, "publication_started", mode=mode, destination=relative)
        copy_preserved(source, dest, row["canonical_content_sha256"])
        sid = row["stable_source_id"]
        outcome = {"status": "accepted", "proposal": proposal, "completed_at": timestamp()}
        updated = build_library(root, [record], {sid: outcome}, {sid: {"new_path": relative}}, existing)
        for item in updated:
            if item["document_id"] == sid:
                item["review_disposition"] = mode
                item["retrieval_metadata"]["pipeline"] = "human-review-" + mode
        additions = [item for item in updated if item["document_id"] == sid]
        chunks = chunk_records(additions, strict=True)
        from vault_review_index import admitted_review_index
        with admitted_review_index():
            report = build_index(root, chunks, preserve_existing=True, allow_calibration=False)
        if report.get("failed", 0) or report.get("failure_count", 0):
            raise RuntimeError("Incremental embedding failed. Source remains preserved and review stays open.")
        atomic_json(library_path, updated)
        verified = retrieval_verification(root, sid, row["canonical_content_sha256"])
        if not verified["verified"]:
            raise RuntimeError("Publication completed, but catalogue and embedding verification did not pass. Review remains open.")
        record_event(root, row, mode, destination=relative, index_report=report, retrieval=verified)
        return {"destination": relative, "index_report": report, "retrieval": verified, "already_published": False}


def retrieval_verification(root, sid, source_hash):
    from ariadne_embeddings import load_index
    from ariadne_mcp import chunk_records
    library = read_json(root / "00_System/library.json", [])
    active = next((r for r in library if r.get("document_id") == sid
                   and r.get("content_sha256") == source_hash
                   and r.get("retrieval_status") == "active"), None)
    if not active:
        return {"catalogue_active": False, "indexed_chunks": 0, "expected_chunks": None,
                "verified": False}
    index = load_index(root)
    if not index:
        return {"catalogue_active": True, "indexed_chunks": 0, "expected_chunks": None,
                "verified": False}
    expected = list(chunk_records([active], strict=True))
    entries = [entry for entry in index.get("entries", {}).values()
               if entry.get("document_id") == sid and entry.get("document_content_hash") == source_hash]
    expected_ids = {(item.get("path"), item.get("chunk_id"), item.get("content_hash"), item.get("heading"))
                    for item in expected}
    valid_ids = {(item.get("path"), item.get("chunk_id"), item.get("content_hash"), item.get("heading"))
                 for item in entries if isinstance(item.get("embedding"), list)
                 and item.get("embedding") and item.get("path") == active.get("processed_path")}
    return {"catalogue_active": True, "indexed_chunks": len(valid_ids),
            "expected_chunks": len(expected), "index_model": index.get("model"),
            "verified": bool(expected_ids) and expected_ids == valid_ids}


def resolve(root, identifier, action, *, confirmed=False):
    rows = {r["key"]: r for r in queue(root)}
    if identifier not in rows:
        if action == "discard" and confirmed is True:
            from vault_discard import blocks
            previous = next((b for b in blocks(root).values() if b.get("review_key") == identifier and b.get("state") == "complete"), None)
            if previous:
                return {"action": "discard", "title": "Discarded document", "operation_status": "complete",
                        "review_resolved": True, "additional_action_required": False,
                        "outstanding_review_count": len(rows), "retrieval": {"verified": True, "catalogue_active": False},
                        **previous["result"]}
        raise ValueError("Record is no longer outstanding. Refresh the queue.")
    row = rows[identifier]
    if action == "discard":
        from vault_discard import discard
        if confirmed is not True:
            raise ValueError("Explicit confirmation is required to discard a document.")
        report = {"report_version": 1, "action": "discard", "title": Path(row["path"]).stem, "operations": []}
        try:
            result = discard(root, row, confirmed=True)
            report.update(result, operation_status="complete", review_resolved=True, additional_action_required=False,
                          outstanding_review_count=len(queue(root)), final_extraction_status="Source retained in Failed/Discarded",
                          retrieval={"verified": True, "catalogue_active": False, "detail": "Logical retrieval exclusion verified."},
                          operations=[{"operation": "Move and verify original source", "status": "verified"},
                                      {"operation": "Record disposition and verify retrieval exclusion", "status": "verified"}])
        except Exception as exc:
            report.update(operation_status="error", error=str(exc), review_resolved=False, additional_action_required=True,
                          outstanding_review_count=len(queue(root)), retrieval={"verified": False},
                          operations=[{"operation": "Logical discard", "status": "failed", "detail": str(exc)}])
        report["completed_at"] = timestamp()
        return report
    if row.get("discard_pending"):
        raise ValueError("Discard cleanup is pending. Continue the discard before using another action.")
    try:
        source = source_file(root, row)
        info = detail(root, row)
        record, prior_outcome, _ = source_record(root, row)
    except Exception as exc:
        report = {"report_version": 1, "key": identifier, "title": Path(row["path"]).stem,
                  "source_path": row["path"], "action": action, "review_reason": row.get("reason"),
                  "operations": [{"operation": action, "status": "failed", "detail": str(exc)}],
                  "operation_status": "error", "error": str(exc), "original_preserved": False,
                  "final_source_path": row["path"], "final_extraction_status": row.get("outcome_status"),
                  "retrieval": {"verified": False, "detail": "No retrieval change could be verified."},
                  "review_resolved": False, "additional_action_required": True,
                  "outstanding_review_count": len(queue(root)), "completed_at": timestamp()}
        record_event(root, row, "operation_report", report=report)
        return report
    title = info["title"]
    reason = info["evidence"]["reason"]
    report = {"report_version": 1, "key": identifier, "title": title,
              "source_path": row["path"], "date": info.get("date"),
              "ingestion_at": prior_outcome.get("completed_at"),
              "action": action,
              "review_reason": reason, "operations": [], "original_preserved": False,
              "final_extraction_status": prior_outcome.get("status", "historical outcome unavailable"),
              "retrieval": {"verified": False, "detail": "No retrieval change was requested."},
              "review_resolved": False, "additional_action_required": True}
    try:
        if action == "defer":
            record_event(root, row, "defer")
            report["operations"].append({"operation": "Record deferral", "status": "verified"})
        elif action == "archive":
            from rebuild_lock import ingestion_lock
            with ingestion_lock(root, operation="review"):
                require_outstanding(root, row)
                dest = root / "Archive/Review" / (key(row)[:12] + "--" + source.name)
                copy_preserved(source, dest, row["canonical_content_sha256"])
                if content_hash(dest.read_text(encoding="utf-8-sig", errors="replace")) != row["canonical_content_sha256"]:
                    raise RuntimeError("Archived copy failed integrity verification.")
                active_library = read_json(root / "00_System/library.json", [])
                if any(item.get("document_id") == row["stable_source_id"] and
                       item.get("content_sha256") == row["canonical_content_sha256"] and
                       item.get("retrieval_status") == "active" for item in active_library):
                    raise RuntimeError("An active catalogue entry still references this source; archive was not resolved.")
                record_event(root, row, "archive", destination=dest.relative_to(root).as_posix())
            report["final_source_path"] = dest.relative_to(root).as_posix()
            report["original_preserved"] = content_hash(source.read_text(encoding="utf-8-sig", errors="replace")) == row["canonical_content_sha256"]
            report["operations"].extend([
                {"operation": "Copy source to review archive", "status": "verified"},
                {"operation": "Verify archived and original source hashes", "status": "verified"},
                {"operation": "Exclude source from active retrieval", "status": "verified"}])
            report["retrieval"] = {"verified": True, "catalogue_active": False,
                                   "detail": "Archived outside active retrieval. No active catalogue entry matched this source revision."}
        elif action == "quarantine":
            from vault_source_quality import assess_source
            from rebuild_lock import ingestion_lock
            with ingestion_lock(root, operation="review"):
                require_outstanding(root, row)
                quality = assess_source(source.read_text(encoding="utf-8-sig", errors="replace"))
                if quality["kind"] not in {"empty", "corrupt"}:
                    raise ValueError("The source does not meet a quarantine rule.")
                if any(r.get("document_id") == row["stable_source_id"] for r in read_json(root / "00_System/library.json", [])):
                    raise ValueError("An active catalogue identity requires inspection.")
                dest = root / "Failed/Quarantine" / (key(row)[:12] + "--" + source.name)
                copy_preserved(source, dest, row["canonical_content_sha256"])
                record_event(root, row, "quarantine", destination=dest.relative_to(root).as_posix(), rule=quality["rule"])
            report["final_source_path"] = dest.relative_to(root).as_posix()
            report["original_preserved"] = True
            report["retrieval"] = {"verified": True, "catalogue_active": False, "detail": "Preserved in quarantine outside retrieval."}
            report["operations"].append({"operation": "Verify and quarantine source", "status": "verified", "detail": quality["evidence"]})
        elif action == "retain":
            proposal = {"proposed_domains": [], "summary": "", "entities": [], "people": [],
                        "concepts": [], "links": [], "confidence": 0,
                        "notes": "Human retained source without enrichment."}
            published = publish(root, row, proposal, "retain")
            report["final_extraction_status"] = "retained without AI enrichment"
            report["operations"].append({"operation": "Retain source without AI enrichment", "status": "verified"})
            report["final_source_path"] = published["destination"]
            report["original_preserved"] = content_hash(source.read_text(encoding="utf-8-sig", errors="replace")) == row["canonical_content_sha256"]
            report["retrieval"] = published["retrieval"]
            report["operations"].append({"operation": "Verify active catalogue and indexed chunks",
                                         "status": "verified" if report["retrieval"]["verified"] else "failed",
                                         **report["retrieval"]})
        elif action == "retry":
            from daily_rebuild_ingest import run_record
            from run_rebuild_pilot import load_domains
            retry_record = dict(record, relative_path=row["path"])
            outcome, capture = run_record(root, retry_record, load_domains(root))
            event_id = uuid.uuid4().hex
            atomic_json(root / HISTORY / "evidence" / (event_id + ".json"), capture)
            report["final_extraction_status"] = outcome.get("status", "unknown")
            report["operations"].append({"operation": "Retry extraction",
                                         "status": "verified" if outcome.get("status") == "accepted" else "warning",
                                         "reason": outcome.get("reason"),
                                         "attempt_count": outcome.get("attempt_count")})
            record_event(root, row, "retry_result", status=outcome.get("status"),
                         reason=outcome.get("reason"), evidence_id=event_id)
            if outcome.get("status") == "accepted":
                published = publish(root, row, outcome["proposal"], "retry")
                report["final_source_path"] = published["destination"]
                report["retrieval"] = published["retrieval"]
                report["operations"].append({"operation": "Verify active catalogue and indexed chunks",
                                             "status": "verified" if report["retrieval"]["verified"] else "failed",
                                             **report["retrieval"]})
            else:
                report["final_source_path"] = row["path"]
                report["retrieval"] = {"verified": True, "catalogue_active": False,
                                       "detail": "No retrieval publication occurred because extraction remained unresolved."}
        else:
            raise ValueError("Unknown review action.")
        report["original_preserved"] = report["original_preserved"] or (
            source.is_file() and content_hash(source.read_text(encoding="utf-8-sig", errors="replace")) == row["canonical_content_sha256"])
        outstanding = queue(root)
        report["outstanding_review_count"] = len(outstanding)
        report["review_resolved"] = identifier not in {item["key"] for item in outstanding}
        if action == "defer":
            report["review_resolved"] = False
        failed = any(operation.get("status") == "failed" for operation in report["operations"])
        report["operation_status"] = "error" if failed else "warning" if report["review_resolved"] is False else "complete"
        report["additional_action_required"] = not report["review_resolved"]
    except Exception as exc:
        report["operation_status"] = "error"
        report["error"] = str(exc)
        report["final_source_path"] = row["path"] if source.exists() else "Source path unavailable"
        report["original_preserved"] = source.is_file() and content_hash(source.read_text(encoding="utf-8-sig", errors="replace")) == row["canonical_content_sha256"]
        outstanding = queue(root)
        report["outstanding_review_count"] = len(outstanding)
        report["review_resolved"] = identifier not in {item["key"] for item in outstanding}
        report["additional_action_required"] = True
        report["operations"].append({"operation": action, "status": "failed", "detail": str(exc)})
    report["completed_at"] = timestamp()
    record_event(root, row, "operation_report", report=report)
    return report

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("command", choices=("list", "detail", "resolve", "history", "reassess"))
    parser.add_argument("--key")
    parser.add_argument("--action", choices=("retry", "retain", "archive", "defer", "discard", "quarantine"))
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-discard", action="store_true")
    args = parser.parse_args()
    root = args.vault.resolve()
    os.environ["ARIADNE_VAULT_ROOT"] = str(root)
    if args.command == "reassess":
        from vault_reassessment import reassess
        result = reassess(root, apply=args.apply)
        print(json.dumps({"ok": True, "report": {"title": "Outstanding record reassessment",
              "action": "reassess", "operation_status": "complete", "review_resolved": True,
              "additional_action_required": bool(result["outstanding"]), "outstanding_review_count": result["outstanding"],
              "operations": [{"operation": "Reassess outstanding revisions", "status": "verified",
                              "detail": str(len(result["results"])) + " inspected"}], "results": result}}, ensure_ascii=True))
    elif args.command == "history":
        entries = []
        for event in history(root):
            report = event.get("report")
            if isinstance(report, dict):
                entries.append({"at": event.get("at"), "event_id": event.get("event_id"),
                                "action": report.get("action"), "title": report.get("title"),
                                "source_path": report.get("source_path"),
                                "review_reason": report.get("review_reason"),
                                "operation_status": report.get("operation_status"),
                                "review_resolved": report.get("review_resolved"),
                                "outstanding_review_count": report.get("outstanding_review_count"),
                                "operations": report.get("operations"), "final_source_path": report.get("final_source_path"),
                                "retrieval": report.get("retrieval"), "error": report.get("error")})
            elif event.get("action") not in {"publication_started", "retry_result"}:
                entries.append({k: event.get(k) for k in ("event_id", "at", "action", "source_path", "destination", "status", "reason") if k in event})
        from vault_discard import blocks
        for block in blocks(root).values():
            if block.get("state") == "complete":
                entries.append({"at": block.get("completed_at"), "action": "discard", "status": "verified",
                                "content_sha256": block["content_sha256"], **block["result"]})
        print(json.dumps(entries, ensure_ascii=True))
    elif args.command == "list":
        rows = queue(root)
        result = []
        for row in rows:
            path = Path(row["path"])
            import re
            if row.get("discard_pending"):
                result.append({k: row.get(k) for k in ("key", "path", "reason", "outcome_status", "discard_pending")} | {"title": "Discard cleanup pending"})
                continue
            with (root / path).open(encoding="utf-8-sig") as handle:
                header = handle.read(4096)
            match = re.search(r'^title:\s*(.+)$', header, re.M)
            title = match.group(1).strip().strip('"') if match else path.stem
            result.append({k: row.get(k) for k in ("key", "path", "reason", "outcome_status")} | {"title": title})
        print(json.dumps(result, ensure_ascii=True))
    elif args.command == "detail":
        row = next((r for r in queue(root) if r["key"] == args.key), None)
        if not row:
            raise ValueError("Record is no longer outstanding.")
        print(json.dumps(detail(root, row), ensure_ascii=True))
    else:
        result = resolve(root, args.key, args.action, confirmed=args.confirm_discard)
        print(json.dumps({"ok": result.get("operation_status") != "error", "report": result}, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        print(json.dumps({"ok": False, "message": str(exc)}), file=sys.stderr)
        sys.exit(1)
