import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import vault_review as review


class PublicationTests(unittest.TestCase):
    def test_failed_index_keeps_library_and_original(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "Failed/source.md"
            source.parent.mkdir()
            source.write_text("Useful source content.", encoding="utf-8")
            digest = review.content_hash(source.read_text(encoding="utf-8"))
            row = {"stable_source_id": "url:test", "canonical_content_sha256": digest,
                   "path": "Failed/source.md", "state_reference": "state.json"}
            library = root / "00_System/library.json"
            library.parent.mkdir()
            library.write_text("[]", encoding="utf-8")
            with patch.object(review, "source_record", return_value=({"stable_source_id": "url:test"}, {}, {})):
                with patch("ariadne_embeddings.load_index", return_value={"model": "nomic-embed-text"}):
                    with patch("integrate_rebuild.build_library", return_value=[{"document_id": "url:test", "retrieval_metadata": {}}]):
                        with patch("ariadne_mcp.chunk_records", return_value=[]):
                            with patch("vault_review_index.admitted_review_index", return_value=nullcontext()), \
                                 patch("ariadne_embeddings.build_index", side_effect=RuntimeError("index failed")):
                                with self.assertRaises(RuntimeError):
                                    review.publish(root, row, {"summary": ""}, "retain")
            self.assertEqual(library.read_text(encoding="utf-8"), "[]")
            self.assertTrue(source.is_file())

    def test_retry_only_publishes_validated_outcome(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = root / "Failed/source.md"
            source.parent.mkdir()
            source.write_text("Useful source content.", encoding="utf-8")
            row = {"stable_source_id": "url:test", "canonical_content_sha256": review.content_hash(source.read_text()),
                   "path": "Failed/source.md", "state_reference": "state.json"}
            with patch.object(review, "current_unresolved", return_value=[row]):
                with patch.object(review, "source_record", return_value=({"stable_source_id": "url:test"}, {}, {})):
                    with patch("daily_rebuild_ingest.run_record", return_value=({"status": "accepted", "proposal": {}}, {})):
                        with patch.object(review, "publish", return_value={"destination": "Processed/source.md",
                                "retrieval": {"verified": True, "catalogue_active": True,
                                              "indexed_chunks": 1, "expected_chunks": 1}}) as publish:
                            review.resolve(root, review.key(row), "retry")
                            publish.assert_called_once()
            self.assertTrue(source.is_file())


if __name__ == "__main__":
    unittest.main()
