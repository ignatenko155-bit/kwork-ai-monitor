"""Модуль работы с SQLite хранилищем."""
from __future__ import annotations
import sqlite3, json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, Any

DB_PATH = Path(__file__).resolve().parent / "seen.db"
HANDLED = ("sent", "sent_ai_error", "garbage", "skipped")
COLS = [("budget","TEXT"),("created_at","TEXT"),("url","TEXT"),("status","TEXT DEFAULT 'found'"),("updated_at","TEXT"),("notified","INTEGER DEFAULT 0"),("replied","INTEGER DEFAULT 0"),("description","TEXT"),("ai_score","TEXT"),("ai_fit","TEXT"),("ai_reason","TEXT"),("ai_draft","TEXT"),("ai_verdict","TEXT"),("ai_risk","TEXT"),("ai_draft_reply","TEXT"),("ai_price","TEXT"),("ai_term","TEXT")]

def get_db(db_path=None):
    c = sqlite3.connect(db_path if db_path is not None else DB_PATH)
    c.row_factory = sqlite3.Row
    return c

def init_db(db_path=None):
    conn = get_db(db_path)
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, title TEXT, url TEXT, first_seen TEXT, status TEXT DEFAULT 'found', notified INTEGER DEFAULT 0, ai_verdict TEXT, ai_score TEXT, ai_risk TEXT, ai_reason TEXT, updated_at TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE IF NOT EXISTS ai_cache (project_id TEXT PRIMARY KEY, content_hash TEXT, response TEXT, created_at TEXT)")
        conn.execute("""CREATE TABLE IF NOT EXISTS user_settings (
            chat_id INTEGER PRIMARY KEY,
            is_active INTEGER DEFAULT 1,
            include_keywords TEXT DEFAULT '[]',
            exclude_keywords TEXT DEFAULT '[]',
            min_budget INTEGER DEFAULT 0,
            min_ai_score INTEGER DEFAULT 5,
            user_stack TEXT DEFAULT ''
        )""")
        conn.execute("""CREATE TABLE IF NOT EXISTS user_stats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER,
            date TEXT,
            checked INTEGER DEFAULT 0,
            filtered INTEGER DEFAULT 0,
            ai_passed INTEGER DEFAULT 0
        )""")
        conn.commit()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(seen)").fetchall()}
        for n, t in COLS:
            if n not in cols:
                try: conn.execute(f"ALTER TABLE seen ADD COLUMN {n} {t}"); conn.commit()
                except Exception: pass
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('paused', '0')")
        conn.commit()
    finally: conn.close()

def is_handled(pid, db_path=None):
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT status, notified FROM seen WHERE id = ?", (str(pid),)).fetchone()
        return bool(r and (r["notified"] == 1 or r["status"] in HANDLED))
    finally: conn.close()

def mark_seen(p, status="found", notified=0, db_path=None):
    now = datetime.now(timezone.utc).isoformat()
    b = getattr(p, "budget", "") or getattr(p, "price_text", "")
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT first_seen, status, notified FROM seen WHERE id = ?", (str(p.id),)).fetchone()
        # Уже обработанный проект защищаем от перезаписи статуса/флага уведомления
        if r and (r["notified"] == 1 or r["status"] in HANDLED):
            return
        fs = r["first_seen"] if r and r["first_seen"] else now
        d = getattr(p, "description", "") or ""
        conn.execute("INSERT INTO seen (id, title, url, budget, description, first_seen, status, notified, updated_at) VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title, url=excluded.url, budget=excluded.budget, description=excluded.description, status=excluded.status, notified=MAX(seen.notified, excluded.notified), updated_at=excluded.updated_at", (str(p.id), getattr(p, "title", ""), getattr(p, "url", ""), b, d, fs, status, notified, now))
        conn.commit()
    finally: conn.close()

def set_ai_fields(pid, fit, reason, draft, verdict="", risk="", draft_reply="", score=5, price="", term="", db_path=None):
    now = datetime.now(timezone.utc).isoformat()
    conn = get_db(db_path)
    try:
        cur = conn.execute("UPDATE seen SET ai_fit=?, ai_reason=?, ai_draft=?, ai_verdict=?, ai_risk=?, ai_draft_reply=?, ai_score=?, ai_price=?, ai_term=?, updated_at=? WHERE id=?", (fit, reason, draft, verdict, risk, draft_reply, str(score), price, term, now, str(pid)))
        if cur.rowcount == 0:
            conn.execute("INSERT INTO seen (id, first_seen, ai_fit, ai_reason, ai_draft, ai_verdict, ai_risk, ai_draft_reply, ai_score, ai_price, ai_term, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (str(pid), now, fit, reason, draft, verdict, risk, draft_reply, str(score), price, term, now))
        conn.commit()
    finally: conn.close()

def get_meta(key, default="", db_path=None):
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return r["value"] if r else default
    finally: conn.close()

def set_meta(key, value, db_path=None):
    conn = get_db(db_path)
    try:
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
        conn.commit()
    finally: conn.close()

def is_paused(db_path=None): return get_meta("paused", "0", db_path) == "1"
def set_paused(paused, db_path=None): set_meta("paused", "1" if paused else "0", db_path)
def count_seen(db_path=None):
    conn = get_db(db_path)
    try: return conn.execute("SELECT COUNT(*) as cnt FROM seen").fetchone()["cnt"]
    finally: conn.close()
def count_today(db_path=None):
    dt = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_db(db_path)
    try: return conn.execute("SELECT COUNT(*) as cnt FROM seen WHERE first_seen LIKE ?", (f"{dt}%",)).fetchone()["cnt"]
    finally: conn.close()
def count_by_status(db_path=None):
    conn = get_db(db_path)
    try: return {r["status"]: r["cnt"] for r in conn.execute("SELECT status, COUNT(*) as cnt FROM seen GROUP BY status").fetchall()}
    finally: conn.close()
def cache_get(pid, content_hash, db_path=None):
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT response FROM ai_cache WHERE project_id = ? AND content_hash = ?", (str(pid), str(content_hash))).fetchone()
        return json.loads(r["response"]) if r and r["response"] else None
    except Exception: return None
    finally: conn.close()
def cache_set(pid, content_hash, resp_data, db_path=None):
    now = datetime.now(timezone.utc).isoformat()
    conn = get_db(db_path)
    try:
        conn.execute("INSERT INTO ai_cache (project_id, content_hash, response, created_at) VALUES (?, ?, ?, ?) ON CONFLICT(project_id) DO UPDATE SET content_hash=excluded.content_hash, response=excluded.response, created_at=excluded.created_at", (str(pid), str(content_hash), json.dumps(resp_data, ensure_ascii=False), now))
        conn.commit()
    except Exception: pass
    finally: conn.close()
def get_today_ai_calls_count(db_path=None):
    dt = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_db(db_path)
    try: return conn.execute("SELECT COUNT(*) as cnt FROM ai_cache WHERE created_at LIKE ?", (f"{dt}%",)).fetchone()["cnt"]
    except Exception: return 0
    finally: conn.close()


# ---------------------- Динамические настройки пользователя ----------------------

def _settings_defaults() -> dict:
    """Базовые дефолты (используются, если filters.json недоступен)."""
    return {
        "is_active": 1,
        "include_keywords": [],
        "exclude_keywords": [],
        "min_budget": 0,
        "min_ai_score": 5,
        "user_stack": "",
    }


def ensure_user_settings(chat_id: int, defaults: dict | None = None, db_path=None) -> None:
    """Создаёт запись настроек с дефолтами, если её ещё нет."""
    if defaults is None:
        defaults = _settings_defaults()
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT chat_id FROM user_settings WHERE chat_id = ?", (chat_id,)).fetchone()
        if not r:
            conn.execute(
                "INSERT INTO user_settings (chat_id, is_active, include_keywords, exclude_keywords, min_budget, min_ai_score, user_stack) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (chat_id, int(defaults.get("is_active", 1)),
                 json.dumps(defaults.get("include_keywords", []), ensure_ascii=False),
                 json.dumps(defaults.get("exclude_keywords", []), ensure_ascii=False),
                 int(defaults.get("min_budget", 0) or 0),
                 int(defaults.get("min_ai_score", 5) or 5),
                 defaults.get("user_stack", "")),
            )
            conn.commit()
    finally:
        conn.close()


def sync_settings_from_defaults(chat_id: int, defaults: dict, db_path=None) -> None:
    """Заполняет пустые поля существующей записи значениями из defaults (из filters.json).
    Не перезаписывает поля, которые пользователь уже заполнил осознанно."""
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT is_active, include_keywords, exclude_keywords, min_budget, min_ai_score, user_stack FROM user_settings WHERE chat_id = ?", (chat_id,)).fetchone()
        if not r:
            return

        def _loads(key):
            try:
                val = json.loads(r[key])
                return val if isinstance(val, list) else []
            except Exception:
                return []

        updates: list[str] = []
        if not _loads("include_keywords") and defaults.get("include_keywords"):
            updates.append(("include_keywords", json.dumps(defaults["include_keywords"], ensure_ascii=False)))
        if not _loads("exclude_keywords") and defaults.get("exclude_keywords"):
            updates.append(("exclude_keywords", json.dumps(defaults["exclude_keywords"], ensure_ascii=False)))
        if not (r["min_budget"] or 0) and defaults.get("min_budget"):
            updates.append(("min_budget", str(int(defaults["min_budget"]))))
        if not r["user_stack"] and defaults.get("user_stack"):
            updates.append(("user_stack", defaults["user_stack"]))

        if updates:
            set_clause = ", ".join(f"{key} = ?" for key, _ in updates)
            values = [v for _, v in updates] + [chat_id]
            conn.execute(f"UPDATE user_settings SET {set_clause} WHERE chat_id = ?", values)
            conn.commit()
    finally:
        conn.close()


def get_user_settings(chat_id: int, db_path=None) -> dict:
    """Возвращает словарь настроек пользователя (с дефолтами при отсутствии записи)."""
    ensure_user_settings(chat_id, db_path)
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT is_active, include_keywords, exclude_keywords, min_budget, min_ai_score, user_stack FROM user_settings WHERE chat_id = ?", (chat_id,)).fetchone()
        if not r:
            return _settings_defaults()
        def _loads(key):
            try:
                val = json.loads(r[key])
                return val if isinstance(val, list) else []
            except Exception:
                return []
        return {
            "is_active": bool(r["is_active"]),
            "include_keywords": _loads("include_keywords"),
            "exclude_keywords": _loads("exclude_keywords"),
            "min_budget": int(r["min_budget"] or 0),
            "min_ai_score": int(r["min_ai_score"] or 5),
            "user_stack": r["user_stack"] or "",
        }
    finally:
        conn.close()


def set_user_setting(chat_id: int, key: str, value, db_path=None) -> None:
    """Сохраняет одно поле настроек (ключевые списки сериализуются в JSON)."""
    ensure_user_settings(chat_id, db_path)
    if key in ("include_keywords", "exclude_keywords") and isinstance(value, (list, tuple)):
        value = json.dumps(list(value), ensure_ascii=False)
    conn = get_db(db_path)
    try:
        conn.execute(f"UPDATE user_settings SET {key} = ? WHERE chat_id = ?", (value, chat_id))
        conn.commit()
    finally:
        conn.close()


def toggle_user_active(chat_id: int, db_path=None) -> bool:
    """Переключает is_active и возвращает новое значение."""
    s = get_user_settings(chat_id, db_path)
    new_val = 0 if s["is_active"] else 1
    set_user_setting(chat_id, "is_active", new_val, db_path)
    return bool(new_val)


# ---------------------- Статистика пользователя ----------------------

def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def increment_stat(chat_id: int, field: str, amount: int = 1, db_path=None) -> None:
    """Инкрементирует счётчик статистики на сегодня (field: checked/filtered/ai_passed)."""
    if field not in ("checked", "filtered", "ai_passed"):
        return
    ensure_user_settings(chat_id, db_path)
    today = _today()
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT id FROM user_stats WHERE chat_id = ? AND date = ?", (chat_id, today)).fetchone()
        if r:
            conn.execute(f"UPDATE user_stats SET {field} = {field} + ? WHERE id = ?", (amount, r["id"]))
        else:
            conn.execute("INSERT INTO user_stats (chat_id, date, checked, filtered, ai_passed) VALUES (?, ?, 0, 0, 0)", (chat_id, today))
            conn.execute(f"UPDATE user_stats SET {field} = ? WHERE chat_id = ? AND date = ?", (amount, chat_id, today))
        conn.commit()
    finally:
        conn.close()


def get_user_stats(chat_id: int, db_path=None) -> dict:
    """Возвращает статистику за сегодня."""
    today = _today()
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT checked, filtered, ai_passed FROM user_stats WHERE chat_id = ? AND date = ?", (chat_id, today)).fetchone()
        if not r:
            return {"checked": 0, "filtered": 0, "ai_passed": 0}
        return {"checked": int(r["checked"] or 0), "filtered": int(r["filtered"] or 0), "ai_passed": int(r["ai_passed"] or 0)}
    finally:
        conn.close()


def get_project(pid, db_path=None):
    """Возвращает строку проекта по id (title, description, budget, url) или None."""
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT title, description, budget, url FROM seen WHERE id = ?", (str(pid),)).fetchone()
        return dict(r) if r else None
    finally:
        conn.close()


def set_replied(pid, value: int = 1, db_path=None) -> None:
    """Помечает проект как откликнувшийся (replied=1) или снимает отметку."""
    conn = get_db(db_path)
    try:
        conn.execute("UPDATE seen SET replied = ? WHERE id = ?", (1 if value else 0, str(pid)))
        conn.commit()
    finally:
        conn.close()
