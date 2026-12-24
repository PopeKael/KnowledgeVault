"""Small cross-process lock shared by current Knowledge Vault writers."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


@contextmanager
def ingestion_lock(root: Path, *, allow_discard_pending: bool = False) -> Iterator[Path]:
    """Prevent concurrent daily/remediation runs without deleting a stale lock."""
    path = root / "Logs" / "vault-v2-ingest.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "created_at": datetime.now(timezone.utc).isoformat()}) + "\n"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except FileExistsError as exc:
        detail = path.read_text(encoding="utf-8", errors="replace").strip()
        raise RuntimeError(f"Another v2 ingestion run holds {path}: {detail}. Inspect it before removing any stale lock.") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if not allow_discard_pending:
            from vault_discard import pending_rows
            if pending_rows(root):
                raise RuntimeError("Discard cleanup is pending. Complete it before running Vault writers.")
        yield path
    finally:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
