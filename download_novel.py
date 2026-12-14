#!/usr/bin/env python3
"""搬山人小说网下载器：同名书源互补、整章分页下载、TXT 合并和断点续传。"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urldefrag, urlencode, urljoin, urlparse

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    raise SystemExit(
        "缺少依赖，请先运行：python -m pip install -r requirements.txt\n"
        "也可以直接双击“运行下载.bat”自动安装。"
    )

SITE_ROOT = "https://www.banshanren.org/"
CATALOG_URL = urljoin(SITE_ROOT, "list/")
SEARCH_URL = urljoin(SITE_ROOT, "search/")
SCRIPT_DIR = Path(__file__).resolve().parent
BOOK_PATH = re.compile(r"^/banshan/(\d+)\.html/?$")
GENERIC_LINK_TITLES = {"开始阅读", "立即阅读", "章节阅读页", "阅读"}
GENERIC_BOOK_TITLES = {"查看作品", "连载", "完结"}
CHAPTER_NUMBER_PATTERN = re.compile(
    r"第\s*([0-9]+|[零〇一二两三四五六七八九十百千万]+)\s*[章回节]"
)
MISSING_CONTENT_MARKERS = ("本章内容暂缺", "章节内容暂缺")
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@dataclass(frozen=True)
class Chapter:
    number: int
    title: str
    url: str
    source_url: str = ""


@dataclass(frozen=True)
class Book:
    title: str
    url: str


class MissingContentError(RuntimeError):
    """网站有章节页面，但正文尚未提供。"""


def parse_chapter_number(title: str) -> int | None:
    match = CHAPTER_NUMBER_PATTERN.search(title)
    if not match:
        return None
    value = match.group(1)
    if value.isdigit():
        return int(value)

    digits = {
        "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3,
        "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    }
    small_units = {"十": 10, "百": 100, "千": 1000}
    total = section = number = 0
    for char in value:
        if char in digits:
            number = digits[char]
        elif char in small_units:
            section += (number or 1) * small_units[char]
            number = 0
        elif char == "万":
            total += (section + number) * 10000
            section = number = 0
        else:
            return None
    return total + section + number


def find_catalog_gaps(chapters: list[Chapter]) -> list[tuple[int, int]]:
    """按章节标题中的原编号寻找断号；没有编号的标题不参与判断。"""
    gaps: list[tuple[int, int]] = []
    previous: int | None = None
    for chapter in chapters:
        current = parse_chapter_number(chapter.title)
        if current is None:
            continue
        if previous is not None and current > previous + 1:
            gaps.append((previous + 1, current - 1))
        previous = current
    return gaps


def format_catalog_gaps(gaps: list[tuple[int, int]]) -> str:
    return "、".join(
        f"第{start}章" if start == end else f"第{start}-{end}章"
        for start, end in gaps
    )


def filter_unresolved_gaps(
    gaps: list[tuple[int, int]],
    available_numbers: set[int],
) -> list[tuple[int, int]]:
    unresolved: list[tuple[int, int]] = []
    for start, end in gaps:
        range_start: int | None = None
        for number in range(start, end + 2):
            is_missing = number <= end and number not in available_numbers
            if is_missing and range_start is None:
                range_start = number
            elif not is_missing and range_start is not None:
                unresolved.append((range_start, number - 1))
                range_start = None
    return unresolved


def is_missing_content(text: str) -> bool:
    # 限制为短文本，避免误伤正文中恰好提到“内容暂缺”的正常章节。
    compact = re.sub(r"\s+", "", text)
    return len(compact) <= 200 and any(
        marker in compact for marker in MISSING_CONTENT_MARKERS
    )


def clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def normalized_label(value: str) -> str:
    return re.sub(r"[\W_]+", "", value, flags=re.UNICODE)


def is_generic_link_title(value: str) -> bool:
    return normalized_label(value) in GENERIC_LINK_TITLES


def safe_filename(value: str, max_length: int = 90) -> str:
    value = INVALID_FILENAME_CHARS.sub("_", value).strip(" .")
    if not value:
        value = "未命名"
    if value.upper() in WINDOWS_RESERVED_NAMES:
        value = "_" + value
    return value[:max_length].rstrip(" .") or "未命名"


def chapter_filename_title(title: str) -> str:
    """去掉目录链接文字自带的前置序号，文件名统一使用合并后的目录位置。"""
    match = CHAPTER_NUMBER_PATTERN.search(title)
    if match and title[:match.start()].strip().isdigit():
        return title[match.start():].strip()
    return re.sub(r"^\s*\d+\s+(?=番外)", "", title).strip()


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    temporary.replace(path)


def move_chapter_file(output: Path, current: str, desired: str) -> str:
    """迁移旧版文件名；遇到同名不同文件时保留原位置，避免覆盖正文。"""
    if current == desired:
        return current
    source = output / current
    destination = output / desired
    if not source.is_file():
        return current
    if destination.exists():
        print(f"    文件名目标已存在，保留原文件：{source.name}")
        return current
    destination.parent.mkdir(parents=True, exist_ok=True)
    source.replace(destination)
    print(f"    调整文件位置：{source.name} -> {destination.name}")
    return desired


def normalize_url(url: str, base: str) -> str:
    return urldefrag(urljoin(base, url))[0]


class SiteClient:
    """统一处理请求限速、编码、超时和重试。"""

    def __init__(self, delay: float, timeout: float, retries: int) -> None:
        self.delay = delay
        self.timeout = timeout
        self.retries = retries
        self.last_request_at = 0.0
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9",
        })

    def fetch(self, url: str, referer: str = SITE_ROOT) -> str:
        last_error: Exception | None = None
        for attempt in range(1, self.retries + 1):
            elapsed = time.monotonic() - self.last_request_at
            if elapsed < self.delay:
                time.sleep(self.delay - elapsed)
            try:
                response = self.session.get(
                    url,
                    timeout=(10, self.timeout),
                    headers={"Referer": referer},
                )
                self.last_request_at = time.monotonic()
                response.raise_for_status()
                if not response.encoding or response.encoding.lower() == "iso-8859-1":
                    response.encoding = response.apparent_encoding or "utf-8"
                return response.text
            except requests.RequestException as exc:
                self.last_request_at = time.monotonic()
                last_error = exc
                if attempt < self.retries:
                    wait = min(2 ** (attempt - 1), 10)
                    print(
                        f"    请求失败（第 {attempt}/{self.retries} 次）：{exc}\n"
                        f"    {wait} 秒后重试……",
                        flush=True,
                    )
                    time.sleep(wait)
        raise RuntimeError(f"请求失败：{url}\n{last_error}")


class SiteCatalog:
    def __init__(self, client: SiteClient) -> None:
        self.client = client

    @staticmethod
    def page_url(page: int, keyword: str) -> str:
        if keyword:
            return SEARCH_URL + "?" + urlencode({"searchkey": keyword, "page": page})
        return CATALOG_URL + "?" + urlencode({
            "genre": 0,
            "status": "all",
            "length": "all",
            "order": "update",
            "page": page,
        })

    def get_page(self, page: int, keyword: str = "") -> tuple[list[Book], int]:
        url = self.page_url(page, keyword)
        soup = BeautifulSoup(self.client.fetch(url), "html.parser")
        candidates: dict[str, dict[str, Any]] = {}

        for anchor in soup.select("a[href]"):
            book_url = normalize_url(anchor["href"], url)
            match = BOOK_PATH.match(urlparse(book_url).path)
            if not match:
                continue
            text = clean_text(anchor.get_text(" ", strip=True))
            classes = set(anchor.get("class", []))
            is_cover = bool(classes & {"bl-cover", "ed-cover"})
            is_action = normalized_label(text) in GENERIC_BOOK_TITLES
            current = candidates.setdefault(
                book_url,
                {"title": "", "book_id": match.group(1)},
            )
            if text and not is_action and (not current["title"] or not is_cover):
                current["title"] = text

        books = [
            Book(data["title"] or f"小说_{data['book_id']}", book_url)
            for book_url, data in candidates.items()
        ]
        last_page = 1
        for anchor in soup.select("a[href]"):
            linked_url = normalize_url(anchor["href"], url)
            if urlparse(linked_url).path not in {"/list/", "/search/"}:
                continue
            for value in parse_qs(urlparse(linked_url).query).get("page", []):
                if value.isdigit():
                    last_page = max(last_page, int(value))
        return books, last_page


def choose_novel(client: SiteClient) -> str | None:
    """交互式浏览全站书库；返回小说目录 URL。"""
    catalog = SiteCatalog(client)
    page = 1
    keyword = ""
    while True:
        try:
            books, last_page = catalog.get_page(page, keyword)
        except RuntimeError as exc:
            print(f"书库读取失败：{exc}")
            try:
                command = input("输入 R 重试，或 Q 退出：").strip().lower()
            except (EOFError, KeyboardInterrupt):
                return None
            if command == "r":
                continue
            return None

        scope = f"搜索：{keyword}" if keyword else "全部小说"
        print(f"\n====== {scope}｜第 {page}/{last_page} 页 ======")
        if not books:
            print("本页没有找到小说。")
        for number, book in enumerate(books, start=1):
            print(f"{number:>2}. {book.title}")
        print("[N]下一页 [P]上一页 [J]跳页 [S]搜索 [A]全部小说 [Q]退出")
        print("也可以直接粘贴小说目录页地址。")
        try:
            choice = input("请选择小说编号或命令：").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None

        if choice.isdigit():
            selected = int(choice)
            if 1 <= selected <= len(books):
                return books[selected - 1].url
            print("编号超出范围。")
        elif choice.lower() == "n":
            if page < last_page:
                page += 1
            else:
                print("已经是最后一页。")
        elif choice.lower() == "p":
            page = max(1, page - 1)
        elif choice.lower() == "j":
            try:
                requested = int(input(f"输入页码（1-{last_page}）：").strip())
            except (ValueError, EOFError, KeyboardInterrupt):
                print("页码无效。")
                continue
            if 1 <= requested <= last_page:
                page = requested
            else:
                print("页码超出范围。")
        elif choice.lower() == "s":
            try:
                keyword = input("输入小说名称或关键词：").strip()
            except (EOFError, KeyboardInterrupt):
                return None
            page = 1
        elif choice.lower() == "a":
            keyword = ""
            page = 1
        elif choice.lower() == "q":
            return None
        elif choice.startswith(("https://", "http://")):
            return choice
        else:
            print("无法识别输入，请重试。")


class NovelDownloader:
    def __init__(
        self,
        book_url: str,
        client: SiteClient,
        output: Path | None,
        force: bool,
    ) -> None:
        self.book_url = urldefrag(book_url)[0]
        self.client = client
        self.requested_output = output
        self.force = force
        match = BOOK_PATH.search(urlparse(self.book_url).path)
        if not match:
            raise ValueError(
                "目录地址应类似：https://www.banshanren.org/banshan/1894.html"
            )
        self.book_id = match.group(1)
        self.chapter_path = re.compile(
            rf"^/banshan/{self.book_id}/\d+\.html/?$"
        )
        self.index_path = re.compile(
            rf"^/index/{self.book_id}/(?:\d+/)?$"
        )

    @staticmethod
    def get_book_title(soup: BeautifulSoup) -> str:
        for selector in ("h1", ".book-title", ".read-book-title"):
            element = soup.select_one(selector)
            if element and clean_text(element.get_text(" ", strip=True)):
                return clean_text(element.get_text(" ", strip=True))
        if soup.title:
            title = clean_text(soup.title.get_text())
            return re.split(r"[-_—–]", title, maxsplit=1)[0].strip()
        raise RuntimeError("无法从目录页识别书名。")

    def discover(self) -> tuple[str, list[Chapter]]:
        print(f"读取目录：{self.book_url}", flush=True)
        book_html = self.client.fetch(self.book_url, self.book_url)
        book_soup = BeautifulSoup(book_html, "html.parser")
        title = self.get_book_title(book_soup)

        index_urls: list[str] = []
        for anchor in book_soup.select("a[href]"):
            url = normalize_url(anchor["href"], self.book_url)
            if self.index_path.match(urlparse(url).path) and url not in index_urls:
                index_urls.append(url)

        pending = index_urls[:1] if index_urls else [self.book_url]
        visited: set[str] = set()
        found: dict[str, str] = {}

        while pending:
            page_url = pending.pop(0)
            if page_url in visited:
                continue
            visited.add(page_url)
            soup = book_soup if page_url == self.book_url else BeautifulSoup(
                self.client.fetch(page_url, self.book_url), "html.parser"
            )
            for anchor in soup.select("a[href]"):
                url = normalize_url(anchor["href"], page_url)
                path = urlparse(url).path
                text = clean_text(anchor.get_text(" ", strip=True))
                if self.chapter_path.match(path):
                    old_title = found.get(url, "")
                    if (
                        not old_title
                        or is_generic_link_title(old_title)
                        and not is_generic_link_title(text)
                    ):
                        found[url] = text
                elif self.index_path.match(path):
                    if url not in visited and url not in pending:
                        pending.append(url)

        chapters = [
            Chapter(
                parse_chapter_number(chapter_title) or position,
                chapter_title or f"第{position}章",
                url,
                self.book_url,
            )
            for position, (url, chapter_title) in enumerate(found.items(), start=1)
        ]
        if not chapters:
            raise RuntimeError("目录中没有找到章节链接，网站结构可能已经变化。")
        return title, chapters

    def discover_same_title_sources(
        self,
        book_title: str,
    ) -> list[tuple[str, list[Chapter]]]:
        """查找同站完全同名的小说，用于互补缺章和暂缺正文。"""
        print("检查同站同名书源……", flush=True)
        catalog = SiteCatalog(self.client)
        wanted_title = normalized_label(book_title)
        matches: dict[str, Book] = {}
        page = 1
        last_page = 1
        while page <= last_page and page <= 10:
            try:
                books, last_page = catalog.get_page(page, book_title)
            except RuntimeError as exc:
                print(f"同名书源搜索失败，将继续使用当前书源：{exc}")
                break
            for book in books:
                if (
                    normalized_label(book.title) == wanted_title
                    and book.url != self.book_url
                ):
                    matches[book.url] = book
            page += 1

        alternatives: list[tuple[str, list[Chapter]]] = []
        for book in matches.values():
            alternate = NovelDownloader(
                book_url=book.url,
                client=self.client,
                output=None,
                force=self.force,
            )
            try:
                alternate_title, chapters = alternate.discover()
            except RuntimeError as exc:
                print(f"同名书源目录读取失败，已跳过：{book.url}\n{exc}")
                continue
            if normalized_label(alternate_title) != wanted_title:
                continue
            alternatives.append((book.url, chapters))
            print(f"找到同名书源：{book.url}（{len(chapters)} 章）")
        if not alternatives:
            print("没有找到可用的同名书源。")
        return alternatives

    @staticmethod
    def combine_sources(
        primary: list[Chapter],
        alternatives: list[tuple[str, list[Chapter]]],
    ) -> tuple[list[Chapter], dict[str, list[Chapter]]]:
        """以章节目录 URL 为唯一键，避免番外位置与正式章节号冲突。"""
        candidates: dict[str, list[Chapter]] = {
            chapter.url: [chapter] for chapter in primary
        }
        number_to_key: dict[int, str] = {}
        for chapter in primary:
            number = parse_chapter_number(chapter.title)
            if number is not None:
                number_to_key.setdefault(number, chapter.url)

        chapters = primary[:]
        for _, source_chapters in alternatives:
            for chapter in source_chapters:
                # 无明确章节号的番外等不能可靠跨书源对应，不自动替换。
                number = parse_chapter_number(chapter.title)
                if number is None:
                    continue
                key = number_to_key.get(number)
                if key is not None:
                    bucket = candidates[key]
                    if all(existing.url != chapter.url for existing in bucket):
                        bucket.append(chapter)
                    continue

                # 主书源没有的章节号，以备用章节自己的 URL 建一个新目录项。
                key = chapter.url
                candidates[key] = [chapter]
                number_to_key[number] = key
                insert_at = len(chapters)
                for index, existing in enumerate(chapters):
                    if (
                        parse_chapter_number(existing.title) is not None
                        and existing.number > number
                    ):
                        insert_at = index
                        break
                chapters.insert(insert_at, chapter)
        return chapters, candidates

    @staticmethod
    def is_same_chapter_page(chapter_url: str, candidate_url: str) -> bool:
        chapter_path = urlparse(chapter_url).path
        if not chapter_path.endswith(".html"):
            return False
        stem = re.escape(chapter_path[:-5])
        return re.fullmatch(
            rf"{stem}(?:_\d+)?\.html/?$",
            urlparse(candidate_url).path,
        ) is not None

    def parse_chapter_page(
        self,
        html: str,
        page_url: str,
        chapter_url: str,
        fallback_title: str,
    ) -> tuple[str, str, str | None]:
        soup = BeautifulSoup(html, "html.parser")
        heading = (
            soup.select_one(".read-chapter-heading h1")
            or soup.select_one("article h1")
            or soup.select_one("h1")
        )
        title = clean_text(heading.get_text(" ", strip=True)) if heading else fallback_title
        title = title or fallback_title

        container = soup.select_one("#rtext")
        if container is None:
            raise RuntimeError("未找到正文容器 #rtext，可能需要改用浏览器渲染方案。")
        for unwanted in container.select("script, style, iframe, noscript"):
            unwanted.decompose()

        paragraphs = [
            clean_text(paragraph.get_text("", strip=True))
            for paragraph in container.find_all("p")
        ]
        paragraphs = [paragraph for paragraph in paragraphs if paragraph]
        if paragraphs:
            body = "\n\n".join(paragraphs)
        else:
            lines = [clean_text(line) for line in container.get_text("\n").splitlines()]
            body = "\n\n".join(line for line in lines if line)
        if not body:
            raise RuntimeError(f"正文为空：{page_url}")
        if is_missing_content(body):
            raise MissingContentError(
                f"网站显示“本章内容暂缺，请联系管理员”：{page_url}"
            )

        next_url: str | None = None
        next_anchor = soup.select_one("#linkNext[href]")
        if next_anchor:
            candidate = normalize_url(next_anchor["href"], page_url)
            if self.is_same_chapter_page(chapter_url, candidate):
                next_url = candidate
        return title, body, next_url

    def download_chapter(self, chapter: Chapter) -> tuple[str, str, int]:
        page_url: str | None = chapter.url
        visited: set[str] = set()
        parts: list[str] = []
        title = chapter.title

        while page_url:
            if page_url in visited:
                raise RuntimeError(f"章节分页出现循环：{page_url}")
            visited.add(page_url)
            html = self.client.fetch(page_url, chapter.source_url or self.book_url)
            page_title, body, next_url = self.parse_chapter_page(
                html, page_url, chapter.url, chapter.title
            )
            if len(visited) == 1:
                title = page_title
            parts.append(body)
            page_url = next_url

        body = "\n\n".join(parts)
        return title, body, len(parts)

    def load_progress(self, path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(f"进度文件不可读，将重新记录：{exc}")
            return {}
        if data.get("book_url") != self.book_url:
            return {}
        return data

    def default_output(self, book_title: str) -> Path:
        base = SCRIPT_DIR / safe_filename(book_title)
        if not base.exists():
            return base
        progress_path = base / "progress.json"
        if progress_path.exists():
            try:
                data = json.loads(progress_path.read_text(encoding="utf-8"))
                if data.get("book_url") == self.book_url:
                    return base
            except (OSError, json.JSONDecodeError):
                pass
        elif not any(base.iterdir()):
            return base
        return SCRIPT_DIR / f"{safe_filename(book_title)}_{self.book_id}"

    @staticmethod
    def merge(
        output: Path,
        book_title: str,
        book_url: str,
        chapters: list[Chapter],
        progress: dict[str, Any],
        chapter_candidates: dict[str, list[Chapter]] | None = None,
    ) -> int:
        records = progress.get("chapters", {})
        parts = [f"{book_title}\n来源：{book_url}\n"]
        merged_count = 0
        for chapter in chapters:
            candidates = (
                chapter_candidates.get(chapter.url, [chapter])
                if chapter_candidates is not None
                else [chapter]
            )
            for candidate in candidates:
                record = records.get(candidate.url, {})
                relative_file = record.get("file")
                if not relative_file:
                    continue
                path = output / relative_file
                if record.get("status") == "done" and path.is_file():
                    content = path.read_text(encoding="utf-8")
                    if is_missing_content(content):
                        continue
                    parts.append(content)
                    merged_count += 1
                    break
        if merged_count:
            atomic_write_text(
                output / f"{safe_filename(book_title)}.txt",
                "\n\n\n".join(parts) + "\n",
            )
        return merged_count

    def run(self, limit: int | None) -> int:
        book_title, primary_chapters = self.discover()
        catalog_gaps = find_catalog_gaps(primary_chapters)
        total_discovered = len(primary_chapters)
        alternatives = self.discover_same_title_sources(book_title)
        chapters, chapter_candidates = self.combine_sources(
            primary_chapters, alternatives
        )
        total_combined = len(chapters)
        available_numbers = {
            number
            for chapter in chapters
            if (number := parse_chapter_number(chapter.title)) is not None
        }
        unresolved_gaps = filter_unresolved_gaps(catalog_gaps, available_numbers)
        if limit is not None:
            chapters = chapters[:limit]
        output = self.requested_output or self.default_output(book_title)
        chapter_dir = output / "chapters"
        chapter_dir.mkdir(parents=True, exist_ok=True)
        progress_path = output / "progress.json"
        progress = self.load_progress(progress_path)
        progress.update({
            "book_url": self.book_url,
            "book_title": book_title,
            "alternate_book_urls": [url for url, _ in alternatives],
            "total_discovered": total_discovered,
            "total_combined": total_combined,
            "total_selected": len(chapters),
            "catalog_missing_ranges": [
                {"start": start, "end": end} for start, end in catalog_gaps
            ],
            "unresolved_catalog_ranges": [
                {"start": start, "end": end} for start, end in unresolved_gaps
            ],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        records = progress.setdefault("chapters", {})

        print(f"书名：{book_title}")
        print(
            f"主书源目录共：{total_discovered} 章；"
            f"合并同名书源后：{total_combined} 章；本次处理：{len(chapters)} 章"
        )
        if catalog_gaps:
            print(
                f"[警告]主书源目录缺章：{format_catalog_gaps(catalog_gaps)}"
                "（根据章节标题编号检测）"
            )
            if unresolved_gaps:
                print(f"[警告]同名书源仍未能补齐：{format_catalog_gaps(unresolved_gaps)}")
            else:
                print("同名书源已覆盖这些缺章，将自动补齐。")
        print(f"保存位置：{output}", flush=True)

        downloaded = skipped = failed = missing = 0
        missing_titles: list[str] = []
        interrupted = False
        try:
            for position, chapter in enumerate(chapters, start=1):
                candidates = chapter_candidates.get(chapter.url, [chapter])
                display_title = chapter_filename_title(chapter.title)
                desired_relative = str(
                    Path("chapters")
                    / f"{position:04d}_{safe_filename(display_title)}.txt"
                )
                relative_file = ""
                for candidate in candidates:
                    candidate_record = records.get(candidate.url, {})
                    if candidate_record.get("file"):
                        relative_file = candidate_record["file"]
                        break
                if not relative_file:
                    relative_file = desired_relative

                if not self.force:
                    completed_record: dict[str, Any] | None = None
                    for candidate in candidates:
                        record = records.get(candidate.url, {})
                        candidate_path = output / (record.get("file") or relative_file)
                        if (
                            record.get("status") == "done"
                            and record.get("pages", 0) >= 1
                            and candidate_path.is_file()
                            and candidate_path.stat().st_size > 0
                            and not is_missing_content(
                                candidate_path.read_text(encoding="utf-8")
                            )
                        ):
                            completed_record = record
                            break
                    if completed_record is not None:
                        relative_file = move_chapter_file(
                            output, completed_record["file"], desired_relative
                        )
                        for candidate in candidates:
                            record = records.get(candidate.url)
                            if record is not None:
                                record["number"] = chapter.number
                                record["position"] = position
                                record["file"] = relative_file
                        skipped += 1
                        print(f"[{position}/{len(chapters)}] 跳过：{display_title}")
                        continue

                relative_file = desired_relative
                path = output / relative_file
                print(f"[{position}/{len(chapters)}] 下载：{display_title}", flush=True)
                outcomes: list[str] = []
                succeeded = False
                for candidate_index, candidate in enumerate(candidates):
                    if candidate_index:
                        print(f"    尝试同名书源：{candidate.source_url or candidate.url}")
                    try:
                        actual_title, body, page_count = self.download_chapter(candidate)
                        atomic_write_text(path, f"{actual_title}\n\n{body}\n")
                    except MissingContentError as exc:
                        outcomes.append("missing")
                        records[candidate.url] = {
                            "number": chapter.number,
                            "position": position,
                            "title": chapter.title,
                            "file": relative_file,
                            "status": "missing",
                            "source_url": candidate.source_url,
                            "error": str(exc),
                        }
                        print(f"    [警告]内容暂缺：{exc}", flush=True)
                    except (RuntimeError, OSError) as exc:
                        outcomes.append("failed")
                        records[candidate.url] = {
                            "number": chapter.number,
                            "position": position,
                            "title": chapter.title,
                            "file": relative_file,
                            "status": "failed",
                            "source_url": candidate.source_url,
                            "error": str(exc),
                        }
                        print(f"    失败：{exc}", flush=True)
                    else:
                        downloaded += 1
                        succeeded = True
                        records[candidate.url] = {
                            "number": chapter.number,
                            "position": position,
                            "title": actual_title,
                            "file": relative_file,
                            "status": "done",
                            "source_url": candidate.source_url,
                            "characters": len(body),
                            "pages": page_count,
                        }
                        print(f"    完成：{page_count} 页，{len(body)} 字")
                        break

                if not succeeded:
                    if outcomes and all(outcome == "missing" for outcome in outcomes):
                        missing += 1
                        missing_titles.append(chapter.title)
                    else:
                        failed += 1
                progress["updated_at"] = datetime.now(timezone.utc).isoformat()
                atomic_write_text(
                    progress_path,
                    json.dumps(progress, ensure_ascii=False, indent=2) + "\n",
                )
        except KeyboardInterrupt:
            interrupted = True
            print("\n已中断，正在保留下载进度……")
        finally:
            progress["updated_at"] = datetime.now(timezone.utc).isoformat()
            atomic_write_text(
                progress_path,
                json.dumps(progress, ensure_ascii=False, indent=2) + "\n",
            )
            merged = self.merge(
                output,
                book_title,
                self.book_url,
                chapters,
                progress,
                chapter_candidates,
            )

        print(
            f"\n处理结束：新下载 {downloaded} 章，跳过 {skipped} 章，"
            f"失败 {failed} 章，内容暂缺 {missing} 章；已合并 {merged} 章。"
        )
        if unresolved_gaps:
            print(f"[警告]所有同名书源仍缺少：{format_catalog_gaps(unresolved_gaps)}。")
        elif catalog_gaps:
            print("主书源的目录缺章已由同名书源补齐。")
        if missing_titles:
            print("[警告]以下章节在所有同名书源中均正文暂缺：" + "、".join(missing_titles))
        if failed or missing or unresolved_gaps:
            print("失败、暂缺及目录缺章记录见 progress.json；重新运行可从断点继续。")
        if interrupted:
            return 130
        return 1 if failed or missing or unresolved_gaps else 0


def nonnegative_float(value: str) -> float:
    number = float(value)
    if number < 0:
        raise argparse.ArgumentTypeError("不能小于 0")
    return number


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("必须大于等于 1")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(
        description="全站选书、同名书源自动补齐、章节分页、TXT 合并和断点续传。"
    )
    parser.add_argument("url", nargs="?", help="小说目录页地址；不填则进入交互式选书")
    parser.add_argument("--output", type=Path, help="输出目录（默认：脚本目录下的书名文件夹）")
    parser.add_argument("--delay", type=nonnegative_float, default=1.0, help="请求间隔秒数，默认 1")
    parser.add_argument("--timeout", type=nonnegative_float, default=30.0, help="读取超时秒数，默认 30")
    parser.add_argument("--retries", type=positive_int, default=3, help="每页最大请求次数，默认 3")
    parser.add_argument("--limit", type=positive_int, help="只处理前 N 章，用于测试")
    parser.add_argument("--force", action="store_true", help="忽略进度并重新下载")
    args = parser.parse_args()
    if args.timeout == 0:
        parser.error("--timeout 必须大于 0")

    try:
        client = SiteClient(args.delay, args.timeout, args.retries)
        book_url = args.url or choose_novel(client)
        if not book_url:
            print("已取消，未下载任何小说。")
            return 0
        downloader = NovelDownloader(
            book_url=book_url,
            client=client,
            output=args.output,
            force=args.force,
        )
        return downloader.run(args.limit)
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已取消。")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
