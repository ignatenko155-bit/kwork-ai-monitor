"""Высокоуровневый доступ к динамическим настройкам пользователя и статистике."""
from __future__ import annotations

import config
import ai_client
import storage


def get_default_settings() -> dict:
    """Возвращает дефолтные настройки, подтянутые из filters.json."""
    filters_cfg = config.load_filters()
    return {
        "is_active": True,
        "include_keywords": list(filters_cfg.get("include_keywords", [])),
        "exclude_keywords": list(filters_cfg.get("exclude_keywords", [])),
        "min_budget": int(filters_cfg.get("cheap_budget", 0) or 0),
        "min_ai_score": 5,
        "user_stack": ai_client.DEFAULT_USER_STACK,
    }


def ensure_user_settings(chat_id: int) -> None:
    """Создаёт запись настроек (если нет) и подтягивает пустые поля из filters.json."""
    defaults = get_default_settings()
    storage.ensure_user_settings(chat_id, defaults=defaults)
    storage.sync_settings_from_defaults(chat_id, defaults)


def get_user_settings(chat_id: int) -> dict:
    return storage.get_user_settings(chat_id)


def set_user_setting(chat_id: int, key: str, value) -> None:
    storage.set_user_setting(chat_id, key, value)


def toggle_user_active(chat_id: int) -> bool:
    return storage.toggle_user_active(chat_id)


def increment_stat(chat_id: int, field: str, amount: int = 1) -> None:
    storage.increment_stat(chat_id, field, amount)


def get_user_stats(chat_id: int) -> dict:
    return storage.get_user_stats(chat_id)
