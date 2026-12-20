"""Audit current v2 unresolved outcomes without changing sources or ingestion state."""
from __future__ import annotations

from knowledgevault_config import default_vault_root

import argparse
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from run_rebuild import atomic_json
from integrate_rebuild import atomic_write
from vault_operations import REPORT_REL, current_unresolved


def audit(root: Path) -> dict:
    rows = current_unresolved(root)
    return {"audit_version": 2, "created_at": datetime.now(timezone.utc).isoformat(),
            "mode": "read_only_v2_state_audit", "total_unresolved": len(rows),
            "retryable": sum(bool(row.get("retryable")) for row in rows),
            "manual_review": sum(bool(row.get("review_required")) for row in rows),
            "by_outcome": dict(sorted(Counter(row["outcome_status"] for row in rows).items())),
            "items": rows}


def main() -> int:
    parser = argparse.ArgumentParser(description="Audit current v2 unresolved, retryable and manual-review state.")
    parser.add_argument("--vault", type=Path, default=default_vault_root())
    parser.add_argument("--stamp", default=datetime.now(timezone.utc).strftime("%Y%m%d"))
    parser.add_argument("--dry-run", action="store_true", help="Print the report without writing any files.")
    args = parser.parse_args()
    root = args.vault.resolve()
    report = audit(root)
    if not args.dry_run:
        output = root / REPORT_REL / f"failure-audit-{args.stamp}"
        atomic_json(output.with_suffix(".json"), report)
        lines = ["# Knowledge Vault v2 failure audit", "", f"Generated: {report['created_at']}", "",
                 f"Unresolved: {report['total_unresolved']}; retryable: {report['retryable']}; manual review: {report['manual_review']}.", ""]
        lines += [f"- `{row['outcome_status']}` — `{row['path']}`: {row.get('reason') or 'No reason recorded'} "
                  f"(state: `{row['state_reference']}`)" for row in report["items"]]
        atomic_write(output.with_suffix(".md"), ("\n".join(lines) + "\n").encode("utf-8"))
        report["report_json"] = output.with_suffix(".json").relative_to(root).as_posix()
    print(json.dumps(report, ensure_ascii=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
