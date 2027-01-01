"""Состояния FSM для настройки бота через меню."""
from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup


class SettingsFSM(StatesGroup):
    waiting_include_keywords = State()  # пользователь присылает ключевые слова через запятую
    waiting_exclude_keywords = State()  # пользователь присылает минус-слова
    waiting_budget = State()            # пользователь присылает минимальный бюджет (число)
    waiting_stack = State()             # пользователь присылает описание своего стека
    waiting_ai_key = State()            # пользователь присылает новый ключ API ИИ сообщением
