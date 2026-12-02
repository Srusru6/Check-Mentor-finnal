from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests

from core.state import StateStore, StepRecord


# ── helpers ──────────────────────────────────────────────────────────────

import re


def _doi_basename(doi: str) -> str:
    """Turn a DOI into a safe filename stem — replace all non-alphanumeric chars."""
    safe = re.sub(r"[^a-zA-Z0-9]+", "_", doi)
    safe = safe.strip("_")
    return safe[:120] if len(safe) > 120 else safe


def _resolve_doi_meta(doi: str, timeout: int = 15) -> dict[str, Any] | None:
    """Fetch CrossRef metadata for a DOI (free, no auth)."""
    url = f"https://api.crossref.org/works/{doi}"
    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": "CheckMentor/1.0"})
        if resp.status_code == 200:
            data = resp.json()
            msg = data.get("message", {})
            return {
                "title": (msg.get("title") or [""])[0],
                "authors": [
                    f"{a.get('given', '')} {a.get('family', '')}".strip()
                    for a in msg.get("author", [])
                ],
                "container_title": (msg.get("container-title") or [""])[0],
                "publisher": msg.get("publisher", ""),
                "issued": msg.get("issued", {}).get("date-parts", [[None]])[0][0],
                "is_referenced_by_count": msg.get("is-referenced-by-count", 0),
                "references_count": msg.get("references-count", 0),
                "url": msg.get("URL", ""),
                "type": msg.get("type", ""),
            }
    except Exception:
        pass
    return None


def _unpaywall_pdf_url(doi: str, email: str = "checkmentor@example.com", timeout: int = 15) -> str | None:
    """Try Unpaywall to locate an open-access PDF. Returns URL or None."""
    url = f"https://api.unpaywall.org/v2/{doi}?email={email}"
    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": "CheckMentor/1.0"})
        if resp.status_code == 200:
            data = resp.json()
            best = data.get("best_oa_location") or {}
            pdf_url = best.get("url_for_pdf") or best.get("url") or ""
            if pdf_url:
                return pdf_url
    except Exception:
        pass
    return None


def _inspirehep_arxiv_id(doi: str, timeout: int = 15) -> str | None:
    """Query INSPIRE-HEP for the arXiv preprint ID associated with a DOI."""
    url = f"https://inspirehep.net/api/doi/{doi}"
    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": "CheckMentor/1.0"})
        if resp.status_code != 200:
            return None
        data = resp.json()
        meta = data.get("metadata") or {}
        eprints = meta.get("arxiv_eprints") or []
        if eprints:
            value = eprints[0].get("value")
            if value:
                # Strip arXiv version suffix (e.g. "2212.07756v2" -> "2212.07756").
                return re.sub(r"v\d+$", "", value)
    except Exception:
        pass
    return None


def _try_download(url: str, dest: Path, timeout: int = 30) -> bool:
    """Try to download a URL as PDF. Returns True if it looks like a PDF."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }
    try:
        resp = requests.get(url, headers=headers, timeout=timeout, allow_redirects=True, stream=True)
        if resp.status_code == 200:
            # Check first bytes for PDF signature
            first_bytes = resp.raw.read(8, decode_content=True)
            if first_bytes.startswith(b"%PDF"):
                dest.parent.mkdir(parents=True, exist_ok=True)
                with open(dest, "wb") as f:
                    f.write(first_bytes)
                    for chunk in resp.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)
                return True
    except Exception:
        pass
    return False


def _find_pdf_on_page(doi: str, landing_url: str, timeout: int = 15) -> str | None:
    """Parse the publisher landing page and try to locate a PDF download link."""
    import re as _re
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    try:
        resp = requests.get(landing_url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        html = resp.text
        # Look for common PDF link patterns
        patterns = [
            r'href="([^"]*\.pdf[^"]*)"',
            r"href='([^']*\.pdf[^']*)'",
            r'citation_pdf_url"\s*content="([^"]+)"',
            r'<meta\s+name="citation_pdf_url"\s+content="([^"]+)"',
        ]
        for pat in patterns:
            m = _re.search(pat, html)
            if m:
                pdf_url = m.group(1)
                # Make relative URLs absolute
                if pdf_url.startswith("/"):
                    from urllib.parse import urljoin
                    pdf_url = urljoin(landing_url, pdf_url)
                return pdf_url
    except Exception:
        pass
    return None


def _download_pdf(doi: str, dest: Path, timeout: int = 30) -> bool:
    """Download a PDF for the given DOI to *dest*. Returns True on success."""
    # Strategy 1: Unpaywall (best source for OA PDFs)
    upw = _unpaywall_pdf_url(doi)
    if upw:
        if _try_download(upw, dest, timeout):
            print(f"  [OK] PDF 下载成功 [unpaywall]: {dest.name}  ({dest.stat().st_size} bytes)")
            return True

    # Strategy 2: INSPIRE-HEP -> arXiv preprint (open access for HEP papers)
    arxiv_id = _inspirehep_arxiv_id(doi)
    if arxiv_id:
        if _try_download(f"https://arxiv.org/pdf/{arxiv_id}", dest, timeout):
            print(f"  [OK] PDF 下载成功 [inspirehep->arxiv]: {dest.name}  ({dest.stat().st_size} bytes)")
            return True

    # Strategy 3: Resolve DOI to publisher page, then find PDF link
    try:
        headers_html = {
            "Accept": "text/html",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        landing_resp = requests.get(f"https://doi.org/{doi}", headers=headers_html, timeout=timeout, allow_redirects=True)
        landing_url = landing_resp.url
        pdf_url = _find_pdf_on_page(doi, landing_url, timeout)
        if pdf_url and _try_download(pdf_url, dest, timeout):
            print(f"  [OK] PDF 下载成功 [publisher-page]: {dest.name}  ({dest.stat().st_size} bytes)")
            return True
    except Exception:
        pass

    # Strategy 4: Try direct DOI with Accept: application/pdf (works for arXiv, etc.)
    try:
        headers_pdf = {
            "Accept": "application/pdf",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }
        resp = requests.get(f"https://doi.org/{doi}", headers=headers_pdf, timeout=timeout, allow_redirects=True)
        if resp.status_code == 200:
            content = resp.content[:8]
            if content.startswith(b"%PDF"):
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(resp.content)
                print(f"  [OK] PDF 下载成功 [doi-direct-pdf]: {dest.name}  ({len(resp.content)} bytes)")
                return True
    except Exception:
        pass

    print(f"  [FAIL] 所有策略均无法获取 PDF: {doi}")
    return False


# ── module ────────────────────────────────────────────────────────────────

@dataclass
class Doi2PdfModule:
    context: Any
    state_store: StateStore = field(init=False)

    def __post_init__(self) -> None:
        self.state_store = StateStore(self.context.state_root)

    def run(
        self,
        input_path: Path | None = None,
        output_path: Path | None = None,
        run_id: str = "latest",
    ) -> dict[str, Any]:
        self.state_store.save_step(
            run_id,
            StepRecord(
                name="start",
                status="running",
                message="根据 DOI 下载论文 PDF 与元数据",
                extra={
                    "input_path": str(input_path) if input_path else "",
                    "output_path": str(output_path) if output_path else "",
                },
            ),
        )

        # ── load DOI manifest ──────────────────────────────────────────
        dois: list[dict[str, Any]] = []
        if input_path and input_path.exists():
            try:
                manifest_data = json.loads(input_path.read_text(encoding="utf-8"))
                items = manifest_data.get("items", [])
                if isinstance(items, list):
                    dois = items
            except Exception:
                pass

        if not dois:
            print("[WARN] DOI manifest 为空，无任务可执行。")
            result = {
                "module": "doi2pdf",
                "run_id": run_id,
                "status": "stub",
                "pdf_manifest": str(self.context.state_root / run_id / "doi2pdf_pdf_manifest.json"),
                "metadata_manifest": str(self.context.state_root / run_id / "doi2pdf_metadata_manifest.json"),
                "progress_log": str(self.context.log_root / f"{run_id}.log"),
                "notes": ["DOI manifest 为空 - 请先运行 auto_doi_gain"],
            }
            self.state_store.save_manifest(run_id, result)
            return result

        # ── determine output root ───────────────────────────────────────
        pdf_root = output_path if output_path else self.context.workspace_root / "data"
        pdf_root.mkdir(parents=True, exist_ok=True)

        teacher = self.context.teacher or "default"
        teacher_dir = pdf_root / teacher
        teacher_dir.mkdir(parents=True, exist_ok=True)

        # ── process each DOI ────────────────────────────────────────────
        items_result: list[dict[str, Any]] = []
        success_count = 0
        total = len(dois)

        for idx, item in enumerate(dois, 1):
            doi = item.get("doi", "").strip()
            group = item.get("group", teacher)
            arxiv_id = item.get("arxiv_id", "").strip()
            if not doi:
                continue

            print(f"\n[{idx}/{total}] {doi}")
            basename = _doi_basename(doi)
            pdf_path = teacher_dir / f"{basename}.pdf"

            # metadata (always try CrossRef)
            meta = _resolve_doi_meta(doi)
            meta_path = teacher_dir / f"{basename}_meta.json"

            # download PDF
            got_pdf = False
            if not pdf_path.exists():
                # md2doi 来源可能携带 arXiv ID，优先直接下载预印本
                if arxiv_id:
                    got_pdf = _try_download(f"https://arxiv.org/pdf/{arxiv_id}", pdf_path)
                    if got_pdf:
                        print(f"  [OK] PDF 下载成功 [arxiv-direct]: {pdf_path.name}  ({pdf_path.stat().st_size} bytes)")
                if not got_pdf:
                    got_pdf = _download_pdf(doi, pdf_path)
                if not got_pdf:
                    # even without PDF, save metadata
                    pass
                time.sleep(0.5)  # be polite to servers
            else:
                print(f"  [SKIP] PDF 已存在，跳过")
                got_pdf = True

            # save metadata
            if meta:
                with open(meta_path, "w", encoding="utf-8") as f:
                    json.dump(meta, f, ensure_ascii=False, indent=2)

            entry = {
                "doi": doi,
                "group": group,
                "pdf_path": str(pdf_path) if got_pdf and pdf_path.exists() else "",
                "meta_path": str(meta_path),
                "title": (meta or {}).get("title", ""),
                "authors": (meta or {}).get("authors", []),
                "downloaded": got_pdf,
            }
            items_result.append(entry)
            if got_pdf:
                success_count += 1

        # ── write manifests ─────────────────────────────────────────────
        pdf_manifest_path = self.context.state_root / run_id / "doi2pdf_pdf_manifest.json"
        pdf_manifest_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_manifest = {
            "module": "doi2pdf",
            "run_id": run_id,
            "teacher": teacher,
            "pdf_root": str(pdf_root),
            "total": total,
            "downloaded": success_count,
            "items": items_result,
        }
        with open(pdf_manifest_path, "w", encoding="utf-8") as f:
            json.dump(pdf_manifest, f, ensure_ascii=False, indent=2)

        metadata_manifest_path = self.context.state_root / run_id / "doi2pdf_metadata_manifest.json"
        metadata_manifest_path.parent.mkdir(parents=True, exist_ok=True)
        metadata_manifest = {
            "module": "doi2pdf",
            "run_id": run_id,
            "items": [
                {
                    "doi": e["doi"],
                    "title": e["title"],
                    "authors": e["authors"],
                    "downloaded": e["downloaded"],
                }
                for e in items_result
            ],
        }
        with open(metadata_manifest_path, "w", encoding="utf-8") as f:
            json.dump(metadata_manifest, f, ensure_ascii=False, indent=2)

        result = {
            "module": "doi2pdf",
            "run_id": run_id,
            "status": "success" if success_count > 0 else "stub",
            "pdf_manifest": str(pdf_manifest_path),
            "metadata_manifest": str(metadata_manifest_path),
            "progress_log": str(self.context.log_root / f"{run_id}.log"),
            "total": total,
            "downloaded": success_count,
            "notes": [
                f"成功下载 {success_count}/{total} 篇 PDF",
                "DOI 解析策略: Unpaywall → INSPIRE-HEP(arXiv) → 落地页解析 → 直接 DOI",
                "CrossRef 元数据已一并保存",
            ],
        }
        self.state_store.save_manifest(run_id, result)
        self.state_store.save_step(
            run_id,
            StepRecord(
                name="finish",
                status=result["status"],
                message=f"下载完成: {success_count}/{total}",
            ),
        )
        return result
