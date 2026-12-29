#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Resumable backfill of official TSO area-demand actuals from 2025-04 onward.

Native 5/30/60-minute observations are retained unchanged in
official_demand_history/YYYYMM.json.gz. A separate hourly series with explicit
coverage is written to demand_history/ for the forecast model. No interpolation
or OCCTO plan values are used as measured demand.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import csv
import gzip
import json
import math
import re
import statistics
import tempfile
import time
import urllib.request
import zipfile
from collections import defaultdict
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin
from typing import Any

import fetch_official_power as official

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
AREAS = tuple(area for area, _, _ in official.AREAS)
START_DATE = date(2025, 4, 1)
TOKYO_EXTRA_MONTHLY_START = date(2024, 2, 1)
TOHOKU_ARCHIVE_START = date(2016, 4, 1)
TOHOKU_ARCHIVE_END = date(2024, 1, 31)
TOHOKU_ARCHIVE_PAGE = "https://setsuden.nw.tohoku-epco.co.jp/download.html"
HOKKAIDO_ARCHIVE_START = date(2022, 4, 1)
# Bump this when interpreting Hokkaido monthly CSV demand units differently.
HOKKAIDO_MONTHLY_PARSER_VERSION = 3
HOKKAIDO_MONTHLY_REPROCESS_FROM = "202504"
HOKKAIDO_QUARTER_PAGE = "https://denkiyoho.hepco.co.jp/area_jukyu_download.html"
NATIVE_DIR = ROOT / "official_demand_history"
# Keep official-derived hourly model rows beside the immutable native source archive.
# This avoids write conflicts with the five-minute updater's separate demand_history/.
MODEL_DIR = NATIVE_DIR / "hourly"
INDEX_PATH = NATIVE_DIR / "index.json"
USER_AGENT = official.USER_AGENT

MONTHLY_PAGES = {
    "北海道": "https://www.hepco.co.jp/network/con_service/public_document/supply_demand_results/index.html",
    "東京": "https://www.tepco.co.jp/forecast/html/area_jukyu-j.html",
    "中部": "https://powergrid.chuden.co.jp/denkiyoho/?cid=t_ma2",
    "北陸": "https://www.rikuden.co.jp/nw/denki-yoho/results_jyukyu.html",
    "関西": "https://www.kansai-td.co.jp/denkiyoho/area-performance/past.html",
    "中国": "https://www.energia.co.jp/nw/jukyuu/eria_jukyu.html",
    "四国": "https://www.yonden.co.jp/nw/supply_demand/data_download.html",
}
MONTHLY_TEMPLATES = {
    "北海道": "https://www.hepco.co.jp/network/con_service/public_document/supply_demand_results/csv/eria_jukyu_{month}_01.csv",
    "東京": "https://www.tepco.co.jp/forecast/html/images/eria_jukyu_{month}_03.csv",
    "中部": "https://powergrid.chuden.co.jp/denki_yoho_content_data/eria_jukyu_{month}_04.csv",
    "関西": "https://www.kansai-td.co.jp/interchange/denkiyoho/area-performance/eria_jukyu_{month}_06.csv",
    "中国": "https://www.energia.co.jp/nw/jukyuu/sys/eria_jukyu_{month}_07.csv",
    "四国": "https://www.yonden.co.jp/nw/supply_demand/csv/eria_jukyu_{month}_08.csv",
}
DAILY_TEMPLATES = {
    "東北": "https://setsuden.nw.tohoku-epco.co.jp/common/demand/juyo_02_{date}.csv",
    "北陸": "https://www.rikuden.co.jp/nw/denki-yoho/csv/juyo_05_{date}.csv",
    "九州": "https://www.kyuden.co.jp/td_power_usages/csv/kouhyo/imbalance/22110_TSO9_0_{date}.csv",
}
DAILY_FALLBACKS = {
}

def finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None

def normalize_native_row(row: dict) -> bool:
    """Normalize provider-specific legacy interval and unit metadata."""
    source = str(row.get("source") or "")
    changed = False
    hokkaido_demand = finite(row.get("demand"))
    is_hokkaido_monthly_mw = (
        row.get("area") == "北海道"
        and "/supply_demand_results/csv/eria_jukyu_" in source
    )
    if (
        is_hokkaido_monthly_mw
        and hokkaido_demand is not None
        and 1000 < hokkaido_demand <= 10000
        and row.get("defaultSourceUnit") == "万kW"
        and not row.get("unitNormalization")
    ):
        # The current Hokkaido monthly archive omits the MW unit token from
        # some CSV revisions. Older imports therefore treated ~3,000 MW as
        # ~3,000 万kW and quarantined it. Convert only this exact official
        # source and only rows still carrying the old 万kW fallback metadata.
        row["demand"] = round(hokkaido_demand * 0.1, 3)
        row["defaultSourceUnit"] = "MW (Hokkaido monthly archive; normalized to 万kW)"
        row["unitNormalization"] = "MW_to_万kW_x0.1"
        row["nativeIntervalMinutes"] = 30
        row["measurementInterval"] = "30分値"
        if row.get("qualityReason") == "hokkaido_actual_exceeds_1000_man_kw":
            row.pop("qualityStatus", None)
            row.pop("qualityReason", None)
        changed = True
        hokkaido_demand = finite(row.get("demand"))

    if (
        row.get("area") == "北海道"
        and hokkaido_demand is not None
        and hokkaido_demand > 1000
        and row.get("qualityStatus") != "quarantined"
    ):
        # Keep genuinely implausible values quarantined after source-specific
        # unit normalization has been applied.
        row["qualityStatus"] = "quarantined"
        row["qualityReason"] = "hokkaido_actual_exceeds_1000_man_kw"
        changed = True
    if (
        row.get("area") == "九州"
        and "/kouhyo/imbalance/22110_TSO9_0_" in source
        and int(row.get("nativeIntervalMinutes") or 0) == 60
    ):
        row["nativeIntervalMinutes"] = 30
        row["measurementInterval"] = "30分値"
        row["sourceName"] = "九州電力送配電・エリア需給実績（過去30分値）"
        changed = True
    if row.get("area") == "四国" and "/supply_demand/csv/eria_jukyu_" in source:
        demand = finite(row.get("demand"))
        # Earlier imports treated unit-less values around 2,000-4,000 MW as
        # 万kW. Convert only that clearly out-of-range archived scale.
        if demand is not None and 1000 < demand <= 10000:
            row["demand"] = round(demand * 0.1, 3)
            row["defaultSourceUnit"] = "MW (header unit omitted; normalized to 万kW)"
            row["unitNormalization"] = "MW_to_万kW_x0.1"
            changed = True
        if int(row.get("nativeIntervalMinutes") or 0) == 5:
            row["nativeIntervalMinutes"] = 30
            row["measurementInterval"] = "30分値"
            changed = True
    return changed

def load_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default

def load_gzip_json(path: Path, default: Any = None) -> Any:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, EOFError, ValueError):
        return default

def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        handle.write(content)
        temp = handle.name
    Path(temp).replace(path)

def write_gzip_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
        temp = handle.name
        with gzip.GzipFile(filename="", mode="wb", fileobj=handle, mtime=0, compresslevel=9) as zipped:
            zipped.write(raw)
    Path(temp).replace(path)

def month_keys(first: date, last: date) -> list[str]:
    result = []
    cursor = first.replace(day=1)
    while cursor <= last:
        result.append(cursor.strftime("%Y%m"))
        cursor = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
    return result

def date_range(first: date, last: date) -> list[date]:
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]

def as_of_for(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=2), dt_time(23, 59))

def fiscal_year(day: date) -> int:
    return day.year if day.month >= 4 else day.year - 1

def tohoku_quarter_periods(start: date = TOHOKU_ARCHIVE_START,
                            end: date = TOHOKU_ARCHIVE_END):
    """Yield official Tohoku fiscal-quarter CSV coverage, clipped to 2016-04..2024-01."""
    first = max(start, TOHOKU_ARCHIVE_START)
    last = min(end, TOHOKU_ARCHIVE_END)
    if last < first:
        return
    for year in range(fiscal_year(first), fiscal_year(last) + 1):
        periods = (
            (1, date(year, 4, 1), date(year, 6, 30)),
            (2, date(year, 7, 1), date(year, 9, 30)),
            (3, date(year, 10, 1), date(year, 12, 31)),
            (4, date(year + 1, 1, 1), date(year + 1, 3, 31)),
        )
        for quarter, quarter_start, quarter_end in periods:
            if year == 2023 and quarter == 4:
                quarter_end = date(2024, 1, 31)
            period_start = max(first, quarter_start)
            period_end = min(last, quarter_end)
            if period_start <= period_end:
                yield year, quarter, period_start, period_end

def month_token_matches(value: str, month: str) -> bool:
    compact = re.sub(r"\D", "", value)
    year, number = int(month[:4]), int(month[4:])
    if month in compact:
        return True
    patterns = (
        rf"{year}年\s*0?{number}月",
        rf"{year}[/_-]0?{number}(?:[/_-]|$)",
        rf"{year}年度[^0-9]*0?{number}月",
    )
    return any(re.search(pattern, value) for pattern in patterns)

def page_links(area: str, page_override: str | None = None) -> list[tuple[str, str]]:
    page = page_override or MONTHLY_PAGES.get(area)
    if not page:
        return []
    html = official.download_page(page)
    found: list[tuple[str, str]] = []

    def add(raw_url: str, label: str = "", base_url: str = page) -> None:
        if not raw_url or raw_url.strip() in ("#", "/", "javascript:void(0)") or raw_url.lower().startswith("javascript:"):
            return
        href = urljoin(base_url, raw_url.replace("\\/", "/").replace("&amp;", "&"))
        archive_label = bool(re.search(r"(?:20\d{2}年度|20\d{2}年|ZIP|CSV|エリア需給実績)", label, re.I))
        if ".csv" in href.lower() or ".zip" in href.lower() or "download" in href.lower() or archive_label:
            if all(existing[0] != href for existing in found):
                found.append((href, label))

    anchor_pattern = re.compile(r"<a\b([^>]*)>(.*?)</a\s*>", re.I | re.S)
    for anchor_match in anchor_pattern.finditer(html):
        attrs, inner = anchor_match.groups()
        label = re.sub(r"<[^>]+>", " ", inner)
        label = re.sub(r"\s+", " ", label).strip()
        # Preserve the nearest section heading. Chubu publishes area-load
        # archives beside separate system-plan/forecast/BG ZIPs for the same
        # month; the heading is needed to select the actual-demand dataset.
        prefix = html[max(0, anchor_match.start() - 12000):anchor_match.start()]
        headings = re.findall(r"<h[1-6]\b[^>]*>(.*?)</h[1-6]\s*>", prefix, re.I | re.S)
        if headings:
            section = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", headings[-1])).strip()
            if section:
                label = f"{section} {label}".strip()
        values = re.findall(
            r"""(?:href|data-href|data-url|data-file|data-download|data-link)\s*=\s*["']([^"']+)["']""",
            attrs, re.I
        )
        onclick = re.search(r"""onclick\s*=\s*["']([^"']+)["']""", attrs, re.I)
        if onclick:
            values.extend(re.findall(r"""["']((?:https?://|/)[^"']+)["']""", onclick.group(1)))
        for value in values:
            add(value, label)

    # Some providers keep archive links in child iframe pages.
    iframe_urls = re.findall(r"""<iframe\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", html, re.I)
    for iframe_url in iframe_urls:
        child_url = urljoin(page, iframe_url.replace("&amp;", "&"))
        try:
            child_html = official.download_page(child_url)
        except Exception as exc:
            print(f"[WARN] {area}: iframe listing unavailable: {exc}")
            continue
        for raw in re.findall(r"""["']([^"']+\.(?:csv|zip)(?:\?[^"']*)?)["']""", child_html, re.I):
            add(raw, "", child_url)
        for attrs, inner in re.findall(r"<a\b([^>]*)>(.*?)</a\s*>", child_html, re.I | re.S):
            label = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", inner)).strip()
            for raw in re.findall(
                r"""(?:href|data-href|data-url|data-file|data-download)\s*=\s*["']([^"']+)["']""",
                attrs, re.I
            ):
                add(raw, label, child_url)

    # Links can also be embedded in inline JavaScript.
    for raw in re.findall(r"""["']([^"']+\.(?:csv|zip)(?:\?[^"']*)?)["']""", html, re.I):
        add(raw)

    if area == "中部":
        # Chubu's archive selector is dynamically rendered. Inspect relevant
        # first-party script assets as the HTML itself may contain no ZIP links.
        script_urls = re.findall(
            r"""<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", html, re.I
        )
        for script_url in script_urls:
            absolute = urljoin(page, script_url.replace("&amp;", "&"))
            if not re.search(r"(?:denki|yoh|power|demand|data|common)", absolute, re.I):
                continue
            try:
                script_text = official.download_page(absolute)
            except Exception as exc:
                print(f"[WARN] 中部: script discovery unavailable {absolute}: {exc}")
                continue
            for raw in re.findall(r"""["']([^"']+\.(?:csv|zip)(?:\?[^"']*)?)["']""", script_text, re.I):
                add(raw, "", absolute)
    print(f"[DISCOVER] {area}: {len(found)} official archive links")
    return found


def monthly_url_candidates(area: str, month: str, links: list[tuple[str, str]]) -> list[str]:
    matching = [
        (href, label) for href, label in links
        if month_token_matches(href, month) or month_token_matches(label, month)
    ]
    if area == "中部":
        # The public page has two monthly ZIP families for the same month.
        # Only 電力使用状況データ is the load actual series; do not ingest
        # 系統の需給に関する情報 (forecast/actual/BG-plan) by loose date match.
        area_load = [
            (href, label) for href, label in matching
            if "電力使用状況データ" in label
            and "系統の需給に関する情報" not in label
        ]
        if area_load:
            matching = area_load
        else:
            # HTML/JS revisions without heading labels preserve document order;
            # Chubu's area-load ZIP section is published before the system-plan
            # ZIP section. Keep only the first matching file as a cautious fallback.
            matching = matching[:1]
    selected = []
    for href, _label in matching:
        if href not in selected:
            selected.append(href)
    template = MONTHLY_TEMPLATES.get(area)
    if template:
        fallback = template.format(month=month)
        if fallback not in selected:
            selected.append(fallback)
    return selected

def download_bytes(url: str, referer: str) -> bytes:
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "application/zip,application/octet-stream,text/csv,*/*;q=0.8",
        "Accept-Language": "ja-JP,ja;q=0.9,en;q=0.7",
        "Referer": referer,
        "Cache-Control": "no-cache",
    })
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                body = response.read()
            if not body:
                raise RuntimeError("空のダウンロードです")
            return body
        except HTTPError as exc:
            last_error = exc
            if exc.code not in (403, 429, 500, 502, 503, 504) or attempt == 2:
                raise
        except (TimeoutError, OSError) as exc:
            last_error = exc
            if attempt == 2:
                raise
        time.sleep(1.5 * (attempt + 1))
    if last_error:
        raise last_error
    raise RuntimeError("ダウンロードに失敗しました")

def download_daily_source(url: str, referer: str) -> str:
    """Short bounded retries for day-level CSVs; failed days remain resumable."""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/csv,application/octet-stream,text/plain,*/*;q=0.8",
        "Accept-Language": "ja-JP,ja;q=0.9,en-US;q=0.8,en;q=0.7",
        "Referer": referer,
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
    }
    for attempt in range(2):
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=18) as response:
                raw = response.read()
            if not raw:
                raise RuntimeError(f"空のCSVが返されました: {url}")
            text = official.decode_csv(raw)
            if text.lstrip().startswith("<!DOCTYPE html") or "<html" in text[:500].lower():
                raise RuntimeError(f"CSVではなくHTMLが返されました: {url}")
            return text
        except HTTPError as exc:
            if exc.code not in (408, 425, 429, 500, 502, 503, 504) or attempt == 1:
                raise
        except (TimeoutError, OSError):
            if attempt == 1:
                raise
        time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"日別CSV取得に失敗しました: {url}")


def kyushu_actual_rows_from_csv(body: str, source_url: str, day: date,
                               fetched_at: str) -> list[dict]:
    """Parse Kyushu's official 30-minute interval energy as average demand (万kW)."""
    rows = list(csv.reader(body.lstrip("\ufeff").splitlines()))
    header_index = None
    header: list[str] = []
    for index, raw in enumerate(rows):
        cells = [str(value or "").strip() for value in raw]
        compact = [value.lower().replace(" ", "") for value in cells]
        has_date = any(value.upper() == "DATE" for value in cells)
        has_start = any("時間帯_自" in value for value in cells)
        has_end = any("時間帯_至" in value for value in cells)
        has_demand_unit = any(
            "エリア総需要量" in value
            and any(unit in value.lower().replace(" ", "") for unit in ("kwh", "kw"))
            for value in cells
        )
        if has_date and has_start and has_end and has_demand_unit:
            header_index, header = index, cells
            break
    if header_index is None:
        raise RuntimeError("九州の公式実績CSVでDATE・時間帯・エリア需要量の列を検出できません")

    date_index = next(i for i, value in enumerate(header) if value.strip().upper() == "DATE")
    start_index = next(i for i, value in enumerate(header) if "時間帯_自" in value)
    end_index = next(i for i, value in enumerate(header) if "時間帯_至" in value)
    demand_index = next(
        i for i, value in enumerate(header)
        if "エリア総需要量" in value
        and any(unit in value.lower().replace(" ", "") for unit in ("kwh", "kw"))
    )
    demand_header = header[demand_index].lower().replace(" ", "")
    if "万kw" in demand_header:
        source_unit = "万kW"
        conversion_kind = "ten_thousand_kw"
    elif "kwh" in demand_header:
        source_unit = "kWh per interval"
        conversion_kind = "interval_energy"
    elif "kw" in demand_header:
        source_unit = "kW (30-minute average)"
        conversion_kind = "average_kw"
    else:
        raise RuntimeError(f"九州の需要列の単位を判定できません: {header[demand_index]}")

    def minutes_of_day(raw: str) -> int:
        match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*", raw)
        if not match:
            raise ValueError(f"時刻形式が不正です: {raw}")
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour == 24 and minute == 0:
            return 1440
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError(f"時刻範囲が不正です: {raw}")
        return hour * 60 + minute

    source_updated = None
    for i, raw in enumerate(rows[:header_index - 1]):
        if any("ファイル更新日" in str(value) for value in raw) and i + 1 < len(rows):
            values = [str(value).strip() for value in rows[i + 1]]
            date_value = next((v for v in values if re.fullmatch(r"20\d{6}", v)), None)
            time_value = next((v for v in values if re.fullmatch(r"\d{1,2}:\d{2}:\d{2}", v)), None)
            if date_value and time_value:
                try:
                    source_updated = datetime.strptime(
                        date_value + " " + time_value, "%Y%m%d %H:%M:%S"
                    ).isoformat()
                except ValueError:
                    pass
            break

    result: list[dict] = []
    for raw in rows[header_index + 1:]:
        if len(raw) <= max(date_index, start_index, end_index, demand_index):
            continue
        try:
            date_token = re.sub(r"\D", "", str(raw[date_index]))
            if len(date_token) != 8 or datetime.strptime(date_token, "%Y%m%d").date() != day:
                continue
            start_minute = minutes_of_day(str(raw[start_index]))
            end_minute = minutes_of_day(str(raw[end_index]))
            if end_minute <= start_minute:
                end_minute += 1440
            interval = end_minute - start_minute
            if interval not in (30, 60):
                continue
            raw_demand = official.parse_number(raw[demand_index])
            if raw_demand is None or raw_demand <= 0:
                continue
            timestamp = datetime.combine(
                day, dt_time((start_minute // 60) % 24, start_minute % 60)
            )
            if conversion_kind == "ten_thousand_kw":
                demand_mw10 = raw_demand
                normalization = "header-declared 万kW; value retained"
            elif conversion_kind == "average_kw":
                demand_mw10 = raw_demand / 10000.0
                normalization = "30-minute average kW / 10000 = 万kW"
            else:
                demand_mw10 = raw_demand * 60.0 / interval / 10000.0
                normalization = "interval kWh × 60 / interval_minutes / 10000 = 万kW"
            result.append({
                "ts": timestamp.strftime("%Y-%m-%d %H:%M"),
                "area": "九州",
                "demand": round(demand_mw10, 3),
                "measurementInterval": f"{interval}分値",
                "nativeIntervalMinutes": interval,
                "recordKind": "actual",
                "source": source_url,
                "sourceName": "九州電力送配電・エリア需給実績（公式30分平均需要）",
                "sourceDataUpdated": source_updated,
                "fetchedAt": fetched_at,
                "defaultSourceUnit": source_unit,
                "unitNormalization": normalization,
            })
        except (TypeError, ValueError, IndexError):
            continue
    if not result:
        raise RuntimeError("九州の公式実績CSVから有効な対象日需要実績を取得できません")
    return result



def hokkaido_actual_rows_from_csv(body: str, source_url: str, start: date, end: date,
                                  fetched_at: str) -> list[dict]:
    """Parse Hokkaido's legacy 30-minute interval-energy actual CSV into average demand."""
    rows = list(csv.reader(body.lstrip("\ufeff").splitlines()))
    header_index = None
    header: list[str] = []
    for index, raw in enumerate(rows):
        cells = [str(value or "").strip() for value in raw]
        normalized = [value.lower().replace(" ", "") for value in cells]
        has_date = any(value in {"日付", "年月日"} for value in cells)
        has_start = any("時間帯_自" in value for value in cells)
        has_end = any("時間帯_至" in value for value in cells)
        has_demand = any(
            "エリア総需要量" in value
            and any(unit in value for unit in ("kwh", "kw", "万kw"))
            for value in normalized
        )
        if has_date and has_start and has_end and has_demand:
            header_index, header = index, cells
            break
    if header_index is None:
        raise RuntimeError("北海道の旧形式CSVに日付・時間帯・エリア総需要量(kWh)列がありません")

    date_index = next(i for i, value in enumerate(header) if value in {"日付", "年月日"})
    start_index = next(i for i, value in enumerate(header) if "時間帯_自" in value)
    end_index = next(i for i, value in enumerate(header) if "時間帯_至" in value)
    demand_index = next(
        i for i, value in enumerate(header)
        if "エリア総需要量" in value
        and any(unit in value.lower().replace(" ", "") for unit in ("kwh", "kw", "万kw"))
    )
    demand_header = header[demand_index].lower().replace(" ", "")
    if "万kw" in demand_header:
        source_unit, conversion_kind = "万kW", "ten_thousand_kw"
    elif "kwh" in demand_header:
        source_unit, conversion_kind = "kWh per interval", "interval_energy"
    elif "kw" in demand_header:
        source_unit, conversion_kind = "kW (interval average)", "average_kw"
    else:
        raise RuntimeError(f"北海道の需要列の単位を判定できません: {header[demand_index]}")

    def minutes_of_day(raw: str) -> int:
        match = re.fullmatch(r"\s*(\d{1,2}):(\d{2})(?::\d{2})?\s*", raw)
        if not match:
            raise ValueError(f"時刻形式が不正です: {raw}")
        hour, minute = int(match.group(1)), int(match.group(2))
        if hour == 24 and minute == 0:
            return 1440
        if not (0 <= hour < 24 and 0 <= minute < 60):
            raise ValueError(f"時刻範囲が不正です: {raw}")
        return hour * 60 + minute

    source_updated = None
    for index, raw in enumerate(rows[:header_index]):
        if any("ファイル更新日" in str(value) for value in raw) and index + 1 < len(rows):
            values = [str(value).strip() for value in rows[index + 1]]
            date_value = next((value for value in values if re.fullmatch(r"20\d{6}", value)), None)
            time_value = next((value for value in values if re.fullmatch(r"\d{1,2}:\d{2}:\d{2}", value)), None)
            if date_value and time_value:
                try:
                    source_updated = datetime.strptime(
                        date_value + " " + time_value, "%Y%m%d %H:%M:%S"
                    ).isoformat()
                except ValueError:
                    pass
            break

    result: list[dict] = []
    for raw in rows[header_index + 1:]:
        if len(raw) <= max(date_index, start_index, end_index, demand_index):
            continue
        try:
            date_token = re.sub(r"\D", "", str(raw[date_index]))
            if len(date_token) != 8:
                continue
            day = datetime.strptime(date_token, "%Y%m%d").date()
            if not start <= day <= end:
                continue
            start_minute = minutes_of_day(str(raw[start_index]))
            end_minute = minutes_of_day(str(raw[end_index]))
            if end_minute <= start_minute:
                end_minute += 1440
            interval = end_minute - start_minute
            if interval not in (30, 60):
                continue
            raw_demand = official.parse_number(raw[demand_index])
            if raw_demand is None or raw_demand <= 0:
                continue
            timestamp = datetime.combine(
                day, dt_time((start_minute // 60) % 24, start_minute % 60)
            )
            if conversion_kind == "ten_thousand_kw":
                demand = raw_demand
                normalization = "header-declared 万kW; value retained"
            elif conversion_kind == "average_kw":
                demand = raw_demand / 10000.0
                normalization = "interval-average kW / 10000 = 万kW"
            else:
                demand = raw_demand * 60.0 / interval / 10000.0
                normalization = "interval kWh × 60 / interval_minutes / 10000 = 万kW"
            # Hokkaido's area demand is far below 1,000 万kW. Reject an
            # unconverted energy/unit value rather than poisoning model history.
            if not math.isfinite(demand) or demand <= 0 or demand > 1000:
                continue
            result.append({
                "ts": timestamp.strftime("%Y-%m-%d %H:%M"),
                "area": "北海道",
                "demand": round(demand, 3),
                "measurementInterval": f"{interval}分値",
                "nativeIntervalMinutes": interval,
                "recordKind": "actual",
                "source": source_url,
                "sourceName": "北海道電力ネットワーク・エリア需給実績（公式30分実績）",
                "sourceDataUpdated": source_updated,
                "fetchedAt": fetched_at,
                "defaultSourceUnit": source_unit,
                "unitNormalization": normalization,
            })
        except (TypeError, ValueError, IndexError):
            continue
    if not result:
        raise RuntimeError("北海道の公式旧形式CSVから有効な実績需要を取得できません")
    return result


def native_rows_from_csv(area: str, body: str, source_url: str, start: date, end: date,
                         fetched_at: str) -> list[dict]:
    is_shikoku_monthly = (
        area == "四国" and "/supply_demand/csv/eria_jukyu_" in source_url
    )
    is_hokkaido_monthly = (
        area == "北海道" and "/supply_demand_results/csv/eria_jukyu_" in source_url
    )
    is_chubu_monthly = (
        area == "中部" and "/denki_yoho_content_data/eria_jukyu_" in source_url
    )
    is_tohoku_quarterly = (
        area == "東北" and bool(re.search(
            r"/juyo_20\d{2}_tohoku_[1-4]Q\.csv(?:\?|$)", source_url
        ))
    )
    # Some monthly TSO archive revisions omit the unit token in the demand
    # header. Their documented series is MW; explicit CSV units still win.
    source_cfg = official.OFFICIAL_SOURCES[area]
    prior_unit = source_cfg["unit"]
    prior_interval = source_cfg["interval"]
    if is_shikoku_monthly or is_hokkaido_monthly or is_chubu_monthly:
        source_cfg["unit"] = "MW"
    if is_hokkaido_monthly or is_tohoku_quarterly or is_chubu_monthly:
        source_cfg["interval"] = 30
    try:
        parsed = official.parse_official_csv(body, area, now=as_of_for(end))
    finally:
        source_cfg["unit"] = prior_unit
        source_cfg["interval"] = prior_interval
    updated = official.extract_source_updated(body)
    result = []
    cfg = official.OFFICIAL_SOURCES[area]
    for stamp, row in parsed:
        if not (start <= stamp.date() <= end):
            continue
        interval = int(row.pop("_intervalMinutes", cfg.get("interval", 60)))
        if (
            is_hokkaido_monthly
            or is_tohoku_quarterly
            or (area == "九州" and "/kouhyo/imbalance/22110_TSO9_0_" in source_url)
            or (area == "四国" and "/supply_demand/csv/eria_jukyu_" in source_url)
            or (area == "北陸" and "/juyo_05_" in source_url)
            or is_chubu_monthly
        ):
            # These providers publish 30-minute average-demand historical rows;
            # their downloadable CSV revisions may omit the interval label.
            interval = 30
        if interval not in (5, 30, 60):
            continue
        result.append({
            "ts": stamp.strftime("%Y-%m-%d %H:%M"),
            "area": area,
            "demand": round(float(row["demand"]), 3),
            "measurementInterval": (
                f"{interval}分値" if interval in (5, 30) and (
                    (area == "九州" and "/kouhyo/imbalance/22110_TSO9_0_" in source_url)
                    or (area == "四国" and "/supply_demand/csv/eria_jukyu_" in source_url)
                    or (area == "北陸" and "/juyo_05_" in source_url)
                    or is_hokkaido_monthly
                    or is_tohoku_quarterly
                    or is_chubu_monthly
                )
                else row.get("measurementInterval") or ("1時間値" if interval == 60 else f"{interval}分値")
            ),
            "nativeIntervalMinutes": interval,
            "recordKind": "actual",
            "source": source_url,
            "sourceName": (
                "九州電力送配電・エリア需給実績（過去30分値）"
                if area == "九州" and "/kouhyo/imbalance/22110_TSO9_0_" in source_url
                else cfg["name"]
            ),
            "sourceDataUpdated": updated,
            "fetchedAt": fetched_at,
            "defaultSourceUnit": (
                "MW (Shikoku monthly archive only)" if is_shikoku_monthly
                else "MW (Hokkaido monthly archive only)" if (
                    is_hokkaido_monthly and row.get("demandSourceUnit") == "MW"
                )
                else row.get("demandSourceUnit") or cfg["unit"]
            ),
            **({
                "unitNormalization": f"demand column -> 万kW (x{float(row.get('demandUnitFactor')):g})"
            } if row.get("demandUnitFactor") is not None and abs(float(row["demandUnitFactor"]) - 1.0) > 1e-12 else {}),
        })
    return result

def parse_zip_archive(area: str, body: bytes, source_url: str, start: date, end: date,
                      fetched_at: str) -> list[dict]:
    result: list[dict] = []
    with zipfile.ZipFile(__import__("io").BytesIO(body)) as archive:
        names = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        if not names:
            raise RuntimeError("年度ZIP内にCSVがありません")
        for name in names:
            # Hokkaido ZIPs contain actual, forecast and BG-plan files with
            # identical layouts. Only *_jisseki.csv is measured demand.
            if area == "北海道" and not re.search(r"_jisseki\.csv$", name, re.IGNORECASE):
                continue
            raw = archive.read(name)
            text = official.decode_csv(raw)
            try:
                if area == "北海道" and "エリア総需要量" in text and "時間帯_自" in text:
                    result.extend(hokkaido_actual_rows_from_csv(
                        text, f"{source_url}#{name}", start, end, fetched_at
                    ))
                else:
                    result.extend(native_rows_from_csv(
                        area, text, f"{source_url}#{name}", start, end, fetched_at
                    ))
            except Exception as exc:
                print(f"[WARN] {area}: ZIP内CSV解析失敗 {name}: {exc}")
    if not result:
        raise RuntimeError("年度ZIP内に対象期間の有効な需要実績がありません")
    return result

def read_index() -> dict:
    payload = load_json(INDEX_PATH, {})
    if not isinstance(payload, dict):
        payload = {}
    payload.setdefault("schemaVersion", 1)
    payload.setdefault("startDate", START_DATE.isoformat())
    payload.setdefault("areas", {})
    payload.setdefault("monthlyStatus", {})
    payload.setdefault("dailyStatus", {})
    payload.setdefault("lastRun", None)
    for area in AREAS:
        payload["areas"].setdefault(area, {})
        payload["monthlyStatus"].setdefault(area, {})
        payload["dailyStatus"].setdefault(area, {})
    return payload

def load_native_month(month: str) -> dict[tuple[str, str], dict]:
    path = NATIVE_DIR / f"{month}.json.gz"
    payload = load_gzip_json(path, {})
    rows = payload.get("records", []) if isinstance(payload, dict) else []
    merged = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("area") not in AREAS:
            continue
        normalize_native_row(row)
        stamp = str(row.get("ts") or "")
        if len(stamp) != 16:
            continue
        merged[(row["area"], stamp)] = dict(row)
    return merged

def merge_native_rows(incoming: list[dict], month_cache: dict[str, dict]) -> int:
    changed = 0
    for row in incoming:
        month = str(row["ts"][:7]).replace("-", "")
        cache = month_cache.setdefault(month, load_native_month(month))
        # Normalize incoming rows before comparing cadence and quality. A newly
        # corrected official source may reveal that an old quarantined "5-minute"
        # point was actually a 30-minute MW value misread from a mixed-unit header.
        normalize_native_row(row)
        key = (row["area"], row["ts"])
        previous = cache.get(key)
        new_interval = int(row.get("nativeIntervalMinutes") or 60)
        old_interval = int((previous or {}).get("nativeIntervalMinutes") or 60)
        if previous is None or (previous or {}).get("qualityStatus") == "quarantined" or new_interval < old_interval or (
            new_interval == old_interval and str(row.get("fetchedAt") or "") >= str(previous.get("fetchedAt") or "")
        ):
            if previous != row:
                cache[key] = row
                changed += 1
    return changed

def save_native_months(month_cache: dict[str, dict], now_text: str) -> int:
    written = 0
    for month, rows in month_cache.items():
        ordered = sorted(rows.values(), key=lambda row: (row["ts"], row["area"]))
        payload = {
            "schemaVersion": 1, "month": month, "updatedAt": now_text,
            "unit": "万kW", "timeBasis": "interval_start",
            "recordKind": "actual", "records": ordered,
        }
        write_gzip_atomic(NATIVE_DIR / f"{month}.json.gz", payload)
        written += len(ordered)
    return written

def download_monthly_area(area: str, months: list[str], index: dict,
                          month_cache: dict[str, dict], start: date, end: date,
                          fetched_at: str, force: bool) -> tuple[int, int]:
    if area not in MONTHLY_PAGES:
        return 0, 0
    try:
        links = page_links(area)
        print(f"[DISCOVER] {area}: {len(links)} official download links")
    except Exception as exc:
        links = []
        print(f"[WARN] {area}: archive page inspection failed: {exc}")
    successes = failures = 0
    for month in months:
        previous_status = index["monthlyStatus"][area].get(month, {})
        hokkaido_reprocess = (
            area == "北海道"
            and month >= HOKKAIDO_MONTHLY_REPROCESS_FROM
            and int(previous_status.get("parserVersion") or 0) < HOKKAIDO_MONTHLY_PARSER_VERSION
        )
        if not force and previous_status.get("status") == "ok" and not hokkaido_reprocess:
            continue
        first = max(start, date(int(month[:4]), int(month[4:]), 1))
        last_day = (date(first.year, first.month, 28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        last = min(end, last_day)
        candidates = monthly_url_candidates(area, month, links)
        downloaded = False
        errors = []
        for url in candidates:
            try:
                raw = download_bytes(url, MONTHLY_PAGES[area])
                if zipfile.is_zipfile(__import__("io").BytesIO(raw)):
                    rows = parse_zip_archive(area, raw, url, first, last, fetched_at)
                else:
                    body = official.decode_csv(raw)
                    rows = native_rows_from_csv(area, body, url, first, last, fetched_at)
                if not rows:
                    raise RuntimeError("対象月の需要実績レコードが0件です")
                merge_native_rows(rows, month_cache)
                index["monthlyStatus"][area][month] = {
                    "status": "ok", "rows": len(rows), "source": url, "fetchedAt": fetched_at,
                    **({"parserVersion": HOKKAIDO_MONTHLY_PARSER_VERSION} if area == "北海道" else {}),
                }
                print(f"[MONTH] {area} {month}: {len(rows)} rows via {url}" +
                      (f" / parser v{HOKKAIDO_MONTHLY_PARSER_VERSION}" if area == "北海道" else ""))
                successes += 1
                downloaded = True
                break
            except Exception as exc:
                errors.append(f"{url}: {type(exc).__name__}: {exc}")
        if not downloaded:
            if previous_status.get("status") == "ok":
                # Keep last good source rows and retry this parser version later.
                retained = dict(previous_status)
                retained["lastRefreshAttemptAt"] = fetched_at
                retained["lastRefreshErrors"] = errors[:4]
                index["monthlyStatus"][area][month] = retained
                print(f"[REFRESH-MISS] {area} {month}: previous official rows retained; parser v" +
                      f"{HOKKAIDO_MONTHLY_PARSER_VERSION} remains pending / " + " / ".join(errors[:2]))
            else:
                index["monthlyStatus"][area][month] = {
                    "status": "error", "attemptedAt": fetched_at, "errors": errors[:4],
                }
                print(f"[MISS] {area} {month}: " + " / ".join(errors[:3]))
            failures += 1
    return successes, failures

def find_chubu_annual_link(year: int, links: list[tuple[str, str]]) -> str | None:
    """Select a fiscal-year area-demand actual archive in either ZIP or CSV format."""
    candidates = []
    year_token = f"{year}年度"
    for href, label in links:
        text = href + " " + label
        if year_token not in text:
            continue
        path = href.split("?", 1)[0].lower()
        if path.endswith(".zip") or re.search(r"\bzip\b", label, re.I):
            # Chubu's recent annual actuals are published as ZIP; keep these first
            # when a year exposes both a ZIP and a CSV variant.
            extension_rank = 0
        elif path.endswith(".csv") or re.search(r"\bcsv\b", label, re.I):
            extension_rank = 1
        else:
            continue
        candidates.append((0 if year_token in label else 1, extension_rank, href))
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2] if candidates else None


def download_chubu_archives(months: list[str], index: dict, month_cache: dict[str, dict],
                            start: date, end: date, fetched_at: str, force: bool) -> tuple[int, int]:
    try:
        links = page_links("中部")
    except Exception as exc:
        print(f"[WARN] 中部: archive page inspection failed: {exc}")
        links = []
    print("[DISCOVER-LINK] 中部: candidate archive URLs")
    for href, label in links[:100]:
        if re.search(r"2025|2026|zip|実績|エリア需給", href + " " + label, re.I):
            print(f"[DISCOVER-LINK] {label[:100]} | {href}")
    years = sorted({fiscal_year(date(int(m[:4]), int(m[4:]), 1)) for m in months})
    success = failures = 0
    if "中部" in MONTHLY_TEMPLATES and not any(find_chubu_annual_link(year, links) for year in years):
        print("[INFO] 中部: 年度リンクが検出できないため公式月別CSVテンプレートに切替")
        return 0, 0
    for year in years:
        key = str(year)
        if not force and index["monthlyStatus"]["中部"].get(key, {}).get("status") == "ok":
            continue
        url = find_chubu_annual_link(year, links)
        if not url:
            index["monthlyStatus"]["中部"][key] = {
                "status": "error", "attemptedAt": fetched_at,
                "errors": [f"{year}年度の公式CSV/ZIPリンクを検出できませんでした"],
            }
            print(f"[MISS] 中部 {year}年度: official CSV/ZIP link not found")
            failures += 1
            continue
        try:
            body = download_bytes(url, MONTHLY_PAGES["中部"])
            fy_start = date(year, 4, 1)
            fy_end = date(year + 1, 3, 31)
            archive_start, archive_end = max(start, fy_start), min(end, fy_end)
            if zipfile.is_zipfile(__import__("io").BytesIO(body)):
                rows = parse_zip_archive("中部", body, url, archive_start, archive_end, fetched_at)
            else:
                # The official page publishes older fiscal years as CSV and newer
                # years as ZIP. Parse both through the same measured-demand parser.
                csv_body = official.decode_csv(body)
                if csv_body.lstrip().startswith("<!DOCTYPE html") or "<html" in csv_body[:500].lower():
                    raise RuntimeError("公式CSV/ZIPではなくHTMLが返されました")
                rows = native_rows_from_csv("中部", csv_body, url, archive_start, archive_end, fetched_at)
                if not rows:
                    raise RuntimeError("年度CSVに対象期間の有効な需要実績がありません")
            merge_native_rows(rows, month_cache)
            month_counts: dict[str, int] = {}
            for row in rows:
                month_key = str(row["ts"][:7]).replace("-", "")
                month_counts[month_key] = month_counts.get(month_key, 0) + 1
            for month_key, row_count in month_counts.items():
                index["monthlyStatus"]["中部"][month_key] = {
                    "status": "ok", "rows": row_count, "source": url, "fetchedAt": fetched_at,
                }
            index["monthlyStatus"]["中部"][key] = {
                "status": "ok", "rows": len(rows), "source": url, "fetchedAt": fetched_at,
            }
            print(f"[ARCHIVE] 中部 {year}年度: {len(rows)} rows via {url}")
            success += 1
        except Exception as exc:
            index["monthlyStatus"]["中部"][key] = {
                "status": "error", "attemptedAt": fetched_at,
                "errors": [f"{type(exc).__name__}: {exc}"],
            }
            print(f"[MISS] 中部 {year}年度: {exc}")
            failures += 1
    return success, failures


def download_tohoku_archives(index: dict, month_cache: dict[str, dict],
                             fetched_at: str, force: bool) -> tuple[int, int]:
    """Import the official 2016-04..2024-01 Tohoku quarterly area-demand CSVs."""
    successes = failures = 0
    for year, quarter, first, last in tohoku_quarter_periods():
        archive_key = f"archive_{year}Q{quarter}"
        previous = index["monthlyStatus"]["東北"].get(archive_key, {})
        if not force and previous.get("status") == "ok" and int(previous.get("rows") or 0) > 0:
            continue
        url = (
            "https://setsuden.nw.tohoku-epco.co.jp/common/demand/"
            f"juyo_{year}_tohoku_{quarter}Q.csv"
        )
        try:
            raw = download_bytes(url, TOHOKU_ARCHIVE_PAGE)
            body = official.decode_csv(raw)
            if body.lstrip().startswith("<!DOCTYPE html") or "<html" in body[:500].lower():
                raise RuntimeError("公式CSVではなくHTMLが返されました")
            rows = native_rows_from_csv("東北", body, url, first, last, fetched_at)
            if not rows:
                raise RuntimeError("対象期間に有効な30分需要実績がありません")
            bad_intervals = sorted({
                int(row.get("nativeIntervalMinutes") or 0)
                for row in rows if int(row.get("nativeIntervalMinutes") or 0) != 30
            })
            if bad_intervals:
                raise RuntimeError(f"30分値以外の観測間隔を検出しました: {bad_intervals}")
            merge_native_rows(rows, month_cache)
            month_counts: dict[str, int] = {}
            for row in rows:
                month_key = str(row["ts"][:7]).replace("-", "")
                month_counts[month_key] = month_counts.get(month_key, 0) + 1
            for month_key, row_count in month_counts.items():
                index["monthlyStatus"]["東北"][month_key] = {
                    "status": "ok", "rows": row_count, "source": url,
                    "fetchedAt": fetched_at, "archive": archive_key,
                }
            index["monthlyStatus"]["東北"][archive_key] = {
                "status": "ok", "rows": len(rows), "source": url,
                "from": first.isoformat(), "to": last.isoformat(),
                "fetchedAt": fetched_at, "nativeIntervalMinutes": 30,
            }
            print(f"[ARCHIVE] 東北 {year}年度 Q{quarter} {first}..{last}: "
                  f"{len(rows)} rows via {url}")
            successes += 1
        except Exception as exc:
            index["monthlyStatus"]["東北"][archive_key] = {
                "status": "error", "rows": 0, "source": url,
                "from": first.isoformat(), "to": last.isoformat(),
                "attemptedAt": fetched_at,
                "errors": [f"{type(exc).__name__}: {exc}"[:700]],
            }
            print(f"[MISS] 東北 {year}年度 Q{quarter}: {type(exc).__name__}: {exc}")
            failures += 1
    return successes, failures


def hokkaido_quarter_periods(start: date, end: date):
    """Yield the quarter ranges used by Hokkaido's official historical ZIP archive."""
    month = ((start.month - 1) // 3) * 3 + 1
    cursor = date(start.year, month, 1)
    while cursor <= end:
        last_month = cursor.month + 2
        next_month = date(cursor.year + (1 if last_month == 12 else 0), 1 if last_month == 12 else last_month + 1, 1)
        quarter_end = next_month - timedelta(days=1)
        yield cursor, quarter_end, f"{cursor:%Y%m}-{last_month:02d}"
        cursor = next_month


def find_hokkaido_quarter_link(year: int, first_month: int, last_month: int,
                                links: list[tuple[str, str]]) -> str | None:
    """Find an exact quarter ZIP advertised on Hokkaido's official download page."""
    file_token = f"{year}{first_month:02d}-{last_month:02d}"
    label_pattern = re.compile(
        rf"{year}年\s*0?{first_month}月\s*[～〜~\-－].*?0?{last_month}月"
    )
    for href, label in links:
        if not href.lower().split("?", 1)[0].endswith(".zip"):
            continue
        if file_token in href or label_pattern.search(label):
            return href
    return None


def download_hokkaido_archives(start: date, end: date, index: dict,
                                month_cache: dict[str, dict], fetched_at: str,
                                force: bool) -> tuple[int, int]:
    """Import Hokkaido's quarter ZIPs; keep missing quarters explicitly missing."""
    try:
        links = page_links("北海道", HOKKAIDO_QUARTER_PAGE)
    except Exception as exc:
        print(f"[WARN] 北海道: archive page inspection failed: {exc}")
        links = []
    print(f"[DISCOVER] 北海道: {len(links)} official quarterly archive links")
    successes = failures = 0
    for first, last, key in hokkaido_quarter_periods(start, end):
        if not force and index["monthlyStatus"]["北海道"].get(key, {}).get("status") == "ok":
            continue
        url = find_hokkaido_quarter_link(first.year, first.month, last.month, links)
        if not url:
            index["monthlyStatus"]["北海道"][key] = {
                "status": "error", "attemptedAt": fetched_at,
                "errors": [f"{key} の北海道公式四半期ZIPリンクを検出できませんでした"],
            }
            print(f"[MISS] 北海道 {key}: official quarterly ZIP link not found")
            failures += 1
            continue
        try:
            body = download_bytes(url, HOKKAIDO_QUARTER_PAGE)
            rows = parse_zip_archive("北海道", body, url, max(start, first), min(end, last), fetched_at)
            merge_native_rows(rows, month_cache)
            month_counts: dict[str, int] = {}
            for row in rows:
                month_key = str(row["ts"][:7]).replace("-", "")
                month_counts[month_key] = month_counts.get(month_key, 0) + 1
            for month_key, row_count in month_counts.items():
                index["monthlyStatus"]["北海道"][month_key] = {
                    "status": "ok", "rows": row_count, "source": url, "fetchedAt": fetched_at,
                }
            index["monthlyStatus"]["北海道"][key] = {
                "status": "ok", "rows": len(rows), "source": url, "fetchedAt": fetched_at,
            }
            print(f"[ZIP] 北海道 {key}: {len(rows)} native rows via {url}")
            successes += 1
        except Exception as exc:
            index["monthlyStatus"]["北海道"][key] = {
                "status": "error", "attemptedAt": fetched_at,
                "errors": [f"{type(exc).__name__}: {exc}"],
            }
            print(f"[MISS] 北海道 {key}: {type(exc).__name__}: {exc}")
            failures += 1
    return successes, failures


def fetch_one_day(area: str, day: date, fetched_at: str,
                  url_override: str | None = None) -> tuple[str, list[dict], str | None]:
    template = DAILY_TEMPLATES.get(area) or DAILY_FALLBACKS.get(area)
    if not template and not url_override:
        return "unsupported", [], None
    url = url_override or template.format(date=day.strftime("%Y%m%d"))
    if area == "九州" and url_override is None:
        # The official daily history link carries a cache-buster timestamp.
        url += "?a=" + datetime.now(JST).strftime("%Y%m%d%H%M%S")
    referer = official.OFFICIAL_SOURCES[area]["page"]
    if area == "九州":
        referer = f"https://www.kyuden.co.jp/td_power_usages/jukyuHistory_{day:%Y%m}.html"
    try:
        body = download_daily_source(url, referer)
        if area == "九州":
            # This URL was selected from the official history table's 実績 column.
            # The parser still checks DATE/time/demand headers and unit semantics.
            rows = kyushu_actual_rows_from_csv(body, url, day, fetched_at)
        else:
            rows = native_rows_from_csv(area, body, url, day, day, fetched_at)
        if not rows:
            return "empty", [], url
        return "ok", rows, url
    except HTTPError as exc:
        return ("not-found" if exc.code == 404 else "error"), [], url
    except Exception as exc:
        print(f"[DAY-ERROR] {area} {day}: {type(exc).__name__}: {exc}")
        return "error", [], url

def kyushu_actual_urls_from_html(html: str, source_page: str,
                                wanted_days: set[str] | None = None) -> dict[str, str]:
    """Select only the second (実績) CSV column from Kyushu's three-column history table."""
    urls: dict[str, str] = {}
    for row_html in re.findall(r"<tr\b[^>]*>(.*?)</tr\s*>", html, re.I | re.S):
        row_text = re.sub(r"<[^>]+>", " ", row_html)
        row_text = re.sub(r"\s+", " ", row_text).strip()
        date_match = re.search(r"(20\d{2})年\s*0?(\d{1,2})月\s*0?(\d{1,2})日", row_text)
        if not date_match:
            continue
        try:
            day = date(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3)))
        except ValueError:
            continue
        key = day.strftime("%Y%m%d")
        if wanted_days is not None and key not in wanted_days:
            continue

        cells = re.findall(r"<t[dh]\b[^>]*>(.*?)</t[dh]\s*>", row_html, re.I | re.S)
        # The official table columns are date, forecast, actual, BG plan.
        # Never substitute the first or third download column for actuals.
        actual_cell = cells[2] if len(cells) >= 3 else ""
        hrefs = re.findall(
            r"""(?:href|data-href|data-url|data-file|data-download|data-link)\s*=\s*["']([^"']+)["']""",
            actual_cell,
            re.I,
        )
        # Some official page revisions use an onclick-driven download button
        # instead of a normal href. Extract URLs only from the actual-demand
        # cell so forecast and BG-plan downloads can never be substituted.
        for _quote, handler in re.findall(r"""onclick\s*=\s*(["'])(.*?)\1""", actual_cell, re.I | re.S):
            hrefs.extend(re.findall(
                r"""["']((?:https?://|/|\.{1,2}/)[^"']+\.csv(?:\?[^"']*)?)["']""",
                handler,
                re.I,
            ))
            hrefs.extend(re.findall(
                r"""(22110_TSO9_0_\d{8}\.csv(?:\?[^"']*)?)""",
                handler,
                re.I,
            ))
        if not hrefs:
            continue
        href = urljoin(source_page, hrefs[0].replace("&amp;", "&").replace("\\/", "/"))
        if not href.lower().split("?", 1)[0].endswith(".csv"):
            continue
        if not href.lower().startswith("https://www.kyuden.co.jp/"):
            continue
        urls[key] = href
    return urls


def discover_kyushu_daily_urls(days: list[date]) -> dict[str, str]:
    """Read Kyushu's dated official history table and select its labelled actual CSV column."""
    base = "https://www.kyuden.co.jp/td_power_usages/"
    months = sorted({day.strftime("%Y%m") for day in days})
    wanted_days = {day.strftime("%Y%m%d") for day in days}
    urls: dict[str, str] = {}

    for month in months:
        page = f"{base}jukyuHistory_{month}.html?a=" + datetime.now(JST).strftime("%Y%m%d%H%M%S")
        try:
            html = official.download_page(page)
        except Exception as exc:
            print(f"[WARN] 九州 {month}: history page discovery failed: {exc}")
            continue

        month_urls = kyushu_actual_urls_from_html(html, page, wanted_days)
        urls.update(month_urls)

        # Some revisions load the history table from a same-origin script.
        # Parse embedded markup with the exact same actual-column selector.
        if not month_urls:
            script_urls = re.findall(
                r"""<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""",
                html, re.I
            )
            for script_url in script_urls:
                absolute = urljoin(page, script_url.replace("&amp;", "&"))
                if not re.search(r"(?:jukyu|demand|data|common)", absolute, re.I):
                    continue
                try:
                    script_text = official.download_page(absolute)
                except Exception:
                    continue
                urls.update(kyushu_actual_urls_from_html(script_text, absolute, wanted_days))
        count = sum(1 for key in urls if key.startswith(month))
        print(f"[DISCOVER] 九州 {month}: {count} official actual daily links")
    return urls

def backfill_daily_areas(days: list[date], index: dict, month_cache: dict[str, dict],
                         fetched_at: str, force: bool, max_days: int) -> tuple[int, int]:
    successes = failures = 0
    daily_areas = list(DAILY_TEMPLATES) + list(DAILY_FALLBACKS)
    kyushu_urls = discover_kyushu_daily_urls(days) if "九州" in daily_areas else {}
    for area in daily_areas:
        # Prioritize the most recent observations first so each area can
        # satisfy the rolling backtest's recent-14-day coverage gate early.
        # The persisted day-level index then continues backward on later runs.
        needed = [
            day for day in reversed(days)
            if force or index["dailyStatus"][area].get(day.isoformat(), {}).get("status") not in (
                ("ok", "not-found", "empty") if area != "九州" else ("ok", "empty")
            )
        ][:max_days]
        if not needed:
            continue
        print(f"[DAILY] {area}: {len(needed)} days queued")
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            futures = {
                pool.submit(
                    fetch_one_day, area, day, fetched_at,
                    kyushu_urls.get(day.strftime("%Y%m%d")) if area == "九州" else None
                ): day
                for day in needed
            }
            for future in concurrent.futures.as_completed(futures):
                day = futures[future]
                try:
                    status, rows, url = future.result()
                except Exception as exc:
                    status, rows, url = "error", [], None
                    print(f"[DAY-ERROR] {area} {day}: {exc}")
                index["dailyStatus"][area][day.isoformat()] = {
                    "status": status, "rows": len(rows), "source": url, "checkedAt": fetched_at,
                }
                if rows:
                    merge_native_rows(rows, month_cache)
                    successes += 1
                elif status == "error":
                    failures += 1
        print(f"[DAILY] {area}: success={sum(1 for day in needed if index['dailyStatus'][area].get(day.isoformat(),{}).get('status')=='ok')} / checked={len(needed)}")
    return successes, failures

def build_hourly_records(native_records: list[dict]) -> dict[str, list[dict]]:
    best: dict[tuple[str, str], dict] = {}
    for row in native_records:
        area, stamp_text = row.get("area"), str(row.get("ts") or "")
        demand = finite(row.get("demand"))
        interval = row.get("nativeIntervalMinutes")
        if area not in AREAS or demand is None or demand <= 0 or not isinstance(interval, int):
            continue
        if interval not in (5, 30, 60) or len(stamp_text) != 16:
            continue
        if row.get("qualityStatus") == "quarantined":
            continue
        key = (area, stamp_text)
        previous = best.get(key)
        if previous is None or interval < int(previous["nativeIntervalMinutes"]) or (
            interval == int(previous["nativeIntervalMinutes"])
            and str(row.get("fetchedAt") or "") >= str(previous.get("fetchedAt") or "")
        ):
            best[key] = row
    buckets: dict[tuple[str, datetime], list[dict]] = defaultdict(list)
    for row in best.values():
        try:
            stamp = datetime.strptime(row["ts"], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        buckets[(row["area"], stamp.replace(minute=0))].append(row)
    output: dict[str, list[dict]] = defaultdict(list)
    for (area, hour), rows in buckets.items():
        # Treat each source record as an interval [start, start + native minutes).
        # Prefer the finest available resolution and never double-count overlaps
        # such as a 60-minute record alongside two 30-minute records.
        selected: list[dict] = []
        occupied_until: datetime | None = None
        for row in sorted(rows, key=lambda item: (
            int(item["nativeIntervalMinutes"]), str(item["ts"])
        )):
            stamp = datetime.strptime(row["ts"], "%Y-%m-%d %H:%M")
            interval = int(row["nativeIntervalMinutes"])
            if occupied_until is not None and stamp < occupied_until:
                continue
            selected.append(row)
            occupied_until = stamp + timedelta(minutes=interval)
        coverage = sum(int(row["nativeIntervalMinutes"]) for row in selected)
        if coverage < 45:
            continue
        weighted = sum(float(row["demand"]) * int(row["nativeIntervalMinutes"]) for row in selected)
        value = weighted / coverage
        intervals = sorted({int(row["nativeIntervalMinutes"]) for row in selected})
        output[hour.strftime("%Y%m")].append({
            "area": area, "time": hour.strftime("%Y-%m-%dT%H:%M"),
            "demand": round(value, 3), "sourceSamples": len(selected),
            "coverageMinutes": min(60, coverage),
            "nativeIntervals": intervals, "source": "TSO official historical archive",
        })
    for month in output:
        output[month].sort(key=lambda row: (row["time"], row["area"]))
    return output

def rebuild_model_history(now_text: str) -> tuple[int, int]:
    all_native = []
    for path in sorted(NATIVE_DIR.glob("*.json.gz")):
        payload = load_gzip_json(path, {})
        rows = payload.get("records", []) if isinstance(payload, dict) else []
        if isinstance(rows, list):
            changed = False
            normalized = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                changed = normalize_native_row(row) or changed
                normalized.append(row)
            if changed:
                payload["records"] = normalized
                payload["updatedAt"] = now_text
                write_gzip_atomic(path, payload)
            all_native.extend(normalized)
    incoming = build_hourly_records(all_native)
    # The native official archive is the source of truth. Rebuild rather than
    # merge each month so quarantined/corrected native rows cannot persist as
    # stale hourly values in the model archive.
    written_months = total_rows = 0
    for stale_path in MODEL_DIR.glob("*.json.gz"):
        if stale_path.stem not in incoming:
            stale_path.unlink(missing_ok=True)
    for month, new_rows in incoming.items():
        path = MODEL_DIR / f"{month}.json.gz"
        old_payload = load_gzip_json(path, {}) if path.exists() else {}
        old_rows = old_payload.get("records", []) if isinstance(old_payload, dict) else []
        ordered = sorted(new_rows, key=lambda row: (row["time"], row["area"]))
        payload = {
            "schemaVersion": 1, "month": month, "updatedAt": now_text,
            "unit": "万kW", "records": ordered,
        }
        # Rewrite metadata-only legacy archives as well as changed rows.
        # Some 2016-era monthly files already contain correct hourly records and
        # month names but lack schemaVersion/unit; comparing records alone leaves
        # these old files permanently incompatible with strict read-only checks.
        metadata_outdated = (
            old_payload.get("schemaVersion") != 1
            or old_payload.get("month") != month
            or old_payload.get("unit") != "万kW"
        )
        if ordered != old_rows or metadata_outdated:
            write_gzip_atomic(path, payload)
            written_months += 1
        total_rows += len(ordered)
    return written_months, total_rows

def refresh_coverage(index: dict, start: date, end: date, updated_at: str) -> None:
    by_area: dict[str, dict] = {
        area: {"dates": set(), "intervals": defaultdict(int), "rows": 0, "quarantinedRows": 0,
               "first": None, "last": None, "values": []}
        for area in AREAS
    }
    for path in sorted(NATIVE_DIR.glob("*.json.gz")):
        payload = load_gzip_json(path, {})
        rows = payload.get("records", []) if isinstance(payload, dict) else []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("area") not in by_area:
                continue
            try:
                stamp = datetime.strptime(str(row.get("ts")), "%Y-%m-%d %H:%M")
            except ValueError:
                continue
            area_start = (
                HOKKAIDO_ARCHIVE_START if row["area"] == "北海道"
                else TOHOKU_ARCHIVE_START if row["area"] == "東北"
                else start
            )
            if not (area_start <= stamp.date() <= end):
                continue
            item = by_area[row["area"]]
            if row.get("qualityStatus") == "quarantined":
                item["quarantinedRows"] += 1
                continue
            item["rows"] += 1
            demand_value = finite(row.get("demand"))
            if demand_value is not None:
                item["values"].append(demand_value)
            item["dates"].add(stamp.date().isoformat())
            interval = str(row.get("measurementInterval") or "unknown")
            item["intervals"][interval] += 1
            item["first"] = min(item["first"], stamp.date().isoformat()) if item["first"] else stamp.date().isoformat()
            item["last"] = max(item["last"], stamp.date().isoformat()) if item["last"] else stamp.date().isoformat()
    for area, item in by_area.items():
        area_start = (
            HOKKAIDO_ARCHIVE_START if area == "北海道"
            else TOHOKU_ARCHIVE_START if area == "東北"
            else start
        )
        target_days = (end - area_start).days + 1
        index["areas"][area] = {
            "daysWithActuals": len(item["dates"]), "rows": item["rows"],
            "quarantinedRows": item["quarantinedRows"],
            "firstDate": item["first"], "lastDate": item["last"],
            "intervals": dict(item["intervals"]),
            "valueMin": round(min(item["values"]), 3) if item["values"] else None,
            "valueMedian": round(statistics.median(item["values"]), 3) if item["values"] else None,
            "valueMax": round(max(item["values"]), 3) if item["values"] else None,
            "targetDays": target_days,
            "coveragePercent": round(len(item["dates"]) / max(1, target_days) * 100, 2),
        }
    index["updatedAt"] = updated_at
    index["period"] = {
        "start": min(start, HOKKAIDO_ARCHIVE_START, TOHOKU_ARCHIVE_START).isoformat(),
        "end": end.isoformat(),
    }

def run_backfill(args: argparse.Namespace) -> int:
    start = date.fromisoformat(args.start_date)
    end = date.fromisoformat(args.end_date) if args.end_date else datetime.now(JST).date() - timedelta(days=1)
    if start < START_DATE:
        raise SystemExit(f"開始日は {START_DATE.isoformat()} 以降にしてください")
    if end < start:
        raise SystemExit("終了日が開始日より前です")
    fetched_at = datetime.now(JST).isoformat(timespec="seconds")
    index = read_index()
    month_cache: dict[str, dict] = {}
    months = month_keys(start, end)
    days = date_range(start, end)
    force = bool(args.force_refresh)

    # Prefer the providers' bulk archives for Hokkaido and Chubu. These
    # dedicated ZIP importers must run before the monthly CSV fallback; the
    # month-level success markers below prevent duplicate downloads.
    monthly_success = monthly_failures = 0
    tohoku_success, tohoku_failures = download_tohoku_archives(
        index, month_cache, fetched_at, force
    )
    monthly_success += tohoku_success
    monthly_failures += tohoku_failures
    # Hokkaido's official quarter-ZIP page currently lists archives from
    # 2022-04. Keep the request range aligned to the actually published source.
    hokkaido_archive_start = HOKKAIDO_ARCHIVE_START
    hokkaido_archive_end = min(end, date(2025, 3, 31))
    # Remove stale "not found" markers from earlier periods that the official
    # download page does not publish; they are not failed data requests.
    for key in list(index["monthlyStatus"]["北海道"]):
        if re.fullmatch(r"\d{6}-\d{2}", key) and key < "202204-06":
            index["monthlyStatus"]["北海道"].pop(key, None)
    if hokkaido_archive_start <= hokkaido_archive_end:
        success, failures = download_hokkaido_archives(
            hokkaido_archive_start, hokkaido_archive_end, index, month_cache, fetched_at, force
        )
        monthly_success += success
        monthly_failures += failures
    success, failures = download_chubu_archives(
        months, index, month_cache, start, end, fetched_at, force
    )
    monthly_success += success
    monthly_failures += failures

    # Keep monthly CSV sources for Tokyo, Kansai, Chugoku, Shikoku, and use
    # them as a gap-filling fallback for months missing from Hokkaido/Chubu ZIPs.
    # TEPCO's official monthly area-demand archive starts in Feb 2024. Fetch this
    # additional period for Tokyo only; other providers retain the caller's range.
    for area in ("北海道", "東京", "中部", "関西", "中国", "四国"):
        area_start = start
        area_months = months
        if area == "東京" and not force:
            area_start = min(start, TOKYO_EXTRA_MONTHLY_START)
            area_months = month_keys(area_start, end)
        success, failures = download_monthly_area(
            area, area_months, index, month_cache, area_start, end, fetched_at, force
        )
        monthly_success += success
        monthly_failures += failures

    daily_success, daily_failures = backfill_daily_areas(
        days, index, month_cache, fetched_at, force, max(1, args.max_days)
    )

    native_rows = save_native_months(month_cache, fetched_at)
    model_months, model_rows = rebuild_model_history(fetched_at)
    refresh_coverage(index, start, end, fetched_at)
    index["lastRun"] = {
        "fetchedAt": fetched_at, "monthlyArchivesSucceeded": monthly_success,
        "monthlyArchiveFailures": monthly_failures, "dailyDaysSucceeded": daily_success,
        "dailyFailures": daily_failures, "nativeRows": native_rows,
        "modelMonthsWritten": model_months, "modelRows": model_rows,
    }
    write_json_atomic(INDEX_PATH, index)
    print(
        "[SUMMARY] official native demand: "
        f"{sum(v['rows'] for v in index['areas'].values())} rows / "
        f"{sum(v['daysWithActuals'] for v in index['areas'].values())} area-days / "
        f"monthly {monthly_success} success ({monthly_failures} failures) / "
        f"daily {daily_success} success ({daily_failures} failures) / "
        f"model history {model_rows} hourly rows"
    )
    for area in AREAS:
        item = index["areas"][area]
        print(f"[AREA] {area}: {item['daysWithActuals']}/{item['targetDays']} days "
              f"({item['coveragePercent']}%) rows={item['rows']} intervals={item['intervals']}")
    # Individual providers may temporarily block downloads. Preserve the
    # successful areas and let the scheduled rerun retry unresolved months.
    return 0

def self_test() -> None:
    global NATIVE_DIR, MODEL_DIR
    tohoku_periods = list(tohoku_quarter_periods())
    assert len(tohoku_periods) == 32
    assert tohoku_periods[0] == (2016, 1, date(2016, 4, 1), date(2016, 6, 30))
    assert tohoku_periods[-1] == (2023, 4, date(2024, 1, 1), date(2024, 1, 31))
    assert sum((period_end - period_start).days + 1
               for _year, _quarter, period_start, period_end in tohoku_periods) == 2862
    # Chubu's older official annual archives are CSV; newer ones are ZIP.
    chubu_csv_url = "https://example.invalid/chubu_2019.csv"
    chubu_zip_url = "https://example.invalid/chubu_2019.zip"
    assert find_chubu_annual_link(2019, [(chubu_csv_url, "2019年度 CSV")]) == chubu_csv_url
    assert find_chubu_annual_link(2025, [(chubu_zip_url, "2025年度 ZIP")]) == chubu_zip_url
    assert find_chubu_annual_link(2023, [
        (chubu_csv_url, "2023年度 CSV"), (chubu_zip_url, "2023年度 ZIP")
    ]) == chubu_zip_url
    chubu_csv = (
        "DATE,TIME,当日実績(30分値)(万kW)\n"
        "2019/04/01,00:00,230\n"
        "2019/04/01,00:30,235\n"
    )
    chubu_rows = native_rows_from_csv(
        "中部", chubu_csv, chubu_csv_url, date(2019, 4, 1), date(2019, 4, 1),
        "2019-04-02T00:00:00+09:00"
    )
    assert len(chubu_rows) == 2 and chubu_rows[0]["demand"] == 230.0
    tohoku_url = "https://setsuden.nw.tohoku-epco.co.jp/common/demand/juyo_2016_tohoku_1Q.csv"
    tohoku_csv = (
        "DATE,TIME,当日実績(30分値)(万kW)\n"
        "2016/04/01,00:00,820\n"
        "2016/04/01,00:30,815\n"
    )
    tohoku_rows = native_rows_from_csv(
        "東北", tohoku_csv, tohoku_url, date(2016, 4, 1), date(2016, 4, 1),
        "2026-12-30T00:00:00+09:00"
    )
    assert len(tohoku_rows) == 2
    assert all(row["nativeIntervalMinutes"] == 30 for row in tohoku_rows)
    assert all(row["measurementInterval"] == "30分値" for row in tohoku_rows)
    assert all(row["demand"] in (820.0, 815.0) for row in tohoku_rows)
    samples = [
        {"area": "東京", "ts": "2025-04-01 00:00", "demand": 100.0,
         "nativeIntervalMinutes": 30, "measurementInterval": "30分値", "fetchedAt": "a"},
        {"area": "東京", "ts": "2025-04-01 00:30", "demand": 120.0,
         "nativeIntervalMinutes": 30, "measurementInterval": "30分値", "fetchedAt": "a"},
        {"area": "東京", "ts": "2025-04-01 01:00", "demand": 130.0,
         "nativeIntervalMinutes": 30, "measurementInterval": "30分値", "fetchedAt": "a"},
        {"area": "東京", "ts": "2025-04-01 01:30", "demand": 150.0,
         "nativeIntervalMinutes": 30, "measurementInterval": "30分値", "fetchedAt": "a"},
    ]
    hourly = build_hourly_records(samples)
    assert len(hourly["202504"]) == 2
    assert hourly["202504"][0]["demand"] == 110.0
    assert hourly["202504"][0]["coverageMinutes"] == 60
    assert hourly["202504"][1]["demand"] == 140.0
    # A single half-hour value is not silently promoted to a complete hourly value.
    assert build_hourly_records(samples[:1]) == {}
    five = []
    for minute in range(0, 60, 5):
        five.append({
            "area": "北海道", "ts": f"2025-04-02 {minute // 60:02d}:{minute % 60:02d}",
            "demand": 50.0 + minute / 10, "nativeIntervalMinutes": 5,
            "measurementInterval": "5分値", "fetchedAt": "a",
        })
    hourly_five = build_hourly_records(five)
    assert hourly_five["202504"][0]["sourceSamples"] == 12
    assert hourly_five["202504"][0]["coverageMinutes"] == 60
    # Tokyo's added 2024-02 archive start resolves to the official monthly CSV template.
    assert monthly_url_candidates("東京", "202402", []) == [
        "https://www.tepco.co.jp/forecast/html/images/eria_jukyu_202402_03.csv"
    ]
    # Parser conversion and native-interval detection use the same official parser as live data.
    csv_text = (
        "DATE,TIME,当日実績(30分値)(万kW)\n"
        "2025/04/01,00:00,100\n"
        "2025/04/01,00:30,120\n"
    )
    parsed = native_rows_from_csv(
        "北海道", csv_text, "https://example.invalid/test.csv",
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00+09:00"
    )
    assert len(parsed) == 2 and parsed[0]["nativeIntervalMinutes"] == 30
    assert parsed[0]["demand"] == 100.0
    mixed_units_hokkaido = """DATE,TIME,当日実績(5分間隔値)(MW),太陽光発電実績(5分間隔値)(万kW)
2025/04/01,12:00,4500,35
2025/04/01,12:05,4520,36
"""
    mixed_units_rows = native_rows_from_csv(
        "北海道", mixed_units_hokkaido,
        "https://example.invalid/eria_jukyu_202504_01.csv",
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00:00+09:00"
    )
    assert [row["demand"] for row in mixed_units_rows] == [450.0, 452.0]
    assert all(row["defaultSourceUnit"] == "MW" for row in mixed_units_rows)
    assert all(row.get("unitNormalization") == "demand column -> 万kW (x0.1)" for row in mixed_units_rows)
    # Hokkaido's current monthly CSV sometimes omits "MW" from the demand
    # heading. Its official source defaults to MW and publishes 30-minute data.
    hokkaido_monthly_source = (
        "https://www.hepco.co.jp/network/con_service/public_document/"
        "supply_demand_results/csv/eria_jukyu_202504_01.csv"
    )
    hokkaido_monthly_csv = """DATE,TIME,当日実績
2025/04/01,00:00,3450
2025/04/01,00:30,3500
"""
    hokkaido_monthly_rows = native_rows_from_csv(
        "北海道", hokkaido_monthly_csv, hokkaido_monthly_source,
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00:00+09:00"
    )
    assert [row["demand"] for row in hokkaido_monthly_rows] == [345.0, 350.0]
    assert all(row["nativeIntervalMinutes"] == 30 for row in hokkaido_monthly_rows)
    assert all(row["defaultSourceUnit"] == "MW (Hokkaido monthly archive only)" for row in hokkaido_monthly_rows)
    assert all(row.get("unitNormalization") == "demand column -> 万kW (x0.1)" for row in hokkaido_monthly_rows)
    legacy_hokkaido_monthly = {
        "area": "北海道", "source": hokkaido_monthly_source,
        "demand": 3450.0, "defaultSourceUnit": "万kW",
        "nativeIntervalMinutes": 5, "measurementInterval": "5分値",
        "qualityStatus": "quarantined",
        "qualityReason": "hokkaido_actual_exceeds_1000_man_kw",
    }
    assert normalize_native_row(legacy_hokkaido_monthly)
    assert legacy_hokkaido_monthly["demand"] == 345.0
    assert legacy_hokkaido_monthly["nativeIntervalMinutes"] == 30
    assert legacy_hokkaido_monthly["measurementInterval"] == "30分値"
    assert "qualityStatus" not in legacy_hokkaido_monthly
    assert legacy_hokkaido_monthly["unitNormalization"] == "MW_to_万kW_x0.1"
    mixed_interval_csv = """DATE,TIME,当日実績(30分値)(MW),太陽光発電実績(5分間隔値)(万kW)
2025/04/01,12:00,4500,35
"""
    mixed_interval_rows = native_rows_from_csv(
        "北海道", mixed_interval_csv,
        "https://example.invalid/eria_jukyu_202504_01.csv",
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00:00+09:00"
    )
    assert mixed_interval_rows[0]["nativeIntervalMinutes"] == 30
    assert mixed_interval_rows[0]["demand"] == 450.0
    with_newlines = "\r\n".join([
        "DATE,TIME,当日実績(30分値)(万kW)",
        "2025/04/01,00:00,100",
        "2025/04/01,00:30,110",
    ])
    assert len(official.parse_official_csv(with_newlines, "東京", now=as_of_for(date(2025, 4, 1)))) == 2
    kyushu_csv = "\r\n".join([
        "ファイル更新日,ファイル更新時間,対象年月日",
        "20250402,0:20:00,20250401",
        "DATE,時間コマ,時間帯_自,時間帯_至,エリア総需要量(kW),エリア総発電量(kW)",
        "20250401,1,0:00,0:30,8626000,9201000",
        "20250401,2,0:30,1:00,8640000,9205000",
    ])
    kyushu_actual = kyushu_actual_rows_from_csv(
        kyushu_csv,
        "https://www.kyuden.co.jp/td_power_usages/csv/kouhyo/imbalance/22110_TSO9_0_20250401.csv",
        date(2025, 4, 1), "2025-04-02T00:30+09:00"
    )
    assert len(kyushu_actual) == 2
    assert kyushu_actual[0]["demand"] == 862.6
    assert kyushu_actual[0]["nativeIntervalMinutes"] == 30
    assert kyushu_actual[0]["sourceDataUpdated"] == "2025-04-02T00:20:00"
    assert kyushu_actual[0]["defaultSourceUnit"] == "kW (30-minute average)"

    kyushu_kwh_csv = kyushu_csv.replace(
        "エリア総需要量(kW),エリア総発電量(kW)",
        "エリア総需要量(kWh),エリア総発電量(kWh)"
    ).replace("8626000", "4313000").replace("8640000", "4320000")
    kyushu_kwh = kyushu_actual_rows_from_csv(
        kyushu_kwh_csv,
        "https://www.kyuden.co.jp/td_power_usages/csv/kouhyo/imbalance/22110_TSO9_0_20250401.csv",
        date(2025, 4, 1), "2025-04-02T00:30+09:00"
    )
    assert kyushu_kwh[0]["demand"] == 862.6
    assert kyushu_kwh[0]["defaultSourceUnit"] == "kWh per interval"
    legacy_kyushu = {
        "area": "九州", "source": "https://www.kyuden.co.jp/td_power_usages/csv/kouhyo/imbalance/22110_TSO9_0_20250401.csv",
        "nativeIntervalMinutes": 60, "measurementInterval": "1時間値",
    }
    assert normalize_native_row(legacy_kyushu)
    assert legacy_kyushu["nativeIntervalMinutes"] == 30
    assert legacy_kyushu["measurementInterval"] == "30分値"
    kyushu_archive_csv = (
        "DATE,TIME,エリア需要(万kW)\n"
        "2025/04/01,00:00,700\n"
        "2025/04/01,00:30,710\n"
    )
    kyushu_archive = native_rows_from_csv(
        "九州", kyushu_archive_csv,
        "https://www.kyuden.co.jp/td_power_usages/csv/kouhyo/imbalance/22110_TSO9_0_20250401.csv",
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00+09:00"
    )
    assert len(kyushu_archive) == 2
    assert all(row["nativeIntervalMinutes"] == 30 for row in kyushu_archive)
    assert all(row["sourceName"].endswith("過去30分値）") for row in kyushu_archive)
    shikoku_archive = native_rows_from_csv(
        "四国", kyushu_archive_csv,
        "https://www.yonden.co.jp/nw/supply_demand/csv/eria_jukyu_202504_08.csv",
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00+09:00"
    )
    shikoku_archive = native_rows_from_csv(
        "四国", "\r\n".join(["DATE,TIME,エリア需要", "2025/04/01,00:00,2500", "2025/04/01,00:30,2600"]),
        "https://www.yonden.co.jp/nw/supply_demand/csv/eria_jukyu_202504_08.csv",
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00+09:00"
    )
    assert all(row["nativeIntervalMinutes"] == 30 for row in shikoku_archive)
    assert shikoku_archive[0]["demand"] == 250.0
    hokuriku_archive = native_rows_from_csv(
        "北陸", kyushu_archive_csv,
        "https://www.rikuden.co.jp/nw/denki-yoho/csv/juyo_05_20250401.csv",
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00+09:00"
    )
    assert all(row["nativeIntervalMinutes"] == 30 for row in hokuriku_archive)
    # Hokkaido's legacy ZIP actual CSV uses 30-minute interval energy (kWh),
    # not the modern "当日実績" columns used by the generic parser.
    hokkaido_actual_csv = "\r\n".join([
        "ファイル更新日,ファイル更新時間,対象年月日",
        "20250328,23:41:25,20250327",
        "日付,時間コマ,時間帯_自,時間帯_至,エリア総需要量(kWh),エリア総発電量(kWh),エリア風力・太陽光発電量(kWh)",
        "20250327,1,0:00,0:30,1672000,1691400,40000",
        "20250327,2,0:30,1:00,1647000,1701500,24000",
    ])
    hokkaido_actual = hokkaido_actual_rows_from_csv(
        hokkaido_actual_csv,
        "https://example.invalid/20250327_hokkaido_jisseki.csv",
        date(2025, 3, 27), date(2025, 3, 27), "2025-04-01T00:00:00+09:00"
    )
    assert len(hokkaido_actual) == 2
    assert hokkaido_actual[0]["demand"] == 334.4
    assert hokkaido_actual[1]["demand"] == 329.4
    assert hokkaido_actual[0]["nativeIntervalMinutes"] == 30
    assert hokkaido_actual[0]["defaultSourceUnit"] == "kWh per interval"

    hokkaido_zip_buffer = __import__("io").BytesIO()
    with zipfile.ZipFile(hokkaido_zip_buffer, "w") as archive:
        archive.writestr("20250327_hokkaido_jisseki.csv", hokkaido_actual_csv)
        archive.writestr("20250327_hokkaido_yosoku.csv", hokkaido_actual_csv)
        archive.writestr("20250327_hokkaido_BGplan.csv", hokkaido_actual_csv)
    hokkaido_zip_rows = parse_zip_archive(
        "北海道", hokkaido_zip_buffer.getvalue(), "https://example.invalid/hokkaido.zip",
        date(2025, 3, 27), date(2025, 3, 27), "2025-04-01T00:00:00+09:00"
    )
    assert len(hokkaido_zip_rows) == 2
    assert all(row["source"].endswith("#20250327_hokkaido_jisseki.csv") for row in hokkaido_zip_rows)

    assert HOKKAIDO_ARCHIVE_START == date(2022, 4, 1)
    # Hokkaido's official archive is published as quarter ZIP files.
    hokkaido_periods = list(hokkaido_quarter_periods(
        date(2025, 4, 1), date(2026, 12, 27)
    ))
    assert hokkaido_periods[0] == (date(2025, 4, 1), date(2025, 6, 30), "202504-06")
    assert hokkaido_periods[1] == (date(2025, 7, 1), date(2025, 9, 30), "202507-09")
    assert hokkaido_periods[-1] == (date(2026, 10, 1), date(2026, 12, 31), "202610-12")
    assert find_hokkaido_quarter_link(
        2025, 4, 6,
        [("https://denkiyoho.hepco.co.jp/area/data/zip/202504-06_hokkaido_jukyu.zip",
          "2025年4月～6月")]
    ) == "https://denkiyoho.hepco.co.jp/area/data/zip/202504-06_hokkaido_jukyu.zip"
    # Daily backfill must prioritize newest records to unlock recent-window validation.
    ordered_days = date_range(date(2025, 4, 1), date(2025, 4, 3))
    assert list(reversed(ordered_days))[0] == date(2025, 4, 3)
    assert MONTHLY_TEMPLATES["北海道"].format(month="202504") == (
        "https://www.hepco.co.jp/network/con_service/public_document/supply_demand_results/csv/eria_jukyu_202504_01.csv"
    )
    assert MONTHLY_PAGES["北海道"] == (
        "https://www.hepco.co.jp/network/con_service/public_document/supply_demand_results/index.html"
    )
    assert month_token_matches("2026年1月 ZIP：72KB", "202601")
    assert MONTHLY_PAGES["中部"] == "https://powergrid.chuden.co.jp/denkiyoho/?cid=t_ma2"
    chubu_monthly_candidates = monthly_url_candidates("中部", "202504", [
        ("https://example.invalid/load_202504.zip", "電力使用状況データ 毎日更新 2025年4月 ZIP"),
        ("https://example.invalid/system_202504.zip", "系統の需給に関する情報 毎日更新 2025年4月 ZIP"),
    ])
    assert chubu_monthly_candidates == [
        "https://example.invalid/load_202504.zip",
        "https://powergrid.chuden.co.jp/denki_yoho_content_data/eria_jukyu_202504_04.csv",
    ]
    assert MONTHLY_TEMPLATES["中部"].format(month="202504") == (
        "https://powergrid.chuden.co.jp/denki_yoho_content_data/eria_jukyu_202504_04.csv"
    )
    chubu_area_source = MONTHLY_TEMPLATES["中部"].format(month="202504")
    chubu_area_csv = (
        "Date and Time,Area Demand (MW)\\n"
        "2025/04/01 00:00,25000\\n"
        "2025/04/01 00:30,24800\\n"
    )
    chubu_area_rows = native_rows_from_csv(
        "中部", chubu_area_csv, chubu_area_source,
        date(2025, 4, 1), date(2025, 4, 1), "2025-04-02T00:00:00+09:00"
    )
    assert len(chubu_area_rows) == 2
    assert [row["demand"] for row in chubu_area_rows] == [2500.0, 2480.0]
    assert all(row["nativeIntervalMinutes"] == 30 for row in chubu_area_rows)
    assert all(row["measurementInterval"] == "30分値" for row in chubu_area_rows)
    chubu_archive_links = [
        ("https://example.invalid/2025-04_system_supply.zip", "2025年4月 ZIP"),
        ("https://example.invalid/2025-area-demand.zip", "2025年度 ZIP"),
    ]
    assert find_chubu_annual_link(2025, chubu_archive_links) == (
        "https://example.invalid/2025-area-demand.zip"
    )
    assert DAILY_TEMPLATES.get("北海道") is None
    assert DAILY_TEMPLATES["九州"].format(date="20250401") == (
        "https://www.kyuden.co.jp/td_power_usages/csv/kouhyo/imbalance/22110_TSO9_0_20250401.csv"
    )
    kyushu_history_html = """
    <table>
      <tr><th>日付</th><th>エリア需給・発電（予測）</th><th>エリア需給・発電（実績）</th><th>エリア需給・発電（BG計画）</th></tr>
      <tr><td>2025年4月1日</td><td><a href="/td_power_usages/csv/forecast_20250401.csv">CSV</a></td>
          <td><a href="/td_power_usages/csv/actual_20250401.csv">CSV</a></td>
          <td><a href="/td_power_usages/csv/bg_20250401.csv">CSV</a></td></tr>
    </table>
    """
    kyushu_actual_links = kyushu_actual_urls_from_html(
        kyushu_history_html,
        "https://www.kyuden.co.jp/td_power_usages/jukyuHistory_202504.html",
        {"20250401"},
    )
    assert kyushu_actual_links == {
        "20250401": "https://www.kyuden.co.jp/td_power_usages/csv/actual_20250401.csv"
    }
    kyushu_onclick_html = """
    <table>
      <tr><th>日付</th><th>予測</th><th>実績</th><th>BG計画</th></tr>
      <tr><td>2025年4月2日</td><td><a href="/csv/forecast.csv">CSV</a></td>
          <td><button onclick="downloadFile('/td_power_usages/csv/kouhyo/imbalance/22110_TSO9_0_20250402.csv')">CSV</button></td>
          <td><a href="/csv/bg.csv">CSV</a></td></tr>
    </table>
    """
    kyushu_onclick_links = kyushu_actual_urls_from_html(
        kyushu_onclick_html,
        "https://www.kyuden.co.jp/td_power_usages/jukyuHistory_202504.html",
        {"20250402"},
    )
    assert kyushu_onclick_links == {
        "20250402": "https://www.kyuden.co.jp/td_power_usages/csv/kouhyo/imbalance/22110_TSO9_0_20250402.csv"
    }
    # Do not double-count a 60-minute row when two finer 30-minute values cover the same hour.
    mixed = [
        {"area": "東京", "ts": "2025-04-03 00:00", "demand": 100.0,
         "nativeIntervalMinutes": 60, "fetchedAt": "a"},
        {"area": "東京", "ts": "2025-04-03 00:00", "demand": 90.0,
         "nativeIntervalMinutes": 30, "fetchedAt": "b"},
        {"area": "東京", "ts": "2025-04-03 00:30", "demand": 110.0,
         "nativeIntervalMinutes": 30, "fetchedAt": "b"},
    ]
    mixed_hour = build_hourly_records(mixed)["202504"][0]
    assert mixed_hour["demand"] == 100.0 and mixed_hour["coverageMinutes"] == 60

    suspicious = {
        "area": "北海道", "ts": "2025-04-02 10:00", "demand": 5107.0,
        "nativeIntervalMinutes": 5, "measurementInterval": "5分値",
        "recordKind": "actual", "source": "self-test",
    }
    assert normalize_native_row(suspicious)
    assert suspicious["qualityStatus"] == "quarantined"
    assert build_hourly_records([suspicious]) == {}
    assert normalize_native_row({"area": "北海道", "demand": 510.7}) is False

    corrected_native_row = {
        "area": "北海道", "ts": "2025-04-02 10:00", "demand": 450.0,
        "nativeIntervalMinutes": 30, "measurementInterval": "30分値",
        "recordKind": "actual", "source": "official corrected source",
        "fetchedAt": "2025-04-03T00:00:00+09:00",
    }
    stale_cache = {"202504": {
        ("北海道", "2025-04-02 10:00"): dict(suspicious, qualityStatus="quarantined")
    }}
    merge_native_rows([corrected_native_row], stale_cache)
    assert stale_cache["202504"][("北海道", "2025-04-02 10:00")]["demand"] == 450.0
    assert "qualityStatus" not in stale_cache["202504"][("北海道", "2025-04-02 10:00")]
    assert stale_cache["202504"][("北海道", "2025-04-02 10:00")]["nativeIntervalMinutes"] == 30

    # Verify that derived hourly rows are written into the isolated official tree.
    original_native_dir, original_model_dir = NATIVE_DIR, MODEL_DIR
    try:
        import tempfile
        with tempfile.TemporaryDirectory() as temp:
            NATIVE_DIR = Path(temp) / "official_demand_history"
            MODEL_DIR = NATIVE_DIR / "hourly"
            NATIVE_DIR.mkdir(parents=True, exist_ok=True)
            # Seed a pre-metadata hourly cache whose records already match the
            # rebuilt rows. The rebuild must still repair month/unit/schema metadata.
            MODEL_DIR.mkdir(parents=True, exist_ok=True)
            legacy_hourly_rows = sorted(
                build_hourly_records(samples)["202504"],
                key=lambda row: (row["time"], row["area"]),
            )
            write_gzip_atomic(MODEL_DIR / "202504.json.gz", {
                "month": "202504", "records": legacy_hourly_rows,
            })
            write_gzip_atomic(NATIVE_DIR / "202504.json.gz", {
                "schemaVersion": 1, "month": "202504", "unit": "万kW",
                "records": samples + [dict(suspicious)],
            })
            months_written, rows_written = rebuild_model_history("2025-04-02T00:00:00+09:00")
            assert months_written == 1 and rows_written == 2
            model_payload = load_gzip_json(MODEL_DIR / "202504.json.gz", {})
            assert model_payload["schemaVersion"] == 1
            assert model_payload["month"] == "202504"
            assert model_payload["unit"] == "万kW"
            assert model_payload.get("records") == legacy_hourly_rows
            assert len(model_payload.get("records", [])) == 2
            assert model_payload["records"][0]["coverageMinutes"] == 60
            native_payload = load_gzip_json(NATIVE_DIR / "202504.json.gz", {})
            flagged = [row for row in native_payload["records"] if row.get("qualityStatus") == "quarantined"]
            assert len(flagged) == 1 and flagged[0]["demand"] == 5107.0
            coverage_index = {"areas": {}}
            refresh_coverage(coverage_index, date(2025, 4, 1), date(2025, 4, 2), "2025-04-02T00:00+09:00")
            assert coverage_index["areas"]["北海道"]["rows"] == 0
            assert coverage_index["areas"]["北海道"]["quarantinedRows"] == 1
    finally:
        NATIVE_DIR, MODEL_DIR = original_native_dir, original_model_dir

    print("[OK] official demand backfill: parser, native intervals, committed hourly model archive, coverage, overlap protection, no interpolation")

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start-date", default=START_DATE.isoformat())
    parser.add_argument("--end-date", default=None)
    parser.add_argument("--max-days", type=int, default=45,
                        help="日別CSVを1エリアあたり何日分進めるか（再開可能）")
    parser.add_argument("--force-refresh", action="store_true")
    parser.add_argument("--rebuild-model-history-only", action="store_true",
                        help="取得済み公式アーカイブのみから需要予測用履歴を再生成する")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    if args.rebuild_model_history_only:
        now_text = datetime.now(JST).isoformat(timespec="seconds")
        months_written, rows_written = rebuild_model_history(now_text)
        print(f"[MODEL-HISTORY] official native archive merged: {months_written} months / {rows_written} hourly rows")
        return 0
    return run_backfill(args)

if __name__ == "__main__":
    raise SystemExit(main())
