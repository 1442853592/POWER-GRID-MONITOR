#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Resumable importer for older official TSO demand actuals (2016 onward).

Imports only archived measured-demand CSVs. It preserves the source URL and
native interval, merges into official_demand_history, and rebuilds hourly
demand_history without filling gaps or mixing plans/forecasts.
"""
from __future__ import annotations

import argparse
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Any

import backfill_official_demand_history as native
import fetch_official_power as official

JST = timezone(timedelta(hours=9))
START = date(2016, 4, 1)
END = date(2024, 3, 31)

TOKYO_PAGE = "https://www.tepco.co.jp/forecast/html/area_jukyu_p-j.html"
TOKYO_ANNUAL_CSV_TEMPLATE = "https://www.tepco.co.jp/forecast/html/images/area-{year}.csv"


def tokyo_annual_archive_url(year: int) -> str:
    """Direct yearly archive URL from TEPCO's official historic data index."""
    if not 2016 <= year <= 2023:
        raise ValueError("Tokyo annual archive is published only for FY2016-FY2023")
    return TOKYO_ANNUAL_CSV_TEMPLATE.format(year=year)
CHUGOKU_PAGE = "https://www.energia.co.jp/nw/service/retailer/data/area/index.html"
KANSAI_PAGE = "https://www.kansai-td.co.jp/denkiyoho/area-performance/past.html"
HOKURIKU_PAGE = "https://www.rikuden.co.jp/nw_jyukyudata/area_jisseki.html"
KYUSHU_PAGE = "https://www.kyuden.co.jp/td_area_jukyu/jukyu.html"
SHIKOKU_USAGE_PAGE = "https://www.yonden.co.jp/nw/denkiyoho/download.html"
CHUBU_LEGACY_URL = "https://powergrid.chuden.co.jp/denki_yoho_content_data/areajuyo_current.csv"

SOURCE_RANGES = {
    "北海道": (date(2016, 4, 1), date(2025, 3, 31)),
    "東京": (date(2016, 4, 1), date(2024, 3, 31)),
    "中部": (date(2016, 4, 1), date(2019, 3, 31)),
    "北陸": (date(2016, 4, 1), date(2024, 3, 31)),
    "中国": (date(2016, 4, 1), date(2024, 3, 31)),
    "関西": (date(2016, 4, 1), date(2024, 3, 31)),
    "九州": (date(2016, 4, 1), date(2024, 3, 31)),
    "四国": (date(2016, 4, 1), date(2024, 3, 31)),
}


def _norm(value: Any) -> str:
    return unicodedata.normalize("NFKC", str(value or "")).replace("\u3000", " ").strip()


def fiscal_year_range(year: int) -> tuple[date, date]:
    return date(year, 4, 1), date(year + 1, 3, 31)


def quarter_range(year: int, quarter: int, fiscal: bool = False) -> tuple[date, date]:
    month = (4 if fiscal else 1) + (quarter - 1) * 3
    start = date(year + (month - 1) // 12, (month - 1) % 12 + 1, 1)
    following = start.month + 3
    next_year = start.year + (1 if following > 12 else 0)
    next_month = 1 if following > 12 else following
    return start, date(next_year, next_month, 1) - timedelta(days=1)


def period_from_link(area: str, href: str, label: str) -> tuple[date, date] | None:
    text = _norm(f"{label} {href}")

    # Kyushu archives use both Japanese-era and Gregorian fiscal-quarter names.
    # Parse the filename before the generic page heading (which may be a later-year notice).
    if area == "九州":
        kyushu = re.search(
            r"(?:^|[/_])area_jyukyu_jisseki_(20\d{2})[_-]([1-4])Q(?:\.|_|$)",
            href, re.I,
        )
        if kyushu:
            year, quarter = map(int, kyushu.groups())
            return quarter_range(year, quarter, fiscal=True)

    # Older Kyushu archive filenames use Japanese-era fiscal-year codes (H28=2016, R1=2019).
    era = re.search(r"(?:^|[/_])([HR])(\d{1,2})[_-]([1-4])Q(?:\.|_|$)", href, re.I)
    if era:
        prefix, number, quarter = era.groups()
        year = 1988 + int(number) if prefix.upper() == "H" else 2018 + int(number)
        return quarter_range(year, int(quarter), fiscal=True)

    # Hokkaido quarterly CSV names, e.g. sup_dem_results_2016_1q.csv.
    hokkaido = re.search(r"(20\d{2})[_-]([1-4])q(?:\.|_|$)", href, re.I)
    if hokkaido and area == "北海道":
        return quarter_range(int(hokkaido.group(1)), int(hokkaido.group(2)), fiscal=True)

    # Hokuriku archive names, e.g. area_jisseki_rikuden201604_06.csv.
    hokuriku = re.search(r"rikuden(20\d{2})(\d{2})[_-](\d{2})", href, re.I)
    if hokuriku and area == "北陸":
        year, first_month, last_month = map(int, hokuriku.groups())
        start = date(year, first_month, 1)
        following = last_month + 1
        next_year = year + (1 if following == 13 else 0)
        next_month = 1 if following == 13 else following
        return start, date(next_year, next_month, 1) - timedelta(days=1)

    # Explicit date/quarter labels such as 2016年4月～6月 or 2020年4月.
    month_match = re.search(
        r"(20\d{2})年\s*(\d{1,2})月(?:\s*[～〜~\-－]\s*(\d{1,2})月)?", text
    )
    if month_match:
        year = int(month_match.group(1))
        first_month = int(month_match.group(2))
        last_month = int(month_match.group(3) or first_month)
        start = date(year, first_month, 1)
        following = last_month + 1
        next_year = year + (1 if following == 13 else 0)
        next_month = 1 if following == 13 else following
        return start, date(next_year, next_month, 1) - timedelta(days=1)

    # Annual pages label the data by fiscal year.
    fiscal = re.search(r"(20\d{2})年度", text)
    if fiscal:
        return fiscal_year_range(int(fiscal.group(1)))

    annual = re.search(r"(?:area-|kako-)(20\d{2})\.csv", href, re.I)
    if annual and area in ("東京", "中国"):
        return fiscal_year_range(int(annual.group(1)))

    # Shikoku's older endpoint publishes one calendar-year CSV per year.
    shikoku = re.search(r"juyo_shikoku_(20\d{2})\.csv", href, re.I)
    if shikoku and area == "四国":
        year = int(shikoku.group(1))
        return date(year, 1, 1), date(year, 12, 31)
    return None


def links_covering(
    area: str, links: list[tuple[str, str]], start: date, end: date
) -> list[tuple[str, str, date, date]]:
    found = []
    for href, label in links:
        period = period_from_link(area, href, label)
        if period and period[0] <= end and period[1] >= start:
            found.append((href, label, period[0], period[1]))
    return sorted(found, key=lambda item: (item[2], item[3], item[0]))


def fetch_actual_rows(
    area: str, url: str, start: date, end: date, fetched_at: str, default_interval: int
) -> list[dict]:
    cfg = official.OFFICIAL_SOURCES[area]
    old_interval, old_unit = cfg.get("interval"), cfg.get("unit")
    cfg["interval"] = default_interval
    try:
        referer = (
            TOKYO_PAGE if area == "東京" else CHUGOKU_PAGE if area == "中国"
            else HOKURIKU_PAGE if area == "北陸" else KYUSHU_PAGE if area == "九州"
            else SHIKOKU_USAGE_PAGE if area == "四国" else native.HOKKAIDO_QUARTER_PAGE if area == "北海道"
            else native.MONTHLY_PAGES.get(area, url)
        )
        raw = native.download_bytes(url, referer)
        if url.lower().split("?", 1)[0].endswith(".zip"):
            rows = native.parse_zip_archive(area, raw, url, start, end, fetched_at)
        else:
            decoded = official.decode_csv(raw)
            rows = native.native_rows_from_csv(area, decoded, url, start, end, fetched_at)
        if not rows:
            raise RuntimeError("有効な需要実績行が0件でした（見出しのみ・非実績CSVの可能性）")
        return rows
    finally:
        cfg["interval"] = old_interval
        cfg["unit"] = old_unit


def import_one(
    area: str,
    url: str,
    label: str,
    first: date,
    last: date,
    cache: dict[str, dict],
    index: dict,
    fetched_at: str,
    default_interval: int,
) -> tuple[int, int]:
    source_start, source_end = SOURCE_RANGES[area]
    start, end = max(first, source_start), min(last, source_end)
    if end < start:
        return 0, 0
    key = f"{area}|{url}"
    status = index.setdefault("legacyArchiveStatus", {}).get(key, {})
    if status.get("status") == "ok" and int(status.get("rows") or 0) > 0:
        return 0, 0
    try:
        rows = fetch_actual_rows(area, url, start, end, fetched_at, default_interval)
        native.merge_native_rows(rows, cache)
        index["legacyArchiveStatus"][key] = {
            "status": "ok", "rows": len(rows), "from": start.isoformat(),
            "to": end.isoformat(), "source": url, "label": label[:180],
            "fetchedAt": fetched_at,
        }
        print(f"[LEGACY-OK] {area} {start}..{end}: {len(rows):,} rows")
        return 1, 0
    except Exception as exc:
        index["legacyArchiveStatus"][key] = {
            "status": "error", "rows": 0, "from": start.isoformat(),
            "to": end.isoformat(), "source": url, "label": label[:180],
            "attemptedAt": fetched_at, "error": f"{type(exc).__name__}: {exc}"[:700],
        }
        print(f"[LEGACY-MISS] {area} {start}..{end}: {type(exc).__name__}: {exc}")
        return 0, 1


def import_periodic_page(
    area: str,
    page: str,
    start: date,
    end: date,
    cache: dict[str, dict],
    index: dict,
    fetched_at: str,
    default_interval: int,
) -> tuple[int, int]:
    try:
        links = native.page_links(area, page)
    except Exception as exc:
        print(f"[LEGACY-WARN] {area}: page discovery failed: {exc}")
        return 0, 1
    candidates = links_covering(area, links, start, end)
    print(f"[LEGACY-DISCOVER] {area}: {len(candidates)} archive links")
    successes = failures = 0
    for url, label, first, last in candidates:
        if re.search(r"予測|予想|ＢＧ計画|BG計画|計画値", label):
            continue
        if area == "北海道":
            quarter_key = f"{first:%Y%m}-{last.month:02d}"
            native_status = index.get("monthlyStatus", {}).get(area, {}).get(quarter_key, {})
            if native_status.get("status") == "ok":
                print(f"[LEGACY-SKIP] 北海道 {quarter_key}: native archive already imported")
                continue
        ok, bad = import_one(
            area, url, label, first, last, cache, index, fetched_at, default_interval
        )
        successes += ok
        failures += bad
    return successes, failures


def import_annual_page(
    area: str,
    page: str,
    first_year: int,
    last_year: int,
    cache: dict[str, dict],
    index: dict,
    fetched_at: str,
    default_interval: int,
) -> tuple[int, int]:
    if area == "東京":
        # TEPCO's official index is intermittently blocked with HTTP 403 from
        # automated clients. The FY links are stable direct CSVs (area-2016.csv ...).
        links = []
    else:
        try:
            links = native.page_links(area, page)
        except Exception as exc:
            print(f"[LEGACY-WARN] {area}: annual page discovery failed: {exc}")
            return 0, 1
    successes = failures = 0
    for year in range(first_year, last_year + 1):
        first, last = fiscal_year_range(year)
        candidates = (
            [(tokyo_annual_archive_url(year), f"{year}年度の需給実績")]
            if area == "東京" and 2016 <= year <= 2023
            else [
                (url, label) for url, label, _, _ in links_covering(area, links, first, last)
                if url.lower().split("?", 1)[0].endswith(".csv")
            ]
        )
        if not candidates:
            print(f"[LEGACY-MISS] {area} {year}年度: CSV link not found")
            failures += 1
            continue
        url, label = candidates[0]
        ok, bad = import_one(
            area, url, label, first, last, cache, index, fetched_at, default_interval
        )
        successes += ok
        failures += bad
    return successes, failures


def import_chubu_pre2019(
    cache: dict[str, dict], index: dict, fetched_at: str
) -> tuple[int, int]:
    url = "https://powergrid.chuden.co.jp/denki_yoho_content_data/areajuyo_current.csv"
    return import_one(
        "中部", url, "2019年3月31日以前・エリア総需要実績",
        date(2016, 4, 1), date(2019, 3, 31), cache, index, fetched_at, 60,
    )


def run() -> int:
    fetched_at = datetime.now(JST).isoformat(timespec="seconds")
    index = native.read_index()
    cache: dict[str, dict] = {}
    successes = failures = 0

    for area, page, start, end, interval in [
        ("北海道", native.HOKKAIDO_QUARTER_PAGE, native.HOKKAIDO_ARCHIVE_START, date(2025, 3, 31), 30),
        ("北陸", HOKURIKU_PAGE, date(2016, 4, 1), date(2024, 3, 31), 30),
        ("九州", KYUSHU_PAGE, date(2016, 4, 1), date(2024, 3, 31), 30),
    ]:
        ok, bad = import_periodic_page(
            area, page, start, end, cache, index, fetched_at, interval
        )
        successes += ok
        failures += bad

    ok, bad = import_annual_page(
        "東京", TOKYO_PAGE, 2016, 2023, cache, index, fetched_at, 60
    )
    successes += ok
    failures += bad

    ok, bad = import_annual_page(
        "中国", CHUGOKU_PAGE, 2016, 2023, cache, index, fetched_at, 30
    )
    successes += ok
    failures += bad

    ok, bad = import_annual_page(
        "関西", KANSAI_PAGE, 2016, 2023, cache, index, fetched_at, 30
    )
    successes += ok
    failures += bad

    # Chubu's 2019-2024 annual ZIPs are separate from the 2016-2019
    # single-CSV archive; use the official archive selector and then the
    # published monthly CSVs as a gap-filling fallback.
    chubu_start, chubu_end = date(2019, 4, 1), date(2025, 3, 31)
    chubu_months = native.month_keys(chubu_start, chubu_end)
    ok, bad = native.download_chubu_archives(
        chubu_months, index, cache, chubu_start, chubu_end, fetched_at, False
    )
    successes += ok
    failures += bad
    ok, bad = native.download_monthly_area(
        "中部", chubu_months, index, cache, chubu_start, chubu_end, fetched_at, False
    )
    successes += ok
    failures += bad

    ok, bad = import_chubu_pre2019(cache, index, fetched_at)
    successes += ok
    failures += bad

    # Shikoku's official "送電端" usage archive provides calendar-year CSVs
    # from 2016. Parse them through the same strict actual-demand header/unit
    # parser; keep the native 5-minute interval when declared by the file.
    try:
        shikoku_links = native.page_links("四国", SHIKOKU_USAGE_PAGE)
    except Exception as exc:
        print(f"[LEGACY-WARN] 四国: annual usage page discovery failed: {exc}")
        shikoku_links = []
    shikoku_archives = links_covering(
        "四国", shikoku_links, date(2016, 4, 1), date(2024, 3, 31)
    )
    for url, label, first, last in shikoku_archives:
        ok, bad = import_one(
            "四国", url, label, first, last, cache, index, fetched_at, 5
        )
        successes += ok
        failures += bad

    native_rows = native.save_native_months(cache, fetched_at)
    model_months, model_rows = native.rebuild_model_history(fetched_at)
    coverage_end = datetime.now(JST).date() - timedelta(days=1)
    native.refresh_coverage(index, START, coverage_end, fetched_at)
    index["legacyLastRun"] = {
        "fetchedAt": fetched_at,
        "archivesSucceeded": successes,
        "archiveFailures": failures,
        "nativeRowsSaved": native_rows,
        "derivedModelMonthsWritten": model_months,
        "derivedModelRows": model_rows,
        "coverageStart": START.isoformat(),
        "coverageEnd": coverage_end.isoformat(),
    }
    native.write_json_atomic(native.INDEX_PATH, index)
    print(
        f"[LEGACY-SUMMARY] {successes} archives succeeded / {failures} failed; "
        f"{native_rows:,} native rows saved; {model_rows:,} hourly rows in model archive"
    )
    for area in native.AREAS:
        item = index["areas"][area]
        print(
            f"[LEGACY-AREA] {area}: {item['daysWithActuals']}/{item['targetDays']} days "
            f"({item['coveragePercent']}%) rows={item['rows']:,} "
            f"{item['firstDate']}..{item['lastDate']}"
        )
    return 0


def self_test() -> None:
    assert quarter_range(2016, 1, fiscal=True) == (date(2016, 4, 1), date(2016, 6, 30))
    assert quarter_range(2023, 4, fiscal=True) == (date(2024, 1, 1), date(2024, 3, 31))
    assert period_from_link("北海道", "/csv/sup_dem_results_2016_1q.csv", "") == (
        date(2016, 4, 1), date(2016, 6, 30)
    )
    assert period_from_link("九州", "/csv/area_jukyu_jisseki_H28_1Q.csv", "") == (
        date(2016, 4, 1), date(2016, 6, 30)
    )
    # The broad section title must not override the actual FY/quarter in the filename.
    kyushu_notice = "電源別発電実績の公表について 2023年度3月実績分より移行"
    assert period_from_link("九州", "/csv/area_jyukyu_jisseki_2019_1Q.csv", kyushu_notice) == (
        date(2019, 4, 1), date(2019, 6, 30)
    )
    assert period_from_link("九州", "/csv/area_jyukyu_jisseki_2022_4Q.csv", kyushu_notice) == (
        date(2023, 1, 1), date(2023, 3, 31)
    )
    assert TOKYO_PAGE == "https://www.tepco.co.jp/forecast/html/area_jukyu_p-j.html"
    assert tokyo_annual_archive_url(2016) == "https://www.tepco.co.jp/forecast/html/images/area-2016.csv"
    assert tokyo_annual_archive_url(2023) == "https://www.tepco.co.jp/forecast/html/images/area-2023.csv"
    assert period_from_link("北陸", "/area_jisseki_rikuden201604_06.csv", "") == (
        date(2016, 4, 1), date(2016, 6, 30)
    )
    assert period_from_link("東京", "/images/area-2016.csv", "2016年度の需給実績") == (
        date(2016, 4, 1), date(2017, 3, 31)
    )
    assert period_from_link("中国", "/csv/kako-2016.csv", "2016年度分") == (
        date(2016, 4, 1), date(2017, 3, 31)
    )
    assert period_from_link("四国", "/csv/juyo_shikoku_2016.csv", "") == (
        date(2016, 1, 1), date(2016, 12, 31)
    )
    print("legacy official demand importer self-tests passed")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    return run()


if __name__ == "__main__":
    raise SystemExit(main())
