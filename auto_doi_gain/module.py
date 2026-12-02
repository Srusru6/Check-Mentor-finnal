from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.state import StateStore, StepRecord
from auto_doi_gain.atmosphere_source import parse_atmosphere_results, parse_manual_doi_text


@dataclass
class AutoDoiGainModule:
    context: Any
    state_store: StateStore = field(init=False)

    def __post_init__(self) -> None:
        self.state_store = StateStore(self.context.state_root)

    def run(self, input_path: Path | None = None, output_path: Path | None = None, run_id: str = "latest", raw_dois: str | None = None) -> dict[str, Any]:
        self.state_store.save_step(run_id, StepRecord(name="start", status="running", message="自动获取 DOI 的入口占位", extra={"input_path": str(input_path) if input_path else "", "output_path": str(output_path) if output_path else ""}))
        source_label = "stub"
        items: list[dict[str, Any]] = []

        if raw_dois:
            items = parse_manual_doi_text(raw_dois)
            source_label = "manual"
        elif input_path:
            items = parse_atmosphere_results(input_path)
            source_label = "atmosphere/results.txt"

        manifest = {
            "module": "auto_doi_gain",
            "run_id": run_id,
            "input_path": str(input_path) if input_path else "",
            "output_path": str(output_path) if output_path else "",
            "items": items,
            "doi_source": {
                "method": source_label,
                "input": str(input_path) if input_path else "<待定义>",
                "dedup_key": "doi",
            },
        }
        manifest_path = self.context.state_root / run_id / "auto_doi_gain_doi_manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        with open(manifest_path, "w", encoding="utf-8") as fp:
            json.dump(manifest, fp, ensure_ascii=False, indent=2)
        return {
            "module": "auto_doi_gain",
            "status": "success" if items else "stub",
            "doi_manifest": str(manifest_path),
            "progress_log": str(self.context.log_root / f"{run_id}.log"),
            "items_count": len(items),
            "notes": [
                "支持从 atmosphere/results.txt 读取 DOI 列表",
                "未提供输入时仍保留占位输出，等待后续接入其他 DOI 获取方法",
            ],
        }
