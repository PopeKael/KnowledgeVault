"""Regression contract captured from the current v2 catalogue's record schema."""
from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from integrate_rebuild import build_library
from vault_rebuild import source_record


# These key sets match every record in the current 1,806-record v2 catalogue.
V2_RECORD_FIELDS = frozenset({
    "chronology", "content_sha256", "document_id", "entities", "external_identity", "links",
    "map_entry", "page_title", "people", "primary_topic", "processed_path", "proposed_domains",
    "retrieval_metadata", "retrieval_status", "secondary_domains", "source_name", "source_type",
    "source_url", "stable_source_id", "subtopics", "summary", "workflow_status",
})
V2_PROVENANCE_FIELDS = frozenset({
    "chronology", "content_sha256", "pipeline", "reingested_at", "stable_source_id",
})


class DailyCatalogueSchemaTests(unittest.TestCase):
    def source(self, root: Path) -> dict:
        path = root / "Inbox/new.md"
        path.parent.mkdir(parents=True)
        path.write_text("---\ntitle: New article\nsource: https://example.com/article\npublished: 2024-03-12\n"
                        "created: 2026-09-29\n---\nNew source body.\n", encoding="utf-8")
        return source_record(root, "Inbox", path)

    def outcome(self, record: dict) -> dict:
        return {"stable_source_id": record["stable_source_id"], "status": "accepted",
                "completed_at": "2026-10-01T00:00:00Z", "proposal": {
                    "proposed_domains": ["General Reference", "Knowledge Management"],
                    "summary": "A new accepted source summary.", "entities": ["Example entity"],
                    "people": ["Example person"], "concepts": ["Example concept"],
                    "links": ["https://example.com/reference"], "confidence": 0.9}}

    def integrate(self, root: Path, record: dict, outcome: dict, existing: list | None = None) -> list:
        sid = record["stable_source_id"]
        return build_library(root, [record], {sid: outcome}, {sid: {"new_path": "Processed/new.md"}}, existing)

    def test_new_accepted_record_matches_v2_schema_and_source_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.source(root)
            outcome = self.outcome(record)
            before = copy.deepcopy(record)
            row = self.integrate(root, record, outcome)[0]
            self.assertEqual(set(row), V2_RECORD_FIELDS)
            self.assertEqual(set(row["retrieval_metadata"]), V2_PROVENANCE_FIELDS)
            self.assertEqual(row["document_id"], record["stable_source_id"])
            self.assertEqual(row["stable_source_id"], record["stable_source_id"])
            self.assertEqual(row["content_sha256"], record["canonical_content_sha256"])
            self.assertEqual(row["external_identity"], record["external_identity"])
            self.assertEqual(row["source_url"], record["canonical_url"])
            self.assertEqual(row["source_type"], record["source_type"])
            self.assertEqual(row["processed_path"], "Processed/new.md")
            self.assertEqual(row["source_name"], "new.md")
            self.assertEqual(row["page_title"], record["title"])
            self.assertEqual(row["chronology"], record["chronology"])
            metadata = row["retrieval_metadata"]
            for key in ("stable_source_id", "content_sha256", "chronology"):
                self.assertEqual(metadata[key], row[key])
            self.assertEqual(metadata["pipeline"], "process-inbox-v2")
            self.assertEqual(metadata["reingested_at"], outcome["completed_at"])
            self.assertEqual(row["chronology"]["source_date"]["value"], "2024-03-12")
            self.assertEqual(row["primary_topic"], "General Reference")
            self.assertEqual(row["secondary_domains"], ["Knowledge Management"])
            self.assertEqual(row["summary"], outcome["proposal"]["summary"])
            for key, proposal_key in (("entities", "entities"), ("people", "people"),
                                      ("subtopics", "concepts"), ("links", "links")):
                self.assertEqual(row[key], outcome["proposal"][proposal_key])
            self.assertEqual(record, before)

    def test_existing_v2_record_and_provenance_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.source(root)
            outcome = self.outcome(record)
            existing = self.integrate(root, record, outcome)
            existing[0]["document_id"] = existing[0]["stable_source_id"] = "existing-source"
            existing[0]["retrieval_metadata"].update(stable_source_id="existing-source",
                                                    pipeline="full-vault-rebuild-v2")
            before = copy.deepcopy(existing)
            rows = self.integrate(root, record, outcome, existing)
            self.assertEqual(existing, before)
            self.assertEqual(next(row for row in rows if row["document_id"] == "existing-source"), before[0])

    def test_missing_completion_timestamp_still_writes_v2_operational_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.source(root)
            outcome = self.outcome(record)
            del outcome["completed_at"]
            row = self.integrate(root, record, outcome)[0]
            metadata = row["retrieval_metadata"]
            self.assertEqual(set(metadata), V2_PROVENANCE_FIELDS)
            self.assertIsNotNone(datetime.fromisoformat(metadata["reingested_at"]).tzinfo)
            self.assertEqual(row["chronology"], record["chronology"])


if __name__ == "__main__":
    unittest.main()
