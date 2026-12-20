"""Repeatable acceptance on the actual Inbox; sources/live indexes are read-only.

Default: complete reading/window/retrieval-chunk coverage audit. Explicit live
switches use local GPU models, writing only a separate diagnostic index/report.
"""
from knowledgevault_config import default_vault_root
import argparse
import hashlib
import json
from pathlib import Path
from run_rebuild_pilot import enrichment_spans, model_request, load_domains
from run_rebuild import run_record, atomic_json
from vault_rebuild import source_record
from ariadne_mcp import markdown_chunks, build_citation, format_citation
from ariadne_embeddings import build_index, chunk_hash, load_index, ollama_embed, cosine


def verify(root: Path, output: Path, live_extraction=False, live_embeddings=False):
    domains = load_domains(root)
    rows, chunks, sources = [], [], []
    for path in sorted((root / "Inbox").glob("*.md")):
        if path.name.casefold() == "readme.md":
            continue
        text = path.read_text(encoding="utf-8-sig")
        record = source_record(root, "Inbox", path)
        spans = enrichment_spans(text, record, domains)
        assert spans[0][0] == 0 and spans[-1][1] == len(text)
        cursor = 0
        for start, end in spans:
            assert start <= cursor and end > start
            request = model_request(record, text[start:end], domains, source_limit=end-start)
            assert len(request["messages"][0]["content"].encode()) + 2048 + 512 <= 8192
            cursor = end
        coverage = bytearray(len(text))
        cursor = 0
        passages = markdown_chunks(text)
        for number, passage in enumerate(passages):
            start = text.find(passage["content"], max(0, cursor-200))
            assert start >= 0, path.name
            cursor = start + len(passage["content"])
            coverage[start:cursor] = b"\1" * (cursor-start)
            heading = passage["heading"].encode()[:200].decode(errors="ignore")
            assert len((heading + "\n\n" + passage["content"]).encode()) <= 1800
            chunk_id = record["stable_source_id"] + f"#chunk-{number}"
            citation = build_citation({"document_id": record["stable_source_id"], "page_title": record["title"]},
                                      record["relative_path"], passage["heading"], chunk_id, passage["line_start"], passage["line_end"])
            chunks.append({"path": record["relative_path"], "document_id": record["stable_source_id"], "chunk_id": chunk_id,
                           "heading": passage["heading"], "embedding_heading": heading, "content": passage["content"],
                           "content_hash": chunk_hash(passage["heading"], passage["content"]),
                           "citation": citation, "citation_text": format_citation(citation)})
        missing = sum(1 for pos, char in enumerate(text) if not char.isspace() and not coverage[pos])
        assert missing == 0, (path.name, missing)
        rows.append({"file": path.name, "bytes": path.stat().st_size, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                     "extraction_segments": len(spans), "embedding_chunks": len(passages), "missing_characters": missing})
        sources.append((path, record, text, spans))
    report = {"sources": len(rows), "bytes": sum(row["bytes"] for row in rows),
              "extraction_segments": sum(row["extraction_segments"] for row in rows), "embedding_chunks": len(chunks), "files": rows}
    output.mkdir(parents=True, exist_ok=True)
    source_hashes = {row["file"]: row["sha256"] for row in rows}
    atomic_json(output / "corpus-coverage.json", report)
    print(json.dumps({key: value for key, value in report.items() if key != "files"}), flush=True)
    if live_extraction:
        # The six largest exports plus the four originally failing files.
        selected = sorted(sources, key=lambda item: -item[0].stat().st_size)[:6]
        failed_state = root / "Reports/ingest-intervention-20261001/state-before-stop.json"
        if failed_state.is_file():
            failed_paths = {item["record"]["relative_path"] for item in json.loads(failed_state.read_text(encoding="utf-8-sig"))["completed"].values()
                            if item["outcome"]["status"] == "retryable_processing_failure"}
            selected += [source for source in sources if source[1]["relative_path"] in failed_paths and source not in selected]
        outcomes = []
        for path, record, text, spans in selected:
            for number in sorted({0, len(spans)//2, len(spans)-1}):
                start, end = spans[number]
                outcome, capture = run_record(root, record, domains, source_text=text[start:end])
                outcomes.append({"source": record["relative_path"], "segment": number+1, "segments": len(spans),
                                 "status": outcome["status"], "reason": outcome["reason"],
                                 "metrics": capture["final_attempt"]["metrics"]})
                atomic_json(output / "live-extraction.json", outcomes)
                print(f"Live extraction: {path.name} segment {number+1}/{len(spans)}: {outcome['status']} {outcome['reason'] or ''}", flush=True)
        report["live_extraction"] = {"tested": len(outcomes), "accepted": sum(row["status"] == "accepted" for row in outcomes),
                                     "processing_failures": sum(row["status"] == "retryable_processing_failure" for row in outcomes)}
        atomic_json(output / "live-extraction-source-hashes.json", source_hashes)
    if live_embeddings:
        stats = build_index(output / "diagnostic-index", chunks, rebuild=False, checkpoint_batches=True)
        index = load_index(output / "diagnostic-index")
        assert not stats["failed"] and len(index["entries"]) == len(chunks)
        tails = {chunk["path"]: chunk for chunk in chunks}
        assert all(any(entry["chunk_id"] == tail["chunk_id"] for entry in index["entries"].values()) for tail in tails.values())
        # Query a real tail passage through the same local embedding adapter.
        largest_path = "Inbox/" + max(rows, key=lambda row: row["bytes"])["file"]
        tail = tails[largest_path]
        query = tail["content"][-180:]
        vector = ollama_embed(query)
        ranking = sorted(((cosine(vector, entry["embedding"]), entry) for entry in index["entries"].values()), key=lambda pair: -pair[0])
        report["live_embeddings"] = stats
        report["tail_retrieval"] = {"tail_present_for_all_sources": True, "query_source": largest_path,
                                    "top_results": [{"path": entry["path"], "chunk_id": entry["chunk_id"], "score": score,
                                                     "citation": entry["citation"]} for score, entry in ranking[:5]]}
        atomic_json(output / "embedding-verification.json", {"stats": stats, "tail_retrieval": report["tail_retrieval"]})
        atomic_json(output / "embedding-source-hashes.json", source_hashes)
    for path, *_ in sources:
        expected = next(row["sha256"] for row in rows if row["file"] == path.name)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == expected
    report["source_hashes_unchanged"] = True
    extraction_hashes = output / "live-extraction-source-hashes.json"
    if not live_extraction and extraction_hashes.is_file() and json.loads(extraction_hashes.read_text(encoding="utf-8")) == source_hashes:
        previous = json.loads((output / "live-extraction.json").read_text(encoding="utf-8"))
        report["live_extraction"] = {"tested": len(previous),
                                     "accepted": sum(row["status"] == "accepted" for row in previous),
                                     "processing_failures": sum(row["status"] == "retryable_processing_failure" for row in previous)}
    embedding_hashes = output / "embedding-source-hashes.json"
    if not live_embeddings and embedding_hashes.is_file() and json.loads(embedding_hashes.read_text(encoding="utf-8")) == source_hashes:
        previous = json.loads((output / "embedding-verification.json").read_text(encoding="utf-8"))
        report.update(live_embeddings=previous["stats"], tail_retrieval=previous["tail_retrieval"])
    atomic_json(output / "acceptance.json", report)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", type=Path, default=default_vault_root())
    parser.add_argument("--output", type=Path)
    parser.add_argument("--live-extraction", action="store_true")
    parser.add_argument("--live-embeddings", action="store_true")
    args = parser.parse_args()
    verify(args.vault, args.output or args.vault / "Reports/ingest-acceptance-20261001", args.live_extraction, args.live_embeddings)
