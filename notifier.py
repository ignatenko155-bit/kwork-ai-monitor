"""Модуль формирования карточек уведомлений и шаблонов откликов."""
from __future__ import annotations
import html
import logging
import re
from ai_client import AIResult
from parser import Project
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import keyboards

logger = logging.getLogger(__name__)

FIT_ICONS = {
    "high": "🟢",
    "medium": "🟡",
    "low": "🔴"
}

FIT_LABELS = {
    "high": "HIGH",
    "medium": "MEDIUM",
    "low": "LOW"
}

SOURCE_BADGES = {
    "kwork": "🟢 Kwork",
    "habr": "🔵 Хабр Карьера",
    "hh": "🔴 hh.ru",
}

TEMPLATES = {
    "hello": "Здравствуйте! Готов приступить к выполнению вашего заказа в кратчайшие сроки. Есть большой опыт в аналогичных задачах.",
    "stack": "Здравствуйте! Отлично знаком со стеком технологий для вашего проекта. Готов обсудить детали и приступить к работе.",
    "speed": "Здравствуйте! Готов реализовать проект максимально быстро и качественно. Давайте обсудим ТЗ прямо сейчас!"
}

def get_template_text(key: str) -> str:
    return TEMPLATES.get(key, TEMPLATES["hello"])

_TAG_RE = re.compile(r"<(/?)(b|i|code|a)(?:\s[^>]*)?>")

def truncate_html(text: str, max_len: int = 4096) -> str:
    """Обрезка HTML-текста без разрыва тегов (закрывает незакрытые теги)."""
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 32]
    last_lt = cut.rfind("<")
    if last_lt > cut.rfind(">"):
        cut = cut[:last_lt]
    stack: list[str] = []
    for m in _TAG_RE.finditer(cut):
        if m.group(1):
            if stack and stack[-1] == m.group(2):
                stack.pop()
        else:
            stack.append(m.group(2))
    suffix = "..." + "".join(f"</{t}>" for t in reversed(stack))
    return cut.rstrip() + suffix

def _ai_block(ai: AIResult, source: str = "kwork") -> str:
    if not ai.ok:
        err_msg = html.escape(str(ai.error or "Неизвестная ошибка"))
        return f"AI ERROR: ⚠️ <b>ИИ не ответил:</b> <code>{err_msg}</code>"
    
    icon = FIT_ICONS.get(ai.fit, "🟡")
    label = FIT_LABELS.get(ai.fit, "MEDIUM")
    reason = html.escape((ai.reason or "")[:500])
    draft = html.escape((ai.draft or "")[:2500])
    
    lines = [f"{icon} <b>Совпадение:</b> {label} (оценка: {ai.fit_score}/10)"]
    price = html.escape((ai.price or "")[:100])
    term = html.escape((ai.term or "")[:100])
    if source in ("habr", "hh"):
        price_value = price if price else "Не указанa"
        lines.append(f"💰 <b>Зарплата:</b> {price_value}")
    else:
        if price:
            lines.append(f"💰 <b>Рекомендуемая цена:</b> {price}")
    if term:
        lines.append(f"⏱ <b>Срок:</b> {term}")
    lines += [
        f"💡 <b>Обоснование:</b> {reason}",
        f"📝 <b>Черновик отклика:</b>\n<code>{draft}</code>"
    ]
    if ai.warning:
        lines.append(f"⚠️ <i>{html.escape(ai.warning)}</i>")
    return "\n".join(lines)

def format_project_card(p: Project, ai: AIResult, priority: bool = False) -> str:
    header_parts = []
    source = getattr(p, "source", "kwork") or "kwork"
    header_parts.append(SOURCE_BADGES.get(source, f"📎 {html.escape(str(source))}"))
    if ai.ok:
        icon = FIT_ICONS.get(ai.fit, "🟡")
        label = FIT_LABELS.get(ai.fit, "MEDIUM")
        header_parts.append(f"{icon} <b>{label}</b>")
    else:
        header_parts.append("⚠️ <b>ИИ не ответил</b>")
        
    if priority:
        header_parts.append("🔥 <b>приоритет</b>")
        
    if ai.ok and ai.fit == "low":
        header_parts.append("⚠️ <b>Слабое совпадение</b>")
        
    header = " · ".join(header_parts)
    
    budget_val = html.escape(str(getattr(p, "budget", "") or getattr(p, "price_text", "") or ""))
    budget_str = f"💰 <b>Бюджет:</b> {budget_val}" if budget_val else ""
    # Для вакансий Хабр Карьера / hh.ru не выводим строку "Отклики: 0"
    offers_str = ""
    if source not in ("habr", "hh") and p.offers_count is not None:
        offers_str = f"👥 <b>Отклики:</b> {p.offers_count}"
    meta_parts = [x for x in [budget_str, offers_str] if x]
    meta = " | ".join(meta_parts)
    
    title_clean = html.escape((p.title or "")[:200])
    title = f"<b><a href=\"{html.escape(p.url)}\">{title_clean}</a></b>"
    
    descr_raw = p.description or ""
    descr = html.escape(descr_raw[:600])
    if len(descr_raw) > 600:
        descr += "..."
        
    ai_text = _ai_block(ai, source=source)
    
    card_parts = [header, title]
    if meta:
        card_parts.append(meta)
    if descr:
        card_parts.append(f"\n{descr}")
    card_parts.append(f"\n---\n{ai_text}")
    
    card = "\n".join(card_parts)
    return truncate_html(card, 4096)

def get_templates_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="💬 Приветствие", callback_data="tpl:hello"),
                InlineKeyboardButton(text="⚡️ По стеку", callback_data="tpl:stack"),
            ],
            [
                InlineKeyboardButton(text="🚀 Быстрый старт", callback_data="tpl:speed"),
            ]
        ]
    )


def get_card_keyboard(project_url: str, project_id: str, replied: bool = False) -> InlineKeyboardMarkup:
    """Инлайн-кнопки под карточкой заказа."""
    return keyboards.card_keyboard(project_url, project_id, replied=replied)
