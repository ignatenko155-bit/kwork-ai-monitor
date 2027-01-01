"""Клавиатуры бота настроек мониторинга Kwork."""
from __future__ import annotations

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

# =====================================================================
# Главное Reply-меню (кнопки внизу экрана)
# =====================================================================

def main_reply_keyboard(is_active: bool) -> ReplyKeyboardMarkup:
    toggle_text = "⏸ Пауза" if is_active else "▶️ Старт"
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=toggle_text), KeyboardButton(text="🚀 Проверить сейчас")],
            [KeyboardButton(text="🌐 Источники"), KeyboardButton(text="🔑 API-ключи ИИ")],
            [KeyboardButton(text="📋 Свежие находки"), KeyboardButton(text="🤫 Тихий режим")],
            [KeyboardButton(text="🔍 Фильтры (Слова / Бюджет)"), KeyboardButton(text="📊 Статистика суток")],
            [KeyboardButton(text="🛠 Мой стек (Промпт)"), KeyboardButton(text="🎛 Порог оценки ИИ")],
            [KeyboardButton(text="💾 Бэкап")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выберите пункт меню…",
        one_time_keyboard=False,
    )


# =====================================================================
# Инлайн-меню фильтров
# =====================================================================

def filters_menu_keyboard(include: list[str], exclude: list[str], min_budget: int) -> InlineKeyboardMarkup:
    inc_view = ", ".join(include) if include else "— нет —"
    exc_view = ", ".join(exclude) if exclude else "— нет —"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"📥 Ключевые слова: {inc_view}", callback_data="filters:view_inc")],
            [InlineKeyboardButton(text=f"🚫 Минус-слова: {exc_view}", callback_data="filters:view_exc")],
            [InlineKeyboardButton(text="➕ Добавить ключевые слова", callback_data="filters:add_inc")],
            [InlineKeyboardButton(text="➕ Добавить минус-слова", callback_data="filters:add_exc")],
            [InlineKeyboardButton(text="🗑 Удалить слово", callback_data="filters:del_word")],
            [InlineKeyboardButton(text=f"💰 Мин. бюджет: {min_budget} ₽", callback_data="filters:budget")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back:menu")],
        ]
    )


def filters_view_keyboard(words: list[str], kind: str, back_cb: str = "menu:filters") -> InlineKeyboardMarkup:
    """Список слов для просмотра (по одной кнопке на слово, максимум 12 штук)."""
    rows = []
    for w in words[:12]:
        rows.append([InlineKeyboardButton(text=f"• {w}", callback_data=f"{kind}:{w}")])
    if not rows:
        rows.append([InlineKeyboardButton(text="(список пуст)", callback_data="noop")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад к фильтрам", callback_data=back_cb)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def delete_word_keyboard(words: list[str]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=f"🗑 {w}", callback_data=f"del_word:{w}")] for w in words[:20]]
    if not rows:
        rows.append([InlineKeyboardButton(text="(список пуст)", callback_data="noop")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад к фильтрам", callback_data="menu:filters")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# =====================================================================
# Порог оценки ИИ
# =====================================================================

def threshold_menu_keyboard(current: int) -> InlineKeyboardMarkup:
    rows = []
    for score in (5, 6, 7, 8):
        mark = " ✅" if score == current else ""
        rows.append([InlineKeyboardButton(text=f"От {score}/10{mark}", callback_data=f"threshold:set:{score}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# =====================================================================
# Карточка заказа — инлайн-кнопки под сообщением
# =====================================================================

def card_keyboard(project_url: str, project_id: str, replied: bool = False) -> InlineKeyboardMarkup:
    reply_text = "☑️ Отклик отправлен" if replied else "✅ Откликнулся"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔗 Открыть заказ", url=project_url),
                InlineKeyboardButton(text="🔄 Переписать отклик", callback_data=f"card:rewrite:{project_id}"),
            ],
            [
                InlineKeyboardButton(text="🚫 В минус-слова", callback_data=f"card:minus:{project_id}"),
                InlineKeyboardButton(text=reply_text, callback_data=f"card:replied:{project_id}"),
            ],
        ]
    )


# =====================================================================
# Подменю источников (вкл/выкл по отдельности)
# =====================================================================

SOURCE_LABELS = {
    "kwork": "Kwork",
    "habr": "Хабр Карьера",
    "hh": "hh.ru",
}

def sources_menu_keyboard(enabled_sources: list[str]) -> InlineKeyboardMarkup:
    rows = []
    for src in ("kwork", "habr", "hh"):
        mark = "✅" if src in enabled_sources else "❌"
        rows.append([InlineKeyboardButton(
            text=f"{mark} {SOURCE_LABELS[src]}",
            callback_data=f"source:toggle:{src}",
        )])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# =====================================================================
# Подменю ключей ИИ (пул и статус)
# =====================================================================

def ai_keys_menu_keyboard(keys: list[dict]) -> InlineKeyboardMarkup:
    rows = []
    for k in keys[:10]:
        status_short = "Активен" if k["is_active"] and not k["on_cooldown"] else ("Кулдаун" if k["on_cooldown"] else "Выкл")
        rows.append([InlineKeyboardButton(
            text=f"{k['masked']} · {status_short} · {k['daily_requests']} запросов",
            callback_data="noop",
        )])
    rows.append([InlineKeyboardButton(text="➕ Добавить ключ", callback_data="ai:key:add")])
    rows.append([InlineKeyboardButton(text="🔄 Сбросить кулдауны", callback_data="ai:key:reset")])
    rows.append([InlineKeyboardButton(text="🧪 Тест ключей", callback_data="ai:key:test")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# =====================================================================
# Фильтр /last по источнику
# =====================================================================

def last_source_filter_keyboard(current: str = "all") -> InlineKeyboardMarkup:
    labels = {
        "all": "Все",
        "kwork": "Kwork",
        "habr": "Хабр",
        "hh": "hh.ru",
    }
    rows = []
    for src, label in (("all", "Все"), ("kwork", "Kwork"), ("habr", "Хабр"), ("hh", "hh.ru")):
        mark = " ✅" if src == current else ""
        rows.append([InlineKeyboardButton(text=f"{label}{mark}", callback_data=f"last:src:{src}")])
    rows.append([InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# =====================================================================
# Тихий / ночной режим
# =====================================================================

def silent_mode_keyboard(enabled: bool) -> InlineKeyboardMarkup:
    state_text = "Выключить тихий режим" if enabled else "Включить тихий режим"
    mark = " ✅" if enabled else ""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"🤫 Тихий режим{mark}", callback_data="silent:toggle")],
            [InlineKeyboardButton(text="⬅️ Назад в меню", callback_data="back:menu")],
        ]
    )
