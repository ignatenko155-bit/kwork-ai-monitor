"""Модуль работы с SQLite хранилищем."""
from __future__ import annotations
import logging
import sqlite3, json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, Any

import config

DB_PATH = Path(__file__).resolve().parent / "seen.db"
HANDLED = ("sent", "sent_ai_error", "garbage", "skipped")
COLS = [("budget","TEXT"),("created_at","TEXT"),("url","TEXT"),("status","TEXT DEFAULT 'found'"),("updated_at","TEXT"),("notified","INTEGER DEFAULT 0"),("replied","INTEGER DEFAULT 0"),("description","TEXT"),("ai_score","TEXT"),("ai_fit","TEXT"),("ai_reason","TEXT"),("ai_draft","TEXT"),("ai_verdict","TEXT"),("ai_risk","TEXT"),("ai_draft_reply","TEXT"),("ai_price","TEXT"),("ai_term","TEXT"),("source","TEXT DEFAULT 'kwork'")]

logger = logging.getLogger(__name__)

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
        conn.execute("""CREATE TABLE IF NOT EXISTS ai_keys (
            key TEXT PRIMARY KEY,
            source TEXT DEFAULT 'env',
            cooldown_until TEXT,
            cooldown_reason TEXT,
            daily_requests INTEGER DEFAULT 0,
            last_used TEXT,
            added_at TEXT,
            is_active INTEGER DEFAULT 1
        )""")
        conn.commit()
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(seen)").fetchall()}
        for n, t in COLS:
            if n not in cols:
                try: conn.execute(f"ALTER TABLE seen ADD COLUMN {n} {t}"); conn.commit()
                except Exception: pass
        us_cols = {r["name"] for r in conn.execute("PRAGMA table_info(user_settings)").fetchall()}
        if "enabled_sources" not in us_cols:
            try: conn.execute("ALTER TABLE user_settings ADD COLUMN enabled_sources TEXT DEFAULT '{\"kwork\":1,\"habr\":1,\"hh\":1}'"); conn.commit()
            except Exception: pass
        if "silent_mode" not in us_cols:
            try: conn.execute("ALTER TABLE user_settings ADD COLUMN silent_mode INTEGER DEFAULT 0"); conn.commit()
            except Exception: pass
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('paused', '0')")
        conn.commit()
        migrate_reset_jobs_v2(db_path)
    finally: conn.close()


def migrate_reset_jobs_v2(db_path=None) -> None:
    """Одноразовая миграция: при первом запуске после обновления удаляет из seen и ai_cache
    все записи с source in ('habr', 'hh'), но не трогает kwork, user_settings и настройки фильтров.
    Флаг migration_reset_jobs_v2 в meta предотвращает повторную очистку."""
    conn = get_db(db_path)
    try:
        flag = conn.execute("SELECT value FROM meta WHERE key = 'migration_reset_jobs_v2'").fetchone()
        if flag and flag["value"] == "1":
            return
        # Удаляем вакансии habr/hh из seen
        conn.execute("DELETE FROM seen WHERE source IN ('habr', 'hh')")
        # Удаляем кэш ИИ для вакансий habr/hh (project_id начинается с habr_ или hh_)
        conn.execute("DELETE FROM ai_cache WHERE project_id LIKE 'habr_%' OR project_id LIKE 'hh_%'")
        conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('migration_reset_jobs_v2', '1')")
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def run_one_time_jobs_reset(marker_key: str = "reset_jobs_v4", db_path=None) -> int:
    """Одноразовый сброс вакансий (habr.com / hh.ru) из seen и ai_cache при первом старте после обновления.

    Создаёт служебную таблицу app_migrations (key TEXT PRIMARY KEY, applied_at TEXT),
    если marker_key уже применён — возвращает 0 и ничего не делает.
    Иначе удаляет из seen только записи с url LIKE '%habr.com%' OR url LIKE '%hh.ru%',
    очищает таблицу ai_cache, не затрагивая заказы Kwork, user_settings и фильтры.
    Возвращает количество удалённых строк из seen.
    """
    conn = get_db(db_path)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS app_migrations (key TEXT PRIMARY KEY, applied_at TEXT)"
        )
        conn.commit()
        already = conn.execute(
            "SELECT 1 FROM app_migrations WHERE key = ?", (marker_key,)
        ).fetchone()
        if already:
            return 0

        cur = conn.execute(
            "DELETE FROM seen WHERE url LIKE '%habr.com%' OR url LIKE '%hh.ru%'"
        )
        removed = cur.rowcount

        # Очищаем весь кэш ИИ, так как промпт изменился на v4 и все старые ответы устарели
        conn.execute("DELETE FROM ai_cache")

        conn.execute(
            "INSERT OR IGNORE INTO app_migrations (key, applied_at) VALUES (?, ?)",
            (marker_key, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        logger.info("One-time jobs reset: removed %d records from seen, cleared ai_cache (marker=%s)", removed, marker_key)
        return removed
    except Exception as e:
        logger.error("One-time jobs reset failed: %s", e)
        return 0
    finally:
        conn.close()


def run_one_time_hh_habr_reset(marker_key: str = "reset_jobs_v10", db_path=None) -> int:
    """Одноразовая автоочистка старых записей hh.ru и habr.com при старте бота.

    При отсутствии маркера marker_key в таблице meta удаляет из seen все записи
    с url LIKE '%hh.ru%' OR url LIKE '%habr.com%', очищает ai_cache для hh.ru
    (project_id LIKE 'hh_%') и habr.com (project_id LIKE 'habr_%'), пишет маркер
    в meta, чтобы очистка сработала ровно один раз.
    Не затрагивает заказы kwork.ru, user_settings, user_stats и прочие ключи meta.
    Возвращает количество удалённых строк из seen.
    """
    conn = get_db(db_path)
    try:
        already = conn.execute(
            "SELECT value FROM meta WHERE key = ?", (marker_key,)
        ).fetchone()
        if already:
            return 0

        cur = conn.execute(
            "DELETE FROM seen WHERE url LIKE '%hh.ru%' OR url LIKE '%habr.com%'"
        )
        removed = cur.rowcount

        # Очищаем кэш ИИ для вакансий hh.ru и habr.com (project_id начинается с hh_ или habr_)
        conn.execute("DELETE FROM ai_cache WHERE project_id LIKE 'hh_%' OR project_id LIKE 'habr_%'")

        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
            (marker_key, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        logger.info(
            "One-time hh.ru/habr.com reset: removed %d records from seen, cleared hh/habr ai_cache (marker=%s)",
            removed, marker_key,
        )
        return removed
    except Exception as e:
        logger.error("One-time hh.ru/habr.com reset failed: %s", e)
        return 0
    finally:
        conn.close()


def run_one_time_ai_cache_reset(marker_key: str = "reset_jobs_v11", db_path=None) -> int:
    """Одноразовая очистка только таблицы ai_cache при сбросе версии промпта/постобработки.

    Не затрагивает таблицы seen, user_settings, user_stats и прочие ключи meta.
    Маркер marker_key в таблице meta гарантирует однократное выполнение.
    Возвращает количество удалённых строк из ai_cache.
    """
    conn = get_db(db_path)
    try:
        already = conn.execute(
            "SELECT 1 FROM meta WHERE key = ?", (marker_key,)
        ).fetchone()
        if already:
            return 0

        cur = conn.execute("DELETE FROM ai_cache")
        removed = cur.rowcount

        conn.execute(
            "INSERT OR IGNORE INTO meta (key, value) VALUES (?, ?)",
            (marker_key, datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        logger.info("One-time ai_cache reset: cleared %d rows (marker=%s)", removed, marker_key)
        return removed
    except Exception as e:
        logger.error("One-time ai_cache reset failed: %s", e)
        return 0
    finally:
        conn.close()


def is_handled(pid, db_path=None):
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT status, notified FROM seen WHERE id = ?", (str(pid),)).fetchone()
        return bool(r and (r["notified"] == 1 or r["status"] in HANDLED))
    finally: conn.close()

def mark_seen(p, status="found", notified=0, db_path=None):
    now = datetime.now(timezone.utc).isoformat()
    b = getattr(p, "budget", "") or getattr(p, "price_text", "")
    source = getattr(p, "source", "kwork") or "kwork"
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT first_seen, status, notified FROM seen WHERE id = ?", (str(p.id),)).fetchone()
        # Уже обработанный проект защищаем от перезаписи статуса/флага уведомления
        if r and (r["notified"] == 1 or r["status"] in HANDLED):
            return
        fs = r["first_seen"] if r and r["first_seen"] else now
        d = getattr(p, "description", "") or ""
        conn.execute("INSERT INTO seen (id, title, url, budget, description, source, first_seen, status, notified, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET title=excluded.title, url=excluded.url, budget=excluded.budget, description=excluded.description, source=excluded.source, status=excluded.status, notified=MAX(seen.notified, excluded.notified), updated_at=excluded.updated_at", (str(p.id), getattr(p, "title", ""), getattr(p, "url", ""), b, d, source, fs, status, notified, now))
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
    if key in ("include_keywords", "exclude_keywords", "enabled_sources") and isinstance(value, (list, tuple)):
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


# =====================================================================
# Пул ключей ИИ (таблица ai_keys)
# =====================================================================

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def list_ai_keys(db_path=None) -> list[dict]:
    """Возвращает все ключи из пула с маской, статусом и счётчиком запросов."""
    conn = get_db(db_path)
    try:
        rows = conn.execute(
            "SELECT key, source, cooldown_until, cooldown_reason, daily_requests, last_used, added_at, is_active FROM ai_keys ORDER BY added_at"
        ).fetchall()
    finally:
        conn.close()
    result = []
    now = datetime.now(timezone.utc)
    for r in rows:
        key = r["key"]
        masked = config.mask_key(key) if key else "***"
        cooldown_until = r["cooldown_until"]
        on_cooldown = False
        if cooldown_until:
            try:
                on_cooldown = datetime.fromisoformat(cooldown_until) > now
            except Exception:
                on_cooldown = False
        status = "Кулдаун до " + cooldown_until[11:16] if on_cooldown else ("Активен" if r["is_active"] else "Выключен")
        result.append({
            "key": key,
            "masked": masked,
            "source": r["source"] or "env",
            "status": status,
            "cooldown_until": cooldown_until,
            "cooldown_reason": r["cooldown_reason"] or "",
            "daily_requests": int(r["daily_requests"] or 0),
            "last_used": r["last_used"],
            "added_at": r["added_at"],
            "is_active": bool(r["is_active"]),
            "on_cooldown": on_cooldown,
        })
    return result


def add_ai_key(key: str, source: str = "user", db_path=None) -> bool:
    """Добавляет ключ в пул, если его ещё нет. Возвращает True если добавлен."""
    key = (key or "").strip()
    if not key:
        return False
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT key FROM ai_keys WHERE key = ?", (key,)).fetchone()
        if r:
            return False
        conn.execute(
            "INSERT INTO ai_keys (key, source, added_at, is_active) VALUES (?, ?, ?, 1)",
            (key, source, _now_iso()),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def remove_ai_key(key: str, db_path=None) -> bool:
    """Удаляет ключ из пула. Возвращает True если удалён."""
    key = (key or "").strip()
    if not key:
        return False
    conn = get_db(db_path)
    try:
        cur = conn.execute("DELETE FROM ai_keys WHERE key = ?", (key,))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def set_key_cooldown(key: str, seconds: int, reason: str, db_path=None) -> None:
    """Ставит ключ на кулдаун на указанное количество секунд."""
    key = (key or "").strip()
    if not key:
        return
    until = datetime.now(timezone.utc) + __import__("datetime").timedelta(seconds=seconds)
    conn = get_db(db_path)
    try:
        conn.execute(
            "UPDATE ai_keys SET cooldown_until = ?, cooldown_reason = ? WHERE key = ?",
            (until.isoformat(), reason, key),
        )
        conn.commit()
    finally:
        conn.close()


def reset_ai_cooldowns(db_path=None) -> int:
    """Сбрасывает все кулдауны ключей. Возвращает число сброшенных."""
    conn = get_db(db_path)
    try:
        cur = conn.execute("UPDATE ai_keys SET cooldown_until = NULL, cooldown_reason = NULL WHERE cooldown_until IS NOT NULL")
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def increment_key_usage(key: str, db_path=None) -> None:
    """Инкрементирует счётчик запросов за сутки и время последнего использования ключа."""
    key = (key or "").strip()
    if not key:
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT key FROM ai_keys WHERE key = ?", (key,)).fetchone()
        if not r:
            # ключ из .env, которого нет в таблице — регистрируем лениво
            conn.execute(
                "INSERT OR IGNORE INTO ai_keys (key, source, added_at, is_active, daily_requests, last_used) VALUES (?, 'env', ?, 1, 0, ?)",
                (key, _now_iso(), _now_iso()),
            )
        conn.execute("UPDATE ai_keys SET daily_requests = daily_requests + 1, last_used = ? WHERE key = ?", (_now_iso(), key))
        conn.commit()
    finally:
        conn.close()


def get_key_daily_requests(key: str, db_path=None) -> int:
    """Возвращает число запросов ключа за сегодня."""
    key = (key or "").strip()
    if not key:
        return 0
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT daily_requests FROM ai_keys WHERE key = ?", (key,)).fetchone()
        return int(r["daily_requests"] or 0) if r else 0
    finally:
        conn.close()


def get_active_keys(db_path=None) -> list[str]:
    """Возвращает список активных (не на кулдауне) ключей из БД в порядке добавления."""
    now = datetime.now(timezone.utc)
    conn = get_db(db_path)
    try:
        rows = conn.execute("SELECT key, cooldown_until, is_active FROM ai_keys WHERE is_active = 1 ORDER BY added_at").fetchall()
    finally:
        conn.close()
    active = []
    for r in rows:
        cu = r["cooldown_until"]
        if cu:
            try:
                if datetime.fromisoformat(cu) > now:
                    continue
            except Exception:
                pass
        active.append(r["key"])
    return active


# =====================================================================
# Источники и тихий режим (user_settings)
# =====================================================================

def _json_default_list(val, default):
    try:
        v = json.loads(val) if val else None
        return v if isinstance(v, list) else default
    except Exception:
        return default


def _json_default_dict(val, default):
    try:
        v = json.loads(val) if val else None
        return v if isinstance(v, dict) else default
    except Exception:
        return default


def get_enabled_sources(chat_id: int, db_path=None) -> list[str]:
    """Возвращает список включённых источников для пользователя (по умолчанию все)."""
    ensure_user_settings(chat_id, db_path)
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT enabled_sources FROM user_settings WHERE chat_id = ?", (chat_id,)).fetchone()
    finally:
        conn.close()
    if not r:
        return ["kwork", "habr", "hh"]
    val = _json_default_dict(r["enabled_sources"], {}) if False else _json_default_list(r["enabled_sources"], ["kwork", "habr", "hh"])
    # Поддерживаем и dict-формат {"kwork":1,...}, и список ["kwork","habr","hh"]
    if isinstance(val, dict):
        return [k for k, v in val.items() if v]
    return [s for s in val if s in ("kwork", "habr", "hh")] or ["kwork", "habr", "hh"]


def set_enabled_sources(chat_id: int, sources: list[str], db_path=None) -> None:
    """Сохраняет список включённых источников."""
    ensure_user_settings(chat_id, db_path)
    sources = [s for s in sources if s in ("kwork", "habr", "hh")] or ["kwork", "habr", "hh"]
    set_user_setting(chat_id, "enabled_sources", sources, db_path)


def toggle_source(chat_id: int, source: str, db_path=None) -> bool:
    """Переключает один источник. Возвращает новое состояние (True=вкл)."""
    srcs = set(get_enabled_sources(chat_id, db_path))
    if source in srcs:
        srcs.discard(source)
    else:
        srcs.add(source)
    set_enabled_sources(chat_id, sorted(srcs), db_path)
    return source in srcs


def get_silent_mode(chat_id: int, db_path=None) -> bool:
    """Возвращает состояние тихого/ночного режима (отключение звука уведомлений)."""
    ensure_user_settings(chat_id, db_path)
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT silent_mode FROM user_settings WHERE chat_id = ?", (chat_id,)).fetchone()
    finally:
        conn.close()
    if not r:
        return False
    return bool(int(r["silent_mode"] or 0))


def set_silent_mode(chat_id: int, enabled: bool, db_path=None) -> None:
    """Включает/выключает тихий режим."""
    ensure_user_settings(chat_id, db_path)
    set_user_setting(chat_id, "silent_mode", 1 if enabled else 0, db_path)


# =====================================================================
# Статистика по источникам за сегодня
# =====================================================================

def increment_source_stat(chat_id: int, source: str, field: str, amount: int = 1, db_path=None) -> None:
    """Инкрементирует счётчик по источнику за сегодня (field: checked/filtered/ai_passed)."""
    if field not in ("checked", "filtered", "ai_passed"):
        return
    today = _today()
    conn = get_db(db_path)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS source_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                source TEXT,
                date TEXT,
                checked INTEGER DEFAULT 0,
                filtered INTEGER DEFAULT 0,
                ai_passed INTEGER DEFAULT 0,
                UNIQUE(chat_id, source, date)
            )"""
        )
        r = conn.execute("SELECT id FROM source_stats WHERE chat_id = ? AND source = ? AND date = ?", (chat_id, source, today)).fetchone()
        if r:
            conn.execute(f"UPDATE source_stats SET {field} = {field} + ? WHERE id = ?", (amount, r["id"]))
        else:
            conn.execute("INSERT INTO source_stats (chat_id, source, date, checked, filtered, ai_passed) VALUES (?, ?, ?, 0, 0, 0)", (chat_id, source, today))
            conn.execute(f"UPDATE source_stats SET {field} = ? WHERE chat_id = ? AND source = ? AND date = ?", (amount, chat_id, source, today))
        conn.commit()
    finally:
        conn.close()


def get_source_stats(chat_id: int, db_path=None) -> dict:
    """Возвращает статистику по источникам за сегодня."""
    today = _today()
    conn = get_db(db_path)
    try:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS source_stats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER,
                source TEXT,
                date TEXT,
                checked INTEGER DEFAULT 0,
                filtered INTEGER DEFAULT 0,
                ai_passed INTEGER DEFAULT 0,
                UNIQUE(chat_id, source, date)
            )"""
        )
        rows = conn.execute("SELECT source, checked, filtered, ai_passed FROM source_stats WHERE chat_id = ? AND date = ?", (chat_id, today)).fetchall()
    finally:
        conn.close()
    result = {}
    for r in rows:
        result[r["source"]] = {"checked": int(r["checked"] or 0), "filtered": int(r["filtered"] or 0), "ai_passed": int(r["ai_passed"] or 0)}
    return result


def get_projects_by_source(source: str, limit: int = 20, db_path=None) -> list[dict]:
    """Возвращает последние проекты по источнику для /last."""
    conn = get_db(db_path)
    try:
        rows = conn.execute(
            "SELECT id, title, url, budget, source, status, ai_fit, ai_verdict, ai_reason, updated_at FROM seen WHERE source = ? ORDER BY first_seen DESC LIMIT ?",
            (source, limit),
        ).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def count_by_source_today(source: str, db_path=None) -> int:
    """Считает проекты по источнику за сегодня."""
    dt = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn = get_db(db_path)
    try:
        r = conn.execute("SELECT COUNT(*) as cnt FROM seen WHERE source = ? AND first_seen LIKE ?", (source, f"{dt}%")).fetchone()
        return int(r["cnt"] or 0) if r else 0
    finally:
        conn.close()
