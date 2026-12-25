"""Use the existing Rust Host workload and model admission for review indexing."""
import os
from contextlib import contextmanager


@contextmanager
def admitted_review_index():
    control = os.environ.get("ARIADNE_CONTROL_PLANE")
    if not control:
        raise RuntimeError("Review publication requires the Ariadne control plane and Rust Host.")
    import sys
    if control not in sys.path:
        sys.path.insert(0, control)
    from ollama_runtime import gpu_lease
    from ariadne_embeddings import DEFAULT_MODEL, DEFAULT_OLLAMA_URL
    previous = os.environ.get("ARIADNE_VAULT_HOST_STAGED_EMBED")
    with gpu_lease("vault", DEFAULT_OLLAMA_URL, model=DEFAULT_MODEL, min_free_bytes=1024**3):
        os.environ["ARIADNE_VAULT_HOST_STAGED_EMBED"] = "1"
        try:
            yield
        finally:
            if previous is None:
                os.environ.pop("ARIADNE_VAULT_HOST_STAGED_EMBED", None)
            else:
                os.environ["ARIADNE_VAULT_HOST_STAGED_EMBED"] = previous
