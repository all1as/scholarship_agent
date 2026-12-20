"""Живой поиск (Tavily) с типизированными исходами: «ничего не найдено» ≠ «поиск недоступен» (рецензия КТ4).
Плюс разбор доменов: агрегаторы, блоги и соцсети — только источник названий, не официальная страница (ADR-007)."""
from __future__ import annotations

import time
from urllib.parse import urlparse

from ..tools import ToolError

AGGREGATORS = (
    "scholars4dev", "scholarshipportal", "mastersportal", "studyportals", "opportunitydesk", "scholarshipsads",
    "afterschoolafrica", "scholarshipdb", "opportunitiesforafricans", "youthop", "scholarshiproar",
    "scholarship-positions", "wemakescholars", "scholarshipscorner", "scholarshiptab", "studyabroad", "topuniversities",
    "shiksha", "leverageedu", "idp.com", "collegedunia", "yocket", "reddit", "quora", "youtube", "medium.com",
    "linkedin", "facebook", "instagram", "twitter.com", "x.com", "tiktok", "wikipedia", "fastweb", "findamasters",
    "postgraduatesearch", "educations.com", "mastersavenue", "greatyop", "opportunitiescorners", "scholarshipunion",
    "worldscholarshipforum", "buddy4study", "unipage", "visasam", "habr", "vk.com", "t.me", "internationalscholarships",
    "scholarshipset", "studyinholland.co", "scholarshipsplatform", "scholarshiproar", "advance-africa",
    "studentscholarships", "scholarshipsads", "studyportal", "graduateshotline", "careerindia", "jagranjosh",
    "mladiinfo", "euraxess", "scholarshipsnet", "profellow", "cheapuniversities", "goabroad", "gooverseas",
)
SECOND_LEVEL = {"co", "ac", "gov", "edu", "org", "com", "net"}


def registered_domain(url: str) -> str:
    host = urlparse(url).netloc.lower().split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 3 and parts[-2] in SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def is_aggregator(url: str) -> bool:
    u = url.lower()
    return any(a in u for a in AGGREGATORS)


class LiveSearch:
    def __init__(self, tavily):
        self.tavily = tavily
        self.calls = 0

    def search(self, query: str, max_results: int = 8, retries: int = 1) -> list[dict]:
        """Пустой список — поиск ответил, но ничего нет. ToolError("search", code) — поиск недоступен
        (timeout / rate_limit после ретрая по контракту, catalog_error для прочих сбоев)."""
        if self.tavily is None:
            raise ToolError("search", "catalog_error", "TAVILY_API_KEY не задан")
        for attempt in range(retries + 1):
            self.calls += 1
            try:
                res = self.tavily.search(query, max_results=max_results, search_depth="basic")
                return [{"url": r["url"], "title": r.get("title", ""), "snippet": (r.get("content") or "")[:400],
                         "domain": registered_domain(r["url"]), "aggregator": is_aggregator(r["url"])}
                        for r in res.get("results", [])]
            except Exception as exc:
                name = type(exc).__name__.lower()
                code = "timeout" if "timeout" in name else "rate_limit" if ("limit" in name or "429" in str(exc)) else "catalog_error"
                if code in ("timeout", "rate_limit") and attempt < retries:
                    time.sleep(2)
                    continue
                raise ToolError("search", code, str(exc)[:200]) from None
        return []
