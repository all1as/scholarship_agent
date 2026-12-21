"""Живая загрузка страниц: свой fetch с честным User-Agent и robots.txt → trafilatura (PDF — pypdf);
заглушка, 403 или JS-оболочка → Tavily Extract; ничего не вышло → типизированная ошибка. Обход защиты от ботов
и подмена User-Agent не делаются (ADR-006)."""
from __future__ import annotations

import hashlib
import io
import os
import re
import time
from dataclasses import dataclass
from datetime import date
from urllib.parse import urldefrag, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx
import trafilatura

from ..core import Context
from ..tools import CONTRACTS, STUB_MARKERS, Page, ToolError, Toolbox

BOT_UA = "ScholarshipNotebookBot/0.2 (student project; +https://github.com/all1as/scholarship_agent)"
MIN_CHARS = 300
SUB_RANKS = [
    (3, r"deadline|key[-_ ]?dates|timeline|important[-_ ]dates|dates|calendar|termin|frist"),
    (2, r"how[-_ ]to[-_ ]apply|apply|application|bewerbung|call[-_ ]for|regulation"),
    (1, r"eligib|who[-_ ]can[-_ ]apply|criteria|requirements|voraussetzung|amount|value|benefit"),
]
SUB_SKIP = r"login|logout|portal\.|/news/|/events?/|facebook|twitter|linkedin|instagram|youtube|mailto:|\.(jpg|png|zip|docx?)$"


@dataclass
class Fetched:
    url: str
    text: str
    source: str              # own_fetch | tavily_extract
    html: str = ""           # для поиска подстраниц (только свой fetch)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()


def is_stub(text: str) -> bool:
    return len(text) < 200 or (len(text) < 3000 and bool(STUB_MARKERS.search(text)))


class LiveFetcher:
    def __init__(self, tavily=None, timeout: float = 20.0):
        self.http = httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": BOT_UA})
        self.tavily = tavily
        self.robots: dict[str, RobotFileParser] = {}
        self.extract_calls = 0

    def allowed(self, url: str) -> bool:
        p = urlparse(url)
        base = f"{p.scheme}://{p.netloc}"
        if base not in self.robots:
            rp = RobotFileParser()
            try:
                r = self.http.get(f"{base}/robots.txt", timeout=10)
                rp.parse(r.text.splitlines() if r.status_code < 400 else [])
            except httpx.HTTPError:
                rp.parse([])
            self.robots[base] = rp
        return self.robots[base].can_fetch(BOT_UA, url)

    def own(self, url: str) -> tuple[Fetched | None, str]:
        """(страница, код ошибки). Код из контракта fetch: http_403, http_5xx, timeout, not_found, stub_page."""
        if not self.allowed(url):
            return None, "http_403"                 # robots.txt запрещает — как блокировка, идём запасным путём
        try:
            r = self.http.get(url)
        except httpx.TimeoutException:
            return None, "timeout"
        except httpx.HTTPError:
            return None, "http_5xx"
        if r.status_code in (401, 403, 429):
            return None, "http_403"
        if r.status_code == 404 or r.status_code == 410:
            return None, "not_found"
        if r.status_code >= 400:
            return None, "http_5xx"
        ctype = r.headers.get("content-type", "")
        if "pdf" in ctype or url.lower().endswith(".pdf"):
            from pypdf import PdfReader
            try:
                text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(r.content)).pages)
            except Exception:
                text = ""
            html = ""
        else:
            html = r.text
            text = trafilatura.extract(html, include_tables=True, favor_recall=True) or ""
        if is_stub(text):
            return None, "stub_page"
        return Fetched(str(r.url), text, "own_fetch", html), ""

    def alt(self, url: str) -> tuple[Fetched | None, str]:
        if self.tavily is None:
            return None, "http_403"
        self.extract_calls += 1
        try:
            res = self.tavily.extract([url])
        except Exception as exc:
            return None, "timeout" if "timeout" in type(exc).__name__.lower() else "http_403"
        text = (res.get("results") or [{}])[0].get("raw_content") or ""
        if is_stub(text):
            return None, "stub_page"
        return Fetched(url, text, "tavily_extract"), ""

    def get(self, url: str) -> tuple[Fetched | None, list[str]]:
        """Свой fetch (5xx/timeout — 1 ретрай), затем Tavily Extract. Возвращает страницу и коды всех сбоев по пути."""
        errors = []
        for attempt in range(2):
            page, code = self.own(url)
            if page:
                return page, errors
            errors.append(f"fetch:{code}")
            if code not in ("http_5xx", "timeout"):
                break
            time.sleep(1)
        if errors and errors[-1] == "fetch:not_found":
            return None, errors
        page, code = self.alt(url)
        if page:
            return page, errors
        errors.append(f"fetch_alt:{code}")
        return None, errors

    def subpages(self, page: Fetched, limit: int = 2) -> list[str]:
        """Подстраницы того же сайта с датами и условиями (обход на 1 уровень), как в eval/scripts/discover_subpages.py."""
        if not page.html:
            links = [(u, t) for t, u in re.findall(r"\[([^\]]{0,120})\]\((https?://[^)\s]+)\)", page.text)]
        else:
            links = [(urljoin(page.url, h), re.sub(r"<[^>]+>", " ", t)) for h, t in
                     re.findall(r"<a[^>]+href=[\"']([^\"'#]+)[\"'][^>]*>(.*?)</a>", page.html, re.S | re.I)]
        root = lambda u: ".".join(urlparse(u).netloc.lower().split(".")[-2:])
        cand: dict[str, int] = {}
        for url, text in links:
            url = urldefrag(url)[0].rstrip("/")
            if not url.startswith("http") or root(url) != root(page.url) or re.search(SUB_SKIP, url, re.I):
                continue
            if url == page.url.rstrip("/"):
                continue
            s = f"{url} {text}".lower()
            score = max((r for r, pat in SUB_RANKS if re.search(pat, s)), default=0)
            if score:
                cand[url] = max(score, cand.get(url, 0))
        return sorted(cand, key=lambda u: -cand[u])[:limit]


class LiveToolbox(Toolbox):
    """Те же list_pages / fetch / guard, что у офлайн-Toolbox, но страницы загружаются вживую.
    pages: {scholarship_id: [url, ...]} — основная страница первой. Учёт, лимиты и трейс — из Toolbox."""

    def __init__(self, ctx_getter, fetcher: LiveFetcher, pages: dict[str, list[str]], limits: dict[str, int] | None = None):
        super().__init__(ctx_getter, limits=limits)
        self.fetcher, self.pages = fetcher, pages
        self.loaded: dict[str, Fetched] = {}

    def list_pages(self, scholarship_id: str) -> list[str]:
        ctx = self._enter("list_pages", scholarship_id)
        urls = self.pages.get(scholarship_id) or []
        if not urls:
            raise ToolError("list_pages", "not_found", scholarship_id)
        ctx.log("tool_ok", tool="list_pages", n=len(urls))
        return [f"{scholarship_id}/{i}" for i in range(1, len(urls) + 1)]

    def fetch(self, page: str) -> Page:
        ctx: Context = self._enter("fetch", page)
        sid, n = page.rsplit("/", 1)
        url = self.pages[sid][int(n) - 1]
        got, errors = self.fetcher.get(url)
        for e in errors:
            ctx.log("tool_error", tool=e.split(":")[0], arg=page, code=e.split(":")[1])
        if not got:
            code = errors[-1].split(":")[1] if errors else "not_found"
            raise ToolError("fetch", code if code in CONTRACTS["fetch"].errors else "http_403", page)
        self.loaded[page] = got
        ctx.log("tool_ok", tool="fetch", page=page, chars=len(got.text), source=got.source)
        return Page(page, got.url, got.text, got.sha256, date.today().isoformat())


def tavily_client():
    key = os.getenv("TAVILY_API_KEY")
    if not key:
        return None
    from tavily import TavilyClient
    return TavilyClient(key)
