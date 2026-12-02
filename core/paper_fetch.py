"""按 DOI / arXiv ID 获取论文 PDF。

教师提交包通常只给出标题、DOI 或论文链接；分析层必须读到原论文正文，
因此这里在本地没有 PDF 时按以下顺序尝试下载开放获取版本：

1. 提交包中直接给出的 PDF URL
2. arXiv（有 arXiv ID 时）
3. Unpaywall / OpenAlex 的开放获取位置
4. INSPIRE-HEP -> arXiv
5. DOI / 论文落地页中的 ``citation_pdf_url`` 或 ``.pdf`` 链接
6. 直接以 ``Accept: application/pdf`` 请求 DOI

下载结果写入 ``cache/ingest/fetched/``，按 DOI / arXiv ID 命名并复用。
所有网络失败都只返回 ``None``，由调用方回退到提交说明，不阻塞主流程。
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from urllib.parse import quote, urljoin

import requests

# 常见浏览器 UA：部分出版商对默认 UA 返回 403
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}
_HTML_HEADERS = {**_HEADERS, "Accept": "text/html,application/xhtml+xml"}
_PDF_HEADERS = {**_HEADERS, "Accept": "application/pdf"}

DEFAULT_MAX_BYTES = 80 * 1024 * 1024
DEFAULT_TIMEOUT = 30.0
_PDF_MAGIC = b"%PDF"


def _flag(name: str, default: bool = True) -> bool:
    raw = os.getenv(name, "")
    if not raw:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


def fetch_enabled(offline: bool | None = None) -> bool:
    """论文 PDF 自动下载是否启用（``CHECK_MENTOR_OFFLINE`` 优先）。"""
    if offline is not None:
        return not offline
    if _flag("CHECK_MENTOR_OFFLINE", default=False):
        return False
    return _flag("FETCH_PAPER_PDFS", default=True)


def _inverted_index_to_text(index: object) -> str:
    """把 OpenAlex 的 ``abstract_inverted_index`` 还原为正文。"""
    if not isinstance(index, dict):
        return ""
    positioned: list[tuple[int, str]] = []
    for word, positions in index.items():
        if not isinstance(positions, list):
            continue
        for position in positions:
            if isinstance(position, int):
                positioned.append((position, str(word)))
    positioned.sort(key=lambda item: item[0])
    return " ".join(word for _, word in positioned).strip()


def _strip_jats(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", text).strip()


def fetch_paper_abstract(
    *,
    doi: str = "",
    arxiv_id: str = "",
    timeout: float | None = None,
    offline: bool | None = None,
) -> str:
    """获取论文摘要（用于无法下载全文时的原论文信息）。

    OpenAlex 优先，其次 Crossref；arXiv-only 记录查询 arXiv API。
    任何失败都返回空字符串。
    """
    if not fetch_enabled(offline):
        return ""
    doi = (doi or "").strip()
    arxiv_id = (arxiv_id or "").strip().lstrip("arXiv:").strip()
    try:
        timeout = float(
            timeout
            if timeout is not None
            else os.getenv("PAPER_FETCH_TIMEOUT", DEFAULT_TIMEOUT)
        )
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT

    if doi:
        mailto = os.getenv("OPENALEX_MAILTO", "").strip()
        url = f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='')}"
        if mailto:
            url += f"?mailto={quote(mailto)}"
        data = _json_get(url, timeout=timeout)
        abstract = _inverted_index_to_text((data or {}).get("abstract_inverted_index"))
        if abstract:
            return abstract

        crossref = _json_get(
            f"https://api.crossref.org/works/{quote(doi, safe='')}", timeout=timeout
        )
        abstract = _strip_jats(
            str(((crossref or {}).get("message") or {}).get("abstract") or "")
        )
        if abstract:
            return abstract

    if arxiv_id:
        try:
            resp = requests.get(
                "http://export.arxiv.org/api/query",
                params={"id_list": arxiv_id},
                headers=_HEADERS,
                timeout=timeout,
            )
            if resp.status_code == 200:
                match = re.search(
                    r"<summary>(.*?)</summary>", resp.text, flags=re.DOTALL
                )
                if match:
                    return re.sub(r"\s+", " ", match.group(1)).strip()
        except Exception:
            pass

    return ""


def _slug(value: str) -> str:
    """DOI / arXiv ID -> 稳定文件名（与 data 目录中的命名习惯一致）。"""
    safe = re.sub(r"[^0-9a-zA-Z]+", "_", value or "").strip("_")
    if not safe:
        safe = hashlib.sha1((value or "").encode("utf-8")).hexdigest()[:16]
    return safe[:120]


def _unpaywall_email() -> str:
    return (
        os.getenv("UNPAYWALL_EMAIL", "").strip()
        or os.getenv("OPENALEX_MAILTO", "").strip()
        or "checkmentor@example.com"
    )


def _download_pdf(url: str, dest: Path, *, timeout: float, max_bytes: int,
                  headers: dict[str, str] | None = None) -> bool:
    """流式下载并校验 PDF 文件头；失败时清理临时文件。"""
    if not url.lower().startswith(("http://", "https://")):
        return False
    tmp = dest.with_name(dest.name + ".part")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with requests.get(
            url, headers=headers or _HEADERS, timeout=timeout,
            allow_redirects=True, stream=True,
        ) as resp:
            if resp.status_code != 200:
                return False
            first = resp.raw.read(8, decode_content=True) or b""
            if not first.startswith(_PDF_MAGIC):
                return False
            total = len(first)
            with open(tmp, "wb") as handle:
                handle.write(first)
                for chunk in resp.iter_content(chunk_size=65536):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("PDF 超过大小上限")
                    handle.write(chunk)
        if total < 1024:
            return False
        os.replace(tmp, dest)
        return True
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def _json_get(url: str, *, timeout: float) -> dict | None:
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=timeout)
        if resp.status_code == 200:
            return resp.json()
    except Exception:
        pass
    return None


def _unpaywall_pdf_url(doi: str, *, timeout: float) -> str:
    data = _json_get(
        f"https://api.unpaywall.org/v2/{quote(doi, safe='')}"
        f"?email={quote(_unpaywall_email())}",
        timeout=timeout,
    )
    if not data:
        return ""
    best = data.get("best_oa_location") or {}
    return str(best.get("url_for_pdf") or best.get("url") or "")


def _openalex_pdf_url(doi: str, *, timeout: float) -> str:
    mailto = os.getenv("OPENALEX_MAILTO", "").strip()
    url = f"https://api.openalex.org/works/https://doi.org/{quote(doi, safe='')}"
    if mailto:
        url += f"?mailto={quote(mailto)}"
    data = _json_get(url, timeout=timeout)
    if not data:
        return ""
    for key in ("best_oa_location", "primary_location"):
        location = data.get(key) or {}
        pdf_url = location.get("pdf_url") or ""
        if pdf_url:
            return str(pdf_url)
    return ""


def _inspire_arxiv_id(doi: str, *, timeout: float) -> str:
    data = _json_get(
        f"https://inspirehep.net/api/doi/{quote(doi, safe='')}", timeout=timeout
    )
    if not data:
        return ""
    eprints = (data.get("metadata") or {}).get("arxiv_eprints") or []
    if eprints:
        value = str(eprints[0].get("value") or "")
        return re.sub(r"v\d+$", "", value)
    return ""


def _pdf_on_landing_page(landing_url: str, *, timeout: float) -> str:
    """从出版商落地页提取 PDF 链接。"""
    if not landing_url.lower().startswith(("http://", "https://")):
        return ""
    try:
        resp = requests.get(landing_url, headers=_HTML_HEADERS, timeout=timeout)
        if resp.status_code != 200:
            return ""
        html = resp.text
    except Exception:
        return ""
    patterns = (
        r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url["\']',
        r'href=["\']([^"\']+\.pdf[^"\']*)["\']',
    )
    for pattern in patterns:
        match = re.search(pattern, html, flags=re.IGNORECASE)
        if match:
            return urljoin(landing_url, match.group(1))
    return ""


def _doi_landing_url(doi: str, *, timeout: float) -> str:
    try:
        resp = requests.get(
            f"https://doi.org/{quote(doi, safe='/')}",
            headers=_HTML_HEADERS, timeout=timeout, allow_redirects=True,
        )
        if resp.status_code == 200:
            return str(resp.url or "")
    except Exception:
        pass
    return ""


def fetch_paper_pdf(
    *,
    doi: str = "",
    arxiv_id: str = "",
    url: str = "",
    pdf_url: str = "",
    dest_dir: str | Path,
    timeout: float | None = None,
    max_bytes: int | None = None,
    offline: bool | None = None,
) -> Path | None:
    """尝试为一条论文记录下载 PDF，返回本地路径或 ``None``。

    文件名按 DOI / arXiv ID 生成；已存在的缓存直接复用。该函数不抛出
    网络异常，调用方可以把 ``None`` 视为“没有开放获取全文”。
    """
    if not fetch_enabled(offline):
        return None
    doi = (doi or "").strip()
    arxiv_id = (arxiv_id or "").strip().lstrip("arXiv:").strip()
    url = (url or "").strip()
    pdf_url = (pdf_url or "").strip()
    dest_dir = Path(dest_dir)
    if not (doi or arxiv_id or url or pdf_url):
        return None

    try:
        timeout = float(
            timeout
            if timeout is not None
            else os.getenv("PAPER_FETCH_TIMEOUT", DEFAULT_TIMEOUT)
        )
    except (TypeError, ValueError):
        timeout = DEFAULT_TIMEOUT
    try:
        max_bytes = int(
            max_bytes
            if max_bytes is not None
            else os.getenv("PAPER_FETCH_MAX_BYTES", DEFAULT_MAX_BYTES)
        )
    except (TypeError, ValueError):
        max_bytes = DEFAULT_MAX_BYTES

    key = doi or arxiv_id or pdf_url or url
    dest = dest_dir / f"{_slug(key)}.pdf"
    try:
        if dest.exists() and dest.stat().st_size > 1024:
            return dest
    except Exception:
        pass

    def _try(label: str, candidate: str, headers: dict[str, str] | None = None) -> Path | None:
        if not candidate:
            return None
        if _download_pdf(
            candidate, dest, timeout=timeout, max_bytes=max_bytes, headers=headers
        ):
            print(f"  [OK] 论文 PDF 已下载 [{label}]: {dest.name}")
            return dest
        return None

    # 1. 提交包直接给出的 PDF 链接
    if found := _try("submission-pdf-url", pdf_url):
        return found

    # 2. arXiv 预印本
    if arxiv_id:
        if found := _try("arxiv", f"https://arxiv.org/pdf/{quote(arxiv_id, safe='/')}"):
            return found

    # 3. 本身就是 .pdf 的论文链接
    if url and url.split("?", 1)[0].lower().endswith(".pdf"):
        if found := _try("paper-url", url):
            return found

    # 4. Unpaywall / OpenAlex 的开放获取 PDF
    if doi:
        if found := _try("unpaywall", _unpaywall_pdf_url(doi, timeout=timeout)):
            return found
        if found := _try("openalex", _openalex_pdf_url(doi, timeout=timeout)):
            return found

        # 5. INSPIRE-HEP 记录的 arXiv 版本
        inspire_arxiv = _inspire_arxiv_id(doi, timeout=timeout)
        if inspire_arxiv:
            if found := _try(
                "inspirehep->arxiv",
                f"https://arxiv.org/pdf/{quote(inspire_arxiv, safe='/')}",
            ):
                return found

        # 6. DOI -> 出版商落地页 -> PDF 链接
        landing = _doi_landing_url(doi, timeout=timeout)
        if landing:
            if found := _try("doi-landing", _pdf_on_landing_page(landing, timeout=timeout)):
                return found

        # 7. 直接以 application/pdf 请求 DOI
        if found := _try(
            "doi-direct",
            f"https://doi.org/{quote(doi, safe='/')}",
            headers=_PDF_HEADERS,
        ):
            return found

    # 8. 普通论文链接落地页
    if url:
        if found := _try("paper-landing", _pdf_on_landing_page(url, timeout=timeout)):
            return found

    print(f"  [WARN] 未能获取开放获取 PDF，将使用提交说明作为输入: {key}")
    return None
