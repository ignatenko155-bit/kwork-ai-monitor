"""Основной модуль мониторинга проектов Kwork и отправки уведомлений."""
from __future__ import annotations

import sys

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import asyncio
import httpx
import logging
from datetime import datetime, timezone

import ai_client
import config
import handlers
import notifier
import parser
import storage
import user_settings
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import LinkPreviewOptions
from filters import check_filters, is_priority

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

logger = logging.getLogger(__name__)

async def run_monitor(bot: Bot) -> None:
    chat_id = config.ADMIN_CHAT_ID
    s = user_settings.get_user_settings(chat_id)
    if not s["is_active"] or storage.is_paused():
        return

    enabled_sources = storage.get_enabled_sources(chat_id)
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    storage.set_meta("last_check_at", now_str)
    storage.set_meta("last_status", "проверка...")
    storage.set_meta("last_detail", "")

    try:
        res = await parser.fetch_all_sources(enabled_sources, config.KWORK_COOKIE)
        if res.status == "error" and not res.projects:
            storage.set_meta("last_status", f"ошибка: {res.status}")
            storage.set_meta("last_detail", str(res.detail))
            return

        projects = res.projects or []
        storage.set_meta("last_status", "ок")
        storage.set_meta("last_detail", f"найдено {len(projects)}")

        filters_cfg = config.load_filters()
        counts = {"checked": 0, "filtered": 0, "ai_passed": 0}
        src_counts = {src: {"checked": 0, "filtered": 0, "ai_passed": 0} for src in enabled_sources}

        async with httpx.AsyncClient(
            timeout=25.0, follow_redirects=True, headers=parser.HEADERS, trust_env=False, verify=config.get_ssl_verify()
        ) as enrich_client:
            for p in reversed(projects):
                source = getattr(p, "source", "kwork")
                if storage.is_handled(p.id):
                    continue

                user_settings.increment_stat(chat_id, "checked", 1)
                counts["checked"] += 1
                src_counts.setdefault(source, {"checked": 0, "filtered": 0, "ai_passed": 0})
                src_counts[source]["checked"] += 1

                try:
                    ok_filter, filter_reason = check_filters(p, filters_cfg, min_budget=s["min_budget"])

                    if not ok_filter:
                        storage.mark_seen(p, status="garbage", notified=1)
                        user_settings.increment_stat(chat_id, "filtered", 1)
                        counts["filtered"] += 1
                        src_counts[source]["filtered"] += 1
                        storage.increment_source_stat(chat_id, source, "filtered", 1)
                        continue

                    # Обогащаем описание вакансии полным текстом перед ИИ-оценкой (только habr/hh)
                    await parser.enrich_vacancies([p], enrich_client)

                    priority = is_priority(filter_reason)
                    ai_res = await ai_client.evaluate_project(
                        title=p.title,
                        description=p.description or "",
                        budget=getattr(p, "budget", "") or getattr(p, "price_text", ""),
                        project_id=str(p.id),
                        user_stack=s["user_stack"],
                        source=getattr(p, "source", "kwork"),
                        term=getattr(p, "deadline", ""),
                    )

                    if not ai_res.ok and ai_res.limit_reached:
                        # Лимит ИИ исчерпан: проект не помечаем обработанным, вернёмся к нему после сброса лимита
                        logger.warning("Дневной лимит ИИ исчерпан — проект %s оставлен необработанным", p.id)
                        storage.set_meta("last_detail", f"найдено {len(projects)}, лимит ИИ исчерпан")
                        break

                    # Защита от спама при 429: все ключи пула исчерпали квоту
                    if not ai_res.ok and ("все ключи пула исчерпаны" in (ai_res.error or "").lower() or "429" in (ai_res.error or "")):
                        # Не помечаем проект как seen — перепроверим после выхода ключей из кулдауна
                        err_lower = (ai_res.error or "").lower()
                        if "все ключи пула исчерпаны" in err_lower:
                            now_ts = datetime.now(timezone.utc).timestamp()
                            last_notify = storage.get_meta("last_quota_exhausted_notify", "0")
                            try:
                                last_ts = float(last_notify)
                            except ValueError:
                                last_ts = 0.0
                            if now_ts - last_ts >= 3600:
                                storage.set_meta("last_quota_exhausted_notify", str(now_ts))
                                try:
                                    await bot.send_message(
                                        chat_id=config.ADMIN_CHAT_ID,
                                        text="⚠️ Все API-ключи ИИ временно исчерпали квоту (429). Проверка возобновится автоматически после кулдауна или добавления нового ключа.",
                                        link_preview_options=NO_PREVIEW,
                                    )
                                except TelegramAPIError:
                                    pass
                        continue

                    storage.mark_seen(p, status="found", notified=0)
                    storage.set_ai_fields(
                        pid=p.id,
                        fit=ai_res.fit,
                        reason=ai_res.reason,
                        draft=ai_res.draft,
                        verdict=ai_res.verdict,
                        risk=ai_res.risk,
                        draft_reply=ai_res.draft_reply,
                        score=ai_res.fit_score,
                        price=ai_res.price,
                        term=ai_res.term
                    )

                    if ai_res.ok and ai_res.fit == "low" and not config.AI_NOTIFY_NO:
                        storage.mark_seen(p, status="skipped", notified=1)
                        continue

                    # Порог оценки ИИ: ниже min_ai_score карточка не отправляется
                    if ai_res.fit_score < s["min_ai_score"]:
                        storage.mark_seen(p, status="skipped_low", notified=1)
                        continue

                    user_settings.increment_stat(chat_id, "ai_passed", 1)
                    counts["ai_passed"] += 1
                    src_counts[source]["ai_passed"] += 1
                    storage.increment_source_stat(chat_id, source, "ai_passed", 1)

                    card_text = notifier.format_project_card(p, ai_res, priority=priority and ai_res.fit != "low")
                    reply_markup = notifier.get_card_keyboard(p.url, str(p.id), replied=False)

                    try:
                        await bot.send_message(
                            chat_id=config.ADMIN_CHAT_ID,
                            text=card_text,
                            reply_markup=reply_markup,
                            link_preview_options=NO_PREVIEW,
                            disable_notification=s.get("silent_mode", False),
                        )
                        status_final = "sent" if ai_res.ok else "sent_ai_error"
                        storage.mark_seen(p, status=status_final, notified=1)
                        await asyncio.sleep(0.5)
                    except TelegramAPIError as te:
                        logger.error(f"Telegram error for project {p.id}: {te}")
                except Exception:
                    logger.exception(f"Ошибка обработки проекта {p.id}")
                    continue

        # Сохраняем статистику по источникам за сегодня
        for src, c in src_counts.items():
            storage.increment_source_stat(chat_id, src, "checked", c["checked"])
            storage.increment_source_stat(chat_id, src, "filtered", c["filtered"])
            storage.increment_source_stat(chat_id, src, "ai_passed", c["ai_passed"])

        return {"checked": counts["checked"], "filtered": counts["filtered"], "ai_passed": counts["ai_passed"], "src_counts": src_counts}

    except Exception as e:
        storage.set_meta("last_status", "ошибка цикла")
        storage.set_meta("last_detail", str(e))
        logger.exception("Monitor loop error")
        return None

async def monitor_loop(bot: Bot) -> None:
    while True:
        try:
            await run_monitor(bot)
        except Exception as e:
            logger.exception(f"Exception in monitor_loop: {e}")
        await asyncio.sleep(max(10, int(config.POLL_INTERVAL_SEC)))

async def main() -> None:
    log_file = config.BASE_DIR / "boot_err.txt"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(log_file, encoding="utf-8", mode="a"),
        ],
    )

    storage.init_db()
    removed = storage.run_one_time_jobs_reset(marker_key="reset_jobs_v6")
    logger.info("One-time jobs reset: removed %d records", removed)
    removed_hh = storage.run_one_time_hh_habr_reset(marker_key="reset_jobs_v10")
    logger.info("One-time hh.ru/habr.com reset: removed %d records", removed_hh)
    removed_cache = storage.run_one_time_ai_cache_reset(marker_key="reset_jobs_v11")
    logger.info("One-time ai_cache reset: cleared %d rows", removed_cache)
    config.load_filters()
    user_settings.ensure_user_settings(config.ADMIN_CHAT_ID)

    try:
        config.validate()
    except config.ConfigError as e:
        logger.error(f"Ошибка конфигурации: {e}")
        sys.exit(1)

    session = None
    if config.PROXY_URL:
        try:
            import aiohttp_socks  # noqa: F401
        except ImportError:
            logger.error("PROXY_URL задан, но не установлен aiohttp-socks: pip install aiohttp-socks")
            sys.exit(1)
        session = AiohttpSession(proxy=config.PROXY_URL)
        logger.info(f"Telegram через прокси: {config.mask_proxy_url(config.PROXY_URL)}")

    bot = Bot(token=config.BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(handlers.router)

    logger.info("Starting Kwork Monitor Bot...")
    loop_task = asyncio.create_task(monitor_loop(bot))

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        loop_task.cancel()
        await bot.session.close()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Bot stopped by user.")
        sys.exit(130)
    except SystemExit as e:
        if e.code not in (None, 0):
            logger.error(f"Bot stopped with exit code: {e.code}")
        else:
            logger.info("Bot stopped.")
        raise
