"""Large-file, Unicode and durable user-control regressions; no live GPU."""
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import daily_rebuild_ingest as daily
from ingest_control import IngestControl, IngestStopped, request_control
from run_rebuild_pilot import ENRICHMENT_CONTEXT_TOKENS, ENRICHMENT_MODEL, enrichment_spans, invoke_ollama, model_request
from vault_rebuild import source_record
from ariadne_mcp import markdown_chunks


class IngestBoundaryTests(unittest.TestCase):
    def test_local_ingestion_request_is_fixed_at_8k_and_rejects_oversize_before_transport(self):
        record = {"stable_source_id": "sha256:test", "title": "Test", "source_type": "markdown"}
        body = model_request(record, "A bounded source.", ["General Reference"])
        self.assertEqual(ENRICHMENT_MODEL, "gpt-oss:20b")
        self.assertEqual(ENRICHMENT_CONTEXT_TOKENS, 8192)
        self.assertEqual(body["options"]["num_ctx"], 8192)
        body["options"]["num_ctx"] = 16384
        with patch("run_rebuild_pilot.urllib.request.urlopen") as urlopen:
            raw, envelope, error = invoke_ollama(body)
        self.assertIsNone(raw)
        self.assertIsNone(envelope)
        self.assertIn("limited to 8,192", error)
        urlopen.assert_not_called()

    def test_retry_after_integration_reads_the_saved_failed_source_path(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            run_dir = root / "00_System/Data/vault-v2/daily/run-1"
            failed = root / "Failed/retryable.md"
            failed.parent.mkdir(parents=True)
            failed.write_text("saved source text", encoding="utf-8")
            run_dir.mkdir(parents=True)
            record = {"stable_source_id": "sha256:retryable", "relative_path": "Inbox/retryable.md"}
            (run_dir / "state.json").write_text(json.dumps({
                "integrated_paths": {record["stable_source_id"]: "Failed/retryable.md"}
            }), encoding="utf-8")
            control = IngestControl(root / "Logs/control.json", run_dir)
            accepted = ({"status": "accepted", "completed_at": "now", "proposal": {"summary": "ok"}},
                        {"attempts": [{"attempt": 1}], "final_attempt": {"attempt": 1}, "error": None})
            with patch.object(daily, "ACTIVE_CONTROL", control), \
                 patch.object(daily, "enrichment_spans", return_value=[(0, 17)]), \
                 patch.object(daily, "model_request", return_value={"profile": "test"}), \
                 patch.object(daily, "run_v1_record", return_value=accepted) as run:
                outcome, _capture = daily.run_record(root, record, ["General Reference"])
            self.assertEqual(outcome["status"], "accepted")
            self.assertEqual(run.call_args.kwargs["source_text"], "saved source text")

    def test_final_paragraph_is_indexed_with_a_single_trailing_newline(self):
        for ending in ("", "\n", "\r\n", " \n", "\n\n"):
            text = "# Conversation\n\nFirst paragraph.\n\nLAST_PARAGRAPH_MUST_BE_RETRIEVABLE" + ending
            chunks = markdown_chunks(text)
            self.assertTrue(any("LAST_PARAGRAPH_MUST_BE_RETRIEVABLE" in chunk["content"] for chunk in chunks))

    def test_unicode_embedding_passages_fit_without_truncation_and_keep_tail(self):
        text = "# " + "ข้อมูล🙂" * 300 + "\n\n" + "ความรู้🙂" * 2000 + "TAIL_MARKER\n"
        chunks = markdown_chunks(text)
        self.assertTrue(any("TAIL_MARKER" in chunk["content"] for chunk in chunks))
        for chunk in chunks:
            heading = chunk["heading"].encode()[:200].decode(errors="ignore")
            self.assertLessEqual(len((heading + "\n\n" + chunk["content"]).encode()), 1800)

    def test_encyclopedia_size_is_selected_and_every_unicode_window_fits(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "Inbox").mkdir()
            text = "# Encyclopedia\n" + ("ข้อมูลความรู้🙂 a conversation paragraph.\n\n" * 50000) + "END_OF_ENCYCLOPEDIA"
            path = root / "Inbox/encyclopedia.md"
            path.write_text(text, encoding="utf-8")
            self.assertGreater(path.stat().st_size, 2 * 1024 * 1024)
            record = daily.inbox_manifest(root)["records"][0]
            spans = enrichment_spans(text, record, ["General Reference"])
            self.assertEqual(spans[0][0], 0)
            self.assertEqual(spans[-1][1], len(text))
            previous_end = 0
            for start, end in spans:
                self.assertLessEqual(start, previous_end)
                request = model_request(record, text[start:end], ["General Reference"], source_limit=end-start)
                self.assertLessEqual(
                    len(request["messages"][0]["content"].encode()) + request["options"]["num_predict"] + 512,
                    request["options"]["num_ctx"],
                )
                previous_end = end
            self.assertTrue(path.exists())
            self.assertFalse((root / "Deferred").exists())

    def test_pause_resume_and_stop_control_a_real_worker_boundary(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            control = IngestControl(root / "control.json", root)
            request_control(control.path, "pause")
            result = []
            thread = threading.Thread(target=lambda: (control.boundary(segment=3), result.append("resumed")))
            thread.start()
            deadline = time.monotonic() + 3
            while not control.status_path.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(json.loads(control.status_path.read_text())["state"], "paused")
            self.assertEqual(result, [])
            request_control(control.path, "run")
            thread.join(3)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, ["resumed"])
            request_control(control.path, "stop")
            with self.assertRaises(IngestStopped):
                control.boundary()
            self.assertEqual(json.loads(control.status_path.read_text())["state"], "stopped")

    def test_stop_resume_reuses_the_saved_accepted_segment(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "Inbox").mkdir()
            text = "A useful conversation paragraph with concrete evidence. " * 200
            path = root / "Inbox/source.md"
            path.write_text(text, encoding="utf-8")
            record = source_record(root, "Inbox", path)
            control = IngestControl(root / "control.json", root / "run")
            proposal = {"proposed_domains": ["General Reference"], "summary": "Useful evidence describing the complete source material and its relationships.",
                        "entities": [], "people": [], "concepts": [], "links": [], "confidence": .8, "notes": ""}
            def model(*args, **kwargs):
                request_control(control.path, "stop")
                return {"status": "accepted", "reason": None, "proposal": proposal, "completed_at": "test"}, {"attempts": [{"attempt": 1}], "error": None}
            with patch.object(daily, "ACTIVE_CONTROL", control), patch.object(daily, "run_v1_record", side_effect=model) as invoke:
                with self.assertRaises(IngestStopped):
                    daily.run_record(root, record, ["General Reference"])
                self.assertEqual(invoke.call_count, 1)
            request_control(control.path, "run")
            outcome = {"status": "accepted", "reason": None, "proposal": proposal, "completed_at": "test"}
            capture = {"attempts": [{"attempt": 1}], "error": None}
            with patch.object(daily, "ACTIVE_CONTROL", control), patch.object(daily, "run_v1_record", return_value=(outcome, capture)) as invoke:
                result, _ = daily.run_record(root, record, ["General Reference"])
                self.assertEqual(result["status"], "accepted")
                self.assertEqual(invoke.call_count, len(enrichment_spans(text, record, ["General Reference"])) - 1)
            self.assertEqual(path.read_text(), text)


if __name__ == "__main__":
    unittest.main()
