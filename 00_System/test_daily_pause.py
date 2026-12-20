"""Offline proof that pause/failure stops preserve a resumable daily snapshot."""
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import daily_rebuild_ingest as daily
from vault_rebuild import source_record


class DailyPauseTests(unittest.TestCase):
    def test_stop_during_embeddings_resumes_after_moved_source_without_reintegration(self):
        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            root = Path(temporary)
            (root / "Inbox").mkdir()
            source = root / "Inbox/source.md"
            source.write_text("A complete source preserved during embedding interruption.", encoding="utf-8")
            record = source_record(root, "Inbox", source)
            manifest = {"records": [record], "validation": {"unreadable_count": 0},
                        "deduplication": {"resolved_conflict_count": 0, "decisions": []}}
            stack.enter_context(patch.object(daily, "inbox_manifest", return_value=manifest))
            stack.enter_context(patch.object(daily, "verify_model_available"))
            stack.enter_context(patch.object(daily, "load_domains", return_value=[]))
            stack.enter_context(patch.object(daily, "chunk_records", return_value=[]))
            model = stack.enter_context(patch.object(daily, "run_record", return_value=(
                {"status": "accepted", "reason": None, "stable_source_id": record["stable_source_id"]}, {})))
            def integrate(*args, **kwargs):
                target = root / "Documents/source.md"
                target.parent.mkdir()
                source.rename(target)
                report = root / daily.REPORT_REL / "daily-movement.json"
                report.parent.mkdir(parents=True, exist_ok=True)
                report.write_text(json.dumps([{"stable_source_id": record["stable_source_id"],
                                               "new_path": "Documents/source.md"}]), encoding="utf-8")
            integration = stack.enter_context(patch.object(daily.subprocess, "run", side_effect=integrate))
            def stop_embeddings(*args, **kwargs):
                daily.request_control(root / "Logs/vault-v2-control.json", "stop")
                kwargs["boundary"]()
            with patch.object(sys, "argv", ["daily", "--vault", str(root)]), \
                    patch.object(daily, "build_index", side_effect=stop_embeddings):
                self.assertEqual(daily.main(), 76)
            output = root / daily.DATA_REL / "daily-current"
            state = json.loads((output / "state.json").read_text())
            self.assertTrue(state["integration_complete"])
            self.assertFalse(source.exists())
            with patch.object(sys, "argv", ["daily", "--vault", str(root), "--resume", str(output)]), \
                    patch.object(daily, "build_index", return_value={"indexed": 0, "failed": 0}):
                self.assertEqual(daily.main(), 0)
            self.assertEqual(model.call_count, 1)
            self.assertEqual(integration.call_count, 1)
            self.assertTrue((output / "completion-report.json").is_file())

    def test_failure_circuit_breaker_and_resume_preserve_accepted_work(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            (root / "Inbox").mkdir()
            records = []
            for number in range(5):
                path = root / f"Inbox/{number}.md"
                path.write_text(f"Unique source number {number} with useful information.", encoding="utf-8")
                records.append(source_record(root, "Inbox", path))
            manifest = {"records": records, "validation": {"unreadable_count": 0},
                        "deduplication": {"resolved_conflict_count": 0, "decisions": []}}
            stack.enter_context(patch.object(daily, "inbox_manifest", return_value=manifest))
            stack.enter_context(patch.object(daily, "verify_model_available"))
            stack.enter_context(patch.object(daily, "load_domains", return_value=[]))
            integrate = stack.enter_context(patch.object(daily.subprocess, "run"))
            embed = stack.enter_context(patch.object(daily, "build_index"))
            before = {r["relative_path"]: (root / r["relative_path"]).read_bytes() for r in records}
            def outcome(_root, record, _domains):
                status = "accepted" if record == records[0] else "retryable_processing_failure"
                return {"status": status, "reason": "empty_model_response", "stable_source_id": record["stable_source_id"]}, {}
            with patch.object(sys, "argv", ["daily", "--vault", str(root), "--background"]), patch.object(daily, "run_record", side_effect=outcome) as model:
                self.assertEqual(daily.main(), 75)
                self.assertEqual(model.call_count, 4)
            output = root / daily.DATA_REL / "daily-current"
            state = json.loads((output / "state.json").read_text())
            self.assertEqual(state["run_status"], "paused")
            self.assertEqual(len(state["completed"]), 4)
            self.assertFalse((root / "Logs/vault-v2-ingest.lock").exists())
            with patch.object(sys, "argv", ["daily", "--vault", str(root), "--background", "--resume", str(output)]), patch.object(daily, "run_record", side_effect=outcome) as model:
                self.assertEqual(daily.main(), 75)
                self.assertEqual(model.call_count, 3)
                self.assertNotIn(records[0], [call.args[1] for call in model.call_args_list])
            integrate.assert_not_called()
            embed.assert_not_called()
            # A visible foreground run must continue past three failures.
            integrate.side_effect = RuntimeError("foreground reached integration")
            with patch.object(sys, "argv", ["daily", "--vault", str(root), "--resume", str(output)]), \
                    patch.object(daily, "run_record", side_effect=outcome) as model:
                with self.assertRaisesRegex(RuntimeError, "foreground reached integration"):
                    daily.main()
                self.assertEqual(model.call_count, 4)
            self.assertEqual(before, {r["relative_path"]: (root / r["relative_path"]).read_bytes() for r in records})

    def test_user_pause_checkpoints_before_model_or_integration(self):
        with tempfile.TemporaryDirectory() as temp, ExitStack() as stack:
            root = Path(temp)
            (root / "Inbox").mkdir()
            path = root / "Inbox/new.md"
            path.write_text("A new source for the pause test.", encoding="utf-8")
            record = source_record(root, "Inbox", path)
            manifest = {"records": [record], "validation": {"unreadable_count": 0},
                        "deduplication": {"resolved_conflict_count": 0, "decisions": []}}
            with patch.object(sys, "argv", ["daily", "--vault", str(root), "--pause"]):
                self.assertEqual(daily.main(), 0)
            daily.request_control(root / "Logs/vault-v2-control.json", "stop")
            stack.enter_context(patch.object(daily, "inbox_manifest", return_value=manifest))
            stack.enter_context(patch.object(daily, "verify_model_available"))
            stack.enter_context(patch.object(daily, "load_domains", return_value=[]))
            model = stack.enter_context(patch.object(daily, "run_record"))
            integrate = stack.enter_context(patch.object(daily.subprocess, "run"))
            with patch.object(sys, "argv", ["daily", "--vault", str(root)]):
                self.assertEqual(daily.main(), 76)
            model.assert_not_called()
            integrate.assert_not_called()
            with patch.object(sys, "argv", ["daily", "--vault", str(root), "--resume",
                                          str(root / daily.DATA_REL / "daily-current")]), \
                    patch.object(daily, "run_record", side_effect=KeyboardInterrupt):
                self.assertEqual(daily.main(), 75)
            state = json.loads((root / daily.DATA_REL / "daily-current/state.json").read_text())
            self.assertEqual(state["completed"], {})
            self.assertIn("keyboard interrupt", state["pause_reason"])
            self.assertFalse((root / "Logs/vault-v2-ingest.lock").exists())


if __name__ == "__main__":
    unittest.main()
