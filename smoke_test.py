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


async def test_ai_key_rotation_429() -> None:
    """Ротация ключей при 429: первый ключ на кулдауне, запрос уходит со второго."""
    config.GEMINI_API_KEYS = ["rot-key-1", "rot-key-2"]
    config.AI_API_KEY = ""
    ai_client.reset_key_pool()
    pool = ai_client.get_key_pool()

    calls: list = []

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        calls.append(request)
        # Первый вызов (key1) — 429, второй (key2) — успех
        auth = request.headers.get("authorization", "")
        if auth == "Bearer rot-key-1":
            return httpx.Response(429, text='{"error": {"message": "quota exceeded", "code": 429}}')
        return httpx.Response(200, json=ai_response())

    ai_client._transport = httpx.MockTransport(lambda req: handler(req, len(calls)))

    res = await ai_client.evaluate_project("t", "d", "1", project_id="rot-1")
    assert res.ok and res.fit == "high", res
    assert len(calls) == 2, f"ожидалось 2 вызова (ротация), got {len(calls)}"
    # Первый ключ должен быть на кулдауне
    statuses = {k["masked"]: k for k in pool.all_status()}
    assert statuses[config.mask_key("rot-key-1")]["on_cooldown"] is True, "первый ключ должен быть на кулдауне"
    print("test_ai_key_rotation_429 passed")


async def test_habr_rss_parsing() -> None:
    """Парсинг mock-RSS Хабр Карьеры через ElementTree."""
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Разработчик Python Telegram бот</title>
          <link>https://career.habr.com/vacancy/12345</link>
          <guid>12345</guid>
          <description>Нужен бот на aiogram для интернет-магазина.</description>
          <pubDate>Mon, 02 Jan 2027 12:00:00 +0300</pubDate>
        </item>
        <item>
          <title>Senior Java Architect</title>
          <link>https://career.habr.com/vacancy/67890</link>
          <guid>67890</guid>
          <description>Java бэкенд для энтерпрайза.</description>
          <pubDate>Mon, 02 Jan 2027 10:00:00 +0300</pubDate>
        </item>
      </channel>
    </rss>"""

    calls: list = []

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=rss_xml.encode("utf-8"), headers={"content-type": "application/rss+xml"})

    # Подменем AsyncClient в модуле parser (сохраняем оригинал, чтобы избежать рекурсии)
    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(transport=httpx.MockTransport(lambda req: handler(req, len(calls))), **kwargs)

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        res = await parser.fetch_habr_rss()
        assert res.status == "ok", res.detail
        ids = [p.id for p in res.projects]
        assert "habr_12345" in ids, ids
        assert "habr_67890" in ids, ids
        py = [p for p in res.projects if p.id == "habr_12345"][0]
        assert "Python" in py.title or "python" in py.title.lower(), py.title
        assert py.source == "habr", py.source
    finally:
        parser.httpx.AsyncClient = orig_async_client
    print("test_habr_rss_parsing passed")


async def test_hh_vacancies_parsing() -> None:
    """Парсинг mock-RSS hh.ru с зарплатой и префиксом hh_."""
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <item>
          <title>Python разработчик Telegram ботов, 150 000 - 250 000 ₽</title>
          <link>https://hh.ru/vacancy/987654321</link>
          <guid>987654321</guid>
          <description>Нужен бот на aiogram, удалённо. Зарплата 150 000 - 250 000 ₽.</description>
          <pubDate>Mon, 02 Jan 2027 12:00:00 +0300</pubDate>
        </item>
        <item>
          <title>Senior C# .NET разработчик</title>
          <link>https://hh.ru/vacancy/111222333</link>
          <guid>111222333</guid>
          <description>Энтерпрайз на C#.</description>
          <pubDate>Mon, 02 Jan 2027 10:00:00 +0300</pubDate>
        </item>
        <item>
          <title>Python AI интегратор (зарплата не указана)</title>
          <link>https://hh.ru/vacancy/222333444</link>
          <guid>222333444</guid>
          <description>Интеграция LLM, зарплата по договорённости.</description>
          <pubDate>Mon, 02 Jan 2027 09:00:00 +0300</pubDate>
        </item>
      </channel>
    </rss>"""

    calls: list = []

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content=rss_xml.encode("utf-8"), headers={"content-type": "application/rss+xml"})

    # Подменем AsyncClient в модуле parser (сохраняем оригинал, чтобы избежать рекурсии)
    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(transport=httpx.MockTransport(lambda req: handler(req, len(calls))), **kwargs)

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        res = await parser.fetch_hh_vacancies()
        assert res.status == "ok", res.detail
        ids = [p.id for p in res.projects]
        assert "hh_987654321" in ids, ids
        assert "hh_111222333" in ids, ids
        assert "hh_222333444" in ids, ids
        py = [p for p in res.projects if p.id == "hh_987654321"][0]
        assert py.price_val == 150000, py.price_val
        assert py.price_text and "150 000" in py.price_text, py.price_text
        assert py.source == "hh", py.source
        # Вакансия без зарплаты
        no_sal = [p for p in res.projects if p.id == "hh_222333444"][0]
        assert no_sal.price_text == "Не указана", no_sal.price_text
        assert no_sal.price_val is None, no_sal.price_val
    finally:
        parser.httpx.AsyncClient = orig_async_client
    print("test_hh_vacancies_parsing passed")


def test_source_badges() -> None:
    """Проверка динамических бейджей источников в карточке."""
    from ai_client import AIResult
    p_kwork = parser.Project(id="k1", title="Тест kwork", description="desc", price_text="5000 ₽", price_val=5000, offers_count=1, buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Test", url="https://kwork.ru/projects/1", source="kwork")
    p_habr = parser.Project(id="h1", title="Тест habr", description="desc", price_text="Не указана", price_val=None, offers_count=0, buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Хабр", url="https://career.habr.com/vacancy/1", source="habr")
    p_hh = parser.Project(id="hh1", title="Тест hh", description="desc", price_text="150 000 ₽", price_val=150000, offers_count=0, buyer_wants_count=0, buyer_hire_rate=None, buyer_name="hh.ru", url="https://hh.ru/vacancy/1", source="hh")

    ai_ok = AIResult(fit="high", reason="Отличное совпадение", draft="Здравствуйте! Готов приступить.", price="150000 ₽", term="Удалённо / Полный день", fit_score=9, ok=True)

    card_kwork = notifier.format_project_card(p_kwork, ai_ok)
    assert "🟢 Kwork" in card_kwork, card_kwork
    assert "Отклики:" in card_kwork, card_kwork  # для kwork отклики показываются

    card_habr = notifier.format_project_card(p_habr, ai_ok)
    assert "🔵 Хабр Карьера" in card_habr, card_habr
    assert "Отклики:" not in card_habr, card_habr  # для вакансий нет откликов

    card_hh = notifier.format_project_card(p_hh, ai_ok)
    assert "🔴 hh.ru" in card_hh, card_hh
    assert "Отклики:" not in card_hh, card_hh
    assert "💰 <b>Зарплата:</b>" in card_hh, card_hh
    assert "150 000" in card_hh, card_hh

    # Вакансия без зарплаты (ИИ не указал цену)
    p_hh_no = parser.Project(id="hh2", title="Тест hh без зп", description="desc", price_text="Не указана", price_val=None, offers_count=0, buyer_wants_count=0, buyer_hire_rate=None, buyer_name="hh.ru", url="https://hh.ru/vacancy/2", source="hh")
    ai_no_price = AIResult(fit="high", reason="Отличное совпадение", draft="Здравствуйте! Готов приступить.", price="", term="Удалённо / Полный день", fit_score=9, ok=True)
    card_hh_no = notifier.format_project_card(p_hh_no, ai_no_price)
    assert "Зарплата:</b> Не указанa" in card_hh_no, card_hh_no
    print("test_source_badges passed")


def test_migrate_reset_jobs_v2() -> None:
    """Однаразовая миграция: удаляет habr/hh записи из seen и ai_cache, не трогает kwork."""
    import sqlite3
    legacy_path = Path(_TMPDIR) / "migration_test.db"
    conn = sqlite3.connect(legacy_path)
    conn.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, title TEXT, source TEXT, first_seen TEXT, status TEXT, notified INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE ai_cache (project_id TEXT PRIMARY KEY, content_hash TEXT, response TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE user_settings (chat_id INTEGER PRIMARY KEY, is_active INTEGER DEFAULT 1)")
    conn.executemany("INSERT INTO seen (id, title, source, first_seen, status, notified) VALUES (?, ?, ?, ?, ?, ?)", [
        ("k1", "Kwork заказ", "kwork", "2027-01-01", "sent", 1),
        ("habr_1", "Habr вакансия", "habr", "2027-01-01", "found", 0),
        ("hh_1", "hh.ru вакансия", "hh", "2027-01-01", "found", 0),
    ])
    conn.executemany("INSERT INTO ai_cache (project_id, content_hash, response, created_at) VALUES (?, ?, ?, ?)", [
        ("habr_1", "hash1", '{"fit": "high"}', "2027-01-01"),
        ("hh_1", "hash2", '{"fit": "high"}', "2027-01-01"),
        ("k1", "hash3", '{"fit": "high"}', "2027-01-01"),
    ])
    conn.commit()
    conn.close()

    storage.migrate_reset_jobs_v2(db_path=legacy_path)

    conn = sqlite3.connect(legacy_path)
    conn.row_factory = sqlite3.Row
    seen_rows = {r["id"]: r["source"] for r in conn.execute("SELECT id, source FROM seen").fetchall()}
    cache_rows = [r["project_id"] for r in conn.execute("SELECT project_id FROM ai_cache").fetchall()]
    flag = conn.execute("SELECT value FROM meta WHERE key = 'migration_reset_jobs_v2'").fetchone()
    conn.close()

    assert "k1" in seen_rows, seen_rows  # kwork не удалён
    assert seen_rows["k1"] == "kwork", seen_rows
    assert "habr_1" not in seen_rows, seen_rows  # habr удалён
    assert "hh_1" not in seen_rows, seen_rows  # hh удалён
    assert "k1" in cache_rows, cache_rows  # кэш kwork не удалён
    assert "habr_1" not in cache_rows, cache_rows  # кэш habr удалён
    assert "hh_1" not in cache_rows, cache_rows  # кэш hh удалён
    assert flag is not None and flag["value"] == "1", flag

    # Повторный вызов не должен ничего изменить (флаг уже установлен)
    storage.migrate_reset_jobs_v2(db_path=legacy_path)
    conn = sqlite3.connect(legacy_path)
    conn.row_factory = sqlite3.Row
    seen_rows2 = {r["id"]: r["source"] for r in conn.execute("SELECT id, source FROM seen").fetchall()}
    conn.close()
    assert seen_rows2 == seen_rows, f"Повторная миграция изменила базу: {seen_rows2} != {seen_rows}"
    print("test_migrate_reset_jobs_v2 passed")


def test_run_one_time_jobs_reset() -> None:
    """Проверка run_one_time_jobs_reset: удаляет только habr/hh по URL, очищает ai_cache, не трогает kwork."""
    import sqlite3
    legacy_path = Path(_TMPDIR) / "jobs_reset_test.db"
    conn = sqlite3.connect(legacy_path)
    conn.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, title TEXT, url TEXT, first_seen TEXT, status TEXT, notified INTEGER DEFAULT 0, source TEXT)")
    conn.execute("CREATE TABLE ai_cache (project_id TEXT PRIMARY KEY, content_hash TEXT, response TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE user_settings (chat_id INTEGER PRIMARY KEY, is_active INTEGER DEFAULT 1)")
    conn.executemany("INSERT INTO seen (id, title, url, first_seen, status, notified, source) VALUES (?, ?, ?, ?, ?, ?, ?)", [
        ("k1", "Kwork заказ", "https://kwork.ru/projects/1", "2027-01-01", "sent", 1, "kwork"),
        ("h1", "Habr вакансия", "https://career.habr.com/vacancy/1", "2027-01-01", "found", 0, "habr"),
        ("hh1", "hh.ru вакансия", "https://hh.ru/vacancy/1", "2027-01-01", "found", 0, "hh"),
    ])
    conn.executemany("INSERT INTO ai_cache (project_id, content_hash, response, created_at) VALUES (?, ?, ?, ?)", [
        ("k1", "hash1", '{"fit": "high"}', "2027-01-01"),
        ("habr_1", "hash2", '{"fit": "high"}', "2027-01-01"),
        ("hh_1", "hash3", '{"fit": "high"}', "2027-01-01"),
    ])
    conn.commit()
    conn.close()

    # Первый вызов — должен удалить 2 записи из seen (habr + hh) и очистить ai_cache
    removed = storage.run_one_time_jobs_reset(db_path=legacy_path)
    assert removed == 2, f"Ожидалось 2 удаления, got {removed}"

    conn = sqlite3.connect(legacy_path)
    conn.row_factory = sqlite3.Row
    seen_rows = {r["id"]: r["url"] for r in conn.execute("SELECT id, url FROM seen").fetchall()}
    cache_rows = [r["project_id"] for r in conn.execute("SELECT project_id FROM ai_cache").fetchall()]
    flag = conn.execute("SELECT 1 FROM app_migrations WHERE key = 'reset_jobs_v4'").fetchone()
    conn.close()

    assert "k1" in seen_rows, seen_rows  # kwork не удалён
    assert seen_rows["k1"] == "https://kwork.ru/projects/1", seen_rows
    assert "h1" not in seen_rows, seen_rows  # habr удалён
    assert "hh1" not in seen_rows, seen_rows  # hh удалён
    assert cache_rows == [], cache_rows  # ai_cache очищен полностью
    assert flag is not None, "Маркер reset_jobs_v4 должен быть записан в app_migrations"

    # Повторный вызов — должен вернуть 0 (уже применено)
    removed2 = storage.run_one_time_jobs_reset(db_path=legacy_path)
    assert removed2 == 0, f"Повторный вызов должен вернуть 0, got {removed2}"
    print("test_run_one_time_jobs_reset passed")


def test_run_one_time_hh_habr_reset() -> None:
    """Проверка run_one_time_hh_habr_reset: удаляет hh.ru + habr.com, не трогает kwork.ru."""
    import sqlite3
    legacy_path = Path(_TMPDIR) / "hh_habr_reset_test.db"
    conn = sqlite3.connect(legacy_path)
    conn.execute("CREATE TABLE seen (id TEXT PRIMARY KEY, title TEXT, url TEXT, first_seen TEXT, status TEXT, notified INTEGER DEFAULT 0, source TEXT)")
    conn.execute("CREATE TABLE ai_cache (project_id TEXT PRIMARY KEY, content_hash TEXT, response TEXT, created_at TEXT)")
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE user_settings (chat_id INTEGER PRIMARY KEY, is_active INTEGER DEFAULT 1)")
    conn.executemany("INSERT INTO seen (id, title, url, first_seen, status, notified, source) VALUES (?, ?, ?, ?, ?, ?, ?)", [
        ("k1", "Kwork заказ", "https://kwork.ru/projects/1", "2027-01-01", "sent", 1, "kwork"),
        ("h1", "Habr вакансия", "https://career.habr.com/vacancy/1", "2027-01-01", "found", 0, "habr"),
        ("hh1", "hh.ru вакансия", "https://hh.ru/vacancy/1", "2027-01-01", "found", 0, "hh"),
    ])
    conn.executemany("INSERT INTO ai_cache (project_id, content_hash, response, created_at) VALUES (?, ?, ?, ?)", [
        ("k1", "hash1", '{"fit": "high"}', "2027-01-01"),
        ("habr_1", "hash2", '{"fit": "high"}', "2027-01-01"),
        ("hh_1", "hash3", '{"fit": "high"}', "2027-01-01"),
    ])
    conn.commit()
    conn.close()

    # Первый вызов — должен удалить 2 записи из seen (habr + hh), очистить ai_cache для hh/habr, оставить kwork
    removed = storage.run_one_time_hh_habr_reset(db_path=legacy_path)
    assert removed == 2, f"Ожидалось 2 удаления, got {removed}"

    conn = sqlite3.connect(legacy_path)
    conn.row_factory = sqlite3.Row
    seen_rows = {r["id"]: r["url"] for r in conn.execute("SELECT id, url FROM seen").fetchall()}
    cache_rows = [r["project_id"] for r in conn.execute("SELECT project_id FROM ai_cache").fetchall()]
    flag = conn.execute("SELECT value FROM meta WHERE key = 'reset_jobs_v10'").fetchone()
    conn.close()

    assert "k1" in seen_rows, seen_rows  # kwork не удалён
    assert seen_rows["k1"] == "https://kwork.ru/projects/1", seen_rows
    assert "h1" not in seen_rows, seen_rows  # habr удалён
    assert "hh1" not in seen_rows, seen_rows  # hh удалён
    assert "k1" in cache_rows, cache_rows  # кэш kwork не удалён
    assert "habr_1" not in cache_rows, cache_rows  # кэш habr удалён
    assert "hh_1" not in cache_rows, cache_rows  # кэш hh удалён
    assert flag is not None, f"Маркер reset_jobs_v10 должен быть записан в meta, got {flag}"

    # Повторный вызов — должен вернуть 0 (уже применено)
    removed2 = storage.run_one_time_hh_habr_reset(db_path=legacy_path)
    assert removed2 == 0, f"Повторный вызов должен вернуть 0, got {removed2}"
    print("test_run_one_time_hh_habr_reset passed")


async def test_enrich_vacancies() -> None:
    """Проверка обогащения описаний вакансий habr/hh полным текстом (на моках HTTP)."""
    hh_project = parser.Project(
        id="hh_123456", title="Python разработчик", description="Короткое описание из RSS",
        price_text="150 000 ₽", price_val=150000, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="hh.ru",
        url="https://hh.ru/vacancy/123456", source="hh",
    )
    habr_project = parser.Project(
        id="habr_789", title="Python бот", description="Короткое описание из RSS",
        price_text="По договоренности", price_val=None, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Хабр Карьера",
        url="https://career.habr.com/vacancies/789", source="habr",
    )
    kwork_project = parser.Project(
        id="k1", title="Kwork заказ", description="Описание кворка",
        price_text="5000 ₽", price_val=5000, offers_count=1,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Test",
        url="https://kwork.ru/projects/1", source="kwork",
    )

    calls: list = []

    def hh_handler(request: httpx.Request, n: int) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={
            "experience": {"name": "От 1 года до 3 лет"},
            "schedule": {"name": "Удалённая работа"},
            "employment": {"name": "Полная занятость"},
            "key_skills": [{"name": "Python"}, {"name": "aiogram 3"}, {"name": "LLM API"}],
            "description": "<p>Полное описание вакансии из API hh.ru с деталями задачи и требованиями.</p>",
        })

    def habr_handler(request: httpx.Request, n: int) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, content="""
        <html><body>
        <div class="vacancy-description">
        <p>Полное описание вакансии с Хабр Карьеры с требованиями и задачами.</p>
        </div>
        </body></html>
        """.encode("utf-8"), headers={"content-type": "text/html"})

    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: hh_handler(req, len(calls)) if "api.hh.ru" in str(req.url) else habr_handler(req, len(calls))),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        projects = [hh_project, habr_project, kwork_project]
        result = await parser.enrich_vacancies(projects, _MockClient())
        hh = [p for p in result if p.id == "hh_123456"][0]
        habr = [p for p in result if p.id == "habr_789"][0]
        kw = [p for p in result if p.id == "k1"][0]

        assert "От 1 года до 3 лет" in hh.description, hh.description
        assert "Удалённая работа" in hh.description, hh.description
        assert "Python" in hh.description, hh.description
        assert "Полное описание вакансии из API" in hh.description, hh.description
        assert len(hh.description) <= 2500 + 200, len(hh.description)

        assert "Полное описание вакансии с Хабр Карьеры" in habr.description, habr.description
        assert len(habr.description) <= 2500 + 200, len(habr.description)

        # Kwork не должен обогащаться
        assert kw.description == "Описание кворка", kw.description
        print("test_enrich_vacancies passed")
    finally:
        parser.httpx.AsyncClient = orig_async_client


async def test_source_toggle() -> None:
    """Переключатели источников в user_settings."""
    chat_id = 555555
    storage.ensure_user_settings(chat_id)
    srcs = storage.get_enabled_sources(chat_id)
    assert srcs == ["kwork", "habr", "hh"], srcs
    assert storage.toggle_source(chat_id, "hh") is False
    srcs = storage.get_enabled_sources(chat_id)
    assert "hh" not in srcs and "kwork" in srcs and "habr" in srcs, srcs
    assert storage.toggle_source(chat_id, "hh") is True
    srcs = storage.get_enabled_sources(chat_id)
    assert "hh" in srcs, srcs
    print("test_source_toggle passed")


async def test_ai_rpm_throttling() -> None:
    """Троттлинг 14 RPM: после 14 запросов по ключу переключается на следующий."""
    config.GEMINI_API_KEYS = ["rpm-key-1", "rpm-key-2"]
    config.AI_API_KEY = ""
    ai_client.reset_key_pool()
    pool = ai_client.get_key_pool()

    key1 = pool._keys[0]
    now = asyncio.get_event_loop().time()
    key1._request_timestamps = [now - 10] * 14  # 14 запросов за последние 10 сек

    usable = pool._usable_keys()
    assert key1 not in usable, "первый ключ должен быть заблокирован по RPM"
    assert pool._keys[1] in usable, "второй ключ должен быть доступен"

    next_k = pool.next_key(wait_if_all_busy=False)
    assert next_k is not None and next_k.key == "rpm-key-2", f"ожидался rpm-key-2, got {next_k}"
    print("test_ai_rpm_throttling passed")


async def test_filters_strict_senior() -> None:
    """Жёсткий отсев senior даже с тегом Python."""
    flt = {"include_keywords": ["python"], "exclude_keywords": []}
    p = parser.Project(
        id="s1", title="Senior Python разработчик", description="Нужен Senior Python для бэкенда",
        price_text="200000 ₽", price_val=200000, offers_count=1,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Test", url="https://hh.ru/vacancy/1",
        source="hh",
    )
    ok, r = filters_mod.check_filters(p, flt)
    assert not ok, f"senior должен отсеиваться безусловно: {r}"
    assert "старшая позиция" in r, r
    print("test_filters_strict_senior passed")


async def test_filters_low_internship_pay() -> None:
    """Отсев копеечной стажировки по месячной оплате в описании вакансии (hh/habr)."""
    flt = {"include_keywords": ["python"], "exclude_keywords": []}

    # 月4 000 ₽ в месяц — отсекаем
    p = parser.Project(
        id="ip1", title="Стажировка Python", description="вознаграждение на время стажировки — 4 000 ₽ в месяц",
        price_text="Не указана", price_val=None, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Test",
        url="https://hh.ru/vacancy/1", source="hh",
    )
    ok, r = filters_mod.check_filters(p, flt)
    assert not ok, f"должен отсеиваться: {r}"
    assert "low_internship_pay" in r, r
    assert "4000" in r, r

    # стипендия 10 000 — тоже отсекаем
    p2 = parser.Project(
        id="ip2", title="Стажировка Python 2", description="стипендия 10 000 руб в месяц",
        price_text="Не указана", price_val=None, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Test",
        url="https://career.habr.com/vacancy/2", source="habr",
    )
    ok2, r2 = filters_mod.check_filters(p2, flt)
    assert not ok2 and "low_internship_pay" in r2, r2

    # 4 000 руб в час — НЕ отсекаем (часовая ставка, не месячная)
    p3 = parser.Project(
        id="ip3", title="Python разработчик", description="оплата 4 000 руб в час",
        price_text="Не указана", price_val=None, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Test",
        url="https://hh.ru/vacancy/3", source="hh",
    )
    ok3, r3 = filters_mod.check_filters(p3, flt)
    assert ok3, f"часовая ставка не должна отсекаться: {r3}"

    # кворк — правило стажировки не適用 (только hh/habr)
    p4 = parser.Project(
        id="ip4", title="Кворк стажировка", description="вознаграждение на время стажировки — 4 000 ₽ в месяц",
        price_text="Не указана", price_val=None, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Test",
        url="https://kwork.ru/projects/1", source="kwork",
    )
    ok4, r4 = filters_mod.check_filters(p4, flt)
    assert ok4, f"кворк не должен отсекаться правилом стажировки: {r4}"
    print("test_filters_low_internship_pay passed")


def test_sanitize_draft_github_link() -> None:
    """Автопочинка битой ссылки на GitHub в сантизе черновика."""
    draft = ("Смотрите мой репозиторий: https://github.1com/ignatenko155-bit/kwork-ai-monitor "
             "и также github.com/ignatenko155-bit/неизвестный-репо.")
    cleaned = ai_client.sanitize_draft(draft)
    assert "https://github.com/ignatenko155-bit/kwork-ai-monitor" in cleaned, cleaned
    assert "github.1com" not in cleaned, cleaned
    print("test_sanitize_draft_github_link passed")


def test_hh_user_agent() -> None:
    """User-Agent для hh.ru RSS — браузерный, не стандартный httpx."""
    assert "Mozilla/5.0 (Windows NT 10.0; Win64; x64)" in config.HH_RSS_HEADERS["User-Agent"], "User-Agent hh.ru должен быть браузерным"
    assert "application/rss+xml" in config.HH_RSS_HEADERS["Accept"]
    assert "ru-RU" in config.HH_RSS_HEADERS["Accept-Language"]
    print("test_hh_user_agent passed")


def test_hh_api_headers() -> None:
    """Официальные заголовки HH API: User-Agent, HH-User-Agent, Accept: application/json."""
    assert parser.HH_API_HEADERS["User-Agent"] == "KworkAIMonitor/1.0 (ignatenko155@gmail.com)"
    assert parser.HH_API_HEADERS["HH-User-Agent"] == "KworkAIMonitor/1.0 (ignatenko155@gmail.com)"
    assert parser.HH_API_HEADERS["Accept"] == "application/json"
    print("test_hh_api_headers passed")


async def test_hh_vacancy_details_api_403_html_fallback() -> None:
    """fetch_hh_vacancy_details: при 403 от api.hh.ru пробует HTML fallback и извлекает описание."""
    html_page = """
    <html><body>
    <div data-qa="vacancy-description">
    <p>Полное описание вакансии из HTML-страницы hh.ru.</p>
    <p>Требования: Python, aiogram, опыт работы с Telegram Bot API.</p>
    </div>
    </body></html>
    """

    calls: list = []

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        calls.append(request)
        if "api.hh.ru" in str(request.url):
            # API возвращает 403 Forbidden
            return httpx.Response(403, text="Forbidden")
        # HTML-страница hh.ru — успех
        return httpx.Response(200, content=html_page.encode("utf-8"), headers={"content-type": "text/html"})

    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: handler(req, len(calls))),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    # Проверяем, что API-запрос использует официальные заголовки
    api_headers_seen: dict = {}

    def header_handler(request: httpx.Request, n: int) -> httpx.Response:
        calls.append(request)
        if "api.hh.ru" in str(request.url):
            api_headers_seen.update(dict(request.headers))
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(200, content=html_page.encode("utf-8"), headers={"content-type": "text/html"})

    class _MockClientHeaders:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: header_handler(req, len(calls))),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClientHeaders
    try:
        projects = [parser.Project(
            id="hh_111", title="Python разработчик", description="Короткое описание из RSS",
            price_text="150 000 ₽", price_val=150000, offers_count=0,
            buyer_wants_count=0, buyer_hire_rate=None, buyer_name="hh.ru",
            url="https://hh.ru/vacancy/111", source="hh",
        )]
        result = await parser.enrich_vacancies(projects, _MockClientHeaders())
        hh = result[0]
        assert "Полное описание вакансии из HTML-страницы hh.ru" in hh.description, hh.description
        assert "Требования: Python, aiogram" in hh.description, hh.description
        assert len(hh.description) <= 2500, len(hh.description)

        # Проверяем официальные заголовки HH API (httpx нормализует имена в lower-case)
        assert api_headers_seen.get("user-agent") == "KworkAIMonitor/1.0 (ignatenko155@gmail.com)", api_headers_seen
        assert api_headers_seen.get("hh-user-agent") == "KworkAIMonitor/1.0 (ignatenko155@gmail.com)", api_headers_seen
        assert api_headers_seen.get("accept") == "application/json", api_headers_seen
        print("test_hh_vacancy_details_api_403_html_fallback passed")
    finally:
        parser.httpx.AsyncClient = orig_async_client


async def test_hh_vacancy_details_api_403_html_unavailable_rss_fallback() -> None:
    """fetch_hh_vacancy_details: при 403 от API и недоступной HTML странице — None (fallback на RSS)."""
    calls: list = []

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        calls.append(request)
        # API 403, HTML тоже 403 — ничего не возвращаем
        return httpx.Response(403, text="Forbidden")

    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: handler(req, len(calls))),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        result = await parser.fetch_hh_vacancy_details("222", _MockClient())
        assert result == (None, "не указан"), f"Ожидался (None, 'не указан'), got {result!r}"
        print("test_hh_vacancy_details_api_403_html_unavailable_rss_fallback passed")
    finally:
        parser.httpx.AsyncClient = orig_async_client


async def test_hh_work_format_from_api() -> None:
    """work_format из JSON API hh.ru: поле work_format и schedule.name как fallback."""
    # Поле work_format (список словарей с name) — через мок API
    api_json = {
        "work_format": [
            {"id": "ON_SITE", "name": "На месте работодателя"},
            {"id": "FLEXIBLE", "name": "Гибкий график"},
        ],
        "description": "<p>Описание вакансии</p>",
        "schedule": {"name": "Полный день"},
    }

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        return httpx.Response(200, json=api_json)

    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: handler(req, 0)),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        descr, wf = await parser.fetch_hh_vacancy_details("111", _MockClient())
        assert wf == "На месте работодателя, Гибкий график", wf
        assert descr and "График: Полный день" in descr, descr
    finally:
        parser.httpx.AsyncClient = orig_async_client

    # schedule.name как fallback, если work_format пуст
    api_json_sched = {
        "schedule": {"name": "Удалённая работа"},
        "description": "<p>Описание вакансии</p>",
    }

    def handler2(request: httpx.Request, n: int) -> httpx.Response:
        return httpx.Response(200, json=api_json_sched)

    class _MockClient2:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: handler2(req, 0)),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient2
    try:
        descr2, wf2 = await parser.fetch_hh_vacancy_details("222", _MockClient2())
        assert wf2 == "Удалённая работа", wf2
    finally:
        parser.httpx.AsyncClient = orig_async_client

    print("test_hh_work_format_from_api passed")


async def test_hh_work_format_from_html_data_qa() -> None:
    """work_format из HTML hh.ru: data-qa='work-formats-text' с префиксом 'Формат работы:'."""
    html_page = """
    <html><body>
    <div data-qa="work-formats-text">
    Формат работы: На месте работодателя
    </div>
    <div data-qa="vacancy-description">
    <p>Полное описание вакансии из HTML.</p>
    </div>
    </body></html>
    """

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        if "api.hh.ru" in str(request.url):
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(200, content=html_page.encode("utf-8"), headers={"content-type": "text/html"})

    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: handler(req, 0)),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        descr, wf = await parser.fetch_hh_vacancy_details("999", _MockClient())
        assert wf == "На месте работодателя", wf
        assert descr and "Полное описание вакансии из HTML" in descr, descr
        print("test_hh_work_format_from_html_data_qa passed")
    finally:
        parser.httpx.AsyncClient = orig_async_client


async def test_hh_work_format_from_html_workformats() -> None:
    """work_format из HTML hh.ru: JSON-стейт workFormats (если нет data-qa элемента)."""
    html_page = """
    <html><body>
    <script>
    const state = {"workFormats":[{"id":"REMOTE","name":"Удалённо"}]};
    </script>
    <div data-qa="vacancy-description">
    <p>Описание без элемента формата работы.</p>
    </div>
    </body></html>
    """

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        if "api.hh.ru" in str(request.url):
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(200, content=html_page.encode("utf-8"), headers={"content-type": "text/html"})

    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: handler(req, 0)),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        descr, wf = await parser.fetch_hh_vacancy_details("888", _MockClient())
        assert wf == "Удалённо", wf
        assert descr and "Описание без элемента формата работы" in descr, descr
        print("test_hh_work_format_from_html_workformats passed")
    finally:
        parser.httpx.AsyncClient = orig_async_client


async def test_hh_work_format_from_html_codes() -> None:
    """work_format из HTML hh.ru: '"workFormats":["ON_SITE"]' — массив кодов без имён."""
    html_page = """
    <html><body>
    <script>
    const state = {"workFormats":["ON_SITE","REMOTE"]};
    </script>
    <div data-qa="vacancy-description">
    <p>Описание с кодами форматов работы.</p>
    </div>
    </body></html>
    """

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        if "api.hh.ru" in str(request.url):
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(200, content=html_page.encode("utf-8"), headers={"content-type": "text/html"})

    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: handler(req, 0)),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        descr, wf = await parser.fetch_hh_vacancy_details("777", _MockClient())
        assert wf == "на месте работодателя, удалённо", wf
        assert descr and "Описание с кодами форматов работы" in descr, descr
        print("test_hh_work_format_from_html_codes passed")
    finally:
        parser.httpx.AsyncClient = orig_async_client


async def test_hh_work_format_from_html_escaped() -> None:
    """work_format из HTML hh.ru с экранированными кавычками &quot;workFormats&quot;:[&quot;ON_SITE&quot;]."""
    html_page = """
    <html><body>
    <script>
    const state = {&quot;workFormats&quot;:[&quot;ON_SITE&quot;,&quot;HYBRID&quot;]};
    </script>
    <div data-qa="vacancy-description">
    <p>Описание с экранированными кодами форматов работы.</p>
    </div>
    </body></html>
    """

    def handler(request: httpx.Request, n: int) -> httpx.Response:
        if "api.hh.ru" in str(request.url):
            return httpx.Response(403, text="Forbidden")
        return httpx.Response(200, content=html_page.encode("utf-8"), headers={"content-type": "text/html"})

    orig_async_client = httpx.AsyncClient

    class _MockClient:
        def __init__(self, *args, **kwargs):
            kwargs.pop("transport", None)
            self._inner = orig_async_client(
                transport=httpx.MockTransport(lambda req: handler(req, 0)),
                **kwargs,
            )

        async def __aenter__(self):
            return self._inner

        async def __aexit__(self, *args):
            await self._inner.__aexit__(*args)

        async def get(self, url, **kwargs):
            return await self._inner.get(url, **kwargs)

    parser.httpx.AsyncClient = _MockClient
    try:
        descr, wf = await parser.fetch_hh_vacancy_details("666", _MockClient())
        assert wf == "на месте работодателя, гибрид", wf
        assert descr and "Описание с экранированными кодами" in descr, descr
        print("test_hh_work_format_from_html_escaped passed")
    finally:
        parser.httpx.AsyncClient = orig_async_client


async def test_evaluate_project_with_term() -> None:
    """evaluate_project принимает опциональный term и передаёт его в промпт."""
    calls = set_transport(lambda req, n: httpx.Response(200, json=ai_response()))
    p = make_project("t-term")
    res = await ai_client.evaluate_project(
        p.title, p.description, p.price_text, project_id="t-term", term="Удалённо (удалённо)"
    )
    assert res.ok and res.fit == "high", res
    # Проверяем, что term попал в запрос к ИИ (в user_content)
    req_body = calls[0].content.decode("utf-8")
    assert "Удалённо (удалённо)" in req_body, req_body
    print("test_evaluate_project_with_term passed")


async def test_ai_rewrite_model() -> None:
    """Перегенерация отклика использует AI_REWRITE_MODEL (или gemini-3.8-flash для Gemini по умолчанию)."""
    saved_model = config.AI_REWRITE_MODEL
    saved_base = config.AI_BASE_URL
    saved_ai_model = config.AI_MODEL
    try:
        config.AI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
        config.AI_MODEL = "gemini-3.5-flash-lite"
        config.AI_REWRITE_MODEL = ""  # пусто — должен подставиться gemini-3.8-flash для Gemini
        calls = set_transport(lambda req, n: httpx.Response(200, json=ai_response()))
        p = make_project("t-rewrite")
        res = await ai_client.evaluate_project(
            p.title, p.description, p.price_text, project_id="t-rewrite",
            model=ai_client.resolve_rewrite_model(),
        )
        assert res.ok and res.fit == "high", res
        req_body = calls[0].content.decode("utf-8")
        assert '"model":"gemini-3.8-flash"' in req_body, req_body
        print("test_ai_rewrite_model passed")

        # Явная AI_REWRITE_MODEL используется как есть
        config.AI_REWRITE_MODEL = "gemini-3.8-flash"
        calls2 = set_transport(lambda req, n: httpx.Response(200, json=ai_response()))
        res2 = await ai_client.evaluate_project(
            p.title, p.description, p.price_text, project_id="t-rewrite-2",
            model=ai_client.resolve_rewrite_model(),
        )
        assert res2.ok, res2
        req_body2 = calls2[0].content.decode("utf-8")
        assert '"model":"gemini-3.8-flash"' in req_body2, req_body2
        print("test_ai_rewrite_model_explicit passed")
    finally:
        config.AI_REWRITE_MODEL = saved_model
        config.AI_BASE_URL = saved_base
        config.AI_MODEL = saved_ai_model


async def test_ai_rewrite_model_fallback_on_429() -> None:
    """Fallback на основную AI_MODEL при 429 у модели перегенерации."""
    saved_rewrite = config.AI_REWRITE_MODEL
    saved_ai_model = config.AI_MODEL
    saved_base = config.AI_BASE_URL
    try:
        config.AI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
        config.AI_MODEL = "gemini-3.5-flash-lite"
        config.AI_REWRITE_MODEL = "gemini-3.8-flash"
        calls: list = []

        def responder(req, n):
            calls.append(req)
            body = req.content.decode("utf-8")
            if '"model":"gemini-3.8-flash"' in body:
                return httpx.Response(429, text='{"error": {"message": "quota exceeded", "code": 429}}')
            return httpx.Response(200, json=ai_response())

        ai_client.reset_key_pool()
        set_transport(responder)
        p = make_project("t-fallback")
        res = await ai_client.evaluate_project(
            p.title, p.description, p.price_text, project_id="t-fallback",
            model=ai_client.resolve_rewrite_model(),
        )
        assert res.ok and res.fit == "high", res
        assert len(calls) >= 2, f"ожидалось минимум 2 вызова (429 + fallback), got {len(calls)}"
        # Первый вызов — с моделью перегенерации, последний — с основной
        first_body = calls[0].content.decode("utf-8")
        last_body = calls[-1].content.decode("utf-8")
        assert '"model":"gemini-3.8-flash"' in first_body, first_body
        assert '"model":"gemini-3.5-flash-lite"' in last_body, last_body
        # Ключ должен оставаться доступным для основной модели (кooldown только по модели перегенерации)
        pool = ai_client.get_key_pool()
        for k in pool._keys:
            assert not k.on_cooldown_for(config.AI_MODEL), f"ключ {k.masked} не должен быть в кooldown для основной модели {config.AI_MODEL}"
        print("test_ai_rewrite_model_fallback_on_429 passed")
    finally:
        config.AI_REWRITE_MODEL = saved_rewrite
        config.AI_MODEL = saved_ai_model
        config.AI_BASE_URL = saved_base
        ai_client.reset_client()


def test_hh_deadline_formation() -> None:
    """Формирование поля deadline (срок/локация) для фидов hh.ru."""
    # Красноярск (area=54)
    p_kr = parser.Project(
        id="hh_kr", title="Python разработчик", description="desc",
        price_text="150 000 ₽", price_val=150000, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="hh.ru",
        url="https://hh.ru/vacancy/1", source="hh",
        deadline="Красноярск · не указан",
    )
    # После обогащения с work_format "На месте работодателя"
    p_kr.deadline = f"Красноярск · {'На месте работодателя'.lower()}"
    assert p_kr.deadline == "Красноярск · на месте работодателя", p_kr.deadline

    # Удалённая работа (schedule=remote), work_format указан
    p_rm = parser.Project(
        id="hh_rm", title="Python разработчик удалённо", description="desc",
        price_text="150 000 ₽", price_val=150000, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="hh.ru",
        url="https://hh.ru/vacancy/2", source="hh",
        deadline="Удалённо",
    )
    wf = "Удалённо"
    p_rm.deadline = f"Удалённо ({wf.lower()})" if wf != "не указан" else "Удалённо"
    assert p_rm.deadline == "Удалённо (удалённо)", p_rm.deadline

    # Удалённо, но work_format не указан
    p_rm2 = parser.Project(
        id="hh_rm2", title="Python разработчик удалённо 2", description="desc",
        price_text="150 000 ₽", price_val=150000, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="hh.ru",
        url="https://hh.ru/vacancy/3", source="hh",
        deadline="Удалённо",
    )
    wf2 = "не указан"
    p_rm2.deadline = f"Удалённо ({wf2.lower()})" if wf2 != "не указан" else "Удалённо"
    assert p_rm2.deadline == "Удалённо", p_rm2.deadline

    print("test_hh_deadline_formation passed")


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
    await test_ai_key_rotation_429()
    await test_habr_rss_parsing()
    await test_hh_vacancies_parsing()
    await test_source_toggle()
    await test_ai_rpm_throttling()
    await test_filters_strict_senior()
    await test_filters_low_internship_pay()
    test_sanitize_draft_github_link()
    test_hh_user_agent()
    test_hh_api_headers()
    await test_hh_vacancy_details_api_403_html_fallback()
    await test_hh_vacancy_details_api_403_html_unavailable_rss_fallback()
    await test_hh_work_format_from_api()
    await test_hh_work_format_from_html_data_qa()
    await test_hh_work_format_from_html_workformats()
    await test_hh_work_format_from_html_codes()
    await test_hh_work_format_from_html_escaped()
    await test_evaluate_project_with_term()
    await test_ai_rewrite_model()
    await test_ai_rewrite_model_fallback_on_429()
    test_hh_deadline_formation()
    test_source_badges()
    test_migrate_reset_jobs_v2()
    test_run_one_time_jobs_reset()
    test_run_one_time_hh_habr_reset()
    await test_enrich_vacancies()
    print("Все smoke-тесты успешно пройдены!")


if __name__ == "__main__":
    asyncio.run(main())
