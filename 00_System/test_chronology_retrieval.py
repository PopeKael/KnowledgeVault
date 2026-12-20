import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ariadne_mcp as mcp
from vault_rebuild import source_record
from vault_chronology import date_bounds, matches_dates, normalized_chronology
from full_vault_rebuild import chronology, chronological_order


class ChronologyRetrievalTests(unittest.TestCase):
    def test_planned_and_summary_retrieval_preserve_date_bounds(self):
        plan = json.dumps({"searches": ["Topic"], "date_from": "2024-01-01", "date_to": "2024-12-31"})
        with patch.object(mcp, "ollama_chat", return_value=plan), patch.object(mcp, "search_chunks", return_value={"results": [], "match_count": 0}) as search:
            mcp.planned_knowledge_query("Topic during 2024")
            for call in search.call_args_list:
                self.assertEqual(call.args[0]["date_from"], "2024-01-01")
                self.assertEqual(call.args[0]["date_to"], "2024-12-31")
            mcp.summarize_knowledge({"query": "Topic", "date_from": "2024-01-01"})
            self.assertEqual(search.call_args.args[0]["date_from"], "2024-01-01")
        for tool in mcp.TOOLS:
            if tool["name"] in {"search_knowledge_chunks", "search_knowledge_vault", "summarize_knowledge"}:
                self.assertIn("date_from", tool["inputSchema"]["properties"])
                self.assertIn("date_to", tool["inputSchema"]["properties"])

    def test_capture_ingestion_and_mtime_are_not_source_dates(self):
        for provenance in ("front_matter:captured_at", "front_matter:created", "filesystem:mtime", "prior_catalogue:indexed_at"):
            row = {"source_type": "web", "chronology": {"created_or_captured": {"value": "2024-01-02", "provenance": provenance}}}
            self.assertEqual(normalized_chronology(row)["status"], "undated")
            self.assertIsNone(normalized_chronology(row)["source_date"])
            self.assertTrue(matches_dates(row, (None, None)))
            self.assertFalse(matches_dates(row, date_bounds({"date_from": "2020-01-01"})))

    def test_empty_published_header_does_not_consume_next_line(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "note.md"
            path.write_text('---\nsource_url: https://example.test/article\npublished:\ncreated: 2024-01-02\n---\n# Note\nPublished:\nCaptured: 2024-01-03\n', encoding="utf-8")
            row = source_record(root, "Processed", path)
            self.assertNotIn("published_or_occurred", row["chronology"])
            self.assertEqual(row["chronology"]["status"], "undated")
            self.assertEqual(chronology([row])["unresolved_count"], 1)

    def test_reliable_dates_and_inclusive_bounds(self):
        row = {"chronology": {"published_or_occurred": {"value": "2024-01-02T08:00:00Z", "provenance": "front_matter:published_at"}}}
        self.assertTrue(matches_dates(row, date_bounds({"date_from": "2024-01-02", "date_to": "2024-01-02"})))
        self.assertFalse(matches_dates(row, date_bounds({"date_to": "2024-01-01"})))
        self.assertFalse(matches_dates(row, date_bounds({"date_from": "2024-01-03"})))
        row["chronology"]["published_or_occurred"]["value"] = "2024-02-30"
        self.assertEqual(normalized_chronology(row)["status"], "undated")
        for arguments in ({"date_from": "2024-02-30"}, {"date_from": "2025-01-01", "date_to": "2024-01-01"}):
            with self.assertRaises(ValueError):
                date_bounds(arguments)

    def test_creation_export_and_undated_order(self):
        dated = {"relative_path": "z.md", "chronology": {"created_or_captured": {"value": "22/06/2026, 9:43:33 pm", "provenance": "markdown_header:Created"}}}
        undated = {"relative_path": "a.md", "chronology": {"modified": {"value": "2020-01-01", "provenance": "filesystem:mtime"}}}
        self.assertEqual(normalized_chronology(dated)["source_date"]["value"], "2026-06-22")
        self.assertEqual(chronological_order([undated, dated]), [dated, undated])

    def test_undated_records_remain_lexical_and_semantic_candidates(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "Processed").mkdir()
            rows = []
            for name in ("undated", "dated"):
                path = root / "Processed" / (name + ".md")
                path.write_text("# Topic\n\nDistinctive evidence.\n", encoding="utf-8")
                row = {"document_id": name, "processed_path": "Processed/" + name + ".md", "page_title": "Topic", "chronology": {}}
                if name == "dated":
                    row["chronology"] = {"published_or_occurred": {"value": "2024-01-02", "provenance": "front_matter:published"}}
                row["chronology"] = normalized_chronology(row)
                rows.append(row)
            with patch.object(mcp, "ROOT", root), patch.object(mcp, "CORPUS_ROOTS", ((root / "Processed").resolve(),)), patch.object(mcp, "load_library", return_value=rows):
                index = {"model": "test", "entries": {c["chunk_id"]: {**c, "embedding": [1.0, 0.0]} for c in mcp.chunk_records()}}
                with patch.object(mcp, "embedding_index", return_value=index), patch.object(mcp, "ollama_embed", return_value=[1.0, 0.0]):
                    self.assertEqual({r["document_id"] for r in mcp.search({"query": "Topic"})["results"]}, {"dated", "undated"})
                    # A query with no lexical overlap proves semantic-only eligibility.
                    self.assertEqual({r["document_id"] for r in mcp.search_chunks({"query": "synonym"})["results"]}, {"dated", "undated"})
                    for bounds in ({"date_from": "2024-01-01"}, {"date_to": "2024-12-31"}, {"date_from": "2024-01-02", "date_to": "2024-01-02"}):
                        for search in (mcp.search, mcp.search_chunks):
                            result = search({"query": "Topic", **bounds})
                            self.assertEqual({r["document_id"] for r in result["results"]}, {"dated"})
                    self.assertEqual(mcp.search_chunks({"query": "synonym", "date_from": "2025-01-01"})["results"], [])


if __name__ == "__main__":
    unittest.main()
