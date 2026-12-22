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
TERMINAL = {"retain", "archive", "retry"}


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def key(row):
    return hashlib.sha256((row["stable_source_id"] + "\n" + row["canonical_content_sha256"]).encode()).hexdigest()


def source_file(root, row):
    path = (root / row["path"]).resolve()
    path.relative_to(root.resolve())
    if path.relative_to(root.resolve()).parts[0] not in {"Failed", "Processed", "Inbox"}:
        raise ValueError("Source is outside the managed source folders.")
    if not path.is_file() or content_hash(path.read_text(encoding="utf-8-sig")) != row["canonical_content_sha256"]:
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
    decisions = {}
    for event in history(root):
        if event["action"] in TERMINAL:
            decisions[event["key"]] = event
    rows = [dict(row, key=key(row)) for row in current_unresolved(root) if key(row) not in decisions]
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
    path = source_file(root, row)
    text = path.read_text(encoding="utf-8-sig")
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
    evidence = {"reason": reason, "status": row.get("outcome_status"), "state_reference": row["state_reference"],
                "attempt_count": outcome.get("attempt_count"), "final_content": attempt.get("message_content"),
                "error": capture.get("error")}
    return dict(row, title=title, date=record.get("created") or record.get("published") or
                (re.search(r'^created:\s*(.+)$', text[:4096], re.M).group(1) if re.search(r'^created:\s*(.+)$', text[:4096], re.M) else None),
                source=text, explanation=explanation, evidence=evidence,
                recommendation="Inspect the original before choosing a disposition. Retain without enrichment if the source is useful.")


def copy_preserved(source, dest, expected):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if content_hash(dest.read_text(encoding="utf-8-sig")) != expected:
            raise ValueError("Destination collision; source was preserved.")
        return
    with dest.open("xb") as out, source.open("rb") as inp:
        shutil.copyfileobj(inp, out)
    if content_hash(dest.read_text(encoding="utf-8-sig")) != expected:
        raise ValueError("Copied source failed integrity verification.")


def require_outstanding(root, row):
    if any(event["key"] == key(row) and event["action"] in TERMINAL for event in history(root)):
        raise ValueError("This source has already been resolved. Refresh the queue.")


def publish(root, row, proposal, mode):
    # Use the same incremental index and catalogue builder as ingestion.
    from integrate_rebuild import build_library
    from ariadne_embeddings import build_index, load_index, DEFAULT_MODEL
    from ariadne_mcp import chunk_records
    from rebuild_lock import ingestion_lock
    with ingestion_lock(root):
        require_outstanding(root, row)
        source = source_file(root, row)
        record, _, _ = source_record(root, row)
        if not record:
            raise ValueError("Original record metadata is unavailable.")
        library_path = root / "00_System/library.json"
        existing = read_json(library_path, [])
        if any(r.get("document_id") == row["stable_source_id"] or
               r.get("content_sha256") == row["canonical_content_sha256"] for r in existing):
            raise ValueError("An active matching source already exists. Refresh the queue.")
        old_index = load_index(root)
        if old_index is None or old_index.get("model") != DEFAULT_MODEL:
            raise ValueError("A compatible existing index is required for incremental publication.")
        del old_index
        dest = root / "Processed" / source.name
        if dest.exists() and content_hash(dest.read_text(encoding="utf-8-sig")) != row["canonical_content_sha256"]:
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
        chunks = chunk_records(updated, strict=True)
        report = build_index(root, chunks, rebuild=False, allow_calibration=False)
        if report.get("failed", 0) or report.get("failure_count", 0):
            raise RuntimeError("Incremental embedding failed. Source remains preserved and review stays open.")
        atomic_json(library_path, updated)
        record_event(root, row, mode, destination=relative, index_report=report)


def resolve(root, identifier, action):
    from rebuild_lock import ingestion_lock
    rows = {r["key"]: r for r in queue(root)}
    if identifier not in rows:
        raise ValueError("Record is no longer outstanding. Refresh the queue.")
    row = rows[identifier]
    source = source_file(root, row)
    if action == "defer":
        record_event(root, row, "defer")
    elif action == "archive":
        with ingestion_lock(root):
            require_outstanding(root, row)
            dest = root / "Archive/Review" / (key(row)[:12] + "--" + source.name)
            copy_preserved(source, dest, row["canonical_content_sha256"])
            record_event(root, row, "archive", destination=dest.relative_to(root).as_posix())
    elif action == "retain":
        info = detail(root, row)
        proposal = {"proposed_domains": [], "summary": "", "entities": [], "people": [],
                    "concepts": [], "links": [], "confidence": 0, "notes": "Human retained source without enrichment."}
        publish(root, row, proposal, "retain")
    elif action == "retry":
        from daily_rebuild_ingest import run_record
        from run_rebuild_pilot import load_domains
        record, _, _ = source_record(root, row)
        record = dict(record, relative_path=row["path"])
        outcome, capture = run_record(root, record, load_domains(root))
        event_id = uuid.uuid4().hex
        atomic_json(root / HISTORY / "evidence" / (event_id + ".json"), capture)
        record_event(root, row, "retry_result", status=outcome["status"], reason=outcome.get("reason"), evidence_id=event_id)
        if outcome["status"] != "accepted":
            raise ValueError("Extraction remains unresolved: " + str(outcome.get("reason")))
        publish(root, row, outcome["proposal"], "retry")
    else:
        raise ValueError("Unknown review action.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault", type=Path, required=True)
    parser.add_argument("command", choices=("list", "detail", "resolve", "history"))
    parser.add_argument("--key")
    parser.add_argument("--action", choices=("retry", "retain", "archive", "defer"))
    args = parser.parse_args()
    root = args.vault.resolve()
    os.environ["ARIADNE_VAULT_ROOT"] = str(root)
    if args.command == "history":
        print(json.dumps(history(root), ensure_ascii=True))
    elif args.command == "list":
        rows = queue(root)
        result = []
        for row in rows:
            path = Path(row["path"])
            import re
            with (root / path).open(encoding="utf-8-sig") as handle:
                header = handle.read(4096)
            match = re.search(r'^title:\s*(.+)$', header, re.M)
            title = match.group(1).strip().strip('"') if match else path.stem
            result.append({k: row.get(k) for k in ("key", "path", "reason", "outcome_status") } | {"title": title})
        print(json.dumps(result, ensure_ascii=True))
    elif args.command == "detail":
        row = next((r for r in queue(root) if r["key"] == args.key), None)
        if not row:
            raise ValueError("Record is no longer outstanding.")
        print(json.dumps(detail(root, row), ensure_ascii=True))
    else:
        resolve(root, args.key, args.action)
        print(json.dumps({"ok": True}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        print(json.dumps({"ok": False, "message": str(exc)}), file=sys.stderr)
        sys.exit(1)
