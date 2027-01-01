"""Обработчики команд Telegram и callback-запросов."""
from __future__ import annotations

import html
import sqlite3
import tempfile
from pathlib import Path

import config
import parser
import storage
import ai_client
import user_settings
import keyboards
from keyboards import SOURCE_LABELS
import notifier
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, InaccessibleMessage, InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Message
from filters import check_filters, is_priority
from notifier import get_template_text, truncate_html, get_card_keyboard
from menu_states import SettingsFSM

router = Router()

NO_PREVIEW = LinkPreviewOptions(is_disabled=True)

def is_admin(user_id: int, chat_id: int) -> bool:
    admin_id = config.ADMIN_CHAT_ID
    if isinstance(admin_id, int):
        return chat_id == admin_id or user_id == admin_id
    return str(chat_id) == str(admin_id) or str(user_id) == str(admin_id)

@router.message(CommandStart())
async def cmd_start(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    paused = storage.is_paused()
    last_check = storage.get_meta("last_check_at", "ещё не было")
    text = (
        "🤖 <b>Kwork Monitor Bot</b> запущен и работает.\n\n"
        f"⏸ Пауза: {'да' if paused else 'нет'} · ⏱ Интервал: {config.POLL_INTERVAL_SEC} сек\n"
        f"🕒 Последняя проверка: {html.escape(str(last_check))}\n"
        f"🗄 В базе: {storage.count_seen()} · 📈 Сегодня: {storage.count_today()}\n\n"
        "<b>Команды:</b>\n"
        "/status — статус мониторинга и статистика по статусам\n"
        "/last — показать 5 свежих проектов и проверку фильтров\n"
        "/pause — поставить на паузу\n"
        "/resume — возобновить мониторинг\n"
        "/backup — прислать бэкап seen.db и filters.json"
    )
    await message.answer(text)

@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return

    last_check = storage.get_meta("last_check_at", "ещё не было")
    last_status = storage.get_meta("last_status", "нет данных")
    last_detail = storage.get_meta("last_detail", "")
    paused = storage.is_paused()
    
    total_seen = storage.count_seen()
    today_seen = storage.count_today()
    status_counts = storage.count_by_status()
    
    status_emoji = "⏸ НА ПАУЗЕ" if paused else "🟢 РАБОТАЕТ"
    
    counts_lines = []
    for st, cnt in status_counts.items():
        counts_lines.append(f"• <code>{html.escape(st)}</code>: {cnt}")
    counts_str = "\n".join(counts_lines) if counts_lines else "• нет данных"

    text = (
        f"<b>Статус Kwork Monitor:</b> {status_emoji}\n\n"
        f"⏱ <b>Интервал:</b> {config.POLL_INTERVAL_SEC} сек\n"
        f"🕒 <b>Последняя проверка:</b> {html.escape(str(last_check))}\n"
        f"📊 <b>Kwork:</b> {html.escape(str(last_status))} ({html.escape(str(last_detail))})\n"
        f"🗄 <b>Всего в базе:</b> {total_seen} | 📈 <b>Сегодня:</b> {today_seen}\n\n"
        f"<b>По статусам:</b>\n{counts_str}\n\n"
        f"🔗 <b>URL:</b> <a href=\"{html.escape(config.KWORK_URL)}\">ссылка</a>"
    )
    await message.answer(text, link_preview_options=NO_PREVIEW)

@router.message(Command("last"))
async def cmd_last(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return

    msg = await message.answer("⏳ Делаю свежий запрос к Kwork…")

    try:
        res = await parser.fetch_projects(config.kwork_urls(), config.KWORK_COOKIE)
        if res.status != "ok" or not res.projects:
            await msg.edit_text(
                f"⚠️ Не удалось получить проекты.\nСтатус: <code>{html.escape(str(res.status))}</code>\n"
                f"Детали: {html.escape(str(res.detail))}"
            )
            return

        flt = config.load_filters()
        projects = res.projects[:5]

        lines = [f"<b>🔍 5 свежих проектов с Kwork</b>:\n"]
        for idx, p in enumerate(projects, 1):
            title_raw = p.title or ""
            if len(title_raw) > 100:
                title_raw = title_raw[:97] + "…"
            title = html.escape(title_raw)
            
            hire_str = f"{p.buyer_hire_rate}%" if p.buyer_hire_rate is not None else "—"
            ok, reason = check_filters(p, flt)
            if not ok:
                status_line = f"❌ мусор ({html.escape(str(reason))})"
            elif is_priority(reason):
                status_line = f"🔥 приоритет ({html.escape(str(reason))})"
            else:
                status_line = "✅ прошёл"

            lines.append(
                f"<b>{idx}. {title}</b>\n"
                f"💰 {html.escape(p.price_text)} · 👥 отклики: {p.offers_count} · 👤 наём: {hire_str}\n"
                f"🔗 <a href=\"{html.escape(p.url)}\">{html.escape(p.url)}</a>\n"
                f"статус: {status_line}\n"
            )

        text = truncate_html("\n".join(lines), 4096)
        await msg.edit_text(text, link_preview_options=NO_PREVIEW)
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка при запросе: {html.escape(str(e))}")

@router.message(Command("pause"))
async def cmd_pause(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    storage.set_paused(True)
    user_settings.set_user_setting(message.chat.id, "is_active", 0)
    await message.answer("⏸ Мониторинг поставлен на паузу. /resume для возобновления.")

@router.message(Command("resume"))
async def cmd_resume(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    storage.set_paused(False)
    user_settings.set_user_setting(message.chat.id, "is_active", 1)
    await message.answer("▶️ Мониторинг возобновлен!")


def make_db_snapshot(src_path, dst_path) -> None:
    """Создаёт согласованный снимок SQLite-базы через online backup API (безопасно при WAL)."""
    src = sqlite3.connect(str(src_path))
    try:
        dst = sqlite3.connect(str(dst_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


@router.message(Command("backup"))
async def cmd_backup(message: Message) -> None:
    """Только для ADMIN_CHAT_ID: присылает свежий снимок seen.db и файл filters.json."""
    admin_id = config.ADMIN_CHAT_ID
    chat_id = message.chat.id
    if str(chat_id) != str(admin_id) or not is_admin(message.from_user.id, chat_id):
        return

    db_path = Path(storage.DB_PATH)
    if db_path.exists():
        try:
            with tempfile.TemporaryDirectory(prefix="kwork_backup_") as tmp_dir:
                snap_path = Path(tmp_dir) / "seen.db"
                make_db_snapshot(db_path, snap_path)
                await message.answer_document(FSInputFile(str(snap_path), filename="seen.db"))
        except Exception as e:
            await message.answer(f"❌ Не удалось подготовить бэкап базы: {html.escape(str(e))}")
    else:
        await message.answer("⚠️ Файл базы <code>seen.db</code> ещё не создан — бэкапить нечего.")

    filters_path = config.BASE_DIR / "filters.json"
    if filters_path.exists():
        await message.answer_document(FSInputFile(str(filters_path), filename="filters.json"))
    else:
        await message.answer("⚠️ Файл <code>filters.json</code> ещё не создан — бэкапить нечего.")


@router.callback_query(F.data.startswith("tpl:"))
async def callback_template(callback: CallbackQuery) -> None:
    msg = callback.message
    chat_id = msg.chat.id if msg else callback.from_user.id
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    if len(parts) < 2 or not parts[1]:
        await callback.answer("Неверный шаблон", show_alert=True)
        return

    tpl_key = parts[1]
    text = get_template_text(tpl_key)
    reply_text = f"📋 <b>Шаблон для копирования:</b>\n\n<code>{html.escape(text)}</code>"
    if isinstance(msg, Message):
        await msg.answer(reply_text)
    elif isinstance(msg, InaccessibleMessage):
        # Сообщение недоступно (удалено или старше 48 часов): отвечаем в чат напрямую
        if callback.bot is None:
            await callback.answer("Сообщение недоступно", show_alert=True)
            return
        await callback.bot.send_message(chat_id=chat_id, text=reply_text)
    else:
        if callback.bot is None:
            await callback.answer("Неверный шаблон", show_alert=True)
            return
        await callback.bot.send_message(chat_id=chat_id, text=reply_text)
    await callback.answer("Шаблон отправлен 👇")


def _cb_chat_id(callback: CallbackQuery) -> int:
    msg = callback.message
    return msg.chat.id if msg is not None else callback.from_user.id


async def _edit_or_answer(callback: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    """Редактирует сообщение с кнопками, а если недоступно — шлёт новое в чат.

    ReplyKeyboardMarkup нельзя передавать в edit_text (только InlineKeyboardMarkup или None).
    Если передана reply-клавиатура — текст редактируется без клавиатуры, а клавиатура
    отправляется отдельным сообщением.
    """
    from aiogram.types import ReplyKeyboardMarkup
    msg = callback.message
    chat_id = _cb_chat_id(callback)
    is_reply_kb = isinstance(reply_markup, ReplyKeyboardMarkup)
    if isinstance(msg, Message):
        await msg.edit_text(
            text, reply_markup=None if is_reply_kb else reply_markup, link_preview_options=NO_PREVIEW
        )
        if is_reply_kb:
            await callback.bot.send_message(chat_id=chat_id, text=" ", reply_markup=reply_markup)
    else:
        if callback.bot is None:
            await callback.answer("Сообщение недоступно", show_alert=True)
            return
        if is_reply_kb:
            await callback.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, link_preview_options=NO_PREVIEW)
        else:
            await callback.bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup, link_preview_options=NO_PREVIEW)


# =====================================================================
# Команда /menu и reply-кнопки главного меню
# =====================================================================

@router.message(Command("menu"))
async def cmd_menu(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    s = user_settings.get_user_settings(chat_id)
    await message.answer(
        "📋 <b>Главное меню настроек</b>\nВыберите раздел:",
        reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
    )


@router.message(F.text.in_({"▶️ Старт", "⏸ Пауза"}))
async def cmd_toggle(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    new_active = user_settings.toggle_user_active(chat_id)
    storage.set_paused(not new_active)
    s = user_settings.get_user_settings(chat_id)
    await message.answer(
        f"{'▶️ Мониторинг запущен' if new_active else '⏸ Мониторинг на паузе'}",
        reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
    )


@router.message(F.text == "🔍 Фильтры (Слова / Бюджет)")
async def cmd_filters(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    s = user_settings.get_user_settings(chat_id)
    await message.answer(
        "🔍 <b>Фильтры</b>\nНастройте подбор заказов:",
        reply_markup=keyboards.filters_menu_keyboard(s["include_keywords"], s["exclude_keywords"], s["min_budget"]),
    )


@router.message(F.text == "🛠 Мой стек (Промпт)")
async def cmd_stack(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    s = user_settings.get_user_settings(chat_id)
    stack = s["user_stack"] or user_settings.get_default_settings()["user_stack"]
    text = (
        f"🛠 <b>Ваш стек (подставляется в промпт ИИ):</b>\n\n"
        f"<code>{html.escape(stack)}</code>\n\n"
        "Нажмите «Изменить стек», чтобы обновить описание навыков."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Изменить стек", callback_data="stack:edit")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back:menu")],
        ]
    )
    await message.answer(text, reply_markup=kb)


@router.message(F.text == "🎛 Порог оценки ИИ")
async def cmd_threshold(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    s = user_settings.get_user_settings(chat_id)
    await message.answer(
        f"🎛 <b>Порог оценки ИИ</b>\nТекущий: от {s['min_ai_score']}/10. "
        "Карточки с баллом ниже не присылаются.",
        reply_markup=keyboards.threshold_menu_keyboard(s["min_ai_score"]),
    )


@router.message(F.text == "📊 Статистика")
async def cmd_stats(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    s = user_settings.get_user_settings(chat_id)
    st = user_settings.get_user_stats(chat_id)
    text = (
        f"📊 <b>Статистика за сегодня</b>\n"
        f"🔍 Проверено заказов: {st['checked']}\n"
        f"🗑 Отфильтровано до ИИ: {st['filtered']}\n"
        f"🤖 Прошло порог ИИ (≥{s['min_ai_score']}/10): {st['ai_passed']}\n"
        f"▶️ Мониторинг: {'включён' if s['is_active'] else 'выключен'}"
    )
    await message.answer(text, reply_markup=keyboards.main_reply_keyboard(s["is_active"]))


@router.message(F.text == "🚀 Проверить сейчас")
async def cmd_check_now(message: Message) -> None:
    """Запуск проверки всех включённых источников вне очереди с кратким отчётом."""
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    s = user_settings.get_user_settings(chat_id)
    if not s["is_active"] or storage.is_paused():
        await message.answer("⚠️ Мониторинг на паузе. Включите его через «▶️ Старт».")
        return
    msg = await message.answer("🔄 Запускаю проверку всех включённых источников…")
    try:
        import bot as bot_mod
        stats = await bot_mod.run_monitor(message.bot)
        if stats is None:
            await msg.edit_text("⚠️ Проверка завершилась с ошибкой. Смотрите лог бота.")
            return
        lines = [
            f"🚀 <b>Проверка завершена</b>\n",
            f"🔍 Проверено новых: {stats['checked']}",
            f"🗑 Отсеяно до ИИ: {stats['filtered']}",
            f"🤖 Прошло ИИ: {stats['ai_passed']}",
            "",
            "<b>По источникам:</b>",
        ]
        for src, c in stats["src_counts"].items():
            label = {"kwork": "Kwork", "habr": "Хабр Карьера", "hh": "hh.ru"}.get(src, src)
            lines.append(f"• {label}: проверено {c['checked']}, отсеяно {c['filtered']}, прошло ИИ {c['ai_passed']}")
        await msg.delete()
        await message.answer(
            "\n".join(lines),
            reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
            link_preview_options=NO_PREVIEW,
        )
    except Exception as e:
        await msg.edit_text(f"❌ Ошибка при проверке: {html.escape(str(e))}")


@router.message(F.text == "🌐 Источники")
async def cmd_sources(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    s = user_settings.get_user_settings(chat_id)
    srcs = storage.get_enabled_sources(chat_id)
    await message.answer(
        "🌐 <b>Источники вакансий</b>\nВключите/отключите площадки одним нажатием:",
        reply_markup=keyboards.sources_menu_keyboard(srcs),
    )


@router.message(F.text == "🔑 API-ключи ИИ")
async def cmd_ai_keys(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    pool = ai_client.get_key_pool()
    keys = pool.all_status()
    await message.answer(
        "🔑 <b>Пул ключей ИИ</b>\nСтатус ключей и счётчик запросов за сутки:",
        reply_markup=keyboards.ai_keys_menu_keyboard(keys),
    )


@router.message(F.text == "📋 Свежие находки")
async def cmd_last_menu(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    await message.answer(
        "📋 <b>Свежие находки</b>\nВыберите источник для фильтра:",
        reply_markup=keyboards.last_source_filter_keyboard("all"),
    )


@router.message(F.text == "🤫 Тихий режим")
async def cmd_silent(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    enabled = storage.get_silent_mode(chat_id)
    await message.answer(
        f"🤫 <b>Тихий режим</b>\nСейчас: {'включён (уведомления без звука)' if enabled else 'выключен (со звуком)'}",
        reply_markup=keyboards.silent_mode_keyboard(enabled),
    )


@router.message(F.text == "📊 Статистика суток")
async def cmd_stats_day(message: Message) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    s = user_settings.get_user_settings(chat_id)
    st = user_settings.get_user_stats(chat_id)
    src_stats = storage.get_source_stats(chat_id)
    pool = ai_client.get_key_pool()
    keys = pool.all_status()
    keys_lines = []
    for k in keys:
        keys_lines.append(f"• {k['masked']} ({k['source']}): {k['daily_requests']} запросов, {k['status']}")
    keys_str = "\n".join(keys_lines) if keys_lines else "• ключей нет"
    src_lines = []
    for src in ("kwork", "habr", "hh"):
        label = {"kwork": "Kwork", "habr": "Хабр Карьера", "hh": "hh.ru"}[src]
        c = src_stats.get(src, {"checked": 0, "filtered": 0, "ai_passed": 0})
        src_lines.append(f"• {label}: проверено {c['checked']}, отсеяно {c['filtered']}, прошло ИИ {c['ai_passed']}")
    src_str = "\n".join(src_lines) if src_lines else "• нет данных"
    text = (
        f"📊 <b>Расширенная статистика за сутки</b>\n\n"
        f"🔍 Проверено всего: {st['checked']}\n"
        f"🗑 Отфильтровано до ИИ: {st['filtered']}\n"
        f"🤖 Прошло порог ИИ (≥{s['min_ai_score']}/10): {st['ai_passed']}\n\n"
        f"<b>По источникам:</b>\n{src_str}\n\n"
        f"<b>Пул ключей ИИ:</b>\n{keys_str}\n"
        f"▶️ Мониторинг: {'включён' if s['is_active'] else 'выключен'} · тихий режим: {'вкл' if storage.get_silent_mode(chat_id) else 'выкл'}"
    )
    await message.answer(text, reply_markup=keyboards.main_reply_keyboard(s["is_active"]))


@router.message(F.text == "💾 Бэкап")
async def cmd_backup_btn(message: Message) -> None:
    await cmd_backup(message)


# =====================================================================
# Инлайн-обработчики меню настроек
# =====================================================================

@router.callback_query(F.data == "back:menu")
async def cb_back_menu(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    s = user_settings.get_user_settings(chat_id)
    await _edit_or_answer(
        callback,
        "📋 <b>Главное меню настроек</b>\nВыберите раздел:",
        keyboards.main_reply_keyboard(s["is_active"]),
    )
    await callback.answer()


@router.callback_query(F.data == "menu:filters")
async def cb_menu_filters(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    s = user_settings.get_user_settings(chat_id)
    await _edit_or_answer(
        callback,
        "🔍 <b>Фильтры</b>\nНастройте подбор заказов:",
        keyboards.filters_menu_keyboard(s["include_keywords"], s["exclude_keywords"], s["min_budget"]),
    )
    await callback.answer()


@router.callback_query(F.data == "filters:view_inc")
async def cb_view_inc(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    s = user_settings.get_user_settings(chat_id)
    await _edit_or_answer(
        callback,
        "📥 <b>Ключевые слова (include):</b>\n" + (", ".join(s["include_keywords"]) if s["include_keywords"] else "(список пуст)"),
        keyboards.filters_view_keyboard(s["include_keywords"], "noop", "menu:filters"),
    )
    await callback.answer()


@router.callback_query(F.data == "filters:view_exc")
async def cb_view_exc(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    s = user_settings.get_user_settings(chat_id)
    await _edit_or_answer(
        callback,
        "🚫 <b>Минус-слова (exclude):</b>\n" + (", ".join(s["exclude_keywords"]) if s["exclude_keywords"] else "(список пуст)"),
        keyboards.filters_view_keyboard(s["exclude_keywords"], "noop", "menu:filters"),
    )
    await callback.answer()


@router.callback_query(F.data == "filters:add_inc")
async def cb_add_inc(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SettingsFSM.waiting_include_keywords)
    await _edit_or_answer(
        callback,
        "📥 Пришлите ключевые слова через запятую (например: <code>бот, телеграм, парсер</code>).",
    )
    await callback.answer()


@router.callback_query(F.data == "filters:add_exc")
async def cb_add_exc(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SettingsFSM.waiting_exclude_keywords)
    await _edit_or_answer(
        callback,
        "🚫 Пришлите минус-слова через запятую (например: <code>битрикс, тайilda, 1с</code>).",
    )
    await callback.answer()


@router.callback_query(F.data == "filters:del_word")
async def cb_del_word(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    s = user_settings.get_user_settings(chat_id)
    await _edit_or_answer(
        callback,
        "🗑 <b>Удалить минус-слово</b>\nНажмите на слово, чтобы убрать его из exclude_keywords:",
        keyboards.delete_word_keyboard(s["exclude_keywords"]),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("del_word:"))
async def cb_del_word_execute(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    word = callback.data.split(":", 1)[1]
    s = user_settings.get_user_settings(chat_id)
    exc = [w for w in s["exclude_keywords"] if w != word]
    user_settings.set_user_setting(chat_id, "exclude_keywords", exc)
    await _edit_or_answer(
        callback,
        f"🗑 Слово «{html.escape(word)}» удалено из минус-слов.",
        keyboards.delete_word_keyboard(exc),
    )
    await callback.answer("Удалено")


@router.callback_query(F.data == "filters:budget")
async def cb_budget(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SettingsFSM.waiting_budget)
    await _edit_or_answer(
        callback,
        "💰 Введите минимальный бюджет заказа в рублях (целое число, 0 — без ограничения).",
    )
    await callback.answer()


@router.callback_query(F.data == "menu:threshold")
async def cb_menu_threshold(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    s = user_settings.get_user_settings(chat_id)
    await _edit_or_answer(
        callback,
        f"🎛 <b>Порог оценки ИИ</b>\nТекущий: от {s['min_ai_score']}/10. Карточки с баллом ниже не присылаются.",
        keyboards.threshold_menu_keyboard(s["min_ai_score"]),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("threshold:set:"))
async def cb_threshold_set(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    score = int(callback.data.split(":")[2])
    user_settings.set_user_setting(chat_id, "min_ai_score", score)
    await _edit_or_answer(
        callback,
        f"🎛 Порог оценки ИИ установлен: от {score}/10",
        keyboards.threshold_menu_keyboard(score),
    )
    await callback.answer(f"Порог: {score}/10")


@router.callback_query(F.data == "menu:stack")
async def cb_menu_stack(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    s = user_settings.get_user_settings(chat_id)
    stack = s["user_stack"] or user_settings.get_default_settings()["user_stack"]
    text = (
        f"🛠 <b>Ваш стек (подставляется в промпт ИИ):</b>\n\n"
        f"<code>{html.escape(stack)}</code>\n\n"
        "Нажмите «Изменить стек», чтобы обновить описание навыков."
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Изменить стек", callback_data="stack:edit")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back:menu")],
        ]
    )
    await _edit_or_answer(callback, text, kb)
    await callback.answer()


@router.callback_query(F.data == "stack:edit")
async def cb_stack_edit(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SettingsFSM.waiting_stack)
    await _edit_or_answer(
        callback,
        "✏️ Пришлите новое описание вашего стека и навыков текстом. Оно подставится в системный промпт ИИ.",
    )
    await callback.answer()


@router.callback_query(F.data == "menu:stats")
async def cb_menu_stats(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    s = user_settings.get_user_settings(chat_id)
    st = user_settings.get_user_stats(chat_id)
    text = (
        f"📊 <b>Статистика за сегодня</b>\n"
        f"🔍 Проверено заказов: {st['checked']}\n"
        f"🗑 Отфильтровано до ИИ: {st['filtered']}\n"
        f"🤖 Прошло порог ИИ (≥{s['min_ai_score']}/10): {st['ai_passed']}\n"
        f"▶️ Мониторинг: {'включён' if s['is_active'] else 'выключен'}"
    )
    await _edit_or_answer(
        callback,
        text,
        keyboards.main_reply_keyboard(s["is_active"]),
    )
    await callback.answer()


@router.callback_query(F.data == "noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@router.callback_query(F.data.startswith("source:toggle:"))
async def cb_source_toggle(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    source = callback.data.split(":", 2)[2]
    now_on = storage.toggle_source(chat_id, source)
    s = user_settings.get_user_settings(chat_id)
    srcs = storage.get_enabled_sources(chat_id)
    await _edit_or_answer(
        callback,
        f"🌐 <b>Источники вакансий</b>\n{'✅ Включён' if now_on else '❌ Выключен'}: {SOURCE_LABELS.get(source, source)}",
        keyboards.sources_menu_keyboard(srcs),
    )
    await callback.answer()


@router.callback_query(F.data == "ai:key:add")
async def cb_ai_key_add(callback: CallbackQuery, state: FSMContext) -> None:
    await state.set_state(SettingsFSM.waiting_ai_key)
    await _edit_or_answer(
        callback,
        "🔑 Пришлите новый ключ API ИИ сообщением. Сообщение с ключом будет сразу удалено из чата для безопасности.",
    )
    await callback.answer()


@router.callback_query(F.data == "ai:key:reset")
async def cb_ai_key_reset(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    cnt = ai_client.get_key_pool().reset_cooldowns()
    await callback.answer(f"Кулдауны сброшены для {cnt} ключей", show_alert=True)


@router.callback_query(F.data == "ai:key:test")
async def cb_ai_key_test(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    await callback.answer("Тестирую ключи…")
    pool = ai_client.get_key_pool()
    results = await pool.test_all_keys(user_stack="")
    lines = ["🧪 <b>Тест ключей ИИ</b>\n"]
    for r in results:
        mark = "✅" if r["ok"] else "❌"
        err = f" — {html.escape(str(r['error']))}" if not r["ok"] and r["error"] else ""
        lines.append(f"{mark} {r['masked']} ({r['source']}){err}")
    s = user_settings.get_user_settings(chat_id)
    await _edit_or_answer(
        callback,
        "\n".join(lines),
        keyboards.ai_keys_menu_keyboard(pool.all_status()),
    )
    await callback.answer()


@router.callback_query(F.data.startswith("last:src:"))
async def cb_last_src(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    source = callback.data.split(":", 2)[2]
    await _show_last_filtered(callback, source)
    await callback.answer()


@router.callback_query(F.data == "silent:toggle")
async def cb_silent_toggle(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    cur = storage.get_silent_mode(chat_id)
    storage.set_silent_mode(chat_id, not cur)
    await _edit_or_answer(
        callback,
        f"🤫 <b>Тихий режим</b>\nСейчас: {'включён (без звука)' if not cur else 'выключен (со звуком)'}",
        keyboards.silent_mode_keyboard(not cur),
    )
    await callback.answer()


# =====================================================================
# FSM: ввод значений настроек
# =====================================================================

@router.message(SettingsFSM.waiting_include_keywords)
async def fsm_include_keywords(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    words = [w.strip() for w in (message.text or "").split(",") if w.strip()]
    s = user_settings.get_user_settings(chat_id)
    existing = set(s["include_keywords"])
    combined = list(existing) + [w for w in words if w not in existing]
    user_settings.set_user_setting(chat_id, "include_keywords", combined)
    await state.clear()
    await message.answer(
        f"✅ Добавлено ключевых слов: {len(words)}\nВсего в include: {len(combined)}",
        reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
    )


@router.message(SettingsFSM.waiting_exclude_keywords)
async def fsm_exclude_keywords(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    words = [w.strip() for w in (message.text or "").split(",") if w.strip()]
    s = user_settings.get_user_settings(chat_id)
    existing = set(s["exclude_keywords"])
    combined = list(existing) + [w for w in words if w not in existing]
    user_settings.set_user_setting(chat_id, "exclude_keywords", combined)
    await state.clear()
    await message.answer(
        f"✅ Добавлено минус-слов: {len(words)}\nВсего в exclude: {len(combined)}",
        reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
    )


@router.message(SettingsFSM.waiting_budget)
async def fsm_budget(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    text = (message.text or "").strip()
    try:
        val = int(text)
        if val < 0:
            raise ValueError
    except ValueError:
        await message.answer("❌ Нужно целое неотрицательное число (рубли).")
        return
    chat_id = message.chat.id
    user_settings.set_user_setting(chat_id, "min_budget", val)
    s = user_settings.get_user_settings(chat_id)
    await state.clear()
    await message.answer(
        f"✅ Мин. бюджет установлен: {val} ₽",
        reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
    )


@router.message(SettingsFSM.waiting_stack)
async def fsm_stack(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    user_settings.set_user_setting(chat_id, "user_stack", message.text or "")
    s = user_settings.get_user_settings(chat_id)
    await state.clear()
    await message.answer(
        "✅ Стек обновлён. Он будет использоваться при оценке заказов и генерации откликов.",
        reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
    )


@router.message(SettingsFSM.waiting_ai_key)
async def fsm_ai_key(message: Message, state: FSMContext) -> None:
    """Ввод нового ключа API ИИ сообщением. Сообщение с ключом сразу удаляется."""
    if not is_admin(message.from_user.id, message.chat.id):
        return
    chat_id = message.chat.id
    key = (message.text or "").strip()
    # Удаляем сообщение с ключом из чата для безопасности
    try:
        await message.delete()
    except Exception:
        pass
    s = user_settings.get_user_settings(chat_id)
    if not key:
        await message.answer(
            "❌ Ключ не может быть пустым.",
            reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
        )
        await state.clear()
        return
    added = storage.add_ai_key(key, source="user")
    # Перезагружаем пул, чтобы новый ключ сразу стал доступен
    try:
        ai_client.get_key_pool().load_from_db()
    except Exception:
        pass
    if added:
        await message.answer(
            f"✅ Ключ добавлен в пул: {config.mask_key(key)}",
            reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
        )
    else:
        await message.answer(
            f"⚠️ Такой ключ уже есть в пуле: {config.mask_key(key)}",
            reply_markup=keyboards.main_reply_keyboard(s["is_active"]),
        )
    await state.clear()


async def _show_last_filtered(target, source: str = "all") -> None:
    """Показать последние находки по источнику с причиной прохождения/отсева."""
    from types import SimpleNamespace

    if source == "all":
        rows = storage.get_projects_by_source("kwork", 7) + storage.get_projects_by_source("habr", 7) + storage.get_projects_by_source("hh", 7)
        rows.sort(key=lambda r: r.get("updated_at") or "", reverse=True)
        rows = rows[:10]
        title = "📋 <b>Свежие находки (все источники)</b>"
    else:
        rows = storage.get_projects_by_source(source, 10)
        label = SOURCE_LABELS.get(source, source)
        title = f"📋 <b>Свежие находки ({label})</b>"

    lines = [title + "\n"]
    if not rows:
        lines.append("Пока нет находок в базе.")
    else:
        for idx, r in enumerate(rows, 1):
            title_raw = r.get("title") or ""
            if len(title_raw) > 90:
                title_raw = title_raw[:87] + "…"
            src_label = SOURCE_LABELS.get(r.get("source", "kwork"), r.get("source", "kwork"))
            status = r.get("status") or "found"
            verdict = r.get("ai_verdict") or ""
            reason = r.get("ai_reason") or ""
            if status in ("sent", "sent_ai_error"):
                cause = f"✅ отправлено ({verdict})"
            elif status == "garbage":
                cause = f"❌ отсеяно: {html.escape(reason)}"
            elif status in ("skipped", "skipped_low"):
                cause = f"⏩ пропущено ({verdict or 'низкий балл'})"
            else:
                cause = f"⏳ в обработке ({verdict})"
            lines.append(
                f"<b>{idx}.</b> [{src_label}] {html.escape(title_raw)}\n"
                f"🔗 <a href=\"{html.escape(r.get('url') or '')}\">ссылка</a>\n"
                f"причина: {cause}"
            )

    text = notifier.truncate_html("\n".join(lines), 4096)

    # Определяем, сообщение это или callback
    msg = getattr(target, "message", None)
    chat_id = getattr(target, "chat", None)
    chat_id = chat_id.id if chat_id is not None else None
    if chat_id is None:
        # цель — callback
        chat_id = _cb_chat_id(target)
        if isinstance(msg, Message):
            await msg.edit_text(text, reply_markup=keyboards.last_source_filter_keyboard(source), link_preview_options=NO_PREVIEW)
        else:
            if target.bot is None:
                await target.answer("Сообщение недоступно", show_alert=True)
                return
            await target.bot.send_message(chat_id=chat_id, text=text, reply_markup=keyboards.last_source_filter_keyboard(source), link_preview_options=NO_PREVIEW)
    else:
        # цель — сообщение
        await target.answer(text, reply_markup=keyboards.last_source_filter_keyboard(source), link_preview_options=NO_PREVIEW)


# =====================================================================
# Инлайн-кнопки под карточками заказов
# =====================================================================

@router.callback_query(F.data.startswith("card:rewrite:"))
async def cb_card_rewrite(callback: CallbackQuery) -> None:
    try:
        await callback.answer("Генерирую вариант...")
    except TelegramBadRequest:
        pass
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    pid = callback.data.split(":", 2)[2]
    proj = storage.get_project(pid)
    if not proj:
        await callback.answer("Проект не найден в базе", show_alert=True)
        return
    s = user_settings.get_user_settings(chat_id)
    # Модель для перегенерации отклика («Переписать отклик») с автофоллбэком на основную AI_MODEL
    rewrite_model = ai_client.resolve_rewrite_model()
    res = await ai_client.evaluate_project(
        title=proj.get("title") or "",
        description=proj.get("description") or "",
        budget=proj.get("budget") or "",
        project_id=str(pid),
        user_stack=s["user_stack"],
        source=proj.get("source", "kwork"),
        model=rewrite_model,
    )
    if not res.ok:
        if callback.message is not None:
            await callback.message.answer(f"ИИ не ответил: {res.error or 'ошибка'}")
        else:
            await callback.answer(f"ИИ не ответил: {res.error or 'ошибка'}", show_alert=True)
        return
    # Защита от галлюцинаций при перегенерации отклика («Переписать отклик»)
    res.draft = ai_client.sanitize_draft(res.draft)
    storage.set_ai_fields(
        pid=str(pid), fit=res.fit, reason=res.reason, draft=res.draft,
        verdict=res.verdict, risk=res.risk, draft_reply=res.draft_reply,
        score=res.fit_score, price=res.price, term=res.term,
    )
    p = parser.Project(
        id=str(pid), title=proj.get("title") or "", description=proj.get("description") or "",
        price_text=proj.get("budget") or "", price_val=None, offers_count=0,
        buyer_wants_count=0, buyer_hire_rate=None, buyer_name="",
        url=proj.get("url") or f"https://kwork.ru/projects/{pid}",
    )
    card_text = notifier.format_project_card(p, res, priority=False)
    reply_markup = notifier.get_card_keyboard(p.url, str(p.id), replied=False)
    msg = callback.message
    if isinstance(msg, Message):
        await msg.edit_text(card_text, reply_markup=reply_markup, link_preview_options=NO_PREVIEW)
    else:
        if callback.bot is None:
            await callback.answer("Сообщение недоступно", show_alert=True)
            return
        await callback.bot.send_message(chat_id=chat_id, text=card_text, reply_markup=reply_markup, link_preview_options=NO_PREVIEW)
    await callback.answer("Отклик перезаписан 🔄")


@router.callback_query(F.data.startswith("card:minus:"))
async def cb_card_minus(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    pid = callback.data.split(":", 2)[2]
    proj = storage.get_project(pid)
    title = proj.get("title") or "" if proj else ""
    word = ""
    for w in title.split():
        w_clean = w.strip(".,!?:;()«»\"'–—-")
        if len(w_clean) > 3:
            word = w_clean
            break
    if not word:
        word = title[:30] if title else "заказ"
    s = user_settings.get_user_settings(chat_id)
    exc = set(s["exclude_keywords"])
    exc.add(word)
    user_settings.set_user_setting(chat_id, "exclude_keywords", sorted(exc))
    await callback.answer(f"➕ «{html.escape(word)}» добавлено в минус-слова", show_alert=True)


@router.callback_query(F.data.startswith("card:replied:"))
async def cb_card_replied(callback: CallbackQuery) -> None:
    chat_id = _cb_chat_id(callback)
    if not is_admin(callback.from_user.id, chat_id):
        await callback.answer("Доступ запрещен", show_alert=True)
        return
    pid = callback.data.split(":", 2)[2]
    storage.set_replied(pid, 1)
    proj = storage.get_project(pid)
    url = proj.get("url") if proj else ""
    msg = callback.message
    if isinstance(msg, Message):
        await msg.edit_reply_markup(reply_markup=notifier.get_card_keyboard(url, pid, replied=True))
    await callback.answer("Отмечено как откликнувшийся ☑️")
