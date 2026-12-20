"""Перепроверка базы бота вживую (путь перепроверки, раздел 4; M11; допущение «~15 % страниц меняется за месяц»).

Фаза 1 (без модели): заново скачать все страницы базы, сравнить хэш нормализованного текста со снимком L0 от 25.10.2026.
    uv run python -m harness.live.refresh fetch        → data/live/<дата>/pages, report.json
Фаза 2 (платная, только изменившиеся стипендии): переизвлечь факты итоговой моделью и обновить базу бота.
    uv run python -m harness.live.refresh extract      → data/bot_base.json (+ копия прежней), report.json
Страница не изменилась → её факты подтверждены на сегодня (checked_at = дата перепроверки), модель не вызывается.
Страница недоступна → прежние факты остаются со старой датой проверки (свежесть не подделывается)."""
from __future__ import annotations

import csv
import json
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from ..core import Budget, Context, Meter, Task
from ..tools import PAGES, ROOT, norm
from .fetch import Fetched, LiveFetcher, LiveToolbox, tavily_client

BASE = ROOT / "data" / "bot_base.json"
OUT = ROOT / "data" / "live"


def snapshot_urls() -> dict[str, list[dict]]:
    with open(PAGES / "manifest.csv", encoding="utf-8-sig") as f:
        rows = [r for r in csv.DictReader(f) if r["n"].isdigit()]
    out: dict[str, list[dict]] = {}
    for r in sorted(rows, key=lambda r: int(r["n"])):
        out.setdefault(r["id"], []).append(r)
    return out


def _same(old_path: Path, new_text: str) -> bool:
    return old_path.exists() and norm(old_path.read_text(encoding="utf-8")) == norm(new_text)


def fetch_all(day: str) -> dict:
    load_dotenv(ROOT / ".env")
    base = json.loads(BASE.read_text(encoding="utf-8"))["scholarships"]
    urls = snapshot_urls()
    fetcher = LiveFetcher(tavily_client())
    dest = OUT / day / "pages"
    jobs = [(sid, r) for sid in base for r in urls.get(sid, [])]

    def one(job):
        sid, r = job
        got, errors = fetcher.get(r["url"])
        row = {"id": sid, "n": int(r["n"]), "url": r["url"], "old_source": r["source"], "errors": errors}
        if not got:
            row["status"] = "unavailable"
            return row
        (dest / sid).mkdir(parents=True, exist_ok=True)
        (dest / sid / f"{r['n']}.txt").write_text(got.text, encoding="utf-8")
        row.update(status="unchanged" if _same(PAGES / sid / f"{r['n']}.txt", got.text) else "changed",
                   source=got.source, chars=len(got.text), sha256=got.sha256)
        return row

    with ThreadPoolExecutor(max_workers=6) as pool:
        rows = list(pool.map(one, jobs))
    by_sid: dict[str, list[dict]] = {}
    for r in rows:
        by_sid.setdefault(r["id"], []).append(r)
    pages = {s: sum(r["status"] == s for r in rows) for s in ("unchanged", "changed", "unavailable")}
    sch = {"any_changed": sum(any(r["status"] == "changed" for r in v) for v in by_sid.values()),
           "all_unchanged": sum(all(r["status"] == "unchanged" for r in v) for v in by_sid.values()),
           "any_unavailable": sum(any(r["status"] == "unavailable" for r in v) for v in by_sid.values())}
    report = {"day": day, "snapshot_day": "2026-10-25", "pages_total": len(rows), "pages": pages, "scholarships": sch,
              "tavily_extract_calls": fetcher.extract_calls,
              "sources": {s: sum(r.get("source") == s for r in rows) for s in ("own_fetch", "tavily_extract")},
              "rows": rows}
    (OUT / day).mkdir(parents=True, exist_ok=True)
    (OUT / day / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return report


def extract_changed(day: str, model: str = "gpt-6.1-terra", workers: int = 5) -> dict:
    """Переизвлечь стипендии, у которых изменилась хотя бы одна страница; у остальных обновить дату проверки."""
    load_dotenv(ROOT / ".env")
    from ..systems.llm_extract import LLMExtract

    report = json.loads((OUT / day / "report.json").read_text(encoding="utf-8"))
    base_doc = json.loads(BASE.read_text(encoding="utf-8"))
    base = base_doc["scholarships"]
    by_sid: dict[str, list[dict]] = {}
    for r in report["rows"]:
        by_sid.setdefault(r["id"], []).append(r)
    changed = sorted(s for s, v in by_sid.items() if any(r["status"] == "changed" for r in v))
    unchanged = sorted(s for s, v in by_sid.items() if all(r["status"] == "unchanged" for r in v))
    llm = LLMExtract(model=model)
    cache = {r["url"]: Fetched(r["url"], (OUT / day / "pages" / r["id"] / f"{r['n']}.txt").read_text(encoding="utf-8"), r["source"])
             for r in report["rows"] if r["status"] != "unavailable"}

    class CachedFetcher:
        extract_calls = 0

        def get(self, url):
            return (cache[url], []) if url in cache else (None, ["fetch:not_found"])

    def one(sid):
        urls = [r["url"] for r in sorted(by_sid[sid], key=lambda r: r["n"])]
        holder = {}
        meter = Meter(Budget(max_steps=8, max_cost_usd=0.15))
        tools = LiveToolbox(lambda: holder["ctx"], CachedFetcher(), {sid: urls})
        holder["ctx"] = Context(tools=tools, meter=meter)
        try:
            status, out = llm.run(Task(sid, "extract", {"scholarship_id": sid, "name": base[sid]["name"]}), holder["ctx"])
        except Exception as exc:
            return sid, "error", {"error": type(exc).__name__}, meter.usage()
        return sid, status, out, meter.usage()

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(one, changed))
    cost = sum(u["cost_usd"] for *_, u in results)
    updated, failed = [], []
    for sid, status, out, _ in results:
        if status == "error" or not out.get("pages_read"):
            failed.append(sid)
            continue
        base[sid].update({k: out.get(k) for k in ("application_deadlines", "other_dates", "amount", "eligibility_rules", "pages_failed")})
        base[sid]["checked_at"] = day
        updated.append(sid)
    for sid in unchanged:                       # страница не изменилась → факты подтверждены на сегодня
        for f in base[sid].get("application_deadlines") or []:
            f["checked_at"] = day
        if base[sid].get("amount"):
            base[sid]["amount"]["checked_at"] = day
        base[sid]["checked_at"] = day
    shutil.copy(BASE, OUT / day / "bot_base.before.json")
    base_doc.update(refreshed=day, refresh_model=model)
    BASE.write_text(json.dumps(base_doc, ensure_ascii=False), encoding="utf-8")
    summary = {"changed": len(changed), "reextracted": len(updated), "failed": failed, "confirmed_unchanged": len(unchanged),
               "cost_usd": round(cost, 4)}
    report["extract"] = summary
    (OUT / day / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    return summary


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    cmd = sys.argv[1] if len(sys.argv) > 1 else "fetch"
    day = sys.argv[2] if len(sys.argv) > 2 else date.today().isoformat()
    if cmd == "fetch":
        r = fetch_all(day)
        print(json.dumps({k: r[k] for k in ("pages_total", "pages", "scholarships", "sources", "tavily_extract_calls")}, ensure_ascii=False))
    else:
        print(json.dumps(extract_changed(day), ensure_ascii=False))


if __name__ == "__main__":
    main()
