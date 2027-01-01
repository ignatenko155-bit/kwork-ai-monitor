"""Префильтр заказов Kwork: отсев только явного мусора."""
from __future__ import annotations
import re
from parser import Project

PRIORITY = "приоритет"
PASSED = "прошёл"
GARBAGE = "мусор"
CHEAP_TAG = "Быстрый старт / Низкий бюджет"

def _kw_found(keyword: str, text: str) -> bool:
    if len(keyword) <= 3:
        return re.search(rf"(?<![0-9a-zа-яё]){re.escape(keyword)}(?![0-9a-zа-яё])", text) is not None
    return keyword in text

def _stop_word_found(stem: str, text: str) -> bool:
    stem = (stem or "").strip()
    if not stem:
        return False
    parts = [part for part in stem.split() if part]
    if len(parts) > 1:
        return all(
            _kw_found(part, text) if len(part) <= 3 else _stop_word_found(part, text)
            for part in parts
        )
    return re.search(rf"(?<![0-9a-zа-яё]){re.escape(stem)}", text) is not None

def is_priority(reason: str) -> bool:
    return str(reason or "").startswith(PRIORITY)

def _keyword_list(value) -> list[str]:
    """Возвращает список непустых строковых ключевых слов (неверные типы игнорируются)."""
    if not isinstance(value, (list, tuple)):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def offers_pressure(p: Project, flt: dict) -> str:
    raw = flt.get("max_offers") if isinstance(flt, dict) else None
    if raw is None or isinstance(raw, bool):
        return ""
    try:
        max_off = int(raw)
    except (TypeError, ValueError, OverflowError):
        return ""
    if max_off <= 0 or p.offers_count <= max_off:
        return ""
    return f"много откликов ({p.offers_count})"

def _cheap_big_order(p: Project, flt: dict, descr: str) -> str:
    """Отсев «копеечный бюджет за большой объём» до вызова ИИ."""
    raw_budget = flt.get("cheap_budget") if isinstance(flt, dict) else None
    raw_chars = flt.get("cheap_budget_min_chars") if isinstance(flt, dict) else None
    try:
        cheap_budget = float(raw_budget) if raw_budget is not None and not isinstance(raw_budget, bool) else 0
        min_chars = int(raw_chars) if raw_chars is not None and not isinstance(raw_chars, bool) else 0
    except (TypeError, ValueError, OverflowError):
        return ""
    if cheap_budget <= 0 or min_chars <= 0:
        return ""
    price = getattr(p, "price_val", None)
    if price is None or isinstance(price, bool):
        return ""
    try:
        if float(price) > cheap_budget or len(descr) < min_chars:
            return ""
    except (TypeError, ValueError):
        return ""
    return f"копеечный бюджет ({price} ₽) за большой объём ({len(descr)} симв.)"


def check_filters(p: Project, flt: dict, min_budget: int | None = None) -> tuple[bool, str]:
    if not isinstance(flt, dict):
        flt = {}
    title = (getattr(p, "title", "") or "").strip()
    descr = (getattr(p, "description", "") or "").strip()
    if not title and not descr:
        return False, f"{GARBAGE}: пустой заказ (нет ни заголовка, ни описания)"
    # Жёсткий отсев по минимальному бюджету — не тратим лимит ИИ на дешёвые заказы.
    # Бюджет не указан (None/0) — не режем, пропускаем на проверку.
    try:
        mb = int(min_budget) if min_budget is not None else 0
    except (TypeError, ValueError):
        mb = 0
    price = getattr(p, "price_val", None)
    if mb > 0 and price is not None and not isinstance(price, bool):
        try:
            if float(price) < mb:
                return False, f"{GARBAGE}: бюджет ниже порога ({float(price):g} ₽ < {mb} ₽)"
        except (TypeError, ValueError):
            pass
    text = f"{title} {descr}".lower()

    # --- Детерминированный пре-фильтр для вакансий Хабр Карьера и hh.ru ---
    source = getattr(p, "source", "kwork") or "kwork"
    if source in ("habr", "hh"):
        # Старшие позиции — отсеиваем, если в тексте нет профильного стека Python/AI/QA/Frontend
        senior_markers = ("senior", "lead", "тимлид", "техлид", "руководитель", "cto", "architect")
        if any(m in text for m in senior_markers):
            profile_stack = ("python", "питон", "ai", "ии", "qa", "тестир", "фронтенд", "frontend", "бот", "телеграм", "скрипт", "автоматиз")
            if not any(ps in text for ps in profile_stack):
                return False, f"{GARBAGE}: старшая позиция без профильного стека Python/AI/QA/Frontend"
        # Непрофильные стеки — отсеиваем, если нет профильного совпадения
        offstack_markers = ("1с", "1c", "java", "c#", ".net", "php", "golang", "c++", "cpp")
        found_offstack = [m for m in offstack_markers if m in text]
        if found_offstack:
            profile_stack = ("python", "питон", "ai", "ии", "qa", "тестир", "фронтенд", "frontend", "бот", "телеграм", "скрипт", "автоматиз")
            if not any(ps in text for ps in profile_stack):
                return False, f"{GARBAGE}: непрофильный стек ({', '.join(found_offstack)})"

    for ex in _keyword_list(flt.get("exclude_keywords")):
        ex_clean = ex.lower()
        if _stop_word_found(ex_clean, text):
            return False, f"{GARBAGE}: стоп-слово «{ex}»"
    pressure = offers_pressure(p, flt)
    if pressure:
        return False, f"{GARBAGE}: {pressure}"
    # Дешёвый бюджет за большой объём больше НЕ отсеивается в мусор —
    # для новичка задачи за 500–2000 ₽ приоритетны для наработки рейтинга.
    # Вместо garbage добавляем тег в причину прохождения.
    cheap_tag = _cheap_big_order(p, flt, descr)
    priority = False
    for inc in _keyword_list(flt.get("include_keywords")):
        if _kw_found(inc.lower(), text):
            priority = True
            break
    reason = PRIORITY if priority else PASSED
    if cheap_tag:
        reason = f"{reason} · {CHEAP_TAG}"
    return True, reason

def match_filters(p: Project, flt: dict) -> bool:
    ok, _ = check_filters(p, flt)
    return ok
