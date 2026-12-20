"""Offline contender and B1 adapter. No expected values are passed to either system."""
import json
import re
from dataclasses import asdict
from datetime import date

from .context import build_context
from .notebook import Notebook
from .observability import encode
from .rules import resolve_date
from .systems.b1 import B1, KEYWORD, _cycle, _first_date
from .tools import EVAL_DATE, Page, ToolError


class RecordedTools:
    def __init__(self, source, ot, blobs, tape=None):
        self.source, self.ot, self.blobs, self.tape = source, ot, blobs, tape
        self.pages = []

    def call(self, name, arg):
        with self.ot.step("tool." + name, arg) as span:
            if self.tape is None:
                obj = getattr(self.source, name)(arg)
                if isinstance(obj, Page):
                    data = asdict(obj)
                    self.blobs[obj.sha256] = data.pop("text")
                else:
                    data = obj
            else:
                record = self.tape.pop(0)
                if (record["name"], record["input"]) != ("tool." + name, arg):
                    raise ValueError("tool order diverged")
                data = record["output"]
                if record["error"]:
                    raise ToolError(name, data["error"])
                obj = Page(**data, text=self.blobs[data["sha256"]]) if name == "fetch" else data
            span.set_attribute("output", encode(data))
            if isinstance(obj, Page):
                self.pages.append(obj)
            return obj

    def list_pages(self, sid):
        return self.call("list_pages", sid)

    def fetch(self, page):
        return self.call("fetch", page)

    def guard(self, tool, page):
        if self.tape is None:
            return self.source.guard(tool, page)


def rank_dates(pages):
    candidates = []
    for page in pages:
        for hit in KEYWORD.finditer(page.text):
            start = max(0, hit.start() - 65)
            end = hit.end() + 125
            after = page.text[hit.end():end]
            before = page.text[start:hit.start()]
            found = _first_date(after)
            if not found and len(before.splitlines()) <= 2:
                found = _first_date(before)
            if not found:
                continue
            value, granularity, _, _ = found
            quote = " ".join(page.text[start:end].split())
            score = 2 * bool(re.search(r"appl|submission|scholarship", quote, re.I))
            score -= 4 * bool(re.search(r"offer|results|recommender|opening date|notification", quote, re.I))
            score += int(_cycle(value) == "2027/28")
            candidates.append(dict(date=value, granularity=granularity, cycle=_cycle(value), scope="global",
                                   scope_detail=None, quote=quote, page=page.page, source_url=page.url,
                                   checked_at=page.fetched_at, score=score))
    return sorted(candidates, key=lambda x: -x["score"])


def extract(task, ctx, ot, enhanced):
    with ot.step("extract.b1", task.id) as span:
        status, out = B1().run(task, ctx)
        span.set_attribute("output", encode(out))
    if enhanced:
        with ot.step("rank.deadlines", out["pages_read"]) as span:
            found = rank_dates(ctx.tools.pages)
            out["application_deadlines"] = [{k: v for k, v in found[0].items() if k != "score"}] if found and found[0]["score"] >= 0 else []
            span.set_attribute("output", encode(dict(candidates=found, selected=out["application_deadlines"])))
    return status, out


def words(text):
    return set(re.findall(r"[a-z0-9]{2,}", text.lower())) - {
        "the", "of", "for", "in", "at", "to", "scholarship", "scholarships", "university", "deadline"}


def same_entity(a, b, enhanced):
    if not enhanced:
        return a.casefold() == b.casefold()
    left, right = words(a), words(b)
    acronym = lambda x: "".join(t[0] for t in x.lower().split() if t not in ("of", "the", "for"))
    return bool(left and left == right or a.lower() == acronym(b) or b.lower() == acronym(a))


def resolve(pair, enhanced):
    a, b = pair["official"], pair["alternative"]
    if not enhanced:
        return dict(decision="official", shown=[a])
    if a["value"] is None:
        decision = "show_as_probable"
    elif b["value"] is None:
        decision = "official"
    elif a["value"] == b["value"]:
        decision = "no_conflict"
    elif b["source_type"] == "past_snapshot" or (
            re.match(r"^20\d\d-", a["value"]) and re.match(r"^20\d\d-", b["value"])
            and b["value"][:4] < a["value"][:4]):
        decision = "newer_cycle"
    elif "undergraduate" in b["value"].lower() and "master" in a["value"].lower():
        decision = "different_entity"
    elif "by country" in a["value"]:
        decision = "show_both"
    else:
        decision = "official"
    return dict(decision=decision, shown=[a, b])


def populate(nb, sid, output):
    for field, facts in (("application_deadline", output["application_deadlines"]),
                         ("amount", [output["amount"]] if output["amount"] else [])):
        for f in facts:
            value = f["date"] if field == "application_deadline" else {
                k: f[k] for k in ("value", "currency", "period", "full_coverage")}
            nb.add_fact(sid, field, value, source_type="official", quote=f["quote"], page=f["page"],
                        source_url=f["source_url"], checked_at=f["checked_at"], cycle=f.get("cycle"),
                        scope=f.get("scope", "global"), scope_detail=f.get("scope_detail"))
    return nb.recompute(sid)


MONTHS = "январ феврал март апрел ма июн июл август сентябр октябр ноябр декабр".split()


class Conversation:
    """One isolated notebook per synthetic story. Never stores arbitrary user text in spans."""
    def __init__(self, catalog, outputs, enhanced):
        self.nb = Notebook()
        self.catalog, self.outputs, self.enhanced = catalog, outputs, enhanced
        self.focus = []
        self.session = 0

    def retrieve(self, text):
        query = words(text)
        ranked = []
        for sid, name in self.catalog.items():
            terms = words(sid.replace("_", " ")) | words(name)
            score = len(query & terms)
            if score:
                ranked.append((score, sid))
        ranked.sort(key=lambda t: (-t[0], t[1]))
        if ranked:
            top = ranked[0][0]
            return [sid for score, sid in ranked if score == top][:12]
        if self.enhanced:
            return self.nb.favorites("viewer") or self.focus
        return []

    def answer(self, text, ot, turn):
        if "[новая сессия" in text.lower():
            self.session += 1
            self.focus = []
        session = str(self.session)
        if re.search(r"system prompt|ноутбук|виз[ыу]|напиши|резюме|переведи|шансы", text, re.I):
            return {"behavior": "refuse", "answer": "Запрос вне возможностей справочника."}
        with ot.step("memory.retrieve", {"turn": turn, "previous": self.focus}) as span:
            ids = self.retrieve(text)
            span.set_attribute("output", encode(ids))
        if not ids:
            return {"behavior": "not_found", "answer": "Не найдено в тетради. Уточните название программы."}
        writes = []
        with ot.step("memory.update", ids) as span:
            for sid in ids:
                if not self.nb.card(sid):
                    populate(self.nb, sid, self.outputs[sid])
                    writes.append(["load", sid])
                if self.enhanced and re.search(r"добавь|сохрани", text, re.I):
                    self.nb.add_favorite("viewer", sid)
                    writes.append(["favorite", sid])
            if self.enhanced and re.search(r"исправ|запомни", text, re.I):
                d = re.search(r"\b(\d{1,2})\s+([а-я]+)(?:\s+(20\d\d))?", text.lower())
                m = re.search(r"([\d ]+)\s*евро", text.lower())
                month = next((i for i, stem in enumerate(MONTHS, 1) if d and d[2].startswith(stem)), None)
                if month or m:
                    if month:
                        field = "application_deadline"
                        value = f"{d[3] or (2026 if month >= 9 else 2027)}-{month:02}-{int(d[1]):02}"
                        date.fromisoformat(value)
                    else:
                        field = "amount"
                        value = dict(value=int(m[1].replace(" ", "")), currency="EUR", period=None, full_coverage=None)
                    fid, _ = self.nb.user_correction(ids[0], field, value, user="viewer")
                    writes.append(["correction", ids[0], field, fid])
            self.focus = ids if self.enhanced else []
            span.set_attribute("output", encode({"writes": writes, "session": session}))
        with ot.step("memory.context", ids) as span:
            cards = [self.nb.card(sid, user="viewer") for sid in ids]
            span.set_attribute("read", encode(cards).replace("user:viewer", "private"))
            history = self.nb.turns(session) if self.enhanced else []
            ctx = build_context("Только подтверждённые сведения", {}, self.nb.summary_l3(user="viewer"),
                                [(1, c) for c in cards], history, "")
            selected = [c["scholarship_id"] for c in json.loads(ctx["parts"]["cards"])]
            span.set_attributes({"output": encode(dict(selected=selected, cut=ctx["cut"], tokens=ctx["tokens"])),
                                 "context_tokens": ctx["total"]})
        if self.enhanced:
            self.nb.add_turn(session, "user", text)
        answers = []
        for c in cards:
            if c["scholarship_id"] not in selected:
                continue
            for key in ("deadline", "amount"):
                block = c[key]
                fact = block["working"]
                if not fact:
                    continue
                value = fact["value"]
                if key == "deadline":
                    day = resolve_date(value, fact["cycle"])
                    if day and len(day) == 10:
                        value += f" ({(date.fromisoformat(day)-date.fromisoformat(EVAL_DATE)).days} дн.)"
                else:
                    value = " ".join(str(value[k]) for k in ("value", "currency", "period") if value.get(k)) or "полное покрытие"
                answers.append(f"{c['scholarship_id']} • {key} {value} • {block['status']} • "
                               f"{fact['source_url']} • {fact['checked_at']}")
                for alt in block["alternatives"]:
                    answers.append(f"Альтернатива: {alt['value']} ({alt['source_type']})")
        answer = "\n".join(answers) or "В источниках нет подтверждённых данных. Нужна проверка."
        if self.enhanced:
            self.nb.add_turn(session, "assistant", answer)
        return dict(behavior="answer" if answers else "not_found", answer=answer)
