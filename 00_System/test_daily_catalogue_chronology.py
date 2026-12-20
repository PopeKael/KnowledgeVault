"""Offline tests for chronology at the Process Inbox integration boundary."""
from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from integrate_rebuild import build_library
from vault_chronology import date_bounds, matches_dates
from vault_rebuild import source_record


class DailyCatalogueChronologyTests(unittest.TestCase):
    def integrate(self, root: Path, text: str, existing: list | None = None) -> tuple:
        path = root / "Inbox/new.md"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        record = source_record(root, "Inbox", path)
        before = copy.deepcopy(record)
        source_bytes = path.read_bytes()
        sid = record["stable_source_id"]
        outcome = {"status": "accepted", "completed_at": "2026-10-01T00:00:00Z", "proposal": {
            "proposed_domains": ["General Reference"], "summary": "Accepted Inbox source summary.",
            "entities": [], "people": [], "concepts": [], "links": [], "confidence": 0.9}}
        rows = build_library(root, [record], {sid: outcome}, {sid: {"new_path": "Processed/new.md"}}, existing)
        row = next(r for r in rows if r["document_id"] == sid)
        self.assertEqual(record, before)
        self.assertEqual(path.read_bytes(), source_bytes)
        self.assertEqual(row["chronology"], record["chronology"])
        self.assertEqual(row["retrieval_metadata"]["chronology"], row["chronology"])
        self.assertEqual(row["retrieval_metadata"]["reingested_at"], outcome["completed_at"])
        return row, rows

    def test_published_date_retains_inclusive_date_eligibility(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            row, _ = self.integrate(Path(temp), "---\ntitle: Article\nsource: https://example.com/article\n"
                                    "published: 2024-03-12\ncreated: 2026-09-29\n---\nArticle body.\n")
            self.assertEqual(row["chronology"]["status"], "dated")
            self.assertEqual(row["chronology"]["source_date"],
                             {"value": "2024-03-12", "provenance": "front_matter:published"})
            self.assertTrue(matches_dates(row, date_bounds({"date_from": "2024-03-12", "date_to": "2024-03-12"})))
            self.assertFalse(matches_dates(row, date_bounds({"date_from": "2024-03-13"})))

    def test_missing_source_date_stays_explicitly_undated(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            row, _ = self.integrate(Path(temp), "# Undated source\nNo reliable source date is supplied.\n")
            self.assertEqual(row["chronology"]["status"], "undated")
            self.assertIsNone(row["chronology"]["source_date"])
            self.assertTrue(matches_dates(row, (None, None)))
            self.assertFalse(matches_dates(row, date_bounds({"date_from": "2000-01-01"})))

    def test_operational_dates_are_retained_as_provenance_not_source_dates(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            row, _ = self.integrate(Path(temp), "---\ntitle: Clipping\nsource: https://example.com/clipping\n"
                                    "published:\ncreated: 2026-09-29\nmodified: 2026-09-30\n"
                                    "ingested_at: 2026-10-01\n---\nClipped article body.\n")
            chronology = row["chronology"]
            self.assertEqual(chronology["status"], "undated")
            self.assertIsNone(chronology["source_date"])
            self.assertEqual(chronology["created_or_captured"],
                             {"value": "2026-09-29", "provenance": "front_matter:created"})
            self.assertEqual(chronology["modified"],
                             {"value": "2026-09-30", "provenance": "front_matter:modified"})
            self.assertEqual(chronology["ingested"],
                             {"value": "2026-10-01", "provenance": "front_matter:ingested_at"})
            self.assertFalse(matches_dates(row, date_bounds({"date_from": "2026-09-01"})))

    def test_reliable_native_creation_date_remains_a_source_date(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            row, _ = self.integrate(Path(temp), "# Native conversation\nCreated: 12/03/2024, 9:00 am\n\nSource body.\n")
            self.assertEqual(row["chronology"]["source_date"],
                             {"value": "2024-03-12", "provenance": "markdown_header:Created"})
            self.assertTrue(matches_dates(row, date_bounds({"date_to": "2024-03-12"})))

    def test_other_existing_catalogue_records_are_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            existing = [{"document_id": "other", "chronology": {"status": "undated", "source_date": None},
                         "summary": "Existing accepted source", "retrieval_metadata": {"pipeline": "full-vault-rebuild-v2"}}]
            before = copy.deepcopy(existing)
            _, rows = self.integrate(Path(temp), "# New source\nBody.\n", existing)
            self.assertEqual(existing, before)
            self.assertEqual(next(r for r in rows if r["document_id"] == "other"), before[0])


if __name__ == "__main__":
    unittest.main()
