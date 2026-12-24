"""Logical discard tests use disposable Vaults only."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import vault_discard as discard
import vault_review as review
from vault_rebuild import build_manifest, content_hash
from rebuild_lock import ingestion_lock


class LogicalDiscardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.rows = []
        for name in ("first", "second"):
            path = self.root / "Failed" / (name + ".md")
            path.parent.mkdir(exist_ok=True)
            text = f"---\ntitle: {name}\n---\nSynthetic source {name}.\n"
            path.write_text(text, encoding="utf-8")
            row = {"stable_source_id": "source:" + name, "canonical_content_sha256": content_hash(text),
                   "path": "Failed/" + name + ".md", "state_reference": "state.json",
                   "reason": "summary_too_short", "outcome_status": "manual_review"}
            row["key"] = review.key(row)
            self.rows.append(row)
        self.patch = patch.object(review, "current_unresolved", return_value=self.rows)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.library = self.root / "00_System/library.json"
        self.library.parent.mkdir()
        self.library.write_text(json.dumps([
            {"document_id": r["stable_source_id"], "content_sha256": r["canonical_content_sha256"],
             "retrieval_status": "active", "processed_path": r["path"]} for r in self.rows]), encoding="utf-8")

    def test_consecutive_discard_preserves_sources_and_never_reads_snapshots(self):
        snapshot = self.root / "Archive/IntegrationRollback/old/00_System/Data/embedding-index.json"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(b"opaque historical snapshot")
        live_index = self.root / "00_System/Data/embedding-index.json"
        live_index.parent.mkdir(parents=True)
        live_index.write_bytes(b"opaque live vectors")
        with patch("ariadne_embeddings.load_index", side_effect=AssertionError("index loaded")):
            for i, row in enumerate(self.rows):
                result = review.resolve(self.root, row["key"], "discard", confirmed=True)
                self.assertEqual(result["operation_status"], "complete", result.get("error"))
                self.assertEqual(result["outstanding_review_count"], 1 - i)
                self.assertTrue(result["source_preserved"] and result["retrieval"]["verified"])
                self.assertTrue((self.root / result["final_source_path"]).is_file())
                self.assertFalse((self.root / row["path"]).exists())
        self.assertEqual(snapshot.read_bytes(), b"opaque historical snapshot")
        self.assertEqual(live_index.read_bytes(), b"opaque live vectors")
        self.assertEqual(json.loads(self.library.read_text()), [])
        self.assertFalse(review.queue(self.root))
        self.assertTrue(review.resolve(self.root, self.rows[0]["key"], "discard", confirmed=True)["review_resolved"])

    def test_cancel_and_conflicting_source_leave_everything_intact(self):
        row = self.rows[0]
        with self.assertRaisesRegex(ValueError, "confirmation"):
            review.resolve(self.root, row["key"], "discard")
        self.assertFalse(discard.is_discarded(self.root, row["canonical_content_sha256"]))
        (self.root / row["path"]).write_text("changed", encoding="utf-8")
        result = review.resolve(self.root, row["key"], "discard", confirmed=True)
        self.assertEqual(result["operation_status"], "error")
        self.assertFalse((self.root / "Logs/vault-v2-ingest.lock").exists())
        self.assertEqual(len(review.queue(self.root)), 2)

    def test_failure_after_move_resumes_and_unlocks(self):
        row = self.rows[0]
        from run_rebuild import atomic_json
        def fail_catalogue(path, data):
            if path == self.library:
                raise OSError("fixture failure")
            return atomic_json(path, data)
        with patch("run_rebuild.atomic_json", side_effect=fail_catalogue):
            result = review.resolve(self.root, row["key"], "discard", confirmed=True)
        self.assertEqual(result["operation_status"], "error")
        self.assertFalse((self.root / "Logs/vault-v2-ingest.lock").exists())
        self.assertTrue(review.queue(self.root)[0].get("discard_pending") or
                        any(r.get("discard_pending") for r in review.queue(self.root)))
        with self.assertRaisesRegex(RuntimeError, "pending"):
            with ingestion_lock(self.root):
                pass
        completed = review.resolve(self.root, row["key"], "discard", confirmed=True)
        self.assertEqual(completed["operation_status"], "complete", completed.get("error"))
        self.assertEqual(len(review.queue(self.root)), 1)

    def test_reintroduced_revision_and_checkpoint_are_excluded(self):
        row = self.rows[0]
        original = (self.root / row["path"]).read_bytes()
        review.resolve(self.root, row["key"], "discard", confirmed=True)
        (self.root / "Inbox").mkdir()
        (self.root / "Inbox/reintroduced.md").write_bytes(original)
        self.assertNotIn(row["canonical_content_sha256"], [r["canonical_content_sha256"] for r in build_manifest(self.root)["records"]])
        from daily_rebuild_ingest import inbox_manifest
        self.assertFalse(inbox_manifest(self.root)["records"])
        with self.assertRaisesRegex(RuntimeError, "discarded revision"):
            discard.assert_allowed(self.root, [row])
        from run_rebuild import run_record
        with self.assertRaisesRegex(RuntimeError, "discarded revision"):
            run_record(self.root, row, [])

    def test_retrieval_gate_excludes_pending_even_before_catalogue_update(self):
        import ariadne_mcp
        row = self.rows[0]
        path = discard.block_path(self.root, row["canonical_content_sha256"])
        path.parent.mkdir(parents=True)
        path.write_text('{"state":"pending"}', encoding="utf-8")
        with patch.object(ariadne_mcp, "ROOT", self.root), patch.object(ariadne_mcp, "LIBRARY_PATH", self.library):
            self.assertEqual([r["document_id"] for r in ariadne_mcp.load_library()], ["source:second"])

    def test_only_dead_tagged_discard_lock_can_be_reclaimed(self):
        lock = self.root / "Logs/vault-v2-ingest.lock"
        lock.parent.mkdir()
        lock.write_text(json.dumps({"pid": os.getpid(), "operation": "discard"}), encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "holds"):
            with ingestion_lock(self.root):
                pass
        lock.write_text(json.dumps({"pid": 99999999, "operation": "ingest"}), encoding="utf-8")
        with patch("rebuild_lock._owner_alive", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "holds"):
                with ingestion_lock(self.root):
                    pass
            lock.write_text(json.dumps({"pid": 99999999, "operation": "discard"}), encoding="utf-8")
            with ingestion_lock(self.root):
                self.assertTrue(lock.exists())
        self.assertFalse(lock.exists())

    def test_terminated_review_worker_lock_is_reclaimed(self):
        script = ("import sys,time; from pathlib import Path; from rebuild_lock import ingestion_lock; "
                  "ctx=ingestion_lock(Path(sys.argv[1]), operation='discard'); ctx.__enter__(); "
                  "print('locked', flush=True); time.sleep(60)")
        worker = subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root)],
                                  cwd=Path(__file__).parent, stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(worker.stdout.readline().strip(), "locked")
            worker.terminate()
            worker.wait(timeout=15)
            with ingestion_lock(self.root):
                self.assertTrue((self.root / "Logs/vault-v2-ingest.lock").is_file())
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=15)
            worker.stdout.close()


if __name__ == "__main__":
    unittest.main()
