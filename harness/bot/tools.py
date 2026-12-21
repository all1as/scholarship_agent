"""Инструменты модели в боте. Все — детерминированный код поверх тетради; модель только выбирает, что вызвать,
и формулирует ответ. Статусы, доступность по профилю и «что проверить» считает код (ADR-001, ADR-002, ADR-005)."""
from __future__ import annotations

from datetime import date

from ..eligibility import assess
from ..mini_chat import context_dates
from ..rules import TARGET_CYCLE, resolve_date
from .store import Store

REGIONS = {
    "EU": {"Germany", "Netherlands", "Sweden", "France", "Finland", "Italy", "Denmark", "Belgium", "Austria",
           "Hungary", "Ireland", "Other Europe", "Erasmus Mundus"},
    "UK": {"UK"}, "CH": {"Switzerland"}, "US": {"USA"}, "CA": {"Canada"},
    "NORDICS": {"Sweden", "Finland", "Denmark"},
}
COUNTRY_ALIASES = {"германия": "Germany", "нидерланды": "Netherlands", "голландия": "Netherlands",
                   "великобритания": "UK", "англия": "UK", "сша": "USA", "канада": "Canada", "швеция": "Sweden",
                   "франция": "France", "финляндия": "Finland", "италия": "Italy", "дания": "Denmark",
                   "швейцария": "Switzerland", "бельгия": "Belgium", "австрия": "Austria", "венгрия": "Hungary",
                   "ирландия": "Ireland", "эразмус": "Erasmus Mundus"}
NEEDS_CHECK = {"конфликт": "источники расходятся — сверить с официальной страницей",
               "устарел": "данные проверены давно или относятся к прошлому циклу — сверить актуальность",
               "вероятен": "дата не подтверждена официальным источником текущего цикла",
               "не указано": "дедлайна подачи на странице нет — уточнить на сайте"}
ELIG = {"ineligible": "по условиям страницы недоступна для вашего профиля",
        "conditional": "доступность для вашего профиля зависит от условий — проверить",
        "unknown": "доступность для вашего гражданства на странице не указана — проверить"}


def _profile_for_rules(profile: dict | None) -> dict:
    p = profile or {}
    return {k: p[k] for k in ("citizenship", "residence_country", "study_country", "degree_country") if p.get(k)}


def _short_amount(a: dict) -> str | None:
    w = a.get("working")
    if not w:
        return None
    v = w["value"]
    if isinstance(v, dict):
        if v.get("value") is not None:
            return f"{v['value']:g} {v.get('currency') or ''} / {v.get('period') or '?'}".strip()
        return "полное покрытие" if v.get("full_coverage") else None
    return str(v)


def view(store: Store, user: str, sid: str, *, full: bool = False) -> dict:
    """Карточка стипендии для ответа: рабочие значения, статус, источник, цитата, доступность, что проверить."""
    item = store.base[sid]
    card = store.nb.card(sid, user=user)
    dl, am = card["deadline"], card["amount"]
    profile = store.profile(user)
    elig = assess(item.get("eligibility_rules") or [], _profile_for_rules(profile), bool(item.get("pages_failed"))) \
        if profile and profile.get("citizenship") else None
    if elig and (profile or {}).get("citizenship") == "RU" and (item.get("profile_check") or {}).get("ru_excluded"):
        elig = "ineligible"                              # проверка страницы при discovery: закрыто для граждан РФ
    decided = store.user_eligibility(user, sid)        # пользователь сам проверил условия — его решение главнее
    if decided:
        elig = decided + "_by_user"
    items = []                                           # одна задача — один вопрос (вид определяет кнопки)
    if dl["status"] in NEEDS_CHECK:
        items.append({"kind": "deadline_missing" if dl["status"] == "не указано" else "deadline_verify",
                      "what": NEEDS_CHECK[dl["status"]]})
    if elig in ELIG:
        items.append({"kind": "eligibility", "what": ELIG[elig]})
    check = [i["what"] for i in items]
    w = dl.get("working") or {}
    out = {"id": sid, "name": item["name"], "country": item["country"], "official_url": item["official_url"],
           "deadline": {"date": w.get("date"), "status": dl["status"], "cycle": w.get("cycle"), "scope": w.get("scope"),
                        "scope_detail": w.get("scope_detail"), "source": w.get("source_type"),
                        "checked_at": w.get("checked_at")} if w else {"status": dl["status"]},
           "amount": _short_amount(am), "eligibility_for_profile": elig, "needs_check": check, "check_items": items}
    if item.get("withdrawn"):                            # снята из базы, но осталась у пользователя в избранном/задачах
        out["withdrawn"] = item["withdrawn"]
        info = {"text": "запись снята из базы: " + item["withdrawn"], "remind": False}
    else:
        info = deadline_info(out, store.today)
    out["deadline"]["human"] = info["text"]              # модель и кнопки берут формулировку отсюда, а не из сырой даты
    out["deadline"]["can_remind"] = info["remind"]
    if full:
        out["deadline"]["quote"] = w.get("quote")
        out["deadline"]["source_url"] = w.get("source_url")
        out["deadline"]["alternatives"] = [{k: a.get(k) for k in ("value", "source_type", "cycle", "checked_at")}
                                           for a in dl.get("alternatives", [])[:4]]
        aw = am.get("working") or {}
        out["amount_quote"] = aw.get("quote")
        out["other_dates"] = [{k: d.get(k) for k in ("type", "date", "quote")} for d in context_dates(item.get("other_dates") or [])]
        out["restrictions"] = [{k: r.get(k) for k in ("field", "policy", "countries", "quote")}
                               for r in (item.get("eligibility_rules") or [])[:5]]
    return out


MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]
MONTHS_NOM = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь", "октябрь",
              "ноябрь", "декабрь"]


def deadline_info(v: dict, today: str) -> dict:
    """Дедлайн по-человечески и можно ли по нему напоминать. Напоминание — только по точной дате в будущем:
    без даты, без года (цикл неизвестен), только с месяцем или прошедший срок — напоминать не о чем."""
    d = v.get("deadline") or {}
    raw, cycle = d.get("date"), d.get("cycle")
    if not raw:
        return {"text": "дедлайн не указан на странице", "remind": False, "days_left": None, "kind": "missing"}
    if raw.startswith("--"):
        full = resolve_date(raw, cycle)
        if not full:
            m, day = int(raw[2:4]), int(raw[5:7])
            return {"text": f"{day} {MONTHS_GEN[m - 1]} (год на странице не указан)", "remind": False,
                    "days_left": None, "kind": "no_year"}
        raw = full
    if len(raw) == 7:
        y, m = int(raw[:4]), int(raw[5:7])
        past = raw < today[:7]
        return {"text": f"{MONTHS_NOM[m - 1]} {y}" + (" — срок прошёл" if past else " (точный день не указан)"),
                "remind": False, "days_left": None, "kind": "past" if past else "month"}
    dd = date.fromisoformat(raw)
    left = (dd - date.fromisoformat(today)).days
    text = f"{dd.day} {MONTHS_GEN[dd.month - 1]} {dd.year}"
    if left < 0:
        return {"text": text + " — срок прошёл", "remind": False, "days_left": left, "kind": "past"}
    when = "сегодня" if left == 0 else "завтра" if left == 1 else f"через {left} дн."
    return {"text": f"{text} ({when})", "remind": True, "days_left": left, "kind": "date", "when": when}


def _deadline_key(v: dict) -> str:
    d = (v.get("deadline") or {}).get("date")
    return (resolve_date(d, v["deadline"].get("cycle") or TARGET_CYCLE) or "9999") if d else "9999"


def _is_past(key: str, today: str) -> bool:
    """Срок прошёл? «2026-12» (известен только месяц) сравнивается с месяцем, а не с днём: в декабре он ещё впереди."""
    return key[:7] < today[:7] if len(key) == 7 else key < today


def search_scholarships(store: Store, user: str, country: str | None = None, region: str | None = None,
                        text: str | None = None, upcoming_only: bool = True, include_ineligible: bool = False,
                        limit: int = 8) -> dict:
    countries = None
    if region:
        countries = REGIONS.get(region.upper())
    if country:
        c = COUNTRY_ALIASES.get(country.strip().lower(), country.strip())
        countries = (countries or set()) | {c}
    today = store.today
    rows = []
    for sid, item in store.base.items():
        if item.get("withdrawn"):
            continue
        if countries and item["country"] not in countries:
            continue
        if text and text.lower() not in item["name"].lower():
            continue
        v = view(store, user, sid)
        if not include_ineligible and v["eligibility_for_profile"] in ("ineligible", "ineligible_by_user"):
            continue
        if upcoming_only and _is_past(_deadline_key(v), today):
            continue
        rows.append(v)
    rows.sort(key=_deadline_key)
    return {"today": today, "found": len(rows), "items": rows[:max(1, min(limit, 15))],
            "note": f"только стипендии из тетради ({store.base_note})"}


def get_scholarship(store: Store, user: str, id: str) -> dict:
    if id not in store.base:
        return {"error": "not_found", "hint": "используй search_scholarships(text=...) чтобы найти id"}
    return view(store, user, id, full=True)


def favorites(store: Store, user: str, action: str = "list", id: str | None = None) -> dict:
    if action in ("add", "remove"):
        if id not in store.base:
            return {"error": "not_found"}
        ok = store.nb.add_favorite(user, id) if action == "add" else store.nb.remove_favorite(user, id)
        store.commit()
        return {"ok": True, "changed": ok, "favorites": store.nb.favorites(user)}
    items = [view(store, user, sid) for sid in store.nb.favorites(user)]
    return {"today": store.today, "items": sorted(items, key=_deadline_key)}


def upcoming_deadlines(store: Store, user: str, days: int = 60, only_favorites: bool = False) -> dict:
    """Только точные даты в будущем (то, о чём можно напомнить); срок с точностью до месяца — отдельным списком,
    чтобы не выдавать «через N дн.», посчитанное от 1-го числа."""
    ids = store.nb.favorites(user) if only_favorites else [i for i, v in store.base.items() if not v.get("withdrawn")]
    rows, months = [], []
    month_now, month_end = store.today[:7], (date.fromisoformat(store.today).toordinal() + days)
    for sid in ids:
        v = view(store, user, sid)
        info = deadline_info(v, store.today)
        if info["remind"] and info["days_left"] <= days:
            rows.append({**v, "days_left": info["days_left"], "deadline_text": info["text"]})
        elif info["kind"] == "month":
            key = _deadline_key(v)
            if month_now <= key[:7] <= date.fromordinal(month_end).isoformat()[:7]:
                months.append({**v, "deadline_text": info["text"]})
    rows.sort(key=lambda r: r["days_left"])
    return {"today": store.today, "days": days, "items": rows[:15], "month_only": months[:10]}


def correct_fact(store: Store, user: str, id: str, field: str, value: str, note: str = "") -> dict:
    """Исправление пользователя: факт L1 с источником user:<id>, видимый только ему; официальное значение не
    затирается, при расхождении — конфликт и более ранняя дата (ADR-002)."""
    if id not in store.base:
        return {"error": "not_found"}
    if field == "deadline":
        try:
            date.fromisoformat(value)
        except ValueError:
            return {"error": "bad_date", "hint": "дата в формате YYYY-MM-DD"}
        fid, created = store.nb.user_correction(id, "application_deadline", value, user=user, note=note)
    elif field == "amount":
        try:
            amount = float(str(value).replace(" ", "").replace(",", "."))
        except ValueError:
            return {"error": "bad_amount"}
        fid, created = store.nb.user_correction(id, "amount", {"value": amount, "currency": None, "period": None,
                                                                "full_coverage": None}, user=user, note=note)
    else:
        return {"error": "bad_field", "hint": "deadline или amount"}
    store.commit()
    return {"ok": True, "fact_id": fid, "created": created, "card": view(store, user, id)}


def create_check(store: Store, user: str, id: str, what: str | None = None) -> dict:
    """Передача человеку: задачи «проверить», по одной на вопрос, со ссылкой и цитатой; закрываются в /checks.
    Без what — задачи по всем пунктам needs_check карточки (кнопка «📌 Проверить»); с what — своя задача модели."""
    if id not in store.base:
        return {"error": "not_found"}
    v = view(store, user, id, full=True)
    url = v["deadline"].get("source_url") or store.base[id]["official_url"]
    items = [{"kind": "other", "what": what}] if what else v["check_items"]
    ids = [store.add_check(user, id, i["what"], url if i["kind"] != "eligibility" else store.base[id]["official_url"],
                           (v["deadline"].get("quote") or "") if i["kind"].startswith("deadline") else
                           "; ".join(r["quote"] for r in v.get("restrictions", []))[:300], kind=i["kind"])
           for i in items]
    return {"ok": True, "check_ids": ids}


def set_profile(store: Store, user: str, citizenship: str | None = None, fields: list[str] | None = None,
                regions: list[str] | None = None, residence_country: str | None = None) -> dict:
    p = store.profile(user) or {}
    if citizenship:
        p["citizenship"] = citizenship.strip().upper()[:2]
    if residence_country:
        p["residence_country"] = residence_country.strip().upper()[:2]
    if fields is not None:
        p["fields"] = fields
    if regions is not None:
        p["regions"] = [r.upper() for r in regions]
    store.save_profile(user, p)
    return {"ok": True, "profile": p}


IMPL = {"search_scholarships": search_scholarships, "get_scholarship": get_scholarship, "favorites": favorites,
        "upcoming_deadlines": upcoming_deadlines, "correct_fact": correct_fact, "create_check": create_check,
        "set_profile": set_profile}

SCHEMAS = [
    {"type": "function", "function": {
        "name": "search_scholarships",
        "description": "Найти стипендии в тетради по стране, региону или части названия. Отсортировано по ближайшему дедлайну.",
        "parameters": {"type": "object", "properties": {
            "country": {"type": "string", "description": "страна по-русски или по-английски, напр. Германия"},
            "region": {"type": "string", "enum": ["EU", "UK", "CH", "US", "CA", "NORDICS"]},
            "text": {"type": "string", "description": "часть названия, напр. DAAD или Eiffel"},
            "upcoming_only": {"type": "boolean", "description": "только с будущим дедлайном (по умолчанию true)"},
            "include_ineligible": {"type": "boolean"},
            "limit": {"type": "integer"}}}}},
    {"type": "function", "function": {
        "name": "get_scholarship",
        "description": "Карточка стипендии: дедлайн с цитатой и ссылкой, сумма, прочие даты (оффер, результаты), условия по странам, что проверить.",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}}},
    {"type": "function", "function": {
        "name": "favorites",
        "description": "Избранное пользователя: list — показать с дедлайнами, add/remove — изменить.",
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list", "add", "remove"]}, "id": {"type": "string"}},
            "required": ["action"]}}},
    {"type": "function", "function": {
        "name": "upcoming_deadlines",
        "description": "Дедлайны подачи в ближайшие N дней (по всей тетради или только по избранному).",
        "parameters": {"type": "object", "properties": {
            "days": {"type": "integer"}, "only_favorites": {"type": "boolean"}}}}},
    {"type": "function", "function": {
        "name": "correct_fact",
        "description": "Записать исправление пользователя (дедлайн YYYY-MM-DD или сумма). Официальное значение не затирается.",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string"}, "field": {"type": "string", "enum": ["deadline", "amount"]},
            "value": {"type": "string"}, "note": {"type": "string", "description": "откуда пользователь это знает"}},
            "required": ["id", "field", "value"]}}},
    {"type": "function", "function": {
        "name": "create_check",
        "description": "Поставить пользователю задачу «проверить» по стипендии, если данных недостаточно или есть конфликт.",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string"}, "what": {"type": "string", "description": "что именно проверить, одной фразой"}},
            "required": ["id", "what"]}}},
    {"type": "function", "function": {
        "name": "set_profile",
        "description": "Обновить профиль: гражданство (ISO-2, напр. RU), страна проживания, направления, регионы.",
        "parameters": {"type": "object", "properties": {
            "citizenship": {"type": "string"}, "residence_country": {"type": "string"},
            "fields": {"type": "array", "items": {"type": "string"}},
            "regions": {"type": "array", "items": {"type": "string", "enum": ["EU", "UK", "CH", "US", "CA", "NORDICS"]}}}}}},
]
