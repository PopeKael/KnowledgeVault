#!/usr/bin/env python3
"""Initialize a new private vault without changing an existing directory."""
import argparse
import shutil
from pathlib import Path

from knowledgevault_config import DEFAULT_DOMAINS, DEFAULT_IDENTITY


def initialize_vault(destination: Path) -> Path:
    root = destination.expanduser().resolve()
    # Read templates before creating the destination.
    domains = DEFAULT_DOMAINS.read_bytes()
    identity = DEFAULT_IDENTITY.read_bytes()
    root.mkdir(parents=True, exist_ok=False)
    for folder in ("00_System", "Inbox", "Processed", "Failed", "Archive",
                   "Entities", "People", "Journal", "Projects", "Wiki", "Reports", "Review", "Logs"):
        (root / folder).mkdir()
    (root / "00_System/library.json").write_text("[]\n", encoding="utf-8")
    (root / "00_System/DomainVocabulary.json").write_bytes(domains)
    (root / "00_System/identity-kernel.md").write_bytes(identity)
    return root


def main():
    parser = argparse.ArgumentParser(description="Create an empty private Knowledge Vault.")
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    print("Private vault created:", initialize_vault(args.destination))


if __name__ == "__main__":
    main()
