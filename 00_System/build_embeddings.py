#!/usr/bin/env python3
"""CLI entrypoint for the Ariadne local embedding index."""
from __future__ import annotations
import argparse
import json
import tempfile
from pathlib import Path
from ariadne_embeddings import DEFAULT_MODEL, INDEX_VERSION, atomic_write, build_index, index_path, load_index
from ariadne_mcp import ROOT, chunk_records
from rebuild_lock import ingestion_lock


def update_index(rebuild: bool, model: str, allow_calibration: bool = False) -> dict:
    """Use the shared resolver and publish a complete staged rebuild only."""
    with ingestion_lock(ROOT):
        chunks = list(chunk_records(strict=True))
        if not rebuild:
            return build_index(ROOT, chunks, rebuild=False, model=model, allow_calibration=allow_calibration)
        # An empty stage regenerates every vector using the existing guard.
        with tempfile.TemporaryDirectory(prefix="vault-v2-embeddings-") as temp:
            stage = Path(temp)
            report = build_index(stage, chunks, rebuild=False, model=model, allow_calibration=allow_calibration)
            replacement = load_index(stage)
            if replacement is None:
                raise RuntimeError("Embedding rebuild not published: staged index is unreadable; previous index unchanged.")
            atomic_write(ROOT, replacement)
            return report

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rebuild", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--calibrate-runtime-profile", action="store_true",
                        help="Explicitly calibrate an unknown full-GPU profile through Ariadne Rust Host.")
    parser.add_argument("--dry-run", action="store_true", help="Resolve accepted chunks without embedding or publishing.")
    args = parser.parse_args()
    if args.status:
        index = load_index(ROOT)
        if not index:
            path = index_path(ROOT)
            status = "incompatible" if path.exists() else "missing"
            print(json.dumps({"status": status, "path": str(path), "expected_format_version": INDEX_VERSION,
                              "action": "run Build-Embeddings.ps1 -Rebuild"}, indent=2)); return 0
        print(json.dumps({"status": "ready", "path": str(index_path(ROOT)), "model": index.get("model"),
                          "dimensions": index.get("dimensions"), "chunks": len(index.get("entries", {})),
                          "failures": len(index.get("failures", {})), "storage_bytes": index_path(ROOT).stat().st_size}, indent=2)); return 0
    if args.dry_run:
        chunks = list(chunk_records(strict=True))
        print(json.dumps({"mode": "read_only_v2_embedding_plan", "rebuild": args.rebuild,
                          "chunks": len(chunks), "documents": len({chunk['document_id'] for chunk in chunks})}, indent=2))
        return 0
    report = update_index(args.rebuild, args.model, args.calibrate_runtime_profile)
    print(json.dumps(report, indent=2))
    return 0
if __name__ == "__main__": raise SystemExit(main())
