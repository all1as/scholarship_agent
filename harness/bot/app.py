"""Telegram-бот «тетрадь стипендий» (демо к защите).

    uv run python -m harness.bot.export_base terra   # один раз: data/bot_base.json из извлечений terra
    uv run python -m harness.bot.app                 # нужен .env: TELEGRAM_BOT_TOKEN, OPENAI_API_KEY

Команды: /start (согласие и анкета), /profile, /favorites, /deadlines, /checks, /forget, /help; свободный текст —
вопрос к тетради (модель с инструментами, ответ стримится правкой сообщения).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from telegram import (BotCommand, InlineKeyboardButton as Btn, InlineKeyboardMarkup as Kb, Update)
from telegram.constants import ChatAction
from telegram.error import BadRequest
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters)

from ..tools import ROOT
from . import tools as T
from .llm import answer
from .store import Store

log = logging.getLogger("scholarship-bot")
TZ = ZoneInfo(os.getenv("BOT_TZ", "Europe/Moscow"))
USER_DAILY_USD = float(os.getenv("BOT_USER_DAILY_USD", "0.30"))
DAILY_USD = float(os.getenv("BOT_DAILY_USD", "3.0"))
EDIT_EVERY_S = 1.0
FIELDS = {"cs": "CS / Data Science / ML", "eng": "Инженерия / embedded", "other": "Другое STEM"}
REGION_NAMES = {"EU": "ЕС", "UK": "Великобритания", "CH": "Швейцария", "US": "США", "CA": "Канада", "NORDICS": "Скандинавия"}
STATUS_ICON = {"подтверждён": "✅", "вероятен": "🟡", "конфликт": "⚠️", "устарел": "🕓", "не указано": "❔"}

HELP = ("Я веду тетрадь стипендий на зарубежную магистратуру ({base_note}); "
        "у каждого факта — ссылка, цитата и дата проверки.\n\n"
        "Спросите, например:\n• Какой дедлайн у Eiffel?\n• Что закрывается в ближайший месяц в Германии?\n"
        "• Сколько платит DAAD?\n• Мне сказали, что дедлайн ETH ESOP 1 ноября — исправь\n\n"
        "/favorites — избранное, /deadlines — ближайшие сроки, /checks — что проверить вручную, "
        "/profile — профиль, /forget — удалить мои данные.\n\n"
        "Я не оцениваю шансы и не помогаю с визами и эссе. Окончательно сверяйте даты на официальных сайтах.")


def uid(update: Update) -> str:
    return str(update.effective_user.id)


def today_local() -> str:
    """«Сегодня» в часовом поясе бота (BOT_TZ, по умолчанию Москва) — тот же, по которому идут напоминания:
    на сервере в UTC с 00:00 до 03:00 по Москве иначе считались бы дни от вчерашней даты."""
    return datetime.now(TZ).date().isoformat()


def store(ctx: ContextTypes.DEFAULT_TYPE) -> Store:
    s: Store = ctx.application.bot_data["store"]
    today = today_local()
    if s.today != today:
        s.set_today(today)
    return s


def short(name: str, n: int = 22) -> str:
    return name if len(name) <= n else name[: n - 1] + "…"


def fmt_item(v: dict, today: str) -> str:
    d = v.get("deadline") or {}
    info = T.deadline_info(v, today)
    line = f"• {v['name']} ({v['country']}): {STATUS_ICON.get(d.get('status'), '')} {info['text']}"
    if d.get("date") and d.get("cycle"):
        line += f", цикл {d['cycle']}"
    if v.get("eligibility_for_profile") in ("ineligible", "ineligible_by_user"):
        line += " — ⛔ недоступна для профиля"
    return line


# ---------- согласие и анкета ----------

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    s = store(ctx)
    if s.has_consent(uid(update)) and (s.profile(uid(update)) or {}).get("citizenship"):
        await update.message.reply_text(HELP.format(base_note=store(ctx).base_note))
        return
    await update.message.reply_text(
        "Привет! Я помогаю найти и отслеживать стипендии на магистратуру за рубежом.\n\n"
        "Чтобы фильтровать стипендии по условиям, я сохраню ваш профиль: гражданство, направление, страны. "
        "Его можно посмотреть (/profile) и удалить вместе со всеми данными (/forget). Тексты сообщений в логи не пишутся.",
        reply_markup=Kb([[Btn("Согласен, начать", callback_data="consent")]]))


async def ask_citizenship(msg, ctx) -> None:
    ctx.user_data["onboarding"] = "citizenship"
    await msg.reply_text("Ваше гражданство?", reply_markup=Kb([[Btn("🇷🇺 Россия", callback_data="cit:RU"),
                                                                 Btn("Другое — напишу код", callback_data="cit:other")]]))


async def ask_fields(msg, ctx) -> None:
    chosen = ctx.user_data.setdefault("fields", [])
    rows = [[Btn(("✓ " if k in chosen else "") + v, callback_data=f"fld:{k}")] for k, v in FIELDS.items()]
    rows.append([Btn("Готово →", callback_data="fld:done")])
    await msg.reply_text("Направление магистратуры (можно несколько):", reply_markup=Kb(rows))


async def ask_regions(msg, ctx) -> None:
    chosen = ctx.user_data.setdefault("regions", [])
    keys = list(REGION_NAMES)
    rows = [[Btn(("✓ " if k in chosen else "") + REGION_NAMES[k], callback_data=f"reg:{k}") for k in keys[i:i + 3]]
            for i in range(0, len(keys), 3)]
    rows.append([Btn("Готово →", callback_data="reg:done")])
    await msg.reply_text("Где хотите учиться (можно несколько)?", reply_markup=Kb(rows))


async def finish_onboarding(msg, ctx, user: str) -> None:
    s = store(ctx)
    T.set_profile(s, user, citizenship=ctx.user_data.get("citizenship"),
                  fields=[FIELDS[f] for f in ctx.user_data.get("fields", [])], regions=ctx.user_data.get("regions", []))
    for k in ("onboarding", "fields", "regions", "citizenship"):
        ctx.user_data.pop(k, None)
    await msg.reply_text("Профиль сохранён.\n\n" + HELP.format(base_note=store(ctx).base_note))


# ---------- команды без модели ----------

async def cmd_help(update: Update, ctx) -> None:
    await update.message.reply_text(HELP.format(base_note=store(ctx).base_note))


async def cmd_profile(update: Update, ctx) -> None:
    p = store(ctx).profile(uid(update)) or {}
    text = ("Профиль:\n" + f"• гражданство: {p.get('citizenship', '—')}\n• направления: {', '.join(p.get('fields', [])) or '—'}\n"
            f"• регионы: {', '.join(REGION_NAMES.get(r, r) for r in p.get('regions', [])) or '—'}") if p else "Профиль не заполнен."
    await update.message.reply_text(text, reply_markup=Kb([[Btn("Заполнить заново", callback_data="consent")]]))


async def cmd_favorites(update: Update, ctx) -> None:
    res = T.favorites(store(ctx), uid(update))
    if not res["items"]:
        await update.message.reply_text("В избранном пусто. Спросите про стипендию и нажмите ⭐ под ответом.")
        return
    rows = [[Btn("Убрать: " + short(v["name"]), callback_data=f"unfav:{v['id']}")] for v in res["items"][:10]]
    await update.message.reply_text("Избранное (по ближайшему сроку):\n" + "\n".join(fmt_item(v, res["today"]) for v in res["items"])
                                    + "\n\n🕓 — данные давно не проверялись, ❔ — даты на странице нет.",
                                    reply_markup=Kb(rows))


async def cmd_deadlines(update: Update, ctx) -> None:
    s, user = store(ctx), uid(update)
    fav = bool(s.nb.favorites(user))
    res = T.upcoming_deadlines(s, user, days=60 if fav else 30, only_favorites=fav)
    scope = "по избранному" if fav else "по всей тетради"
    if not res["items"] and not res["month_only"]:
        hint = (" В избранном нет точных дат в этом окне — посмотрите /favorites или спросите, например, "
                "«что закрывается в Германии до марта?»") if fav else ""
        await update.message.reply_text(f"Точных дедлайнов подачи в ближайшие {res['days']} дн. {scope} нет.{hint}")
        return
    parts = [f"Дедлайны подачи в ближайшие {res['days']} дн. {scope}:"]
    parts += [fmt_item(v, res["today"]) for v in res["items"]]
    if res["month_only"]:
        parts += ["", "Известен только месяц:"] + [fmt_item(v, res["today"]) for v in res["month_only"]]
    parts += ["", "🕓 — данные давно не проверялись, сверьте на сайте."]
    await update.message.reply_text("\n".join(parts))


async def cmd_checks(update: Update, ctx) -> None:
    s, user = store(ctx), uid(update)
    items = s.checks(user)
    if not items:
        await update.message.reply_text("Открытых проверок нет. Они появляются, когда вы нажимаете «📌 Проверить» под ответом.")
        return
    for c in items[:10]:
        name = s.base[c["scholarship_id"]]["name"]
        kind = c.get("kind") or "other"
        title, quote_label = CHECK_TITLE[kind]
        text = f"📌 {name}\n{title}: {c['what']}\nГде: {c['url']}" + (f"\n{quote_label}: «{c['quote'][:300]}»" if c["quote"] else "")
        buttons = [Btn(label, callback_data=f"{action}:{c['id']}") for label, action in CHECK_BUTTONS[kind]]
        await update.message.reply_text(text, disable_web_page_preview=True,
                                        reply_markup=Kb([buttons, [Btn("🗑 Снять", callback_data=f"drop:{c['id']}")]]))


CHECK_TITLE = {"deadline_missing": ("Найти дедлайн", "На странице сейчас"),
               "deadline_verify": ("Сверить дату", "Цитата"),
               "eligibility": ("Проверить условия", "Условия на странице"),
               "other": ("Что проверить", "Цитата")}
CHECK_BUTTONS = {"deadline_missing": [("📅 Нашёл дедлайн", "fix"), ("🤷 Не нашёл", "nf")],
                 "deadline_verify": [("✅ Дата верна", "ok"), ("✏️ Другая дата", "fix")],
                 "eligibility": [("✅ Подхожу", "el1"), ("⛔ Не подхожу", "el0")],
                 "other": [("✅ Готово", "ok")]}


async def cmd_forget(update: Update, ctx) -> None:
    await update.message.reply_text("Удалить профиль, избранное, исправления, проверки и историю диалога? Это необратимо.",
                                    reply_markup=Kb([[Btn("Да, удалить", callback_data="forget:yes"),
                                                      Btn("Отмена", callback_data="forget:no")]]))


# ---------- кнопки ----------

async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    s, user, data = store(ctx), uid(update), q.data
    kind, _, arg = data.partition(":")
    if kind == "consent":
        s.give_consent(user)
        await ask_citizenship(q.message, ctx)
    elif kind == "cit":
        if arg == "other":
            await q.message.reply_text("Напишите двухбуквенный код страны гражданства (ISO), например KZ или UZ.")
        else:
            ctx.user_data["citizenship"] = arg
            ctx.user_data["onboarding"] = "fields"       # иначе следующий текст ошибочно приняли бы за код страны
            await ask_fields(q.message, ctx)
    elif kind == "fld":
        if arg == "done":
            await ask_regions(q.message, ctx)
        else:
            chosen = ctx.user_data.setdefault("fields", [])
            chosen.remove(arg) if arg in chosen else chosen.append(arg)
            await q.edit_message_reply_markup(Kb([[Btn(("✓ " if k in chosen else "") + v, callback_data=f"fld:{k}")]
                                                  for k, v in FIELDS.items()] + [[Btn("Готово →", callback_data="fld:done")]]))
    elif kind == "reg":
        if arg == "done":
            await finish_onboarding(q.message, ctx, user)
        else:
            chosen = ctx.user_data.setdefault("regions", [])
            chosen.remove(arg) if arg in chosen else chosen.append(arg)
            keys = list(REGION_NAMES)
            await q.edit_message_reply_markup(Kb([[Btn(("✓ " if k in chosen else "") + REGION_NAMES[k], callback_data=f"reg:{k}")
                                                   for k in keys[i:i + 3]] for i in range(0, len(keys), 3)]
                                                 + [[Btn("Готово →", callback_data="reg:done")]]))
    elif kind in ("fav", "unfav"):
        res = T.favorites(s, user, "add" if kind == "fav" else "remove", arg)
        name = s.base[arg]["name"]
        if kind == "unfav":
            await q.message.reply_text(f"Убрано из избранного: {name}" if res.get("changed") else f"{name} уже не в избранном.")
            return
        info = T.deadline_info(T.view(s, user, arg), s.today)
        head = f"⭐ Добавлено в избранное: {name}" if res.get("changed") else f"⭐ {name} уже в избранном."
        if info["remind"]:
            tail, kb = f"Дедлайн подачи — {info['text']}. Напомню за 30, 7 и 1 день.", None
        elif info["kind"] == "past":
            tail, kb = f"Срок подачи в тетради уже прошёл ({info['text']}) — напоминать не о чем; новый цикл, скорее всего, ещё не объявлен.", None
        else:
            tail = (f"Точной даты в тетради нет ({info['text']}), поэтому напомнить не смогу. "
                    "Могу поставить задачу найти её на сайте.")
            kb = Kb([[Btn("📌 Найти дедлайн", callback_data=f"chk:{arg}")]])
        await q.message.reply_text(head + "\n" + tail, reply_markup=kb)
    elif kind == "chk":
        res = T.create_check(s, user, arg)
        ids = res.get("check_ids") or [T.create_check(s, user, arg, "сверить дедлайн и условия на официальной странице")["check_ids"][0]]
        await q.message.reply_text(f"📌 {s.base[arg]['name']}: задач на проверку — {len(ids)}. Открыть — /checks.")
        log.info("checks_created n=%d", len(ids))
    elif kind in ("ok", "drop", "nf"):
        status, note, answer_ = {"ok": ("confirmed", "пользователь подтвердил", "✅ Отмечено как проверенное."),
                                 "nf": ("not_found", "пользователь не нашёл дедлайн на сайте",
                                        "🤷 Понял, дедлайна нет. Оставлю «не указано»; при перепроверке страницы скажу, если он появится."),
                                 "drop": ("dropped", "снята пользователем", "Снято.")}[kind]
        done = s.resolve_check(int(arg), user, status, note)
        await q.edit_message_reply_markup(None)
        await q.message.reply_text(answer_ if done else "Уже закрыто.")
    elif kind in ("el1", "el0"):
        c = s.check(int(arg), user)
        if c and s.resolve_check(c["id"], user, "confirmed", "подхожу" if kind == "el1" else "не подхожу"):
            s.set_user_eligibility(user, c["scholarship_id"], "eligible" if kind == "el1" else "ineligible")
            await q.edit_message_reply_markup(None)
            await q.message.reply_text("✅ Запомнил: подходите — больше не буду предупреждать об условиях."
                                       if kind == "el1" else "⛔ Запомнил: не подходите — скрою её из подборок.")
        else:
            await q.message.reply_text("Уже закрыто.")
    elif kind == "fix":
        ctx.user_data["fixing"] = int(arg)
        await q.message.reply_text("Напишите дедлайн подачи в формате ДД.ММ.ГГГГ и, если хотите, откуда это известно.")
    elif kind == "forget":
        if arg == "yes":
            n = s.forget(user)
            ctx.user_data.clear()
            await q.message.reply_text(f"Удалено: профиль, избранное ({n['user_lists']}), исправления ({n['facts']}), "
                                       f"проверки ({n['bot_checks']}), реплики ({n['turns']}). Общая база стипендий не меняется.")
        else:
            await q.message.reply_text("Ничего не удалено.")


# ---------- свободный текст ----------

DATE_RX = re.compile(r"(\d{1,2})[./](\d{1,2})[./](20\d{2})")


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    s, user, text = store(ctx), uid(update), update.message.text or ""
    if ctx.user_data.get("onboarding") == "citizenship":
        if re.fullmatch(r"\s*[A-Za-z]{2}\s*", text):
            ctx.user_data["citizenship"] = text.strip().upper()
            ctx.user_data["onboarding"] = "fields"
            await ask_fields(update.message, ctx)
        else:
            await update.message.reply_text("Нужен двухбуквенный код страны латиницей, например KZ, UZ, BY.")
        return
    if "fixing" in ctx.user_data:
        await handle_fix(update, ctx, s, user, text)
        return
    if not s.has_consent(user):
        await cmd_start(update, ctx)
        return
    if s.spent_today(user) >= USER_DAILY_USD or s.spent_today() >= DAILY_USD:
        await update.message.reply_text("На сегодня лимит запросов к модели исчерпан. Команды /deadlines и /favorites работают без него.")
        return
    await ctx.bot.send_chat_action(update.effective_chat.id, ChatAction.TYPING)
    msg = await update.message.reply_text("…")
    last = {"t": 0.0, "text": ""}

    async def stream(partial: str) -> None:
        if time.monotonic() - last["t"] >= EDIT_EVERY_S and partial.strip() and partial != last["text"]:
            last.update(t=time.monotonic(), text=partial)
            try:
                await msg.edit_text(partial + " ▌", disable_web_page_preview=True)
            except BadRequest:
                pass

    async def status(note: str) -> None:
        if not last["text"] and note != last.get("status"):
            last["status"] = note
            try:
                await msg.edit_text(note)
            except BadRequest:
                pass

    session = f"{user}:1"
    history = s.nb.turns(session)
    reply = await answer(ctx.application.bot_data["llm"], s, user, text, history, on_text=stream, on_status=status)
    s.add_usage(user, reply.usd)
    s.nb.add_turn(session, "user", text)
    s.nb.add_turn(session, "assistant", reply.text)
    s.commit()
    ctx.user_data["needs_check"] = {**ctx.user_data.get("needs_check", {}), **reply.needs_check}
    rows = []
    picked = mentioned(s, reply)[:3]
    for sid, label in zip(picked, labels([s.base[x]["name"] for x in picked])):
        row = [Btn("⭐ " + label, callback_data=f"fav:{sid}")]
        if sid in reply.needs_check:
            row.append(Btn("📌 Проверить", callback_data=f"chk:{sid}"))
        rows.append(row)
    try:
        await msg.edit_text(reply.text or "…", disable_web_page_preview=True, reply_markup=Kb(rows) if rows else None)
    except BadRequest:
        await update.message.reply_text(reply.text, disable_web_page_preview=True, reply_markup=Kb(rows) if rows else None)
    log.info("answer trace=%s status=%s usd=%.5f", reply.trace_id, reply.status, reply.usd)


GENERIC = {"scholarship", "scholarships", "university", "universities", "excellence", "program", "programme",
           "master", "masters", "global", "international", "award", "awards", "stipendium", "study", "studies",
           "students", "student", "graduate", "fellowship", "government", "scholarship-program", "for", "the", "and",
           "erasmus", "mundus", "joint", "degree"}


def mentioned(s: Store, reply) -> list[str]:
    """Стипендии, названные в тексте ответа, в порядке упоминания — под ними кнопки ⭐ и 📌.
    Найденные инструментами, но не названные в ответе, кнопок не получают. Названной считается стипендия,
    чья ссылка есть в ответе, или у которой в ответе не меньше половины характерных слов названия: одно общее
    слово («DAAD») не делает названными все стипендии DAAD. На одно место в тексте — одна, лучшая по совпадению."""
    text = reply.text.lower()
    best: dict[int, tuple[float, str]] = {}
    for sid in dict.fromkeys(reply.scholarships):
        item = s.base[sid]
        urls = {item.get("official_url")} | {d.get("source_url") for d in item.get("application_deadlines") or []}
        at = [text.find(u.lower()) for u in urls if u and u.lower() in text]
        if at:
            pos, score = min(at), 2.0
        else:
            words = list(dict.fromkeys(w for w in re.findall(r"[a-zà-ÿ0-9]+", item["name"].lower())
                                       if len(w) >= 3 and w not in GENERIC))
            found = [text.find(w) for w in words if re.search(rf"(?<![a-zà-ÿ0-9]){re.escape(w)}(?![a-zà-ÿ0-9])", text)]
            score = len(found) / len(words) if words else 0.0
            if score < 0.5:
                continue
            pos = min(found)
        if pos not in best or score > best[pos][0]:     # одно место в тексте — одна стипендия
            best[pos] = (score, sid)
    return [sid for _, (_, sid) in sorted(best.items())]


def labels(names: list[str], n: int = 22) -> list[str]:
    """Подписи кнопок: короткие, но различимые — у совпавших начал показывается отличающаяся часть названия."""
    first = [short(x, n) for x in names]
    out = list(first)
    for i, x in enumerate(names):
        same = [y for j, y in enumerate(names) if j != i and first[j] == first[i] and y != x]
        if same and " " in x:
            k = 0
            while k < len(x) and all(k < len(y) and y[k] == x[k] for y in same):
                k += 1
            out[i] = short(x[:x.find(" ")] + " …" + x[k:].lstrip(" -–"), n)
    return out


async def handle_fix(update: Update, ctx, s: Store, user: str, text: str) -> None:
    cid = ctx.user_data.pop("fixing")
    c = s.check(cid, user)
    if not c:
        await update.message.reply_text("Эта задача уже закрыта. Открытые задачи — /checks.")
        return
    m = DATE_RX.search(text)
    if not m:
        ctx.user_data["fixing"] = cid                   # ждём дату дальше: кнопку нажимать заново не нужно
        await update.message.reply_text("Не понял дату. Напишите её в виде ДД.ММ.ГГГГ, например 15.03.2027.")
        return
    value = f"{m[3]}-{int(m[2]):02d}-{int(m[1]):02d}"
    res = T.correct_fact(s, user, c["scholarship_id"], "deadline", value, note=text[:200])
    if res.get("error"):
        await update.message.reply_text("Такой даты не бывает, проверьте.")
        ctx.user_data["fixing"] = cid
        return
    s.resolve_check(cid, user, "corrected", f"исправлено пользователем: {value}")
    d = res["card"]["deadline"]
    await update.message.reply_text(
        f"✏️ Записал ваше исправление: {value}. Официальное значение сохранено; "
        f"сейчас рабочий срок — {d.get('date')} ({d.get('status')}). При расхождении я показываю более ранний срок.")


# ---------- напоминания ----------

async def remind(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    s = store(ctx)
    sent = 0
    for user in s.users_with_favorites():
        for v in T.upcoming_deadlines(s, user, days=30, only_favorites=True)["items"]:
            d, left = v["deadline"]["date"], v["days_left"]
            threshold = next(t for t in (1, 7, 30) if left <= t)
            if s.reminder_sent(user, v["id"], d, threshold):
                continue
            try:
                await ctx.bot.send_message(int(user), f"⏰ Дедлайн подачи {v['name']}: {v['deadline_text']}. "
                                           f"Данные проверены {v['deadline'].get('checked_at')} — сверьте на сайте: "
                                           f"{v['official_url']}", disable_web_page_preview=True)
            except Exception as exc:
                log.warning("reminder_failed %s", type(exc).__name__)
                continue
            for t in (30, 7, 1):
                if t >= threshold:
                    s.mark_reminder(user, v["id"], d, t)
            sent += 1
    log.info("reminders sent=%d", sent)


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Любая ошибка обработчика — в лог с трассой и короткий ответ пользователю, а не молчание."""
    log.error("handler_error %s", type(ctx.error).__name__, exc_info=ctx.error)
    chat = getattr(update, "effective_chat", None)
    if chat:
        try:
            await ctx.bot.send_message(chat.id, "Что-то пошло не так, попробуйте ещё раз.")
        except Exception:
            pass


async def post_init(app: Application) -> None:
    await app.bot.set_my_commands([BotCommand("start", "начать / анкета"), BotCommand("deadlines", "ближайшие дедлайны"),
                                   BotCommand("favorites", "избранное"), BotCommand("checks", "что проверить"),
                                   BotCommand("profile", "профиль"), BotCommand("forget", "удалить мои данные"),
                                   BotCommand("help", "помощь")])


def main() -> None:
    load_dotenv(ROOT / ".env")
    handlers = [logging.StreamHandler()]
    if os.getenv("BOT_LOG", "data/bot.log"):
        (ROOT / os.getenv("BOT_LOG", "data/bot.log")).parent.mkdir(exist_ok=True)
        handlers.append(logging.FileHandler(ROOT / os.getenv("BOT_LOG", "data/bot.log"), encoding="utf-8"))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s", handlers=handlers)
    logging.getLogger("httpx").setLevel(logging.WARNING)        # не логировать URL с токеном бота
    from openai import AsyncOpenAI
    s = Store(ROOT / os.getenv("BOT_DB", "data/bot.sqlite"), ROOT / os.getenv("BOT_BASE", "data/bot_base.json"),
              today=today_local())
    # таймауты с запасом: короткий сбой сети до api.telegram.org не должен ронять запуск и опрос
    app = (Application.builder().token(os.environ["TELEGRAM_BOT_TOKEN"]).post_init(post_init)
           .connect_timeout(30).read_timeout(30).write_timeout(30).pool_timeout(30)
           .get_updates_connect_timeout(30).get_updates_read_timeout(60)
           .concurrent_updates(int(os.getenv("BOT_CONCURRENCY", "16"))).build())
    app.bot_data.update(store=s, llm=AsyncOpenAI(timeout=60, max_retries=2))
    for name, fn in (("start", cmd_start), ("help", cmd_help), ("profile", cmd_profile), ("favorites", cmd_favorites),
                     ("deadlines", cmd_deadlines), ("checks", cmd_checks), ("forget", cmd_forget)):
        app.add_handler(CommandHandler(name, fn))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_error_handler(on_error)
    app.job_queue.run_daily(remind, time=dtime(hour=10, tzinfo=TZ), name="reminders")
    log.info("bot started: %d scholarships, model %s", len(s.base), os.getenv("BOT_MODEL", "gpt-6.1-terra"))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
