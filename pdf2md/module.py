from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import time
import uuid
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from core.state import StateStore, StepRecord


def _build_header(token: str) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }


def _converted_stems(output_dir: Path) -> set[str]:
    """返回已转换完成（或已下载结果包）的文件 stem 集合，用于跳过重复转换。"""
    output_dir = Path(output_dir)
    md_set = {p.stem for p in output_dir.rglob("*.md")}
    zip_set = {p.stem for p in output_dir.rglob("*.zip")}
    return md_set | zip_set


def new_files(file_dir: str | Path, output_dir: str | Path) -> dict[str, list[str]]:
    file_dir = Path(file_dir)
    output_dir = Path(output_dir)
    converted = _converted_stems(output_dir)
    candidates = [p for p in file_dir.rglob("*.pdf") if p.stem not in converted]
    uniq: dict[str, list[str]] = defaultdict(list)
    for p in candidates:
        uniq[p.stem].append(str(p.relative_to(file_dir)))
    return dict(uniq)


def files(file_dir: str | Path) -> dict[str, list[str]]:
    file_dir = Path(file_dir)
    all_files = [p for p in file_dir.rglob("*.pdf")]
    uniq: dict[str, list[str]] = defaultdict(list)
    for p in all_files:
        uniq[p.stem].append(str(p.relative_to(file_dir)))
    return dict(uniq)


def _file_signature(path: Path, sample_bytes: int = 4 * 1024 * 1024) -> str:
    """计算 PDF 的签名用于去重：size + sha1(前 sample_bytes)。"""
    try:
        size = path.stat().st_size
        h = hashlib.sha1()
        with open(path, "rb") as f:
            chunk = f.read(sample_bytes)
            h.update(chunk)
        return f"{size}-" + h.hexdigest()
    except Exception:
        return f"0-err-{path.name}"


def _is_converted_rel(output_dir: Path, rel_pdf: Path) -> bool:
    md_path = output_dir / rel_pdf.with_suffix(".md")
    zip_path = output_dir / rel_pdf.with_suffix(".zip")
    return md_path.exists() or zip_path.exists()


def _gather_candidates_and_duplicates(file_dir: Path, output_dir: Path, subdirs: list[str] | None) -> tuple[dict[str, list[str]], dict[str, str]]:
    rel_pdfs: list[Path] = []
    if subdirs:
        for sd in subdirs:
            sd_root = file_dir / sd
            if not sd_root.exists():
                continue
            for p in sd_root.rglob("*.pdf"):
                rel_pdfs.append(Path(sd) / p.relative_to(sd_root))
    else:
        for p in file_dir.rglob("*.pdf"):
            rel_pdfs.append(p.relative_to(file_dir))

    groups: dict[str, list[Path]] = defaultdict(list)
    for rel in rel_pdfs:
        abs_pdf = file_dir / rel
        sig = _file_signature(abs_pdf)
        groups[sig].append(rel)

    uniques: dict[str, list[str]] = {}
    duplicates_map: dict[str, str] = {}
    for _, rel_list in groups.items():
        primary_rel: Path | None = None
        for rel in rel_list:
            if _is_converted_rel(output_dir, rel):
                primary_rel = rel
                break
        if primary_rel is None:
            for rel in rel_list:
                if not _is_converted_rel(output_dir, rel):
                    primary_rel = rel
                    break
        if primary_rel is None:
            primary_rel = rel_list[0]
        for rel in rel_list:
            if rel != primary_rel:
                duplicates_map[str(rel)] = str(primary_rel)
        if not _is_converted_rel(output_dir, primary_rel):
            stem = primary_rel.stem
            uniques.setdefault(stem, []).append(str(primary_rel))

    return uniques, duplicates_map


def _replicate_duplicates(duplicates_map: dict[str, str], output_dir: Path):
    for dup_rel, primary_rel in duplicates_map.items():
        dup_md = output_dir / Path(dup_rel).with_suffix(".md")
        dup_json = output_dir / Path(dup_rel).with_suffix(".json")
        pri_md = output_dir / Path(primary_rel).with_suffix(".md")
        pri_json = output_dir / Path(primary_rel).with_suffix(".json")
        if pri_md.exists():
            dup_md.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy(pri_md, dup_md)
            except Exception as exc:
                print(f"复制重复MD失败 {pri_md} -> {dup_md}: {exc}")
        if pri_json.exists():
            dup_json.parent.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy(pri_json, dup_json)
            except Exception as exc:
                print(f"复制重复JSON失败 {pri_json} -> {dup_json}: {exc}")


def batch_upload(file_names: list[str], unique_dict: dict[str, list[str]], file_dir: Path, header: dict[str, str]) -> str | None:
    url = "https://mineru.org.cn/api/v4/file-urls/batch"
    data = {
        "is_ocr": False,
        "enable_formula": True,
        "enable_table": True,
        "model_version": "vlm",
        "language": None,
        "is_chem": False,
        "files": [
            {"name": f"{filename}.pdf", "data_id": str(uuid.uuid4())}
            for filename in file_names
        ],
    }

    try:
        response = requests.post(url, headers=header, json=data)
        if response.status_code == 200:
            result = response.json()
            if result.get("code") == 0:
                batch_id = result["data"]["batch_id"]
                urls = result["data"]["file_urls"]
                for i in range(0, len(urls)):
                    with open(file_dir / Path(unique_dict[file_names[i]][0]), "rb") as f:
                        res_upload = requests.put(urls[i], data=f)
                        if res_upload.status_code == 200:
                            print(f"Uploaded: {file_names[i]}")
                        else:
                            print(f"Upload failed for: {file_names[i]}")
                return batch_id
            print(f"Apply upload url failed: {result}")
        else:
            print(f"HTTP {response.status_code}: {response.text}")
    except Exception as err:
        print(err)
    return None


def batch_retrieve(batch_id: str, unique_dict: dict[str, list[str]], file_dir: Path, output_dir: Path, header: dict[str, str]):
    max_retry = 180
    retry = 0
    done = False
    done_files = set()
    url = f"https://mineru.org.cn/api/v4/extract-results/batch/{batch_id}"
    os.makedirs(output_dir, exist_ok=True)
    while not done:
        res = requests.get(url, headers=header)
        res.raise_for_status()
        payload = res.json()
        result = ((payload or {}).get("data") or {}).get("extract_result") or []
        if retry > max_retry:
            print([file for file in result if file.get("state") != "done"])
        if result and all(file.get("state") == "done" for file in result):
            done = True
            print(f"{len(result)} all files done")
        for item in result:
            file = Path(item.get("file_name", "")).with_suffix(".zip")
            if str(file) not in done_files and item.get("state") == "done":
                done_files.add(str(file))
                zip_url = item.get("full_zip_url")
                if not zip_url:
                    continue
                response = requests.get(zip_url, stream=True)
                response.raise_for_status()
                stem = Path(item.get("file_name", "")).stem
                path = unique_dict.get(stem, [stem])[0]
                file_path = output_dir / Path(path).with_suffix(".zip")
                file_path.parent.mkdir(parents=True, exist_ok=True)
                with open(file_path, "wb") as f:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                print(f"下载完成: {file_path}")
        print("Polling...")
        time.sleep(2)
        retry += 1


def process_zip_file(zip_path: Path):
    parent_dir = zip_path.parent
    stem_name = zip_path.stem
    images_output = parent_dir / "images"
    images_output.mkdir(exist_ok=True)

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            members = [info for info in zf.infolist() if not info.is_dir()]

            has_full_md = False
            has_full_json = False
            for info in members:
                filename = info.filename.strip("/")

                if filename == "full.md":
                    md_target = parent_dir / f"{stem_name}.md"
                    if not md_target.exists():
                        with zf.open(info) as src, open(md_target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        print(f"生成: {md_target}")
                    has_full_md = True
                elif filename == "full.json":
                    json_target = parent_dir / f"{stem_name}.json"
                    if not json_target.exists():
                        with zf.open(info) as src, open(json_target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        print(f"生成JSON: {json_target}")
                    has_full_json = True
                elif filename.startswith("images/") or filename.startswith("./images/"):
                    rel_path = Path(filename.replace("\\", "/").lstrip("./"))
                    if rel_path.parts and rel_path.parts[0] == "images":
                        target_file = images_output / "/".join(rel_path.parts[1:])
                        target_file.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info) as src, open(target_file, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        print(f"添加图片: {target_file}")
            if not has_full_md:
                print(f"警告: {zip_path} 不包含 full.md")
    except Exception as exc:
        print(f"失败 {zip_path}: {exc}")


def process_all_zips(root_dir: Path):
    root_dir = Path(root_dir)
    if not root_dir.exists():
        raise FileNotFoundError(f"目录不存在: {root_dir}")
    zip_files = sorted(root_dir.rglob("*.zip"))
    if not zip_files:
        print("没有找到任何 .zip 文件")
        return
    for zip_path in zip_files:
        print(f"\n正在处理: {zip_path}")
        process_zip_file(zip_path)


def replicate_files(file_dict: dict[str, list[str]], output_dir: Path):
    for title, paths in file_dict.items():
        md_candidates = [Path(output_dir) / Path(p).with_suffix(".md") for p in paths]
        json_candidates = [Path(output_dir) / Path(p).with_suffix(".json") for p in paths]

        existing_md = next((p for p in md_candidates if p.exists()), None)
        existing_json = next((p for p in json_candidates if p.exists()), None)
        if not existing_md and not existing_json:
            print(f"[WARN] 未找到 '{title}' 的任何已转换文件（.md 或 .json）！")
            continue

        if existing_md:
            for target_md in md_candidates:
                if target_md == existing_md:
                    continue
                target_md.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(existing_md, target_md)

        src_json = None
        md_side_json = existing_md.with_suffix(".json") if existing_md else None
        if md_side_json and md_side_json.exists():
            src_json = md_side_json
        elif existing_json and existing_json.exists():
            src_json = existing_json

        if src_json:
            for target_json in json_candidates:
                if target_json == src_json:
                    continue
                target_json.parent.mkdir(parents=True, exist_ok=True)
                try:
                    shutil.copy(src_json, target_json)
                except Exception as exc:
                    print(f"复制 JSON 失败 {src_json} -> {target_json}: {exc}")


def _local_pdf_to_markdown(pdf_path: Path, md_path: Path) -> bool:
    """使用 PyMuPDF (fitz) 本地提取 PDF 文本并保存为基本 Markdown。"""
    try:
        import fitz
    except ImportError:
        print("  [WARN] PyMuPDF (fitz) 未安装，无法本地转换。pip install PyMuPDF")
        return False

    try:
        doc = fitz.open(str(pdf_path))
        md_path.parent.mkdir(parents=True, exist_ok=True)
        with open(md_path, "w", encoding="utf-8") as out:
            out.write(f"# {pdf_path.stem}\n\n")
            for page_num, page in enumerate(doc, 1):
                text = page.get_text("text")
                if text.strip():
                    out.write(f"## Page {page_num}\n\n")
                    out.write(text + "\n\n")
        doc.close()
        print(f"  [OK] 本地转换完成: {md_path.name}")
        return True
    except Exception as exc:
        print(f"  [FAIL] 本地转换失败 {pdf_path.name}: {exc}")
        return False


@dataclass
class Pdf2MdModule:
    context: Any
    state_store: StateStore = field(init=False)

    def __post_init__(self) -> None:
        self.state_store = StateStore(self.context.state_root)

    def run(self, input_path: Path | None = None, output_path: Path | None = None, run_id: str = "latest") -> dict[str, Any]:
        self.state_store.save_step(
            run_id,
            StepRecord(
                name="start",
                status="running",
                message="将 PDF 转换为 Markdown",
                extra={"input_path": str(input_path) if input_path else "", "output_path": str(output_path) if output_path else ""},
            ),
        )

        # ── load PDF manifest ─────────────────────────────────────────
        pdf_items: list[dict[str, Any]] = []
        teacher = self.context.teacher or "default"
        if input_path and input_path.exists():
            try:
                manifest_data = json.loads(input_path.read_text(encoding="utf-8"))
                pdf_items = manifest_data.get("items", [])
                teacher = manifest_data.get("teacher", teacher)
            except Exception:
                pass

        if not pdf_items:
            print("[WARN] PDF manifest 为空，无 PDF 可转换。")
            result = {
                "module": "pdf2md",
                "run_id": run_id,
                "status": "stub",
                "md_manifest": str(self.context.state_root / run_id / "pdf2md_md_manifest.json"),
                "progress_log": str(self.context.log_root / f"{run_id}.log"),
                "notes": ["PDF manifest 为空 - 请先运行 doi2pdf 获取 PDF"],
            }
            self.state_store.save_manifest(run_id, result)
            return result

        # ── determine output root ──────────────────────────────────────
        md_root = output_path if output_path else self.context.workspace_root / "data"
        md_root.mkdir(parents=True, exist_ok=True)

        # ── choose conversion backend ──────────────────────────────────
        mineru_token = os.getenv("MINERU_TOKEN", "")
        use_mineru = bool(mineru_token)

        # ── convert each PDF ───────────────────────────────────────────
        items_result: list[dict[str, Any]] = []
        success_count = 0
        total = len(pdf_items)

        if use_mineru:
            # ── MinerU path: use existing batch functions ──────────────
            print(f"使用 MinerU API 转换 ({total} 个 PDF)")
            try:
                convert_pdfs_to_md(
                    teacher=teacher,
                    pdf_root=md_root if output_path else self.context.workspace_root / "data",
                    md_root=md_root,
                    token=mineru_token,
                )
            except Exception as exc:
                print(f"MinerU 转换异常: {exc}")

        for idx, item in enumerate(pdf_items, 1):
            pdf_path_str = item.get("pdf_path", "")
            doi = item.get("doi", "")
            if not pdf_path_str:
                continue

            pdf_path = Path(pdf_path_str)
            md_path = md_root / teacher / f"{pdf_path.stem}.md"

            print(f"[{idx}/{total}] {doi or pdf_path.stem}")

            converted = md_path.exists()

            if not converted and not use_mineru:
                # local fallback
                converted = _local_pdf_to_markdown(pdf_path, md_path)

            entry = {
                "doi": doi,
                "pdf_path": pdf_path_str,
                "md_path": str(md_path) if md_path.exists() else "",
                "converted": md_path.exists(),
            }
            items_result.append(entry)
            if md_path.exists():
                success_count += 1

        # ── write manifest ─────────────────────────────────────────────
        md_manifest = {
            "module": "pdf2md",
            "run_id": run_id,
            "teacher": teacher,
            "backend": "mineru" if use_mineru else "pymupdf-local",
            "total": total,
            "converted": success_count,
            "items": items_result,
        }
        manifest_path = self.context.state_root / run_id / "pdf2md_md_manifest.json"
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        with open(manifest_path, "w", encoding="utf-8") as fp:
            json.dump(md_manifest, fp, ensure_ascii=False, indent=2)

        result = {
            "module": "pdf2md",
            "run_id": run_id,
            "status": "success" if success_count > 0 else "stub",
            "md_manifest": str(manifest_path),
            "progress_log": str(self.context.log_root / f"{run_id}.log"),
            "total": total,
            "converted": success_count,
            "backend": md_manifest["backend"],
            "notes": [
                f"成功转换 {success_count}/{total} 篇 PDF → Markdown",
                f"转换引擎: {'MinerU API' if use_mineru else 'PyMuPDF 本地提取'}",
            ],
        }
        self.state_store.save_manifest(run_id, result)
        self.state_store.save_step(
            run_id,
            StepRecord(
                name="finish",
                status=result["status"],
                message=f"转换完成: {success_count}/{total}",
            ),
        )
        return result


def convert_pdfs_to_md(teacher: str, pdf_root: str | Path, md_root: str | Path, token: str, subdirs: list[str] | None = None, limit: int | None = None):
    pdf_root = Path(pdf_root)
    md_root = Path(md_root)
    file_dir = pdf_root / teacher
    output_dir = md_root / teacher
    uniques, duplicates_map = _gather_candidates_and_duplicates(file_dir, output_dir, subdirs)

    if not uniques:
        print("没有新的PDF需要转换。")
        return

    file_names = list(uniques.keys())
    if limit is not None and limit > 0:
        file_names = file_names[:limit]

    try:
        with open("task.json", "w", encoding="utf-8") as file:
            json.dump(uniques, file, ensure_ascii=False, indent=4)
        with open("duplicates.json", "w", encoding="utf-8") as fdup:
            json.dump(duplicates_map, fdup, ensure_ascii=False, indent=2)
    except Exception:
        pass

    header = _build_header(token)
    batch_id = batch_upload(file_names, uniques, file_dir, header)
    if not batch_id:
        print("申请上传批次失败，已中止。")
        return

    print(f"BatchId: {batch_id}")
    batch_retrieve(batch_id, uniques, file_dir, output_dir, header)
    process_all_zips(output_dir)
    replicate_files(files(file_dir), output_dir)
    _replicate_duplicates(duplicates_map, output_dir)


def resume_with_batch(batch_id: str, teacher: str, pdf_root: str | Path, md_root: str | Path, token: str, task_file: str = "task.json"):
    pdf_root = Path(pdf_root)
    md_root = Path(md_root)
    file_dir = pdf_root / teacher
    output_dir = md_root / teacher
    header = _build_header(token)
    try:
        with open(task_file, "r", encoding="utf-8") as f:
            uniques = json.load(f)
    except Exception as exc:
        print(f"无法读取任务文件 {task_file}：{exc}")
        return
    duplicates_map: dict[str, str] = {}
    try:
        with open("duplicates.json", "r", encoding="utf-8") as fdup:
            duplicates_map = json.load(fdup)
    except Exception:
        duplicates_map = {}
    batch_retrieve(batch_id, uniques, file_dir, output_dir, header)
    process_all_zips(output_dir)
    replicate_files(files(file_dir), output_dir)
    _replicate_duplicates(duplicates_map, output_dir)


def main():
    ap = argparse.ArgumentParser(description="批量将 data/<教师> 下的PDF转换为Markdown到 data/<教师>")
    ap.add_argument("--teacher", required=True, help="教师名称（用于文件夹名）")
    ap.add_argument("--pdf-root", default=str(Path(__file__).resolve().parents[2] / "data"), help="PDF根目录，默认 ../../data")
    ap.add_argument("--md-root", default=str(Path(__file__).resolve().parents[2] / "data"), help="MD输出根目录，默认 ../../data")
    ap.add_argument("--token", default=os.getenv("MINERU_TOKEN", ""), help="MinerU API Token，默认读环境变量 MINERU_TOKEN")
    ap.add_argument("--subdirs", default=None, help="仅处理这些子目录，逗号分隔，例如 main,ref1,cited")
    ap.add_argument("--limit", type=int, default=None, help="最多处理的文件数（可选）")
    ap.add_argument("--resume-batch", default=None, help="仅恢复指定 batch_id 的结果下载（依赖 task.json）")
    args = ap.parse_args()

    if not args.token:
        print("缺少 MinerU Token，请通过 --token 或环境变量 MINERU_TOKEN 提供。")
        return

    subdirs = [s.strip() for s in args.subdirs.split(",")] if args.subdirs else None
    if args.resume_batch:
        resume_with_batch(args.resume_batch, args.teacher, args.pdf_root, args.md_root, args.token)
    else:
        convert_pdfs_to_md(args.teacher, args.pdf_root, args.md_root, args.token, subdirs=subdirs, limit=args.limit)


if __name__ == "__main__":
    main()
