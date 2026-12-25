"""Incremental reassessment of outstanding revisions only."""
from pathlib import Path

from vault_source_quality import assess_source, minimal_proposal


def reassess(root: Path, *, apply=False):
    import vault_review as review
    from vault_operations import read_json
    from vault_rebuild import content_hash
    from rebuild_lock import ingestion_lock
    from contextlib import nullcontext

    results = []
    with ingestion_lock(root, operation="review") if apply else nullcontext():
        rows = review.queue(root)
        library = read_json(root / "00_System/library.json", [])
        by_id = {r["document_id"]: r for r in library}
        candidates = []
        for row in rows:
            result = {"key": row["key"], "path": row["path"], "action": "inspect"}
            results.append(result)
            if row.get("discard_pending"):
                result["reason"] = "Pending discard requires completion."
                continue
            try:
                source = review.source_file(root, row)
                quality = assess_source(source.read_text(encoding="utf-8-sig"))
                result["reason"] = quality["rule"]
                if quality["kind"] in {"empty", "corrupt"}:
                    if row["stable_source_id"] in by_id:
                        result["reason"] = "Catalogue identity conflicts with quarantine."
                    else:
                        result["action"] = "quarantine"
                        candidates.append((row, source, result, None))
                elif quality["kind"] == "meaningful":
                    if row["stable_source_id"] in by_id or any(
                        r.get("content_sha256") == row["canonical_content_sha256"] for r in library
                    ):
                        result["reason"] = "Catalogue identity or content already exists; inspect."
                        continue
                    record, _, _ = review.source_record(root, row)
                    if not record:
                        result["reason"] = "Source metadata is unavailable."
                        continue
                    result["action"] = "retain"
                    candidates.append((row, source, result, record))
            except (OSError, ValueError, KeyError) as exc:
                result["reason"] = str(exc)
        if not apply:
            return {"outstanding": len(rows), "results": results, "applied": False}

        from integrate_rebuild import build_library
        from ariadne_embeddings import build_index, load_index, DEFAULT_MODEL
        from ariadne_mcp import chunk_records
        from run_rebuild import atomic_json
        from vault_review_index import admitted_review_index
        lease = admitted_review_index() if any(record for _, _, _, record in candidates) else nullcontext()
        with lease:
            print("Preparing verified source copies and incremental publication.", flush=True)
            records, outcomes, moves = [], {}, {}
            for row, source, result, record in candidates:
                sid = row["stable_source_id"]
                if result["action"] == "quarantine":
                    dest = root / "Failed/Quarantine" / (row["key"][:12] + "--" + source.name)
                else:
                    dest = root / "Processed" / source.name
                    if dest.exists() and content_hash(dest.read_text(encoding="utf-8-sig")) != row["canonical_content_sha256"]:
                        dest = dest.with_name(dest.stem + "--" + row["key"][:12] + dest.suffix)
                review.copy_preserved(source, dest, row["canonical_content_sha256"])
                result["destination"] = dest.relative_to(root).as_posix()
                if record:
                    records.append(record)
                    outcomes[sid] = {"status": "accepted", "proposal": minimal_proposal(), "completed_at": review.timestamp()}
                    moves[sid] = {"new_path": result["destination"]}
            if records:
                updated = build_library(root, records, outcomes, moves, library)
                additions = [r for r in updated if r["document_id"] in outcomes]
                chunks = chunk_records(additions, strict=True)
                if {c["document_id"] for c in chunks} != set(outcomes):
                    raise RuntimeError("A retained source produced no searchable chunks. No catalogue was published.")
                report = build_index(root, chunks, preserve_existing=True, allow_calibration=False, checkpoint_batches=True)
                atomic_json(root / "00_System/library.json", updated)
                index = load_index(root)
                if not index or index.get("model") != DEFAULT_MODEL:
                    raise RuntimeError("Published index could not be verified.")
                indexed = {(e.get("document_id"), e.get("path"), e.get("chunk_id"), e.get("content_hash"))
                           for e in index["entries"].values() if e.get("embedding")}
                if any((c["document_id"], c["path"], c["chunk_id"], c["content_hash"]) not in indexed for c in chunks):
                    raise RuntimeError("Retained source retrieval verification failed. Review remains open.")
                del index, indexed
            else:
                report = {}
            for row, source, result, record in candidates:
                review.record_event(root, row, result["action"], destination=result["destination"],
                                    retrieval={"verified": True, "catalogue_active": bool(record)},
                                    index_report={k: report.get(k) for k in ("indexed", "skipped", "failed")})
                result["verified"] = True
        return {"outstanding": len(review.queue(root)), "results": results, "applied": True}
