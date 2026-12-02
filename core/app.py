from __future__ import annotations

import argparse
import json
import threading
from pathlib import Path
from tkinter import BOTH, LEFT, RIGHT, END, Button, Frame, Label, Listbox, StringVar, Text, Tk, filedialog, messagebox

from core.workflow import WorkflowManager


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Check Mentor 可视化控制台")
    parser.add_argument(
        "--workspace-root",
        default=str(Path(__file__).resolve().parents[1]),
        help="项目根目录，默认当前仓库根目录",
    )
    return parser


class VisualController:
    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root
        self.manager = WorkflowManager(workspace_root)
        self.root = Tk()
        self.root.title("Check Mentor 控制台")
        self.root.geometry("1080x720")
        self.root.minsize(960, 640)

        self.teacher_var = StringVar(value="")
        self.input_var = StringVar(value="")
        self.output_var = StringVar(value="")
        self.status_var = StringVar(value="等待操作")

        self._build_layout()

    def _build_layout(self) -> None:
        top = Frame(self.root, padx=12, pady=12)
        top.pack(fill=BOTH)

        left = Frame(top)
        left.pack(side=LEFT, fill=BOTH, expand=True)

        right = Frame(top)
        right.pack(side=RIGHT, fill=BOTH, expand=True)

        Label(left, text="教师/任务分组").pack(anchor="w")
        self.teacher_entry = Text(left, height=1, width=40)
        self.teacher_entry.pack(fill=BOTH, pady=(0, 8))

        Label(left, text="输入路径").pack(anchor="w")
        self.input_entry = Text(left, height=2, width=40)
        self.input_entry.pack(fill=BOTH, pady=(0, 8))

        Label(left, text="输出路径").pack(anchor="w")
        self.output_entry = Text(left, height=2, width=40)
        self.output_entry.pack(fill=BOTH, pady=(0, 8))

        Label(left, text="手动 DOI（可选，每行一个）").pack(anchor="w")
        self.manual_entry = Text(left, height=6, width=40)
        self.manual_entry.pack(fill=BOTH, pady=(0, 8))

        Button(left, text="选择输入文件", command=self._choose_input).pack(fill=BOTH, pady=(0, 4))
        Button(left, text="选择输入目录", command=self._choose_input_dir).pack(fill=BOTH, pady=(0, 4))
        Button(left, text="选择输出", command=self._choose_output).pack(fill=BOTH, pady=(0, 12))

        Button(left, text="运行全部模块", command=lambda: self._run_async("all")).pack(fill=BOTH, pady=2)
        Button(left, text="运行 auto_doi_gain", command=lambda: self._run_async("auto_doi_gain")).pack(fill=BOTH, pady=2)
        Button(left, text="运行 doi2pdf", command=lambda: self._run_async("doi2pdf")).pack(fill=BOTH, pady=2)
        Button(left, text="运行 pdf2md", command=lambda: self._run_async("pdf2md")).pack(fill=BOTH, pady=2)
        Button(left, text="运行 md2doi（引文追踪）", command=lambda: self._run_async("md2doi")).pack(fill=BOTH, pady=2)
        Button(left, text="📄 从 PDF 全自动生成报告", command=lambda: self._run_async("pdf_report")).pack(fill=BOTH, pady=2)
        Button(left, text="生成画像报告", command=lambda: self._run_async("report")).pack(fill=BOTH, pady=2)

        Label(right, textvariable=self.status_var).pack(anchor="w")
        self.result_box = Text(right, wrap="word")
        self.result_box.pack(fill=BOTH, expand=True)

        Label(self.root, text="模块输出记录").pack(anchor="w", padx=12)
        self.history = Listbox(self.root, height=8)
        self.history.pack(fill=BOTH, expand=False, padx=12, pady=(0, 12))

    def _choose_input(self) -> None:
        value = filedialog.askopenfilename(title="选择输入文件")
        if value:
            self.input_entry.delete("1.0", END)
            self.input_entry.insert("1.0", value)

    def _choose_input_dir(self) -> None:
        value = filedialog.askdirectory(title="选择输入目录（PDF/论文文件夹）")
        if value:
            self.input_entry.delete("1.0", END)
            self.input_entry.insert("1.0", value)

    def _choose_output(self) -> None:
        value = filedialog.askdirectory(title="选择输出目录")
        if value:
            self.output_entry.delete("1.0", END)
            self.output_entry.insert("1.0", value)

    def _read_text(self, widget: Text) -> str:
        return widget.get("1.0", END).strip()

    def _append_history(self, payload: dict[str, object]) -> None:
        summary = f"{payload.get('module')} | {payload.get('status')} | {payload.get('run_id', '')}"
        self.history.insert(END, summary)
        self.history.see(END)

    def _show_result(self, payload: dict[str, object]) -> None:
        self.result_box.delete("1.0", END)
        self.result_box.insert("1.0", json.dumps(payload, ensure_ascii=False, indent=2))
        self._append_history(payload)

    def _run_async(self, module: str) -> None:
        teacher = self._read_text(self.teacher_entry) or None
        input_text = self._read_text(self.input_entry)
        output_text = self._read_text(self.output_entry)
        raw_dois = self._read_text(self.manual_entry) or None
        input_path = Path(input_text) if input_text else None
        output_path = Path(output_text) if output_text else None
        self.status_var.set(f"正在运行: {module}")

        def worker() -> None:
            try:
                result = self.manager.run(module=module, teacher=teacher, input_path=input_path, output_path=output_path, raw_dois=raw_dois)
                self.root.after(0, lambda: self._finish_run(result))
            except Exception as exc:
                self.root.after(0, lambda: self._fail_run(exc))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_run(self, result: dict[str, object]) -> None:
        self.status_var.set("运行完成")
        self._show_result(result)

    def _fail_run(self, exc: Exception) -> None:
        self.status_var.set("运行失败")
        messagebox.showerror("执行失败", str(exc))

    def run(self) -> None:
        self.root.mainloop()


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    VisualController(Path(args.workspace_root)).run()