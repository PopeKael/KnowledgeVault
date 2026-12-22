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
                    "path": "Failed/source.md", "state_reference": "state.json", "outcome_status": "manual_review"}
        self.key = review.key(self.row)
        self.patch = patch.object(review, "current_unresolved", return_value=[self.row])
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def test_defer_archive_persist_and_preserve(self):
        review.resolve(self.root, self.key, "defer")
        self.assertEqual(len(review.queue(self.root)), 1)
        review.resolve(self.root, self.key, "archive")
        self.assertEqual(review.queue(self.root), [])
        self.assertTrue(self.source.is_file())
        events = review.history(self.root)
        self.assertEqual([e["action"] for e in events], ["defer", "archive"])
        self.assertEqual((self.root / events[-1]["destination"]).read_bytes(), self.source.read_bytes())
        with self.assertRaises(ValueError):
            review.resolve(self.root, self.key, "archive")

    def test_changed_source_cannot_be_resolved(self):
        self.source.write_text("changed", encoding="utf-8")
        with self.assertRaises(ValueError):
            review.resolve(self.root, self.key, "archive")
        self.assertEqual(review.history(self.root), [])

    def test_retry_failure_stays_open(self):
        with patch.object(review, "source_record", return_value=({"stable_source_id": "url:example"}, {}, {})), \
             patch("daily_rebuild_ingest.run_record", return_value=({"status": "manual_review", "reason": "fixture"}, {"attempts": []})):
            with self.assertRaises(ValueError):
                review.resolve(self.root, self.key, "retry")
        self.assertEqual(len(review.queue(self.root)), 1)
        self.assertEqual(review.history(self.root)[0]["action"], "retry_result")

    def test_retain_uses_publication_and_preserves_source(self):
        with patch.object(review, "publish") as publish:
            review.resolve(self.root, self.key, "retain")
            self.assertEqual(publish.call_args.args[-1], "retain")
            self.assertEqual(publish.call_args.args[2]["entities"], [])
        self.assertTrue(self.source.is_file())

    def test_refusal_and_description_are_distinct(self):
        self.assertEqual(validate_semantics({"summary": "I'm sorry, I cannot provide a summary of this source."}),
                         "policy_refusal_or_non_enrichment")
        self.assertEqual(validate_semantics({"summary": "The assistant says the earlier discussion is unavailable and cannot provide a summary."}),
                         "source_context_mismatch")
        self.assertIsNone(validate_semantics({"summary": "The workflow records decisions, test results and the next steps for the project."}))

    def test_export_placeholder_is_not_a_request(self):
        request = model_request({"stable_source_id": "test", "title": "Example", "source_type": "markdown"},
                                "Loading older messages…\nUseful source material.", ["Projects"])
        self.assertNotIn("Loading older messages", request["messages"][0]["content"])
        self.assertIn("Useful source material", request["messages"][0]["content"])


if __name__ == "__main__":
    unittest.main()
