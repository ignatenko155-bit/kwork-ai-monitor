"""Клиент ИИ для оценки заказов с ретраями, кэшем и лимитами."""
from __future__ import annotations
import json, logging, asyncio, hashlib
from dataclasses import dataclass
from typing import Optional
import httpx
import config
import storage

logger = logging.getLogger(__name__)

RETRY_DELAYS: tuple[float, ...] = (1.0, 3.0)
RETRYABLE_STATUSES: tuple[int, ...] = (408, 409, 429)

SYSTEM_PROMPT_PREFIX = """Ты — Илья, начинающий русскоязычный фрилансер-разработчик на Kwork.
Твоя задача — проанализировать заказ клиента и составить качественный отклик.

Правила:
- Тебя зовут Илья. Никогда не представляйся другим именем, не выдумывай имя и не используй псевдонимы.
- Ты только начинаешь: у тебя пока нет ни одного выполненного проекта, нет портфолио, отзывов и рейтинга. Никогда не называй себя опытным, не пиши про многолетний стаж, «сотни проектов», «успешные кейсы» и не выдумывай прошлых клиентов.
- Опирайсься только на твой стек и навыки, описанные ниже. Не приписывай себе вымышленный опыт, проекты, компании, сертификаты и библиотеки, которых нет в этом списке. Если задача вне стека — честно скажи об этом или задай уточняющий вопрос, не обещай владение технологией.
- Не акцентируй внимание на отсутствии опыта и не пиши извиняющихся фраз вроде «я новичок без опыта». Вместо этого продавай вовлечённость: покажи, что внимательно прочитал ТЗ, предложи понятную схему реализации на своём стеке и при необходимости предложи сделать небольшой прототип/проверку логики перед стартом, чтобы заказчик убедился в результат
"""

DEFAULT_USER_STACK = """Мой стек: Python, aiogram, парсеры, Telegram-боты, интеграция LLM API, простые веб-страницы и интерактивные калькуляторы/квизы (HTML/CSS/JS, лёгкий бэкенд для приёма заявки).

Профиль задач (гибридный):
1) Базовый профиль: Telegram-боты (aiogram), Telegram Mini Apps, парсинг и скрапинг данных, автоматизация, интеграции LLM/AI и API.
2) Быстрый профиль: интерактивные калькуляторы (расчёт стоимости, подбор услуги), квизы/опросы с логикой и заявкой, простые одностраничные сайты и лендинги под заявку, сделанные с нуля.

Оцени соответствие (fit) под исполнителя-новичка (Python, aiogram, парсинг, API, ИИ-боты, мелкие правки скриптов):
- high: небольшая, понятная задача со быстрым сроком (до 1–3 дней), которая вписывается в стек новичка — Telegram-бот на aiogram, Mini App, парсер/скрапер, простая ИИ/API-интеграция, мелкая правка скрипта. Бюджет может быть любым, включая низкий (500–2000 ₽) — такие заказы ценны для первых отзывов.
- medium: задача средней сложности, выполнимая одним человеком, срок до 5–7 дней, требует небольшого разбора ТЗ, но нет энтерпрайзной сложности.
- low: слишком крупный или сложный проект для одного новичка — ERP, комбайны, тяжёлый бэкенд, множество технологий вне стека, корпоративные интеграции, неадекватный объём работ за минимальный бюджет, задачи вне стека Python/Telegram/API. Предупреждай, если проект выглядит как высокий риск для одного исполнителя.
"""

SYSTEM_PROMPT_SUFFIX = """Требования к черновику отклика (draft):
- Коротко: 2-3 предложения. Без воды, приветственных абзацев, извинений и общих фраз про «команду мечты».
- Категорически нельзя использовать слова «вайбкодер» и «вайбкодинг» и любые их производные.
- Для калькуляторов, квизов и лендингов/одностраничников: скажи, как именно соберёшь (что за логика расчёта или ветвления, куда уходит заявка), назови срок с ориентиром 1-3 дня, обещай адаптив под телефон и готовность вносить правки по ходу. В конце обязательно оставь метку-плейсхолдер вида [ССЫЛКА НА ЖИВУЮ ДЕМКУ], куда потом вставится ссылку на рабочую демку.
- Для Telegram-ботов, Mini Apps, парсинга и AI-интеграций: кратко суть реализации (какой стек и какая схема), срок, и один уточняющий вопрос по стеку или источнику данных.
- Не выдумывай опыт, портфолио и прошлые кейсы.

Верни строго JSON со следующими полями:
{
  "fit": "high" | "medium" | "low",
  "reason": "Краткое обоснование оценки на русском (1-2 предложения)",
  "price": "Рекомендуемая цена отклика для заказчика в рублях: число и валюта, с учётом бюджета и сложности (например, 15000 ₽)",
  "recommended_bid": "Дубликат recommended bid в рублях, если ИИ считает нужным указать отдельную ставку; иначе пустая строка",
  "term": "Реалистичный срок выполнения (например, 5-7 дней)",
  "draft": "Готовый черновик отклика от первого лица от имени Ильи по правилам выше (2-3 предложения)."
}
"""


def build_system_prompt(user_stack: str) -> str:
    """Собирает системный промпт: общие правила + стек пользователя + требования к ответу."""
    stack = (user_stack or "").strip() or DEFAULT_USER_STACK
    return SYSTEM_PROMPT_PREFIX + stack + "\n" + SYSTEM_PROMPT_SUFFIX

@dataclass
class AIResult:
    fit: str = "medium"
    reason: str = ""
    draft: str = ""
    price: str = ""
    term: str = ""
    fit_score: int = 5
    ok: bool = True
    cached: bool = False
    error: Optional[str] = None
    warning: Optional[str] = None
    limit_reached: bool = False

    @property
    def verdict(self) -> str:
        return {"high": "YES", "medium": "MAYBE", "low": "NO"}.get(self.fit, "MAYBE")

    @property
    def risk(self) -> str:
        return self.reason

    @property
    def draft_reply(self) -> str:
        return self.draft

def _first_text(data: dict, *keys: str) -> str:
    """Первое непустое текстовое значение по ключам (null не превращается в 'None')."""
    for key in keys:
        value = data.get(key)
        if value is None or isinstance(value, (dict, list, tuple, set)):
            continue
        text = str(value).strip()
        if text:
            return text
    return ""

def result_from_json(data: dict) -> AIResult:
    fit = str(data.get("fit") or "medium").lower().strip()
    if fit not in ("high", "medium", "low"):
        v = str(data.get("verdict") or "").upper()
        fit = "high" if v == "YES" else ("low" if v == "NO" else "medium")
    
    reason = _first_text(data, "reason", "risk")
    draft = _first_text(data, "draft", "draft_reply")
    price = _first_text(data, "price", "price_offer", "recommended_bid")
    term = _first_text(data, "term", "deadline", "time")
    
    warning = None
    if not draft:
        draft = "Здравствуйте! Готов взяться за ваш проект. Обсудим детали?"
        warning = "ИИ не дал черновик"
        
    score_map = {"high": 9, "medium": 6, "low": 3}
    return AIResult(
        fit=fit,
        reason=reason,
        draft=draft,
        price=price,
        term=term,
        fit_score=score_map.get(fit, 5),
        ok=True,
        warning=warning
    )

_transport = None

def reset_client() -> None:
    global _transport
    _transport = None

def _parse_ai_content(content: str) -> dict | None:
    text = (content or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
    except Exception:
        return None
    return data if isinstance(data, dict) else None

async def evaluate_project(title: str, description: str, budget: str = "", project_id: str = "", user_stack: str = "") -> AIResult:
    if not config.AI_ENABLED:
        return AIResult(ok=False, error="ИИ отключен в конфигурации")
        
    api_key = config.AI_API_KEY
    if not api_key:
        return AIResult(ok=False, error="Нет API ключа")

    if config.AI_DAILY_LIMIT > 0:
        used = storage.get_today_ai_calls_count()
        if used >= config.AI_DAILY_LIMIT:
            return AIResult(
                ok=False,
                error=f"Превышен дневной лимит вызовов ИИ ({used}/{config.AI_DAILY_LIMIT})",
                limit_reached=True,
            )

    user_content = f"Заголовок: {title}\nБюджет: {budget}\nОписание:\n{description}"
    system_prompt = build_system_prompt(user_stack)
    content_hash = hashlib.sha256((user_content + "\n---\n" + system_prompt).encode("utf-8")).hexdigest()

    if project_id:
        cached = storage.cache_get(project_id, content_hash)
        if cached:
            res = result_from_json(cached)
            res.cached = True
            return res

    base_url = config.AI_BASE_URL.rstrip("/")
    url = f"{base_url}/chat/completions"
    model = config.AI_MODEL

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content}
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.3
    }

    client_kwargs: dict = {
        "timeout": 30.0,
        "verify": config.get_ssl_verify(),
        "trust_env": False,
    }
    if _transport is not None:
        client_kwargs["transport"] = _transport
    elif config.AI_USE_PROXY and config.PROXY_URL:
        client_kwargs["proxy"] = config.PROXY_URL

    total_attempts = 1 + len(RETRY_DELAYS)
    last_err = ""
    for attempt in range(total_attempts):
        if attempt > 0:
            await asyncio.sleep(RETRY_DELAYS[attempt - 1])
        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except (httpx.RequestError, httpx.TimeoutException) as e:
            last_err = f"{type(e).__name__}: {e}"
            continue

        if resp.status_code in RETRYABLE_STATUSES or resp.status_code >= 500:
            last_err = f"HTTP {resp.status_code}"
            continue
        if resp.status_code != 200:
            return AIResult(ok=False, error=f"HTTP {resp.status_code}: {resp.text[:150]}")

        try:
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
        except Exception as e:
            last_err = f"Некорректный ответ API: {type(e).__name__}"
            continue

        parsed = _parse_ai_content(content)
        if parsed is None:
            last_err = "Пустой или невалидный JSON от ИИ"
            continue

        if project_id:
            storage.cache_set(project_id, content_hash, parsed)

        return result_from_json(parsed)

    return AIResult(ok=False, error=last_err or "Unknown AI error")
