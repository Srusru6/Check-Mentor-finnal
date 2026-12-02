from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class StepRecord:
    name: str
    status: str
    message: str = ""
    started_at: str = ""
    finished_at: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class StateStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def _timestamp(self) -> str:
        return datetime.now(timezone.utc).isoformat()

    def run_dir(self, run_id: str) -> Path:
        path = self.root / run_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def save_manifest(self, run_id: str, payload: dict[str, Any]) -> Path:
        path = self.run_dir(run_id) / "manifest.json"
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        return path

    def save_step(self, run_id: str, step: StepRecord) -> Path:
        path = self.run_dir(run_id) / f"{step.name}.json"
        with open(path, "w", encoding="utf-8") as fp:
            json.dump(asdict(step), fp, ensure_ascii=False, indent=2)
        return path

    def append_event(self, run_id: str, event: dict[str, Any]) -> Path:
        path = self.run_dir(run_id) / "events.jsonl"
        payload = {
            "timestamp": self._timestamp(),
            **event,
        }
        with open(path, "a", encoding="utf-8") as fp:
            fp.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return path
