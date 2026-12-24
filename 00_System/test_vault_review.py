"""Disposable tests for review decisions and source-aware validation."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import vault_review as review
from run_rebuild_pilot import validate_semantics, model_request


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "Failed/source.md"
        self.source.parent.mkdir()
        self.source.write_text("---\ntitle: Example\n---\nUseful source material.\n", encoding="utf-8")
        review_hash = review.content_hash(self.source.read_text(encoding="utf-8"))
        self.row = {"stable_source_id": "url:example", "canonical_content_sha256": review_hash,
                    "path": "Failed/source.md", "state_reference": "state.json", "outcome_status": "manual_review",
                    "reason": "manual_review"}
        self.key = review.key(self.row)
        self.patch = patch.object(review, "current_unresolved", return_value=[self.row])
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_defer_archive_persist_and_preserve(self):
        deferred = review.resolve(self.root, self.key, "defer")
        self.assertFalse(deferred["review_resolved"])
        self.assertEqual(deferred["operation_status"], "warning")
        self.assertEqual(len(review.queue(self.root)), 1)
        archived = review.resolve(self.root, self.key, "archive")
        self.assertTrue(archived["review_resolved"])
        self.assertEqual(archived["operation_status"], "complete")
        self.assertEqual(review.queue(self.root), [])
        self.assertTrue(self.source.is_file())
        events = review.history(self.root)
        self.assertEqual([e["action"] for e in events],
                         ["defer", "operation_report", "archive", "operation_report"])
        self.assertEqual((self.root / events[-2]["destination"]).read_bytes(), self.source.read_bytes())
        with self.assertRaises(ValueError):
            review.resolve(self.root, self.key, "archive")

    def test_two_disposable_documents_resolve_serially_and_remain_in_history(self):
        second_source = self.root / "Failed/second.md"
        second_source.write_text("---\ntitle: Second example\n---\nSecond useful source.\n", encoding="utf-8")
        second = {**self.row, "stable_source_id": "url:second",
                  "canonical_content_sha256": review.content_hash(second_source.read_text(encoding="utf-8")),
                  "path": "Failed/second.md"}
        review.current_unresolved.return_value = [self.row, second]
        first_report = review.resolve(self.root, self.key, "archive")
        second_report = review.resolve(self.root, review.key(second), "archive")
        self.assertEqual(first_report["outstanding_review_count"], 1)
        self.assertEqual(second_report["outstanding_review_count"], 0)
        self.assertTrue(first_report["review_resolved"])
        self.assertTrue(second_report["review_resolved"])
        self.assertTrue(self.source.is_file())
        self.assertTrue(second_source.is_file())
        reports = [event["report"] for event in review.history(self.root) if event["action"] == "operation_report"]
        self.assertEqual({report["title"] for report in reports}, {"Example", "Second example"})
        self.assertEqual(len(reports), 2)
        self.assertFalse(review.queue(self.root))

    def test_completed_report_persists_after_queue_resolution(self):
        def publish_and_resolve(root, row, proposal, mode):
            review.record_event(root, row, mode, destination="Processed/source.md")
            return {
            "destination": "Processed/source.md", "retrieval": {
                "verified": True, "catalogue_active": True, "indexed_chunks": 1,
                "expected_chunks": 1, "index_model": "nomic-embed-text"}}
        with patch.object(review, "publish", side_effect=publish_and_resolve):
            report = review.resolve(self.root, self.key, "retain")
        self.assertEqual(report["title"], "Example")
        self.assertEqual(report["review_reason"], "manual_review")
        self.assertEqual(report["operation_status"], "complete")
        self.assertEqual(report["final_source_path"], "Processed/source.md")
        self.assertTrue(report["original_preserved"])
        saved = review.history(self.root)[-1]["report"]
        self.assertEqual(saved, report)
        self.assertFalse(review.queue(self.root))

    def test_changed_source_cannot_be_resolved(self):
        self.source.write_text("changed", encoding="utf-8")
        result = review.resolve(self.root, self.key, "archive")
        self.assertEqual(result["operation_status"], "error")
        self.assertFalse(result["original_preserved"])
        self.assertEqual(review.history(self.root)[0]["action"], "operation_report")

    def test_retry_failure_stays_open(self):
        with patch.object(review, "source_record", return_value=({"stable_source_id": "url:example"}, {}, {})), \
             patch("daily_rebuild_ingest.run_record", return_value=({"status": "manual_review", "reason": "fixture"}, {"attempts": []})):
            result = review.resolve(self.root, self.key, "retry")
        self.assertEqual(result["operation_status"], "warning")
        self.assertFalse(result["review_resolved"])
        self.assertEqual(len(review.queue(self.root)), 1)
        self.assertEqual(review.history(self.root)[-1]["action"], "operation_report")

    def test_retain_uses_publication_and_preserves_source(self):
        with patch.object(review, "publish", return_value={"destination": "Processed/source.md",
                       "retrieval": {"verified": True, "catalogue_active": True,
                                     "indexed_chunks": 1, "expected_chunks": 1}}) as publish:
            review.resolve(self.root, self.key, "retain")
            self.assertEqual(publish.call_args.args[-1], "retain")
            self.assertEqual(publish.call_args.args[2]["entities"], [])
        self.assertTrue(self.source.is_file())
        self.assertEqual(review.history(self.root)[-1]["action"], "operation_report")

    def test_publication_failure_does_not_resolve_review(self):
        record = {"document_id": "url:example", "title": "Example"}
        active = {**record, "content_sha256": self.row["canonical_content_sha256"],
                  "retrieval_status": "active", "processed_path": "Processed/source.md",
                  "retrieval_metadata": {}}
        (self.root / "00_System").mkdir()
        with patch("integrate_rebuild.build_library", return_value=[active]), \
             patch("ariadne_embeddings.load_index", return_value={"model": "nomic-embed-text", "entries": {}}), \
             patch("ariadne_embeddings.build_index", return_value={"failed": 1}), \
             patch("ariadne_mcp.chunk_records", return_value=[{"path": "Processed/source.md"}]), \
             patch.object(review, "source_record", return_value=(record, {}, {})):
            with self.assertRaisesRegex(RuntimeError, "Incremental embedding failed"):
                review.publish(self.root, self.row, {}, "retain")
        self.assertTrue(self.source.is_file())
        self.assertEqual(len(review.queue(self.root)), 1)
        self.assertFalse(any(e["action"] == "retain" for e in review.history(self.root)))

    def test_existing_published_source_is_verified_without_duplicate_indexing(self):
        active = {"document_id": "url:example", "content_sha256": self.row["canonical_content_sha256"],
                  "retrieval_status": "active", "processed_path": "Processed/source.md"}
        (self.root / "00_System").mkdir()
        from run_rebuild import atomic_json
        atomic_json(self.root / "00_System/library.json", [active])
        (self.root / "Processed").mkdir()
        (self.root / "Processed/source.md").write_bytes(self.source.read_bytes())
        verified = {"verified": True, "catalogue_active": True, "indexed_chunks": 1,
                    "expected_chunks": 1, "index_model": "nomic-embed-text"}
        with patch.object(review, "retrieval_verification", return_value=verified), \
             patch.object(review, "source_record", return_value=({"document_id": "url:example"}, {}, {})), \
             patch("ariadne_embeddings.build_index") as build_index:
            result = review.publish(self.root, self.row, {}, "retain")
        self.assertTrue(result["already_published"])
        self.assertEqual(result["destination"], "Processed/source.md")
        build_index.assert_not_called()
        self.assertEqual(review.queue(self.root), [])

    def test_retrieval_verification_checks_exact_indexed_chunks(self):
        (self.root / "00_System").mkdir()
        processed = "Processed/source.md"
        active = {"document_id": "url:example", "content_sha256": self.row["canonical_content_sha256"],
                  "retrieval_status": "active", "processed_path": processed}
        from run_rebuild import atomic_json
        atomic_json(self.root / "00_System/library.json", [active])
        expected = [
            {"path": processed, "chunk_id": "one", "content_hash": "h1", "heading": "First"},
            {"path": processed, "chunk_id": "two", "content_hash": "h2", "heading": "Second"},
        ]
        def indexed(chunk):
            return {**chunk, "document_id": "url:example",
                    "document_content_hash": self.row["canonical_content_sha256"], "embedding": [0.1, 0.2]}
        with patch("ariadne_mcp.chunk_records", return_value=expected), \
             patch("ariadne_embeddings.load_index", return_value={"model": "nomic-embed-text",
                  "entries": {"one": indexed(expected[0]), "two": indexed(expected[1])}}):
            result = review.retrieval_verification(self.root, "url:example", self.row["canonical_content_sha256"])
        self.assertTrue(result["verified"])
        self.assertEqual(result["indexed_chunks"], 2)
        with patch("ariadne_mcp.chunk_records", return_value=expected), \
             patch("ariadne_embeddings.load_index", return_value={"model": "nomic-embed-text",
                  "entries": {"one": indexed(expected[0])}}):
            incomplete = review.retrieval_verification(self.root, "url:example", self.row["canonical_content_sha256"])
        self.assertFalse(incomplete["verified"])

    def test_refusal_and_description_are_distinct(self):
        self.assertEqual(validate_semantics({"summary": "I'm sorry, I cannot provide a summary of this source."}),
                         "policy_refusal_or_non_enrichment")
        self.assertEqual(validate_semantics({"summary": "The assistant says the earlier discussion is unavailable and cannot provide a summary."}),
                         "source_context_mismatch")
        self.assertIsNone(validate_semantics({"summary": "The workflow records decisions, test results and the next steps for the project."}))

    def test_policy_assessment_exposes_context_limit_without_claiming_semantic_certainty(self):
        state = {"completed": {"url:example": {
            "record": {"title": "Example"},
            "outcome": {"status": "manual_review", "reason": "policy_refusal_or_non_enrichment"},
            "capture": {"final_attempt": {"message_content": "The earlier assistant said: I cannot provide that."}}
        }}}
        (self.root / "state.json").write_text(json.dumps(state), encoding="utf-8")
        row = {**self.row, "reason": "policy_refusal_or_non_enrichment"}
        assessment = review.detail(self.root, row)["assessment"]
        self.assertTrue(assessment["source_available"])
        self.assertIn("cannot determine", assessment["uncertainty"])
        self.assertIn("refusal-like wording", assessment["evidence_summary"])
        self.assertIn("Retry extraction", assessment["recommendation"])

    def test_invalid_entity_assessment_recommends_scoped_retry_and_names_missing_evidence(self):
        state = {"completed": {"url:example": {
            "record": {"title": "Example"}, "outcome": {"status": "manual_review", "reason": "invalid_entities"}, "capture": {}
        }}}
        (self.root / "state.json").write_text(json.dumps(state), encoding="utf-8")
        assessment = review.detail(self.root, {**self.row, "reason": "invalid_entities"})["assessment"]
        self.assertEqual(assessment["layer"], "validation")
        self.assertEqual(assessment["recommendation"], "Retry extraction for this document.")
        self.assertIn("unavailable", assessment["uncertainty"])

    def test_refusal_wording_present_in_source_is_not_assumed_to_be_a_model_refusal(self):
        content = "---\ntitle: Conversation record\n---\nThe earlier assistant said, I cannot provide that. The conversation continued with useful project notes."
        self.source.write_text(content, encoding="utf-8")
        state = {"completed": {"url:example": {
            "record": {"title": "Conversation record"},
            "outcome": {"status": "manual_review", "reason": "policy_refusal_or_non_enrichment"},
            "capture": {"final_attempt": {"message_content": "The source records the earlier response: I cannot provide that."}}
        }}}
        (self.root / "state.json").write_text(json.dumps(state), encoding="utf-8")
        row = {**self.row, "canonical_content_sha256": review.content_hash(content), "reason": "policy_refusal_or_non_enrichment"}
        assessment = review.detail(self.root, row)["assessment"]
        self.assertIn("retain and index", assessment["recommendation"])
        self.assertIn("cannot show", assessment["recommendation_reason"])

    def test_export_placeholder_is_not_a_request(self):
        request = model_request({"stable_source_id": "test", "title": "Example", "source_type": "markdown"},
                                "Loading older messages…\nUseful source material.", ["Projects"])
        self.assertNotIn("Loading older messages", request["messages"][0]["content"])
        self.assertIn("Useful source material", request["messages"][0]["content"])


if __name__ == "__main__":
    unittest.main()
