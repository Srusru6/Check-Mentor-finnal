from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from auto_doi_gain.module import AutoDoiGainModule
from core.state import StateStore
from doi2pdf.module import Doi2PdfModule
from md2doi.module import Md2DoiModule
from pdf2md.module import Pdf2MdModule


@dataclass
class ModuleContext:
    workspace_root: Path
    module_root: Path
    data_root: Path
    log_root: Path
    state_root: Path
    module_name: str
    teacher: str | None = None


class WorkflowManager:
    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root
        self.data_root = workspace_root / "data"
        self.log_root = workspace_root / "logs"
        self.state_root = workspace_root / "state"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.log_root.mkdir(parents=True, exist_ok=True)
        self.state_root.mkdir(parents=True, exist_ok=True)

    def _module_context(self, module_name: str, teacher: str | None) -> ModuleContext:
        module_root = self.workspace_root / module_name
        module_root.mkdir(parents=True, exist_ok=True)
        return ModuleContext(
            workspace_root=self.workspace_root,
            module_root=module_root,
            data_root=self.data_root,
            log_root=self.log_root / module_name,
            state_root=self.state_root / module_name,
            module_name=module_name,
            teacher=teacher,
        )

    def _write_session_log(self, module_name: str, payload: dict[str, Any]) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        log_dir = self.log_root / module_name
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"session_{stamp}.json"
        with open(log_file, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        return log_file

    def _run_id(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:8]

    def _module_payload(self, module_name: str, status: str, notes: list[str], run_id: str, input_path: Path | None, output_path: Path | None) -> dict[str, Any]:
        return {
            "module": module_name,
            "run_id": run_id,
            "status": status,
            "notes": notes,
            "input_path": str(input_path) if input_path else "",
            "output_path": str(output_path) if output_path else "",
            "state_dir": str(self.state_root / module_name / run_id),
            "log_dir": str(self.log_root / module_name),
        }

    def _run_single(
        self,
        module_name: str,
        module_impl: Any,
        teacher: str | None,
        input_path: Path | None,
        output_path: Path | None,
        raw_dois: str | None = None,
    ) -> dict[str, Any]:
        run_id = self._run_id()
        ctx = self._module_context(module_name, teacher)
        state_store = StateStore(ctx.state_root)
        state_store.append_event(run_id, {"module": module_name, "event": "start", "input_path": str(input_path) if input_path else "", "output_path": str(output_path) if output_path else ""})
        run_kwargs: dict[str, Any] = {"input_path": input_path, "output_path": output_path, "run_id": run_id}
        if raw_dois is not None:
            run_kwargs["raw_dois"] = raw_dois
        result = module_impl(ctx).run(**run_kwargs)
        result.setdefault("run_id", run_id)
        result.setdefault("state_dir", str(ctx.state_root / run_id))
        result.setdefault("log_dir", str(ctx.log_root))
        result.setdefault("event_log", str(ctx.state_root / run_id / "events.jsonl"))
        state_store.append_event(run_id, {"module": module_name, "event": "finish", "status": result.get("status", "unknown")})
        self._write_session_log(module_name, result)
        return result

    def _default_atmosphere_results(self) -> Path:
        return self.workspace_root / "auto_doi_gain" / "atmosphere" / "results.txt"

    def _resolve_auto_input(self, input_path: Path | None) -> Path | None:
        if input_path:
            return input_path
        default_path = self._default_atmosphere_results()
        return default_path if default_path.exists() else None

    def run(
        self,
        module: str,
        teacher: str | None = None,
        input_path: Path | None = None,
        output_path: Path | None = None,
        raw_dois: str | None = None,
    ) -> dict[str, Any]:
        if module == "all":
            auto_input = self._resolve_auto_input(input_path)
            auto_result = self._run_single("auto_doi_gain", AutoDoiGainModule, teacher, auto_input, output_path, raw_dois=raw_dois)
            doi_input = Path(auto_result["doi_manifest"])
            doi_result = self._run_single("doi2pdf", Doi2PdfModule, teacher, doi_input, output_path)
            md_input = Path(doi_result["pdf_manifest"])
            md_result = self._run_single("pdf2md", Pdf2MdModule, teacher, md_input, output_path)
            return {
                "module": "all",
                "status": "success",
                "steps": [auto_result, doi_result, md_result],
            }

        if module == "auto_doi_gain":
            auto_input = self._resolve_auto_input(input_path)
            return self._run_single(module, AutoDoiGainModule, teacher, auto_input, output_path, raw_dois=raw_dois)

        if module == "doi2pdf":
            return self._run_single(module, Doi2PdfModule, teacher, input_path, output_path)

        if module == "pdf2md":
            return self._run_single(module, Pdf2MdModule, teacher, input_path, output_path)

        if module == "md2doi":
            md2doi_result = self._run_single("md2doi", Md2DoiModule, teacher, input_path, output_path)
            doi_input = Path(md2doi_result["doi_manifest"])
            doi_result = self._run_single("doi2pdf", Doi2PdfModule, teacher, doi_input, output_path)
            pdf_input = Path(doi_result["pdf_manifest"])
            pdf2md_result = self._run_single("pdf2md", Pdf2MdModule, teacher, pdf_input, output_path)
            return {
                "module": "md2doi",
                "status": "success",
                "steps": [md2doi_result, doi_result, pdf2md_result],
            }

        if module == "pdf_report":
            if input_path is None:
                raise ValueError("pdf_report 需要 --input 指向 PDF 文件/目录/ZIP/清单")
            from core.auto_report import run_pdf_report

            result = run_pdf_report(
                input_path=input_path,
                teacher=teacher,
                workspace_root=self.workspace_root,
            )
            result.setdefault("run_id", self._run_id())
            self._write_session_log("pdf_report", result)
            return result

        if module == "report":
            from core.report import generate_portrait

            teacher_name = teacher or "default"
            result = generate_portrait(teacher_name, self.workspace_root, test_mode=False)
            return {
                "module": "report",
                "status": "success",
                "report": result["report"],
                "main_count": result["main_count"],
                "metadata_count": result["metadata_count"],
                "notes": [f"学术画像报告已生成: {result['report']}"],
            }

        raise ValueError(f"Unsupported module: {module}")
