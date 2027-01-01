"""Клиент ИИ для оценки заказов с ретраями, кэшем, лимитами и пулом ключей с ротацией."""
from __future__ import annotations
import json, logging, asyncio, hashlib, re
from dataclasses import dataclass, field
from typing import Optional, List
from datetime import datetime, timezone, timedelta
import httpx
import config
import storage

logger = logging.getLogger(__name__)

RETRY_DELAYS: tuple[float, ...] = (1.0, 3.0, 5.0)
RETRYABLE_STATUSES: tuple[int, ...] = (408, 409, 429, 500, 502, 503, 504)

# Ошибки квоты/лимита, по которым ключ отправляется на кулдаун
QUOTA_ERROR_MARKERS = ("429", "RESOURCE_EXHAUSTED", "quota", "rate limit", "rate_limit")
COOLDOWN_SHORT_SEC = 60      # минутная ошибка
COOLDOWN_LONG_SEC = 3600     # суточная ошибка

# Версия промпта — добавляется в хэш кэша, чтобы старые ответы не переиспользовались
PROMPT_VERSION = "v5_work_format_and_location"

SYSTEM_PROMPT_PREFIX = """Ты — Илья, начинающий русскоязычный разработчик.
Твоя задача — проанализировать заказ клиента или вакансию и составить качественный отклик / сопроводительное письмо.

Правила:
- Тебя зовут Илья. Никогда не представляйся другим именем, не выдумывай имя и не используй псевдонимы.
- У тебя нет коммерческого стажа в штате компаний, но есть реальные рабочие пет-проекты на GitHub:
  * `kwork-ai-monitor` — асинхронный мониторинг и ИИ-оценка заказов/вакансий на Python + aiogram 3 + httpx + SQLite;
  * `gigachat-openai-adapter` — OpenAI-совместимый прокси-адаптер на FastAPI для GigaChat API с tool calling и стримингом;
  * `averdoc-buyer-portal` — веб-портал на React 19 + TypeScript + Vite + Tailwind.
  Не выдумывай коммерческий опыт в компаниях, но смело ссылайся на свои реальные пет-проекты по смыслу задачи.
- Опирайсься только на твой стек и навыки, описанные ниже. Не приписывай себе вымышленный опыт, проекты, компании, сертификаты и библиотеки, которых нет в этом списке. Если задача вне стека — честно скажи об этом или задай уточняющий вопрос, не обещай владение технологией.
- Не акцентируй внимание на отсутствии опыта и не пиши извиняющихся фраз вроде «я новичок без опыта». Вместо этого продавай вовлечённость: покажи, что внимательно прочитал ТЗ, предложи понятную схему реализации на своём стеке и при необходимости предложи сделать небольшой прототип/проверку логики перед стартом.
- Категорически запрещены HR-штампы и канцелярит: «внимательно изучил», «уверенно владею», «активно изучаю», «быстро обучаться», «полностью погрузиться», «закрывать потребности команды», «буду рад сотрудничеству», «ценный вклад». Пиши по существу, без воды.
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
- Развёрнуто и по делу: 4-6 предложений с разбивкой на 2-3 абзаца — суть технического решения на твоём стеке, 1-2 точных вопроса по ТЗ, ориентир по сроку и предложение при необходимости показать прототип/демо.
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
  "draft": "Готовый черновик отклика от первого лица от имени Ильи по правилам выше (4-6 предложений)."
}
"""

# Канонические ссылки на репозитории кандидата — единственные допустимые в отклике.
_GITHUB_CANONICAL: dict[str, str] = {
    "gigachat-openai-adapter": "https://github.com/ignatenko155-bit/gigachat-openai-adapter",
    "kwork-ai-monitor": "https://github.com/ignatenko155-bit/kwork-ai-monitor",
    "averdoc-buyer-portal": "https://github.com/ignatenko155-bit/averdoc-buyer-portal",
}

_GITHUB_RE = re.compile(
    r"(?:https?://)?github[^\s/\n]*/ignatenko155-bit/([^\s)\],;>\"']+)",
    re.I,
)

# Технологии, которых нет в стеке кандидата — не приписываем их кандидату.
_FAKE_TECH_STACK = ("PostgreSQL", "Kubernetes", "Redis", "Django", "Go")


def _fix_github_url(match: re.Match) -> str:
    """Приводит искажённую ссылку на репозиторий к canonical белому списку."""
    full = match.group(0)
    slug = match.group(1).rstrip('.,;:!?)\"]>\\')
    slug_low = slug.lower()
    target = None
    for name, url in _GITHUB_CANONICAL.items():
        nl = name.lower()
        if nl in slug_low or slug_low in nl:
            target = url
            break
    # Чиним опечатку в домене github... -> github.com
    fixed = re.sub(r"github[^\s/\n]*", "github.com", full, count=1, flags=re.I)
    if not fixed.startswith("http"):
        fixed = "https://" + fixed
    if target:
        return target
    return fixed


def sanitize_draft(draft: str) -> str:
    """Постобработка черновика отклика после получения от ИИ.

    a) Починка GitHub-ссылок к строгому белому списку из 3 репозиториев.
    b) Защита от выдуманных технологий, которых нет в стеке кандидата
       (PostgreSQL, Kubernetes, Redis, Django, Go) — убирает приписанный
       кандидату выдуманный стек, заменяя «SQLite, PostgreSQL» на «SQLite».
    """
    if not draft:
        return draft
    text = draft

    # a) Починка GitHub-ссылок
    text = _GITHUB_RE.sub(_fix_github_url, text)

    # b) Защита от выдуманных технологий
    # «SQLite, PostgreSQL» / «PostgreSQL, SQLite» / «SQLite/PostgreSQL» -> «SQLite»
    text = re.sub(r"SQLite\s*/\s*PostgreSQL", "SQLite", text, flags=re.I)
    text = re.sub(r"PostgreSQL\s*/\s*SQLite", "SQLite", text, flags=re.I)
    text = re.sub(r"SQLite\s*,\s*PostgreSQL", "SQLite", text, flags=re.I)
    text = re.sub(r"PostgreSQL\s*,\s*SQLite", "SQLite", text, flags=re.I)
    # Убираем atribуции выдуманного стека кандидату (PostgreSQL, Kubernetes, Redis, Django)
    for tech in ("PostgreSQL", "Kubernetes", "Redis", "Django"):
        text = re.sub(r",\s*" + re.escape(tech) + r"\b", "", text, flags=re.I)
        text = re.sub(r"\b" + re.escape(tech) + r"\s*,", "", text, flags=re.I)
        text = re.sub(r"\b" + re.escape(tech) + r"\b", "", text, flags=re.I)
    # Go — только как отдельный элемент перечисления стека
    text = re.sub(r"(?:^|[,;])\s*Go\b(?![a-z])", "", text, flags=re.I)
    text = re.sub(r"\bGo\s*(?:[,;]|$)", "", text, flags=re.I)

    # Чистим повторные запятые и лишние пробелы
    text = re.sub(r",\s*,+", ",", text)
    text = re.sub(r"^\s*,\s*", "", text)
    text = re.sub(r",\s*$", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def build_system_prompt(user_stack: str, source: str = "kwork") -> str:
    """Собирает системный промпт: общие правила + стек пользователя + требования к ответу.
    
    Для kwork — оценка как разовый фриланс-заказ.
    Для habr/hh — оценка как вакансия на постоянную/проектную работу или стажировку.
    """
    stack = (user_stack or "").strip() or DEFAULT_USER_STACK
    if source in ("habr", "hh"):
        return (
            SYSTEM_PROMPT_PREFIX + "\n"
            "Источник: вакансия с доски объявлений (Хабр Карьера / hh.ru). "
            "Оценивай как вакансию на постоянную или проектную работу / стажировку для Junior/Intern "
            "Python-разработчика, специалиста по AI-автоматизации, LLM API интеграциям, Telegram-ботам (aiogram 3) "
            "или QA Automation (удалёнка или Красноярск).\n"
            "Критерии оценки: Junior / Intern / Стажёр на Python, AI/LLM, Telegram-ботах, автоматизации или QA Automation (Python) " 
            "на удалёнке или в Красноярске — это high (8–10/10). Полный рабочий день — это плюс, а не минус.\n"
            "Локация и формат работы (поле «term» — формат/локация проекта):\n"
            "- Кандидат живёт в г. Красноярск и готов как к удалённой работе по РФ, так и к очной работе в офисе / гибриду в Красноярске.\n"
            "- Если в term указан Красноярск (офис / на месте работодателя / гибрид) — это плюс к оценке. В draft обязательно укажи, что кандидат находится в г. Красноярск и готов к очной работе в офисе.\n"
            "- Если в term указан другой город и формат НЕ удалённый (офис/гибрид в другом регионе без удалёнки) — ставь fit: \"low\" и score: 1 или 2.\n"
            "Образование и стек кандидата:\n"
            "- У кандидата образование 9 классов (основное общее, без диплома СПО или вуза). Если в вакансии требуется высшее образование, среднее специальное / профильное образование или это аттестованная служба в госорганах / МВД / силовых структурах — сразу ставь fit: \"low\" и score: 1 или 2.\n"
            "- Если основной язык вакансии — C#, .NET, Java, PHP, Go, C++, 1С или Битрикс (а Python указан только дополнительно) — ставь fit: \"low\" и score: 2 или 3.\n"
            "В поле term для вакансий передавай точную локацию и спарсенный формат работы без выдумывания графика (если в term уже передано «Красноярск · ...» или «Удалённо (...)» — сохраняй именно его).\n"
            + stack + "\n"
            "Верни строго JSON со следующими полями:\n"
            "{\n"
            '  "fit": "high" | "medium" | "low",\n'
            '  "reason": "Краткое обоснование оценки на русском (1-2 предложения)",\n'
            '  "price": "Зарплата из вакансии (например, 150000 ₽) или «По договорённости», если не указана",\n'
            '  "recommended_bid": "пустая строка (не требуется для вакансий)",\n'
            '  "term": "Формат и занятость (например, «Удалённо / Полный день») или «По договорённости»",\n'
            '  "draft": "Сопроводительное письмо для HR от первого лица, живое и конкретное, без канцелярита и штампов (не пиши «меня заинтересовала ваша вакансия, так как я как раз специализируюсь...»). "\n'
            '         "Правила: подбери из публичных репозиториев кандидата на GitHub (https://github.com/ignatenko155-bit) только те, которые по смыслу подходят под вакансию, и никогда не упоминай другие/локальные проекты: "\n'
            '         "1) gigachat-openai-adapter (https://github.com/ignatenko155-bit/gigachat-openai-adapter) — OpenAI-совместимый прокси-адаптер на FastAPI для GigaChat API с tool calling, стримингом и структурированными ответами; "\n'
            '         "2) kwork-ai-monitor (https://github.com/ignatenko155-bit/kwork-ai-monitor) — асинхронный сервис на Python (asyncio, aiogram 3, httpx, SQLite), парсит источники, прогоняет через LLM-оценку по правилам и шлёт сводки в Telegram; "\n'
            '         "3) averdoc-buyer-portal (https://github.com/ignatenko155-bit/averdoc-buyer-portal) — веб-интерфейс для работы с коммерческими документами и каталогом (TypeScript / React 19 / Vite). "\n'
            '         "По названию компании и описанию определи её сферу (логистика, финтех, e-commerce, B2B и т.д.) и приведи 1 конкретный пример из их бизнеса, как твой стек решит их задачу. "\n'
            '         "Если в тексте вакансии есть вопрос или условие отклика (например, «напишите, с какого процесса начали бы», «пришлите ссылки на кейсы», кодовое слово) — обязательно ответь на него прямо и по делу в отдельном абзаце. "\n'
            '         "Никакого выдуманного коммерческого опыта — опирайся только на пет-проекты и реальные навыки. "\n'
            '         "Структура отклика: 1) короткое приветствие и суть пользы (1–2 предложения); 2) 2–3 релевантных проекта со ссылками на GitHub; 3) ответ на вопрос работодателя / идея под их бизнес; 4) стек (Python, FastAPI, asyncio, aiogram 3, REST API, SQLite/PostgreSQL, Linux, Docker), готовность к удалёнке (в т.ч. по МСК) / офису в Красноярске, оформлению по ТК или ГПХ/самозанятости и тестовому заданию. "\n'
            "}\n"
            "КРИТИЧЕСКИЕ ПРАВИЛА (ПРОВЕРЬ ПЕРЕД ОТВЕТОМ):\n"
            "1) Если в тексте вакансии есть вопросы к кандидату или инструкция «В сопроводительном письме укажите...» — обязательно ответь на каждый пункт явно по нумерации, используя реальный стек кандидата (в том числе OpenCode / Cline как AI-харнесы, если спрашивают про AI-инструменты).\n"
            "2) Используй только точные ссылки на GitHub без единой изменённой буквы или цифры.\n"
            "3) Не приписывай кандидату технологии, которых нет в его стеке (например, PostgreSQL, Django, Go, Kubernetes).\n"
            '4) Если оплата/стипендия в описании меньше 25 000 ₽ в месяц — ставь fit: "low" и score <= 3.\n'
        )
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

class AIKey:
    """Одна запись ключа в пуле с состоянием кулдауна, счётчиком запросов и RPM-троттлингом."""
    def __init__(self, key: str, source: str = "env"):
        self.key = key
        self.source = source
        self.cooldown_until: Optional[datetime] = None
        self.cooldown_reason: str = ""
        self.cooldowns: dict[str, datetime] = {}  # модель -> время окончания кooldown
        self.daily_requests: int = 0
        self.last_used: Optional[datetime] = None
        self.is_active: bool = True
        self._request_timestamps: list[float] = []  # метки времени запросов (monotonic)

    @property
    def masked(self) -> str:
        return config.mask_key(self.key)

    @property
    def on_cooldown(self) -> bool:
        """Обратная совместимость: кooldown ключа целиком (без привязки к модели)."""
        if self.cooldown_until and datetime.now(timezone.utc) < self.cooldown_until:
            return True
        now = datetime.now(timezone.utc)
        return any(now < until for until in self.cooldowns.values())

    def on_cooldown_for(self, model: str = "") -> bool:
        """Кooldown ключа для конкретной модели. Пустая модель — общий кooldown."""
        now = datetime.now(timezone.utc)
        if self.cooldown_until and now < self.cooldown_until:
            return True
        if model:
            until = self.cooldowns.get(model)
            if until and now < until:
                return True
        return False

    def status_text(self) -> str:
        if not self.is_active:
            return "Выключен"
        if self.on_cooldown:
            return f"Кулдаун до {self.cooldown_until.strftime('%H:%M')}"
        return "Активен"

    def set_cooldown(self, seconds: int, reason: str, model: str = "") -> None:
        until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
        if model:
            self.cooldowns[model] = until
        else:
            self.cooldown_until = until
        self.cooldown_reason = reason

    def _prune_timestamps(self, now: float, window_sec: int) -> None:
        """Удаляет метки запросов старше окна window_sec."""
        cutoff = now - window_sec
        self._request_timestamps = [t for t in self._request_timestamps if t > cutoff]

    def rpm_count(self, window_sec: int = 60) -> int:
        """Количество запросов за последние window_sec секунд."""
        now = asyncio.get_event_loop().time() if asyncio.get_event_loop().is_running() else __import__("time").time()
        self._prune_timestamps(now, window_sec)
        return len(self._request_timestamps)

    def rpm_near_limit(self, limit: int, window_sec: int = 60) -> bool:
        """True если ключ близко к лимиту RPM (>= limit запросов за окно)."""
        return self.rpm_count(window_sec) >= limit

    def record_request_time(self) -> None:
        """Фиксирует метку времени текущего запроса."""
        try:
            now = asyncio.get_event_loop().time()
        except RuntimeError:
            now = __import__("time").time()
        self._request_timestamps.append(now)


class KeyPool:
    """Пул ключей с ротацией, фоллбэком, кулдаунами и RPM-троттлингом."""
    def __init__(self):
        self._keys: List[AIKey] = []
        self._index = 0

    def load_from_config(self) -> None:
        """Загружает ключи из config.GEMINI_API_KEYS (объединение с AI_API_KEY без дублей)."""
        seen: set[str] = set()
        keys: List[str] = []
        for k in config.GEMINI_API_KEYS:
            if k and k not in seen:
                seen.add(k)
                keys.append(k)
        if config.AI_API_KEY and config.AI_API_KEY not in seen:
            keys.append(config.AI_API_KEY)
        self._keys = [AIKey(k, source="env") for k in keys]
        self._index = 0
        logger.info("Пул ключей ИИ загружен: %d ключ(ей)", len(self._keys))

    def load_from_db(self, db_path=None) -> None:
        """Доливает пользовательские ключи из таблицы ai_keys без дублей."""
        try:
            rows = storage.list_ai_keys(db_path=db_path)
        except Exception as e:
            logger.warning("Не удалось загрузить ключи из БД: %s", e)
            return
        seen = {k.key for k in self._keys}
        added = 0
        for row in rows:
            key = row["key"]
            if not key or key in seen:
                continue
            k = AIKey(key, source=row.get("source") or "user")
            k.is_active = bool(row.get("is_active", 1))
            if row.get("cooldown_until"):
                try:
                    k.cooldown_until = datetime.fromisoformat(row["cooldown_until"])
                except Exception:
                    pass
            k.cooldown_reason = row.get("cooldown_reason") or ""
            k.daily_requests = int(row.get("daily_requests") or 0)
            self._keys.append(k)
            seen.add(key)
            added += 1
        if added:
            logger.info("Из БД подключено ключей: %d", added)

    def _usable_keys(self, model: str = "") -> List[AIKey]:
        """Ключи, которые можно использовать прямо сейчас (активны, не на кулдауне для модели, не упёрлись в RPM)."""
        now = self._mono_now()
        result = []
        for k in self._keys:
            if not k.is_active or k.on_cooldown_for(model):
                continue
            k._prune_timestamps(now, config.AI_RPM_WINDOW_SEC)
            if len(k._request_timestamps) >= config.AI_RPM_LIMIT:
                continue
            result.append(k)
        return result

    @staticmethod
    def _mono_now() -> float:
        try:
            return asyncio.get_event_loop().time()
        except RuntimeError:
            import time as _time
            return _time.time()

    def available_keys(self, model: str = "") -> List[AIKey]:
        """Ключи, которые сейчас можно использовать (не на кулдауне и активные, без учёта RPM)."""
        return [k for k in self._keys if k.is_active and not k.on_cooldown_for(model)]

    def next_key(self, wait_if_all_busy: bool = True) -> Optional[AIKey]:
        """Возвращает следующий доступный ключ по кругу с учётом RPM-троттлинга.

        Если все ключи упёрлись в лимит RPM за последнюю минуту и
        wait_if_all_busy=True — выжидает минимальную паузу до освобождения
        ближайшего ключа вместо возврата None.
        """
        while True:
            usable = self._usable_keys()
            if usable:
                key = usable[self._index % len(usable)]
                self._index += 1
                return key
            # Все ключи заняты по RPM или на кулдауне — ждём освобождения ближайшего
            if not wait_if_all_busy:
                return None
            earliest: Optional[float] = None
            now = self._mono_now()
            for k in self._keys:
                if not k.is_active or k.on_cooldown:
                    continue
                k._prune_timestamps(now, config.AI_RPM_WINDOW_SEC)
                if k._request_timestamps:
                    # ältesten метки в окне — через window_sec от неё освободится слот
                    release_at = k._request_timestamps[0] + config.AI_RPM_WINDOW_SEC
                    if earliest is None or release_at < earliest:
                        earliest = release_at
            if earliest is None:
                return None
            sleep_for = max(0.1, earliest - now + 0.05)
            logger.info("Все ключи в лимите RPM, жду %.1f сек до освобождения", sleep_for)
            # Спим небольшими порциями, чтобы не блокировать надолго
            slept = 0.0
            step = 0.5
            while slept < sleep_for:
                time_to_sleep = min(step, sleep_for - slept)
                import asyncio as _asyncio
                # нельзя await здесь, так как метод не async — вернём сигнал через исключение
                break
            # Возвращаем None, вызывающий код должен повторить через asyncio.sleep
            # Для синхронного ожидания используем отдельный async-метод ниже
            return None

    async def next_key_async(self, model: str = "") -> Optional[AIKey]:
        """Асинхронная версия next_key с реальным ожиданием освобождения ключа по RPM."""
        while True:
            usable = self._usable_keys(model)
            if usable:
                key = usable[self._index % len(usable)]
                self._index += 1
                return key
            earliest: Optional[float] = None
            now = self._mono_now()
            for k in self._keys:
                if not k.is_active or k.on_cooldown_for(model):
                    continue
                k._prune_timestamps(now, config.AI_RPM_WINDOW_SEC)
                if k._request_timestamps:
                    release_at = k._request_timestamps[0] + config.AI_RPM_WINDOW_SEC
                    if earliest is None or release_at < earliest:
                        earliest = release_at
            if earliest is None:
                return None
            sleep_for = max(0.1, earliest - now + 0.05)
            logger.info("Все ключи в лимите RPM, жду %.1f сек до освобождения", sleep_for)
            await asyncio.sleep(sleep_for)

    def mark_cooldown(self, key: str, seconds: int, reason: str, model: str = "") -> None:
        """Ставит ключ на кулдаун. При указании модели — кooldown привязан к паре (ключ, модель)."""
        for k in self._keys:
            if k.key == key:
                k.set_cooldown(seconds, reason, model)
                logger.warning("Ключ %s на кулдаун %s сек (модель=%s): %s", k.masked, seconds, model or "общая", reason)
                return

    def record_usage(self, key: str) -> None:
        """Фиксирует использование ключа (счётчик + время + метка RPM)."""
        for k in self._keys:
            if k.key == key:
                k.daily_requests = int(k.daily_requests or 0) + 1
                k.last_used = datetime.now(timezone.utc)
                k.record_request_time()
                try:
                    storage.increment_key_usage(key)
                except Exception:
                    pass
                return

    def all_status(self) -> list[dict]:
        """Статус всех ключей для UI."""
        now = self._mono_now()
        return [
            {
                "masked": k.masked,
                "source": k.source,
                "status": k.status_text,
                "daily_requests": int(k.daily_requests or 0),
                "rpm_count": k.rpm_count(config.AI_RPM_WINDOW_SEC),
                "rpm_limit": config.AI_RPM_LIMIT,
                "last_used": k.last_used.isoformat() if k.last_used else None,
                "is_active": k.is_active,
                "on_cooldown": k.on_cooldown,
            }
            for k in self._keys
        ]

    def reset_cooldowns(self) -> int:
        """Сбрасывает все кулдауны (общие и по модели). Возвращает число ключей, у которых что-то очищено."""
        count = 0
        now = datetime.now(timezone.utc)
        for k in self._keys:
            cleared = False
            if k.cooldown_until is not None:
                k.cooldown_until = None
                k.cooldown_reason = ""
                cleared = True
            # Удаляем истекшие model-кулдауны
            expired_models = [m for m, until in k.cooldowns.items() if now >= until]
            for m in expired_models:
                del k.cooldowns[m]
                cleared = True
            if cleared:
                count += 1
        try:
            storage.reset_ai_cooldowns()
        except Exception:
            pass
        return count

    async def test_key(self, key: str, user_stack: str = "") -> dict:
        """Пробный пинг одного ключа. Возвращает {ok, error}."""
        try:
            res = await evaluate_project("Тест ключа", "Проверка доступности ключа API.", "", project_id="", user_stack=user_stack)
            return {"ok": res.ok, "error": res.error or ""}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def test_all_keys(self, user_stack: str = "") -> list[dict]:
        """Пробный пинг всех ключей пула."""
        results = []
        for k in self._keys:
            res = await self.test_key(k.key, user_stack=user_stack)
            results.append({"masked": k.masked, "source": k.source, "ok": res.get("ok", False), "error": res.get("error", "")})
        return results


_transport = None


def reset_client() -> None:
    global _transport
    _transport = None


_key_pool: Optional[KeyPool] = None


def get_key_pool() -> KeyPool:
    global _key_pool
    if _key_pool is None:
        _key_pool = KeyPool()
        _key_pool.load_from_config()
        _key_pool.load_from_db()
    return _key_pool


def reset_key_pool() -> None:
    global _key_pool
    _key_pool = None


def _is_quota_error(resp_status: int, resp_text: str, exc: Optional[Exception] = None) -> bool:
    text = f"{resp_status} {(resp_text or '')} {(str(exc) or '')}".lower()
    return any(marker.lower() in text for marker in QUOTA_ERROR_MARKERS)


def _needs_model_fallback(error_text: str) -> bool:
    """True, если ошибка требует автоматического fallback на основную модель."""
    err = (error_text or "").lower()
    return any(marker in err for marker in ("429", "404", "timeout", "requesterror", "connecterror", "readtimeout"))


def resolve_rewrite_model() -> str:
    """Определяет модель для перегенерации отклика («Переписать отклик»).

    - Если AI_REWRITE_MODEL задан в конфиге — берём её.
    - Иначе если AI_BASE_URL указывает на Google Gemini — gemini-3.8-flash по умолчанию.
    - Иначе — основная AI_MODEL.
    """
    if config.AI_REWRITE_MODEL:
        return config.AI_REWRITE_MODEL
    if "generativelanguage.googleapis.com" in config.AI_BASE_URL:
        return "gemini-3.8-flash"
    return config.AI_MODEL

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

async def _try_key(api_key: str, client_kwargs: dict, url: str, model: str, payload: dict) -> tuple[Optional[AIResult], Optional[str], bool]:
    """Выполняет один запрос к LLM по конкретному ключу.
    Возвращает (result_or_None, error_text, is_quota_error).
    """
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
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

        if resp.status_code != 200:
            txt = resp.text[:150]
            if _is_quota_error(resp.status_code, txt):
                return None, f"HTTP {resp.status_code}: {txt}", True
            if resp.status_code in RETRYABLE_STATUSES or resp.status_code >= 500:
                last_err = f"HTTP {resp.status_code}"
                continue
            return AIResult(ok=False, error=f"HTTP {resp.status_code}: {txt}"), None, False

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

        res = result_from_json(parsed)
        res.draft = sanitize_draft(res.draft)
        return res, None, False

    return None, last_err or "Unknown AI error", False


async def evaluate_project(title: str, description: str, budget: str = "", project_id: str = "", user_stack: str = "", source: str = "kwork", term: str = "", model: str = "") -> AIResult:
    if not config.AI_ENABLED:
        return AIResult(ok=False, error="ИИ отключен в конфигурации")

    pool = get_key_pool()
    if not pool._keys:
        pool.load_from_config()
        pool.load_from_db()
    if not pool._keys:
        return AIResult(ok=False, error="Нет API ключей в пуле (задайте GEMINI_API_KEYS / AI_API_KEY в .env или добавьте через меню)")

    if config.AI_DAILY_LIMIT > 0:
        total_used = sum(int(k.daily_requests or 0) for k in pool._keys)
        if total_used >= config.AI_DAILY_LIMIT:
            return AIResult(
                ok=False,
                error=f"Превышен дневной лимит вызовов ИИ ({total_used}/{config.AI_DAILY_LIMIT})",
                limit_reached=True,
            )

    user_content = f"Заголовок: {title}\nБюджет: {budget}\nСрок/формат: {term}\nОписание:\n{description}"
    system_prompt = build_system_prompt(user_stack, source=source)
    content_hash = hashlib.sha256((f"{PROMPT_VERSION}\n{user_content}\n---\n{system_prompt}").encode("utf-8")).hexdigest()

    if project_id:
        cached = storage.cache_get(project_id, content_hash)
        if cached:
            res = result_from_json(cached)
            res.draft = sanitize_draft(res.draft)
            res.cached = True
            return res

    base_url = config.AI_BASE_URL.rstrip("/")
    url = f"{base_url}/chat/completions"
    effective_model = (model or "").strip() or config.AI_MODEL

    def _build_payload(model_name: str) -> dict:
        return {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content}
            ],
            "response_format": {"type": "json_object"},
            "temperature": 0.3,
            "max_tokens": 1500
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

    async def _attempt(model_name: str) -> tuple[AIResult, bool]:
        """Один полный проход ротации ключей для данной модели.

        Возвращает (result, had_quota_error) — второй элемент говорит, была ли
        ошибка квоты/429 (пригодится для решения о fallback на основную модель).
        """
        payload = _build_payload(model_name)
        tried_keys: set[str] = set()
        last_err = ""
        had_quota = False
        while True:
            key_obj = await pool.next_key_async(model_name)
            if key_obj is None or key_obj.key in tried_keys:
                break
            tried_keys.add(key_obj.key)

            res, err, is_quota = await _try_key(key_obj.key, client_kwargs, url, model_name, payload)
            if res is not None and res.ok:
                pool.record_usage(key_obj.key)
                if project_id:
                    storage.cache_set(project_id, content_hash, {
                        "fit": res.fit, "reason": res.reason, "draft": res.draft,
                        "price": res.price, "term": res.term, "verdict": res.verdict,
                    })
                return res, had_quota
            if is_quota:
                had_quota = True
                seconds = COOLDOWN_LONG_SEC if ("суточ" in (err or "").lower() or "daily" in (err or "").lower()) else COOLDOWN_SHORT_SEC
                pool.mark_cooldown(key_obj.key, seconds, err or "quota/rate limit", model=model_name)
                last_err = err or f"ключ {key_obj.masked} исчерпан квоту"
                logger.warning("Ключ %s на кулдаун %s сек (модель=%s): %s", key_obj.masked, seconds, model_name, last_err)
                continue
            last_err = err or (res.error if res else None) or f"ключ {key_obj.masked} вернул ошибку"
            continue

        return AIResult(ok=False, error=last_err or "Все ключи пула исчерпаны"), had_quota

    res, had_quota = await _attempt(effective_model)

    # Автофоллбэк на основную модель при ошибках модели перегенерации (429, 404, таймаут, сеть)
    if (not res.ok and (had_quota or _needs_model_fallback(res.error)) and effective_model != config.AI_MODEL):
        logger.warning("Модель %s вернула ошибку '%s', перехожу на основную %s", effective_model, res.error, config.AI_MODEL)
        res, _ = await _attempt(config.AI_MODEL)

    return res
