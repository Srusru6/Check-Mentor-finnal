import argparse
import re
import time
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


STAFF_INDEX_URL = "https://www.atmos.pku.edu.cn/jzyg/jyry/index.htm"
DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9<>]+", re.IGNORECASE)


@dataclass
class TeacherRecord:
    name: str
    profile_url: str
    publication_pages: Set[str]
    dois: Set[str]


class PKUAtmosDOICollector:
    def __init__(self, timeout: int = 20, sleep_seconds: float = 0.2):
        self.timeout = timeout
        self.sleep_seconds = sleep_seconds
        self.session = requests.Session()
        self.session.trust_env = False
        retry = Retry(
            total=5,
            connect=5,
            read=5,
            backoff_factor=0.8,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        self.session.mount("http://", adapter)
        self.session.mount("https://", adapter)
        self.session.headers.update(
            {
                "User-Agent": "PKU-Atmos-DOI-Collector/1.0 (+https://www.atmos.pku.edu.cn)",
                "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
            }
        )
        self._html_cache: Dict[str, str] = {}

    def fetch_html(self, url: str) -> str:
        if url in self._html_cache:
            return self._html_cache[url]

        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        html = resp.text
        self._html_cache[url] = html
        return html

    @staticmethod
    def _normalize_url(url: str) -> str:
        parsed = urlparse(url)
        normalized = urlunparse(
            (
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path,
                "",
                parsed.query,
                "",
            )
        )
        return normalized

    @staticmethod
    def _extract_name_from_profile(url: str) -> str:
        # https://faculty.pku.edu.cn/dingfeng/zh_CN/index.htm -> dingfeng
        parts = [p for p in urlparse(url).path.split("/") if p]
        if len(parts) >= 1:
            return parts[0]
        return url

    @staticmethod
    def _clean_doi(doi: str) -> str:
        cleaned = doi.strip().strip("[](){}<>.,;\"'")
        cleaned = cleaned.replace("https://doi.org/", "").replace("http://doi.org/", "")
        return cleaned.lower()

    def discover_teacher_profiles(self, staff_url: str) -> List[str]:
        html = self.fetch_html(staff_url)
        soup = BeautifulSoup(html, "html.parser")

        profile_urls: Set[str] = set()

        # The PKU Atmosphere staff page renders each teacher as a list item with
        # a relative teacher-page href such as 3dqyhykxx129463.htm.
        for a in soup.select('li a[href$=".htm"], li a[href$=".html"]'):
            raw = a.get("href", "").strip()
            if not raw or raw.startswith("javascript:"):
                continue

            absolute = self._normalize_url(urljoin(staff_url, raw))
            parsed = urlparse(absolute)
            if "atmos.pku.edu.cn" not in parsed.netloc.lower():
                continue

            # Keep teacher detail pages from the staff listing itself.
            if re.search(r"/[0-9a-z]+\.(?:htm|html)$", parsed.path, re.IGNORECASE):
                profile_urls.add(absolute)

        # Fallback: if the staff page hides some profile links, scan for faculty homepages.
        if not profile_urls:
            for match in re.findall(r"https?://faculty\.pku\.edu\.cn/[^\"'\s<>]+/index\.htm", html):
                profile_urls.add(self._normalize_url(match))

        return sorted(profile_urls)

    def discover_publication_pages(self, profile_url: str) -> Set[str]:
        pages: Set[str] = {profile_url}

        try:
            html = self.fetch_html(profile_url)
        except requests.RequestException:
            return pages

        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a.get("href", "").strip()
            text = a.get_text(" ", strip=True).lower()
            if not href:
                continue

            absolute = self._normalize_url(urljoin(profile_url, href))
            parsed = urlparse(absolute)
            if "faculty.pku.edu.cn" not in parsed.netloc:
                continue

            # Keywords that commonly correspond to publication pages on this site.
            if (
                "/lwcg/" in parsed.path
                or "论文" in text
                or "publication" in text
                or "research" in text
                or "成果" in text
            ):
                pages.add(absolute)

        return pages

    @staticmethod
    def _extract_title_candidate(line: str) -> Optional[str]:
        txt = re.sub(r"\s+", " ", line).strip()
        if len(txt) < 12:
            return None

        # Pattern: 2016: Title sentence. Journal ...
        m = re.search(r"\b(19|20)\d{2}\s*[:：]\s*([^\.]{8,260})\.", txt)
        if m:
            return m.group(2).strip(" -*")

        # Pattern: *Title* in markdown-like text.
        m = re.search(r"\*\*?([^*]{8,260})\*\*?", txt)
        if m:
            candidate = m.group(1).strip()
            if "doi" not in candidate.lower():
                return candidate

        return None

    def extract_dois_and_titles(self, page_url: str) -> Tuple[Set[str], Set[str]]:
        dois: Set[str] = set()
        titles: Set[str] = set()

        try:
            html = self.fetch_html(page_url)
        except requests.RequestException:
            return dois, titles

        soup = BeautifulSoup(html, "html.parser")
        text = soup.get_text("\n", strip=True)

        # 1) DOI directly from whole page text.
        for raw in DOI_RE.findall(text):
            doi = self._clean_doi(raw)
            if doi:
                dois.add(doi)

        # 2) Candidate publication titles from line blocks.
        for line in text.splitlines():
            if len(line) > 600:
                continue
            candidate = self._extract_title_candidate(line)
            if candidate:
                titles.add(candidate)

        return dois, titles

    @staticmethod
    def _tokenize_title(title: str) -> Set[str]:
        return set(re.findall(r"[a-z0-9]+", title.lower()))

    def query_crossref_doi(self, title: str) -> Optional[str]:
        url = "https://api.crossref.org/works"
        params = {"query.title": title, "rows": 5}

        try:
            resp = self.session.get(url, params=params, timeout=self.timeout)
            resp.raise_for_status()
            data = resp.json()
        except (requests.RequestException, ValueError):
            return None

        items = data.get("message", {}).get("items", [])
        if not items:
            return None

        q_tokens = self._tokenize_title(title)
        best_doi: Optional[str] = None
        best_score = 0

        for item in items:
            item_titles = item.get("title") or []
            if not item_titles:
                continue
            cand_title = item_titles[0]
            cand_tokens = self._tokenize_title(cand_title)
            overlap = len(q_tokens & cand_tokens)
            if overlap > best_score and item.get("DOI"):
                best_score = overlap
                best_doi = self._clean_doi(item["DOI"])

        # A tiny threshold avoids very noisy matches.
        if best_score >= 4:
            return best_doi
        return None

    def collect_all(self, staff_url: str) -> Dict[str, TeacherRecord]:
        profile_urls = self.discover_teacher_profiles(staff_url)
        results: Dict[str, TeacherRecord] = {}

        print(f"[info] teacher profiles discovered: {len(profile_urls)}", flush=True)

        for index, profile_url in enumerate(profile_urls, start=1):
            teacher_name = self._extract_name_from_profile(profile_url)
            print(f"[info] ({index}/{len(profile_urls)}) scanning {teacher_name}: {profile_url}", flush=True)
            publication_pages = self.discover_publication_pages(profile_url)
            all_dois: Set[str] = set()
            all_titles: Set[str] = set()

            print(f"[info]   publication pages: {len(publication_pages)}", flush=True)

            for page in publication_pages:
                dois, titles = self.extract_dois_and_titles(page)
                all_dois.update(dois)
                all_titles.update(titles)
                time.sleep(self.sleep_seconds)

            print(f"[info]   titles extracted: {len(all_titles)}; direct dois: {len(all_dois)}", flush=True)

            # Backfill by title via Crossref for entries without DOI shown on page.
            for title_index, title in enumerate(sorted(all_titles), start=1):
                doi = self.query_crossref_doi(title)
                if doi:
                    all_dois.add(doi)
                if title_index % 10 == 0:
                    print(f"[info]   crossref checked {title_index}/{len(all_titles)} titles", flush=True)
                time.sleep(self.sleep_seconds)

            print(f"[info]   total dois collected: {len(all_dois)}", flush=True)

            results[teacher_name] = TeacherRecord(
                name=teacher_name,
                profile_url=profile_url,
                publication_pages=publication_pages,
                dois=all_dois,
            )

        return results


def write_results(records: Dict[str, TeacherRecord], output_path: str) -> None:
    with open(output_path, "w", encoding="utf-8") as f:
        for name in sorted(records.keys()):
            record = records[name]
            f.write("=" * 50 + "\n")
            f.write(f"{name}\n")
            f.write("=" * 50 + "\n")
            for doi in sorted(record.dois):
                f.write(doi + "\n")
            f.write("\n")


def write_teacher_mapping(records: Dict[str, TeacherRecord], output_path: str) -> None:
    with open(output_path, "w", encoding="utf-8") as f:
        for name in sorted(records.keys()):
            record = records[name]
            f.write(f"{name}\t{record.profile_url}\n")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Collect DOI from PKU Atmosphere & Ocean teachers' personal pages."
    )
    parser.add_argument(
        "--staff-url",
        default=STAFF_INDEX_URL,
        help="Department staff index page URL",
    )
    parser.add_argument(
        "--output",
        default="results_from_faculty.txt",
        help="Output file path for DOI results",
    )
    parser.add_argument(
        "--mapping-output",
        default="teacher_profiles.txt",
        help="Output file path for teacher profile mapping",
    )
    args = parser.parse_args()

    collector = PKUAtmosDOICollector()
    records = collector.collect_all(args.staff_url)

    write_results(records, args.output)
    write_teacher_mapping(records, args.mapping_output)

    print(f"Teachers found: {len(records)}")
    print(f"DOI result saved to: {args.output}")
    print(f"Profile mapping saved to: {args.mapping_output}")


if __name__ == "__main__":
    main()
