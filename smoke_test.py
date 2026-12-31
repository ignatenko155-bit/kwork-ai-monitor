"""Смоук-тест без сети и без реального Telegram: python smoke_test.py."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

_BASE = Path(__file__).resolve().parent
if str(_BASE) not in sys.path:
    sys.path.insert(0, str(_BASE))

import httpx
import ai_client
import config
import filters as filters_mod
import notifier
import parser
import storage

_TMPDIR = tempfile.mkdtemp(prefix="kwork_smoke_")
storage.DB_PATH = Path(_TMPDIR) / "seen_test.db"

config.AI_ENABLED = 1
config.AI_USE_PROXY = 0
config.AI_API_KEY = "test-key"
config.AI_BASE_URL = "https://example.test/v1"
config.AI_MODEL = "test-model"
config.AI_DAILY_LIMIT = 1000
config.AI_NOTIFY_NO = 1
ai_client.RETRY_DELAYS = (0.0, 0.0)


def make_project(pid: str = "123", title: str = "Разработать Telegram бот на Python", descr: str = "Нужен бот для интернет-магазина", price_text: str = "5000 руб", offers: int = 1) -> parser.Project:
    return parser.Project(
        id=pid,
        title=title,
        description=descr,
        price_text=price_text,
        price_val=5000,
        offers_count=offers,
        buyer_wants_count=0,
        buyer_hire_rate=100,
        buyer_name="TestBuyer",
        url=f"https://kwork.ru/projects/{pid}",
    )


def ai_response(fit: str = "high", reason: str = "Идеальное совпадение стека", draft: str = "Здравствуйте! Готов реализовать проект в кратчайшие сроки. Обсудим детали?", price: str = "15000 ₽", term: str = "5-7 дней") -> dict:
    return {
        "choices": [
            {"message": {"content": json.dumps({"fit": fit, "reason": reason, "price": price, "term": term, "draft": draft}, ensure_ascii=False)}}
        ]
    }


def set_transport(responder) -> list:
    calls: list = []
    ai_client.reset_client()
    async def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return responder(request, len(calls))
    ai_client._transport = httpx.MockTransport(_handler)
    return calls


def test_config_and_bot_source() -> None:
    assert hasattr(config, "BOT_TOKEN") and isinstance(config.BOT_TOKEN, str)
    assert not hasattr(config, "TELEGRAM_BOT_TOKEN")
    src = (_BASE / "bot.py").read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_TOKEN" not in src
    assert "config.BOT_TOKEN" in src and "config.validate()" in src
    assert "config.AI_NOTIFY_NO" in src and "is_priority(" in src
    print("test_config_and_bot_source passed")


async def test_filters_boundaries() -> None:
    flt = {
        "exclude_keywords": [" php ", " c++ "],
        "include_keywords": [" бот ", " python "]
    }
    p_bad1 = make_project("b1", title="", descr="")
    ok, r = filters_mod.check_filters(p_bad1, flt)
    assert not ok and "пустой заказ" in r, r

    p_bad2 = make_project("b2", title="Нужен PHP разработчик", descr="Пишем на PHP")
    ok, r = filters_mod.check_filters(p_bad2, flt)
    assert not ok and "стоп-слово" in r, r

    p_ok = make_project("o1", title="Нужен Telegram бот на Python", descr="Чистый python asyncio")
    ok, r = filters_mod.check_filters(p_ok, flt)
    assert ok and filters_mod.is_priority(r), r

    flt_limit = {"include_keywords": ["бот"], "exclude_keywords": [], "max_offers": 12}
    p_many = make_project("m1", title="Нужен Telegram бот на Python", descr="бот", offers=13)
    ok, r = filters_mod.check_filters(p_many, flt_limit)
    assert not ok and "много откликов" in r, r
    p_edge = make_project("m2", title="Нужен Telegram бот на Python", descr="бот", offers=12)
    ok, r = filters_mod.check_filters(p_edge, flt_limit)
    assert ok and filters_mod.is_priority(r), r
    print("test_filters_boundaries passed")


async def test_ai_success_and_cache() -> None:
    calls = set_transport(lambda req, n: httpx.Response(200, json=ai_response()))
    p = make_project("t-ok")
    res = await ai_client.evaluate_project(p.title, p.description, p.price_text, project_id="t-ok")
    assert res.ok and res.fit == "high" and not res.cached, res
    assert res.draft and "Здравствуйте" in res.draft, res
    assert res.price == "15000 ₽" and res.term == "5-7 дней", res

    res2 = await ai_client.evaluate_project(p.title, p.description, p.price_text, project_id="t-ok")
    assert res2.ok and res2.cached and res2.fit == "high", res2
    assert res2.price == "15000 ₽" and res2.term == "5-7 дней", res2
    assert len(calls) == 1, len(calls)
    print("test_ai_success_and_cache passed")


async def test_ai_retry_invalid_json() -> None:
    bad = httpx.Response(200, json={"choices": [{"message": {"content": "не json"}}]})
    good = httpx.Response(200, json=ai_response())
    calls = set_transport(lambda req, n: bad if n == 1 else good)
    res = await ai_client.evaluate_project("t", "d", "1", project_id="")
    assert res.ok and res.fit == "high", res
    assert len(calls) == 2, len(calls)
    print("test_ai_retry_invalid_json passed")


async def test_ai_daily_limit() -> None:
    storage.cache_set("limit-seed", "h", {"fit": "low", "reason": "", "draft": ""})
    config.AI_DAILY_LIMIT = storage.get_today_ai_calls_count()
    calls = set_transport(lambda req, n: httpx.Response(200, json=ai_response()))
    res = await ai_client.evaluate_project("t", "d", "1", project_id="limit-check")
    config.AI_DAILY_LIMIT = 1000
    assert not res.ok and "лимит" in (res.error or "").lower(), res
    assert len(calls) == 0, len(calls)
    print("test_ai_daily_limit passed")


async def test_storage_flow() -> None:
    p = make_project("st-1")
    storage.mark_seen(p, status="found", notified=0)
    assert storage.is_handled(p.id) is False
    storage.mark_seen(p, status="sent", notified=1)
    assert storage.is_handled(p.id) is True
    storage.set_ai_fields(pid=p.id, fit="high", reason="r", draft="d", verdict="YES", risk="r", draft_reply="d", score=9)
    storage.set_paused(True)
    assert storage.is_paused() is True
    storage.set_paused(False)
    assert storage.is_paused() is False
    assert storage.count_seen() >= 1 and storage.count_today() >= 1
    print("test_storage_flow passed")


def test_legacy_schema_and_ai_fields() -> None:
    import sqlite3
    legacy_path = Path(_TMPDIR) / "legacy_seen.db"
    conn = sqlite3.connect(legacy_path)
    conn.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, title TEXT, first_seen TEXT NOT NULL, notified INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE ai_cache (project_id TEXT PRIMARY KEY, content_hash TEXT NOT NULL, response TEXT NOT NULL, created_at TEXT NOT NULL)")
    conn.commit()
    conn.close()

    p_old = make_project("legacy-old")
    p_new = make_project("legacy-new")
    storage.init_db(legacy_path)
    storage.mark_seen(p_old, status="found", notified=0, db_path=legacy_path)
    storage.set_ai_fields(pid=p_old.id, fit="high", reason="r", draft="d", score=9, price="1000 ₽", term="2 дня", db_path=legacy_path)
    storage.set_ai_fields(pid=p_new.id, fit="low", reason="r2", draft="d2", score=3, db_path=legacy_path)
    storage.cache_set("c1", "h1", {"fit": "high", "reason": "r", "draft": "d"}, db_path=legacy_path)
    cached = storage.cache_get("c1", "h1", db_path=legacy_path)
    assert cached and cached.get("fit") == "high", cached

    conn = sqlite3.connect(legacy_path)
    conn.row_factory = sqlite3.Row
    rows = {r["id"]: r for r in conn.execute("SELECT * FROM seen").fetchall()}
    conn.close()
    assert rows[p_old.id]["ai_fit"] == "high" and rows[p_old.id]["first_seen"], rows[p_old.id].keys()
    assert rows[p_old.id]["ai_price"] == "1000 ₽" and rows[p_old.id]["ai_term"] == "2 дня"
    assert rows[p_new.id]["ai_fit"] == "low" and rows[p_new.id]["first_seen"], rows[p_new.id].keys()
    print("test_legacy_schema_and_ai_fields passed")


async def test_notifier_and_error_card() -> None:
    p = make_project("t-card")
    ai = ai_client.AIResult(fit="medium", reason="Нормальная задача", draft="Здравствуйте! Готов взяться за проект. Какие сроки?", price="8000 ₽", term="3-5 дней", fit_score=6, ok=True)
    card = notifier.format_project_card(p, ai, priority=True)
    assert "MEDIUM" in card and "приоритет" in card, card
    assert "Рекомендуемая цена" in card and "8000 ₽" in card, card
    assert "Срок" in card and "3-5 дней" in card, card

    ai_err = ai_client.AIResult(ok=False, error="Timeout 504")
    card_err = notifier.format_project_card(p, ai_err, priority=False)
    assert "AI ERROR" in card_err and "Timeout 504" in card_err, card_err

    long_draft = "Здравствуйте! " + "Очень длинный текст отклика. " * 200
    ai_long = ai_client.AIResult(fit="high", reason="r" * 800, draft=long_draft, fit_score=9, ok=True)
    card_long = notifier.format_project_card(p, ai_long, priority=False)
    assert len(card_long) <= 4096, len(card_long)
    assert card_long.count("<code>") == card_long.count("</code>"), "незакрытый <code>"
    assert card_long.count("<b>") == card_long.count("</b>"), "незакрытый <b>"

    tr = notifier.truncate_html("<b>" + "x" * 5000 + "</b>", 4096)
    assert len(tr) <= 4096 and tr.endswith("</b>"), tr[-20:]
    print("test_notifier_and_error_card passed")


async def test_backup_command_logic() -> None:
    """Логика /backup: безопасный sqlite-снимок, отправка файлов, отказ посторонним."""
    import sqlite3
    from types import SimpleNamespace
    import handlers

    saved = (storage.DB_PATH, config.BASE_DIR, config.ADMIN_CHAT_ID)
    tmp_root = Path(tempfile.mkdtemp(prefix="kwork_backup_test_"))
    try:
        proj = tmp_root / "proj"
        proj.mkdir()
        db_src = proj / "seen.db"
        conn = sqlite3.connect(db_src)
        conn.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, title TEXT)")
        conn.executemany("INSERT INTO seen (id, title) VALUES (?, ?)", [("b1", "one"), ("b2", "two")])
        conn.commit()
        conn.close()
        conn = sqlite3.connect(db_src)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.commit()
        conn.close()
        (proj / "filters.json").write_text('{"include_keywords": []}', encoding="utf-8")

        storage.DB_PATH = db_src
        config.BASE_DIR = proj
        config.ADMIN_CHAT_ID = 424242

        docs: list[tuple[str, bytes | None]] = []
        texts: list[str] = []

        def make_message(user_id: int, chat_id: int):
            msg = SimpleNamespace(
                from_user=SimpleNamespace(id=user_id),
                chat=SimpleNamespace(id=chat_id),
                db_snapshot_path=None,
            )

            async def answer(text, **kwargs):
                texts.append(text)

            async def answer_document(document, **kwargs):
                p = Path(document.path)
                data = p.read_bytes() if p.exists() else None
                name = getattr(document, "filename", p.name)
                docs.append((name, data))
                if name == "seen.db":
                    msg.db_snapshot_path = p

            msg.answer = answer
            msg.answer_document = answer_document
            return msg

        # 1. Админ, оба файла есть: снимок БД + filters.json, без текстовых сообщений
        msg = make_message(424242, 424242)
        await handlers.cmd_backup(msg)
        assert [name for name, _ in docs] == ["seen.db", "filters.json"], docs
        assert not texts, texts
        assert msg.db_snapshot_path is not None and msg.db_snapshot_path != db_src
        assert not msg.db_snapshot_path.exists(), "временный снимок должен быть удалён"

        snap_file = tmp_root / "snapshot_check.db"
        snap_file.write_bytes(docs[0][1] or b"")
        conn = sqlite3.connect(snap_file)
        rows = conn.execute("SELECT id, title FROM seen ORDER BY id").fetchall()
        conn.close()
        assert rows == [("b1", "one"), ("b2", "two")], rows
        assert json.loads((docs[1][1] or b"").decode("utf-8")) == {"include_keywords": []}

        # 2. Посторонний: ничего не отправляется
        docs.clear(); texts.clear()
        await handlers.cmd_backup(make_message(999, 999))
        assert not docs and not texts, (docs, texts)

        # 3. from_user == админ, но chat_id чужой: тоже тишина (строгий chat_id == ADMIN_CHAT_ID)
        await handlers.cmd_backup(make_message(424242, 777))
        assert not docs and not texts, (docs, texts)

        # 4. Файлов нет: только текстовые предупреждения, без падений
        empty = tmp_root / "empty"
        empty.mkdir()
        storage.DB_PATH = empty / "seen.db"
        config.BASE_DIR = empty
        docs.clear(); texts.clear()
        await handlers.cmd_backup(make_message(424242, 424242))
        assert not docs and len(texts) == 2, (docs, texts)

        # 5. Есть только filters.json: один документ + одно предупреждение
        (empty / "filters.json").write_text("{}", encoding="utf-8")
        docs.clear(); texts.clear()
        await handlers.cmd_backup(make_message(424242, 424242))
        assert [name for name, _ in docs] == ["filters.json"], docs
        assert len(texts) == 1, texts
        print("test_backup_command_logic passed")
    finally:
        storage.DB_PATH, config.BASE_DIR, config.ADMIN_CHAT_ID = saved


async def main() -> None:
    print("Запуск smoke-тестов Kwork Monitor...")
    storage.init_db()
    test_config_and_bot_source()
    await test_filters_boundaries()
    await test_ai_success_and_cache()
    await test_ai_retry_invalid_json()
    await test_ai_daily_limit()
    await test_storage_flow()
    test_legacy_schema_and_ai_fields()
    await test_notifier_and_error_card()
    await test_backup_command_logic()
    print("Все smoke-тесты успешно пройдены!")


if __name__ == "__main__":
    asyncio.run(main())
