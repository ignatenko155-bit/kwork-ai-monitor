"""Парсер Kwork (stateData JSON wantsListData)."""

from __future__ import annotations

import html
import json
import logging
import math
import os
import re
import asyncio
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
import httpx
import config

log = logging.getLogger(__name__)

@dataclass
class Project:
    id: str
    title: str
    description: str
    price_text: str
    price_val: float | int | None
    offers_count: int
    buyer_wants_count: int
    buyer_hire_rate: int | None
    buyer_name: str
    url: str
    source: str = "kwork"
    deadline: str = ""

class FetchResult(NamedTuple):
    projects: list[Project]
    status: str
    detail: str

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8",
}

def clean_text(text: str | None) -> str:
    if not text:
        return ""
    clean = re.sub(r"<[^>]+>", " ", text)
    clean = html.unescape(clean)
    return re.sub(r"\s+", " ", clean).strip()


def _to_float(value) -> float | None:
    try:
        if value is None or isinstance(value, bool):
            return None
        number = float(str(value).replace(",", ".").strip())
        return number if math.isfinite(number) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _to_int(value, default: int | None = None) -> int | None:
    number = _to_float(value)
    if number is None:
        return default
    try:
        return int(number)
    except (ValueError, OverflowError):
        return default


def _parse_want(w: dict) -> Project | None:
    if not isinstance(w, dict):
        return None
    pid = str(w.get("id") or "").strip()
    if not pid:
        return None
    title = clean_text(w.get("name") or w.get("title") or "")
    descr = clean_text(w.get("description") or w.get("descr") or "")

    raw_lim = w.get("priceLimit")
    raw_poss = w.get("possiblePriceLimit")
    p_lim = _to_float(raw_lim)
    p_poss = _to_float(raw_poss)
    price_parts: list[str] = []
    if p_lim is not None:
        try:
            price_parts.append(f"{int(p_lim):,} ₽".replace(",", " "))
        except (ValueError, OverflowError):
            price_parts.append(str(raw_lim))
    elif raw_lim:
        price_parts.append(str(raw_lim))
    if p_poss is not None and p_poss > 0 and (p_lim is None or p_poss != p_lim):
        try:
            price_parts.append(f"до {int(p_poss):,} ₽".replace(",", " "))
        except (ValueError, OverflowError):
            pass

    price_text = " / ".join(price_parts) if price_parts else "По договоренности"

    offers_raw = w.get("kwork_count")
    if offers_raw is None:
        offers_raw = w.get("offersCount")
    offers = _to_int(offers_raw, 0) or 0

    user = w.get("user") if isinstance(w.get("user"), dict) else {}
    udata = user.get("data") if isinstance(user.get("data"), dict) else {}
    wants_cnt_raw = udata.get("wants_count")
    if wants_cnt_raw is None:
        wants_cnt_raw = udata.get("wantsCount")
    b_wants = _to_int(wants_cnt_raw, 0) or 0
    h_raw = udata.get("wants_hired_percent")
    if h_raw is None:
        h_raw = udata.get("hiredPercent")
    b_hire = _to_int(h_raw, None)
    b_name = str(user.get("username") or user.get("login") or "Заказчик")

    return Project(
        id=pid, title=title or f"Проект #{pid}", description=descr,
        price_text=price_text, price_val=p_lim, offers_count=offers,
        buyer_wants_count=b_wants, buyer_hire_rate=b_hire,
        buyer_name=b_name, url=f"https://kwork.ru/projects/{pid}"
    )

def parse_projects_from_html(html_content: str) -> list[Project]:
    projects = []
    idx = html_content.find("wantsListData")
    if idx != -1:
        brace_idx = html_content.find("{", idx)
        if brace_idx != -1:
            try:
                data, _ = json.JSONDecoder().raw_decode(html_content, brace_idx)
                wants_raw = []
                if isinstance(data, dict):
                    pag = data.get("pagination")
                    if isinstance(pag, dict) and isinstance(pag.get("data"), list):
                        wants_raw = pag["data"]
                    if not wants_raw:
                        for k, v in data.items():
                            if isinstance(v, list) and v and isinstance(v[0], dict) and ("id" in v[0] or "name" in v[0]):
                                wants_raw = v
                                break
                    if not wants_raw and isinstance(data.get("wants"), list):
                        wants_raw = data["wants"]

                for w in wants_raw:
                    try:
                        project = _parse_want(w)
                    except Exception as e:
                        log.warning("Пропущен некорректный проект в wantsListData: %s", e)
                        continue
                    if project is not None:
                        projects.append(project)
                if projects:
                    log.info("Парсер: JSON wantsListData проектов: %d", len(projects))
                    return projects
            except Exception as e:
                log.warning("Не удалось разобрать wantsListData JSON: %s", e)
    return projects

def _kwork_proxy() -> str:
    """Прокси для Kwork только при явном KWORK_USE_PROXY=1 (по умолчанию ходим напрямую)."""
    flag = (os.getenv("KWORK_USE_PROXY") or "0").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return (config.PROXY_URL or "").strip()
    return ""


def _with_page(url: str, page: int) -> str:
    """Добавляет параметр page=N к URL Kwork (сохраняя существующие query-параметры)."""
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}page={page}"


async def _fetch_one(client: httpx.AsyncClient, url: str) -> FetchResult:
    """Загружает одну страницу Kwork и пармит из неё проекты."""
    try:
        resp = await client.get(url)
        code, reason, final_url, html_text, content_len = resp.status_code, resp.reason_phrase, str(resp.url), resp.text, len(resp.content)
        log.info("Kwork HTTP %s %s | url=%s | bytes=%d", code, reason, final_url, content_len)

        if code in (403, 429, 503):
            return FetchResult([], "blocked", f"HTTP {code} {reason}")

        if code != 200:
            return FetchResult([], "http_error", f"HTTP {code} {reason}")

        projects = parse_projects_from_html(html_text)
        if not projects and ("captcha" in html_text.lower() or "подтвердите" in html_text.lower()):
            return FetchResult([], "captcha", f"Капча Kwork (HTTP {code})")

        return FetchResult(projects, "ok", f"HTTP {code}, проектов: {len(projects)}")
    except httpx.RequestError as e:
        log.error("Kwork: сеть недоступна (%s): %s | url=%s", type(e).__name__, e, url)
        return FetchResult([], "network", f"{type(e).__name__}: {e}")
    except Exception as e:
        log.exception("Ошибка Kwork: %s", e)
        return FetchResult([], "error", str(e))


async def fetch_projects(urls, cookie: str = "") -> FetchResult:
    """Загружает проекты из нескольких категорий Kwork (по 2 страницы на каждую).

    `urls` может быть строкой (одна категория) или списком строк.
    """
    if isinstance(urls, str):
        urls = [urls]

    headers = dict(HEADERS)
    if cookie:
        headers["Cookie"] = cookie
    client_kwargs: dict = {
        "timeout": 25.0,
        "follow_redirects": True,
        "headers": headers,
        "trust_env": False,
        "verify": config.get_ssl_verify(),
    }
    proxy = _kwork_proxy()
    if proxy:
        client_kwargs["proxy"] = proxy

    all_projects: list[Project] = []
    seen_ids: set[str] = set()
    last_status = "ok"
    last_detail = ""

    try:
        async with httpx.AsyncClient(**client_kwargs) as c:
            for url in urls:
                for page in (1, 2):
                    page_url = _with_page(url, page)
                    res = await _fetch_one(c, page_url)
                    last_status = res.status
                    last_detail = f"{url} page={page}: {res.detail}"
                    if res.status != "ok":
                        continue
                    for p in res.projects:
                        if p.id not in seen_ids:
                            seen_ids.add(p.id)
                            all_projects.append(p)
    except Exception as e:
        log.exception("Ошибка цикла загрузки Kwork: %s", e)
        return FetchResult(all_projects, "error", str(e))

    return FetchResult(all_projects, last_status, last_detail or f"проектов: {len(all_projects)}")


# =====================================================================
# Хабр Карьера (RSS)
# =====================================================================

def _parse_habr_date(date_str: str | None) -> str:
    if not date_str:
        return datetime.now(timezone.utc).isoformat()
    try:
        # Пример: Mon, 02 Jan 2027 12:00:00 +0300
        dt = datetime.strptime(date_str, "%a, %d %b %Y %H:%M:%S %z")
        return dt.isoformat()
    except Exception:
        return date_str


async def fetch_habr_rss(urls: list[str] | None = None) -> FetchResult:
    """Парсит RSS-фиды Хабр Карьеры (https://career.habr.com/vacancies/rss?...)."""
    if urls is None:
        urls = config.HABR_RSS_URLS
    headers = dict(HEADERS)
    headers["Accept"] = "application/rss+xml, application/xml, text/xml, */*"
    all_projects: list[Project] = []
    seen_ids: set[str] = set()
    last_status = "ok"
    last_detail = ""

    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers=headers, trust_env=False, verify=config.get_ssl_verify()) as c:
            for url in urls:
                try:
                    resp = await c.get(url)
                    code, reason = resp.status_code, resp.reason_phrase
                    log.info("Habr RSS HTTP %s %s | url=%s | bytes=%d", code, reason, url, len(resp.content))
                    if code != 200:
                        last_status = "http_error"
                        last_detail = f"{url}: HTTP {code} {reason}"
                        continue
                    root = ET.fromstring(resp.text)
                    items = root.findall(".//item")
                    count = 0
                    for item in items:
                        title = clean_text(item.findtext("title"))
                        link = (item.findtext("link") or "").strip()
                        descr = clean_text(item.findtext("description"))
                        guid = (item.findtext("guid") or link or "").strip()
                        pub_date = _parse_habr_date(item.findtext("pubDate"))
                        pid = f"habr_{guid or link}"
                        if not pid or pid in seen_ids:
                            continue
                        seen_ids.add(pid)
                        price_text = "По договоренности"
                        all_projects.append(Project(
                            id=pid, title=title or "Вакансия Хабр Карьеры", description=descr or "",
                            price_text=price_text, price_val=None, offers_count=0,
                            buyer_wants_count=0, buyer_hire_rate=None, buyer_name="Хабр Карьера",
                            url=link, source="habr",
                        ))
                        count += 1
                    last_detail = f"{url}: вакансий {count}"
                except Exception as e:
                    log.exception("Ошибка Хабр RSS %s: %s", url, e)
                    last_status = "error"
                    last_detail = f"{url}: {e}"
    except Exception as e:
        log.exception("Ошибка цикла загрузки Хабр Карьеры: %s", e)
        return FetchResult(all_projects, "error", str(e))

    return FetchResult(all_projects, last_status, last_detail or f"вакансий: {len(all_projects)}")


# =====================================================================
# hh.ru (официальный REST API)
# =====================================================================

_HH_SALARY_RE_RANGE = re.compile(r"(\d[\d\s]*)\s*[-–]\s*(\d[\d\s]*)\s*₽")
_HH_SALARY_RE_FROM = re.compile(r"от\s+(\d[\d\s]*)\s*₽", re.IGNORECASE)
_HH_SALARY_RE_SINGLE = re.compile(r"(\d[\d\s]*)\s*₽")


def _hh_salary_from_text(text: str) -> tuple[str, float | None]:
    """Извлекает зарплату из текста заголовка/описания hh.ru RSS.
    Возвращает (price_text, price_val). Если зарплата не найдена — ("Не указана", None).
    """
    if not text:
        return "Не указана", None
    m = _HH_SALARY_RE_RANGE.search(text)
    if m:
        lo = int(m.group(1).replace(" ", ""))
        hi = int(m.group(2).replace(" ", ""))
        return f"{lo:,} – {hi:,} ₽".replace(",", " "), float(lo)
    m = _HH_SALARY_RE_FROM.search(text)
    if m:
        lo = int(m.group(1).replace(" ", ""))
        return f"от {lo:,} ₽".replace(",", " "), float(lo)
    m = _HH_SALARY_RE_SINGLE.search(text)
    if m:
        val = int(m.group(1).replace(" ", ""))
        return f"{val:,} ₽".replace(",", " "), float(val)
    return "Не указана", None


async def fetch_hh_vacancies() -> FetchResult:
    """Парсит вакансии через открытый RSS-фид hh.ru (без токенов и регистрации)."""
    headers = dict(HEADERS)
    headers.update(config.HH_RSS_HEADERS)
    all_projects: list[Project] = []
    seen_ids: set[str] = set()
    last_status = "ok"
    last_detail = ""

    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers=headers, trust_env=False, verify=config.get_ssl_verify()) as c:
            for url in config.HH_RSS_URLS:
                label = "remote" if "schedule=remote" in url else "krasnoyarsk"
                try:
                    resp = await c.get(url)
                    code, reason = resp.status_code, resp.reason_phrase
                    body = resp.text[:300]
                    log.info("HH.ru RSS HTTP %s %s | url=%s | body=%s", code, reason, url, body)
                    if code != 200:
                        last_status = "http_error"
                        last_detail = f"hh.ru RSS ({label}): HTTP {code} {reason} | {body}"
                        continue
                    root = ET.fromstring(resp.text)
                    items = root.findall(".//item")
                    count = 0
                    for item in items:
                        guid = (item.findtext("guid") or "").strip()
                        link = (item.findtext("link") or "").strip()
                        title = clean_text(item.findtext("title"))
                        descr = clean_text(item.findtext("description"))
                        pub_date = _parse_habr_date(item.findtext("pubDate"))
                        # ID вакансии из guid или ссылки link (https://hh.ru/vacancy/12345678 → 12345678)
                        vid = guid or link
                        m = re.search(r"/vacancy/(\d+)", vid)
                        if m:
                            vid = m.group(1)
                        else:
                            m2 = re.search(r"(\d{6,})", vid)
                            vid = m2.group(1) if m2 else ""
                        if not vid:
                            continue
                        pid = f"hh_{vid}"
                        if pid in seen_ids:
                            continue
                        seen_ids.add(pid)
                        price_text, price_val = _hh_salary_from_text(f"{title} {descr}")
                        # Базовый срок/локация фида (точка входа — обновится с реальным work_format при обогащении)
                        if label == "krasnoyarsk":
                            deadline = "Красноярск · не указан"
                        else:
                            deadline = "Удалённо"
                        all_projects.append(Project(
                            id=pid, title=title or "Вакансия hh.ru", description=descr or "",
                            price_text=price_text, price_val=price_val, offers_count=0,
                            buyer_wants_count=0, buyer_hire_rate=None, buyer_name="hh.ru",
                            url=link or f"https://hh.ru/vacancy/{vid}", source="hh",
                            deadline=deadline,
                        ))
                        count += 1
                    last_detail = f"hh.ru RSS ({label}): вакансий {count}"
                except Exception as e:
                    log.exception("Ошибка hh.ru RSS %s: %s", label, e)
                    last_status = "error"
                    last_detail = f"hh.ru RSS ({label}): {e}"
    except Exception as e:
        log.exception("Ошибка цикла загрузки hh.ru RSS: %s", e)
        return FetchResult(all_projects, "error", str(e))

    return FetchResult(all_projects, last_status, last_detail or f"вакансий: {len(all_projects)}")


# =====================================================================
# hh.ru vacancy details (полное описание через публичное API + HTML fallback)
# =====================================================================

_HH_API_URL = "https://api.hh.ru/vacancies/{}"
_HH_HTML_URL = "https://hh.ru/vacancy/{}"

# Официальный формат заголовков, требуемый документацией HH API.
HH_API_HEADERS: dict[str, str] = {
    "User-Agent": "KworkAIMonitor/1.0 (ignatenko155@gmail.com)",
    "HH-User-Agent": "KworkAIMonitor/1.0 (ignatenko155@gmail.com)",
    "Accept": "application/json",
}

# Обычный браузерный User-Agent для HTML-страницы hh.ru (fallback при 403 от API).
_HH_HTML_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
}


def _hh_build_structured_description(vacancy: dict) -> str:
    """Собирает структурированное описание вакансии из JSON API hh.ru."""
    parts: list[str] = []
    exp = vacancy.get("experience") or {}
    if exp.get("name"):
        parts.append(f"Опыт работы: {exp['name']}")
    schedule = vacancy.get("schedule") or {}
    if schedule.get("name"):
        parts.append(f"График: {schedule['name']}")
    employment = vacancy.get("employment") or {}
    if employment.get("name"):
        parts.append(f"Занятость: {employment['name']}")
    key_skills = vacancy.get("key_skills") or []
    if key_skills:
        skills = ", ".join(ks.get("name", "") for ks in key_skills if ks.get("name"))
        if skills:
            parts.append(f"Ключевые навыки: {skills}")
    descr = clean_text(vacancy.get("description") or "")
    if descr:
        parts.append(f"Описание: {descr[:2500]}")
    return "\n".join(parts)


def _hh_extract_description_from_html(html_text: str) -> str | None:
    """Извлекает текст описания вакансии из HTML-страницы hh.ru.

    Ищет блок data-qa="vacancy-description" (или основной текстовый блок),
    очищает от HTML-тегов и обрезает до 2500 символов.
    """
    if not html_text:
        return None
    # Удаляем скрипты и стили
    clean = re.sub(r"<script[^>]*>.*?</script>", " ", html_text, flags=re.DOTALL | re.IGNORECASE)
    clean = re.sub(r"<style[^>]*>.*?</style>", " ", clean, flags=re.DOTALL | re.IGNORECASE)

    # 1. Пробуем найти блок по data-qa="vacancy-description" и его закрывающий </div>
    descr = ""
    m = re.search(
        r'<div[^>]*data-qa=["\']vacancy-description["\'][^>]*>(.*?)</div>',
        clean, flags=re.DOTALL | re.IGNORECASE,
    )
    if m:
        descr = clean_text(m.group(1))

    # 2. Fallback: основной текстовый блок вакансии (по классу описания)
    if not descr:
        m = re.search(
            r'<div[^>]*class="[^"]*(?:vacancy-description|g-user-content)[^"]*"[^>]*>(.*?)</div>',
            clean, flags=re.DOTALL | re.IGNORECASE,
        )
        if m:
            descr = clean_text(m.group(1))

    # 3. Последний вариант: убираем все теги и берём очищенный текст тела
    if not descr:
        clean = re.sub(r"<[^>]+>", " ", clean)
        descr = clean_text(clean)

    if descr:
        return descr[:2500]
    return None


async def fetch_hh_vacancy_details(vacancy_id: str, client: httpx.AsyncClient) -> tuple[str | None, str]:
    """Догружает полное описание вакансии hh.ru и формат работы (work_format).

    Возвращает (описание_или_None, work_format). work_format берётся из поля JSON
    work_format (список словарей с name) или schedule.name (fallback) при запросе к API.
    В HTML-fallback ищется элемент data-qa="work-formats-text" (очищается от префикса
    "Формат работы:") или JSON-стейт workFormats; если не найдено — "не указан".
    """
    work_format = "не указан"

    # 1. Официальный REST API с требуемыми HH заголовками.
    try:
        headers = dict(HH_API_HEADERS)
        url = _HH_API_URL.format(vacancy_id)
        resp = await client.get(url, headers=headers, timeout=10.0)
        if resp.status_code == 200:
            data = resp.json()
            # work_format: список словарей [{id, name}, ...]
            wf = data.get("work_format")
            if isinstance(wf, list) and wf:
                names = [w.get("name") for w in wf if isinstance(w, dict) and w.get("name")]
                if names:
                    work_format = ", ".join(names)
            # Fallback: schedule.name
            if work_format == "не указан":
                schedule = data.get("schedule") or {}
                if schedule.get("name"):
                    work_format = schedule["name"]
            descr = _hh_build_structured_description(data)
            log.info("hh.ru API %s | work_format=%s", vacancy_id, work_format)
            return descr, work_format
        log.info("hh.ru API %s | HTTP %s | пробую HTML fallback", vacancy_id, resp.status_code)
    except Exception as e:
        log.warning("hh.ru API %s | ошибка %s | пробую HTML fallback", vacancy_id, e)

    # 2. HTML fallback: страница вакансии на hh.ru с браузерным User-Agent.
    try:
        headers = dict(_HH_HTML_HEADERS)
        url = _HH_HTML_URL.format(vacancy_id)
        resp = await client.get(url, headers=headers, timeout=10.0)
        if resp.status_code != 200:
            log.info("hh.ru HTML %s | HTTP %s | fallback на RSS", vacancy_id, resp.status_code)
            return None, work_format
        html_text = resp.text

        # 2a. Элемент data-qa="work-formats-text"
        m = re.search(
            r'<[^>]+data-qa=["\']work-formats-text["\'][^>]*>(.*?)</[^>]+>',
            html_text, flags=re.DOTALL | re.IGNORECASE,
        )
        if m:
            text = clean_text(m.group(1))
            text = re.sub(r"^Формат работы:\s*", "", text, flags=re.IGNORECASE).strip()
            if text:
                work_format = text
        else:
            # 2b. JSON-стейт workFormats (массив кодов: ON_SITE, REMOTE, HYBRID, FIELD_WORK)
            # Поддерживаем &quot;workFormats&quot;, "workFormats" и \"workFormats\" (HTML-экранирование).
            m2 = re.search(
                r'(&quot;workFormats&quot;|"workFormats"|\\"workFormats\\")\s*:\s*(\[[^\]]*\])',
                html_text,
            )
            if m2:
                try:
                    raw_array = m2.group(2)
                    # Заменяем HTML-сущности &quot; на обычные кавычки для корректного JSON-парсинга
                    json_array = raw_array.replace("&quot;", '"')
                    wf_raw = json.loads(json_array)
                    _WF_MAP = {
                        "ON_SITE": "на месте работодателя",
                        "REMOTE": "удалённо",
                        "HYBRID": "гибрид",
                        "FIELD_WORK": "разъездной",
                    }
                    names: list[str] = []
                    for item in wf_raw:
                        if isinstance(item, dict) and item.get("name"):
                            names.append(item["name"])
                        elif isinstance(item, str) and item in _WF_MAP:
                            names.append(_WF_MAP[item])
                    if names:
                        work_format = ", ".join(names)
                except Exception:
                    # Fallback: вытаскиваем коды через regex, если JSON не распался
                    try:
                        items = re.findall(
                            r'&quot;([^&]+)&quot;|"([^"]+)"|\\"([^\\]+)\\"', raw_array
                        )
                        codes: list[str] = []
                        for t in items:
                            code = t[0] or t[1] or t[2]
                            if code:
                                codes.append(code.strip())
                        _WF_MAP = {
                            "ON_SITE": "на месте работодателя",
                            "REMOTE": "удалённо",
                            "HYBRID": "гибрид",
                            "FIELD_WORK": "разъездной",
                        }
                        names = [_WF_MAP[c] for c in codes if c in _WF_MAP]
                        if names:
                            work_format = ", ".join(names)
                    except Exception:
                        pass

        descr = _hh_extract_description_from_html(html_text)
        log.info("hh.ru HTML %s | work_format=%s | описание=%s", vacancy_id, work_format,
                 "есть" if descr else "не найдено")
        return descr, work_format
    except Exception as e:
        log.warning("hh.ru HTML %s | ошибка %s | fallback на RSS", vacancy_id, e)
        return None, work_format


# =====================================================================
# career.habr.com vacancy details (полное описание из HTML)
# =====================================================================

async def fetch_habr_vacancy_details(url: str, client: httpx.AsyncClient) -> str | None:
    """Догружает полное описание вакансии Хабр Карьеры из HTML-страницы.
    Возвращает очищенный текст или None при любой ошибке (fallback на RSS).
    """
    try:
        headers = dict(HEADERS)
        headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
        resp = await client.get(url, headers=headers, timeout=10.0)
        if resp.status_code != 200:
            log.info("Habr HTML %s | HTTP %s | fallback на RSS", url, resp.status_code)
            return None
        html_text = resp.text
        # Удаляем скрипты и стили
        clean = re.sub(r"<script[^>]*>.*?</script>", " ", html_text, flags=re.DOTALL | re.IGNORECASE)
        clean = re.sub(r"<style[^>]*>.*?</style>", " ", clean, flags=re.DOTALL | re.IGNORECASE)
        # Пробуем найти основной блок описания вакансии
        descr = ""
        m = re.search(
            r'<div[^>]*class="[^"]*vacancy-description[^"]*"[^>]*>(.*?)</div>',
            clean, flags=re.DOTALL | re.IGNORECASE,
        )
        if m:
            descr = clean_text(m.group(1))
        if not descr:
            # Fallback: убираем все теги и берём очищенный текст тела
            clean = re.sub(r"<[^>]+>", " ", clean)
            descr = clean_text(clean)
        if descr:
            return descr[:2500]
        return None
    except Exception as e:
        log.warning("Habr HTML %s | ошибка %s | fallback на RSS", url, e)
        return None


# =====================================================================
# Обогащение описаний вакансий habr/hh полным текстом
# =====================================================================

async def enrich_vacancies(projects: list[Project], client: httpx.AsyncClient) -> list[Project]:
    """Догружает полное описание для вакансий habr.ru и hh.ru перед передачей в ИИ.
    Вызывается только для новых вакансий, прошедших базовый фильтр.
    Пауза 0.3 сек между запросами.
    """
    for p in projects:
        if p.source not in ("habr", "hh"):
            continue
        try:
            if p.source == "hh":
                m = re.search(r"/vacancy/(\d+)", p.url)
                vid = m.group(1) if m else ""
                if vid:
                    full, work_format = await fetch_hh_vacancy_details(vid, client)
                    if full:
                        p.description = full
                    # Обновляем deadline (срок/локация) с реальным work_format
                    if p.deadline.startswith("Красноярск ·"):
                        p.deadline = f"Красноярск · {work_format.lower()}"
                    elif p.deadline == "Удалённо" or p.deadline.startswith("Удалённо"):
                        if work_format != "не указан":
                            p.deadline = f"Удалённо ({work_format.lower()})"
                        else:
                            p.deadline = "Удалённо"
            elif p.source == "habr":
                if p.url and "career.habr.com" in p.url:
                    full = await fetch_habr_vacancy_details(p.url, client)
                    if full:
                        p.description = full
        except Exception as e:
            log.warning("Обогащение %s %s | ошибка: %s", p.source, p.id, e)
        await asyncio.sleep(0.3)
    return projects


# =====================================================================
# Объединённый запуск всех источников
# =====================================================================

async def fetch_all_sources(enabled_sources: list[str] | None = None, cookie: str = "") -> FetchResult:
    """Запускает включённые источники и объединяет результаты.
    enabled_sources: список из 'kwork', 'habr', 'hh'. По умолчанию все.
    """
    if enabled_sources is None:
        enabled_sources = ["kwork", "habr", "hh"]
    all_projects: list[Project] = []
    seen_ids: set[str] = set()
    parts_status: list[str] = []
    parts_detail: list[str] = []
    any_error = False

    if "kwork" in enabled_sources:
        res = await fetch_projects(config.kwork_urls(), cookie)
        parts_status.append(f"Kwork: {res.status}")
        parts_detail.append(f"Kwork: {res.detail}")
        if res.status != "ok":
            any_error = True
        for p in res.projects:
            p.source = "kwork"
            if p.id not in seen_ids:
                seen_ids.add(p.id)
                all_projects.append(p)

    if "habr" in enabled_sources:
        res = await fetch_habr_rss()
        parts_status.append(f"Хабр Карьера: {res.status}")
        parts_detail.append(f"Хабр Карьера: {res.detail}")
        if res.status != "ok":
            any_error = True
        for p in res.projects:
            p.source = "habr"
            if p.id not in seen_ids:
                seen_ids.add(p.id)
                all_projects.append(p)

    if "hh" in enabled_sources:
        res = await fetch_hh_vacancies()
        parts_status.append(f"hh.ru: {res.status}")
        parts_detail.append(f"hh.ru: {res.detail}")
        if res.status != "ok":
            any_error = True
        for p in res.projects:
            p.source = "hh"
            if p.id not in seen_ids:
                seen_ids.add(p.id)
                all_projects.append(p)

    status = "error" if any_error and not all_projects else ("ok" if all_projects or not parts_status else "partial")
    return FetchResult(
        all_projects,
        status,
        " | ".join(parts_detail) if parts_detail else "не выбраны источники",
    )
