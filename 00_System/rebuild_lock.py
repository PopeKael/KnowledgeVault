"""Small cross-process lock shared by current Knowledge Vault writers."""
from __future__ import annotations

import json
import os
import errno
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


def _owner_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return True
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _reap_review_lock(path):
    """Reclaim only a dead, explicitly tagged review owner, under a process lock."""
    try:
        original = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if original.get("operation") not in {"discard", "review"} or _owner_alive(original.get("pid")):
        return False
    # The OS releases this guard if its owner exits. Other reclaimers recheck
    # the lock while holding it, so they cannot remove a new writer's lock.
    with path.with_suffix(".recovery-guard").open("a+b") as guard:
        if os.name == "nt":
            import msvcrt
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(guard.fileno(), fcntl.LOCK_EX)
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
            if current != original or _owner_alive(current.get("pid")):
                return False
            path.unlink()
            return True
        except (OSError, ValueError):
            return False
        finally:
            if os.name == "nt":
                guard.seek(0)
                msvcrt.locking(guard.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(guard.fileno(), fcntl.LOCK_UN)


@contextmanager
def ingestion_lock(root: Path, *, allow_discard_pending: bool = False, operation=None) -> Iterator[Path]:
    """Prevent concurrent daily/remediation runs without deleting a stale lock."""
    path = root / "Logs" / "vault-v2-ingest.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"pid": os.getpid(), "created_at": datetime.now(timezone.utc).isoformat(),
                          "operation": operation}) + "\n"
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    except FileExistsError as exc:
        if not _reap_review_lock(path):
            detail = path.read_text(encoding="utf-8", errors="replace").strip() if path.exists() else ""
            raise RuntimeError(f"Another v2 ingestion run or review holds {path}: {detail}.") from exc
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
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
