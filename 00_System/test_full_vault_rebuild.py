from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from full_vault_rebuild import (active_and_lineage, build_derived, chronology, relationships,
                                revision_identity, reingest_record, source_windows)
from ariadne_embeddings import build_index, load_index
from vault_rebuild import source_record


class FullVaultRebuildTests(unittest.TestCase):
    def test_markdown_header_dates_keep_literal_values_and_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "Processed" / "codex.md"
            path.parent.mkdir()
            path.write_text("# Session\n- Created: 2026-09-28 08:43:56 Asia/Bangkok\n- Modified: 2026-09-29 10:00 UTC\n", encoding="utf-8")
            row = source_record(root, "Processed", path)
            self.assertEqual(row["chronology"]["created_or_captured"]["value"], "2026-09-28 08:43:56 Asia/Bangkok")
            self.assertEqual(row["chronology"]["created_or_captured"]["provenance"], "markdown_header:Created")
            self.assertEqual(row["chronology"]["modified"]["value"], "2026-09-29 10:00 UTC")

    def test_prior_catalogue_ingestion_time_is_retained_with_provenance(self):
        import json
        from full_vault_rebuild import preserve_catalogue_chronology
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "00_System").mkdir()
            (root / "00_System/library.json").write_text(json.dumps([{
                "processed_path": "Processed/a.md", "indexed_at": "2026-09-20T00:00:00Z"
            }]), encoding="utf-8")
            records = [{"relative_path": "Processed/a.md", "stable_source_id": "sha256:abc", "chronology": {}}]
            preserve_catalogue_chronology(root, records)
            self.assertEqual(records[0]["chronology"]["ingested"], {
                "value": "2026-09-20T00:00:00Z", "provenance": "prior_catalogue:indexed_at"})

    def test_source_windows_cover_entire_document_with_overlap(self):
        from full_vault_rebuild import source_windows
        text = ("0123456789" * 1000) + "THE LAST CHARACTER"
        windows = source_windows(text, limit=1000, overlap=100)
        coverage = [False] * len(text)
        cursor = 0
        for window in windows:
            index = text.find(window, cursor)
            self.assertGreaterEqual(index, 0)
            for offset in range(index, index + len(window)):
                coverage[offset] = True
            cursor = index + len(window) - 100
        self.assertTrue(all(coverage))
        self.assertIn("THE LAST CHARACTER", windows[-1])

    def test_reingest_sends_every_segment_through_model(self):
        import json
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "Processed" / "long.md"
            path.parent.mkdir()
            body = "# Topic\n" + ("A full source sentence with evidence.\n\n" * 400)
            path.write_text(body, encoding="utf-8")
            record = source_record(root, "Processed", path)
            proposal = {"proposed_domains": ["General Reference"], "summary": "This segment contains a meaningful source summary for testing the complete ingestion pipeline.",
                        "entities": ["A full source sentence"], "people": [], "concepts": [], "links": [], "confidence": 0.8, "notes": ""}
            envelope = {"message": {"content": json.dumps(proposal), "thinking": ""}}
            from run_rebuild_pilot import enrichment_spans
            expected = len(enrichment_spans(body, record, ["General Reference"]))
            with patch("run_rebuild_pilot.invoke_ollama", return_value=(json.dumps(envelope), envelope, None)) as invoke:
                result, capture = reingest_record(root, record, ["General Reference"])
            self.assertEqual(result["status"], "accepted")
            self.assertEqual(invoke.call_count, expected)
            self.assertEqual(len(capture["segments"]), expected)
            self.assertEqual(path.read_text(encoding="utf-8"), body)

    def test_chronology_keeps_date_provenance_and_does_not_invent(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "Processed" / "date.md"
            path.parent.mkdir()
            path.write_text("---\npublished_at: 2024-01-02\ncreated_at: 2024-01-03\n---\n# Note\n", encoding="utf-8")
            row = source_record(root, "Processed", path)
            self.assertEqual(row["chronology"]["published_or_occurred"],
                             {"value": "2024-01-02", "provenance": "front_matter:published_at"})
            self.assertNotIn("ingested", row["chronology"])
            self.assertEqual(row["chronology"]["modified"]["provenance"], "filesystem:mtime")

    def test_repeated_conversation_exports_have_one_active_snapshot(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            rows = []
            for filename, body in (("old.md", "old"), ("new.md", "new")):
                path = root / "Processed" / filename
                path.parent.mkdir(exist_ok=True)
                path.write_text(f"---\nconversation_id: conv-42\n---\n# Export\n{body}\n", encoding="utf-8")
                rows.append(source_record(root, "Processed", path))
            rows[0]["modified_at"] = "2026-01-01T00:00:00+00:00"
            rows[1]["modified_at"] = "2026-02-01T00:00:00+00:00"
            active, lineage = active_and_lineage(root, rows)
            self.assertEqual([row["relative_path"] for row in active], ["Processed/new.md"])
            self.assertEqual(lineage["superseded_count"], 1)

    def test_explicit_url_relationship_is_confirmed_with_evidence(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            a, b = root / "Processed/a.md", root / "Processed/b.md"
            a.parent.mkdir()
            a.write_text("See https://example.com/b for the source.", encoding="utf-8")
            b.write_text("---\nsource_url: https://example.com/b\n---\n# B\n", encoding="utf-8")
            rows = [source_record(root, "Processed", a), source_record(root, "Processed", b)]
            edges = relationships(root, rows)
            self.assertEqual(len(edges), 1)
            self.assertEqual(edges[0]["status"], "confirmed")
            self.assertEqual(edges[0]["confidence"], 1.0)
            self.assertIn("example.com/b", edges[0]["evidence"])

    def test_failed_record_classification_is_explicit(self):
        from full_vault_rebuild import classify_record
        row = {"relative_path": "Failed/bad.md", "workflow_state": "failed", "read_error": None,
               "parse_warnings": []}
        result = classify_record(row, Path("."))
        self.assertEqual(result["reason"], "retained_failed_material_requires_review")
        self.assertTrue(result["review_required"])
        self.assertFalse(result["retryable"])

    def test_custom_gpt_conversations_use_conversation_id_not_gpt_id(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "Processed/one.md"
            second = root / "Processed/two.md"
            first.parent.mkdir()
            first.write_text("# One", encoding="utf-8")
            second.write_text("# Two", encoding="utf-8")
            a = {"relative_path": "Processed/one.md",
                 "canonical_url": "https://chatgpt.com/g/g-p-custom/c/conv-one"}
            b = {"relative_path": "Processed/two.md",
                 "canonical_url": "https://chatgpt.com/g/g-p-custom/c/conv-two"}
            self.assertNotEqual(revision_identity(root, a), revision_identity(root, b))

    def test_codex_thread_header_is_a_revision_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            a = root / "Processed/a.md"
            b = root / "Processed/b.md"
            a.parent.mkdir()
            a.write_text("# Session\n- Thread ID: thread-123\n- Created: 2026-01-01\n", encoding="utf-8")
            b.write_text("# Session copy\n- Thread ID: thread-123\n- Created: 2026-01-02\n", encoding="utf-8")
            self.assertEqual(revision_identity(root, {"relative_path": "Processed/a.md"}),
                             revision_identity(root, {"relative_path": "Processed/b.md"}))

    def test_catalogue_cannot_be_rebuilt_without_model_outcomes(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "Processed/a.md"
            path.parent.mkdir()
            path.write_text("# Source\nFull source content.", encoding="utf-8")
            from vault_rebuild import build_manifest
            with self.assertRaisesRegex(ValueError, "re-ingestion outcomes"):
                build_derived(root, build_manifest(root))

    def test_model_wait_emits_visible_progress_heartbeat(self):
        import io
        import time
        from contextlib import redirect_stdout
        from unittest.mock import patch
        from full_vault_rebuild import invoke_with_heartbeat
        envelope = {"message": {"content": "ok"}}
        def slow_call(_request):
            time.sleep(0.03)
            return "raw", envelope, None
        output = io.StringIO()
        with patch("run_rebuild_pilot.invoke_ollama", side_effect=slow_call), redirect_stdout(output):
            result = invoke_with_heartbeat({}, "Processed/test.md segment 1/1", interval=0.005)
        self.assertEqual(result[1], envelope)
        self.assertIn("waiting on local extraction model", output.getvalue())

    def test_embedding_stage_checkpoints_and_resumes_without_external_service(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chunks = [{"path": "Processed/n.md", "heading": "h", "chunk_id": f"doc#chunk-{i}",
                       "content_hash": str(i), "content": f"body {i}"} for i in range(33)]
            embed = lambda _text, _model: [0.1, 0.2]
            first = build_index(root, chunks, rebuild=True, embed=embed, checkpoint_batches=True)
            self.assertEqual(first["indexed"], 33)
            self.assertEqual(len(load_index(root)["entries"]), 33)
            resumed = build_index(root, chunks, rebuild=False, embed=embed, checkpoint_batches=True)
            self.assertEqual(resumed["indexed"], 0)
            self.assertEqual(resumed["skipped"], 33)


if __name__ == "__main__":
    unittest.main()
