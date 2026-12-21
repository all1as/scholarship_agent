"""Бот без сети: инструменты поверх тетради, исправления, удаление данных, проверки, цикл модели на заглушке."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

from harness.bot import llm, tools as T
from harness.bot.store import Store

BASE = {"scholarships": {
    "alpha": {"id": "alpha", "name": "Alpha Excellence Scholarship", "country": "Germany", "type": "foundation",
              "official_url": "https://alpha.example/apply", "pages_failed": [],
              "application_deadlines": [{"date": "2027-01-15", "granularity": "day", "cycle": "2027/28", "scope": "global",
                                         "scope_detail": None, "quote": "Apply by 15 January 2027", "page": "alpha/1.txt",
                                         "source_url": "https://alpha.example/apply", "checked_at": "2026-12-19"}],
              "other_dates": [{"type": "results", "date": "2027-04", "quote": "Results in April 2027"}],
              "amount": {"value": 1200, "currency": "EUR", "period": "month", "full_coverage": None,
                         "quote": "EUR 1,200 per month", "page": "alpha/1.txt",
                         "source_url": "https://alpha.example/apply", "checked_at": "2026-12-19"},
              "eligibility_rules": [{"field": "citizenship", "policy": "exclude", "countries": ["RU"],
                                     "quote": "Citizens of Russia are not eligible"}]},
    "beta": {"id": "beta", "name": "Beta University Award", "country": "UK", "type": "university",
             "official_url": "https://beta.example", "pages_failed": [], "application_deadlines": [],
             "other_dates": [], "amount": None, "eligibility_rules": []}}}


class BotToolsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        base = Path(self.dir.name) / "base.json"
        base.write_text(json.dumps(BASE), encoding="utf-8")
        self.s = Store(Path(self.dir.name) / "bot.sqlite", base, today="2026-12-20")
        self.s.give_consent("u1")
        T.set_profile(self.s, "u1", citizenship="ru", regions=["EU"])
        llm.TRACE_LOG = Path(self.dir.name) / "traces.jsonl"

    def tearDown(self):
        self.s.db.close()
        self.dir.cleanup()

    def test_view_flags_and_eligibility(self):
        v = T.view(self.s, "u1", "alpha", full=True)
        self.assertEqual(v["deadline"]["date"], "2027-01-15")
        self.assertEqual(v["eligibility_for_profile"], "ineligible")
        self.assertTrue(any("недоступна" in c for c in v["needs_check"]))
        self.assertEqual(v["other_dates"][0]["type"], "results")
        beta = T.view(self.s, "u1", "beta")
        self.assertEqual(beta["deadline"]["status"], "не указано")
        self.assertTrue(beta["needs_check"])

    def test_search_hides_ineligible_by_default(self):
        self.assertEqual(T.search_scholarships(self.s, "u1", country="Германия")["found"], 0)
        self.assertEqual(T.search_scholarships(self.s, "u1", country="Германия", include_ineligible=True)["found"], 1)

    def test_correction_is_personal_and_earlier_wins(self):
        res = T.correct_fact(self.s, "u1", "alpha", "deadline", "2027-01-10", note="сказали в приёмной")
        self.assertEqual(res["card"]["deadline"]["date"], "2027-01-10")
        self.assertEqual(res["card"]["deadline"]["status"], "конфликт")
        self.assertEqual(T.view(self.s, "u2", "alpha")["deadline"]["date"], "2027-01-15")   # другой пользователь не видит
        self.assertEqual(T.correct_fact(self.s, "u1", "alpha", "deadline", "2027-02-30")["error"], "bad_date")

    def test_checks_split_by_kind_and_user_eligibility(self):
        T.correct_fact(self.s, "u1", "alpha", "deadline", "2027-01-10")      # конфликт → дату надо сверить
        ids = T.create_check(self.s, "u1", "alpha")["check_ids"]           # кнопка «Проверить»: по задаче на вопрос
        kinds = [c["kind"] for c in self.s.checks("u1")]
        self.assertEqual(sorted(kinds), ["deadline_verify", "eligibility"])
        self.assertEqual(T.create_check(self.s, "u1", "alpha")["check_ids"], ids)   # без дублей
        self.assertEqual([c["kind"] for c in self.s.checks("u1") if c["scholarship_id"] == "alpha"].count("eligibility"), 1)
        T.create_check(self.s, "u1", "beta")                                  # дедлайна нет + условия не указаны
        self.assertEqual(sorted(c["kind"] for c in self.s.checks("u1") if c["scholarship_id"] == "beta"),
                         ["deadline_missing", "eligibility"])
        # пользователь проверил условия сам: его решение заменяет вывод по странице и снимает предупреждение
        self.s.set_user_eligibility("u1", "alpha", "eligible")
        v = T.view(self.s, "u1", "alpha")
        self.assertEqual(v["eligibility_for_profile"], "eligible_by_user")
        self.assertFalse([i for i in v["check_items"] if i["kind"] == "eligibility"])
        self.assertEqual(T.search_scholarships(self.s, "u1", country="Германия")["found"], 1)

    def test_checks_and_forget(self):
        T.favorites(self.s, "u1", "add", "alpha")
        cid = T.create_check(self.s, "u1", "beta", "найти дедлайн")["check_ids"][0]
        self.assertEqual(T.create_check(self.s, "u1", "beta", "найти дедлайн")["check_ids"][0], cid)   # без дублей
        self.assertTrue(self.s.resolve_check(cid, "u1", "confirmed", "ok"))
        self.assertFalse(self.s.resolve_check(cid, "u1", "confirmed", "ok"))
        self.s.set_user_eligibility("u1", "alpha", "ineligible")
        T.correct_fact(self.s, "u1", "alpha", "deadline", "2027-01-10")
        n = self.s.forget("u1")
        self.assertEqual((n["facts"], n["user_lists"], n["bot_profiles"], n["bot_eligibility"]), (1, 1, 1, 1))
        self.assertIsNone(self.s.profile("u1"))
        self.assertEqual(T.view(self.s, "u1", "alpha")["deadline"]["date"], "2027-01-15")

    def test_sync_base_after_refresh(self):
        """Перепроверка: новая дата добавляется, старая уходит в superseded, неизменные факты не дублируются,
        исправление пользователя остаётся; новая стипендия из discovery появляется в тетради."""
        T.correct_fact(self.s, "u1", "beta", "deadline", "2027-03-01")
        doc = json.loads(json.dumps(BASE))
        doc["scholarships"]["alpha"]["application_deadlines"][0].update(date="2027-01-20", quote="Apply by 20 January 2027",
                                                                         checked_at="2026-12-20")
        doc["scholarships"]["gamma"] = {**doc["scholarships"]["beta"], "id": "gamma", "name": "Gamma Discovered Award"}
        doc["refreshed"] = "2026-12-20"
        path = Path(self.dir.name) / "base2.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        self.s.db.close()
        s2 = Store(Path(self.dir.name) / "bot.sqlite", path, today="2026-12-20")
        try:
            facts = s2.nb.facts("alpha", "application_deadline", active_only=False)
            self.assertEqual(sorted((f["value"], f["status"]) for f in facts),
                             [("2027-01-15", "superseded"), ("2027-01-20", "active")])
            self.assertEqual(T.view(s2, "u1", "alpha")["deadline"]["date"], "2027-01-20")
            self.assertEqual(T.view(s2, "u1", "beta")["deadline"]["date"], "2027-03-01")      # исправление на месте
            self.assertIn("gamma", s2.base)
            self.assertIsNotNone(s2.nb.card("gamma"))
            self.assertFalse(s2.sync_base(f"2026-12-20|None|{len(s2.base)}")["synced"])     # повторно не синхронизирует
        finally:
            s2.db.close()
            self.s = Store(Path(self.dir.name) / "bot.sqlite", path, today="2026-12-20")

    def test_withdrawn_record(self):
        """Снятая запись: не ищется и не попадает в сроки, но в избранном открывается с причиной и без напоминаний."""
        T.favorites(self.s, "u1", "add", "alpha")
        self.s.base["alpha"]["withdrawn"] = "не официальная страница"
        try:
            self.assertNotIn("alpha", [r["id"] for r in T.search_scholarships(self.s, "u1")["items"]])
            v = T.view(self.s, "u1", "alpha")
            self.assertEqual(v["withdrawn"], "не официальная страница")
            self.assertFalse(v["deadline"]["can_remind"])
            self.assertNotIn("alpha", [r["id"] for r in T.upcoming_deadlines(self.s, "u1", days=400)["items"]])
        finally:
            del self.s.base["alpha"]["withdrawn"]

    def test_ru_excluded_by_discovery_check(self):
        """Проверка страницы при discovery нашла закрытый список стран без России → для гражданина РФ «недоступна»."""
        T.set_profile(self.s, "u1", citizenship="RU")
        self.s.base["alpha"]["profile_check"] = {"ru_excluded": True, "ru_quote": "citizens of Commonwealth countries"}
        try:
            self.assertEqual(T.view(self.s, "u1", "alpha")["eligibility_for_profile"], "ineligible")
            T.set_profile(self.s, "u2", citizenship="KZ")
            self.assertNotEqual(T.view(self.s, "u2", "alpha")["eligibility_for_profile"], "ineligible")
        finally:
            del self.s.base["alpha"]["profile_check"]

    def test_upcoming(self):
        T.favorites(self.s, "u1", "add", "alpha")
        res = T.upcoming_deadlines(self.s, "u1", days=30, only_favorites=True)
        self.assertEqual([(r["id"], r["days_left"]) for r in res["items"]], [("alpha", 26)])
        T.favorites(self.s, "u1", "add", "beta")                     # без даты — не в списке и без напоминания
        self.assertEqual([r["id"] for r in T.upcoming_deadlines(self.s, "u1", 30, True)["items"]], ["alpha"])

    def test_deadline_info_only_exact_future_dates_remind(self):
        info = lambda d, c=None: T.deadline_info({"deadline": {"date": d, "cycle": c}}, "2026-12-20")
        self.assertEqual(info(None)["remind"], False)
        self.assertEqual(info("2027-01-15")["text"], "15 января 2027 (через 26 дн.)")
        self.assertTrue(info("2027-01-15")["remind"])
        self.assertEqual(info("2026-12-21")["when"], "завтра")
        self.assertEqual(info("2026-12-20")["when"], "сегодня")
        self.assertFalse(info("2026-02-16")["remind"])
        self.assertIn("срок прошёл", info("2026-02-16")["text"])
        self.assertEqual(info("--01-15")["kind"], "no_year")                         # год неизвестен — не напоминаем
        self.assertTrue(info("--01-15", "2027/28")["remind"])                       # цикл известен — год достраивается
        self.assertEqual((info("2027-03")["kind"], info("2027-03")["remind"]), ("month", False))
        self.assertEqual(info("2026-10")["kind"], "past")
        self.assertFalse(T.view(self.s, "u1", "beta")["deadline"]["can_remind"])

    def test_answer_loop_with_tools_and_streaming(self):
        def chunk(content=None, calls=None, usage=None):
            choices = [] if usage else [NS(delta=NS(content=content, tool_calls=calls))]
            return NS(choices=choices, usage=usage)

        usage = NS(prompt_tokens=1000, completion_tokens=100, prompt_tokens_details=NS(cached_tokens=800))
        call = NS(index=0, id="c1", function=NS(name="get_scholarship", arguments='{"id": "alpha"}'))
        rounds = [[chunk(calls=[call]), chunk(usage=usage)],
                  [chunk("Дедлайн Alpha — "), chunk("15 января 2027."), chunk(usage=usage)]]

        class Stream:
            def __init__(self, items):
                self.items = iter(items)

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.items)
                except StopIteration:
                    raise StopAsyncIteration

        class Client:
            def __init__(self):
                self.chat = NS(completions=self)
                self.calls = []

            async def create(self, **kw):
                self.calls.append(kw)
                return Stream(rounds[len(self.calls) - 1])

        seen = []

        async def on_text(t):
            seen.append(t)

        client = Client()
        reply = asyncio.run(llm.answer(client, self.s, "u1", "Какой дедлайн у Alpha?", [], on_text))
        self.assertEqual(reply.text, "Дедлайн Alpha — 15 января 2027.")
        self.assertEqual(reply.scholarships, ["alpha"])
        self.assertIn("alpha", reply.needs_check)
        self.assertEqual(seen[-1], reply.text)
        self.assertEqual(client.calls[1]["messages"][-1]["role"], "tool")
        trace = json.loads(llm.TRACE_LOG.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual([t["name"] for t in trace["steps"][0]["tools"]], ["get_scholarship"])
        self.assertNotIn("Какой дедлайн", json.dumps(trace, ensure_ascii=False))   # текст вопроса не логируется
        self.assertIsNotNone(trace["ttft_ms"])
        self.assertGreater(reply.usd, 0)


if __name__ == "__main__":
    unittest.main()


class MentionedTest(unittest.TestCase):
    """Кнопки под ответом: только названные стипендии, без дублей по общему слову (DAAD), различимые подписи."""

    def test_shared_word_does_not_mark_sibling(self):
        from harness.bot.app import labels, mentioned
        base = {
            "daad_stem": {"name": "DAAD Study Scholarships for STEM disciplines", "official_url": "https://daad.de/db?detail=1"},
            "daad_all": {"name": "DAAD Study Scholarships - Master Studies for All Academic Disciplines",
                         "official_url": "https://daad.de/db?detail=2"},
            "secai": {"name": "SECAI-Stipendium", "official_url": "https://secai.org/students/scholarships"},
            "ds": {"name": "Deutschlandstipendium", "official_url": "https://www.deutschlandstipendium.de/en.html"},
        }
        text = ("В тетради 21 вариант.\n\n• DAAD STEM — 992 €/мес. https://daad.de/db?detail=1\n\n"
                "• SECAI — 934 €/мес.\n\n• Deutschlandstipendium — 300 €/мес.")
        reply = NS(text=text, scholarships=["daad_stem", "daad_all", "secai", "ds", "daad_stem"])
        self.assertEqual(mentioned(NS(base=base), reply), ["daad_stem", "secai", "ds"])
        # без ссылки: «DAAD STEM» — 2 из 3 характерных слов, у соседки только «daad»
        reply = NS(text="• DAAD STEM — 992 €/мес.", scholarships=["daad_all", "daad_stem"])
        self.assertEqual(mentioned(NS(base=base), reply), ["daad_stem"])
        a, b = labels([base["daad_stem"]["name"], base["daad_all"]["name"]])
        self.assertNotEqual(a, b)


class SmallFixesTest(unittest.TestCase):
    def test_month_only_deadline_in_current_month_is_not_past(self):
        """Срок «декабрь 2026» 21 декабря ещё впереди: поиск его не прячет (как /deadlines)."""
        doc = json.loads(json.dumps(BASE))
        doc["scholarships"]["alpha"]["application_deadlines"][0].update(date="2026-12", quote="Deadline: December 2026")
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "base.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            s = Store(Path(d) / "bot.sqlite", path, today="2026-12-21")
            try:
                self.assertIn("alpha", [r["id"] for r in T.search_scholarships(s, "u1")["items"]])
                s.set_today("2027-01-02")
                self.assertNotIn("alpha", [r["id"] for r in T.search_scholarships(s, "u1")["items"]])
            finally:
                s.db.close()

    def test_today_follows_bot_timezone(self):
        """«Сегодня» — по часовому поясу бота, а не сервера."""
        from datetime import datetime
        from harness.bot import app
        self.assertEqual(app.today_local(), datetime.now(app.TZ).date().isoformat())

    def test_bad_date_keeps_waiting_for_date(self):
        """Опечатка в дате: подсказка без несуществующей кнопки, ожидание даты не сбрасывается."""
        from harness.bot import app
        sent = []

        class Msg:
            async def reply_text(self, t, **kw):
                sent.append(t)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "base.json"
            path.write_text(json.dumps(BASE), encoding="utf-8")
            s = Store(Path(d) / "bot.sqlite", path, today="2026-12-21")
            try:
                cid = s.add_check("u1", "alpha", "сверить дедлайн", "https://example.org", "", kind="deadline_verify")
                ctx = NS(user_data={"fixing": cid})
                asyncio.run(app.handle_fix(NS(message=Msg()), ctx, s, "u1", "15 марта"))
                self.assertEqual(ctx.user_data.get("fixing"), cid)
                self.assertNotIn("Неверно", sent[-1])
                self.assertIn("ДД.ММ.ГГГГ", sent[-1])
            finally:
                s.db.close()


class EnvFileTest(unittest.TestCase):
    def test_settings_from_env_file_apply(self):
        """Настройки, которые модули берут при загрузке, приходят из .env (раньше .env читался только в main())."""
        import os
        import subprocess
        import sys
        with tempfile.TemporaryDirectory() as d:
            env_file = Path(d) / ".env"
            env_file.write_text("BOT_TZ=Asia/Tokyo\nBOT_MODEL=xxx\nBOT_REASONING=low\nBOT_USER_DAILY_USD=9\n"
                                "BOT_DAILY_USD=11\nBOT_TRACE_LOG=data/t.jsonl\n", encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("BOT_")}
            env["BOT_ENV_FILE"] = str(env_file)
            code = ("from harness.bot import app, llm; print(app.TZ.key, app.USER_DAILY_USD, app.DAILY_USD, "
                    "llm.MODEL, llm.REASONING, llm.TRACE_LOG.name)")
            out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                                 cwd=Path(__file__).resolve().parents[1], timeout=120)
            self.assertEqual(out.stdout.split(), ["Asia/Tokyo", "9.0", "11.0", "xxx", "low", "t.jsonl"], out.stderr[-500:])
            # переменная окружения важнее .env
            env["BOT_MODEL"] = "from-env"
            out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                                 cwd=Path(__file__).resolve().parents[1], timeout=120)
            self.assertEqual(out.stdout.split()[3], "from-env", out.stderr[-500:])
