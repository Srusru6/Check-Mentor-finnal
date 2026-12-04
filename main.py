import argparse
import sys
import datetime
import json
import os
from pathlib import Path

# --- Logging Setup ---
def setup_error_logging():
    """Sets up a log file for the current execution session."""
    log_dir = "execution_logs"
    os.makedirs(log_dir, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    log_file = os.path.join(log_dir, f"error_log_{timestamp}.txt")
    
    with open(log_file, "w", encoding="utf-8") as f:
        f.write(f"Run Time: {datetime.datetime.now()}\n")
        f.write(f"Command: {' '.join(sys.argv)}\n")
        f.write("-" * 50 + "\n")
    
    return log_file

class StreamInterceptor:
    """
    Intercepts writes to a stream (stdout/stderr).
    Writes to the original stream.
    Also writes to a log file if the message contains error keywords.
    """
    def __init__(self, original_stream, log_file):
        self.original_stream = original_stream
        self.log_file = log_file
        # Keywords to trigger logging (case-insensitive)
        self.error_keywords = [
            "error", "exception", "traceback", "fail", "fatal", 
            "❌", "⚠️", "🔴", "quota", "401", "403", "500", "analysis_stats"
        ]

    def write(self, message):
        # 1. Write to original stream (so user sees it)
        self.original_stream.write(message)
        
        # 2. Check if we should log this message
        if not self.log_file:
            return
            
        # Simple filter: ignore pure whitespace
        if not message.strip():
            return

        # Check keywords
        msg_lower = message.lower()
        if any(k in msg_lower for k in self.error_keywords):
            try:
                # Append to log file
                with open(self.log_file, "a", encoding="utf-8") as f:
                    # Add a timestamp for context
                    timestamp = datetime.datetime.now().strftime("%H:%M:%S")
                    # We strip the message to avoid double newlines, then add one back
                    f.write(f"[{timestamp}] {message.strip()}\n")
            except Exception:
                pass # Safety first

    def flush(self):
        self.original_stream.flush()
        
    def __getattr__(self, name):
        """Delegate attribute access to the original stream (e.g. isatty, encoding)."""
        return getattr(self.original_stream, name)

# Global log file path
CURRENT_LOG_FILE = None

def log_error(log_file, message):
    """Logs an error message to the file."""
    if log_file:
        try:
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {message}\n")
        except Exception:
            pass # Fail silently if logging fails

def cmd_analyze(ns: argparse.Namespace) -> int:
    # 延迟导入，避免未安装依赖时 -h 失败
    from core.workflow_orchestrator import WorkflowOrchestrator
    from core.department_analysis import DepartmentAnalyzer
    
    target = ns.target
    data_root = ns.data_root
    list_file = ns.list_file

    if list_file:
        # --- 批量/系所模式 ---
        print(f"\n🚀 Starting Department Analysis for: {target}")
        print(f"📋 Reading professor list from: {list_file}")
        
        analyzer = DepartmentAnalyzer()
        try:
            professors = analyzer.load_professors(list_file)
        except Exception as e:
            print(f"❌ Error loading list file: {e}")
            return 1
            
        print(f"👥 Found {len(professors)} professors.")
        
        # 1. 批量运行个人分析
        for i, prof_name in enumerate(professors, 1):
            print(f"\n[{i}/{len(professors)}] Analyzing professor: {prof_name} ...")
            try:
                # 批量模式下默认使用 data/<name> 结构，暂不通过 data_root 覆盖
                orchestrator = WorkflowOrchestrator(
                    professor_name=prof_name,
                    test_mode=ns.test_mode,
                    data_root=None 
                )
                orchestrator.run()
            except Exception as e:
                print(f"❌ Error analyzing {prof_name}: {e}")
                # 继续处理下一个
        
        # 2. 运行系所画像生成
        print(f"\n[Department Analysis] Generating portrait for {target}...")
        output_filename = f"{target}_portrait.md"
        analyzer.run(list_file, output_file=output_filename, test_mode=ns.test_mode, department_name=target)
        print(f"✨ All done! Department portrait: output/{output_filename}")
        
    else:
        # --- 单人模式 ---
        # 若未指定 data_root，优先使用 Downloads_md/<target>，否则回退到 data/<target>
        if not data_root:
            repo = Path(__file__).resolve().parent
            dl_md = repo / 'Downloads_md' / target
            data_root = str(dl_md) if dl_md.exists() else None

        orchestrator = WorkflowOrchestrator(
            professor_name=target,
            test_mode=ns.test_mode,
            data_root=data_root,
        )
        orchestrator.run()
    return 0


def cmd_pdf(ns: argparse.Namespace) -> int:
    """一键：给定 PDF（文件/目录/ZIP/清单），全自动生成学术画像报告。"""
    from core.auto_report import run_pdf_report, run_pdf_reports_batch

    try:
        if ns.all:
            if ns.teacher:
                raise ValueError("--all 会为每份提交自动推导教师姓名，不能同时指定 --teacher")
            summary = run_pdf_reports_batch(
                input_path=ns.input,
                workspace_root=ns.workspace_root,
                test_mode=ns.test_mode,
                use_mineru=ns.use_mineru,
                force=ns.force,
                output_language=ns.language,
                include_web_research=ns.include_web_research,
            )
            reports = [
                {
                    "status": report.get("status"),
                    "teacher": report.get("teacher"),
                    "report": report.get("report"),
                    "dashboard": report.get("dashboard"),
                    "error": report.get("error"),
                }
                for report in summary.get("reports", [])
            ]
            printable = {
                "status": summary.get("status"),
                "total": summary.get("total"),
                "succeeded": summary.get("succeeded"),
                "failed": summary.get("failed"),
                "reports": reports,
                "run_log": summary.get("run_log"),
            }
        else:
            summary = run_pdf_report(
                input_path=ns.input,
                teacher=ns.teacher,
                workspace_root=ns.workspace_root,
                test_mode=ns.test_mode,
                use_mineru=ns.use_mineru,
                force=ns.force,
                output_language=ns.language,
                include_web_research=ns.include_web_research,
            )
            # 只输出关键字段，避免把完整论文列表刷屏
            printable = {
                "status": summary.get("status"),
                "teacher": summary.get("teacher"),
                "report": summary.get("report"),
                "dashboard": summary.get("dashboard"),
                "counts": summary.get("counts"),
                "run_log": summary.get("run_log"),
            }
    except Exception as exc:
        print(f"❌ PDF 报告生成失败: {exc}")
        import traceback
        traceback.print_exc()
        return 1

    print(json.dumps(printable, ensure_ascii=False, indent=2))
    return 0 if printable.get("status") in ("success", "partial") else 1


def cmd_run(ns: argparse.Namespace) -> int:
    """运行数据流水线模块（与 GUI 使用同一个 WorkflowManager）。"""
    from core.workflow import WorkflowManager

    repo = Path(__file__).resolve().parent
    manager = WorkflowManager(Path(ns.workspace_root) if ns.workspace_root else repo)
    result = manager.run(
        module=ns.module,
        teacher=ns.teacher,
        input_path=Path(ns.input).resolve() if ns.input else None,
        output_path=Path(ns.output).resolve() if ns.output else None,
        raw_dois=ns.raw_dois,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") == "success" else 1


def cmd_gui(ns: argparse.Namespace) -> int:
    """启动 Tkinter 可视化控制台。"""
    from core.app import VisualController

    repo = Path(__file__).resolve().parent
    VisualController(Path(ns.workspace_root) if ns.workspace_root else repo).run()
    return 0


def cmd_dashboard(ns: argparse.Namespace) -> int:
    """从已有分析结果生成静态可视化 Dashboard。"""
    from core.dashboard import build_dashboard

    repo = Path(__file__).resolve().parent
    try:
        path = build_dashboard(
            teacher=ns.teacher,
            workspace_root=Path(ns.workspace_root) if ns.workspace_root else repo,
            output_path=ns.output,
            open_browser=ns.open_browser,
        )
    except Exception as exc:
        print(f"❌ Dashboard 生成失败: {exc}")
        return 1

    print(json.dumps({"status": "success", "dashboard": str(path)},
                     ensure_ascii=False, indent=2))
    return 0


def cmd_homepage(ns: argparse.Namespace) -> int:
    """生成非官方教师个人主页（独立于官方报告）。"""
    from core.homepage import build_homepage, list_homepage_teachers

    repo = Path(__file__).resolve().parent
    root = Path(ns.workspace_root) if ns.workspace_root else repo
    if ns.all and ns.teacher:
        print("❌ --all 与 --teacher 不能同时使用")
        return 1
    if not ns.all and not ns.teacher:
        print("❌ 请指定 --teacher 或 --all")
        return 1
    if ns.all and ns.output:
        print("❌ --output 只能与 --teacher 一起使用")
        return 1

    teachers = list_homepage_teachers(root) if ns.all else [ns.teacher]
    if not teachers:
        print("❌ 没有找到可生成主页的教师数据")
        return 1

    results = []
    failures = 0
    for index, teacher in enumerate(teachers, 1):
        print(f"\n[{index}/{len(teachers)}] 生成非官方主页: {teacher}")
        try:
            path = build_homepage(
                teacher=teacher,
                workspace_root=root,
                output_path=ns.output if not ns.all else None,
                refresh=ns.refresh,
                include_web=ns.include_web,
                language=ns.language,
                use_llm=not ns.no_ai,
                open_browser=bool(ns.open_browser and not ns.all),
            )
            results.append({"teacher": teacher, "status": "success", "homepage": str(path)})
            print(f"[OK] 主页已生成: {path}")
        except Exception as exc:
            failures += 1
            results.append({"teacher": teacher, "status": "failed", "error": str(exc)})
            print(f"❌ 主页生成失败: {teacher}: {exc}")

    print(json.dumps(
        {
            "status": "success" if not failures else ("partial" if results else "failed"),
            "total": len(results),
            "failed": failures,
            "results": results,
        },
        ensure_ascii=False,
        indent=2,
    ))
    return 0 if not failures else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description='Check-Mentor 统一入口')
    sub = p.add_subparsers(dest='cmd', required=True)

    # analyze
    pa = sub.add_parser('analyze', help='运行分析工作流，生成最终报告')
    pa.add_argument('--target', required=True, help='要分析的目标教授姓名（或系所名称，若指定了 --list-file）')
    pa.add_argument('--list-file', default=None, help='教授名单文件路径（如 data/finish_mentor.txt）。若指定此项，将批量分析名单中的教授并生成系所画像。')
    pa.add_argument('--test-mode', action='store_true', help='测试模式，仅处理少量数据')
    pa.add_argument('--data-root', default=None, help='数据根目录（包含 main/ref1/ref2 的目录）；默认优先使用 Downloads_md/<target>')
    pa.set_defaults(func=cmd_analyze)

    # run
    pr = sub.add_parser('run', help='运行数据流水线模块（auto_doi_gain / doi2pdf / pdf2md / md2doi / all / report）')
    pr.add_argument('--module', required=True,
                    choices=['all', 'auto_doi_gain', 'doi2pdf', 'pdf2md', 'md2doi', 'report', 'pdf_report'],
                    help='要运行的模块')
    pr.add_argument('--teacher', default=None, help='教师/任务分组名称')
    pr.add_argument('--input', default=None, help='输入文件或目录路径')
    pr.add_argument('--output', default=None, help='输出目录路径')
    pr.add_argument('--raw-dois', default=None, help='手动 DOI 文本（每行一个或逗号分隔）')
    pr.add_argument('--workspace-root', default=None, help='项目根目录（默认当前仓库根目录）')
    pr.set_defaults(func=cmd_run)

    # pdf：从 PDF 一键生成报告
    pp = sub.add_parser('pdf', help='从 PDF / 提交包 / 清单全自动生成学术画像报告')
    pp.add_argument('--input', required=True,
                    help='PDF 文件、包含 PDF 的目录、ZIP 包、清单 JSON 或 raw_data 教师提交包')
    pp.add_argument('--teacher', default=None, help='报告对象名称；默认从输入路径推导')
    pp.add_argument('--all', action='store_true',
                    help='批量模式：处理输入中的每一份教师提交（用于 raw_data/ 多教师场景）')
    pp.add_argument('--test-mode', action='store_true', help='测试模式，仅处理少量论文')
    pp.add_argument('--use-mineru', default='auto', choices=['auto', 'always', 'never'],
                    help='MinerU 回退策略：auto=仅扫描件/低文本量时使用（需 MINERU_TOKEN），always=全部使用，never=不使用')
    pp.add_argument('--force', action='store_true', help='忽略转换缓存，强制重新解析 PDF，并覆盖已有同名 Markdown')
    pp.add_argument('--language', default='Chinese', help='报告正文目标语言（默认 Chinese）')
    pp.add_argument('--include-web-research', dest='include_web_research',
                    action=argparse.BooleanOptionalAction, default=None,
                    help='是否纳入公开网络检索章节；默认跟随 REPORT_OFFICIAL（官方版不纳入）。'
                         '使用 --no-include-web-research 可强制关闭')
    pp.add_argument('--workspace-root', default=None, help='项目根目录（默认当前仓库根目录）')
    pp.set_defaults(func=cmd_pdf)

    # gui
    pg = sub.add_parser('gui', help='启动可视化控制台')
    pg.add_argument('--workspace-root', default=None, help='项目根目录（默认当前仓库根目录）')
    pg.set_defaults(func=cmd_gui)

    # dashboard：从已有分析结果生成静态可视化页面
    pd = sub.add_parser('dashboard', help='从已有分析结果生成可视化 HTML Dashboard')
    pd.add_argument('--teacher', required=True, help='教师姓名（对应 data/<teacher> 与 log/<teacher>_*）')
    pd.add_argument('--output', default=None,
                    help='输出 HTML 路径；默认 output/<teacher>_dashboard.html')
    pd.add_argument('--workspace-root', default=None, help='项目根目录（默认当前仓库根目录）')
    pd.add_argument('--open', dest='open_browser', action='store_true',
                    help='生成后自动在浏览器中打开')
    pd.set_defaults(func=cmd_dashboard)

    # homepage：基于原始材料生成非官方教师个人主页（AI 内容独立于报告，报告以独立区块展示）
    ph = sub.add_parser(
        'homepage',
        help='生成非官方教师个人主页（AI 自主整理；已生成的官方报告会嵌入页面）',
    )
    ph.add_argument('--teacher', default=None, help='教师姓名（对应 data/<teacher>）')
    ph.add_argument('--all', action='store_true',
                    help='为所有已有教师数据重建主页')
    ph.add_argument('--output', default=None, help='输出 HTML 路径（仅单教师）')
    ph.add_argument('--language', default='Chinese', help='主页语言（默认 Chinese）')
    ph.add_argument('--refresh', action='store_true',
                    help='忽略已缓存的主页内容并重新调用模型')
    ph.add_argument('--no-ai', action='store_true',
                    help='只使用确定性回退内容，不调用模型')
    ph.add_argument('--include-web', dest='include_web',
                    action=argparse.BooleanOptionalAction, default=True,
                    help='是否使用公开网络信息（默认启用；可用 --no-include-web 关闭）')
    ph.add_argument('--workspace-root', default=None, help='项目根目录（默认当前仓库根目录）')
    ph.add_argument('--open', dest='open_browser', action='store_true',
                    help='生成后自动在浏览器中打开（仅单教师）')
    ph.set_defaults(func=cmd_homepage)

    return p


def main():
    global CURRENT_LOG_FILE
    CURRENT_LOG_FILE = setup_error_logging()

    # Windows 控制台默认 GBK，先切换为 UTF-8，避免中文/emoji 触发编码异常
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    # Redirect stdout and stderr to capture all error prints
    sys.stdout = StreamInterceptor(sys.stdout, CURRENT_LOG_FILE)
    sys.stderr = StreamInterceptor(sys.stderr, CURRENT_LOG_FILE)
    
    try:
        parser = build_parser()
        ns = parser.parse_args()
        return ns.func(ns)
    except KeyboardInterrupt:
        # Handle Ctrl+C gracefully and log it
        msg = "⛔ User interrupted execution (KeyboardInterrupt)."
        print(f"\n{msg}")
        log_error(CURRENT_LOG_FILE, msg)
        return 130
    except Exception as e:
        # Catch-all for unhandled exceptions
        msg = f"🔥 Unhandled exception: {e}"
        print(f"\n{msg}")
        log_error(CURRENT_LOG_FILE, msg)
        # Also log the full traceback
        import traceback
        try:
            with open(CURRENT_LOG_FILE, "a", encoding="utf-8") as f:
                f.write("\n--- Full Traceback ---\n")
                traceback.print_exc(file=f)
        except:
            pass
        return 1

if __name__ == "__main__":
    main()

