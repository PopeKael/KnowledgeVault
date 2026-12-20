"""Cooperative foreground controls at durable ingest boundaries."""
from __future__ import annotations
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from run_rebuild import atomic_json, now


class IngestStopped(Exception):
    pass


def switch_vault_model_stage(stage: str) -> bool:
    """Ask the owning Ariadne page session to transfer its exclusive model lease."""
    if stage not in {"release", "embedding"}:
        raise ValueError("Unknown Knowledge Vault model stage")
    session_id = os.environ.get("ARIADNE_VAULT_SESSION_ID", "").strip()
    job_id = os.environ.get("ARIADNE_VAULT_JOB_ID", "").strip()
    if not session_id and not job_id:
        return False
    if not session_id or not job_id:
        raise RuntimeError("Ariadne Vault model handoff requires both the page session and ingest job IDs.")
    payload = json.dumps({"session_id": session_id, "job_id": job_id, "stage": stage}).encode("utf-8")
    request = urllib.request.Request(
        "http://127.0.0.1:8765/api/vault/model-stage",
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=420) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
            payload = json.loads(body)
            detail = payload.get("message") if isinstance(payload, dict) else body
        except (OSError, ValueError, json.JSONDecodeError):
            detail = ""
        raise RuntimeError(
            f"Ariadne could not switch the Vault GPU model to the {stage} stage "
            f"(HTTP {exc.code}): {detail or exc.reason}"
        ) from exc
    except (OSError, ValueError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Ariadne could not switch the Vault GPU model to the {stage} stage: {exc}") from exc
    if not isinstance(result, dict) or not result.get("ok"):
        detail = result.get("message") if isinstance(result, dict) else None
        raise RuntimeError(str(detail or f"Ariadne denied the {stage} model stage."))
    print(f"Rust Host confirmed {result.get('model')} for the {stage} stage.", flush=True)
    return True


class IngestControl:
    def __init__(self, path: Path, run_dir: Path):
        self.path = path
        self.status_path = Path(str(path) + ".status.json")
        self.run_dir = run_dir
        self.status = {"state": "running", "run_dir": str(run_dir), "controllable": True}

    def publish(self, state: str, message: str, **progress):
        self.status.update(state=state, message=message, updated_at=now(), **progress)
        atomic_json(self.status_path, self.status)

    def command(self):
        try:
            return json.loads(self.path.read_text(encoding="utf-8-sig")).get("command", "run")
        except FileNotFoundError:
            return "run"

    def boundary(self, **progress):
        command = self.command()
        if command == "pause":
            self.publish("paused", "Paused at a saved segment; Resume continues, Stop preserves the checkpoint.", **progress)
            print("Paused at saved segment. Use Resume or Stop in Knowledge Vault.", flush=True)
            while command == "pause":
                time.sleep(0.25)
                command = self.command()
        if command == "stop":
            self.publish("stopped", "Stopped safely; checkpoint retained for Resume.", **progress)
            raise IngestStopped
        self.publish("running", "Processing source segments…", **progress)

    def finish(self):
        self.publish("complete", "Ingestion and embedding publication complete.")


def request_control(path: Path, command: str):
    if command not in {"run", "pause", "stop"}:
        raise ValueError("Unknown ingest control")
    atomic_json(path, {"command": command, "requested_at": now()})
