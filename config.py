"""Настройки бота и загрузка фильтров из filters.json на лету."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent

# Загружаем сначала корневой .env (если есть), затем локальный kwork_monitor/.env с override=True
load_dotenv(PROJECT_ROOT / ".env", override=False)
load_dotenv(BASE_DIR / ".env", override=True)

BOT_TOKEN: str = (os.getenv("BOT_TOKEN") or "").strip()
ADMIN_CHAT_ID_RAW: str = (os.getenv("ADMIN_CHAT_ID") or "").strip()
PROXY_URL: str = (os.getenv("PROXY_URL") or "").strip()
KWORK_URL: str = (os.getenv("KWORK_URL") or "https://kwork.ru/projects?c=41").strip()
KWORK_COOKIE: str = (os.getenv("KWORK_COOKIE") or "").strip()

# Категории Kwork для мониторинга (через запятую, например "41,11").
# c=41 — Скрипты и боты, c=11 — Разработка и IT (мелкие задачи для новичка).
_KWORK_CATEGORIES_RAW: str = (os.getenv("KWORK_CATEGORIES") or "41,11").strip()
KWORK_CATEGORIES: list[str] = [c.strip() for c in _KWORK_CATEGORIES_RAW.split(",") if c.strip()] or ["41"]


def kwork_urls() -> list[str]:
    """Список URL категорий Kwork (без пагинации; страница добавляется в парсере)."""
    base = "https://kwork.ru/projects"
    return [f"{base}?c={cat}" for cat in KWORK_CATEGORIES]


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        logging.warning(f"{name}={raw!r} не число, беру дефолт {default}")
        return default


def _flag_env(name: str, default: int = 1) -> int:
    raw = (os.getenv(name) or "").strip().lower()
    if not raw:
        return default
    return 1 if raw in ("1", "true", "yes", "on") else 0


POLL_INTERVAL_SEC: int = _int_env("POLL_INTERVAL_SEC", 90)

try:
    ADMIN_CHAT_ID: int | str = int(ADMIN_CHAT_ID_RAW)
except ValueError:
    ADMIN_CHAT_ID = ADMIN_CHAT_ID_RAW

# --- ИИ-оценка проектов (OpenAI-совместимый /chat/completions) ---
DEFAULT_AI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
DEFAULT_AI_MODEL = "gemini-3.5-flash-lite"
DEEPSEEK_DEFAULT_BASE_URL = "https://api.deepseek.com"
DEEPSEEK_DEFAULT_MODEL = "deepseek-chat"

AI_ENABLED: int = _flag_env("AI_ENABLED", 1)
AI_NOTIFY_NO: int = _flag_env("AI_NOTIFY_NO", 1)
AI_USE_PROXY: int = _flag_env("AI_USE_PROXY", 0)
AI_DAILY_LIMIT: int = max(0, _int_env("AI_DAILY_LIMIT", 400))

_ai_key = (os.getenv("AI_API_KEY") or "").strip()
_ds_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
AI_API_KEY: str = _ai_key or _ds_key

# --- Пул ключей Gemini / LLM (с обратной совместимостью) ---
_gemini_env_keys_raw = (os.getenv("GEMINI_API_KEYS") or "").strip()
_gemini_single = (os.getenv("GEMINI_API_KEY") or "").strip()
_ai_api_single = (os.getenv("AI_API_KEY") or "").strip()


def _parse_comma_keys(raw: str) -> list[str]:
    """Разбивает строку ключей через запятую, чистит пробелы, отбрасывает пустые и дубли."""
    keys: list[str] = []
    for k in raw.split(","):
        k = k.strip()
        if k and k not in keys:
            keys.append(k)
    return keys


_gemini_keys = _parse_comma_keys(_gemini_env_keys_raw)
if _gemini_single and _gemini_single not in _gemini_keys:
    _gemini_keys.append(_gemini_single)
if _ai_api_single and _ai_api_single not in _gemini_keys:
    _gemini_keys.append(_ai_api_single)

GEMINI_API_KEYS: list[str] = _gemini_keys
GEMINI_API_KEY: str = _gemini_keys[0] if _gemini_keys else ""

# --- Троттлинг LLM (бесплатный тариф gemini-3.5-flash-lite: 15 RPM на ключ) ---
AI_RPM_LIMIT: int = _int_env("AI_RPM_LIMIT", 14)          # макс запросов за минуту на ключ (оставляем 1 в запас из 15)
AI_RPM_WINDOW_SEC: int = _int_env("AI_RPM_WINDOW_SEC", 60)  # окно расчёта RPM в секундах

_ai_base = (os.getenv("AI_BASE_URL") or "").strip()
_ai_model = (os.getenv("AI_MODEL") or "").strip()
_ds_base = (os.getenv("DEEPSEEK_BASE_URL") or "").strip()
_ds_model = (os.getenv("DEEPSEEK_MODEL") or "").strip()
_deepseek_fallback = (not _ai_key) and bool(_ds_key)

if _ai_base:
    AI_BASE_URL: str = _ai_base
elif _deepseek_fallback:
    AI_BASE_URL = _ds_base or DEEPSEEK_DEFAULT_BASE_URL
else:
    AI_BASE_URL = DEFAULT_AI_BASE_URL

if _ai_model:
    AI_MODEL: str = _ai_model
elif _deepseek_fallback:
    AI_MODEL = _ds_model or DEEPSEEK_DEFAULT_MODEL
else:
    AI_MODEL = DEFAULT_AI_MODEL

# --- Модель для перегенерации отклика («Переписать отклик») ---
_ai_rewrite_model = (os.getenv("AI_REWRITE_MODEL") or "").strip()
AI_REWRITE_MODEL: str = _ai_rewrite_model

class ConfigError(RuntimeError):
    """Ошибка конфигурации."""


def validate() -> None:
    if not BOT_TOKEN:
        raise ConfigError("BOT_TOKEN не задан в .env")
    if not ADMIN_CHAT_ID_RAW:
        raise ConfigError("ADMIN_CHAT_ID не задан в .env")
    if AI_ENABLED and not AI_API_KEY and not GEMINI_API_KEYS:
        logging.warning("AI_ENABLED=1, но нет AI_API_KEY/GEMINI_API_KEY/DEEPSEEK_API_KEY — ИИ-оценка недоступна, бот работает без неё.")
    elif AI_ENABLED and not AI_API_KEY and GEMINI_API_KEYS:
        logging.info("AI_ENABLED=1, используется пул ключей GEMINI_API_KEYS (%d шт.).", len(GEMINI_API_KEYS))


def _normalize_filters(data: dict, default_filters: dict) -> dict:
    """Приводит типы полей filters.json к ожидаемым, иначе берёт дефолт."""
    merged = {**default_filters, **data}
    for key in ("include_keywords", "exclude_keywords"):
        value = merged.get(key)
        if not isinstance(value, (list, tuple)):
            logging.warning(f"filters.json: {key} должен быть списком, использую значение по умолчанию")
            merged[key] = list(default_filters[key])
            continue
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str):
                logging.warning(f"filters.json: {key} содержит нестроковый элемент {item!r}, пропускаю")
                continue
            if item.strip():
                cleaned.append(item.strip())
        merged[key] = cleaned
    raw_max = merged.get("max_offers", default_filters["max_offers"])
    try:
        if isinstance(raw_max, bool):
            raise ValueError("bool")
        if isinstance(raw_max, float) and not raw_max.is_integer():
            raise ValueError("non-integer")
        max_offers = int(raw_max)
        if max_offers < 0:
            raise ValueError("negative")
        merged["max_offers"] = max_offers
    except (TypeError, ValueError):
        logging.warning("filters.json: max_offers должен быть целым неотрицательным числом, использую значение по умолчанию")
        merged["max_offers"] = default_filters["max_offers"]
    return merged


def mask_proxy_url(url: str | None) -> str:
    """Маскирует логин/пароль в URL прокси для безопасного логирования."""
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        if parts.username is None and parts.password is None:
            return url
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        netloc = f"***:***@{host}" if parts.password is not None else f"***@{host}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        return re.sub(r"(://)[^/@]+@", r"\1***:***@", url)

def mask_key(key: str | None) -> str:
    """Маскирует API-ключ, показывая только последние 4 символа (например ***a1b2)."""
    if not key:
        return "***"
    key = str(key).strip()
    if len(key) <= 4:
        return "***"
    return "***" + key[-4:]


# --- Источники: Хабр Карьера (RSS) ---
HABR_RSS_URL_PYTHON: str = (os.getenv("HABR_RSS_URL_PYTHON") or "https://career.habr.com/vacancies/rss?remote=true&q=python").strip()
HABR_RSS_URL_AI: str = (os.getenv("HABR_RSS_URL_AI") or "https://career.habr.com/vacancies/rss?remote=true&q=ai").strip()
HABR_RSS_URLS: list[str] = [HABR_RSS_URL_PYTHON, HABR_RSS_URL_AI]

# --- Источник: hh.ru (открытый RSS-фид, работает без токенов) ---
HH_RSS_URL_REMOTE: str = (os.getenv("HH_RSS_URL_REMOTE") or "https://hh.ru/search/vacancy/rss?text=Python+OR+aiogram+OR+LLM+OR+Playwright&schedule=remote&order_by=publication_time&items_on_page=20").strip()
HH_RSS_URL_KRASNOYARSK: str = (os.getenv("HH_RSS_URL_KRASNOYARSK") or "https://hh.ru/search/vacancy/rss?text=Python+OR+aiogram+OR+LLM+OR+Playwright&area=54&order_by=publication_time&items_on_page=20").strip()
HH_RSS_URLS: list[str] = [HH_RSS_URL_REMOTE, HH_RSS_URL_KRASNOYARSK]

# Браузерные заголовки для hh.ru RSS (стандартный httpx UA блокируется)
HH_RSS_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
}


def load_filters() -> dict:
    """Перечитывает filters.json на каждой проверке без перезапуска бота."""
    filters_path = BASE_DIR / "filters.json"
    default_filters = {
        "include_keywords": ["telegram", "телеграм", "тг", "max", "макс", "бот", "ии", "ai", "gpt", "gemini", "скрипт", "n8n", "автоматиз", "таблиц", "excel", "google", "парс", "уведомлен", "mini app", "webapp", "веб-апп", "веб апп", "скрап", "интеграц", "api", "калькулятор", "квиз", "quiz", "лендинг", "landing", "одностраничн", "форма заявки", "форме заявки", "расчёт стоимости", "расчет стоимости", "подбор услуги", "подбор услуг"],
        "exclude_keywords": ["фарм", "сесси", "telethon", "userbot", "накрут", "спам", "инвайт", "взлом", "обход", "капч", "дзен", "просмотр", "1с", "битрикс", "wordpress", "tilda", "figma", "мобильн приложени", "ios", "android", "swift", "kotlin", "c++", "c#", "unity", "unreal", "драйвер", "прошивк", "нейросет нуля", "обучени модел"],
        "max_offers": 12,
        "cheap_budget": 1500,
        "cheap_budget_min_chars": 700,
    }
    if not filters_path.exists():
        return default_filters
    try:
        with open(filters_path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return _normalize_filters(data, default_filters)
    except Exception as e:
        logging.warning(f"Не удалось прочитать filters.json: {e}. Используются дефолтные фильтры.")
    return default_filters

def get_ssl_verify() -> str | bool | ssl.SSLContext:
    """Безопасный выбор verify для httpx с fallback на системный cert store или ssl context."""
    try:
        import certifi
        p = certifi.where()
        if p and os.path.exists(p):
            return p
    except Exception:
        pass
    try:
        import ssl
        ctx = ssl.create_default_context()
        ctx.load_default_certs()
        return ctx
    except Exception:
        return True

