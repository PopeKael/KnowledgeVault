"""Resolve framework resources separately from private vault state."""
import json
import os
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parent
FRAMEWORK_ROOT = SYSTEM_ROOT.parent
DEFAULT_DOMAINS = SYSTEM_ROOT / "default_domains.json"
DEFAULT_IDENTITY = FRAMEWORK_ROOT / "Ariadne Identity Kernel v1.0.0.md"


def default_vault_root() -> Path:
    """Retain the co-located layout when no external vault is configured."""
    return Path(os.environ.get("ARIADNE_VAULT_ROOT", str(FRAMEWORK_ROOT))).expanduser().resolve()


def identity_kernel_path(root: Path) -> Path:
    configured = os.environ.get("ARIADNE_IDENTITY_KERNEL")
    if configured:
        path = Path(configured).expanduser()
        path = (root / path).resolve() if not path.is_absolute() else path.resolve()
        if not path.is_file():
            raise FileNotFoundError("Configured ARIADNE_IDENTITY_KERNEL does not exist.")
        return path
    for path in (root / "00_System/identity-kernel.md",
                 root / "Ariadne Identity Kernel v1.0.0.md"):
        if path.is_file():
            return path
    return DEFAULT_IDENTITY


def domain_vocabulary_path(root: Path) -> Path:
    local = root / "00_System/DomainVocabulary.json"
    return local if local.is_file() else DEFAULT_DOMAINS


def retrieval_cases_path(root: Path) -> Path:
    """Prefer the vault owner's private evaluation cases when available."""
    local = root / "00_System/evaluation/retrieval_cases.json"
    return local if local.is_file() else SYSTEM_ROOT / "evaluation/retrieval_cases.json"


def pilot_selection_names(root: Path) -> set[str]:
    """Read optional private filenames used to select a historical pilot sample."""
    path = root / "00_System/pilot-selection.json"
    if not path.is_file():
        return set()
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    names = payload.get("post_snapshot_names", []) if isinstance(payload, dict) else None
    if not isinstance(names, list) or not all(isinstance(n, str) and n and "/" not in n and chr(92) not in n for n in names):
        raise ValueError("pilot-selection.json requires a list of filenames.")
    return set(names)
