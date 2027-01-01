"""Парсер Kwork (stateData JSON wantsListData)."""

from __future__ import annotations

import html
import json
import logging
import math
import os
import re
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

def _hh_salary_text(salary: dict | None) -> str:
    if not salary:
        return "По договоренности"
    try:
        frm = salary.get("from")
        to = salary.get("to")
        cur = salary.get("currency") or "RUR"
        parts = []
        if frm:
            parts.append(f"{int(frm):,}".replace(",", " "))
        if to:
            parts.append(f"до {int(to):,}".replace(",", " "))
        if parts:
            return f"{' - '.join(parts)} {cur}"
        return "По договоренности"
    except Exception:
        return "По договоренности"


def _hh_price_val(salary: dict | None) -> float | None:
    if not salary:
        return None
    try:
        frm = salary.get("from")
        to = salary.get("to")
        if frm is not None:
            return float(frm)
        if to is not None:
            return float(to)
    except (TypeError, ValueError):
        pass
    return None


async def fetch_hh_vacancies() -> FetchResult:
    """Парсит вакансии через https://api.hh.ru/vacancies (remote + Красноярск area=54)."""
    # HeadHunter отклоняет стандартный User-Agent httpx — используем свой, как требует API hh.ru
    headers = dict(HEADERS)
    headers["User-Agent"] = "KworkAIMonitor/1.0 (ignatenko_155@mail.ru)"
    headers["Accept"] = "application/json"
    all_projects: list[Project] = []
    seen_ids: set[str] = set()
    last_status = "ok"
    last_detail = ""

    queries = [
        {"text": config.HH_SEARCH_TEXT, "schedule": config.HH_SCHEDULE, "per_page": config.HH_PER_PAGE, "order_by": config.HH_ORDER_BY, "label": "remote"},
        {"text": config.HH_SEARCH_TEXT, "area": config.HH_AREA_KRASNOYARSK, "per_page": config.HH_PER_PAGE, "order_by": config.HH_ORDER_BY, "label": "krasnoyarsk"},
    ]

    try:
        async with httpx.AsyncClient(timeout=25.0, follow_redirects=True, headers=headers, trust_env=False, verify=config.get_ssl_verify()) as c:
            for q in queries:
                params = {k: v for k, v in q.items() if k != "label"}
                try:
                    resp = await c.get(config.HH_API_URL, params=params)
                    code, reason = resp.status_code, resp.reason_phrase
                    body = resp.text[:300]
                    log.info("HH.ru HTTP %s %s | url=%s | params=%s | body=%s", code, reason, resp.url, params, body)
                    if code != 200:
                        last_status = "http_error"
                        last_detail = f"hh.ru ({q['label']}): HTTP {code} {reason} | {body}"
                        continue
                    data = resp.json()
                    items = data.get("items") or []
                    count = 0
                    for it in items:
                        vid = str(it.get("id") or "")
                        if not vid:
                            continue
                        pid = f"hh_{vid}"
                        if pid in seen_ids:
                            continue
                        seen_ids.add(pid)
                        title = clean_text(it.get("name") or "")
                        descr = clean_text(it.get("description") or "")
                        salary = it.get("salary") or {}
                        price_text = _hh_salary_text(salary)
                        price_val = _hh_price_val(salary)
                        area = it.get("area") or {}
                        area_name = area.get("name") or ""
                        published = it.get("published_at") or ""
                        url = it.get("alternate_url") or f"https://hh.ru/vacancy/{vid}"
                        all_projects.append(Project(
                            id=pid, title=title or "Вакансия hh.ru", description=descr,
                            price_text=price_text, price_val=price_val, offers_count=0,
                            buyer_wants_count=0, buyer_hire_rate=None, buyer_name=area_name or "hh.ru",
                            url=url, source="hh",
                        ))
                        count += 1
                    last_detail = f"hh.ru ({q['label']}): вакансий {count}"
                except Exception as e:
                    log.exception("Ошибка hh.ru %s: %s", q["label"], e)
                    last_status = "error"
                    last_detail = f"hh.ru ({q['label']}): {e}"
    except Exception as e:
        log.exception("Ошибка цикла загрузки hh.ru: %s", e)
        return FetchResult(all_projects, "error", str(e))

    return FetchResult(all_projects, last_status, last_detail or f"вакансий: {len(all_projects)}")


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
