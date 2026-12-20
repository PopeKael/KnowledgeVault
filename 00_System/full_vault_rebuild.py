"""Read-only, checkpointed full-corpus rebuild of derived KnowledgeVault data."""
from __future__ import annotations

from knowledgevault_config import default_vault_root

import argparse
import hashlib
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from rebuild_lock import ingestion_lock
from vault_rebuild import build_manifest, manifest_bytes
from vault_chronology import normalized_chronology, reliable_source_date
from ingest_control import IngestControl, IngestStopped, request_control
from run_rebuild_pilot import enrichment_spans

DATA_REL = Path("00_System/Data/full-vault-rebuild-v2")
IDENTITY_FIELDS = ("conversation_id", "session_id", "conversationId", "sessionId", "thread_id", "threadId")
ACTIVE_CONTROL = None


def progress(message: str) -> None:
    """Keep streaming logs printable through Windows PowerShell code pages."""
    print(message.encode("ascii", errors="backslashreplace").decode("ascii"), flush=True)


def invoke_with_heartbeat(request: dict[str, Any], label: str, interval: float = 10.0) -> tuple[str | None, dict[str, Any] | None, str | None]:
    """Keep the Control page visibly alive while Ollama processes one segment."""
    from run_rebuild_pilot import invoke_ollama

    results: queue.Queue = queue.Queue(maxsize=1)
    def invoke() -> None:
        try:
            results.put(invoke_ollama(request))
        except Exception as exc:  # Convert adapter exceptions into a checkpointable result.
            results.put((None, None, str(exc)))
    threading.Thread(target=invoke, name="vault-full-reingest-model-call", daemon=True).start()
    started = time.monotonic()
    while True:
        try:
            return results.get(timeout=interval)
        except queue.Empty:
            elapsed = int(time.monotonic() - started)
            progress(f"      waiting on local extraction model: {label}; {elapsed}s elapsed")


def source_spans(text: str, limit: int = 14000, overlap: int = 500) -> list[tuple[int, int]]:
    """Return bounded source offsets covering the full document with overlap."""
    if len(text) <= limit:
        return [(0, len(text))]
    spans: list[tuple[int, int]] = []
    start = 0
    while start < len(text):
        end = min(start + limit, len(text))
        if end < len(text):
            # Prefer a nearby paragraph boundary without leaving a large gap.
            boundary = text.rfind("\n\n", start + limit // 2, end)
            if boundary > start:
                end = boundary + 2
        spans.append((start, end))
        if end == len(text):
            break
        start = max(start + 1, end - overlap)
    return spans


def source_windows(text: str, limit: int = 14000, overlap: int = 500) -> list[str]:
    """Return text windows for tests/callers that do not need offset metadata."""
    return [text[start:end] for start, end in source_spans(text, limit, overlap)]


def reingest_record(root: Path, record: dict[str, Any], domains: list[str]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Actually send every part of a canonical Markdown source through enrichment."""
    path = root / str(record["relative_path"])
    text = path.read_text(encoding="utf-8-sig")
    spans = enrichment_spans(text, record, domains)
    outcomes: list[dict[str, Any]] = []
    captures: list[dict[str, Any]] = []
    saved = {}
    if ACTIVE_CONTROL:
        saved_path = ACTIVE_CONTROL.run_dir / "current-segments.json"
        if saved_path.is_file():
            candidate = json.loads(saved_path.read_text(encoding="utf-8"))
            if (candidate.get("relative_path") == record["relative_path"]
                    and candidate.get("content_hash") == hashlib.sha256(text.encode()).hexdigest()
                    and candidate.get("spans") == [list(span) for span in spans]):
                saved = candidate
    for number, (start, end) in enumerate(spans, 1):
        if ACTIVE_CONTROL:
            ACTIVE_CONTROL.boundary(source=record["relative_path"], segment=number, segments=len(spans))
        window = text[start:end]
        if number <= len(saved.get("outcomes", [])) and saved["outcomes"][number - 1].get("status") == "accepted":
            outcomes.append(saved["outcomes"][number - 1])
            captures.append(saved["captures"][number - 1])
            progress(f"    source segment {number}/{len(spans)} already checkpointed")
            continue
        progress(f"    source segment {number}/{len(spans)} chars {start}-{end} of {len(text)}")
        segment_record = {**record, "title": f"{record.get('title') or path.stem} [segment {number}/{len(spans)}]"}
        # Use the established rebuild-v1 schema and Ollama adapter, but pass
        # each bounded window directly so no portion of the source is truncated.
        from run_rebuild_pilot import (MAX_TRANSPORT_ATTEMPTS, final_content,
                                       model_request, response_metrics, validate_proposal, validate_semantics)
        import json as _json
        import time
        attempts = []
        error = None
        content = ""
        reason = None
        segment_result = None
        for attempt in range(1, MAX_TRANSPORT_ATTEMPTS + 1):
            request = model_request(segment_record, window, domains, source_limit=len(window))
            started = time.perf_counter()
            raw, envelope, error = invoke_with_heartbeat(
                request, f"{record['relative_path']} segment {number}/{len(spans)} attempt {attempt}")
            content, thinking = final_content(envelope)
            attempts.append({"attempt": attempt, "request": request, "raw_response": raw,
                             "response_envelope": envelope, "message_content": content,
                             "message_thinking": thinking, "error": error,
                             "metrics": response_metrics(envelope, raw, round((time.perf_counter() - started) * 1000))})
            if error or not content.strip():
                reason = error or ("model_output_truncated" if isinstance(envelope, dict) and envelope.get("done_reason") == "length" else "empty_model_response")
                if reason == "model_output_truncated":
                    break
                continue
            try:
                proposal, reason = validate_proposal(_json.loads(content), domains)
            except _json.JSONDecodeError:
                proposal, reason = None, "invalid_json_in_model_response"
            if proposal and not reason:
                reason = validate_semantics(proposal)
                if not reason:
                    segment_result = {"status": "accepted", "reason": None, "proposal": proposal}
                    break
            segment_result = {"status": "failed", "reason": reason, "proposal": None, "error": error}
            if reason not in {"empty_model_response", "invalid_json_in_model_response", "response_is_not_object"}:
                break
        if segment_result is None:
            segment_result = {"status": "failed", "reason": reason or "model_request_failed",
                              "proposal": None, "error": error}
        outcomes.append(segment_result)
        captures.append({"segment": number, "start_character": start, "end_character": end,
                         "characters": len(window), "attempts": attempts,
                         "status": outcomes[-1]["status"], "reason": outcomes[-1].get("reason")})
        if ACTIVE_CONTROL:
            atomic_json(ACTIVE_CONTROL.run_dir / "current-segments.json", {
                "relative_path": record["relative_path"], "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                "outcomes": outcomes, "captures": captures, "spans": spans})
            ACTIVE_CONTROL.boundary(source=record["relative_path"], segment=number, segments=len(spans))
    accepted = [item["proposal"] for item in outcomes if item.get("proposal")]
    if not accepted:
        reasons = [item.get("reason") for item in outcomes if item.get("reason")]
        reason = reasons[-1] if reasons else "no_usable_enrichment"
        from run_rebuild import classify_outcome
        last_error = next((item.get("error") for item in reversed(outcomes) if item.get("error")), None)
        status = classify_outcome(reason, text, last_error)
        result = {"status": status, "reason": reason, "proposal": None,
                  "segment_count": len(spans), "accepted_segments": 0,
                  "retryable": status == "retryable_processing_failure",
                  "review_required": status == "manual_review"}
    else:
        failed_segments = [item for item in outcomes if not item.get("proposal")]
        proposal = {
            "proposed_domains": list(dict.fromkeys(value for item in accepted for value in item["proposed_domains"]))[:3],
            "summary": " ".join(item["summary"].strip() for item in accepted)[:2400],
            **{field: list(dict.fromkeys(value for item in accepted for value in item[field]))[:8]
               for field in ("entities", "people", "concepts", "links")},
            "confidence": round(sum(float(item["confidence"]) for item in accepted) / len(accepted), 3),
            "notes": "Full source reprocessed in overlapping segments."}
        from run_rebuild import RETRYABLE_PROCESSING_REASONS
        retryable = any(item.get("error") or item.get("reason") in RETRYABLE_PROCESSING_REASONS
                        for item in failed_segments)
        status = ("partial_retryable_failure" if retryable else "partial_requires_review") if failed_segments else "accepted"
        result = {"status": status, "reason": (failed_segments[0].get("reason") if failed_segments else None),
                  "proposal": proposal, "segment_count": len(spans), "accepted_segments": len(accepted),
                  "retryable": retryable, "review_required": bool(failed_segments) and not retryable}
    return result, {"relative_path": record["relative_path"], "segments": captures}


def artifact_kind(record: dict[str, Any], text: str = "") -> tuple[str, str]:
    kind = str(record.get("source_type") or "")
    path = str(record.get("relative_path") or "")
    if kind == "youtube":
        return "youtube_video_or_transcript", "source_type:youtube"
    if kind == "chatgpt":
        return "chatgpt_conversation", "source_type:chatgpt"
    evidence = path + " " + str(record.get("title") or "") + " " + text[:1500]
    if re.search(r"\bCodex\b|codex://threads/|session_id:", evidence, re.I):
        return "codex_session_or_note", "literal_codex_marker"
    if path.casefold().startswith("projects/"):
        return "project", "vault_path:Projects"
    if path.casefold().startswith("people/"):
        return "person", "vault_path:People"
    if re.search(r"\b(design note|figma|wireframe|mockup|visual design)\b", evidence, re.I):
        return "design_note", "literal_design_marker"
    return "markdown_artefact", "default_markdown"


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def revision_identity(root: Path, record: dict[str, Any]) -> str | None:
    text, _ = None, None
    try:
        text = (root / record["relative_path"]).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return None
    front = text.split("---", 2)[1] if text.startswith("---") and text.count("---") >= 2 else ""
    for key in IDENTITY_FIELDS:
        match = re.search(rf"(?im)^{re.escape(key)}:\s*['\"]?([^\s'\"]+)", front)
        if match:
            return f"conversation:{match.group(1).casefold()}"
    header = "\n".join(text.splitlines()[:40])
    for label in ("Thread ID", "Conversation ID", "Session ID"):
        match = re.search(rf"(?im)^\s*(?:[-*]\s*)?{label}:\s*([^\s]+)", header)
        if match:
            kind = "codex" if label in {"Thread ID", "Session ID"} else "conversation"
            return f"{kind}:{match.group(1).casefold()}"
    url = str(record.get("canonical_url") or "")
    parsed = urlsplit(url)
    parts = [part for part in parsed.path.split("/") if part]
    if parsed.hostname and ("chatgpt.com" in parsed.hostname or "chat.openai.com" in parsed.hostname):
        conversation_index = (parts.index("c") + 1) if "c" in parts else (1 if parts and parts[0] == "c" else -1)
        if 0 < conversation_index < len(parts):
            return f"conversation:chatgpt:{parts[conversation_index].casefold()}"
    return None


def active_and_lineage(root: Path, records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        if record.get("read_error"):
            continue
        identity = revision_identity(root, record)
        identity = identity or (str(record.get("stable_source_id")) if not str(record.get("stable_source_id", "")).startswith("sha256:") else None)
        identity = identity or f"content:{record.get('canonical_content_sha256')}"
        groups[identity].append(record)
    active, groups_out = [], []
    for identity, members in sorted(groups.items()):
        members.sort(key=lambda r: (str(r.get("modified_at") or ""), str(r["relative_path"]).casefold()))
        current = members[-1]
        active.append(current)
        groups_out.append({"identity": identity, "active_path": current["relative_path"],
                           "active_sha256": current.get("canonical_content_sha256"),
                           "superseded": [{"path": old["relative_path"], "sha256": old.get("canonical_content_sha256"),
                                           "modified_at": old.get("modified_at"), "superseded_by": current["relative_path"]}
                                          for old in members[:-1]]})
    return active, {"policy": "latest filesystem modified time; ties use path order", "groups": groups_out,
                    "active_count": len(active), "superseded_count": sum(len(g["superseded"]) for g in groups_out)}


def load_failure_evidence(root: Path) -> dict[str, dict[str, Any]]:
    evidence: dict[str, dict[str, Any]] = {}
    current = sorted((root / "Reports/vault-v2").glob("failure-audit-*.json"),
                     key=lambda item: item.stat().st_mtime, reverse=True)
    # Older audit receipts remain optional historical provenance, never the
    # current Failure Audit dataset. Prefer current v2 evidence when present.
    historical = sorted((root / "Reports").glob("Failed-Ingestion-Audit-*.json"),
                        key=lambda item: item.stat().st_mtime, reverse=True)
    for path in [*current, *historical]:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        for row in payload.get("items", []) if isinstance(payload, dict) else []:
            if not isinstance(row, dict):
                continue
            key = str(row.get("path") or row.get("vault_relative_path") or row.get("original_manifest_path") or "")
            if key:
                evidence.setdefault(key.casefold(), {**row, "audit_report": path.relative_to(root).as_posix()})
    return evidence


def preserve_catalogue_chronology(root: Path, records: list[dict[str, Any]]) -> None:
    """Carry forward dated provenance already recorded by the legacy catalogue."""
    try:
        prior = json.loads((root / "00_System/library.json").read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(prior, list):
        return
    by_path = {str(row.get("processed_path")): row for row in prior
               if isinstance(row, dict) and row.get("processed_path")}
    by_id: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in prior:
        if isinstance(row, dict):
            identity = str(row.get("stable_source_id") or row.get("document_id") or "")
            if identity:
                by_id[identity].append(row)
    for record in records:
        row = by_path.get(str(record.get("relative_path")))
        if row is None:
            matches = by_id.get(str(record.get("stable_source_id") or ""), [])
            row = matches[0] if len(matches) == 1 else None
        if not row:
            continue
        retrieval = row.get("retrieval_metadata") if isinstance(row.get("retrieval_metadata"), dict) else {}
        previous = row.get("chronology") or retrieval.get("chronology") or {}
        if not isinstance(previous, dict):
            previous = {}
        chronology = record.setdefault("chronology", {})
        for role, value in previous.items():
            if role not in chronology and isinstance(value, dict) and value.get("value") and value.get("provenance"):
                chronology[role] = dict(value)
        if "ingested" not in chronology:
            value = row.get("indexed_at") or retrieval.get("enrichment_completed_at")
            if value:
                provenance = "prior_catalogue:indexed_at" if row.get("indexed_at") else \
                    "prior_catalogue:retrieval_metadata.enrichment_completed_at"
                chronology["ingested"] = {"value": value, "provenance": provenance}
        record["chronology"] = normalized_chronology(record)


def classify_record(record: dict[str, Any], root: Path, failure_evidence: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    if record.get("read_error"):
        reason = "unreadable_source"
        retryable = True
    elif record.get("workflow_state") == "failed":
        evidence = (failure_evidence or {}).get(str(record["relative_path"]).casefold(), {})
        prior_classification = str(evidence.get("classification") or "")
        if prior_classification == "retry-safe":
            reason, retryable = str(evidence.get("failure_message") or "audited_retry_safe_failure"), True
        elif prior_classification == "obsolete":
            reason, retryable = "audited_empty_or_obsolete_source", False
        else:
            reason, retryable = str(evidence.get("failure_message") or "retained_failed_material_requires_review"), False
    else:
        try:
            body = (root / record["relative_path"]).read_text(encoding="utf-8-sig")
            body = re.sub(r"(?s)^---.*?---\s*", "", body).strip()
        except (OSError, UnicodeError):
            body = ""
        if not body:
            reason, retryable = "empty_or_metadata_only_source", False
        else:
            return {"status": "accepted", "reason": None, "retryable": False, "review_required": False}
    return {"status": "failed", "reason": reason, "retryable": retryable,
            "review_required": not retryable and reason != "audited_empty_or_obsolete_source",
            "prior_failure_classification": (failure_evidence or {}).get(str(record["relative_path"]).casefold(), {}).get("classification"),
            "path": record["relative_path"]}


def relationships(root: Path, records: list[dict[str, Any]], enrichment: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Only explicit references are confirmed; title/entity overlap stays proposed."""
    by_url: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    loaded: list[tuple[dict[str, Any], str]] = []
    for record in records:
        try:
            content = (root / record["relative_path"]).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        source_kind, _kind_provenance = artifact_kind(record, content)
        loaded.append((record, content))
        title = re.sub(r"\W+", " ", str(record.get("title") or "").casefold()).strip()
        if title:
            by_title[title].append(record)
        if record.get("canonical_url"):
            by_url[str(record["canonical_url"]).casefold()].append(record)
    output: dict[tuple[str, str, str], dict[str, Any]] = {}
    for record, content in loaded:
        source = str(record["relative_path"])
        for raw in re.findall(r"https?://[^\s)>\]]+", content):
            target = raw.rstrip(".,;:")
            for match in by_url.get(target.casefold(), []):
                dest = str(match["relative_path"])
                if source != dest:
                    output[(source, dest, "references_url")] = {"source": source, "target": dest,
                      "relation_type": "references_url", "confidence": 1.0, "status": "confirmed",
                      "source_kind": source_kind, "target_kind": artifact_kind(match)[0],
                      "provenance": "markdown_url_match", "evidence": target}
        for wiki in re.findall(r"\[\[([^\]|#]+)", content):
            key = re.sub(r"\W+", " ", wiki.casefold()).strip()
            for match in by_title.get(key, []):
                dest = str(match["relative_path"])
                if source != dest:
                    output[(source, dest, "wikilink")] = {"source": source, "target": dest,
                      "relation_type": "wikilink", "confidence": 1.0, "status": "confirmed",
                      "source_kind": source_kind, "target_kind": artifact_kind(match)[0],
                      "provenance": "explicit_markdown_wikilink", "evidence": f"[[{wiki}]]"}
    # Rebuild proposed semantic edges from this run's model output, retaining
    # the exact source sentence as evidence. A model suggestion remains
    # explicitly proposed even when its mention is present in the source.
    path_to_doc = {str(r["relative_path"]): r for r in records}
    for source, result in (enrichment or {}).items():
        if source not in path_to_doc:
            continue
        proposal = result.get("proposal") if isinstance(result, dict) else None
        if not proposal:
            continue
        try:
            content = (root / source).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        for field, relation_type, target_kind in (("people", "mentions_person", "person"),
                                                   ("entities", "mentions_entity", "entity"),
                                                   ("concepts", "discusses_concept", "concept"),
                                                   ("links", "related_to", "topic_or_artefact")):
            for label in proposal.get(field, []):
                label = str(label).strip()
                if not label or len(label) < 3:
                    continue
                match = re.search(re.escape(label), content, re.I)
                if not match:
                    continue
                evidence = content[max(0, match.start() - 90):min(len(content), match.end() + 110)].replace("\n", " ").strip()
                target = label
                target_record = None
                if field == "links":
                    normalised = re.sub(r"\W+", " ", label.casefold()).strip()
                    matches = by_title.get(normalised, [])
                    target_record = next((item for item in matches if item["relative_path"] != source), None)
                    if target_record:
                        target = str(target_record["relative_path"])
                if target == source:
                    continue
                key = (source, target.casefold(), relation_type)
                output.setdefault(key, {"source": source, "target": target, "relation_type": relation_type,
                    "confidence": min(0.85, max(0.35, float(proposal.get("confidence", 0.5)))),
                    "status": "proposed", "provenance": f"full_rebuild_model:{field}",
                    "source_kind": artifact_kind(path_to_doc[source])[0],
                    "target_kind": artifact_kind(target_record)[0] if target_record else target_kind,
                    "evidence": evidence})
    return sorted(output.values(), key=lambda r: (r["source"].casefold(), r["target"].casefold(), r["relation_type"]))


def chronology(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_source = {r["relative_path"]: normalized_chronology(r) for r in records}
    unresolved = [r["relative_path"] for r in records if reliable_source_date(r) is None]
    return {"records": by_source, "unresolved_count": len(unresolved), "unresolved": unresolved}


def build_derived(root: Path, manifest: dict[str, Any], enrichment: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    records = manifest["records"]
    if enrichment is None:
        raise ValueError("Full re-ingestion outcomes are required before rebuilding the catalogue.")
    missing_outcomes = [str(record["relative_path"]) for record in records
                        if str(record["relative_path"]) not in enrichment]
    if missing_outcomes:
        raise ValueError(f"Full re-ingestion is incomplete; {len(missing_outcomes)} source outcome(s) are missing.")
    failure_evidence = load_failure_evidence(root)
    active, lineage = active_and_lineage(root, records)
    active_paths = {str(record["relative_path"]) for record in active}
    classified_by_path: dict[str, dict[str, Any]] = {}
    failures = []
    total = len(records)
    for position, record in enumerate(records, 1):
        model_result = (enrichment or {}).get(str(record["relative_path"]))
        if model_result is not None:
            classification = {"status": "accepted" if model_result.get("status") == "accepted" else "failed",
                              "reason": model_result.get("reason"),
                              "retryable": bool(model_result.get("retryable")),
                              "review_required": bool(model_result.get("review_required")),
                              "path": record["relative_path"], "reingest_status": model_result.get("status")}
        else:
            classification = classify_record(record, root, failure_evidence)
        path = str(record["relative_path"])
        classified_by_path[path] = classification
        if classification["status"] == "failed":
            failures.append(classification)
        disposition = classification["status"]
        if path not in active_paths:
            disposition = f"superseded ({disposition})"
        detail = f" — {classification['reason']}" if classification.get("reason") else ""
        progress_line = f"reingest {position}/{total}: {path} -> {disposition}{detail}"
        # Windows PowerShell may expose a legacy code page to child processes.
        # Keep progress streaming even when a source path/reason has characters
        # outside that code page; the Ariadne monitor decodes UTF-8 output.
        progress(progress_line)
    accepted = [record for record in active
                if classified_by_path.get(str(record["relative_path"]), {}).get("status") == "accepted"]
    rels = relationships(root, active, enrichment)
    catalogue_rows = []
    for record in accepted:
        record["chronology"] = normalized_chronology(record)
        outcome = (enrichment or {}).get(str(record["relative_path"]), {})
        proposal = outcome.get("proposal") or {}
        title = str(record.get("title") or Path(record["relative_path"]).stem)
        row = {"source_name": Path(record["relative_path"]).name,
                      "document_id": record["stable_source_id"], "stable_source_id": record["stable_source_id"],
                      "source_url": record.get("canonical_url"), "external_identity": record.get("external_identity"),
                      "page_title": title, "content_sha256": record.get("canonical_content_sha256"),
                      "processed_path": record["relative_path"], "source_type": record.get("source_type"),
                      "retrieval_status": "active", "workflow_status": "accepted",
                      "summary": proposal.get("summary") or title,
                      "primary_topic": (proposal.get("proposed_domains") or ["General Reference"])[0],
                      "secondary_domains": (proposal.get("proposed_domains") or [])[1:],
                      "proposed_domains": proposal.get("proposed_domains") or [],
                      "entities": proposal.get("entities") or [], "people": proposal.get("people") or [],
                      "subtopics": proposal.get("concepts") or [], "links": proposal.get("links") or [],
                      "map_entry": title, "chronology": record.get("chronology", {}),
                      "retrieval_metadata": {"stable_source_id": record["stable_source_id"],
                                             "content_sha256": record.get("canonical_content_sha256"),
                                             "chronology": record.get("chronology", {}),
                                             "reingested_at": datetime.now(timezone.utc).isoformat(),
                                             "pipeline": "full-vault-rebuild-v2"}}
        catalogue_rows.append(row)
    catalogue_rows.sort(key=lambda item: str(item.get("document_id", "")))
    return {"catalogue": {"records": active, "library": catalogue_rows, "accepted_count": len(accepted)},
            "lineage": lineage, "chronology": chronology(records), "relationships": rels,
            "failures": failures,
            "report": {"source_count": len(records), "accepted": len(accepted), "failed": len(failures),
                       "superseded": lineage["superseded_count"],
                       "retryable_failed": sum(item["retryable"] for item in failures),
                       "failed_requires_review": sum(item["review_required"] for item in failures),
                       "obsolete_failed": sum(not item["retryable"] and not item["review_required"] for item in failures),
                       "unresolved_chronology": chronology(records)["unresolved_count"],
                       "proposed_relationships": sum(r["status"] == "proposed" for r in rels),
                       "confirmed_relationships": sum(r["status"] == "confirmed" for r in rels)}}


def pilot(root: Path) -> dict[str, Any]:
    manifest = build_manifest(root)
    preserve_catalogue_chronology(root, manifest["records"])
    from run_rebuild_pilot import load_domains, select_pilot, verify_model_available
    selected = select_pilot(root, manifest["records"])
    verify_model_available()
    domains = load_domains(root)
    enrichments: dict[str, dict[str, Any]] = {}
    classification_failures = []
    retryable_failures = []
    for position, record in enumerate(selected, 1):
        progress(f"PILOT {position}/{len(selected)}: {record['relative_path']}")
        outcome, _capture = reingest_record(root, record, domains)
        enrichments[str(record["relative_path"])] = outcome
        if outcome.get("status") != "accepted":
            item = {"path": record["relative_path"], "status": outcome.get("status"), "reason": outcome.get("reason")}
            classification_failures.append(item)
            if outcome.get("retryable"):
                retryable_failures.append(item)
    subset = {**manifest, "records": selected}
    derived = build_derived(root, subset, enrichments)
    records = manifest["records"]
    buckets = {"youtube": 0, "chatgpt": 0, "codex": 0,
               "repeated_snapshots": derived["report"]["superseded"],
               "failed_material": sum(r.get("workflow_state") == "failed" for r in selected)}
    for record in selected:
        source_type = str(record.get("source_type", ""))
        buckets["youtube"] += source_type == "youtube"
        buckets["chatgpt"] += source_type == "chatgpt"
        try:
            text = (root / record["relative_path"]).read_text(encoding="utf-8-sig")
        except (OSError, UnicodeError):
            continue
        buckets["codex"] += bool(re.search(r"\bCodex\b|codex://threads/|session_id:", text, re.I))
    requirements = {"youtube": buckets["youtube"] > 0, "chatgpt": buckets["chatgpt"] > 0,
                    "codex": buckets["codex"] > 0, "failed_material": buckets["failed_material"] > 0,
                    "repeated_snapshots": buckets["repeated_snapshots"] > 0}
    return {"status": "pass" if all(requirements.values()) and not retryable_failures else "incomplete",
            "requirements": requirements, "sample_counts": buckets,
            "model_processed": len(enrichments), "classification_failures": classification_failures,
            "retryable_failures": retryable_failures,
            "manifest_validation": manifest["validation"], "report": derived["report"]}


def chronological_order(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def key(record: dict[str, Any]) -> tuple[int, str, str]:
        source = reliable_source_date(record)
        if source:
            return (0, source["value"], str(record.get("relative_path", "")).casefold())
        return (1, "9999-99-99", str(record.get("relative_path", "")).casefold())
    return sorted(records, key=key)


def load_journal(path: Path) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    if not path.is_file():
        return rows
    with path.open("r", encoding="utf-8-sig") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and row.get("relative_path") and row.get("outcome"):
                rows[str(row["relative_path"])] = row
    return rows


def _run_locked(root: Path, pilot_only: bool = False) -> int:
    root = root.resolve()
    manifest = build_manifest(root)
    preserve_catalogue_chronology(root, manifest["records"])
    output = root / DATA_REL
    if pilot_only:
        result = pilot(root)
        atomic_json(root / "Reports/vault-v2/full-vault-rebuild-pilot.json", result)
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0 if result["status"] == "pass" else 2
    digest = hashlib.sha256(manifest_bytes(manifest)).hexdigest()
    state_path = output / "checkpoint.json"
    journal_path = output / "document-results.jsonl"
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}
    if state and (state.get("manifest_sha256") != digest or state.get("pipeline_version") != 2):
        raise RuntimeError("Source manifest changed since checkpoint. Preserve the old run and start a fresh rebuild.")
    journal = load_journal(journal_path)
    # A later manual click resumes after the last durable document and gives
    # previously retryable failures another real processing attempt.
    completed = {path for path, row in journal.items()
                 if not row.get("outcome", {}).get("retryable")}
    state.update({"manifest_sha256": digest, "source_count": len(manifest["records"]),
                  "pipeline_version": 2, "order": "oldest known created/published date first; undated paths last",
                  "completed_count": len(completed), "updated_at": datetime.now(timezone.utc).isoformat()})
    output.mkdir(parents=True, exist_ok=True)
    atomic_json(state_path, state)
    from run_rebuild_pilot import load_domains, verify_model_available
    verify_model_available()
    domains = load_domains(root)
    ordered = chronological_order(manifest["records"])
    total = len(ordered)
    progress(f"FULL REINGEST: {len(completed)}/{total} documents already checkpointed; processing oldest known source date first.")
    for position, record in enumerate(ordered, 1):
        if ACTIVE_CONTROL:
            ACTIVE_CONTROL.boundary()
        path = str(record["relative_path"])
        if path in completed:
            progress(f"[{position}/{total}] checkpointed: {path}")
            continue
        progress(f"[{position}/{total}] reading and re-ingesting: {path}")
        if record.get("read_error"):
            outcome = {"status": "retryable_processing_failure", "reason": "unreadable_source",
                       "proposal": None, "retryable": True, "review_required": False,
                       "segment_count": 0, "accepted_segments": 0}
            capture = {"relative_path": path, "segments": [], "read_error": record["read_error"]}
        else:
            try:
                outcome, capture = reingest_record(root, record, domains)
            except (OSError, UnicodeError) as exc:
                outcome = {"status": "retryable_processing_failure", "reason": f"source_read_error: {exc}",
                           "proposal": None, "retryable": True, "review_required": False,
                           "segment_count": 0, "accepted_segments": 0}
                capture = {"relative_path": path, "segments": [], "read_error": str(exc)}
        row = {"relative_path": path, "stable_source_id": record.get("stable_source_id"),
               "outcome": outcome, "capture": capture}
        with journal_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        journal[path] = row
        completed.add(path)
        state.update({"completed_count": len(completed), "last_completed_path": path,
                      "updated_at": datetime.now(timezone.utc).isoformat()})
        atomic_json(state_path, state)
        progress(f"    result: {outcome['status']}{': ' + str(outcome['reason']) if outcome.get('reason') else ''}; checkpoint saved")

    if ACTIVE_CONTROL:
        ACTIVE_CONTROL.boundary()
        ACTIVE_CONTROL.publish("running", "Building derived catalogue and embeddings…", stage="publication")

    outputs = (("catalogue", "catalogue.json"), ("lineage", "revision-lineage.json"),
               ("chronology", "chronology.json"), ("relationships", "semantic-relationships.json"),
               ("failures", "failures.json"), ("report", "completion-report.json"))
    enrichments = {path: row["outcome"] for path, row in journal.items()}
    if any(result.get("retryable") for result in enrichments.values()):
        state["completed_phases"] = []
        atomic_json(state_path, state)
    derived = build_derived(root, manifest, enrichments)
    for key, filename in outputs:
        if key not in state.get("completed_phases", []):
            atomic_json(output / filename, derived[key])
            state["completed_phases"] = [*state.get("completed_phases", []), key]
            atomic_json(state_path, state)
            progress(f"checkpoint {key}: complete")
    # Embeddings are staged away from the live index. The embedding builder checkpoints each batch;
    # the staged index is published only after all batches finish.
    from ariadne_embeddings import build_index, index_path
    from ariadne_mcp import chunk_records
    stage = output / "embedding-stage"
    existing_stage = index_path(stage).exists()
    stats = build_index(stage, list(chunk_records(derived["catalogue"]["library"])),
                        rebuild=not existing_stage, checkpoint_batches=True,
                        boundary=ACTIVE_CONTROL.boundary if ACTIVE_CONTROL else None)
    if stats.get("failed") or stats.get("failure_count"):
        raise RuntimeError("Full rebuild embedding stage is incomplete; live index and catalogue were not published.")
    live_index = index_path(root)
    live_index.parent.mkdir(parents=True, exist_ok=True)
    rollback = output / "rollback"
    rollback.mkdir(parents=True, exist_ok=True)
    for source in (root / "00_System/library.json", live_index):
        saved = rollback / source.name
        if source.is_file() and not saved.exists():
            shutil.copy2(source, saved)
    temp = live_index.with_suffix(".full-rebuild.tmp")
    shutil.copyfile(index_path(stage), temp)
    os.replace(temp, live_index)
    # Publish the matching catalogue only after its staged embedding index is complete.
    atomic_json(root / "00_System/library.json", derived["catalogue"]["library"])
    state["completed_phases"] = list(dict.fromkeys([*state.get("completed_phases", []), "embeddings"]))
    state["embedding_stats"] = stats
    atomic_json(state_path, state)
    report = {"status": "complete", "processed_documents": len(journal),
              "processed_source_segments": sum(int(row.get("outcome", {}).get("segment_count", 0)) for row in journal.values()),
              **derived["report"], "failed_records": derived["failures"],
              "superseded_history": derived["lineage"]["groups"],
              "unresolved_chronology": derived["chronology"]["unresolved"],
              "proposed_relationships": [r for r in derived["relationships"] if r["status"] == "proposed"],
              "confirmed_relationships": [r for r in derived["relationships"] if r["status"] == "confirmed"],
              "embeddings": stats}
    atomic_json(output / "completion-report.json", report)
    report_md = ["# Full Vault Rebuild completion report", "", f"Completed: {datetime.now(timezone.utc).isoformat()}", "",
                 f"- Documents re-ingested through the extraction model: {report['processed_documents']}",
                 f"- Source segments sent through the model: {report['processed_source_segments']}",
                 f"- Accepted: {report['accepted']}", f"- Failed: {report['failed']}",
                 f"- Failed retryable: {report['retryable_failed']}",
                 f"- Failed needing review: {report['failed_requires_review']}",
                 f"- Superseded snapshots: {report['superseded']}",
                 f"- Unresolved chronology: {report['unresolved_chronology']}",
                 f"- Proposed relationships: {len(report['proposed_relationships'])}",
                 f"- Confirmed relationships: {len(report['confirmed_relationships'])}",
                 f"- Embedding chunks indexed: {stats.get('chunks', 0)}", "",
                 f"Detailed record-level lists are in `{DATA_REL.as_posix()}/completion-report.json`."]
    report_path = root / "Reports/vault-v2/full-vault-rebuild-completion.md"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(report_md) + "\n", encoding="utf-8")
    progress(json.dumps({"status": "complete", "processed_documents": len(journal),
                         "processed_source_segments": report["processed_source_segments"],
                         **derived["report"], "embeddings": stats,
                         "completion_report": "Reports/vault-v2/full-vault-rebuild-completion.md"}, ensure_ascii=True))
    return 0


def run(root: Path, pilot_only: bool = False, control_file: Path | None = None) -> int:
    """Serialize the full rebuild/pilot with other Knowledge Vault writers."""
    root = root.resolve()
    global ACTIVE_CONTROL
    with ingestion_lock(root):
        try:
            if not pilot_only:
                ACTIVE_CONTROL = IngestControl(control_file or root / "Logs/vault-v2-control.json", root / DATA_REL)
                ACTIVE_CONTROL.publish("running", "Preparing full rebuild…")
            result = _run_locked(root, pilot_only)
            if ACTIVE_CONTROL:
                ACTIVE_CONTROL.finish()
            return result
        except IngestStopped:
            progress("Stopped safely. Document and segment checkpoints retained; Resume continues this rebuild.")
            return 76
        finally:
            ACTIVE_CONTROL = None


def main() -> int:
    parser = argparse.ArgumentParser(description="Checkpointed v2 Full Vault Rebuild; source Markdown is read-only.")
    parser.add_argument("--vault", type=Path, default=default_vault_root())
    parser.add_argument("--pilot", action="store_true", help="Run the bounded mixed-corpus audit only.")
    parser.add_argument("--dry-run", action="store_true", help="Print v2 operational paths without ingesting or writing state.")
    parser.add_argument("--control-file", type=Path, help="Pause/Resume/Stop command file.")
    args = parser.parse_args()
    if args.dry_run:
        print(json.dumps({"mode": "read_only_v2_rebuild_plan", "entrypoint": Path(__file__).name,
                          "output": DATA_REL.as_posix(), "checkpoint": (DATA_REL / "checkpoint.json").as_posix(),
                          "completion_report": (DATA_REL / "completion-report.json").as_posix()}, indent=2))
        return 0
    return run(args.vault, args.pilot, args.control_file)


if __name__ == "__main__":
    raise SystemExit(main())
