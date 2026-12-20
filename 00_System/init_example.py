#!/usr/bin/env python3
"""Create a disposable synthetic vault in a new directory."""
import argparse
import json
from pathlib import Path
from init_vault import initialize_vault


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("destination", type=Path)
    parser.add_argument("--empty", action="store_true", help="Initialize without synthetic notes")
    args = parser.parse_args()
    root = initialize_vault(args.destination)
    if args.empty:
        print("Empty vault created:", root)
        return
    (root / "Processed" / "Garden notes.md").write_text(
        "# Garden notes\n\n## Watering\n\nWater the basil every morning.\n", encoding="utf-8")
    records = [{"document_id": "example:garden", "page_title": "Garden notes",
                "processed_path": "Processed/Garden notes.md", "primary_topic": "Gardening",
                "summary": "Basil watering notes", "tags": ["garden"],
                "workflow_status": "accepted", "retrieval_status": "active"}]
    (root / "00_System" / "library.json").write_text(json.dumps(records, indent=2), encoding="utf-8")
    print("Synthetic vault created:", root)


if __name__ == "__main__":
    main()
