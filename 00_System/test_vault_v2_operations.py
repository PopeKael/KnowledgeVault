"""Control-boundary tests using temporary vaults and mocked model calls."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ariadne_embeddings as embeddings
import audit_v2_failures as audit
import build_embeddings as embedding_cli
import daily_rebuild_ingest as daily
import full_vault_rebuild as rebuild
from integrate_rebuild import write_json
from vault_operations import DATA_REL, REBUILD_REL, current_unresolved


class V2OperationsTests(unittest.TestCase):
    def fixture(self, root):
        records = [{"stable_source_id": name, "relative_path": f"Failed/{name}.md",
                    "canonical_content_sha256": name + "-hash"}
                   for name in ("retry", "manual", "rejected", "accepted", "superseded")]
        write_json(root / REBUILD_REL / "catalogue.json", {"records": records})
        write_json(root / REBUILD_REL / "checkpoint.json", {"updated_at": "2026-09-30T00:00:00Z"})
        write_json(root / REBUILD_REL / "revision-lineage.json", {"groups": [
            {"active_path": record["relative_path"]} for record in records[:-1]]})
        failures = [{"path": record["relative_path"], "status": "failed", "reason": "fixture",
                     "reingest_status": "manual_review" if record["stable_source_id"] == "manual" else "retryable_processing_failure",
                     "retryable": record["stable_source_id"] != "manual",
                     "review_required": record["stable_source_id"] == "manual"} for record in records]
        failures[2].update(reingest_status="rejected_content", retryable=False)
        write_json(root / REBUILD_REL / "failures.json", failures)
        write_json(root / "00_System/library.json", [{"document_id": "accepted", "content_sha256": "accepted-hash",
                    "workflow_status": "accepted", "retrieval_status": "active"}])
        # Historical malformed evidence must never influence the current audit.
        old = root / "Reports/Failed-Ingestion-Audit-old.json"
        old.parent.mkdir(parents=True)
        old.write_text("invalid historical JSON", encoding="utf-8")
        return records

    def state(self, root, record, status, stamp="2026-10-01T00:00:00Z", folder="daily-current"):
        write_json(root / DATA_REL / folder / "state.json", {"version": 2, "updated_at": stamp, "integration_complete": True,
                   "completed": {record["stable_source_id"]: {"record": record,
                                  "outcome": {"status": status, "reason": "daily fixture"}}}})

    def test_audit_uses_active_v2_failures_excluding_accepted_and_superseded(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.fixture(root)
            report = audit.audit(root)
            self.assertEqual(report["total_unresolved"], 3)
            self.assertEqual(report["retryable"], 1)
            self.assertEqual(report["manual_review"], 1)
            self.assertEqual({row["stable_source_id"] for row in report["items"]}, {"retry", "manual", "rejected"})

    def test_newer_daily_acceptance_resolves_baseline_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            records = self.fixture(root)
            self.state(root, records[0], "accepted")
            self.assertNotIn("retry", {row["stable_source_id"] for row in current_unresolved(root)})

    def test_failed_new_revision_stays_unresolved_despite_accepted_old_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            records = self.fixture(root)
            record = {**records[3], "canonical_content_sha256": "new-revision-hash"}
            self.state(root, record, "manual_review")
            rows = {row["stable_source_id"]: row for row in current_unresolved(root)}
            self.assertEqual(rows["accepted"]["canonical_content_sha256"], "new-revision-hash")
            self.assertTrue(rows["accepted"]["review_required"])

    def test_daily_state_older_than_rebuild_is_not_current(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            records = self.fixture(root)
            self.state(root, records[0], "accepted", stamp="2026-09-01T00:00:00Z")
            self.assertIn("retry", {row["stable_source_id"] for row in current_unresolved(root)})

    def test_daily_selection_accounts_for_current_manual_review_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = {"stable_source_id": "new", "relative_path": "Inbox/new.md", "canonical_content_sha256": "new-hash"}
            self.state(root, record, "manual_review")
            selected, report = daily.filter_v2_accounted_sources(root, [record])
            self.assertEqual(selected, [])
            self.assertEqual(report["skipped_counts"]["manual_review"], 1)

    def test_output_selection_ignores_historical_v1_checkpoints(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            historical = root / "00_System/Data/rebuild-v1/daily-current/state.json"
            write_json(historical, {"manifest_sha256": "same"})
            before = historical.read_bytes()
            self.assertEqual(daily.choose_output(root, "same"), root / DATA_REL / "daily-current")
            self.assertEqual(historical.read_bytes(), before)

    def test_audit_dry_run_does_not_write_and_normal_report_is_v2(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.fixture(root)
            before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
            with patch.object(sys, "argv", ["audit", "--vault", str(root), "--dry-run"]), redirect_stdout(io.StringIO()):
                self.assertEqual(audit.main(), 0)
            self.assertEqual(before, {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()})
            with patch.object(sys, "argv", ["audit", "--vault", str(root), "--stamp", "test"]), redirect_stdout(io.StringIO()):
                self.assertEqual(audit.main(), 0)
            self.assertTrue((root / "Reports/vault-v2/failure-audit-test.json").is_file())
            self.assertEqual((root / "Reports/Failed-Ingestion-Audit-old.json").read_text(), "invalid historical JSON")

    def test_full_rebuild_dry_run_never_enters_ingestion(self):
        with patch.object(sys, "argv", ["full_vault_rebuild", "--dry-run"]), patch.object(rebuild, "run") as run, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(rebuild.main(), 0)
            run.assert_not_called()
            report = json.loads(output.getvalue())
            self.assertEqual(report["output"], REBUILD_REL.as_posix())

    def test_full_rebuild_evidence_reader_prefers_v2_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            historical = root / "Reports/Failed-Ingestion-Audit-old.json"
            write_json(historical, {"items": [{"vault_relative_path": "Failed/note.md", "reason": "historical"}]})
            before = historical.read_bytes()
            write_json(root / "Reports/vault-v2/failure-audit-current.json",
                       {"items": [{"path": "Failed/note.md", "reason": "current"}]})
            evidence = rebuild.load_failure_evidence(root)
            self.assertEqual(evidence["failed/note.md"]["reason"], "current")
            self.assertEqual(historical.read_bytes(), before)

    def chunk(self):
        return {"path": "Failed/accepted.md", "document_id": "accepted", "heading": "Evidence", "chunk_id": "accepted#chunk-0",
                "content": "Accepted material", "content_hash": "hash"}

    def test_embedding_rebuild_failure_keeps_live_index(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            embeddings.build_index(root, [self.chunk()], embed=lambda *_: [0.1, 0.2])
            before = embeddings.index_path(root).read_bytes()
            with patch.object(embedding_cli, "ROOT", root), patch.object(embedding_cli, "chunk_records", return_value=[self.chunk()]) as resolve, \
                    patch.object(embeddings, "ollama_embed_many", side_effect=RuntimeError("fixture failure")), self.assertRaisesRegex(RuntimeError, "not published"):
                embedding_cli.update_index(True, embeddings.DEFAULT_MODEL)
            resolve.assert_called_once_with(strict=True)
            self.assertEqual(embeddings.index_path(root).read_bytes(), before)

    def test_successful_embedding_rebuild_regenerates_vectors_and_publishes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            embeddings.build_index(root, [self.chunk()], embed=lambda *_: [0.1, 0.2])
            with patch.object(embedding_cli, "ROOT", root), patch.object(embedding_cli, "chunk_records", return_value=[self.chunk()]), \
                    patch.object(embeddings, "ollama_embed_many", return_value=[[0.8, 0.9]]) as embed:
                report = embedding_cli.update_index(True, embeddings.DEFAULT_MODEL)
            embed.assert_called_once()
            self.assertEqual(report["indexed"], 1)
            self.assertEqual(next(iter(embeddings.load_index(root)["entries"].values()))["embedding"], [0.8, 0.9])

    def test_embedding_dry_run_does_not_embed_or_publish(self):
        with patch.object(sys, "argv", ["embeddings", "--rebuild", "--dry-run"]), \
                patch.object(embedding_cli, "chunk_records", return_value=[self.chunk()]) as resolve, \
                patch.object(embedding_cli, "update_index") as update, redirect_stdout(io.StringIO()):
            self.assertEqual(embedding_cli.main(), 0)
            resolve.assert_called_once_with(strict=True)
            update.assert_not_called()

    def test_daily_completion_persists_only_v2_state_and_reports(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = {"stable_source_id": "new", "relative_path": "Inbox/new.md", "canonical_content_sha256": "new-hash"}
            manifest = {"records": [record], "validation": {"unreadable_count": 0},
                        "deduplication": {"resolved_conflict_count": 0, "superseded_file_count": 0}}
            with patch.object(sys, "argv", ["daily", "--vault", str(root)]), \
                    patch.object(daily, "inbox_manifest", return_value=manifest), \
                    patch.object(daily, "verify_model_available"), patch.object(daily, "archive_superseded_records", return_value=[]), \
                    patch.object(daily, "load_domains", return_value=[]), \
                    patch.object(daily, "run_record", return_value=({"stable_source_id": "new", "status": "manual_review", "reason": "fixture"}, {"stable_source_id": "new"})), \
                    patch.object(daily.subprocess, "run"), patch.object(daily, "chunk_records", return_value=[]), \
                    patch.object(daily, "build_index", return_value={"chunks": 0}), redirect_stdout(io.StringIO()):
                self.assertEqual(daily.main(), 0)
            state = json.loads((root / DATA_REL / "daily-current/state.json").read_text())
            self.assertEqual(state["version"], 2)
            completion = json.loads((root / "Reports/vault-v2/daily-completion.json").read_text())
            self.assertEqual(completion["manual_review"], 1)
            self.assertEqual(completion["completion_status"], "completed_with_unresolved")
            self.assertTrue((root / DATA_REL / "daily-current/completion-report.json").exists())
            self.assertFalse((root / "00_System/Data/rebuild-v1").exists())

    def test_current_local_only_paths_are_protected_like_historical_state(self):
        root = Path(__file__).resolve().parent.parent
        ignore = (root / ".gitignore").read_text(encoding="utf-8")
        commit = (root / "00_System/Commit.ps1").read_text(encoding="utf-8-sig")
        for path in ("/00_System/Data/vault-v2/", "/00_System/Data/full-vault-rebuild-v2/", "Reports/vault-v2/"):
            self.assertIn(path, ignore)
        self.assertIn("privacy_check.py", commit)
        from privacy_check import allowed
        for path in ("00_System/Data/vault-v2/state.json",
                     "00_System/Data/full-vault-rebuild-v2/state.json",
                     "Reports/vault-v2/report.json", "00_System/library.json"):
            self.assertFalse(allowed(path))


if __name__ == "__main__":
    unittest.main()
