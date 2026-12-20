"""Сборка контекста на один шаг ответа (design doc, раздел 6): что попадает в промпт, в каком порядке и что режется.

Бюджет входа на ответ — 16k токенов (раздел 3.1):
  системный промпт + описания инструментов 2,5k | профиль 0,5k | L3 ≤3k | карточки L2 ≤6,5k | история ≤3k | резерв 0,5k
У каждого блока свой потолок, поэтому переполнение одного блока не вытесняет другие. Что режется внутри блока:
  - история: старые реплики сворачиваются в резюме, в контексте остаются последние, сколько влезает
    (режется легче всего: резюме и тетрадь хранят суть, а факты всё равно берутся из L2, а не из истории);
  - карточки: не больше 8; сначала у менее релевантных отрезаются альтернативные значения (рабочее значение,
    статус и источник остаются), затем наименее релевантные выпадают целиком;
  - L3: обрезается до ближайших дедлайнов и блока «требует внимания»;
  - системный промпт не режется: если он не влезает в свой потолок, это ошибка конфигурации, сборка падает;
  - профиль не выбрасывается, а при переполнении сжимается до ядра (гражданство, уровень, направление, регионы),
    а если и ядро не влезает — значения укорачиваются; в cut пишется, что профиль учтён не полностью
    (мягкий откат вместо ValueError, замечание к КТ4);
  - факты с цитатами для карточки в фокусе: при переполнении остаются те, что влезают, остальное — в cut;
  - если сумма блоков со служебными символами всё же больше 16k, сначала укорачивается история, потом карточки.
L1 (цитаты) попадает в контекст только для карточки в фокусе вопроса (источник, конфликт, исправление).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache

import tiktoken

BUDGET = {"system": 2500, "profile": 500, "l3": 3000, "cards": 6500, "history": 3000, "reserve": 500}
TOTAL = 16000
MAX_CARDS = 8


@lru_cache(maxsize=1)
def _encoding():
    return tiktoken.get_encoding("o200k_base")


def tokens(text: str) -> int:
    return len(_encoding().encode_ordinary(text))


def _dump(x) -> str:
    return json.dumps(x, ensure_ascii=False, separators=(",", ":"))


def retrieve(cards: list[dict], query: str, names: dict[str, list[str]]) -> list[tuple[float, dict]]:
    q = set(re.findall(r"[a-zа-я0-9]+", query.lower()))
    scored = []
    for c in cards:
        words = set(re.findall(r"[a-z0-9]+", " ".join(names.get(c["scholarship_id"], [c["scholarship_id"]])).lower()))
        words |= set(c["scholarship_id"].split("_"))
        score = len(q & words) + (0.5 if c["deadline"]["status"] in ("конфликт", "устарел") else 0)
        if score:
            scored.append((score, c))
    scored.sort(key=lambda x: -x[0])
    return scored


def build_context(system_prompt: str, profile: dict, l3: dict, cards: list[tuple[float, dict]],
                  history: list[dict], summary: str, focus_facts: list[dict] | None = None,
                  budget: dict | None = None) -> dict:
    b = {**BUDGET, **(budget or {})}
    cut: list[str] = []
    if tokens(system_prompt) > b["system"]:
        raise ValueError("системный промпт больше своего бюджета — это ошибка конфигурации, а не данных")
    parts: dict[str, str] = {"system": system_prompt, "profile": _fit_profile(profile, b["profile"], cut)}

    # L3: целиком или только ближайшие + внимание
    l3_text = _dump(l3)
    if tokens(l3_text) > b["l3"]:
        slim = {"today": l3["today"], "attention": list(l3["attention"]), "nearest": list(l3["nearest"])}
        while tokens(_dump(slim)) > b["l3"] and (slim["nearest"] or slim["attention"]):
            (slim["nearest"] if len(slim["nearest"]) >= len(slim["attention"]) else slim["attention"]).pop()
        l3_text = _dump(slim)
        if tokens(l3_text) > b["l3"]:
            l3_text = ""
        cut.append("l3: обрезан до ближайших дедлайнов и блока внимания")
    parts["l3"] = l3_text

    # карточки: по релевантности, до MAX_CARDS и бюджета
    kept = []
    focus = list(focus_facts or [])
    while focus and tokens(_dump(focus)) > b["cards"] - tokens("[]"):
        focus.pop()
        cut.append("факты в фокусе: не все влезли в бюджет, оставлены первые")
    focus_text = _dump(focus) if focus else ""
    budget_cards = b["cards"] - tokens(focus_text)
    def card_tokens(candidate: str) -> int:
        return tokens("[" + ",".join([*kept, candidate]) + "]")

    for i, (score, c) in enumerate(cards[:MAX_CARDS]):
        t = _dump(c)
        if card_tokens(t) > budget_cards:
            slim = {**c, "deadline": {**c["deadline"], "alternatives": [] if i else c["deadline"]["alternatives"][:2]},
                    "amount": {**c["amount"], "alternatives": []}}
            t = _dump(slim)
            cut.append(f"карточка {c['scholarship_id']}: альтернативные значения отрезаны")
        if card_tokens(t) > budget_cards:
            cut.append(f"карточка {c['scholarship_id']}: не влезла (релевантность {score})")
            continue
        kept.append(t)
    for score, c in cards[MAX_CARDS:]:
        cut.append(f"карточка {c['scholarship_id']}: сверх лимита {MAX_CARDS} карточек")
    parts["cards"] = "[" + ",".join(kept) + "]"
    if focus_text:
        parts["focus_l1"] = focus_text

    # история: последние реплики, остальное — в резюме
    hist = []
    prefix = "Резюме ранее: " + summary + "\n" if summary else ""
    if tokens(prefix) > b["history"]:
        cut.append("история: резюме сокращено до бюджета")
        ids = _encoding().encode_ordinary(prefix)[:b["history"]]
        prefix = _encoding().decode_bytes(ids).decode("utf-8", errors="ignore")
        while tokens(prefix) > b["history"]:
            prefix = prefix[:-1]
    for turn in reversed(history):
        t = f"{turn['role']}: {turn['text']}"
        if tokens(prefix + "\n".join([t, *hist])) > b["history"]:
            cut.append(f"история: реплики до №{turn['turn']} исключены из контекста")
            break
        hist.insert(0, t)
    parts["history"] = prefix + "\n".join(hist)

    # служебные символы JSON могут вывести сумму блоков за 16k: режем историю, затем карточки, а не падаем
    while tokens(_dump(parts)) > TOTAL and (hist or kept):
        if hist:
            hist.pop(0)
            parts["history"] = prefix + "\n".join(hist)
            cut.append("история: укорочена, чтобы весь контекст влез в 16k")
        else:
            kept.pop()
            parts["cards"] = "[" + ",".join(kept) + "]"
            cut.append("карточки: последняя выброшена, чтобы весь контекст влез в 16k")
    sizes = {k: tokens(v) for k, v in parts.items()}
    total = tokens(_dump(parts))
    if total > TOTAL:
        raise ValueError(f"контекст {total} > {TOTAL} даже без истории и карточек — ошибка конфигурации бюджетов")
    return {"parts": parts, "tokens": sizes, "total": total, "cut": cut,
            "cards_in_context": len(kept), "history_turns": len(hist)}


PROFILE_CORE = ("citizenship", "degree", "target", "regions")


def _fit_profile(profile: dict, limit: int, cut: list[str]) -> str:
    """Профиль не выбрасывается: без гражданства и направления ответ нарушает фильтр доступности (ADR-005).
    Переполнение (длинный свободный текст в профиле) → ядро → укороченные значения ядра, с пометкой в cut."""
    text = _dump(profile)
    if tokens(text) <= limit:
        return text
    core = {k: profile[k] for k in PROFILE_CORE if k in profile}
    cut.append("профиль: сокращён до ядра " + ", ".join(core) + " — учтён не полностью")
    width = 400
    while tokens(_dump(core)) > limit and width > 8:
        core = {k: (v[:width] if isinstance(v, str) else v[: max(1, width // 40)] if isinstance(v, list) else v)
                for k, v in core.items()}
        width //= 2
    if tokens(_dump(core)) > limit:
        core = {k: core[k] for k in ("citizenship",) if k in core}
        cut.append("профиль: оставлено только гражданство")
    return _dump(core)
