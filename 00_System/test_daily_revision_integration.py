"""Regression tests for replacement snapshots at the Inbox integration boundary."""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ariadne_mcp as retrieval
from integrate_rebuild import build_library, file_sources, write_json
from vault_rebuild import source_record


class DailyRevisionIntegrationTests(unittest.TestCase):
    def proposal(self, summary: str) -> dict:
        return {"proposed_domains": ["General Reference"], "summary": summary,
                "entities": [], "people": [], "concepts": [], "links": [], "confidence": 0.9}

    def check_revision(self, root: Path, old_folder: str, status: str) -> None:
        # Exercise destination collisions as well as folder-independent v2 sources.
        old_name = "old.md" if old_folder == "Inbox" else "new.md"
        old_path = root / old_folder / old_name
        old_path.parent.mkdir(parents=True)
        old_text = "---\ntitle: Original\nsource: https://example.com/revision\npublished: 2024-01-01\n---\n" + "Original accepted evidence. This source contains detailed reference material for retrieval.\n\n" * 3
        old_path.write_text(old_text, encoding="utf-8")
        old_record = source_record(root, old_folder, old_path)
        sid = old_record["stable_source_id"]
        old_outcome = {"stable_source_id": sid, "relative_path": old_record["relative_path"],
                       "status": "accepted", "proposal": self.proposal("Original accepted evidence."),
                       "completed_at": "2026-09-30T00:00:00Z"}
        old_row = build_library(root, [old_record], {sid: old_outcome},
                                {sid: {"new_path": old_record["relative_path"]}})[0]
        old_row["retrieval_metadata"]["pipeline"] = "full-vault-rebuild-v2"
        before_row = copy.deepcopy(old_row)
        before_bytes = old_path.read_bytes()
        library_path = root / "00_System/library.json"
        write_json(library_path, [old_row])

        new_path = root / "Inbox/new.md"
        new_path.parent.mkdir(parents=True, exist_ok=True)
        new_text = "---\ntitle: Newer\nsource: https://example.com/revision\npublished: 2024-02-02\n---\n" + "Newer revision evidence. This snapshot contains updated reference material for retrieval.\n\n" * 3
        new_path.write_text(new_text, encoding="utf-8")
        new_record = source_record(root, "Inbox", new_path)
        self.assertEqual(new_record["stable_source_id"], sid)
        self.assertNotEqual(new_record["canonical_content_sha256"], old_row["content_sha256"])
        outcome = {"stable_source_id": sid, "relative_path": new_record["relative_path"],
                   "status": status, "proposal": self.proposal("Newer revision evidence.") if status == "accepted" else None,
                   "completed_at": "2026-10-01T00:00:00Z"}
        prior_moves = {sid: {"new_path": old_record["relative_path"],
                             "content_sha256": old_record["canonical_content_sha256"]}}
        moves = file_sources(root, [new_record], {sid: {"outcome": outcome}},
                             root / "Reports/movement.json", prior_moves)
        existing = json.loads(library_path.read_text(encoding="utf-8"))
        active = build_library(root, [new_record], {sid: outcome}, {sid: moves[0]}, existing)
        write_json(library_path, active)
        self.assertEqual(len(active), 1)
        self.assertEqual(old_path.read_bytes(), before_bytes)
        self.assertFalse(new_path.exists())
        self.assertEqual(existing, [before_row])
        if status == "accepted":
            self.assertEqual(active[0]["content_sha256"], new_record["canonical_content_sha256"])
            self.assertEqual(active[0]["processed_path"], moves[0]["new_path"])
            self.assertTrue(active[0]["processed_path"].startswith("Processed/"))
            expected_text = new_text
        else:
            self.assertEqual(active[0], before_row)
            self.assertTrue(moves[0]["new_path"].startswith("Failed/"))
            self.assertEqual((root / moves[0]["new_path"]).read_text(encoding="utf-8"), new_text)
            expected_text = old_text
        with patch.object(retrieval, "ROOT", root), \
                patch.object(retrieval, "LIBRARY_PATH", library_path), \
                patch.object(retrieval, "CORPUS_ROOTS", tuple((root / folder).resolve() for folder in ("Processed", "Inbox", "Failed"))):
            document = retrieval.get_document({"document_id": sid})
            self.assertEqual(document["content"], expected_text)
            chunk = retrieval.get_chunk({"chunk_id": sid + "#chunk-0"})
            self.assertIn("Newer revision evidence." if status == "accepted" else "Original accepted evidence.", chunk["content"])

    def test_newer_revision_accepted_becomes_active(self) -> None:
        for folder in ("Processed", "Inbox", "Failed"):
            with self.subTest(old_folder=folder), tempfile.TemporaryDirectory() as temp:
                self.check_revision(Path(temp), folder, "accepted")

    def test_newer_revision_failure_or_rejection_preserves_accepted_version(self) -> None:
        for folder in ("Processed", "Inbox", "Failed"):
            for status in ("retryable_processing_failure", "rejected_content", "failed", "rejected"):
                with self.subTest(old_folder=folder, status=status), tempfile.TemporaryDirectory() as temp:
                    self.check_revision(Path(temp), folder, status)

    def test_newer_revision_manual_review_preserves_accepted_version(self) -> None:
        for folder in ("Processed", "Inbox", "Failed"):
            for status in ("manual_review", "partial_requires_review"):
                with self.subTest(old_folder=folder, status=status), tempfile.TemporaryDirectory() as temp:
                    self.check_revision(Path(temp), folder, status)


if __name__ == "__main__":
    unittest.main()
