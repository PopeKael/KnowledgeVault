"""Focused Process Inbox outcome counts and completion reporting regressions."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_rebuild_ingest as daily
import integrate_rebuild as integration


class DailyOutcomeReportingTests(unittest.TestCase):
    def outcomes(self, statuses):
        return [{"stable_source_id": str(i), "status": status, "reason": None}
                for i, status in enumerate(statuses)]

    def assert_mixed_counts(self, report):
        self.assertEqual(report["accepted"], 2)
        self.assertEqual(report["retryable_processing_failure"], 1)
        self.assertEqual(report["manual_review"], 1)
        self.assertEqual(report["rejected_content"], 1)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["rejected"], 1)
        self.assertEqual(report["total_records"], 5)
        self.assertEqual(sum(report["outcome_counts"].values()), 5)
        self.assertEqual(report["unresolved_count"], 2)
        self.assertEqual(report["completion_status"], "completed_with_unresolved")
        self.assertIn("2 unresolved records remain", report["completion_message"])

    def mixed_outcomes(self):
        return self.outcomes(["accepted", "retryable_processing_failure", "manual_review",
                              "rejected_content", "accepted"])

    def test_mixed_current_outcomes_are_all_counted(self):
        self.assert_mixed_counts(integration.outcome_reporting(self.mixed_outcomes()))

    def test_accepted_only_batch_has_no_unresolved_records(self):
        report = integration.outcome_reporting(self.outcomes(["accepted", "accepted"]))
        self.assertEqual(report["completion_status"], "completed")
        self.assertEqual(report["unresolved_count"], 0)
        self.assertEqual(report["manual_review"], 0)
        self.assertEqual(report["retryable_processing_failure"], 0)
        self.assertEqual(report["rejected_content"], 0)

    def test_rejected_only_batch_reports_rejections_without_unresolved(self):
        report = integration.outcome_reporting(self.outcomes(["rejected_content"]))
        self.assertEqual(report["completion_status"], "completed_with_rejections")
        self.assertEqual(report["unresolved_count"], 0)
        self.assertIn("1 rejected content", report["completion_message"])

    def test_existing_checkpoint_statuses_remain_in_totals(self):
        report = integration.outcome_reporting(self.outcomes(["failed", "rejected", "partial_requires_review"]))
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["rejected"], 1)
        self.assertEqual(report["unresolved_count"], 2)
        self.assertEqual(sum(report["outcome_counts"].values()), 3)

    def test_process_inbox_persists_correct_mixed_integration_report(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            run_dir = root / "00_System/Data/vault-v2/daily/test"
            run_dir.mkdir(parents=True)
            outcomes = self.mixed_outcomes()
            records = [{"stable_source_id": outcome["stable_source_id"], "relative_path": "source.md",
                        "canonical_content_sha256": "test-hash"} for outcome in outcomes]
            (root / "source.md").write_text("Fixture source", encoding="utf-8")
            integration.write_json(run_dir / "state.json", {"completed": {
                outcome["stable_source_id"]: {"outcome": outcome} for outcome in outcomes}})
            integration.write_json(run_dir / "source-manifest.json", {"records": records})
            integration.write_json(run_dir / "catalogue.json", outcomes)
            (run_dir / "model-captures.jsonl").write_text("\n".join(
                json.dumps({"stable_source_id": outcome["stable_source_id"]}) for outcome in outcomes), encoding="utf-8")
            stack.enter_context(patch.object(sys, "argv", ["integrate_rebuild.py", "--vault", str(root),
                                                         "--run-dir", str(run_dir), "--merge-existing"]))
            for name, value in {"content_hash": "test-hash", "preserve_previous": [], "file_sources": [],
                                "build_library": [{"document_id": "existing"}],
                                "build_review_queue": ([], ""), "build_wiki": ("", "", "")}.items():
                stack.enter_context(patch.object(integration, name, return_value=value))
            output = stack.enter_context(redirect_stdout(io.StringIO()))
            self.assertEqual(integration.main(), 0)
            report = json.loads((root / "Reports/vault-v2/integration.json").read_text(encoding="utf-8"))
            self.assert_mixed_counts(report)
            self.assertEqual(report["active_catalogue_records"], 1)
            self.assertEqual(report["review_queue_count"], 0)
            self.assertIn("completed_with_unresolved", output.getvalue())
            self.assertEqual(report["integration_version"], 2)
            self.assertEqual(report["active_catalogue_copy"], "00_System/Data/vault-v2/active-catalogue.json")
            self.assertTrue((root / "Review/vault-v2-human-review.json").is_file())
            self.assertFalse((root / "00_System/Data/rebuild-v1").exists())
            self.assertFalse(list((root / "Reports").glob("rebuild-v1-*")))
            self.assertFalse((root / "00_System/Data/full-vault-rebuild-v2").exists())

    def daily_fixture(self, stack, root, outcomes):
        records = [{"stable_source_id": outcome["stable_source_id"],
                    "relative_path": f"Inbox/{outcome['stable_source_id']}.md"} for outcome in outcomes]
        manifest = {"records": records, "validation": {"unreadable_count": 0},
                    "deduplication": {"resolved_conflict_count": 0, "superseded_file_count": 0}}
        stack.enter_context(patch.object(sys, "argv", ["daily_rebuild_ingest.py", "--vault", str(root)]))
        stack.enter_context(patch.object(daily, "inbox_manifest", return_value=manifest))
        mocks = {}
        for name in ("verify_model_available", "choose_output", "write_manifest", "archive_superseded_records",
                     "atomic_json", "load_domains", "run_record", "materialise", "chunk_records", "build_index"):
            mocks[name] = stack.enter_context(patch.object(daily, name))
        mocks["choose_output"].return_value = root / "00_System/Data/vault-v2/daily-current"
        mocks["archive_superseded_records"].return_value = []
        mocks["load_domains"].return_value = []
        mocks["run_record"].side_effect = [(outcome, {}) for outcome in outcomes]
        mocks["chunk_records"].return_value = []
        mocks["build_index"].return_value = {}
        mocks["subprocess"] = stack.enter_context(patch.object(daily.subprocess, "run"))
        return mocks

    def test_daily_completion_message_clearly_reports_unresolved_records(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            self.daily_fixture(stack, Path(temp), self.mixed_outcomes())
            output = stack.enter_context(redirect_stdout(io.StringIO()))
            self.assertEqual(daily.main(), 0)
            self.assertIn(integration.outcome_reporting(self.mixed_outcomes())["completion_message"], output.getvalue())
            self.assertNotIn("Daily rebuild-v1 ingestion complete.", output.getvalue())

    def test_zero_eligible_files_reports_no_work_without_processing_or_reports(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            inbox = root / "Inbox"
            inbox.mkdir()
            accounted = inbox / "already-accounted.md"
            accounted.write_text("Already represented in v2", encoding="utf-8")
            before = accounted.read_bytes()
            mocks = self.daily_fixture(stack, root, [])
            output = stack.enter_context(redirect_stdout(io.StringIO()))
            self.assertEqual(daily.main(), 0)
            self.assertIn("No eligible new Inbox files. Nothing to ingest.", output.getvalue())
            self.assertNotIn("Inbox is empty", output.getvalue())
            for mock in mocks.values():
                mock.assert_not_called()
            self.assertEqual(accounted.read_bytes(), before)
            self.assertFalse((root / "00_System/Data").exists())


if __name__ == "__main__":
    unittest.main()
