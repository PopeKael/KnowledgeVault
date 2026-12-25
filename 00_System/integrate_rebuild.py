"""Integrate a completed v2 daily run into the active KnowledgeVault.

The runner is deliberately deterministic and conservative:
* accepted records are the only records promoted into library.json;
* source Markdown is moved without changing its bytes;
* uncertain model candidates remain in a review queue;
* active JSON/Markdown/HTML outputs are replaced atomically with bounded
  retries for Windows sharing violations;
* the previous active generated system is copied to a rollback directory.
"""
from __future__ import annotations

from knowledgevault_config import default_vault_root

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import sys
import tempfile
import time
from urllib.parse import quote
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vault_rebuild import content_hash
from vault_chronology import normalized_chronology
from vault_operations import DATA_REL, REPORT_REL, REVIEW_REL


RETRYABLE_WINERRORS = {5, 32, 33}
DOMAINS = [
    "AI & LLMs", "Archive", "Business", "Content Creation", "Gaming",
    "General Reference", "Health & Medicine", "History & Society",
    "Infrastructure", "Knowledge Management", "News & Current Affairs",
    "Personal", "Philosophy", "Projects", "Science & Technology",
    "Travel & Expat Experience",
]


def now_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def atomic_write(path: Path, data: bytes, attempts: int = 8) -> None:
    """Replace *path* atomically, retaining the old file on failure."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(attempts):
            try:
                os.replace(temp_name, path)
                return
            except OSError as exc:
                if getattr(exc, "winerror", None) not in RETRYABLE_WINERRORS and not isinstance(exc, PermissionError):
                    raise
                if attempt == attempts - 1:
                    raise RuntimeError(f"Could not replace active output after {attempts} attempts: {path}") from exc
                time.sleep(0.15 * (2 ** attempt))
    finally:
        if os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def write_json(path: Path, value: Any) -> None:
    atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig", errors="replace"))


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def preserve_previous(root: Path, rollback: Path) -> list[str]:
    targets = [
        root / "00_System/library.json", root / "00_System/KnowledgeMap.md",
        root / "Wiki/index.md", root / "Wiki/index.html", root / "Wiki/KnowledgeMap.md",
        root / "00_System/Data/embedding-index.json",
    ]
    copied: list[str] = []
    for source in targets:
        if source.is_file():
            destination = rollback / source.relative_to(root)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            copied.append(source.relative_to(root).as_posix())
    write_json(rollback / "rollback-manifest.json", {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "files": [{"path": p, "sha256": sha256(root / p)} for p in copied],
    })
    return copied


def source_destination(root: Path, old_relative: str, target_folder: str, stable_id: str) -> Path:
    old = Path(old_relative)
    candidate = root / target_folder / old.name
    if not candidate.exists():
        return candidate
    suffix = hashlib.sha256(stable_id.encode("utf-8")).hexdigest()[:12]
    return root / target_folder / f"{old.stem}__{suffix}{old.suffix}"


def current_source_relative(root: Path, record: dict[str, Any], prior_moves: dict[str, dict[str, Any]]) -> str:
    """Reuse a prior destination only for the same stable source revision.

    Stable identities such as URLs can legitimately produce newer captures.
    A prior movement row with the same identity but a different content hash
    refers to an older revision and must not hide the current Inbox source.
    """
    # The manifest path is the current input. A prior Processed copy must not
    # hide a same-content file that Cleanup has placed back into Inbox.
    if (root / record["relative_path"]).is_file():
        return record["relative_path"]
    prior = prior_moves.get(record["stable_source_id"])
    if prior and prior.get("content_sha256") == record["canonical_content_sha256"]:
        prior_path = prior.get("new_path")
        # A recovery can deliberately restore a previously quarantined source
        # to Inbox. Reuse the prior path only while that destination still exists.
        if prior_path and (root / prior_path).is_file():
            return prior_path
    return record["relative_path"]


def duplicate_archive_destination(root: Path, source: Path, content_sha256: str) -> Path:
    """Choose a unique, reversible archive path for a redundant source copy."""
    archive = root / "Archive" / "Duplicates"
    candidate = archive / source.name
    if not candidate.exists():
        return candidate
    suffix = content_sha256[:12]
    candidate = archive / f"{source.stem}--{suffix}{source.suffix}"
    counter = 2
    while candidate.exists():
        candidate = archive / f"{source.stem}--{suffix}-{counter}{source.suffix}"
        counter += 1
    return candidate


def file_sources(root: Path, records: list[dict[str, Any]], by_id: dict[str, dict[str, Any]], report_path: Path,
                 prior_moves: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    moves: list[dict[str, Any]] = []
    for record in records:
        sid = record["stable_source_id"]
        outcome = by_id[sid]["outcome"]
        old_relative = outcome["relative_path"]
        current_relative = current_source_relative(root, record, prior_moves)
        old = root / current_relative
        target_folder = ("Processed" if outcome["status"] == "accepted" else
                         "Failed/Quarantine" if outcome.get("source_assessment", {}).get("kind") in {"empty", "corrupt"}
                         else "Failed")
        if not old.exists():
            raise RuntimeError(f"Source disappeared during integration: {old_relative}")
        target_root = root / target_folder
        destination = old if old.parent.resolve() == target_root.resolve() else target_root / Path(old_relative).name
        archived_duplicate: Path | None = None
        if old.resolve() == destination.resolve():
            action = "already_in_destination"
        elif destination.exists():
            destination_hash = content_hash(destination.read_text(encoding="utf-8-sig", errors="replace"))
            if destination_hash == record["canonical_content_sha256"] and old.parent.name.casefold() == "inbox":
                archived_duplicate = duplicate_archive_destination(root, old, record["canonical_content_sha256"])
                archived_duplicate.parent.mkdir(parents=True, exist_ok=True)
                old.rename(archived_duplicate)
                action = "archived_duplicate"
            elif destination_hash == record["canonical_content_sha256"]:
                action = "destination_already_contains_same_source"
            else:
                destination = source_destination(root, old_relative, target_folder, sid)
                if destination.exists():
                    raise RuntimeError(f"Deterministic filename collision with different content: {destination}")
                destination.parent.mkdir(parents=True, exist_ok=True)
                old.rename(destination)
                action = "moved"
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            old.rename(destination)
            action = "moved"
        movement = {
            "stable_source_id": sid, "old_path": old_relative,
            "new_path": destination.relative_to(root).as_posix(),
            "processing_result": outcome["status"], "action": action,
            "content_sha256": record["canonical_content_sha256"],
        }
        if archived_duplicate is not None:
            movement["archived_duplicate_path"] = archived_duplicate.relative_to(root).as_posix()
        moves.append(movement)
    write_json(report_path, moves)
    return moves


def build_library(root: Path, records: list[dict[str, Any]], outcomes: dict[str, dict[str, Any]], moves: dict[str, dict[str, Any]], existing: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    result_by_id = {item["document_id"]: item for item in (existing or []) if item.get("document_id")}
    for record in records:
        sid = record["stable_source_id"]
        outcome = outcomes[sid]
        if outcome["status"] != "accepted":
            continue
        proposal = outcome["proposal"]
        path = moves[sid]["new_path"]
        domains = [d for d in proposal.get("proposed_domains", []) if d in DOMAINS]
        title = record.get("title") or Path(path).stem
        chronology = normalized_chronology(record)
        result_by_id[sid] = {
            "source_name": Path(path).name, "document_id": sid,
            "stable_source_id": sid, "source_url": record.get("canonical_url"),
            "external_identity": record.get("external_identity"),
            "page_title": title, "content_sha256": record["canonical_content_sha256"],
            "primary_topic": domains[0] if domains else "General Reference",
            "secondary_domains": domains[1:], "proposed_domains": domains,
            "subtopics": proposal.get("concepts", []),
            "links": proposal.get("links", []), "entities": proposal.get("entities", []),
            "people": proposal.get("people", []),
            "map_entry": title, "summary": proposal["summary"],
            "source_type": record.get("source_type"),
            "workflow_status": "accepted", "retrieval_status": "active",
            "chronology": chronology,
            "retrieval_metadata": {"stable_source_id": sid, "content_sha256": record["canonical_content_sha256"],
                                    "chronology": chronology,
                                    "reingested_at": outcome.get("completed_at") or datetime.now(timezone.utc).isoformat(),
                                    "pipeline": "process-inbox-v2"},
            "processed_path": path,
        }
        for field in ("conversation_identity", "revision_parent_sha256", "branch_of", "branch_parent_sha256"):
            if record.get(field):
                result_by_id[sid][field] = record[field]
            elif existing:
                previous = next((r for r in existing if r.get("document_id") == sid), {})
                if previous.get(field) and field != "revision_parent_sha256":
                    result_by_id[sid][field] = previous[field]
    result = list(result_by_id.values())
    result.sort(key=lambda x: x["document_id"])
    return result


def update_active_relationships(root: Path, active: list[dict[str, Any]], existing: list[dict[str, Any]],
                                records: list[dict[str, Any]], outcomes: dict[str, dict[str, Any]],
                                output_root: Path | None = None) -> None:
    """Project the existing graph onto active revisions and add validated new evidence."""
    from full_vault_rebuild import relationships
    from vault_rebuild import source_record

    path = root / DATA_REL / "semantic-relationships.json"
    baseline = root / "00_System/Data/full-vault-rebuild-v2/semantic-relationships.json"
    edges = load_json(path) if path.is_file() else load_json(baseline) if baseline.is_file() else []
    live = {r["processed_path"] for r in active if r.get("processed_path")}
    old = {r["document_id"]: r["processed_path"] for r in existing if r.get("processed_path")}
    new = {r["document_id"]: r["processed_path"] for r in active if r.get("processed_path")}
    replacements = {p: new[sid] for sid, p in old.items() if sid in new and p != new[sid]}
    output = {}
    for edge in edges:
        if edge.get("source") not in live:
            continue
        edge = dict(edge)
        edge["target"] = replacements.get(edge.get("target"), edge.get("target"))
        output[(edge["source"], str(edge.get("target")).casefold(), edge["relation_type"])] = edge
    for record in records:
        sid = record["stable_source_id"]
        if outcomes[sid]["status"] != "accepted" or sid not in new:
            continue
        relative = new[sid]
        # Replace evidence for this source, including when a prior publication resumed.
        output = {k: v for k, v in output.items() if k[0] != relative}
        source = source_record(root, "Processed", root / relative)
        for edge in relationships(root, [source], {relative: outcomes[sid]}):
            output[(edge["source"], str(edge.get("target")).casefold(), edge["relation_type"])] = edge
    write_json((output_root / path.relative_to(root)) if output_root else path, list(output.values()))


def build_review_queue(root: Path, catalogue: list[dict[str, Any]], outcomes: dict[str, dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    queue: list[dict[str, Any]] = []
    for outcome in outcomes.values():
        held = outcome.get("generic_candidates_held") or {}
        for kind, candidates in held.items():
            for candidate in candidates if isinstance(candidates, list) else [candidates]:
                queue.append({"stable_source_id": outcome["stable_source_id"], "candidate_type": kind,
                              "candidate": candidate, "status": "needs_human_review", "source_path": outcome["relative_path"]})
    queue.sort(key=lambda x: (x["stable_source_id"], x["candidate_type"], str(x["candidate"])))
    lines = ["# V2 human-review queue", "", "Generated from held model candidates. No canonical People, Entities, or Wiki pages were created.", ""]
    for item in queue:
        lines.append(f"- `{item['candidate_type']}` `{item['candidate']}` — `{item['stable_source_id']}` ([source](/" + item["source_path"] + "))")
    return queue, "\n".join(lines) + "\n"


def build_wiki(root: Path, catalogue: list[dict[str, Any]], queue_count: int) -> tuple[str, str, str]:
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in catalogue:
        grouped[item["primary_topic"]].append(item)
    generated = datetime.now(timezone.utc).isoformat()
    md = ["# Ariadne Knowledge Vault", "", "> Generated from the accepted v2 catalogue. Source Markdown remains canonical.", "", f"Generated: {generated}", "", f"Active sources: {len(catalogue)}", f"Human-review candidates: {queue_count}", "", "## Browse", ""]
    for domain in sorted(grouped):
        anchor = domain.lower().replace(" & ", "-").replace(" ", "-")
        md.append(f"- [{domain}](#{anchor}) ({len(grouped[domain])})")
    for domain in sorted(grouped):
        anchor = domain.lower().replace(" & ", "-").replace(" ", "-")
        md.extend(["", f'<a id="{anchor}"></a>', "", f"## {domain}", ""])
        for item in sorted(grouped[domain], key=lambda x: x["page_title"].casefold()):
            path = quote(item["processed_path"], safe="/")
            md.append(f"- [{item['page_title']}](/{{path}}) — {item['summary']}".replace("/{path}", "/" + path))
    md.append("")
    html_items = []
    for domain in sorted(grouped):
        html_items.append(f"<section id=\"{html.escape(domain.lower().replace(' & ', '-').replace(' ', '-'))}\"><h2>{html.escape(domain)}</h2><ul>")
        for item in sorted(grouped[domain], key=lambda x: x["page_title"].casefold()):
            href = "/" + quote(item["processed_path"], safe="/")
            html_items.append(f"<li><a href=\"{html.escape(href, quote=True)}\">{html.escape(item['page_title'])}</a><p>{html.escape(item['summary'])}</p></li>")
        html_items.append("</ul></section>")
    html_doc = "<!doctype html><meta charset=\"utf-8\"><title>Ariadne Knowledge Vault</title><style>body{font-family:system-ui;max-width:1200px;margin:2rem auto;line-height:1.5}section{margin-top:2rem}li{margin:.7rem 0}p{margin:.1rem 0 1rem}</style><h1>Ariadne Knowledge Vault</h1><p>Generated from accepted v2 results. Active sources: %d. Human-review candidates: %d.</p>%s\n" % (len(catalogue), queue_count, "".join(html_items))
    map_doc = "# Active Knowledge Map\n\nGenerated from the accepted v2 catalogue. Canonical concepts and entities are not auto-created.\n\n" + "\n".join(f"- **{d}** — {len(grouped[d])} active sources" for d in sorted(grouped)) + "\n"
    return "\n".join(md), html_doc, map_doc


def reconcile_movement_report(root: Path, manifest: dict[str, Any], outcomes: dict[str, dict[str, Any]]) -> None:
    """Rebuild the movement report from current bytes without moving files."""
    by_hash: dict[str, list[str]] = defaultdict(list)
    for folder in ("Inbox", "Processed", "Failed"):
        for path in (root / folder).glob("*.md"):
            if path.name.lower() == "readme.md":
                continue
            by_hash[content_hash(path.read_text(encoding="utf-8-sig", errors="replace"))].append(path.relative_to(root).as_posix())
    rows = []
    for record in manifest["records"]:
        paths = by_hash.get(record["canonical_content_sha256"], [])
        if len(paths) != 1:
            raise RuntimeError(f"Cannot reconcile movement report for {record['stable_source_id']}: {paths}")
        rows.append({
            "stable_source_id": record["stable_source_id"], "old_path": record["relative_path"],
            "new_path": paths[0], "processing_result": outcomes[record["stable_source_id"]]["status"],
            "action": "already_in_destination", "content_sha256": record["canonical_content_sha256"],
        })
    write_json(root / REPORT_REL / "movement.json", rows)


def outcome_reporting(outcomes: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise terminal outcomes without treating unresolved records as successes."""
    counts = Counter(outcome["status"] for outcome in outcomes)
    accepted = counts["accepted"]
    retryable = counts["retryable_processing_failure"]
    manual = counts["manual_review"]
    rejected_content = counts["rejected_content"]
    # Retain the old aggregate fields for existing report consumers and checkpoints.
    failed = retryable + counts["failed"]
    rejected = rejected_content + counts["rejected"]
    unresolved = len(outcomes) - accepted - rejected
    status = ("completed_with_unresolved" if unresolved else
              "completed_with_rejections" if rejected else "completed")
    message = (f"Process Inbox batch complete: {accepted} accepted, {retryable} retryable processing failures, "
               f"{manual} manual review, {rejected_content} rejected content; "
               f"{unresolved} unresolved records remain.")
    return {"accepted": accepted, "retryable_processing_failure": retryable,
            "manual_review": manual, "rejected_content": rejected_content,
            "failed": failed, "rejected": rejected, "total_records": len(outcomes),
            "outcome_counts": dict(sorted(counts.items())), "unresolved_count": unresolved,
            "completion_status": status, "completion_message": message}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault", type=Path, default=default_vault_root())
    parser.add_argument("--run-dir", type=Path)
    parser.add_argument("--reconcile-movement-report", action="store_true")
    parser.add_argument("--merge-existing", action="store_true", help="Merge accepted daily results into the active catalogue.")
    parser.add_argument("--stage-publication", action="store_true", help="Stage derived outputs until embeddings succeed.")
    args = parser.parse_args()
    root = args.vault.resolve()
    run_dir = (args.run_dir or root / DATA_REL / "daily-current").resolve()
    output_root = run_dir / "publication" if args.stage_publication else root
    state = load_json(run_dir / "state.json")
    manifest = load_json(run_dir / "source-manifest.json")
    from vault_discard import assert_allowed
    assert_allowed(root, manifest["records"])
    catalogue_run = load_json(run_dir / "catalogue.json")
    if args.reconcile_movement_report:
        reconcile_movement_report(root, manifest, {r["stable_source_id"]: r for r in catalogue_run})
        print("Movement report reconciled from current source hashes; no files moved.")
        return 0
    captures = [json.loads(line) for line in (run_dir / "model-captures.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    prior_moves: dict[str, dict[str, Any]] = {}
    prior_report = root / REPORT_REL / "daily-movement.json"
    if prior_report.exists():
        prior_rows = load_json(prior_report)
        if isinstance(prior_rows, list):
            prior_moves = {row["stable_source_id"]: row for row in prior_rows if isinstance(row, dict) and row.get("stable_source_id")}
    expected_ids = {r["stable_source_id"] for r in manifest["records"]}
    capture_ids = [capture.get("stable_source_id") for capture in captures]
    if not expected_ids or len(state.get("completed", {})) != len(expected_ids) or len(captures) != len(expected_ids):
        raise RuntimeError("Integration requires every source in this run to have a terminal checkpoint and capture.")
    if set(state.get("completed", {})) != expected_ids or set(capture_ids) != expected_ids or len(set(capture_ids)) != len(capture_ids):
        raise RuntimeError("Integration state, captures, and manifest do not contain the same stable identities.")
    if len(expected_ids) != len(manifest["records"]):
        raise RuntimeError("Duplicate stable identities in source manifest.")
    if manifest.get("validation", {}).get("duplicate_stable_ids") or manifest.get("validation", {}).get("duplicate_content_hashes"):
        raise RuntimeError("Manifest reports duplicate identities or content hashes.")
    records_by_id = {r["stable_source_id"]: r for r in manifest["records"]}
    outcomes = {r["stable_source_id"]: r for r in catalogue_run}
    state_outcomes = {sid: item["outcome"] for sid, item in state["completed"].items()}
    if outcomes != state_outcomes:
        raise RuntimeError("State and catalogue outcomes differ.")
    for r in manifest["records"]:
        current_relative = current_source_relative(root, r, prior_moves)
        path = root / current_relative
        if not path.is_file() or content_hash(path.read_text(encoding="utf-8-sig", errors="replace")) != r["canonical_content_sha256"]:
            raise RuntimeError(f"Source integrity failure before movement: {r['relative_path']}")
    stamp = now_stamp()
    rollback = root / "Archive/IntegrationRollback" / stamp
    preserved = preserve_previous(root, rollback)
    movement_path = root / REPORT_REL / "daily-movement.json"
    movement_rows = file_sources(root, manifest["records"], state["completed"], movement_path, prior_moves)
    if args.merge_existing:
        combined_moves = dict(prior_moves)
        combined_moves.update({row["stable_source_id"]: row for row in movement_rows})
        write_json(movement_path, [combined_moves[sid] for sid in sorted(combined_moves)])
    movement_by_id = {x["stable_source_id"]: x for x in movement_rows}
    existing = load_json(root / "00_System/library.json") if args.merge_existing and (root / "00_System/library.json").exists() else None
    if existing:
        assert_allowed(root, existing)
    active = build_library(root, manifest["records"], outcomes, movement_by_id, existing)
    if args.merge_existing:
        lineage_path = root / DATA_REL / "revision-lineage.json"
        lineage = load_json(lineage_path) if lineage_path.is_file() else {"groups": []}
        groups = {g["identity"]: g for g in lineage["groups"]}
        prior = {r["document_id"]: r for r in (existing or [])}
        for row in active:
            sid = row["document_id"]
            old = prior.get(sid)
            if not old or old.get("content_sha256") == row.get("content_sha256"):
                continue
            group = groups.setdefault(sid, {"identity": sid, "superseded": []})
            history = {r["sha256"]: r for r in group["superseded"]}
            history[old["content_sha256"]] = {"sha256": old["content_sha256"],
                "path": old["processed_path"], "superseded_by": row["processed_path"]}
            group.update(active_path=row["processed_path"], active_sha256=row["content_sha256"],
                         superseded=list(history.values()))
        write_json(output_root / lineage_path.relative_to(root), {"policy": "validated publication", "groups": list(groups.values())})
        update_active_relationships(root, active, existing or [], manifest["records"], outcomes,
                                    output_root if args.stage_publication else None)
    review_queue, review_md = build_review_queue(root, active, outcomes)
    if args.merge_existing and (root / REVIEW_REL).exists():
        prior_queue = load_json(root / REVIEW_REL)
        combined = {(item.get("stable_source_id"), item.get("candidate_type"), str(item.get("candidate"))): item for item in prior_queue}
        combined.update({(item.get("stable_source_id"), item.get("candidate_type"), str(item.get("candidate"))): item for item in review_queue})
        review_queue = sorted(combined.values(), key=lambda x: (x.get("stable_source_id", ""), x.get("candidate_type", ""), str(x.get("candidate", ""))))
        review_md = "# V2 human-review queue\n\nGenerated from held model candidates. No canonical People, Entities, or Wiki pages were created.\n\n" + "\n".join(f"- `{item['candidate_type']}` `{item['candidate']}` — `{item['stable_source_id']}` ([source](/" + item["source_path"] + "))" for item in review_queue) + "\n"
    write_json(output_root / "00_System/library.json", active)
    write_json(output_root / DATA_REL / "active-catalogue.json", active)
    write_json(output_root / REVIEW_REL, review_queue)
    atomic_write((output_root / REVIEW_REL).with_suffix(".md"), review_md.encode("utf-8"))
    md, html_doc, map_doc = build_wiki(root, active, len(review_queue))
    atomic_write(output_root / "Wiki/index.md", md.encode("utf-8"))
    atomic_write(output_root / "Wiki/index.html", html_doc.encode("utf-8"))
    atomic_write(output_root / "Wiki/KnowledgeMap.md", map_doc.encode("utf-8"))
    report = {
        "integration_version": 2, "completed_at": datetime.now(timezone.utc).isoformat(),
        "run_dir": run_dir.relative_to(root).as_posix(), "rollback_dir": rollback.relative_to(root).as_posix(),
        "preserved_previous_outputs": preserved,
        **outcome_reporting(catalogue_run),
        "active_catalogue_records": len(active), "review_queue_count": len(review_queue),
        "movement_report": movement_path.relative_to(root).as_posix(), "active_catalogue": "00_System/library.json",
        "active_catalogue_copy": (DATA_REL / "active-catalogue.json").as_posix(),
        "wiki_outputs": ["Wiki/index.md", "Wiki/index.html", "Wiki/KnowledgeMap.md"],
    }
    write_json(root / REPORT_REL / "integration.json", report)
    if args.stage_publication:
        files = sorted(p for p in output_root.rglob("*") if p.is_file())
        write_json(run_dir / "publication-manifest.json", {
            "files": [{"path": p.relative_to(output_root).as_posix(), "sha256": sha256(p)} for p in files]})
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def publish_staged(root: Path, run_dir: Path) -> None:
    """Publish verified staged outputs after the incremental index succeeds.

    The library is replaced last. Replaying after interruption is safe.
    """
    from vault_discard import assert_allowed
    assert_allowed(root, load_json(run_dir / "source-manifest.json")["records"])
    staged_library = run_dir / "publication/00_System/library.json"
    if staged_library.is_file():
        assert_allowed(root, load_json(staged_library))
    manifest = load_json(run_dir / "publication-manifest.json")
    stage = run_dir / "publication"
    rows = manifest["files"]
    for row in rows:
        source = (stage / row["path"]).resolve()
        source.relative_to(stage.resolve())
        if not source.is_file() or sha256(source) != row["sha256"]:
            raise RuntimeError(f"Staged publication integrity failure: {row['path']}")
    for row in sorted(rows, key=lambda r: r["path"] == "00_System/library.json"):
        target = (root / row["path"]).resolve()
        target.relative_to(root.resolve())
        atomic_write(target, (stage / row["path"]).read_bytes())


if __name__ == "__main__":
    raise SystemExit(main())
