import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from vault_source_quality import assess_source, minimal_proposal
from run_rebuild_pilot import validate_semantics
import daily_rebuild_ingest as daily
import ariadne_embeddings as embeddings


class ReliabilityTests(unittest.TestCase):
    def test_december_context_summary_is_valid(self):
        # Captured summary from segment 19 of the 24 December management page.
        summary = ("The assistant acknowledges a user request to save the current chat transcript as a Markdown "
                   "file in a specified directory, noting that it will include all accessible messages and "
                   "mark any unavailable content.")
        self.assertIsNone(validate_semantics({"summary": summary}))

    def test_historical_errors_are_source_data(self):
        text = "# Incident report\nAssistant: I cannot access the previous chat. Error: operation exited."
        self.assertEqual(assess_source(text)["kind"], "meaningful")
        self.assertEqual(assess_source("---\ntitle: Empty\n---\n<!-- nothing -->")["kind"], "empty")
        self.assertEqual(assess_source("placeholder")["kind"], "empty")
        self.assertEqual(assess_source("abc\x00def")["kind"], "corrupt")

    def test_failed_enrichment_retains_verified_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Inbox").mkdir()
            path = root / "Inbox/a.md"
            path.write_text("A useful incident report.", encoding="utf-8")
            record = {"stable_source_id": "a", "relative_path": "Inbox/a.md",
                      "canonical_content_sha256": daily.content_hash(path.read_text())}
            with patch.object(daily, "_run_enrichment", return_value=(
                {"status": "manual_review", "reason": "summary_too_short"}, {"attempts": []})):
                outcome, _ = daily.run_record(root, record, [])
            self.assertEqual(outcome["status"], "accepted")
            self.assertEqual(outcome["enrichment_status"], "unavailable")
            self.assertEqual(outcome["proposal"], minimal_proposal())
            self.assertTrue(path.is_file())

    def test_quarantine_does_not_call_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "empty.md").write_text("---\ntitle: Empty\n---\n")
            with patch.object(daily, "_run_enrichment") as model:
                outcome, _ = daily.run_record(root, {"stable_source_id": "a", "relative_path": "empty.md"}, [])
            self.assertEqual(outcome["status"], "rejected_content")
            model.assert_not_called()

    def test_additive_index_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def chunk(name):
                return {"path": name + ".md", "heading": "Heading", "chunk_id": name,
                        "content": name, "content_hash": embeddings.chunk_hash("Heading", name)}
            embeddings.build_index(root, [chunk("old")], embed=lambda *_: [0.1, 0.2])
            before = embeddings.load_index(root)["entries"]
            calls = []
            def embed(text, model):
                calls.append(text)
                return [0.3, 0.4]
            embeddings.build_index(root, [chunk("new")], preserve_existing=True, embed=embed)
            after = embeddings.load_index(root)["entries"]
            self.assertTrue(all(after[k] == v for k, v in before.items()))
            embeddings.build_index(root, [chunk("new")], preserve_existing=True, embed=embed)
            self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
