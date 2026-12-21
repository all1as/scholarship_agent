"""Состояние бота: тетрадь L0–L3 в файле SQLite (общая база, ADR-005) + таблицы пользователя.

Таблицы бота живут в том же файле, что и тетрадь:
- bot_profiles — профиль и время согласия на его хранение (152-ФЗ); удаляется /forget;
- bot_checks — задачи «проверить» (передача человеку): что проверить, где, чем закончилось;
- bot_reminders — какие напоминания о дедлайнах уже отправлены (не повторять);
- bot_usage — расход на модель по пользователю и дню (лимит в сутки).
Факты о стипендиях общие; исправления пользователя — факты L1 с источником user:<id>, видны только ему (ADR-005).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

from ..bench_system import populate
from ..notebook import Notebook

BOT_SCHEMA = """
CREATE TABLE IF NOT EXISTS bot_profiles (user_id TEXT PRIMARY KEY, profile TEXT, consent_at TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS bot_checks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, scholarship_id TEXT, what TEXT, url TEXT, quote TEXT,
  status TEXT DEFAULT 'open', resolution TEXT, created_at TEXT, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS bot_reminders (user_id TEXT, scholarship_id TEXT, deadline TEXT, threshold INTEGER,
  sent_at TEXT, PRIMARY KEY (user_id, scholarship_id, deadline, threshold));
CREATE TABLE IF NOT EXISTS bot_usage (user_id TEXT, day TEXT, usd REAL, requests INTEGER, PRIMARY KEY (user_id, day));
CREATE TABLE IF NOT EXISTS bot_eligibility (user_id TEXT, scholarship_id TEXT, verdict TEXT, decided_at TEXT,
  PRIMARY KEY (user_id, scholarship_id));
"""
# Вид задачи на проверку определяет, какие ответы у неё бывают (кнопки в /checks):
#   deadline_missing — дедлайна на странице нет: «нашёл» (дата → исправление) / «не нашёл»;
#   deadline_verify  — дата устарела или конфликт: «верна» / «другая» (дата → исправление);
#   eligibility      — доступность для профиля не ясна: «подхожу» / «не подхожу» (запоминается);
#   other            — задача, поставленная моделью своими словами: «готово».
CHECK_KINDS = ("deadline_missing", "deadline_verify", "eligibility", "other")


class Store:
    def __init__(self, db_path: str | Path, base_path: str | Path, today: str | None = None):
        self.today = today or date.today().isoformat()
        self.nb = Notebook(str(db_path), clock=self.today)
        self.db: sqlite3.Connection = self.nb.db
        self.db.executescript(BOT_SCHEMA)
        if "kind" not in {r["name"] for r in self.db.execute("PRAGMA table_info(bot_checks)")}:
            self.db.execute("ALTER TABLE bot_checks ADD COLUMN kind TEXT DEFAULT 'other'")
        doc = json.loads(Path(base_path).read_text(encoding="utf-8"))
        self.base: dict[str, dict] = doc["scholarships"]
        self.base_note = (f"{sum(not v.get('withdrawn') for v in self.base.values())} стипендий с официальных страниц, "
                          + (f"перепроверено {doc['refreshed']}" if doc.get("refreshed") else "снимки от 2026-10-25")
                          + (f", поиск новых — {doc['discovered']}" if doc.get("discovered") else ""))
        self.db.execute("CREATE TABLE IF NOT EXISTS bot_meta (key TEXT PRIMARY KEY, value TEXT)")
        stamp = f"{doc.get('refreshed')}|{doc.get('discovered')}|{len(self.base)}"
        if not self.db.execute("SELECT 1 FROM l2_cards LIMIT 1").fetchone():
            with self.db:
                for sid, item in self.base.items():
                    populate(self.nb, sid, item)
                self.db.execute("INSERT OR REPLACE INTO bot_meta VALUES ('base_stamp', ?)", (stamp,))
        else:
            self.sync_base(stamp)
        self.db.commit()

    def sync_base(self, stamp: str) -> dict:
        """База обновилась (перепроверка, discovery) → тетрадь догоняет её, ничего не затирая (ADR-001, ADR-002):
        новые факты добавляются, у тех же фактов обновляется дата проверки, факты, которых больше нет на странице,
        получают статус superseded со следом в журнале. Исправления пользователей не трогаются."""
        r = self.db.execute("SELECT value FROM bot_meta WHERE key='base_stamp'").fetchone()
        if r and r["value"] == stamp:
            return {"synced": False}
        n = {"added_or_confirmed": 0, "superseded": 0, "scholarships": 0}
        with self.db:
            for sid, item in self.base.items():
                old = {f["id"] for f in self.nb.facts(sid) if f["source_type"] == "official"}
                keep = set()
                for field, facts in (("application_deadline", item.get("application_deadlines") or []),
                                     ("amount", [item["amount"]] if item.get("amount") else [])):
                    for f in facts:
                        value = f["date"] if field == "application_deadline" else {
                            k: f.get(k) for k in ("value", "currency", "period", "full_coverage")}
                        fid, _ = self.nb.add_fact(sid, field, value, source_type="official", quote=f.get("quote"),
                                                  page=f.get("page"), source_url=f.get("source_url"),
                                                  checked_at=f.get("checked_at") or self.today, cycle=f.get("cycle"),
                                                  scope=f.get("scope", "global"), scope_detail=f.get("scope_detail"))
                        keep.add(fid)
                        n["added_or_confirmed"] += 1
                for fid in old - keep:
                    self.nb.set_status(fid, "superseded", f"нет на странице при перепроверке {self.today}")
                    n["superseded"] += 1
                self.nb.recompute(sid)
                n["scholarships"] += 1
            self.db.execute("INSERT OR REPLACE INTO bot_meta VALUES ('base_stamp', ?)", (stamp,))
        return {"synced": True, **n}

    # ---------- время ----------
    def set_today(self, today: str) -> None:
        """«Сегодня» для статусов свежести и срочности. Карточки пересчитываются при чтении."""
        self.today = self.nb.clock = today

    # ---------- профиль ----------
    def profile(self, user: str) -> dict | None:
        r = self.db.execute("SELECT profile FROM bot_profiles WHERE user_id=?", (user,)).fetchone()
        return json.loads(r["profile"]) if r else None

    def has_consent(self, user: str) -> bool:
        r = self.db.execute("SELECT consent_at FROM bot_profiles WHERE user_id=?", (user,)).fetchone()
        return bool(r and r["consent_at"])

    def give_consent(self, user: str) -> None:
        with self.db:
            self.db.execute("INSERT INTO bot_profiles VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET consent_at=excluded.consent_at",
                            (user, json.dumps({}), self.today, self.today))

    def save_profile(self, user: str, profile: dict) -> None:
        with self.db:
            self.db.execute("UPDATE bot_profiles SET profile=?, updated_at=? WHERE user_id=?",
                            (json.dumps(profile, ensure_ascii=False), self.today, user))

    def forget(self, user: str) -> dict:
        """Удаление всех данных пользователя: профиль, избранное, задачи, напоминания, исправления (вместе с журналом),
        реплики. Общая база стипендий не меняется."""
        touched = [r["scholarship_id"] for r in self.db.execute(
            "SELECT DISTINCT scholarship_id FROM l1_facts WHERE source_url=?", (f"user:{user}",))]
        with self.db:
            ids = [r["id"] for r in self.db.execute("SELECT id FROM l1_facts WHERE source_url=?", (f"user:{user}",))]
            for fid in ids:
                self.db.execute("DELETE FROM l1_events WHERE fact_id=?", (fid,))
            n_facts = self.db.execute("DELETE FROM l1_facts WHERE source_url=?", (f"user:{user}",)).rowcount
            n = {"facts": n_facts}
            for table, col in (("bot_profiles", "user_id"), ("bot_checks", "user_id"), ("bot_reminders", "user_id"),
                               ("bot_usage", "user_id"), ("user_lists", "user_id"), ("bot_eligibility", "user_id")):
                n[table] = self.db.execute(f"DELETE FROM {table} WHERE {col}=?", (user,)).rowcount
            n["turns"] = self.db.execute("DELETE FROM sessions WHERE session_id LIKE ?", (f"{user}:%",)).rowcount
            self.db.execute("DELETE FROM session_summary WHERE session_id LIKE ?", (f"{user}:%",))
            for sid in touched:
                self.nb.recompute(sid)
        return n

    # ---------- задачи «проверить» (передача человеку) ----------
    def add_check(self, user: str, sid: str, what: str, url: str, quote: str, kind: str = "other") -> int:
        assert kind in CHECK_KINDS, kind
        open_ = self.db.execute("SELECT id FROM bot_checks WHERE user_id=? AND scholarship_id=? AND kind=? AND status='open'"
                                + (" AND what=?" if kind == "other" else ""),
                                (user, sid, kind, *([what] if kind == "other" else []))).fetchone()
        if open_:
            return open_["id"]
        with self.db:
            cur = self.db.execute("INSERT INTO bot_checks (user_id, scholarship_id, what, url, quote, created_at, kind) "
                                  "VALUES (?,?,?,?,?,?,?)", (user, sid, what, url, quote, self.today, kind))
        return cur.lastrowid

    # ---------- доступность, проверенная самим пользователем ----------
    def user_eligibility(self, user: str, sid: str) -> str | None:
        r = self.db.execute("SELECT verdict FROM bot_eligibility WHERE user_id=? AND scholarship_id=?", (user, sid)).fetchone()
        return r["verdict"] if r else None

    def set_user_eligibility(self, user: str, sid: str, verdict: str) -> None:
        assert verdict in ("eligible", "ineligible")
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO bot_eligibility VALUES (?,?,?,?)", (user, sid, verdict, self.today))

    def checks(self, user: str, status: str = "open") -> list[dict]:
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM bot_checks WHERE user_id=? AND status=? ORDER BY id", (user, status))]

    def check(self, check_id: int, user: str) -> dict | None:
        r = self.db.execute("SELECT * FROM bot_checks WHERE id=? AND user_id=?", (check_id, user)).fetchone()
        return dict(r) if r else None

    def resolve_check(self, check_id: int, user: str, status: str, resolution: str) -> bool:
        with self.db:
            return self.db.execute(
                "UPDATE bot_checks SET status=?, resolution=?, resolved_at=? WHERE id=? AND user_id=? AND status='open'",
                (status, resolution, self.today, check_id, user)).rowcount == 1

    # ---------- напоминания ----------
    def reminder_sent(self, user: str, sid: str, deadline: str, threshold: int) -> bool:
        return bool(self.db.execute("SELECT 1 FROM bot_reminders WHERE user_id=? AND scholarship_id=? AND deadline=? AND threshold=?",
                                    (user, sid, deadline, threshold)).fetchone())

    def mark_reminder(self, user: str, sid: str, deadline: str, threshold: int) -> None:
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO bot_reminders VALUES (?,?,?,?,?)", (user, sid, deadline, threshold, self.today))

    def users_with_favorites(self) -> list[str]:
        return [r["user_id"] for r in self.db.execute(
            "SELECT DISTINCT l.user_id FROM user_lists l JOIN bot_profiles p ON p.user_id=l.user_id")]

    # ---------- расход ----------
    def add_usage(self, user: str, usd: float) -> None:
        with self.db:
            self.db.execute("INSERT INTO bot_usage VALUES (?,?,?,1) ON CONFLICT(user_id, day) DO UPDATE SET "
                            "usd=usd+excluded.usd, requests=requests+1", (user, self.today, usd))

    def spent_today(self, user: str | None = None) -> float:
        q, args = "SELECT COALESCE(SUM(usd),0) s FROM bot_usage WHERE day=?", [self.today]
        if user:
            q, args = q + " AND user_id=?", [*args, user]
        return float(self.db.execute(q, args).fetchone()["s"])

    def commit(self) -> None:
        self.db.commit()
