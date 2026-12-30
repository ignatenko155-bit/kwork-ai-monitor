"""Парсер Kwork (stateData JSON wantsListData)."""

from __future__ import annotations

import html
import json
import logging
import math
import os
import re
from dataclasses import dataclass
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
