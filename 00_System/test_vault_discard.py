"""Discard tests use only temporary Vaults and synthetic source content."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import vault_discard as discard
import vault_review as review
from vault_rebuild import build_manifest, content_hash
from ariadne_embeddings import atomic_write, empty_index, load_index


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


class DiscardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.text = "---\ntitle: Synthetic discarded source\n---\nPrivate fixture text only.\n"
        self.other_text = "---\ntitle: Synthetic shared source\n---\nShared fixture text remains.\n"
        for name, text in (("target.md", self.text), ("other.md", self.other_text)):
            path = self.root / "Failed" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.digest = content_hash(self.text)
        self.other_digest = content_hash(self.other_text)
        self.row = {"stable_source_id": "source:target", "canonical_content_sha256": self.digest,
                    "path": "Failed/target.md", "state_reference": "state.json", "reason": "summary_too_short",
                    "outcome_status": "manual_review"}
        self.key = review.key(self.row)
        self.patch = patch.object(review, "current_unresolved", return_value=[self.row])
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def indexed(self):
        library = [{"document_id": "source:target", "content_sha256": self.digest,
                    "processed_path": "Failed/target.md", "retrieval_status": "active", "entities": ["Shared entity"]},
                   {"document_id": "source:other", "content_sha256": self.other_digest,
                    "processed_path": "Failed/other.md", "retrieval_status": "active", "entities": ["Shared entity"]}]
        write(self.root / "00_System/library.json", library)
        index = empty_index()
        index["entries"] = {"target": {"document_id": "source:target", "document_content_hash": self.digest,
                                      "path": "Failed/target.md", "content": "Private fixture text only.", "embedding": [1]},
                            "other": {"document_id": "source:other", "document_content_hash": self.other_digest,
                                     "path": "Failed/other.md", "content": "Shared fixture text remains.", "embedding": [2]}}
        atomic_write(self.root, index)
        write(self.root / "00_System/Data/vault-v2/semantic-relationships.json", [
            {"source": "Failed/target.md", "target": "Shared entity", "relation_type": "mentions_entity"},
            {"source": "Failed/other.md", "target": "Shared entity", "relation_type": "mentions_entity"}])

    def test_indexed_discard_preserves_shared_entities_and_scrubs_history(self):
        self.indexed()
        archive = self.root / "Archive/Review/copy.md"
        archive.parent.mkdir(parents=True)
        archive.write_text(self.text, encoding="utf-8")
        state = {"source_ids": ["source:target", "source:other"], "completed": {
            "source:target": {"record": {"relative_path": "Failed/target.md", "canonical_content_sha256": self.digest},
                              "capture": {"message_content": "Private fixture text only."}},
            "source:other": {"record": {"relative_path": "Failed/other.md", "canonical_content_sha256": self.other_digest},
                             "capture": {"message_content": "Shared fixture text remains."}}}}
        write(self.root / "00_System/Data/vault-v2/daily-current/state.json", state)
        write(self.root / review.HISTORY / "evidence/attempt.json", {"relative_path": "Failed/target.md", "attempts": ["Private fixture text only."]})
        report = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertEqual(report["operation_status"], "complete", report.get("error"))
        self.assertTrue(report["source_deleted"] and report["retrieval"]["verified"] and report["review_resolved"])
        self.assertEqual(report["outstanding_review_count"], 0)
        self.assertFalse((self.root / "Failed/target.md").exists())
        self.assertFalse(archive.exists())
        self.assertTrue((self.root / "Failed/other.md").exists())
        self.assertEqual(set(load_index(self.root)["entries"]), {"other"})
        library = json.loads((self.root / "00_System/library.json").read_text())
        self.assertEqual(library[0]["entities"], ["Shared entity"])
        edges = json.loads((self.root / "00_System/Data/vault-v2/semantic-relationships.json").read_text())
        self.assertEqual([edge["source"] for edge in edges], ["Failed/other.md"])
        saved = json.loads((self.root / "00_System/Data/vault-v2/daily-current/state.json").read_text())
        self.assertEqual(saved["source_ids"], ["source:other"])
        self.assertNotIn("Private fixture text", json.dumps(saved))
        self.assertFalse((self.root / review.HISTORY / "evidence/attempt.json").exists())
        again = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertTrue(again["review_resolved"])
        self.assertEqual(len(review.queue(self.root)), 0)

    def test_unindexed_confirmation_and_rebuild_block(self):
        with self.assertRaisesRegex(ValueError, "confirmation"):
            review.resolve(self.root, self.key, "discard")
        result = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertEqual(result["operation_status"], "complete", result.get("error"))
        self.assertEqual(result["removed_index_entries"], 0)
        (self.root / "Inbox").mkdir()
        (self.root / "Inbox/reintroduced.md").write_text(self.text, encoding="utf-8")
        self.assertNotIn(self.digest, [r["canonical_content_sha256"] for r in build_manifest(self.root)["records"]])
        from daily_rebuild_ingest import inbox_manifest
        with self.assertRaisesRegex(RuntimeError, "discarded revision"):
            inbox_manifest(self.root)
        with self.assertRaisesRegex(RuntimeError, "discarded revision"):
            discard.assert_allowed(self.root, [{"canonical_content_sha256": self.digest}])
        with self.assertRaisesRegex(RuntimeError, "discarded revision"):
            review.require_outstanding(self.root, self.row)
        from integrate_rebuild import publish_staged
        staged = self.root / "00_System/Data/vault-v2/daily/old-run"
        write(staged / "source-manifest.json", {"records": [{"canonical_content_sha256": self.digest}]})
        with self.assertRaisesRegex(RuntimeError, "discarded revision"):
            publish_staged(self.root, staged)
        from daily_rebuild_ingest import run_record
        with self.assertRaisesRegex(RuntimeError, "discarded revision"):
            run_record(self.root, {"canonical_content_sha256": self.digest}, [])

    def test_interrupted_cleanup_stays_pending_and_can_be_resumed(self):
        self.indexed()
        from run_rebuild import atomic_bytes
        def fail_cleanup(path, data, *args):
            if path.name == "library.json":
                raise OSError("fixture write failure")
            return atomic_bytes(path, data, *args)
        with patch("run_rebuild.atomic_bytes", side_effect=fail_cleanup):
            failed = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertEqual(failed["operation_status"], "error")
        self.assertFalse(failed["review_resolved"])
        self.assertTrue(review.queue(self.root)[0]["discard_pending"])
        from rebuild_lock import ingestion_lock
        with self.assertRaisesRegex(RuntimeError, "cleanup is pending"):
            with ingestion_lock(self.root):
                self.fail("A writer acquired the lock while discard was pending")
        with self.assertRaisesRegex(ValueError, "pending"):
            review.resolve(self.root, self.key, "archive")
        completed = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertEqual(completed["operation_status"], "complete", completed.get("error"))
        self.assertFalse(review.queue(self.root))

    def test_shared_revision_conflict_stops_before_deletion(self):
        write(self.root / "00_System/library.json", [{"document_id": "different", "content_sha256": self.digest}])
        result = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertEqual(result["operation_status"], "error")
        self.assertTrue((self.root / "Failed/target.md").is_file())
        self.assertFalse(discard.is_discarded(self.root, self.digest))

    def test_committed_source_is_not_mistaken_for_permanent_removal(self):
        from types import SimpleNamespace
        with patch.object(Path, "exists", return_value=True), \
             patch.object(discard.subprocess, "run", return_value=SimpleNamespace(returncode=0, stdout="committed")):
            with self.assertRaisesRegex(RuntimeError, "Git history"):
                discard._check_git_history(self.root, {"Failed/target.md"}, set(), self.digest, "source:target")
        with patch.object(discard, "_check_git_history", side_effect=RuntimeError("Git history contains this source.")):
            result = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertEqual(result["operation_status"], "error")
        self.assertIn("Git history", result["error"])
        self.assertTrue((self.root / "Failed/target.md").is_file())
        self.assertFalse(discard.is_discarded(self.root, self.digest))

    def test_lineage_keeps_other_revisions(self):
        lineage = {"identity": "source:target", "active_path": "Failed/target.md", "active_sha256": self.digest,
                   "superseded": [{"path": "Processed/older.md", "sha256": self.other_digest}]}
        cleaned = discard._scrub(lineage, self.digest, {"Failed/target.md"})
        self.assertIsNone(cleaned["active_path"])
        self.assertEqual(cleaned["superseded"], lineage["superseded"])

    def test_generated_reports_and_raw_segment_checkpoints_are_removed(self):
        import hashlib
        raw = self.text.replace("only.", "only.  ")
        (self.root / "Failed/target.md").write_text(raw, encoding="utf-8")
        self.assertEqual(content_hash(raw), self.digest)
        data = self.root / "00_System/Data/vault-v2"
        checkpoint = data / "full/current-segments.json"
        write(checkpoint, {"relative_path": "Failed/target.md", "content_hash": hashlib.sha256(raw.encode()).hexdigest(),
                           "captures": ["Private fixture text only."]})
        report = self.root / "Reports/vault-v2/source-reconciliation.md"
        report.parent.mkdir(parents=True)
        report.write_text("- Failed/target.md\n- Failed/other.md\n", encoding="utf-8")
        result = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertEqual(result["operation_status"], "complete", result.get("error"))
        self.assertFalse(checkpoint.exists())
        self.assertEqual(report.read_text(encoding="utf-8"), "- Failed/other.md\n")

    def test_consecutive_discards_update_queue_and_preserve_remaining_index(self):
        self.indexed()
        other = {**self.row, "stable_source_id": "source:other", "canonical_content_sha256": self.other_digest,
                 "path": "Failed/other.md"}
        with patch.object(review, "current_unresolved", return_value=[self.row, other]):
            first = review.resolve(self.root, self.key, "discard", confirmed=True)
            self.assertEqual(first["operation_status"], "complete", first.get("error"))
            self.assertEqual(first["outstanding_review_count"], 1)
            self.assertEqual(set(load_index(self.root)["entries"]), {"other"})
            second = review.resolve(self.root, review.key(other), "discard", confirmed=True)
            self.assertEqual(second["operation_status"], "complete", second.get("error"))
            self.assertEqual(second["outstanding_review_count"], 0)
            self.assertFalse(load_index(self.root)["entries"])

    def test_rollback_snapshot_screening_preserves_unrelated_indexes(self):
        snapshot = self.root / "Archive/IntegrationRollback/old/00_System/Data/embedding-index.json"
        write(snapshot, {"entries": {"other": {"document_id": "source:other", "document_content_hash": self.other_digest}}})
        target = self.root / "Archive/IntegrationRollback/new/00_System/Data/embedding-index.json"
        write(target, {"entries": {"target": {"document_id": "source:target", "document_content_hash": self.digest},
                                    "other": {"document_id": "source:other", "document_content_hash": self.other_digest}}})
        original_read = discard._read_artifact
        def read_checked(path):
            self.assertNotEqual(path, snapshot, "An unrelated embedding snapshot was decoded")
            return original_read(path)
        with patch.object(discard, "_read_artifact", side_effect=read_checked):
            result = review.resolve(self.root, self.key, "discard", confirmed=True)
        self.assertEqual(result["operation_status"], "complete", result.get("error"))
        self.assertEqual(set(json.loads(snapshot.read_text())["entries"]), {"other"})
        self.assertEqual(set(json.loads(target.read_text())["entries"]), {"other"})

    def test_reference_screen_handles_escaped_paths_and_chunk_boundaries(self):
        path = self.root / "screen.json"
        term = "Failed/ตัวอย่าง.md"
        encoded = json.dumps(term, ensure_ascii=True)[1:-1].replace("/", "\\/").encode()
        path.write_bytes(b"x" * (4 * 1024 * 1024 - 3) + encoded)
        self.assertTrue(discard._contains_reference(path, {term}))
        self.assertFalse(discard._contains_reference(path, {"unrelated"}))


if __name__ == "__main__":
    unittest.main()
