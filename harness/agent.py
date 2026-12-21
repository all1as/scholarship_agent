"""Оркестратор тетради (design doc, раздел 4): discovery → загрузка → извлечение → валидатор → L1 → L2.

Многошаговость и поведение на сбоях задаются здесь кодом, а не моделью:
- fetch: http_5xx/timeout → до 2 ретраев; http_403/stub_page/исчерпаны ретраи → fetch_alt;
  оба не смогли → последний снимок L0 с его датой (деградация) или запись в «кандидаты» с причиной;
- extract_llm: invalid_json — 1 повтор (внутри экстрактора), затем страница в «кандидаты» с флагом;
- запись в L1 по стипендии атомарна: при остановке по бюджету посреди стипендии в тетради нет «половины карточки»;
- бюджет: при исчерпании раннер возвращает ctx.partial — отчёт «что сделано / что осталось».
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .core import Context
from .notebook import Notebook
from .eligibility import assess, profiles, verified
from .rules import amount_outcome, fill_cycle, norm_amount, norm_deadline
from .systems.llm_extract import PageFacts, extract_with_retries, _invalid, quote_in_snapshot
from .tools import ROOT, Page, ToolError, _names, norm


# ---------- экстракторы: одинаковый интерфейс page -> {"dates": [...], "amount": {...}|None} ----------

class ReplayExtractor:
    """Заглушка модели для сценариев без API-ключа: отдаёт то, что извлекла бы «идеальная модель» (эталон
    видимой части), плюс явно заданные ответы для отдельных страниц. Проверяет оркестрацию, а не качество модели;
    метрики качества на ней не считаются."""
    name = "replay"
    prompt_sha = "replay-gt-v1"

    def __init__(self, overrides: dict[str, dict] | None = None):
        self.overrides = overrides or {}
        self.labels = {}
        for line in (ROOT / "eval" / "gt" / "labels_a.jsonl").read_text(encoding="utf-8-sig").splitlines():
            if line.strip():
                lab = json.loads(line)
                self.labels[lab["id"]] = lab

    def __call__(self, ctx: Context, page: Page) -> dict:
        return extract_with_retries(ctx, page.page, lambda: PageFacts.model_validate(
            {"eligibility_rules": [], **self._response(page)}))

    def cache_config(self, page: Page) -> dict:
        return {"replay": self.prompt_sha, "response": self._response(page)}

    def _response(self, page: Page) -> dict:
        if page.page in self.overrides:
            return self.overrides[page.page]
        lab = self.labels.get(page.page.split("/")[0])
        if not lab:
            return {"dates": [], "amount": None}
        keys = ("date", "granularity", "cycle", "scope", "scope_detail", "quote")
        dates = [{k: d[k] for k in keys} | {"type": "application"} for d in lab["application_deadlines"] if d["page"] == page.page]
        dates += [{k: d.get(k, "global" if k == "scope" else None) for k in keys} | {"type": d["type"]}
                  for d in lab["other_dates"] if d["page"] == page.page]
        a = lab["amount"]
        amount = {k: a[k] for k in ("value", "currency", "period", "full_coverage", "quote")} if a and a["page"] == page.page else None
        return {"dates": dates, "amount": amount}


class LLMExtractor:
    name = "llm"

    def __init__(self, llm):
        self.llm = llm

    def cache_config(self, page: Page) -> dict:
        return {**self.llm.config(), "scholarship_name": self._name(page)}

    @staticmethod
    def _name(page: Page) -> str:
        sid = page.page.split("/")[0]
        return _names().get(sid, [sid])[0]

    def __call__(self, ctx: Context, page: Page) -> dict:
        return self.llm._call(ctx, page.page, page.url, page.text, name=self._name(page))


# ---------- агент ----------

class NotebookAgent:
    def __init__(self, notebook: Notebook, extractor):
        self.nb, self.extract = notebook, extractor

    # --- получение страницы: ретраи → запасной путь → последний снимок ---
    def get_page(self, ctx: Context, page: str) -> tuple[Page | None, str]:
        tools = ctx.tools
        for attempt in range(3):            # 1 попытка + 2 ретрая
            try:
                p = tools.fetch(page)
                return p, "fetch" if attempt == 0 else f"fetch_retry{attempt}"
            except ToolError as e:
                if e.retryable and attempt < 2:
                    ctx.log("retry", tool="fetch", page=page, code=e.code, attempt=attempt + 1)
                    continue
                ctx.log("fallback", tool="fetch", page=page, code=e.code)
                break
        try:
            return tools.fetch_alt(page), "fetch_alt"
        except ToolError as e:
            ctx.log("fallback_failed", tool="fetch_alt", page=page, code=e.code)
        text, when = self.nb.page_text(page), self.nb.last_fetch(page)
        if text:
            ctx.log("degraded", page=page, using_snapshot_from=when)
            return Page(page, "", text, "", when), "last_snapshot"
        return None, "unavailable"

    # --- загрузка и извлечение одной стипендии (атомарная запись в L1) ---
    def ingest(self, ctx: Context, sid: str, pages: list[str] | None = None, source_type: str = "official") -> dict:
        report = {"scholarship_id": sid, "pages": [], "facts_new": 0, "rejected": 0, "candidates": [], "status": "ok"}
        pages = pages or ctx.tools.list_pages(sid)
        staged = []
        for page in pages:
            p, how = self.get_page(ctx, page)
            if p is None:
                report["candidates"].append({"page": page, "reason": "страница недоступна: fetch и fetch_alt не смогли, снимка нет"})
                report["pages"].append({"page": page, "via": how})
                continue
            if how == "last_snapshot":
                report["pages"].append({"page": page, "via": how, "snapshot_from": p.fetched_at})
                report["status"] = "degraded"
                continue                    # факты прошлого снимка уже в L1 с их датой проверки — дату не освежаем
            sha, changed = self.nb.put_page(page, p.url, p.text, p.fetched_at, "own_fetch" if how.startswith("fetch") and how != "fetch_alt" else how)
            inputs = [p.page, p.url, self.extract.cache_config(p)]
            cache_key = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
            data = None if changed else self.nb.cached_extract(sha, cache_key)
            if data is None:
                try:
                    data = self.extract(ctx, p)
                except ToolError as e:
                    report["candidates"].append({"page": page, "reason": f"извлечение не удалось: {e.code}"})
                    report["pages"].append({"page": page, "via": how, "extract": e.code})
                    continue
                self.nb.cache_extract(sha, cache_key, data)
            else:
                ctx.log("cache_hit", page=page)
            report["pages"].append({"page": page, "via": how, "changed": changed})
            ntext = norm(p.text)
            for rule in data.get("eligibility_rules", []):
                if not verified(rule, ntext):
                    report["rejected"] += 1
                    report["eligibility_incomplete"] = True
                    continue
                staged.append(dict(sid=sid, field="eligibility_rule", value=rule, source_type=source_type,
                                   quote=rule["quote"], page=page, source_url=p.url, checked_at=p.fetched_at))
            for d in data.get("dates", []):
                if _invalid(d, ntext):
                    report["rejected"] += 1
                    continue
                d = fill_cycle(norm_deadline(d))
                field ="application_deadline" if d["type"] == "application" else f"date_{d['type']}"
                staged.append(dict(sid=sid, field=field, value=d["date"], source_type=source_type, quote=d["quote"],
                                   page=page, source_url=p.url, checked_at=p.fetched_at, cycle=d["cycle"],
                                   scope=d["scope"], scope_detail=d["scope_detail"]))
            a = norm_amount(data.get("amount"))
            if a and quote_in_snapshot(a, ntext) and amount_outcome(a) != "not_stated":
                staged.append(dict(sid=sid, field="amount", value={k: a[k] for k in ("value", "currency", "period", "full_coverage")},
                                   source_type=source_type, quote=a["quote"], page=page, source_url=p.url,
                                   checked_at=p.fetched_at))
            elif a:
                report["rejected"] += 1
        with self.nb.db:                    # атомарно: всё по стипендии или ничего
            for f in staged:
                _, created = self.nb.add_fact(f.pop("sid"), f.pop("field"), f.pop("value"), **f)
                report["facts_new"] += created
            report["card"] = self.nb.recompute(sid)
            rules = [f["value"] for f in self.nb.facts(sid, "eligibility_rule")
                     if f["source_type"] in ("official", "university")]
            incomplete = bool(report["candidates"] or report.get("eligibility_incomplete") or report["status"] != "ok")
            report["eligibility"] = {k: assess(rules, profile, incomplete) for k, profile in profiles().items()}
        if report["candidates"] and report["status"] == "ok":
            report["status"] = "partial"
        ctx.log("ingested", sid=sid, facts_new=report["facts_new"], status=report["status"])
        return report

    # --- discovery: шаг 2 зависит от результата шага 1 ---
    def discover(self, ctx: Context, lead: str) -> dict:
        """Три разных исхода поиска, различимых и в трейсе, и для пользователя:
        - «стипендия не найдена» — поиск ответил, совпадений нет (событие not_found);
        - «поиск недоступен» — инструмент вернул ошибку и после ретрая по контракту (timeout/rate_limit — 1 ретрай)
          или ошибку без ретрая (catalog_error, call_limit); событие search_failed с кодом. Это не «стипендии нет»:
          лид остаётся на повторную попытку, записей не заводится;
        - найдена — дальше загрузка и извлечение."""
        try:
            try:
                hits = ctx.tools.search(lead)
            except ToolError as exc:
                if exc.code not in {"timeout", "rate_limit"}:
                    raise
                ctx.log("retry", tool="search", arg=lead, code=exc.code)
                hits = ctx.tools.search(lead)
        except ToolError as exc:
            ctx.log("search_failed", lead=lead, code=exc.code)
            return {"lead": lead, "status": "поиск недоступен", "records": 0, "error": f"search:{exc.code}"}
        if not hits:
            ctx.log("not_found", lead=lead)
            # «стипендия не найдена» ≠ «дедлайн не указан на странице» (карточка): это разные исходы
            return {"lead": lead, "status": "стипендия не найдена", "records": 0}
        sid = hits[0]["scholarship_id"]
        rep = self.ingest(ctx, sid)
        return {"lead": lead, "status": rep["status"], "scholarship_id": sid, "records": 1, "report": rep}

    def discover_batch(self, ctx: Context, leads: list[str]) -> dict:
        state = {"done": [], "remaining": list(leads), "not_found": [], "search_failed": [], "stopped": None}
        ctx.partial = state                  # при BudgetExceeded раннер вернёт именно это
        for lead in leads:
            res = self.discover(ctx, lead)
            state["remaining"].remove(lead)
            bucket = "done" if res["records"] else "search_failed" if res.get("error") else "not_found"
            state[bucket].append({"lead": lead, "scholarship_id": res.get("scholarship_id"), "status": res["status"],
                                  **({"error": res["error"]} if res.get("error") else {})})
        return state

    # --- ответ по тетради (без модели): что показали бы пользователю ---
    def answer_fact(self, sid: str, field: str = "deadline", *, user: str | None = None) -> dict:
        card = self.nb.card(sid, user=user) or self.nb.recompute(sid)
        block = card[field]
        w = block["working"]
        return {"scholarship_id": sid, "field": field, "status": block["status"],
                "value": (w.get("date") or w.get("value")) if w else None,
                "source": w and w["source_type"], "checked_at": w and w["checked_at"],
                "shown_alternatives": [(a["value"], a["source_type"]) for a in block["alternatives"]]}


def load_profile(name: str) -> dict:
    path = Path(__file__).parent / "profiles.json"
    return json.loads(path.read_text(encoding="utf-8"))[name]
