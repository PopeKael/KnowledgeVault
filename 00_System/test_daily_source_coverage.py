"""Offline tests of complete-source Process Inbox enrichment."""
from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_rebuild_ingest as daily
import run_rebuild
from run_rebuild_pilot import ENRICHMENT_OUTPUT_TOKENS, enrichment_spans
from vault_rebuild import source_record


class DailySourceCoverageTests(unittest.TestCase):
    def source(self, root: Path, text: str) -> dict:
        path = root / "Inbox/new.md"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        return source_record(root, "Inbox", path)

    def test_stage_handoff_never_restores_extraction_model(self) -> None:
        import inspect
        source = inspect.getsource(daily._main)
        self.assertLess(source.index('switch_vault_model_stage("release")'), source.index('stage="integration"'))
        self.assertLess(source.index('stage="integration"'), source.index('switch_vault_model_stage("embedding")'))
        self.assertNotIn('switch_vault_model_stage("ingestion")', source)

    def response(self, request: dict, invalid: bool = False) -> tuple:
        excerpt = request["messages"][0]["content"].split("SOURCE EXCERPT:\n", 1)[1]
        markers = [marker for marker in ("AFTER_8000", "NEAR_END") if marker in excerpt]
        proposal = {"proposed_domains": ["General Reference"],
                    "summary": "A meaningful source summary describing this document's content and its evidence. " + " ".join(markers),
                    "entities": [str(i) for i in range(9)] if invalid else markers,
                    "people": [], "concepts": [], "links": [], "confidence": 0.9, "notes": "Source enrichment."}
        envelope = {"message": {"content": json.dumps(proposal)}, "done_reason": "stop"}
        return json.dumps(envelope), envelope, None

    def test_long_document_sends_all_v2_spans_including_tail_and_merges_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            text = "# New document\n" + "a" * 9000 + "AFTER_8000" + "b" * 18000 + "NEAR_END" + "c" * 2500
            record = self.source(root, text)
            before = (root / record["relative_path"]).read_bytes()
            with patch.object(run_rebuild, "invoke_ollama", side_effect=self.response) as model:
                outcome, capture = daily.run_record(root, record, ["General Reference"])
            spans = enrichment_spans(text, record, ["General Reference"])
            excerpts = [call.args[0]["messages"][0]["content"].split("SOURCE EXCERPT:\n", 1)[1]
                        for call in model.call_args_list]
            self.assertGreater(len(spans), 1)
            self.assertEqual(excerpts, [text[start:end] for start, end in spans])
            covered = set()
            for start, end in spans:
                covered.update(range(start, end))
            self.assertEqual(covered, set(range(len(text))))
            self.assertEqual(excerpts[-1][-200:], text[-200:])
            self.assertTrue(any("NEAR_END" in excerpt for excerpt in excerpts))
            self.assertEqual(outcome["status"], "accepted")
            self.assertEqual(outcome["proposal"]["entities"], ["AFTER_8000", "NEAR_END"])
            self.assertEqual(len(capture["attempts"]), len(spans))
            self.assertEqual(before, (root / record["relative_path"]).read_bytes())

    def test_short_document_uses_one_complete_request(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            text = "# Short document\nA genuinely new, short source with enough body for enrichment.\n"
            record = self.source(root, text)
            with patch.object(run_rebuild, "invoke_ollama", side_effect=self.response) as model:
                outcome, capture = daily.run_record(root, record, ["General Reference"])
            model.assert_called_once()
            request = model.call_args.args[0]
            self.assertEqual(request["think"], "low")
            self.assertEqual(request["options"]["num_ctx"], 8192)
            self.assertEqual(request["options"]["num_predict"], ENRICHMENT_OUTPUT_TOKENS)
            self.assertEqual(model.call_args.args[0]["messages"][0]["content"].split("SOURCE EXCERPT:\n", 1)[1], text)
            self.assertEqual(outcome["status"], "accepted")
            self.assertEqual(outcome["attempt_count"], 1)
            self.assertEqual(set(capture), {"stable_source_id", "relative_path", "attempts", "final_attempt", "error"})

    def test_overlong_span_candidates_are_bounded_without_rejecting_the_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            text = "# New document\n" + "a" * 16000 + "INVALID_SPAN" + "b" * 16000
            record = self.source(root, text)
            def model_response(request):
                return self.response(request, invalid="INVALID_SPAN" in request["messages"][0]["content"])
            with patch.object(run_rebuild, "invoke_ollama", side_effect=model_response):
                outcome, capture = daily.run_record(root, record, ["General Reference"])
            self.assertEqual(outcome["status"], "accepted")
            self.assertIsNone(outcome["reason"])
            self.assertEqual(outcome["proposal"]["entities"], [str(i) for i in range(8)])
            self.assertEqual(outcome["attempt_count"], len(capture["attempts"]))
            self.assertEqual(outcome["segment_count"], len(daily.enrichment_spans(text, record, ["General Reference"])))
            self.assertNotIn("segments", capture)

    def test_changed_segment_profile_preserves_old_checkpoint_and_reprocesses_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            text = "# Profile migration\n" + "A source paragraph with enough content.\n" * 420
            record = self.source(root, text)
            run_dir = root / "run"
            segment_path = run_dir / "segments" / hashlib.sha256(
                record["stable_source_id"].encode()
            ).hexdigest()
            segment_path.mkdir(parents=True)
            legacy_profile = daily.model_request(record, "", ["General Reference"], source_limit=0)
            legacy_profile["options"]["num_ctx"] = 8192
            legacy_header = {"content_hash": daily.content_hash(text),
                             "spans": [[0, 8000], [7500, len(text)]],
                             "request_profile": legacy_profile, "adapter_version": 3}
            (segment_path / "manifest.json").write_text(json.dumps(legacy_header), encoding="utf-8")
            (segment_path / "1.json").write_text(json.dumps([{"status": "accepted"}, {}]), encoding="utf-8")
            control = SimpleNamespace(run_dir=run_dir, boundary=lambda **_kwargs: None)
            proposal = {"proposed_domains": ["General Reference"], "summary": "A complete and useful summary of the source contents.",
                        "entities": [], "people": [], "concepts": [], "links": [], "confidence": 0.9, "notes": ""}
            result = ({"status": "accepted", "reason": None, "proposal": proposal,
                       "generic_candidates_held": {}, "attempt_count": 1,
                       "completed_at": "2026-10-22T00:00:00Z"},
                      {"attempts": [{"attempt": 1}], "error": None})
            spans = daily.enrichment_spans(text, record, ["General Reference"])
            with patch.object(daily, "ACTIVE_CONTROL", control), \
                 patch.object(daily, "run_v1_record", return_value=result) as model:
                outcome, _capture = daily.run_record(root, record, ["General Reference"])

            self.assertGreater(len(spans), 1)
            self.assertEqual(model.call_count, len(spans))
            self.assertEqual(outcome["status"], "accepted")
            self.assertEqual(json.loads((segment_path / "manifest.json").read_text(encoding="utf-8"))["adapter_version"], 4)
            archived = list(segment_path.parent.glob(segment_path.name + ".profile-*"))
            self.assertEqual(len(archived), 1)
            self.assertTrue((archived[0] / "1.json").is_file())

    def test_length_exhaustion_keeps_accurate_reason_without_identical_retry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.source(root, "A source with enough text for an enrichment attempt.")
            envelope = {"message": {"content": "", "thinking": "reasoning"}, "done_reason": "length"}
            with patch.object(run_rebuild, "invoke_ollama", return_value=(json.dumps(envelope), envelope, None)) as model:
                outcome, capture = daily.run_record(root, record, ["General Reference"])
            self.assertEqual(outcome["enrichment_reason"], "model_output_truncated")
            self.assertEqual(outcome["status"], "accepted")
            model.assert_called_once()

    def test_existing_v1_callers_keep_their_default_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            text = "# Other caller\n" + "a" * 10000
            record = self.source(root, text)
            with patch.object(run_rebuild, "invoke_ollama", side_effect=self.response) as model:
                outcome, _ = run_rebuild.run_record(root, record, ["General Reference"])
            model.assert_called_once()
            self.assertEqual(model.call_args.args[0]["messages"][0]["content"].split("SOURCE EXCERPT:\n", 1)[1], text[:8000])
            self.assertEqual(outcome["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
