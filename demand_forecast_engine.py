#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nine-area, weather-aware, rolling-origin electricity-demand forecast engine.

No third-party Python packages are required. Observed demand is read from compact
monthly archives; weather history is refreshed from Open-Meteo ERA5; three
independent forecast candidates are compared with leakage-safe walk-forward tests.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import math
import statistics
import tempfile
import urllib.parse
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from demand_forecast_history import archive_forecast_vintage, update_forecast_comparisons, self_test_forecast_history

try:
    import lightgbm as lgb
except ImportError:  # Local/manual runs can still fall back to the native candidates.
    lgb = None
import numpy as np

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
AREAS = ("北海道", "東北", "東京", "中部", "北陸", "関西", "中国", "四国", "九州")
FORECAST_HOURS = 72
DEMAND_RETENTION_DAYS = 4500
# ERA5-Seamless recent days can be incomplete at the five-to-seven-day edge; keep an eight-day safety margin.
WEATHER_DELAY_DAYS = 8
WEATHER_REFRESH_HOURS = 20
WEATHER_REFRESH_TAIL_DAYS = 14
WEATHER_CHUNK_DAYS = 90
WEATHER_MAX_CHUNKS_PER_RUN = 4
MODEL_NAMES = ("calendar", "lag", "ridge", "haida", "lightgbm")
NEUTRAL_WEIGHTS = {
    "calendar": 0.20, "lag": 0.20, "ridge": 0.20, "haida": 0.20, "lightgbm": 0.20,
}
WEATHER_FIELDS = (
    "temperature_2m", "relative_humidity_2m", "dew_point_2m", "apparent_temperature",
    "precipitation", "rain", "snowfall", "weather_code", "pressure_msl",
    "vapour_pressure_deficit", "wind_speed_10m", "wind_direction_10m",
    "wind_gusts_10m", "cloud_cover", "cloud_cover_low", "cloud_cover_mid",
    "cloud_cover_high", "et0_fao_evapotranspiration", "shortwave_radiation",
    "direct_radiation", "diffuse_radiation", "direct_normal_irradiance",
    "sunshine_duration", "is_day",
)
WEATHER_REQUIRED_HISTORY_FIELDS = (
    "temperature_2m", "relative_humidity_2m", "dew_point_2m",
    "wind_speed_10m", "wind_direction_10m", "cloud_cover",
    "shortwave_radiation", "direct_radiation", "diffuse_radiation",
)
WEATHER_VINTAGE_RETENTION_DAYS = 120
TARGET_WEATHER_HISTORY_MODEL = "era5_seamless"
WEATHER_VINTAGE_MAX_AGE_HOURS = 9
WEATHER_VINTAGE_INTERVAL_HOURS = 6
UA = "POWER-GRID-MONITOR/2.0 (+https://github.com/1442853592/POWER-GRID-MONITOR)"


def now_jst() -> datetime:
    return datetime.now(JST)


def finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        for pattern in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
            try:
                stamp = datetime.strptime(raw, pattern)
                break
            except ValueError:
                stamp = None
        if stamp is None:
            return None
    if stamp.tzinfo is not None:
        return stamp.astimezone(JST).replace(tzinfo=None)
    return stamp


def stamp_text(stamp: datetime) -> str:
    return stamp.strftime("%Y-%m-%dT%H:%M")


def safe_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def gzip_json(path: Path, default: Any = None) -> Any:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, EOFError, ValueError):
        return default


def write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        handle.write(body)
        temp_name = handle.name
    Path(temp_name).replace(path)


def write_gzip_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
        temp_name = handle.name
        with gzip.GzipFile(filename="", mode="wb", fileobj=handle, mtime=0, compresslevel=8) as zipped:
            zipped.write(raw)
    Path(temp_name).replace(path)


def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = (len(ordered) - 1) * max(0.0, min(1.0, q))
    low, high = math.floor(index), math.ceil(index)
    if low == high:
        return float(ordered[low])
    return float(ordered[low] * (high - index) + ordered[high] * (index - low))


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def mean_or_none(values: list[float]) -> float | None:
    return float(statistics.mean(values)) if values else None


def load_demand_series(now: datetime) -> dict[str, list[dict]]:
    """Merge long OCCTO history, hourly archives, and verified recent TSO observations.

    OCCTO fills historical gaps. The monthly TSO-derived archive replaces it
    where available, while complete recent raw intervals have final priority.
    Rebuilding the hourly model archive must never hide a newer, finer-grained
    demand observation or preserve a unit-scale anomaly over the source data.
    """
    now_naive = now.replace(tzinfo=None)
    cutoff = now_naive - timedelta(days=DEMAND_RETENTION_DAYS)
    raw_cutoff = max(cutoff, now_naive - timedelta(days=45))
    upper = now_naive + timedelta(hours=2)
    found: dict[str, dict[datetime, dict]] = {area: {} for area in AREAS}
    quarantined_hours: dict[str, set[datetime]] = {area: set() for area in AREAS}
    official_hourly_keys: set[tuple[str, datetime]] = set()

    native_dir = ROOT / "official_demand_history"
    for path in sorted(native_dir.glob("*.json.gz")):
        payload = gzip_json(path, {})
        rows = payload.get("records", []) if isinstance(payload, dict) else []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("qualityStatus") != "quarantined":
                continue
            area = row.get("area")
            stamp = parse_dt(row.get("ts"))
            if area in quarantined_hours and stamp is not None and cutoff <= stamp <= upper:
                quarantined_hours[area].add(stamp.replace(minute=0, second=0, microsecond=0))

    def load_archive(directory: Path, source: str, *, overwrite: bool) -> None:
        for path in sorted(directory.glob("*.json.gz")):
            payload = gzip_json(path, {})
            rows = payload.get("records", []) if isinstance(payload, dict) else []
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict) or row.get("area") not in found:
                    continue
                stamp = parse_dt(row.get("time"))
                demand = finite(row.get("demand"))
                if not stamp or not (cutoff <= stamp <= upper) or demand is None or demand <= 0:
                    continue
                if row.get("area") == "北海道" and demand > 1000:
                    continue
                stamp = stamp.replace(minute=0, second=0, microsecond=0)
                item = {
                    "time": stamp_text(stamp), "date": stamp.date().isoformat(),
                    "demand": demand, "source": source,
                }
                if overwrite:
                    found[row["area"]][stamp] = item
                else:
                    found[row["area"]].setdefault(stamp, item)
                if source == "TSO official native archive":
                    official_hourly_keys.add((row["area"], stamp))

    load_archive(ROOT / "occto_demand_history", "OCCTO", overwrite=False)
    load_archive(ROOT / "demand_history", "TSO/current archive", overwrite=True)
    # Load hourly data derived directly from retained official 5/30/60-minute
    # actuals after generic hourly archives so the verified official source wins.
    # Newest complete raw intervals below still have final priority.
    load_archive(
        ROOT / "official_demand_history" / "hourly",
        "TSO official native archive",
        overwrite=True,
    )
    # A quarantined native hour is a tombstone for stale, lower-resolution
    # derived values. Keep a replacement only when enough clean native rows
    # produced a validated official hourly value.
    for area, stamps in quarantined_hours.items():
        for stamp in stamps:
            if (area, stamp) not in official_hourly_keys:
                found[area].pop(stamp, None)

    # Re-aggregate the newest raw TSO records after the monthly archives.
    # These are the source observations used by the dashboard and are a safer
    # authority for recent overlaps than a rebuilt/converted hourly archive.
    raw_by_timestamp: dict[tuple[str, datetime], dict] = {}
    raw_sources = [ROOT / "data.json"] + sorted((ROOT / "power_history").glob("*.json"))
    for path in raw_sources:
        payload = safe_json(path, {})
        rows = payload.get("records", []) if isinstance(payload, dict) else []
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("area") not in found:
                continue
            stamp = parse_dt(row.get("ts"))
            demand = finite(row.get("demand"))
            if stamp is None or not (raw_cutoff <= stamp <= upper) or demand is None or demand <= 0:
                continue
            if row.get("area") == "北海道" and demand > 1000:
                continue

            interval = row.get("nativeIntervalMinutes")
            if not isinstance(interval, int) or interval not in (5, 30, 60):
                label = str(row.get("measurementInterval") or "")
                if "分" in label:
                    prefix = label.split("分", 1)[0]
                    try:
                        interval = int(prefix)
                    except ValueError:
                        interval = None
                elif "時間" in label:
                    interval = 60
                else:
                    interval = None
            if not isinstance(interval, int) or interval not in (5, 30, 60):
                continue

            key = (row["area"], stamp)
            fetched_at = str(row.get("fetchedAt") or row.get("sourceUpdated") or "")
            previous = raw_by_timestamp.get(key)
            if (
                previous is None
                or interval < previous["interval"]
                or (interval == previous["interval"] and fetched_at >= previous["fetchedAt"])
            ):
                raw_by_timestamp[key] = {
                    "stamp": stamp, "demand": demand, "interval": interval,
                    "fetchedAt": fetched_at,
                }

    raw_hour_buckets: dict[tuple[str, datetime], list[dict]] = defaultdict(list)
    for (area, stamp), row in raw_by_timestamp.items():
        hour = stamp.replace(minute=0, second=0, microsecond=0)
        raw_hour_buckets[(area, hour)].append(row)

    raw_overrides = 0
    raw_gap_fills = 0
    raw_quarantines = 0
    for (area, hour), rows in raw_hour_buckets.items():
        # Prefer the finest interval and do not double-count overlapping rows.
        selected: list[dict] = []
        occupied_until: datetime | None = None
        for row in sorted(rows, key=lambda item: (item["interval"], item["stamp"])):
            stamp, interval = row["stamp"], row["interval"]
            if occupied_until is not None and stamp < occupied_until:
                continue
            selected.append(row)
            occupied_until = stamp + timedelta(minutes=interval)

        coverage = sum(row["interval"] for row in selected)
        if coverage < 45:
            # Do not let a few points from the still-open current hour replace
            # a complete published hourly observation. If those fresh points
            # disagree with the archived hour by >=25%, quarantine the stale
            # archive point instead of teaching the model a likely unit error.
            previous = found[area].get(hour)
            partial_reference = statistics.median(row["demand"] for row in selected)
            if previous is not None:
                archived_value = finite(previous.get("demand"))
                if archived_value is not None and archived_value > 0:
                    disagreement = abs(partial_reference - archived_value) / max(
                        partial_reference, archived_value
                    )
                    if disagreement >= 0.25:
                        found[area].pop(hour, None)
                        raw_quarantines += 1
            continue
        demand = sum(row["demand"] * row["interval"] for row in selected) / coverage
        previous = found[area].get(hour)
        item = {
            "time": stamp_text(hour), "date": hour.date().isoformat(),
            "demand": round(demand, 3), "source": "TSO raw high-resolution archive",
            "sourceSamples": len(selected), "coverageMinutes": min(60, coverage),
        }
        found[area][hour] = item
        if previous is None:
            raw_gap_fills += 1
        else:
            raw_overrides += 1

    if raw_overrides or raw_gap_fills or raw_quarantines:
        print(
            f"[INFO] raw TSO demand priority: {raw_overrides} archive overlaps corrected / "
            f"{raw_gap_fills} hourly gaps filled / {raw_quarantines} suspect partial-hour archive values quarantined"
        )
    return {area: sorted(found[area].values(), key=lambda row: row["time"]) for area in AREAS}

def weather_archive_maps() -> dict[str, dict[datetime, dict[str, float]]]:
    maps: dict[str, dict[datetime, dict[str, float]]] = {area: {} for area in AREAS}
    archive_dir = ROOT / "weather_history_archive"
    for path in sorted(archive_dir.glob("*.json.gz")):
        payload = gzip_json(path, {})
        if not isinstance(payload, dict) or payload.get("model") != TARGET_WEATHER_HISTORY_MODEL:
            # Never train with archives from the old ERA5-only model during migration.
            continue
        rows = payload.get("records", [])
        for row in rows if isinstance(rows, list) else []:
            if not isinstance(row, dict) or row.get("area") not in maps:
                continue
            stamp = parse_dt(row.get("time"))
            if not stamp:
                continue
            values = {field: value for field in WEATHER_FIELDS if (value := finite(row.get(field))) is not None}
            if values:
                maps[row["area"]][stamp.replace(minute=0, second=0, microsecond=0)] = values

    # Migrate the previous temperature-only cache in memory.
    # Legacy point caches are only reusable when their metadata explicitly names
    # the same ERA5-Seamless model. Older temperature-only ERA5 data is ignored.
    if not any(maps[area] for area in AREAS):
        legacy = safe_json(ROOT / "weather_history.json", {})
        legacy_areas = legacy.get("areas", {}) if isinstance(legacy, dict) else {}
        if isinstance(legacy, dict) and legacy.get("model") == TARGET_WEATHER_HISTORY_MODEL:
            for area in AREAS:
                for row in legacy_areas.get(area, []) if isinstance(legacy_areas, dict) else []:
                    if not isinstance(row, dict):
                        continue
                    stamp, temp = parse_dt(row.get("time")), finite(row.get("temperature"))
                    if stamp and temp is not None:
                        maps[area][stamp.replace(minute=0, second=0, microsecond=0)] = {"temperature_2m": temp}
    return maps


def fetch_json(url: str, timeout: int = 120) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8-sig"))


def normalize_multi_response(payload: Any) -> list[dict]:
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)]
    if isinstance(payload, dict) and isinstance(payload.get("hourly"), dict):
        return [payload]
    raise ValueError("Open-Meteo historical response shape is invalid")


def persist_weather_maps(maps: dict[str, dict[datetime, dict[str, float]]],
                         changed_months: set[str], updated_at: datetime) -> int:
    count = 0
    for month in sorted(changed_months):
        records = []
        for area in AREAS:
            for stamp, values in maps[area].items():
                if stamp.strftime("%Y%m") == month:
                    records.append({"area": area, "time": stamp_text(stamp),
                                    **{key: round(value, 3) for key, value in values.items()}})
        records.sort(key=lambda row: (row["time"], row["area"]))
        write_gzip_json(ROOT / "weather_history_archive" / f"{month}.json.gz", {
            "schemaVersion": 2, "month": month, "unit": "weather", "model": TARGET_WEATHER_HISTORY_MODEL, "records": records,
            "updatedAt": updated_at.isoformat(timespec="seconds"),
        })
        count += len(records)
    return count


def refresh_weather_history(weather_payload: dict, demand_series: dict[str, list[dict]],
                            maps: dict[str, dict[datetime, dict[str, float]]],
                            now: datetime) -> tuple[dict, str | None]:
    """Backfill missing demand/weather overlap and refresh the recent ERA5-Seamless tail."""
    meta_path = ROOT / "weather_history.json"
    old_meta = safe_json(meta_path, {})
    old_meta = old_meta if isinstance(old_meta, dict) else {}
    demand_dates = [row["date"] for rows in demand_series.values() for row in rows]
    if not demand_dates:
        return old_meta, "需要実績がないため過去気象を取得できません"
    start_date = min(date.fromisoformat(value) for value in demand_dates)
    end_date = now.date() - timedelta(days=WEATHER_DELAY_DAYS)
    if end_date < start_date:
        return old_meta, "需要実績とERA5-Seamless確定値の対象期間がまだ重なっていません"

    cached_updated = parse_dt(old_meta.get("updatedAt"))
    cached_start = old_meta.get("historyCompleteFrom") or old_meta.get("rangeStart")
    cached_end = old_meta.get("historyCompleteTo") or old_meta.get("rangeEnd")
    archive_dir = ROOT / "weather_history_archive"
    has_monthly_archive = any(archive_dir.glob("*.json.gz"))
    # Old schemaVersion=1 cache is temperature-only and is not a complete ERA5 archive.
    cached_variables = set(old_meta.get("variables", [])) if isinstance(old_meta.get("variables"), list) else set()
    variables_complete = set(WEATHER_FIELDS).issubset(cached_variables)
    model_matches = old_meta.get("model") == TARGET_WEATHER_HISTORY_MODEL
    # A previous ERA5-only archive cannot satisfy ERA5-Seamless even when its
    # calendar coverage and variable list look complete: apparent temperature
    # and ET0 are model-dependent. Force a full model-consistent replacement.
    complete = bool(has_monthly_archive and variables_complete and model_matches
                    and cached_start and cached_end
                    and cached_start <= start_date.isoformat() and cached_end >= end_date.isoformat())
    force_model_refresh = not model_matches
    if complete and cached_updated and now.replace(tzinfo=None) - cached_updated < timedelta(hours=WEATHER_REFRESH_HOURS):
        return old_meta, None

    regions = weather_payload.get("regions", []) if isinstance(weather_payload, dict) else []
    by_area = {row.get("area"): row for row in regions if isinstance(row, dict) and row.get("area") in AREAS}
    available = [(area, by_area[area]) for area in AREAS if area in by_area
                 and finite(by_area[area].get("latitude")) is not None
                 and finite(by_area[area].get("longitude")) is not None]
    if len(available) != len(AREAS):
        return old_meta, f"気象の座標が不足しています（{len(available)}/9エリア）"

    # Initial install backfills available demand/weather overlap; routine runs refresh only the recent tail.
    fetch_from = max(start_date, end_date - timedelta(days=WEATHER_REFRESH_TAIL_DAYS)) if complete else start_date
    latitudes = ",".join(f"{float(region['latitude']):.5f}" for _, region in available)
    longitudes = ",".join(f"{float(region['longitude']):.5f}" for _, region in available)
    changed_months: set[str] = set()
    errors: list[str] = []
    chunks_processed = 0
    pending_chunks = False
    chunk_from = fetch_from
    while chunk_from <= end_date:
        chunk_to = min(end_date, chunk_from + timedelta(days=WEATHER_CHUNK_DAYS - 1))
        expected_hours = (chunk_to - chunk_from).days * 24 + 24
        # Do not redownload successful historical chunks after a partial
        # network failure. Retry only chunks that still have material gaps.
        def area_chunk_complete(area: str) -> bool:
            rows = [
                values for stamp, values in maps[area].items()
                if chunk_from <= stamp.date() <= chunk_to
            ]
            if len(rows) < expected_hours - 3:
                return False
            return all(
                sum(1 for values in rows if finite(values.get(field)) is not None) >= int(expected_hours * 0.80)
                for field in WEATHER_REQUIRED_HISTORY_FIELDS
            )

        chunk_already_archived = all(area_chunk_complete(area) for area in AREAS)
        if chunk_already_archived:
            chunk_from = chunk_to + timedelta(days=1)
            continue
        if chunks_processed >= WEATHER_MAX_CHUNKS_PER_RUN:
            pending_chunks = True
            break
        chunks_processed += 1
        params = {
            "latitude": latitudes, "longitude": longitudes,
            "start_date": chunk_from.isoformat(), "end_date": chunk_to.isoformat(),
            "hourly": ",".join(WEATHER_FIELDS), "timezone": "Asia/Tokyo",
            "temperature_unit": "celsius", "wind_speed_unit": "ms",
            "precipitation_unit": "mm", "models": TARGET_WEATHER_HISTORY_MODEL, "cell_selection": "land",
        }
        url = "https://archive-api.open-meteo.com/v1/archive?" + urllib.parse.urlencode(params)
        try:
            responses = normalize_multi_response(fetch_json(url))
            if len(responses) != len(available):
                raise ValueError(f"地点数が不一致（要求{len(available)} / 応答{len(responses)}）")
            for (area, _region), response in zip(available, responses):
                hourly = response.get("hourly", {})
                times = hourly.get("time", []) if isinstance(hourly, dict) else []
                if not isinstance(times, list) or len(times) < expected_hours - 3:
                    errors.append(
                        f"{area} {chunk_from.isoformat()}〜{chunk_to.isoformat()}: "
                        f"時刻数不足（{len(times) if isinstance(times, list) else 0}/{expected_hours}）"
                    )
                    continue
                arrays = {field: hourly.get(field, []) for field in WEATHER_FIELDS} if isinstance(hourly, dict) else {}
                required_counts = {
                    field: sum(
                        1 for value in arrays.get(field, [])
                        if finite(value) is not None
                    ) if isinstance(arrays.get(field), list) else 0
                    for field in WEATHER_REQUIRED_HISTORY_FIELDS
                }
                missing_fields = [
                    field for field, count in required_counts.items()
                    if count < int(expected_hours * 0.80)
                ]
                if missing_fields:
                    errors.append(
                        f"{area} {chunk_from.isoformat()}〜{chunk_to.isoformat()}: "
                        f"必須気象変数不足（{', '.join(missing_fields)}）"
                    )
                    continue
                for index, moment in enumerate(times):
                    stamp = parse_dt(moment)
                    if not stamp:
                        continue
                    values = {}
                    for field, series in arrays.items():
                        value = finite(series[index]) if isinstance(series, list) and index < len(series) else None
                        if value is not None:
                            values[field] = value
                    if values:
                        stamp = stamp.replace(minute=0, second=0, microsecond=0)
                        maps[area][stamp] = values
                        changed_months.add(stamp.strftime("%Y%m"))
        except Exception as exc:
            errors.append(f"{chunk_from.isoformat()}〜{chunk_to.isoformat()}: {type(exc).__name__}: {exc}")
        chunk_from = chunk_to + timedelta(days=1)

    if changed_months:
        persist_weather_maps(maps, changed_months, now)
    if chunk_from <= end_date:
        pending_chunks = True
    successful = not errors and not pending_chunks
    warning_parts = list(errors)
    if pending_chunks:
        warning_parts.append(
            f"ERA5-Seamless履歴の分割取得を継続中（この実行で{chunks_processed}区間を取得、残りは次回更新）"
        )
    warning_text = " / ".join(warning_parts) if warning_parts else None
    target_archive_months = sum(
        1 for archive_path in archive_dir.glob("*.json.gz")
        if gzip_json(archive_path, {}).get("model") == TARGET_WEATHER_HISTORY_MODEL
    )
    new_meta = {
        "schemaVersion": 3,
        "source": "Open-Meteo Historical Weather API · ERA5-Seamless hourly reanalysis",
        "updatedAt": now.isoformat(timespec="seconds"),
        "historyCompleteFrom": start_date.isoformat() if successful else cached_start,
        "historyCompleteTo": end_date.isoformat() if successful else cached_end,
        "rangeStart": min((stamp.date() for area in AREAS for stamp in maps[area]), default=start_date).isoformat(),
        "rangeEnd": max((stamp.date() for area in AREAS for stamp in maps[area]), default=end_date).isoformat(),
        "timezone": "Asia/Tokyo",
        "model": TARGET_WEATHER_HISTORY_MODEL if successful else old_meta.get("model", TARGET_WEATHER_HISTORY_MODEL),
        "variables": list(WEATHER_FIELDS),
        "archiveMonths": target_archive_months,
        "warning": warning_text,
        "chunksUpdatedThisRun": chunks_processed,
        "chunksPending": pending_chunks,
    }
    write_json(meta_path, new_meta)
    return new_meta, warning_text


def holiday_calendar(start: date, end: date) -> set[date]:
    """Japanese national holidays, substitute holidays and citizens' holidays (2016 onward)."""
    result: set[date] = set()
    for year in range(start.year - 1, end.year + 2):
        fixed = {
            date(year, 1, 1), date(year, 2, 11), date(year, 4, 29),
            date(year, 5, 3), date(year, 5, 4), date(year, 5, 5),
            date(year, 11, 3), date(year, 11, 23),
        }
        if year >= 2020:
            fixed.add(date(year, 2, 23))
        elif 1989 <= year <= 2018:
            fixed.add(date(year, 12, 23))
        if year not in (2020, 2021):
            fixed.add(date(year, 8, 11))
        if year >= 2000:
            fixed.add(date(year, 1, 1) + timedelta(days=(7 - date(year, 1, 1).weekday()) % 7 + 7))
            if year not in (2020, 2021):
                fixed.add(date(year, 7, 1) + timedelta(days=(7 - date(year, 7, 1).weekday()) % 7 + 14))
                fixed.add(date(year, 10, 1) + timedelta(days=(7 - date(year, 10, 1).weekday()) % 7 + 7))
            fixed.add(date(year, 9, 1) + timedelta(days=(7 - date(year, 9, 1).weekday()) % 7 + 14))
        if 1980 <= year <= 2099:
            n = year - 1980
            fixed.add(date(year, 3, int(20.8431 + 0.242194 * n - math.floor(n / 4))))
            fixed.add(date(year, 9, int(23.2488 + 0.242194 * n - math.floor(n / 4))))
        if year == 2019:
            fixed.update({date(2019, 4, 30), date(2019, 5, 1), date(2019, 5, 2), date(2019, 10, 22)})
        elif year == 2020:
            fixed.update({date(2020, 7, 23), date(2020, 7, 24), date(2020, 8, 10)})
        elif year == 2021:
            fixed.update({date(2021, 7, 22), date(2021, 7, 23), date(2021, 8, 8)})
        result.update(fixed)
        for holiday in sorted(fixed):
            if holiday.weekday() == 6:
                substitute = holiday + timedelta(days=1)
                while substitute in result:
                    substitute += timedelta(days=1)
                result.add(substitute)
        cursor = date(year, 1, 2)
        while cursor.year == year:
            if cursor not in result and cursor - timedelta(days=1) in result and cursor + timedelta(days=1) in result:
                result.add(cursor)
            cursor += timedelta(days=1)
    return {day for day in result if start - timedelta(days=3) <= day <= end + timedelta(days=3)}

def special_period(stamp: datetime) -> int:
    day = stamp.date()
    if (day.month == 12 and day.day >= 29) or (day.month == 1 and day.day <= 3):
        return 1
    if (day.month == 4 and day.day >= 29) or (day.month == 5 and day.day <= 5):
        return 2
    if day.month == 8 and 13 <= day.day <= 16:
        return 3
    return 0


def forecast_regime(stamp: datetime, weather: dict[str, float] | None, holidays: set[date]) -> str:
    if stamp.date() in holidays or stamp.date() + timedelta(days=1) in holidays:
        return "holiday"
    temperature = finite((weather or {}).get("temperature_2m"))
    if temperature is not None and temperature <= 8.0:
        return "cold"
    if temperature is not None and temperature >= 25.0:
        return "hot"
    return "normal"


def calendar_features(stamp: datetime, holidays: set[date]) -> list[float]:
    """Calendar terms with explicit weekday and four-hour-band effects."""
    hour = stamp.hour + stamp.minute / 60
    weekday, doy, month = stamp.weekday(), stamp.timetuple().tm_yday, stamp.month
    holiday = stamp.date() in holidays
    eve = stamp.date() + timedelta(days=1) in holidays
    special = special_period(stamp)
    hour_band = stamp.hour // 4
    return [
        math.sin(2 * math.pi * hour / 24), math.cos(2 * math.pi * hour / 24),
        math.sin(2 * math.pi * weekday / 7), math.cos(2 * math.pi * weekday / 7),
        1.0 if weekday >= 5 else 0.0, 1.0 if holiday else 0.0, 1.0 if eve else 0.0,
        1.0 if special == 1 else 0.0, 1.0 if special == 2 else 0.0, 1.0 if special == 3 else 0.0,
        math.sin(2 * math.pi * month / 12), math.cos(2 * math.pi * month / 12),
        math.sin(2 * math.pi * doy / 365.25), math.cos(2 * math.pi * doy / 365.25),
        *[1.0 if hour_band == band else 0.0 for band in range(6)],
        *[1.0 if weekday == day else 0.0 for day in range(7)],
        1.0 if stamp.day <= 2 else 0.0,
        1.0 if (stamp + timedelta(days=4)).month != stamp.month else 0.0,
        1.0 if (stamp.month, stamp.day) == (3, 31) else 0.0,
        1.0 if (stamp.month, stamp.day) == (4, 1) else 0.0,
    ]


def weather_features(weather: dict[str, float] | None,
                     previous_24h_temp: float | None = None,
                     previous_72h_temp: float | None = None) -> list[float]:
    """Nonlinear load/weather response with thermal memory, moisture, wind and solar terms."""
    weather = weather or {}
    temp = finite(weather.get("temperature_2m"))
    humidity = finite(weather.get("relative_humidity_2m"))
    apparent = finite(weather.get("apparent_temperature"))
    dew_point = finite(weather.get("dew_point_2m"))
    vpd = finite(weather.get("vapour_pressure_deficit"))
    pressure = finite(weather.get("pressure_msl"))
    precip = finite(weather.get("precipitation"))
    rain = finite(weather.get("rain"))
    snowfall = finite(weather.get("snowfall"))
    wind = finite(weather.get("wind_speed_10m"))
    gust = finite(weather.get("wind_gusts_10m"))
    direction = finite(weather.get("wind_direction_10m"))
    cloud = finite(weather.get("cloud_cover"))
    cloud_low = finite(weather.get("cloud_cover_low"))
    cloud_mid = finite(weather.get("cloud_cover_mid"))
    cloud_high = finite(weather.get("cloud_cover_high"))
    solar = finite(weather.get("shortwave_radiation"))
    direct_solar = finite(weather.get("direct_radiation"))
    diffuse_solar = finite(weather.get("diffuse_radiation"))
    dni = finite(weather.get("direct_normal_irradiance"))
    sunshine = finite(weather.get("sunshine_duration"))
    et0 = finite(weather.get("et0_fao_evapotranspiration"))
    is_day = finite(weather.get("is_day"))
    t = temp if temp is not None else 18.0
    rh = humidity if humidity is not None else 60.0
    at = apparent if apparent is not None else t
    dp = dew_point if dew_point is not None else t - 5.0
    pr = max(0.0, precip if precip is not None else 0.0)
    liquid_rain = max(0.0, rain if rain is not None else pr)
    snow = max(0.0, snowfall if snowfall is not None else 0.0)
    wi = max(0.0, wind if wind is not None else 0.0)
    gust_value = max(wi, gust if gust is not None else wi)
    cl = cloud if cloud is not None else 50.0
    cl_low = cloud_low if cloud_low is not None else cl
    cl_mid = cloud_mid if cloud_mid is not None else cl
    cl_high = cloud_high if cloud_high is not None else cl
    sr = max(0.0, solar if solar is not None else 0.0)
    dr = max(0.0, direct_solar if direct_solar is not None else 0.0)
    dfr = max(0.0, diffuse_solar if diffuse_solar is not None else 0.0)
    dni_value = max(0.0, dni if dni is not None else dr)
    sun_hours = max(0.0, sunshine if sunshine is not None else 0.0) / 3600.0
    evap = max(0.0, et0 if et0 is not None else 0.0)
    t24 = previous_24h_temp if previous_24h_temp is not None else t
    t72 = previous_72h_temp if previous_72h_temp is not None else t
    heating = max(0.0, 18.0 - t)
    cooling = max(0.0, t - 22.0)
    direction_radians = math.radians(direction % 360.0) if direction is not None else 0.0
    saturation_pressure = 0.6108 * math.exp((17.27 * t) / (t + 237.3))
    vpd_value = vpd if vpd is not None else max(0.0, saturation_pressure * (1.0 - rh / 100.0))
    return [
        t, heating / 10.0, max(0.0, 15.0 - t) / 10.0,
        cooling / 10.0, max(0.0, t - 25.0) / 10.0, max(0.0, t - 28.0) / 10.0,
        (heating / 10.0) ** 2, (cooling / 10.0) ** 2,
        rh / 100.0, ((rh - 60.0) / 40.0) ** 2,
        at, (dp - 10.0) / 10.0, (t - dp) / 10.0, vpd_value,
        ((pressure if pressure is not None else 1013.0) - 1013.0) / 20.0,
        math.log1p(pr), math.log1p(liquid_rain), math.log1p(snow),
        wi / 10.0, gust_value / 10.0, max(0.0, gust_value - wi) / 10.0,
        math.sin(direction_radians), math.cos(direction_radians),
        cl / 100.0, cl_low / 100.0, cl_mid / 100.0, cl_high / 100.0,
        math.log1p(sr) / 6.0, math.log1p(dr) / 6.0, math.log1p(dfr) / 6.0,
        math.log1p(dni_value) / 6.0, sun_hours, evap,
        (t24 - 18.0) / 10.0, (t72 - 18.0) / 10.0,
        (t - t24) / 10.0, (t - t72) / 10.0,
        1.0 if is_day is None else is_day,
        1.0 if temp is None else 0.0,
        1.0 if humidity is None else 0.0,
        1.0 if solar is None else 0.0,
        1.0 if dew_point is None else 0.0,
        1.0 if wind is None else 0.0,
    ]

def lookup_weather(weather_map: dict[datetime, dict[str, float]], stamp: datetime) -> dict[str, float] | None:
    return weather_map.get(stamp.replace(minute=0, second=0, microsecond=0))


def series_features(stamp: datetime, series: dict[datetime, float],
                    weather_map: dict[datetime, dict[str, float]],
                    holidays: set[date]) -> list[float] | None:
    """Causal load/weather features: every lag is strictly before the target hour."""
    lag1 = series.get(stamp - timedelta(hours=1))
    lag6 = series.get(stamp - timedelta(hours=6))
    lag24 = series.get(stamp - timedelta(hours=24))
    lag48 = series.get(stamp - timedelta(hours=48))
    lag168 = series.get(stamp - timedelta(hours=168))
    lag336 = series.get(stamp - timedelta(hours=336))
    if lag24 is None or lag168 is None:
        return None

    recent_24 = [series.get(stamp - timedelta(hours=lag)) for lag in range(1, 25)]
    previous_24 = [series.get(stamp - timedelta(hours=lag)) for lag in range(25, 49)]
    recent_values = [value for value in recent_24 if value is not None]
    previous_values = [value for value in previous_24 if value is not None]
    mean_recent = float(statistics.mean(recent_values)) if len(recent_values) >= 18 else lag24
    mean_previous = float(statistics.mean(previous_values)) if len(previous_values) >= 18 else lag168
    lag_blend = lag168 * 0.70 + lag24 * 0.20 + (lag336 if lag336 is not None else lag168) * 0.10

    current_weather = lookup_weather(weather_map, stamp) or {}
    def trailing_temperature(hours: int) -> float | None:
        values = []
        for lag in range(1, hours + 1):
            past = lookup_weather(weather_map, stamp - timedelta(hours=lag))
            value = finite(past.get("temperature_2m")) if past else None
            if value is not None:
                values.append(value)
        return float(statistics.mean(values)) if len(values) >= math.ceil(hours * 0.70) else None

    previous_24h_temp = trailing_temperature(24)
    previous_72h_temp = trailing_temperature(72)
    features = calendar_features(stamp, holidays) + [
        lag1 if lag1 is not None else lag24,
        lag6 if lag6 is not None else lag24,
        lag24, lag48 if lag48 is not None else lag168,
        lag168, lag336 if lag336 is not None else lag168,
        lag_blend, lag24 - lag168, mean_recent, mean_previous,
        mean_recent - mean_previous,
        (lag24 / lag168 if lag168 else 1.0),
    ] + weather_features(current_weather, previous_24h_temp, previous_72h_temp)

    # Heating/cooling sensitivity differs by broad time-of-day, especially
    # around morning and evening peaks. Keep interactions compact and regularized.
    temperature = finite(current_weather.get("temperature_2m"))
    t = temperature if temperature is not None else 18.0
    heating, cooling = max(0.0, 18.0 - t) / 10.0, max(0.0, t - 22.0) / 10.0
    hour_band = stamp.hour // 4
    features += [
        (heating if hour_band == band else 0.0) for band in range(6)
    ] + [
        (cooling if hour_band == band else 0.0) for band in range(6)
    ]
    return features

def calendar_profile(samples: list[dict]) -> dict:
    buckets: dict[str, list[float]] = defaultdict(list)
    weekday_buckets: dict[str, list[float]] = defaultdict(list)
    hour_buckets: dict[str, list[float]] = defaultdict(list)
    for row in samples:
        stamp, value = parse_dt(row.get("time")), finite(row.get("demand"))
        if stamp is None or value is None:
            continue
        day_type = "holiday" if row.get("holiday") else ("weekend" if stamp.weekday() >= 5 else "weekday")
        buckets[f"{stamp.month}|{day_type}|{stamp.hour}"].append(value)
        weekday_buckets[f"{stamp.weekday()}|{stamp.hour}"].append(value)
        hour_buckets[str(stamp.hour)].append(value)
    return {
        "monthDayHour": {key: float(statistics.median(values)) for key, values in buckets.items()},
        "weekdayHour": {key: float(statistics.median(values)) for key, values in weekday_buckets.items()},
        "hour": {key: float(statistics.median(values)) for key, values in hour_buckets.items()},
        "overall": float(statistics.median([float(row["demand"]) for row in samples])) if samples else 0.0,
    }


def calendar_predict(model: dict, stamp: datetime, holidays: set[date]) -> float:
    day_type = "holiday" if stamp.date() in holidays else ("weekend" if stamp.weekday() >= 5 else "weekday")
    keys = (f"{stamp.month}|{day_type}|{stamp.hour}", f"{stamp.weekday()}|{stamp.hour}", str(stamp.hour))
    for key, bucket in ((keys[0], model["monthDayHour"]), (keys[1], model["weekdayHour"]), (keys[2], model["hour"])):
        if key in bucket:
            return max(0.0, float(bucket[key]))
    return max(0.0, float(model.get("overall", 0.0)))


def lag_predict(series: dict[datetime, float], stamp: datetime, fallback: float) -> float:
    lag24, lag168 = series.get(stamp - timedelta(hours=24)), series.get(stamp - timedelta(hours=168))
    lag336 = series.get(stamp - timedelta(hours=336))
    available = []
    if lag24 is not None:
        available.append((0.20, lag24))
    if lag168 is not None:
        available.append((0.60, lag168))
    if lag336 is not None:
        available.append((0.20, lag336))
    if not available:
        return fallback
    total = sum(weight for weight, _ in available)
    return max(0.0, sum(weight * value for weight, value in available) / total)


def solve_linear(matrix: list[list[float]], vector: list[float]) -> list[float]:
    n = len(vector)
    augmented = [matrix[i][:] + [vector[i]] for i in range(n)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda row: abs(augmented[row][col]))
        if abs(augmented[pivot][col]) < 1e-10:
            augmented[pivot][col] = 1e-10
        if pivot != col:
            augmented[col], augmented[pivot] = augmented[pivot], augmented[col]
        divisor = augmented[col][col]
        for j in range(col, n + 1):
            augmented[col][j] /= divisor
        for row in range(n):
            if row == col:
                continue
            factor = augmented[row][col]
            if factor == 0:
                continue
            for j in range(col, n + 1):
                augmented[row][j] -= factor * augmented[col][j]
    return [augmented[i][n] for i in range(n)]


def fit_ridge(samples: list[dict], demand_map: dict[datetime, float],
              weather_map: dict[datetime, dict[str, float]], holidays: set[date]) -> dict | None:
    x_rows, targets = [], []
    # A distributed sample keeps the normal-equation solve bounded on each refresh.
    stride = max(1, math.ceil(len(samples) / 1000))
    for row in samples[::stride]:
        stamp, value = parse_dt(row.get("time")), finite(row.get("demand"))
        if stamp is None or value is None:
            continue
        vector = series_features(stamp, demand_map, weather_map, holidays)
        if vector is not None:
            x_rows.append(vector)
            targets.append(value)
    if not x_rows:
        return None
    minimum_samples = max(240, len(x_rows[0]) * 4)
    if len(x_rows) < minimum_samples:
        return None
    model = standardized_ridge(x_rows, targets, ridge_ratio=0.14)
    if model:
        model["featureCount"] = len(x_rows[0])
        model["minimumSamples"] = minimum_samples
        model["featureVersion"] = "calendar+hour-band+thermal-hinges+causal-load-lags-v2"
    return model

def ridge_predict(model: dict | None, stamp: datetime, series: dict[datetime, float],
                  weather_map: dict[datetime, dict[str, float]], holidays: set[date], fallback: float) -> float:
    if not model:
        return fallback
    vector = series_features(stamp, series, weather_map, holidays)
    if vector is None:
        return fallback
    z = [(vector[i] - model["means"][i]) / model["scales"][i] for i in range(len(vector))]
    predicted_z = sum(z[i] * model["coefficients"][i] for i in range(len(z)))
    return max(0.0, model["targetMean"] + model["targetScale"] * predicted_z)


def fit_lightgbm(samples: list[dict], demand_map: dict[datetime, float],
                   weather_map: dict[datetime, dict[str, float]],
                   holidays: set[date]) -> dict | None:
    """Fit a regularized LightGBM load model on causal calendar/weather/lag features."""
    if lgb is None:
        return None
    x_rows, targets = [], []
    # Keep every fold bounded while preserving chronological coverage.
    stride = max(1, math.ceil(len(samples) / 1800))
    for row in samples[::stride]:
        stamp, value = parse_dt(row.get("time")), finite(row.get("demand"))
        if stamp is None or value is None:
            continue
        vector = series_features(stamp, demand_map, weather_map, holidays)
        if vector is not None and all(math.isfinite(item) for item in vector):
            x_rows.append(vector)
            targets.append(value)
    if not x_rows:
        return None
    minimum_samples = max(300, len(x_rows[0]) * 4)
    if len(x_rows) < minimum_samples:
        return None
    feature_matrix = np.asarray(x_rows, dtype=np.float32)
    target_vector = np.asarray(targets, dtype=np.float32)
    train_data = lgb.Dataset(feature_matrix, label=target_vector, free_raw_data=True)
    estimator = lgb.train(
        {
            "objective": "regression_l1",
            "metric": "l1",
            "boosting_type": "gbdt",
            "learning_rate": 0.035,
            "num_leaves": 15,
            "max_depth": 5,
            "min_data_in_leaf": 32,
            "feature_fraction": 0.85,
            "feature_fraction_seed": 42,
            "bagging_fraction": 0.85,
            "bagging_freq": 1,
            "bagging_seed": 42,
            "lambda_l1": 0.35,
            "lambda_l2": 5.0,
            "verbosity": -1,
            "num_threads": 1,
            "deterministic": True,
            "force_col_wise": True,
            "seed": 42,
        },
        train_data,
        num_boost_round=110,
    )
    return {
        "booster": estimator,
        "trainingSamples": len(x_rows),
        "featureCount": len(x_rows[0]),
        "minimumSamples": minimum_samples,
        "featureVersion": "calendar+causal-load-lags+thermal-weather-v3",
    }


def lightgbm_predict(model: dict | None, stamp: datetime,
                     series: dict[datetime, float],
                     weather_map: dict[datetime, dict[str, float]],
                     holidays: set[date], fallback: float) -> float:
    if not model or model.get("booster") is None:
        return fallback
    vector = series_features(stamp, series, weather_map, holidays)
    if vector is None:
        return fallback
    try:
        prediction = float(model["booster"].predict([vector])[0])
    except (ValueError, TypeError, KeyError):
        return fallback
    return max(0.0, prediction) if math.isfinite(prediction) else fallback



def standardized_ridge(x_rows: list[list[float]], targets: list[float], ridge_ratio: float = 0.08) -> dict | None:
    if not x_rows or not targets or len(x_rows) != len(targets):
        return None
    width = len(x_rows[0])
    if width == 0 or any(len(row) != width for row in x_rows):
        return None
    means = [sum(row[i] for row in x_rows) / len(x_rows) for i in range(width)]
    scales = []
    for i in range(width):
        variance = sum((row[i] - means[i]) ** 2 for row in x_rows) / max(1, len(x_rows) - 1)
        scales.append(math.sqrt(variance) if variance > 1e-9 else 1.0)
    target_mean = sum(targets) / len(targets)
    target_variance = sum((v - target_mean) ** 2 for v in targets) / max(1, len(targets) - 1)
    target_scale = math.sqrt(target_variance) if target_variance > 1e-9 else 1.0
    normal, rhs = [[0.0] * width for _ in range(width)], [0.0] * width
    for row, target in zip(x_rows, targets):
        z = [(row[i] - means[i]) / scales[i] for i in range(width)]
        y = (target - target_mean) / target_scale
        for i in range(width):
            rhs[i] += z[i] * y
            for j in range(i, width):
                normal[i][j] += z[i] * z[j]
    ridge = max(4.0, len(x_rows) * ridge_ratio)
    for i in range(width):
        for j in range(i):
            normal[i][j] = normal[j][i]
        normal[i][i] += ridge
    return {"means": means, "scales": scales, "targetMean": target_mean,
            "targetScale": target_scale, "coefficients": solve_linear(normal, rhs),
            "trainingSamples": len(x_rows)}


def standardized_predict(model: dict | None, features: list[float], fallback: float) -> float:
    if not model or len(features) != len(model.get("means", [])):
        return fallback
    z = [(features[i] - model["means"][i]) / model["scales"][i] for i in range(len(features))]
    return max(0.0, model["targetMean"] + model["targetScale"] *
               sum(z[i] * model["coefficients"][i] for i in range(len(z))))


def haida_weather_features(stamp: datetime,
                           weather_map: dict[datetime, dict[str, float]]) -> list[float]:
    """Hourly WE regressors with nonlinear thermal response and 72-hour memory."""
    wx = lookup_weather(weather_map, stamp) or {}
    temp = finite(wx.get("temperature_2m"))
    previous_temperatures = []
    for lag in range(1, 73):
        past = lookup_weather(weather_map, stamp - timedelta(hours=lag))
        past_temp = finite(past.get("temperature_2m")) if past else None
        if past_temp is not None:
            previous_temperatures.append(past_temp)
    recent_24 = previous_temperatures[:24]
    previous_24h_mean = float(statistics.mean(recent_24)) if len(recent_24) >= 16 else (temp if temp is not None else 18.0)
    previous_72h_mean = float(statistics.mean(previous_temperatures)) if len(previous_temperatures) >= 48 else (temp if temp is not None else 18.0)
    t = temp if temp is not None else 18.0
    normalized = (t - 18.0) / 10.0
    nonlinear_temperature = [
        1.0, normalized, normalized ** 2, normalized ** 3,
        math.exp(-(((t - 8.0) / 10.0) ** 2)),
        math.exp(-(((t - 27.0) / 10.0) ** 2)),
    ]
    return nonlinear_temperature + weather_features(wx, previous_24h_mean, previous_72h_mean)

def haida_daytype_key(stamp: datetime, holidays: set[date]) -> str:
    if stamp.date() in holidays or stamp.date() + timedelta(days=1) in holidays:
        return "holiday"
    special = special_period(stamp)
    if special:
        return f"special-{special}"
    if stamp.weekday() == 5:
        return "saturday"
    if stamp.weekday() == 6:
        return "sunday"
    return "weekday"


def fit_haida_variant(rows: list[dict], weather_map: dict[datetime, dict[str, float]],
                      holidays: set[date], trend_form: str,
                      feature_cache: dict[datetime, list[float]] | None = None) -> dict:
    """Fit 24 hourly WE + DTW + TR equations, then estimate the DTH multiplier."""
    valid = [parse_dt(row.get("time")) for row in rows]
    valid = [stamp for stamp in valid if stamp is not None]
    if not valid:
        return {"trendForm": trend_form, "hours": {}, "trainedHours": 0}

    years = sorted({stamp.year for stamp in valid})
    first_year = years[0]
    by_hour: dict[int, list[tuple[datetime, float, list[float]]]] = defaultdict(list)
    for row in rows:
        stamp, demand = parse_dt(row.get("time")), finite(row.get("demand"))
        if stamp is None or demand is None:
            continue
        features = feature_cache.get(stamp) if feature_cache is not None else None
        if features is None:
            features = haida_weather_features(stamp, weather_map)
        by_hour[stamp.hour].append((stamp, demand, features))

    hourly_models = {}
    for hour, observations in by_hour.items():
        observations.sort(key=lambda item: item[0])
        # The expanded weather response has many correlated terms. Ridge
        # regularization stabilizes the fit; require at least two observations
        # per feature (and never fewer than 120) for each clock hour.
        minimum_observations = max(120, len(observations[0][2]) * 2)
        if len(observations) < minimum_observations:
            continue
        weather_model = standardized_ridge(
            [item[2] for item in observations],
            [item[1] for item in observations],
            ridge_ratio=0.22,
        )
        if not weather_model:
            continue

        # DTW_h: weekday category effects are additive deviations around WE_h.
        weather_predictions = [
            standardized_predict(weather_model, features, target)
            for _stamp, target, features in observations
        ]
        residual_by_weekday: dict[int, list[float]] = defaultdict(list)
        for (stamp, target, _features), weather_value in zip(observations, weather_predictions):
            if stamp.weekday() < 5 and stamp.date() not in holidays:
                residual_by_weekday[stamp.weekday()].append(target - weather_value)
        daytype_weekday = {}
        for weekday in range(5):
            residuals = residual_by_weekday.get(weekday, [])
            raw = float(statistics.median(residuals)) if residuals else 0.0
            daytype_weekday[str(weekday)] = raw * len(residuals) / (len(residuals) + 12.0)

        after_daytype = []
        for (stamp, target, _features), weather_value in zip(observations, weather_predictions):
            dtw = daytype_weekday.get(str(stamp.weekday()), 0.0) if stamp.weekday() < 5 and stamp.date() not in holidays else 0.0
            after_daytype.append((stamp, target, max(1.0, weather_value + dtw), weather_value, dtw))

        # TR_h: compare additive annual offsets and multiplicative year-level
        # trend factors. Shrink each year's estimate toward the reference level.
        residual_by_year: dict[int, list[float]] = defaultdict(list)
        ratio_by_year: dict[int, list[float]] = defaultdict(list)
        for stamp, target, base, _weather_value, _dtw in after_daytype:
            residual_by_year[stamp.year].append(target - base)
            if base > 0:
                ratio_by_year[stamp.year].append(target / base)
        additive_trend = {}
        for year in years:
            values = residual_by_year.get(year, [])
            raw = float(statistics.median(values)) if values else 0.0
            shrink = len(values) / (len(values) + 48.0)
            additive_trend[str(year)] = raw * shrink
        reference_ratio = float(statistics.median(ratio_by_year.get(first_year, [1.0])))
        if not math.isfinite(reference_ratio) or reference_ratio <= 0:
            reference_ratio = 1.0
        multiplicative_trend = {}
        for year in years:
            ratios = ratio_by_year.get(year, [])
            raw = float(statistics.median(ratios)) / reference_ratio if ratios else 1.0
            shrink = len(ratios) / (len(ratios) + 48.0)
            multiplicative_trend[str(year)] = clamp(1.0 + (raw - 1.0) * shrink, 0.80, 1.20)

        # DTH_h: non-weekday day-type multiplier relative to the weekday base.
        dth_ratios: dict[str, list[float]] = defaultdict(list)
        for stamp, target, base, _weather_value, _dtw in after_daytype:
            key = haida_daytype_key(stamp, holidays)
            if key == "weekday" or base <= 0:
                continue
            if trend_form == "additive":
                denominator = base + additive_trend.get(str(stamp.year), 0.0)
            else:
                denominator = base * multiplicative_trend.get(str(stamp.year), 1.0)
            if denominator > 0:
                dth_ratios[key].append(target / denominator)
        dth_factor = {}
        for key, ratios in dth_ratios.items():
            raw = float(statistics.median(ratios))
            shrink = len(ratios) / (len(ratios) + 18.0)
            dth_factor[key] = clamp(1.0 + (raw - 1.0) * shrink, 0.70, 1.30)

        hourly_models[str(hour)] = {
            "weatherModel": weather_model,
            "weekdayEffects": daytype_weekday,
            "additiveTrend": additive_trend,
            "multiplicativeTrend": multiplicative_trend,
            "daytypeMultipliers": dth_factor,
            "sampleCount": len(observations),
        }
    return {
        "trendForm": trend_form, "years": years, "hours": hourly_models,
        "trainedHours": len(hourly_models), "minimumSamplesPerHour": 120,
    }


def haida_predict_variant(model: dict, stamp: datetime,
                          weather_map: dict[datetime, dict[str, float]],
                          holidays: set[date], fallback: float,
                          feature_cache: dict[datetime, list[float]] | None = None) -> float:
    hour_model = model.get("hours", {}).get(str(stamp.hour))
    if not hour_model:
        return fallback
    features = feature_cache.get(stamp) if feature_cache is not None else None
    if features is None:
        features = haida_weather_features(stamp, weather_map)
    weather_value = standardized_predict(
        hour_model["weatherModel"], features, fallback
    )
    dtw = 0.0
    if stamp.weekday() < 5 and stamp.date() not in holidays:
        dtw = float(hour_model["weekdayEffects"].get(str(stamp.weekday()), 0.0))
    base = max(0.0, weather_value + dtw)
    year_key = str(stamp.year)
    if model.get("trendForm") == "additive":
        trend = float(hour_model["additiveTrend"].get(year_key, 0.0))
        level = max(0.0, base + trend)
    else:
        trend = float(hour_model["multiplicativeTrend"].get(year_key, 1.0))
        level = max(0.0, base * trend)
    daytype = haida_daytype_key(stamp, holidays)
    multiplier = float(hour_model["daytypeMultipliers"].get(daytype, 1.0))
    return max(0.0, level * multiplier)


def fit_haida_hourly(samples: list[dict], weather_map: dict[datetime, dict[str, float]],
                     holidays: set[date]) -> dict:
    """Select additive/multiplicative TR on a chronological inner holdout."""
    ordered = sorted(
        [row for row in samples if parse_dt(row.get("time")) is not None and finite(row.get("demand")) is not None],
        key=lambda row: row["time"],
    )
    if len(ordered) < 48:
        return {"trendForm": "additive", "variants": {}, "trainedHours": 0,
                "selectionMetrics": {"additive": None, "multiplicative": None}}
    holdout_count = max(48, min(len(ordered) // 4, 24 * 14))
    split = max(24 * 14, len(ordered) - holdout_count)
    if split >= len(ordered):
        split = max(24, int(len(ordered) * 0.8))
    train, holdout = ordered[:split], ordered[split:]
    # The inner holdout must never use the held-out actual as its fallback.
    # Build this fallback only from the earlier training window.
    inner_calendar = calendar_profile([
        {**row, "holiday": parse_dt(row["time"]).date() in holidays}
        for row in train if parse_dt(row.get("time")) is not None
    ])
    # Weather features are independent of the additive/multiplicative
    # trend variant. Compute them once per timestamp and reuse them for both
    # inner-holdout fits, both full-data fits, and holdout predictions.
    feature_cache: dict[datetime, list[float]] = {}
    for row in ordered:
        stamp = parse_dt(row.get("time"))
        if stamp is not None and stamp not in feature_cache:
            feature_cache[stamp] = haida_weather_features(stamp, weather_map)

    selection = {}
    for form in ("additive", "multiplicative"):
        candidate = fit_haida_variant(train, weather_map, holidays, form, feature_cache)
        errors = []
        for row in holdout:
            stamp = parse_dt(row["time"])
            actual = float(row["demand"])
            baseline = calendar_predict(inner_calendar, stamp, holidays)
            prediction = haida_predict_variant(
                candidate, stamp, weather_map, holidays, baseline, feature_cache
            )
            errors.append(abs(actual - prediction))
        selection[form] = statistics.mean(errors) if errors else float("inf")
    selected = min(("additive", "multiplicative"), key=lambda form: selection[form])
    variants = {
        form: fit_haida_variant(ordered, weather_map, holidays, form, feature_cache)
        for form in ("additive", "multiplicative")
    }
    chosen = variants[selected]
    trained_hours = chosen.get("trainedHours", 0)
    if trained_hours == 0:
        selected = "untrained"
    return {
        "trendForm": selected, "variants": variants,
        "trainedHours": trained_hours,
        "selectionMetrics": {key: round(value, 4) if math.isfinite(value) else None
                             for key, value in selection.items()},
    }


def haida_predict(model: dict, stamp: datetime,
                  weather_map: dict[datetime, dict[str, float]],
                  holidays: set[date], fallback: float) -> float:
    selected = model.get("trendForm", "additive")
    variant = model.get("variants", {}).get(selected, {})
    if not variant:
        return fallback
    return haida_predict_variant(variant, stamp, weather_map, holidays, fallback)


WEIGHT_RELATIVE_ERROR_LIMIT = 1.20
VALIDATION_CACHE_VERSION = "rolling72-five-model-oof-horizon-gate-v3"


def weighted_errors(errors_by_model: dict[str, list[float]]) -> dict[str, float]:
    """Blend only models whose out-of-fold MAE is within 20% of the best model.

    A weak candidate must receive exactly zero weight. A small positive floor
    makes poor models contaminate every ensemble, even when backtests show
    they are materially worse than the lag baseline.
    """
    usable = {
        name: statistics.mean(values)
        for name, values in errors_by_model.items()
        if values and name in MODEL_NAMES
    }
    if not usable:
        return dict(NEUTRAL_WEIGHTS)
    best_error = min(float(error) for error in usable.values())
    eligible = {
        name: float(error)
        for name, error in usable.items()
        if float(error) <= best_error * WEIGHT_RELATIVE_ERROR_LIMIT
    }
    if not eligible:
        winner = min(usable, key=usable.get)
        eligible = {winner: float(usable[winner])}
    inverse = {
        name: 1.0 / max(0.5, error)
        for name, error in eligible.items()
    }
    total = sum(inverse.values()) or 1.0
    return {
        name: inverse.get(name, 0.0) / total
        for name in MODEL_NAMES
    }


def best_deployment_fallback(candidate_metrics: dict[str, dict]) -> str:
    """Choose the best single OOF model; never default to calendar if lag is better."""
    available = {
        name: finite(values.get("mae"))
        for name, values in candidate_metrics.items()
        if name in MODEL_NAMES and isinstance(values, dict)
        and finite(values.get("mae")) is not None
    }
    if not available:
        return "calendar"
    best_name = min(available, key=available.get)
    calendar_mae = available.get("calendar")
    best_mae = available[best_name]
    return best_name if calendar_mae is None or best_mae <= calendar_mae else "calendar"


def best_deployment_by_horizon(candidate_metrics_by_horizon: dict[str, dict[str, dict]]) -> dict[str, str]:
    """Choose the best validated single model independently for each 24-hour horizon."""
    buckets = ("1-24h", "25-48h", "49-72h")
    return {
        bucket: best_deployment_fallback(candidate_metrics_by_horizon.get(bucket, {}))
        for bucket in buckets
    }


def conformal_abs_quantile(values: list[float], coverage: float = 0.90) -> float | None:
    """Finite-sample split-conformal quantile of absolute residuals."""
    if not values:
        return None
    ordered = sorted(abs(value) for value in values)
    rank = min(len(ordered), max(1, math.ceil((len(ordered) + 1) * coverage)))
    return float(ordered[rank - 1])


def metrics(actuals: list[float], predictions: list[float]) -> dict:
    errors = [abs(a - p) for a, p in zip(actuals, predictions)]
    pct = [e / a * 100 for a, e in zip(actuals, errors) if a > 0]
    smape_values = [
        200.0 * error / (abs(actual) + abs(prediction))
        for actual, prediction, error in zip(actuals, predictions, errors)
        if abs(actual) + abs(prediction) > 0
    ]
    total_actual = sum(abs(value) for value in actuals)
    signed_errors = [p - a for a, p in zip(actuals, predictions)]
    return {"mae": round(mean_or_none(errors), 3) if errors else None,
            "rmse": round(math.sqrt(statistics.mean([e * e for e in errors])), 3) if errors else None,
            "mape": round(mean_or_none(pct), 3) if pct else None,
            "smape": round(mean_or_none(smape_values), 3) if smape_values else None,
            "wape": round(sum(errors) / total_actual * 100, 3) if total_actual > 0 else None,
            "bias": round(mean_or_none(signed_errors), 3) if signed_errors else None,
            "errorP80": round(percentile(errors, 0.80), 3) if errors else None,
            "errorP90": round(conformal_abs_quantile(errors, 0.90), 3) if errors else None,
            "samples": len(errors)}

def fit_candidates(samples: list[dict], area_weather: dict[datetime, dict[str, float]],
                   holidays: set[date]) -> tuple[dict, dict | None, dict, dict | None, dict[datetime, float]]:
    demand_map: dict[datetime, float] = {}
    for row in samples:
        stamp, value = parse_dt(row.get("time")), finite(row.get("demand"))
        if stamp is not None and value is not None:
            demand_map[stamp.replace(minute=0, second=0, microsecond=0)] = value
    calendar = calendar_profile([{**row, "holiday": (parse_dt(row.get("time")).date() in holidays)}
                                 for row in samples if parse_dt(row.get("time"))])
    ridge = fit_ridge(samples, demand_map, area_weather, holidays)
    haida = fit_haida_hourly(samples, area_weather, holidays)
    lightgbm = fit_lightgbm(samples, demand_map, area_weather, holidays)
    return calendar, ridge, haida, lightgbm, demand_map


def predict_path(start: datetime, horizon: int, weather_map: dict[datetime, dict[str, float]],
                 holidays: set[date], calendar_model: dict, ridge_model: dict | None,
                 haida_model: dict, lightgbm_model: dict | None,
                 demand_map: dict[datetime, float]) -> dict[str, list[float]]:
    candidates = {name: dict(demand_map) for name in MODEL_NAMES}
    outputs = {name: [] for name in MODEL_NAMES}
    for step in range(horizon):
        stamp = start + timedelta(hours=step)
        weather = lookup_weather(weather_map, stamp)
        cal = calendar_predict(calendar_model, stamp, holidays)
        for name in MODEL_NAMES:
            series = candidates[name]
            if name == "calendar":
                pred = cal
            elif name == "lag":
                pred = lag_predict(series, stamp, cal)
            elif name == "ridge":
                pred = ridge_predict(ridge_model, stamp, series, weather_map, holidays, cal)
            elif name == "haida":
                pred = haida_predict(haida_model, stamp, weather_map, holidays, cal)
            else:
                pred = lightgbm_predict(lightgbm_model, stamp, series, weather_map, holidays, cal)
            outputs[name].append(pred)
            series[stamp] = pred
    return outputs

def rolling_backtest(samples: list[dict], weather_map: dict[datetime, dict[str, float]],
                     now: datetime, area: str | None = None,
                     weather_vintages: dict[str, list[dict]] | None = None) -> dict:
    stamps = [parse_dt(row.get("time")) for row in samples]
    valid_stamps = sorted(set(stamp for stamp in stamps if stamp is not None))
    empty = {"status": "insufficient-history", "reason": None, "folds": 0, "samples": 0,
             "mae": None, "mape": None, "smape": None, "rmse": None,
             "errorP80": None, "errorP90": None, "candidateMetrics": {},
             "byHorizon": {}, "weightsByHorizon": {},
             "historyCoverage": {}, "minimumFoldCount": 3}
    if not valid_stamps:
        empty["reason"] = "有効な時刻付き需要実績がありません"
        return empty
    latest, earliest = max(valid_stamps), min(valid_stamps)
    span_hours = max(1, int((latest - earliest).total_seconds() // 3600) + 1)
    recent_cutoff = latest - timedelta(days=14)
    recent_samples = sum(1 for stamp in valid_stamps if recent_cutoff <= stamp <= latest)
    recent_coverage = recent_samples / (24 * 14)
    overall_coverage = len(valid_stamps) / span_hours
    source_counts: dict[str, int] = defaultdict(int)
    for row in samples:
        stamp = parse_dt(row.get("time"))
        demand_value = finite(row.get("demand"))
        if stamp is not None and demand_value is not None and demand_value > 0:
            source_counts[str(row.get("source") or "unknown")] += 1
    empty["historyCoverage"] = {
        "uniqueHourlySamples": len(valid_stamps),
        "firstTime": stamp_text(earliest),
        "lastTime": stamp_text(latest),
        "spanHours": span_hours,
        "spanDays": round(span_hours / 24.0, 2),
        "sourceCounts": dict(sorted(source_counts.items())),
        "overallCoveragePercent": round(overall_coverage * 100, 2),
        "recent14dSamples": recent_samples,
        "recent14dCoveragePercent": round(recent_coverage * 100, 2),
        "minimumSpanDays": 17,
        "minimumRecent14dCoveragePercent": 75,
    }
    if span_hours < 24 * 17:
        empty["reason"] = f"履歴期間が不足（{span_hours / 24.0:.1f}日／最低17日）"
        return empty
    if len(valid_stamps) < 24 * 16:
        empty["reason"] = f"有効な時間値が不足（{len(valid_stamps)}件／最低384件）"
        return empty
    if recent_coverage < 0.75:
        empty["reason"] = f"直近14日間の実績カバレッジが不足（{recent_coverage * 100:.1f}%／最低75%）"
        return empty
    first_origin = earliest + timedelta(days=14)
    last_origin = latest.replace(hour=0, minute=0) - timedelta(hours=72)
    origin_days = []
    if (latest - earliest).days >= 365:
        # For long archives, score the model across multiple seasons as well
        # as the recent month. Otherwise weights would mostly learn one season.
        seasonal_and_recent_offsets = (330, 255, 180, 105, 45, 28, 21, 14, 7, 3)
        for days_back in seasonal_and_recent_offsets:
            candidate = latest.replace(hour=0, minute=0) - timedelta(days=days_back)
            if first_origin <= candidate <= last_origin:
                origin_days.append(candidate)
    else:
        # Retain weekly folds while the archive is still shorter than one year.
        cursor = max(first_origin, latest - timedelta(days=98)).replace(hour=0, minute=0)
        while cursor <= last_origin:
            origin_days.append(cursor)
            cursor += timedelta(days=7)
        if last_origin >= first_origin and (not origin_days or last_origin - origin_days[-1] >= timedelta(days=5)):
            origin_days.append(last_origin)
    origin_days = sorted(set(origin_days))[-12:]
    rows_by_stamp = {parse_dt(row["time"]): row for row in samples if parse_dt(row.get("time")) is not None}
    holidays = holiday_calendar(earliest.date(), latest.date() + timedelta(days=5))
    folds = []
    weather_vintage_fold_count = 0
    weather_climatology_fold_count = 0
    weather_vintage_total_hours = 0
    for origin in origin_days:
        train = [row for row in samples if (stamp := parse_dt(row.get("time"))) is not None and stamp < origin]
        train_recent_count = sum(
            1 for row in train
            if (stamp := parse_dt(row.get("time"))) is not None
            and origin - timedelta(days=14) <= stamp < origin
        )
        if len(train) < 240 or train_recent_count < int(24 * 14 * 0.75):
            continue
        actuals = {}
        horizon_counts = {"1-24h": 0, "25-48h": 0, "49-72h": 0}
        for step in range(FORECAST_HOURS):
            stamp = origin + timedelta(hours=step)
            row = rows_by_stamp.get(stamp)
            if row is not None and finite(row.get("demand")) is not None:
                actuals[stamp_text(stamp)] = float(row["demand"])
                bucket = "1-24h" if step < 24 else ("25-48h" if step < 48 else "49-72h")
                horizon_counts[bucket] += 1
        # A fold is valid only when every forecast horizon has sufficient
        # observed actuals. A single dense first day must not validate 72 hours.
        if len(actuals) < 54 or any(count < 18 for count in horizon_counts.values()):
            continue
        fold_weather, weather_source, vintage_hours = backtest_weather_map(
            weather_map, origin, area, weather_vintages
        )
        if vintage_hours:
            weather_vintage_fold_count += 1
            weather_vintage_total_hours += vintage_hours
        else:
            weather_climatology_fold_count += 1
        cal, ridge, haida, lightgbm, demand_map = fit_candidates(train, fold_weather, holidays)
        predictions = predict_path(
            origin, FORECAST_HOURS, fold_weather, holidays, cal, ridge, haida, lightgbm, demand_map
        )
        fold_regimes = {
            stamp_text(origin + timedelta(hours=step)): forecast_regime(
                origin + timedelta(hours=step),
                lookup_weather(fold_weather, origin + timedelta(hours=step)),
                holidays,
            )
            for step in range(FORECAST_HOURS)
        }
        folds.append({"origin": stamp_text(origin), "actuals": actuals,
                      "horizonCounts": horizon_counts, "weatherSource": weather_source,
                      "weatherVintageHours": vintage_hours, "regimes": fold_regimes,
                      "predictions": {name: {stamp_text(origin + timedelta(hours=i)): value
                                             for i, value in enumerate(predictions[name])}
                                      for name in MODEL_NAMES}})
        print(
            f"[BACKTEST] {area or 'area'} fold {len(folds)}/{len(origin_days)} "
            f"origin={stamp_text(origin)} samples={len(actuals)} "
            f"weather={weather_source} vintageHours={vintage_hours}"
        )
    if len(folds) < 3:
        empty["status"] = "insufficient-folds"
        empty["reason"] = f"有効な72時間バックテストfoldが不足（{len(folds)}件／最低3件）"
        empty["availableFolds"] = len(folds)
        empty["foldOrigins"] = [fold["origin"] for fold in folds]
        empty["foldCoverage"] = [{"origin": fold["origin"], **fold["horizonCounts"]} for fold in folds]
        return empty

    candidate_errors = {name: [] for name in MODEL_NAMES}
    candidate_errors_by_horizon = {
        bucket: {name: [] for name in MODEL_NAMES}
        for bucket in ("1-24h", "25-48h", "49-72h")
    }
    candidate_errors_by_regime = {
        regime: {name: [] for name in MODEL_NAMES}
        for regime in ("normal", "cold", "hot", "holiday")
    }
    candidate_metrics = {}
    candidate_actuals_by_horizon = {
        bucket: [] for bucket in ("1-24h", "25-48h", "49-72h")
    }
    candidate_predictions_by_horizon = {
        bucket: {name: [] for name in MODEL_NAMES}
        for bucket in ("1-24h", "25-48h", "49-72h")
    }
    for name in MODEL_NAMES:
        actuals, predictions = [], []
        for fold in folds:
            origin = parse_dt(fold["origin"])
            for key, actual in fold["actuals"].items():
                prediction = fold["predictions"][name].get(key)
                if prediction is None:
                    continue
                actuals.append(actual); predictions.append(prediction)
                candidate_errors[name].append(abs(actual - prediction))
                stamp = parse_dt(key)
                horizon = int((stamp - origin).total_seconds() // 3600) + 1
                bucket = "1-24h" if horizon <= 24 else ("25-48h" if horizon <= 48 else "49-72h")
                candidate_errors_by_horizon[bucket][name].append(abs(actual - prediction))
                candidate_actuals_by_horizon[bucket].append(actual)
                candidate_predictions_by_horizon[bucket][name].append(prediction)
                regime = fold["regimes"].get(key, "normal")
                candidate_errors_by_regime[regime][name].append(abs(actual - prediction))
        candidate_metrics[name] = metrics(actuals, predictions)
    candidate_metrics_by_horizon = {
        bucket: {
            name: metrics(
                candidate_actuals_by_horizon[bucket],
                candidate_predictions_by_horizon[bucket][name],
            )
            for name in MODEL_NAMES
        }
        for bucket in ("1-24h", "25-48h", "49-72h")
    }
    candidate_best_models_by_horizon = best_deployment_by_horizon(candidate_metrics_by_horizon)

    print(
        f"[BACKTEST] {area or 'area'} candidate MAPE: " +
        " / ".join(
            f"{name}={candidate_metrics[name].get('mape')}"
            for name in MODEL_NAMES
        )
    )
    long_weights = weighted_errors(candidate_errors)
    recent_folds = folds[-3:]
    recent_errors = {name: [] for name in MODEL_NAMES}
    older_errors = {name: [] for name in MODEL_NAMES}
    for fold_index, fold in enumerate(folds):
        target = recent_errors if fold_index >= len(folds) - len(recent_folds) else older_errors
        for name in MODEL_NAMES:
            for key, actual in fold["actuals"].items():
                prediction = fold["predictions"][name].get(key)
                if prediction is not None:
                    target[name].append(abs(actual - prediction))
    recent_mean = mean_or_none([v for values in recent_errors.values() for v in values])
    older_mean = mean_or_none([v for values in older_errors.values() for v in values])
    shift_ratio = recent_mean / older_mean if recent_mean is not None and older_mean and older_mean > 0 else 1.0
    shift_detected = len(folds) >= 5 and shift_ratio >= 1.15
    recent_share = 0.70 if shift_detected else (0.30 if len(folds) >= 4 else 0.0)
    recent_weights = weighted_errors(recent_errors)
    production_weights = {name: (1.0 - recent_share) * long_weights[name] + recent_share * recent_weights[name]
                          for name in MODEL_NAMES}
    weight_sum = sum(production_weights.values()) or 1.0
    production_weights = {name: value / weight_sum for name, value in production_weights.items()}

    weights_by_horizon = {}
    for bucket in ("1-24h", "25-48h", "49-72h"):
        long_horizon = weighted_errors(candidate_errors_by_horizon[bucket])
        short_errors = {name: [] for name in MODEL_NAMES}
        for fold in recent_folds:
            origin = parse_dt(fold["origin"])
            for key, actual in fold["actuals"].items():
                stamp = parse_dt(key)
                horizon = int((stamp - origin).total_seconds() // 3600) + 1
                target_bucket = "1-24h" if horizon <= 24 else ("25-48h" if horizon <= 48 else "49-72h")
                if target_bucket == bucket:
                    for name in MODEL_NAMES:
                        prediction = fold["predictions"][name].get(key)
                        if prediction is not None:
                            short_errors[name].append(abs(actual - prediction))
        short_horizon = weighted_errors(short_errors)
        blended = {name: (1.0 - recent_share) * long_horizon[name] + recent_share * short_horizon[name]
                   for name in MODEL_NAMES}
        total = sum(blended.values()) or 1.0
        weights_by_horizon[bucket] = {name: value / total for name, value in blended.items()}

    weights_by_regime = {
        regime: weighted_errors(errors)
        for regime, errors in candidate_errors_by_regime.items()
        if sum(len(values) for values in errors.values()) >= 48
    }

    # Strict forward meta-validation: for every scored fold, learn model,
    # horizon and regime weights only from earlier folds. Build interval widths
    # from previous out-of-fold ensemble residuals, then score their coverage on
    # the next unseen fold.
    actual_all, ensemble_all, baseline_all = [], [], []
    horizon_actual = {key: [] for key in ("1-24h", "25-48h", "49-72h")}
    horizon_pred = {key: [] for key in horizon_actual}
    oof_errors_by_horizon = {key: [] for key in horizon_actual}
    interval_coverage = {key: {"covered": 0, "count": 0, "radii": []} for key in horizon_actual}
    for fold_index, fold in enumerate(folds):
        prior_folds = folds[:fold_index]
        prior_errors_by_horizon = {
            bucket: {name: [] for name in MODEL_NAMES}
            for bucket in horizon_actual
        }
        prior_errors_by_regime = {
            regime: {name: [] for name in MODEL_NAMES}
            for regime in ("normal", "cold", "hot", "holiday")
        }
        prior_recent_by_horizon = {
            bucket: {name: [] for name in MODEL_NAMES}
            for bucket in horizon_actual
        }
        prior_older_by_horizon = {
            bucket: {name: [] for name in MODEL_NAMES}
            for bucket in horizon_actual
        }
        recent_origin_cut = max(0, len(prior_folds) - 3)
        for prior_index, prior in enumerate(prior_folds):
            prior_origin = parse_dt(prior["origin"])
            for key, actual in prior["actuals"].items():
                stamp = parse_dt(key)
                if not stamp or not prior_origin:
                    continue
                horizon = int((stamp - prior_origin).total_seconds() // 3600) + 1
                bucket = "1-24h" if horizon <= 24 else ("25-48h" if horizon <= 48 else "49-72h")
                regime = fold["regimes"].get(key, "normal")
                target = prior_recent_by_horizon if prior_index >= recent_origin_cut else prior_older_by_horizon
                for name in MODEL_NAMES:
                    prediction = prior["predictions"][name].get(key)
                    if prediction is not None:
                        error = abs(actual - prediction)
                        prior_errors_by_horizon[bucket][name].append(error)
                        prior_errors_by_regime[regime][name].append(error)
                        target[bucket][name].append(error)

        origin = parse_dt(fold["origin"])
        fold_errors_by_horizon = {key: [] for key in horizon_actual}
        for key, actual in fold["actuals"].items():
            stamp = parse_dt(key)
            if not stamp or not origin:
                continue
            horizon = int((stamp - origin).total_seconds() // 3600) + 1
            bucket = "1-24h" if horizon <= 24 else ("25-48h" if horizon <= 48 else "49-72h")
            regime = fold["regimes"].get(key, "normal")

            # Detect recent performance deterioration using only prior folds.
            recent_errors = [v for values in prior_recent_by_horizon.values()
                             for per_model in values.values() for v in per_model]
            older_errors = [v for values in prior_older_by_horizon.values()
                            for per_model in values.values() for v in per_model]
            recent_mean, older_mean = mean_or_none(recent_errors), mean_or_none(older_errors)
            shift_ratio_cf = recent_mean / older_mean if recent_mean is not None and older_mean and older_mean > 0 else 1.0
            short_share = 0.70 if len(prior_folds) >= 5 and shift_ratio_cf >= 1.15 else (
                0.30 if len(prior_folds) >= 4 else 0.0
            )

            long_weights_cf = weighted_errors(prior_errors_by_horizon[bucket])
            recent_weights_cf = weighted_errors(prior_recent_by_horizon[bucket])
            horizon_cf = {
                name: (1.0 - short_share) * long_weights_cf[name] + short_share * recent_weights_cf[name]
                for name in MODEL_NAMES
            }
            horizon_total = sum(horizon_cf.values()) or 1.0
            horizon_cf = {name: value / horizon_total for name, value in horizon_cf.items()}

            regime_samples = sum(len(values) for values in prior_errors_by_regime[regime].values())
            if regime_samples >= 48:
                regime_cf = weighted_errors(prior_errors_by_regime[regime])
                local_weights = {
                    name: 0.5 * horizon_cf[name] + 0.5 * regime_cf[name]
                    for name in MODEL_NAMES
                }
            else:
                local_weights = horizon_cf
            local_total = sum(local_weights.values()) or 1.0
            local_weights = {name: value / local_total for name, value in local_weights.items()}

            values = {name: fold["predictions"][name].get(key) for name in MODEL_NAMES}
            prediction = sum(local_weights[name] * values[name] for name in MODEL_NAMES if values[name] is not None)
            actual_all.append(actual); ensemble_all.append(prediction)
            baseline_all.append(values["calendar"] if values["calendar"] is not None else prediction)
            horizon_actual[bucket].append(actual); horizon_pred[bucket].append(prediction)
            fold_errors_by_horizon[bucket].append(abs(actual - prediction))

            # The interval for this fold is calibrated only from out-of-fold
            # residuals produced by folds strictly before this fold.
            radius = conformal_abs_quantile(oof_errors_by_horizon[bucket], 0.90)
            if radius is not None:
                interval_coverage[bucket]["covered"] += int(abs(actual - prediction) <= radius)
                interval_coverage[bucket]["count"] += 1
                interval_coverage[bucket]["radii"].append(radius)

        for bucket, errors in fold_errors_by_horizon.items():
            oof_errors_by_horizon[bucket].extend(errors)
    ensemble_metrics = metrics(actual_all, ensemble_all)
    baseline = metrics(actual_all, baseline_all)
    best_single_model = min(
        MODEL_NAMES,
        key=lambda name: candidate_metrics[name].get("mae")
        if candidate_metrics[name].get("mae") is not None else float("inf"),
    )
    ensemble_skill_vs_calendar = (
        (baseline["mae"] - ensemble_metrics["mae"]) / baseline["mae"] * 100.0
        if baseline.get("mae") is not None and baseline["mae"] > 0 and ensemble_metrics.get("mae") is not None
        else None
    )
    production_fallback = ensemble_skill_vs_calendar is None or ensemble_skill_vs_calendar < 0.0
    fallback_model = best_deployment_fallback(candidate_metrics) if production_fallback else None
    fallback_models_by_horizon = candidate_best_models_by_horizon if production_fallback else {}
    if production_fallback:
        # A global fallback can hide different winners at 1-24h, 25-48h and
        # 49-72h. Select each deployed horizon from its own out-of-fold errors.
        production_weights = {
            name: (1.0 if name == fallback_model else 0.0)
            for name in MODEL_NAMES
        }
        weights_by_horizon = {
            bucket: {
                name: (1.0 if name == fallback_models_by_horizon[bucket] else 0.0)
                for name in MODEL_NAMES
            }
            for bucket in ("1-24h", "25-48h", "49-72h")
        }
        # Regime weights were not independently cross-validated after this
        # horizon-level fallback; do not re-blend them at production time.
        weights_by_regime = {}

        deployed_actuals, deployed_predictions = [], []
        deployed_horizon_actuals = {bucket: [] for bucket in ("1-24h", "25-48h", "49-72h")}
        deployed_horizon_predictions = {bucket: [] for bucket in ("1-24h", "25-48h", "49-72h")}
        for fold in folds:
            origin = parse_dt(fold["origin"])
            for key, actual in fold["actuals"].items():
                stamp = parse_dt(key)
                horizon = int((stamp - origin).total_seconds() // 3600) + 1
                bucket = "1-24h" if horizon <= 24 else ("25-48h" if horizon <= 48 else "49-72h")
                selected_model = fallback_models_by_horizon[bucket]
                prediction = fold["predictions"][selected_model].get(key)
                if prediction is None:
                    continue
                deployed_actuals.append(actual)
                deployed_predictions.append(prediction)
                deployed_horizon_actuals[bucket].append(actual)
                deployed_horizon_predictions[bucket].append(prediction)
        deployed_metrics = metrics(deployed_actuals, deployed_predictions)
        deployed_by_horizon = {
            bucket: metrics(deployed_horizon_actuals[bucket], deployed_horizon_predictions[bucket])
            for bucket in ("1-24h", "25-48h", "49-72h")
        }
    else:
        deployed_metrics = ensemble_metrics
        deployed_by_horizon = {
            bucket: metrics(horizon_actual[bucket], horizon_pred[bucket])
            for bucket in ("1-24h", "25-48h", "49-72h")
        }
    result = dict(deployed_metrics)
    interval_by_horizon = {
        key: {
            "targetCoverage": 0.90,
            "observedCoverage": round(
                interval_coverage[key]["covered"] / interval_coverage[key]["count"], 4
            ) if interval_coverage[key]["count"] else None,
            "samples": interval_coverage[key]["count"],
            "meanRadius": round(mean_or_none(interval_coverage[key]["radii"]), 3)
                if interval_coverage[key]["radii"] else None,
        }
        for key in interval_coverage
    }
    interval_total = sum(value["count"] for value in interval_coverage.values())
    interval_hits = sum(value["covered"] for value in interval_coverage.values())
    skill_vs_calendar = (
        (baseline["mae"] - result["mae"]) / baseline["mae"] * 100.0
        if baseline.get("mae") is not None and baseline["mae"] > 0 and result.get("mae") is not None
        else None
    )
    result.update({
        "status": "validated", "reason": None, "folds": len(folds),
        "baselineMae": baseline["mae"], "baselineMetrics": baseline,
        "skillVsCalendarMaePercent": round(skill_vs_calendar, 3) if skill_vs_calendar is not None else None,
        "adaptiveEnsembleMetrics": ensemble_metrics,
        "adaptiveEnsembleSkillVsCalendarMaePercent": (
            round(ensemble_skill_vs_calendar, 3) if ensemble_skill_vs_calendar is not None else None
        ),
        "bestSingleModel": best_single_model,
        "productionFallback": production_fallback,
        "productionFallbackModel": fallback_model,
        "productionFallbackModelsByHorizon": fallback_models_by_horizon,
        "productionFallbackReason": (
            "adaptive-ensemble-did-not-beat-calendar; deployed-horizon-specific-candidates"
            if production_fallback else None
        ),
        "historyCoverage": empty["historyCoverage"], "minimumFoldCount": 3,
        "foldCoverage": [{"origin": fold["origin"], **fold["horizonCounts"]} for fold in folds],
        "intervalCalibration": {
            "targetCoverage": 0.90,
            "observedCoverage": round(interval_hits / interval_total, 4) if interval_total else None,
            "samples": interval_total, "byHorizon": interval_by_horizon,
            "evaluation": "previous-fold-only residual quantiles",
        },
        "candidateMetrics": candidate_metrics,
        "candidateMetricsByHorizon": candidate_metrics_by_horizon,
        "candidateBestModelsByHorizon": candidate_best_models_by_horizon,
        "productionByHorizon": deployed_by_horizon,
        "ensembleWeights": production_weights,
        "recentWeights": recent_weights, "weightsByHorizon": weights_by_horizon,
        "weightsByRegime": weights_by_regime,
        "regimeSampleCounts": {regime: sum(len(values) for values in errors.values())
                               for regime, errors in candidate_errors_by_regime.items()},
        "distributionShiftDetected": shift_detected, "recentVsLongErrorRatio": round(shift_ratio, 3),
        "recentWeightShare": round(recent_share, 3),
        "bestModel": min(MODEL_NAMES, key=lambda name: candidate_metrics[name]["mae"]
                         if candidate_metrics[name]["mae"] is not None else float("inf")),
        "byHorizon": deployed_by_horizon,
        "foldOrigins": [fold["origin"] for fold in folds],
        "evaluation": "rolling-origin 72h · strictly forward cross-fitted adaptive weights",
        "intervalMethod": "90% finite-sample conformal absolute residual interval from rolling-origin forecasts",
        "weatherValidation": {
            "method": "forecast-vintage archive where available; otherwise train-only causal climatology",
            "forecastVintageFolds": weather_vintage_fold_count,
            "causalClimatologyFolds": weather_climatology_fold_count,
            "forecastVintageHours": weather_vintage_total_hours,
            "lookAheadWeatherLeakage": False,
        },
    })
    return result

def future_weather_by_area(weather_payload: dict, area: str, now: datetime) -> dict[datetime, dict[str, float]]:
    regions = weather_payload.get("regions", []) if isinstance(weather_payload, dict) else []
    region = next((row for row in regions if isinstance(row, dict) and row.get("area") == area), None)
    if not region:
        return {}
    models = region.get("sources", {}).get("open_meteo", {}).get("models", {})
    if not isinstance(models, dict):
        models = {}
    collected: dict[datetime, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for model in models.values():
        if not isinstance(model, dict) or model.get("status") != "ok":
            continue
        model_checked = parse_dt(model.get("checkedAt"))
        if model_checked is None or (now.replace(tzinfo=None) - model_checked).total_seconds() > WEATHER_VINTAGE_MAX_AGE_HOURS * 3600:
            continue
        for row in model.get("hourly", []) if isinstance(model.get("hourly"), list) else []:
            if not isinstance(row, dict):
                continue
            stamp = parse_dt(row.get("time"))
            if stamp is None:
                continue
            stamp = stamp.replace(minute=0, second=0, microsecond=0)
            for field in WEATHER_FIELDS + ("precipitation_probability",):
                value = finite(row.get(field))
                if value is not None:
                    collected[stamp][field].append(value)

    # MET Norway is an independent national forecast source. Its compact feed
    # has hourly near-term points and coarser later points; use exact timestamps
    # only and let the numerical-model ensemble fill intervening hours.
    met_no = region.get("sources", {}).get("met_no", {})
    met_checked = parse_dt(met_no.get("checkedAt")) if isinstance(met_no, dict) else None
    met_age = ((now.replace(tzinfo=None) - met_checked).total_seconds() / 3600.0
               if met_checked else float("inf"))
    if isinstance(met_no, dict) and met_no.get("status") == "ok" and 0 <= met_age <= 4.5:
        for row in met_no.get("hourly", []) if isinstance(met_no.get("hourly"), list) else []:
            if not isinstance(row, dict):
                continue
            stamp = parse_dt(row.get("time"))
            if stamp is None:
                continue
            stamp = stamp.replace(minute=0, second=0, microsecond=0)
            for source_field, target_field in (
                ("temperature_2m", "temperature_2m"),
                ("relative_humidity_2m", "relative_humidity_2m"),
                ("wind_speed_10m", "wind_speed_10m"),
                ("wind_direction_10m", "wind_direction_10m"),
                ("precipitation", "precipitation"),
                ("precipitation_probability", "precipitation_probability"),
            ):
                value = finite(row.get(source_field))
                if value is not None:
                    collected[stamp][target_field].append(value)
    result = {}
    for stamp, fields in collected.items():
        row = {field: float(statistics.median(values)) for field, values in fields.items() if values}
        row["weatherModels"] = len(fields.get("temperature_2m", []))
        row["weatherRanges"] = {
            field: {"min": min(values), "max": max(values), "spread": max(values) - min(values)}
            for field, values in fields.items() if len(values) >= 2
        }
        result[stamp] = row
    return result


def archive_weather_forecast_vintage(weather_payload: dict, now: datetime) -> int:
    """Persist one compact regional forecast-vintage snapshot per six-hour issue window."""
    archive_dir = ROOT / "weather_forecast_history"
    archive_dir.mkdir(parents=True, exist_ok=True)
    added = 0
    regions = weather_payload.get("regions", []) if isinstance(weather_payload, dict) else []
    for area in AREAS:
        region = next((row for row in regions if isinstance(row, dict) and row.get("area") == area), None)
        if not region:
            continue
        models = region.get("sources", {}).get("open_meteo", {}).get("models", {})
        if not isinstance(models, dict):
            continue
        issue_candidates = [
            parse_dt(model.get("checkedAt"))
            for model in models.values()
            if isinstance(model, dict) and model.get("status") == "ok" and parse_dt(model.get("checkedAt"))
        ]
        met_no = region.get("sources", {}).get("met_no", {})
        met_issue = parse_dt(met_no.get("checkedAt")) if isinstance(met_no, dict) and met_no.get("status") == "ok" else None
        if met_issue is not None:
            issue_candidates.append(met_issue)
        if not issue_candidates:
            continue
        issued_at = max(issue_candidates)
        age_hours = (now.replace(tzinfo=None) - issued_at).total_seconds() / 3600.0
        if age_hours < -0.1 or age_hours > WEATHER_VINTAGE_MAX_AGE_HOURS:
            continue
        bucket_hour = (issued_at.hour // WEATHER_VINTAGE_INTERVAL_HOURS) * WEATHER_VINTAGE_INTERVAL_HOURS
        issue_bucket = issued_at.replace(hour=bucket_hour, minute=0, second=0, microsecond=0)
        issue_day = issue_bucket.strftime("%Y%m%d")
        path = archive_dir / f"{issue_day}.json.gz"
        payload = gzip_json(path, {}) if path.exists() else {}
        snapshots = payload.get("snapshots", []) if isinstance(payload, dict) else []
        if not isinstance(snapshots, list):
            snapshots = []
        if any(
            isinstance(item, dict) and item.get("area") == area and item.get("issueBucket") == stamp_text(issue_bucket)
            for item in snapshots
        ):
            continue
        future = future_weather_by_area(weather_payload, area, now)
        rows = []
        first_valid = now.replace(tzinfo=None, minute=0, second=0, microsecond=0)
        last_valid = issued_at + timedelta(hours=72)
        for stamp, values in sorted(future.items()):
            if stamp < first_valid or stamp > last_valid:
                continue
            item = {"time": stamp_text(stamp)}
            for field in WEATHER_FIELDS + ("precipitation_probability",):
                value = finite(values.get(field))
                if value is not None:
                    item[field] = round(value, 4)
            item["weatherModels"] = int(values.get("weatherModels", 0))
            ranges = values.get("weatherRanges", {})
            if isinstance(ranges, dict):
                item["weatherRanges"] = ranges
            if len(item) > 2:
                rows.append(item)
        if len(rows) < 24:
            continue
        snapshots.append({
            "area": area, "issueBucket": stamp_text(issue_bucket),
            "issuedAt": stamp_text(issued_at), "forecasts": rows,
        })
        write_gzip_json(path, {
            "schemaVersion": 1, "date": issue_day, "snapshots": snapshots,
            "updatedAt": now.isoformat(timespec="seconds"),
        })
        added += 1

    cutoff = now.replace(tzinfo=None) - timedelta(days=WEATHER_VINTAGE_RETENTION_DAYS)
    for path in archive_dir.glob("*.json.gz"):
        try:
            file_day = datetime.strptime(path.stem, "%Y%m%d")
        except ValueError:
            continue
        if file_day < cutoff.replace(hour=0, minute=0, second=0, microsecond=0):
            path.unlink(missing_ok=True)
    return added


def load_weather_forecast_vintages(now: datetime) -> dict[str, list[dict]]:
    """Load recent archived forecasts, grouped by area and sorted by issue time."""
    archive_dir = ROOT / "weather_forecast_history"
    result: dict[str, list[dict]] = {area: [] for area in AREAS}
    cutoff = now.replace(tzinfo=None) - timedelta(days=WEATHER_VINTAGE_RETENTION_DAYS)
    for path in sorted(archive_dir.glob("*.json.gz")):
        payload = gzip_json(path, {})
        snapshots = payload.get("snapshots", []) if isinstance(payload, dict) else []
        for snapshot in snapshots if isinstance(snapshots, list) else []:
            if not isinstance(snapshot, dict) or snapshot.get("area") not in result:
                continue
            issue = parse_dt(snapshot.get("issuedAt"))
            if issue is None or issue < cutoff or issue > now.replace(tzinfo=None) + timedelta(minutes=5):
                continue
            result[snapshot["area"]].append(snapshot)
    for area in AREAS:
        result[area].sort(key=lambda row: row.get("issuedAt", ""))
    return result


def select_archived_forecast_weather(area: str | None, origin: datetime,
                                     weather_vintages: dict[str, list[dict]] | None) -> dict[datetime, dict]:
    """Select the most recent forecast snapshot that was genuinely available at origin."""
    if not area or not weather_vintages:
        return {}
    eligible = []
    for snapshot in weather_vintages.get(area, []):
        issue = parse_dt(snapshot.get("issuedAt"))
        if issue is None or issue > origin:
            continue
        age = (origin - issue).total_seconds() / 3600.0
        if 0 <= age <= WEATHER_VINTAGE_MAX_AGE_HOURS:
            eligible.append((issue, snapshot))
    if not eligible:
        return {}
    _issue, selected = max(eligible, key=lambda pair: pair[0])
    result = {}
    rows = selected.get("forecasts", [])
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        stamp = parse_dt(row.get("time"))
        if stamp is None or not origin <= stamp < origin + timedelta(hours=FORECAST_HOURS):
            continue
        result[stamp.replace(minute=0, second=0, microsecond=0)] = {
            key: value for key, value in row.items() if key != "time"
        }
    return result


def causal_climatology_forecast(weather_history: dict[datetime, dict[str, float]],
                                origin: datetime, horizon: int = FORECAST_HOURS) -> dict[datetime, dict[str, float]]:
    """Forecast weather using only observations strictly before origin."""
    history = sorted(
        ((stamp, row) for stamp, row in weather_history.items() if stamp < origin and isinstance(row, dict)),
        key=lambda item: item[0],
    )
    if not history:
        return {}
    result: dict[datetime, dict[str, float]] = {}
    for step in range(horizon):
        target = origin + timedelta(hours=step)
        target_doy = target.timetuple().tm_yday
        output: dict[str, float] = {}
        for field in WEATHER_FIELDS:
            observations = [
                (stamp, finite(row.get(field)))
                for stamp, row in history
                if stamp.hour == target.hour and finite(row.get(field)) is not None
            ]
            if not observations:
                continue
            seasonal = []
            for stamp, value in observations:
                if stamp.year >= target.year:
                    continue
                distance = abs(stamp.timetuple().tm_yday - target_doy)
                distance = min(distance, 366 - distance)
                if distance <= 21:
                    seasonal.append((stamp, float(value)))
            if len(seasonal) >= 3:
                values = seasonal[-15:]
                weights = [1.0 / (1.0 + max(0, target.year - stamp.year)) for stamp, _ in values]
            else:
                recent = [
                    (stamp, value) for stamp, value in observations
                    if 0 <= (origin - stamp).days <= 42
                ]
                values = recent[-8:] if recent else observations[-4:]
                weights = [
                    1.0 / (1.0 + (origin - stamp).total_seconds() / (24.0 * 3600.0 * 14.0))
                    for stamp, _ in values
                ]
            if field == "wind_direction_10m":
                sin_mean = sum(weight * math.sin(math.radians(value)) for weight, (_, value) in zip(weights, values))
                cos_mean = sum(weight * math.cos(math.radians(value)) for weight, (_, value) in zip(weights, values))
                output[field] = (math.degrees(math.atan2(sin_mean, cos_mean)) + 360.0) % 360.0
            elif field == "weather_code":
                output[field] = float(statistics.median(value for _, value in values))
            else:
                denominator = sum(weights) or 1.0
                output[field] = sum(weight * value for weight, (_, value) in zip(weights, values)) / denominator
        if output:
            result[target] = output
    return result


def backtest_weather_map(weather_history: dict[datetime, dict[str, float]],
                         origin: datetime, area: str | None,
                         weather_vintages: dict[str, list[dict]] | None) -> tuple[dict[datetime, dict], str, int]:
    """Combine pre-origin observations with archived forecasts and causal fallback weather."""
    past = {stamp: row for stamp, row in weather_history.items() if stamp < origin}
    climatology = causal_climatology_forecast(weather_history, origin, FORECAST_HOURS)
    vintage = select_archived_forecast_weather(area, origin, weather_vintages)
    combined = dict(past)
    for step in range(FORECAST_HOURS):
        stamp = origin + timedelta(hours=step)
        row = dict(climatology.get(stamp, {}))
        row.update(vintage.get(stamp, {}))
        if row:
            combined[stamp] = row
    vintage_hours = sum(
        1 for step in range(FORECAST_HOURS)
        if (row := vintage.get(origin + timedelta(hours=step))) is not None
        and finite(row.get("temperature_2m")) is not None
    )
    source = "archived-forecast-vintage" if vintage_hours >= int(FORECAST_HOURS * 0.75) else (
        "mixed-vintage-and-causal-climatology" if vintage_hours else "causal-climatology-only"
    )
    return combined, source, vintage_hours


def validation_input_fingerprint(
    area: str,
    samples: list[dict],
    weather_history: dict[datetime, dict[str, float]],
    weather_vintages: dict[str, list[dict]] | None,
) -> str:
    """Hash only information that can affect rolling-origin folds.

    The latest fold origin is three days before the latest actual date. New
    intraday readings after midnight therefore do not alter historical folds;
    source changes to any earlier demand, weather, or as-issued forecast do.
    """
    valid_stamps = [
        stamp for row in samples
        if (stamp := parse_dt(row.get("time"))) is not None
    ]
    digest = hashlib.sha256()
    digest.update(VALIDATION_CACHE_VERSION.encode("utf-8"))
    digest.update(area.encode("utf-8"))
    if not valid_stamps:
        return digest.hexdigest()
    earliest = min(valid_stamps)
    latest = max(valid_stamps)
    latest_day = latest.replace(hour=0, minute=0, second=0, microsecond=0)
    latest_fold_origin = latest_day - timedelta(hours=72)
    # Intraday updates on the current day do not change fold origins; only the day boundary matters.
    digest.update(f"|{stamp_text(earliest)}|{latest_day.date().isoformat()}".encode())

    for row in samples:
        stamp = parse_dt(row.get("time"))
        value = finite(row.get("demand"))
        if stamp is None or value is None or stamp >= latest_day:
            continue
        digest.update(f"D|{stamp_text(stamp)}|{value:.6f}\n".encode("utf-8"))

    for stamp, values in sorted(weather_history.items()):
        if stamp >= latest_fold_origin:
            continue
        normalized = {
            key: round(float(value), 5)
            for key, raw in values.items()
            if key in WEATHER_FIELDS and (value := finite(raw)) is not None
        }
        digest.update(
            ("W|" + stamp_text(stamp) + "|" +
             json.dumps(normalized, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
        )

    for snapshot in (weather_vintages or {}).get(area, []):
        if not isinstance(snapshot, dict):
            continue
        issued_at = parse_dt(snapshot.get("issuedAt"))
        if issued_at is None or issued_at > latest_fold_origin:
            continue
        digest.update(
            ("V|" + json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
            .encode("utf-8")
        )
    return digest.hexdigest()


def forecast_area(area: str, samples: list[dict], weather_history: dict[datetime, dict[str, float]],
                  weather_payload: dict, now: datetime,
                  weather_vintages: dict[str, list[dict]] | None = None,
                  previous_area: dict | None = None) -> dict:
    if not samples:
        return {"area": area, "status": "partial", "history": [], "historyDays": 0,
                "historyHours": 0, "forecasts": [], "forecastHours": 0, "confidence": "low",
                "validation": {"status": "insufficient-history", "mae": None, "mape": None, "rmse": None, "samples": 0}}
    all_stamps = [parse_dt(row["time"]) for row in samples if parse_dt(row.get("time")) is not None]
    min_date, max_date = min(all_stamps).date(), max(all_stamps).date()
    holidays = holiday_calendar(min_date - timedelta(days=3), max_date + timedelta(days=5))
    validation_fingerprint = validation_input_fingerprint(area, samples, weather_history, weather_vintages)
    previous_validation = previous_area.get("validation") if isinstance(previous_area, dict) else None
    validation_cache_hit = bool(
        isinstance(previous_validation, dict)
        and previous_validation.get("status") == "validated"
        and previous_validation.get("validationFingerprint") == validation_fingerprint
    )
    if validation_cache_hit:
        validation = dict(previous_validation)
    else:
        validation = rolling_backtest(
            samples, weather_history, now, area=area, weather_vintages=weather_vintages
        )
        validation["validationFingerprint"] = validation_fingerprint
    weights = validation.get("ensembleWeights") or dict(NEUTRAL_WEIGHTS)
    weights_by_horizon = validation.get("weightsByHorizon") or {}
    calendar_model, ridge_model, haida_model, lightgbm_model, demand_map = fit_candidates(
        samples, weather_history, holidays
    )
    start = now.replace(tzinfo=None, minute=0, second=0, microsecond=0) + timedelta(hours=1)
    weather_future = future_weather_by_area(weather_payload, area, now)
    prediction_weather = dict(weather_history)
    prediction_weather.update(weather_future)
    series_by_model = {name: dict(demand_map) for name in MODEL_NAMES}
    forecasts = []
    for step in range(FORECAST_HOURS):
        stamp = start + timedelta(hours=step)
        weather = weather_future.get(stamp)
        cal = calendar_predict(calendar_model, stamp, holidays)
        candidates = {
            "calendar": cal,
            "lag": lag_predict(series_by_model["lag"], stamp, cal),
            "ridge": ridge_predict(ridge_model, stamp, series_by_model["ridge"], prediction_weather, holidays, cal),
            "haida": haida_predict(haida_model, stamp, prediction_weather, holidays, cal),
            "lightgbm": lightgbm_predict(
                lightgbm_model, stamp, series_by_model["lightgbm"], prediction_weather, holidays, cal
            ),
        }
        horizon_key = "1-24h" if step < 24 else ("25-48h" if step < 48 else "49-72h")
        horizon_weights = weights_by_horizon.get(horizon_key, weights)
        regime = forecast_regime(stamp, weather, holidays)
        regime_weights = (
            None if validation.get("productionFallback")
            else validation.get("weightsByRegime", {}).get(regime)
        )
        if regime_weights:
            blended = {name: 0.5 * horizon_weights.get(name, 0.0) + 0.5 * regime_weights.get(name, 0.0)
                       for name in MODEL_NAMES}
            blend_total = sum(blended.values()) or 1.0
            step_weights = {name: value / blend_total for name, value in blended.items()}
        else:
            step_weights = horizon_weights
        prediction = sum(step_weights.get(name, 0.0) * candidates[name] for name in MODEL_NAMES)
        if not math.isfinite(prediction):
            prediction = cal
        prediction = max(0.0, prediction)
        for name in MODEL_NAMES:
            series_by_model[name][stamp] = max(0.0, candidates[name])
        horizon_metrics = validation.get("byHorizon", {}).get(horizon_key, {})
        error = finite(horizon_metrics.get("errorP90"))
        if error is None:
            error = max(prediction * 0.07, 10.0)
        else:
            error = max(error * (1.0 + step / 360.0), prediction * 0.015)
        weather_ranges = weather.get("weatherRanges", {}) if weather else {}
        weather_margin = 0.0
        for weather_field in (
            "temperature_2m", "relative_humidity_2m", "dew_point_2m",
            "apparent_temperature", "precipitation", "wind_speed_10m",
            "wind_gusts_10m", "cloud_cover", "cloud_cover_low",
            "shortwave_radiation", "direct_radiation", "diffuse_radiation",
        ):
            limits = weather_ranges.get(weather_field)
            if not isinstance(limits, dict):
                continue
            for bound_name in ("min", "max"):
                shifted_weather = dict(weather)
                shifted_weather[weather_field] = limits[bound_name]
                shifted_candidates = {
                    "calendar": cal,
                    "lag": candidates["lag"],
                    "ridge": ridge_predict(ridge_model, stamp, series_by_model["ridge"], {**prediction_weather, stamp: shifted_weather}, holidays, cal),
                    "haida": haida_predict(haida_model, stamp, {**prediction_weather, stamp: shifted_weather}, holidays, cal),
                    "lightgbm": lightgbm_predict(
                        lightgbm_model, stamp, series_by_model["lightgbm"],
                        {**prediction_weather, stamp: shifted_weather}, holidays, cal
                    ),
                }
                shifted_prediction = sum(step_weights.get(name, 0.0) * shifted_candidates[name] for name in MODEL_NAMES)
                weather_margin = max(weather_margin, abs(shifted_prediction - prediction))
        error = max(error, weather_margin)
        forecasts.append({
            "time": stamp_text(stamp), "predictedDemand": round(prediction, 2),
            "lowerBound": round(max(0.0, prediction - error), 2), "upperBound": round(prediction + error, 2),
            "temperature": round(weather["temperature_2m"], 1) if weather and finite(weather.get("temperature_2m")) is not None else None,
            "relativeHumidity": round(weather["relative_humidity_2m"], 1) if weather and finite(weather.get("relative_humidity_2m")) is not None else None,
            "dewPoint": finite(weather.get("dew_point_2m")) if weather else None,
            "apparentTemperature": round(weather["apparent_temperature"], 1) if weather and finite(weather.get("apparent_temperature")) is not None else None,
            "vapourPressureDeficit": finite(weather.get("vapour_pressure_deficit")) if weather else None,
            "pressureMsl": finite(weather.get("pressure_msl")) if weather else None,
            "precipitationProbability": finite(weather.get("precipitation_probability")) if weather else None,
            "precipitation": finite(weather.get("precipitation")) if weather else None,
            "rain": finite(weather.get("rain")) if weather else None,
            "snowfall": finite(weather.get("snowfall")) if weather else None,
            "windSpeed": finite(weather.get("wind_speed_10m")) if weather else None,
            "windDirection": finite(weather.get("wind_direction_10m")) if weather else None,
            "windGusts": finite(weather.get("wind_gusts_10m")) if weather else None,
            "cloudCover": finite(weather.get("cloud_cover")) if weather else None,
            "cloudCoverLow": finite(weather.get("cloud_cover_low")) if weather else None,
            "cloudCoverMid": finite(weather.get("cloud_cover_mid")) if weather else None,
            "cloudCoverHigh": finite(weather.get("cloud_cover_high")) if weather else None,
            "shortwaveRadiation": finite(weather.get("shortwave_radiation")) if weather else None,
            "directRadiation": finite(weather.get("direct_radiation")) if weather else None,
            "diffuseRadiation": finite(weather.get("diffuse_radiation")) if weather else None,
            "directNormalIrradiance": finite(weather.get("direct_normal_irradiance")) if weather else None,
            "sunshineDuration": finite(weather.get("sunshine_duration")) if weather else None,
            "referenceEvapotranspiration": finite(weather.get("et0_fao_evapotranspiration")) if weather else None,
            "weatherModels": int(weather.get("weatherModels", 0)) if weather else 0,
            "weatherDisagreementC": round(float(weather_ranges.get("temperature_2m", {}).get("spread", 0.0)), 2),
            "weatherDisagreement": {
                "humidityPercentagePoints": round(float(weather_ranges.get("relative_humidity_2m", {}).get("spread", 0.0)), 2),
                "precipitationMm": round(float(weather_ranges.get("precipitation", {}).get("spread", 0.0)), 2),
                "shortwaveRadiationWm2": round(float(weather_ranges.get("shortwave_radiation", {}).get("spread", 0.0)), 2),
                "windSpeedKmh": round(float(weather_ranges.get("wind_speed_10m", {}).get("spread", 0.0)), 2),
            },
            "conformalError90": round(error, 2),
            "modelCandidates": {name: round(value, 2) for name, value in candidates.items()},
            "modelWeights": step_weights,
            "modelRegime": regime,
        })
    peak = max(forecasts, key=lambda row: row["predictedDemand"])
    low = min(forecasts, key=lambda row: row["predictedDemand"])
    history_days = len({row["date"] for row in samples})
    weather_days = len({stamp.date() for stamp in weather_history})
    weather_training = sum(1 for row in samples if (stamp := parse_dt(row["time"])) in weather_history)
    mape, folds = finite(validation.get("mape")), int(validation.get("folds") or 0)
    baseline_skill = finite(validation.get("skillVsCalendarMaePercent"))
    if history_days >= 180 and folds >= 8 and mape is not None and mape < 3.5 and baseline_skill is not None and baseline_skill >= 0:
        confidence = "high"
    elif history_days >= 60 and folds >= 5 and mape is not None and mape < 5.0 and baseline_skill is not None and baseline_skill >= 0:
        confidence = "medium"
    else:
        confidence = "low"
    future_weather_count = sum(row["temperature"] is not None for row in forecasts)
    warnings = []
    if history_days < 90:
        warnings.append(f"需要履歴が{history_days}日分。季節性の学習には90日以上が目安")
    if validation.get("status") != "validated":
        reason = validation.get("reason") or "時系列検証に必要な履歴が不足"
        warnings.append(f"バックテスト未確定：{reason}")
    if future_weather_count < FORECAST_HOURS:
        warnings.append(f"気温予報が{future_weather_count}/{FORECAST_HOURS}時間分")
    if ridge_model is None:
        warnings.append("ラグ付き回帰の学習件数が不足し、回帰候補は暦・ラグ基準値へフォールバック")
    if haida_model.get("trainedHours", 0) < 24:
        warnings.append(f"論文準拠の時刻別回帰は{haida_model.get('trainedHours', 0)}/24時刻を学習。不足時刻はカレンダーモデルで補完")
    if lightgbm_model is None:
        warnings.append("LightGBMは実績件数不足または依存関係未導入のため、暦モデルへフォールバック")
    if validation.get("distributionShiftDetected"):
        warnings.append("直近検証誤差が長期平均より15%以上増加。短期データを重視して配分を調整")
    if validation.get("productionFallback"):
        fallback_labels = {
            "calendar": "日種別・暦", "lag": "前日・前週ラグ",
            "ridge": "気象・需要回帰", "haida": "灰田式24時刻回帰",
            "lightgbm": "LightGBM決定木",
        }
        per_horizon = validation.get("productionFallbackModelsByHorizon") or {}
        horizon_text = " / ".join(
            f"{bucket}: {fallback_labels.get(per_horizon.get(bucket, 'calendar'), per_horizon.get(bucket, 'calendar'))}"
            for bucket in ("1-24h", "25-48h", "49-72h")
        )
        warnings.append(
            "アンサンブルが暦基準モデルを上回らなかったため、予測時間帯ごとに"
            f"時系列検証で最良の単独候補へ切り替えています（{horizon_text}）"
        )
    return {
        "area": area, "status": "ok",
        "historyStartTime": stamp_text(min(all_stamps)),
        "historyEndTime": stamp_text(max(all_stamps)),
        "lastActualTime": samples[-1]["time"],
        "lastActualDemand": samples[-1]["demand"],
        "history": [{"time": row["time"], "demand": row["demand"]} for row in samples[-48:]],
        "historyDays": history_days, "historyHours": len(samples), "weatherHistoryDays": weather_days,
        "weatherTrainingDays": len({parse_dt(row["time"]).date() for row in samples if parse_dt(row["time"]) in weather_history}),
        "weatherTrainingSamples": weather_training,
        "weatherCalibrated": bool(ridge_model is not None and weather_training >= ridge_model.get("minimumSamples", 240)),
        "heatingSensitivity": None, "coolingSensitivity": None, "trendAdjustmentPercent": 0.0,
        "validation": validation, "validationCacheHit": validation_cache_hit,
        "confidence": confidence, "modelWeights": weights,
        "bestModel": validation.get("bestModel"), "modelWeightsByHorizon": weights_by_horizon,
        "haidaTrendForm": haida_model.get("trendForm"),
        "haidaSelectionMetrics": haida_model.get("selectionMetrics", {}),
        "haidaTrainedHours": haida_model.get("trainedHours", 0),
        "ridgeTrainingSamples": ridge_model.get("trainingSamples", 0) if ridge_model else 0,
        "ridgeFeatureCount": ridge_model.get("featureCount", 0) if ridge_model else 0,
        "lightgbmTrainingSamples": lightgbm_model.get("trainingSamples", 0) if lightgbm_model else 0,
        "lightgbmFeatureCount": lightgbm_model.get("featureCount", 0) if lightgbm_model else 0,
        "forecastHours": len(forecasts),
        "peak": peak, "minimum": low, "warning": " / ".join(warnings) or None, "forecasts": forecasts,
    }


def build_forecast(demand: dict[str, list[dict]], weather_maps: dict[str, dict[datetime, dict[str, float]]],
                   weather_payload: dict, weather_meta: dict, now: datetime,
                   weather_vintages: dict[str, list[dict]] | None = None,
                   previous_forecast: dict | None = None) -> dict:
    outputs, national_by_time = [], defaultdict(list)
    previous_areas = {
        row.get("area"): row
        for row in (previous_forecast or {}).get("areas", [])
        if isinstance(row, dict) and row.get("area") in AREAS
    }
    for area in AREAS:
        output = forecast_area(
            area, demand.get(area, []), weather_maps.get(area, {}), weather_payload,
            now, weather_vintages, previous_areas.get(area)
        )
        outputs.append(output)
        for row in output.get("forecasts", []):
            national_by_time[row["time"]].append(row["predictedDemand"])
    national = [{"time": key, "predictedDemand": round(sum(values), 2), "areaCount": len(values)}
                for key, values in sorted(national_by_time.items()) if len(values) == len(AREAS)]
    all_forecasts = [row for area in outputs for row in area.get("forecasts", [])]
    return {
        "schemaVersion": 1, "generatedAt": now.isoformat(timespec="seconds"), "unit": "万kW",
        "forecastStart": all_forecasts[0]["time"] if all_forecasts else None,
        "forecastEnd": all_forecasts[-1]["time"] if all_forecasts else None,
        "horizonHours": FORECAST_HOURS, "areas": outputs,
        "areaStatus": [{"area": row["area"], "status": row["status"], "historyDays": row["historyDays"],
                        "historyHours": row["historyHours"], "historyStartTime": row.get("historyStartTime"),
                        "historyEndTime": row.get("historyEndTime"),
                        "weatherCalibrated": row["weatherCalibrated"],
                        "forecastHours": row["forecastHours"], "warning": row["warning"]} for row in outputs],
        "national": national,
        "summary": {
            "areaCount": len(outputs), "availableAreaCount": sum(row["forecastHours"] == FORECAST_HOURS for row in outputs),
            "weatherCalibratedAreaCount": sum(row["weatherCalibrated"] for row in outputs),
            "validationCacheHitAreaCount": sum(bool(row.get("validationCacheHit")) for row in outputs),
            "totalForecastPoints": len(all_forecasts), "nationalForecastPoints": len(national),
            "historyWeatherSource": weather_meta.get("source"),
            "historyWeatherRange": {"start": weather_meta.get("rangeStart"), "end": weather_meta.get("rangeEnd")},
            "historyWeatherUpdatedAt": weather_meta.get("updatedAt"), "demandHistoryRetentionDays": DEMAND_RETENTION_DAYS,
            "demandHistorySources": {
                source: sum(1 for rows in demand.values() for row in rows if row.get("source") == source)
                for source in ("OCCTO", "TSO/current archive", "TSO official native archive", "raw fallback")
            },
        },
        "model": {
            "name": "LightGBM + Haida hourly regression + adaptive ensemble",
            "description": "Five area-specific candidates: calendar, lag-24/168/336, weather-aware ridge regression, 24 independent Haida-structured hourly regressions, and regularized LightGBM gradient-boosted trees over causal lag/calendar/weather features. Each candidate is scored by the same rolling-origin 72-hour backtest; only forward-cross-fitted weights are deployed. Weights adapt by forecast horizon, recent error shift and weather/day-type regime; long archives also use seasonal rolling-origin folds. A candidate receives weight only when its out-of-fold MAE is within 20% of the best candidate; materially weaker candidates receive zero weight. If the adaptive ensemble loses to the calendar baseline, the best validated single candidate is deployed instead.",
            "methodReferences": [
                {"author": "Takeshi Haida", "year": 2009, "title": "Study on Daily Electric Load Curve Forecasting Method based on Regression Type Hourly Load Modeling with Yearly Load Trends, Day-types and Insolations", "doi": "10.1541/ieejpes.129.1477"},
                {"year": 2025, "title": "Load forecasting under distribution shift: An online quantile ensembling approach", "doi": "10.1016/j.apenergy.2025.126812"},
                {"year": 2026, "title": "Short-Term Electricity Demand Forecasting: A Comparative Evaluation of Models Based on Performance Criteria and Future Research Directions", "doi": "10.3390/pr14142265"},
                {"year": 2026, "title": "Short-Term Load Forecasting in Smart Distribution Networks: A Systematic Review of Data Analytics, Clustering Techniques, and Forecasting Models", "doi": "10.3390/en19194571"},
                {"year": 2026, "title": "Fair Benchmarking in Short-Term Load Forecasting", "doi": "10.1049/aie2.70011"},
                {"year": 2025, "title": "Forecasting load consumption: a comprehensive evaluation of deep learning and machine learning techniques", "doi": "10.1016/j.epsr.2025.111834"}
            ],
            "candidates": list(MODEL_NAMES),
            "candidateWeightRule": {
                "metric": "out-of-fold MAE",
                "maximumRelativeErrorToBest": WEIGHT_RELATIVE_ERROR_LIMIT,
                "weakerCandidateWeight": 0.0,
                "fallback": "best single candidate when adaptive ensemble loses to calendar",
            },
            "haidaEquationForms": {
                "additive": "P_h = (WE_h + DTW_h + TR_h) × DTH_h",
                "multiplicative": "P_h = (WE_h + DTW_h) × TR_h × DTH_h",
            },
            "haidaWeatherFeatures": ["hourly temperature polynomial/Gaussian response", "relative humidity", "insolation polynomial/Gaussian response", "preceding 72-hour mean temperature"],
            "weatherVariables": list(WEATHER_FIELDS),
            "historicalWeatherSource": "Open-Meteo Historical Weather API · ERA5-Seamless hourly reanalysis",
            "forecastWeatherSource": "Open-Meteo numerical-model median plus MET Norway exact-time forecast points",
            "validation": "rolling-origin 72h with strictly forward meta-weight cross-fitting, horizon-specific adaptive weights and 90% finite-sample conformal residual intervals",
            "validationWeather": "Archived forecast vintages available at each historical origin; causal train-only hourly climatology fills earlier periods. Future realized ERA5 weather is never used as a backtest input.",
            "limits": [
                "独自の参考予測であり、一般送配電事業者・OCCTOの公式需要予測ではありません。",
                "OCCTOの2016年4月以降の1時間需要実績を長期履歴として利用し、最近の公式エリア実績アーカイブと重なる時間は後者を優先します。",
                "OCCTOの過去データ取得が未完了・失敗した期間は欠損のまま扱い、需要値を推定して実績へ混ぜません。",
                "過去の気象はOpen-Meteo ERA5-Seamlessの取得可能な期間に依存し、需要と気象の両方が揃った時間だけが気象回帰の学習に有効です。",
                "降水・風・湿度・日射は候補特徴量として検証し、改善しない変数があればモデルの有効性が指標に反映されます。",
                "供給力・予備率・発電量の予測には使用しません。",
            ],
        },
    }


def self_test() -> None:
    global ROOT
    now = datetime(2026, 12, 26, 14, 30)
    start = now.replace(hour=0, minute=0) - timedelta(days=180)
    dates = holiday_calendar(start.date(), now.date() + timedelta(days=4))
    samples, series, weather = [], {}, {}
    stamp = start
    while stamp < now.replace(hour=0, minute=0):
        temp = 12 + 12 * math.sin(2 * math.pi * (stamp.timetuple().tm_yday - 110) / 365) + 5 * math.sin(2 * math.pi * (stamp.hour - 8) / 24)
        rh = 58 + 22 * math.sin(2 * math.pi * stamp.hour / 24)
        wx = {"temperature_2m": temp, "relative_humidity_2m": rh, "apparent_temperature": temp - 1.2,
              "precipitation": 0.2 if stamp.weekday() == 2 else 0, "wind_speed_10m": 3.0, "cloud_cover": 42.0,
              "shortwave_radiation": max(0, 500 * math.sin(math.pi * (stamp.hour - 6) / 12))}
        weather[stamp] = wx
        prev24, prev168 = series.get(stamp - timedelta(hours=24), 1000.0), series.get(stamp - timedelta(hours=168), 1000.0)
        demand = 1000 + 100 * math.sin(2 * math.pi * stamp.hour / 24) + 40 * math.sin(2 * math.pi * stamp.weekday() / 7)
        demand += max(0, 18 - temp) * 4 + max(0, temp - 24) * 5 + (35 if stamp.date() in dates else 0)
        demand += 0.14 * (prev24 - 1000) + 0.16 * (prev168 - 1000) + (12 if special_period(stamp) else 0)
        series[stamp] = demand
        samples.append({"time": stamp_text(stamp), "date": stamp.date().isoformat(), "demand": demand})
        stamp += timedelta(hours=1)
    holidays = holiday_calendar(start.date(), now.date() + timedelta(days=5))
    cal, ridge, haida, lightgbm, demand_map = fit_candidates(samples, weather, holidays)
    assert len(cal["hour"]) == 24 and ridge is not None
    if lgb is None:
        raise AssertionError("LightGBM must be installed for the production forecast validation")
    assert lightgbm is not None and lightgbm["trainingSamples"] >= lightgbm["minimumSamples"]
    assert ridge["featureCount"] > 60 and ridge["trainingSamples"] >= ridge["minimumSamples"]
    latest_stamp = parse_dt(samples[-1]["time"])
    causal_features = series_features(latest_stamp, demand_map, weather, holidays)
    with_future_value = dict(demand_map)
    with_future_value[latest_stamp + timedelta(hours=1)] = 99999.0
    assert causal_features == series_features(latest_stamp, with_future_value, weather, holidays)
    # Weak candidates must receive zero weight; do not force a minimum floor.
    gated_weights = weighted_errors({
        "lag": [10.0] * 72,
        "calendar": [11.0] * 72,
        "haida": [15.0] * 72,
        "lightgbm": [18.0] * 72,
        "ridge": [30.0] * 72,
    })
    assert abs(sum(gated_weights.values()) - 1.0) < 1e-9
    assert gated_weights["lag"] > 0 and gated_weights["calendar"] > 0
    assert gated_weights["haida"] == 0.0
    assert gated_weights["lightgbm"] == 0.0 and gated_weights["ridge"] == 0.0
    assert best_deployment_fallback({
        "calendar": {"mae": 20.0}, "lag": {"mae": 15.0},
        "ridge": {"mae": 30.0}, "haida": {"mae": 18.0},
        "lightgbm": {"mae": 27.0},
    }) == "lag"
    assert best_deployment_fallback({
        "calendar": {"mae": 20.0}, "lag": {"mae": 22.0},
    }) == "calendar"
    assert best_deployment_by_horizon({
        "1-24h": {"calendar": {"mae": 20.0}, "lag": {"mae": 12.0}},
        "25-48h": {"calendar": {"mae": 11.0}, "lag": {"mae": 19.0}},
        "49-72h": {"calendar": {"mae": 14.0}, "haida": {"mae": 9.0}},
    }) == {"1-24h": "lag", "25-48h": "calendar", "49-72h": "haida"}

    metric_check = metrics([100.0, 200.0], [110.0, 180.0])
    assert metric_check["wape"] == 10.0 and metric_check["bias"] == -5.0
    assert metric_check["smape"] is not None and metric_check["smape"] > 0
    assert haida["trainedHours"] == 24
    extended_weather = weather_features({
        "temperature_2m": 31.0, "relative_humidity_2m": 70.0, "dew_point_2m": 24.0,
        "wind_speed_10m": 4.0, "wind_direction_10m": 180.0, "wind_gusts_10m": 8.0,
        "cloud_cover_low": 30.0, "cloud_cover_mid": 50.0, "cloud_cover_high": 80.0,
        "direct_radiation": 100.0, "diffuse_radiation": 50.0,
        "sunshine_duration": 1800.0, "is_day": 1.0,
    })
    assert len(extended_weather) >= 40
    assert haida["trendForm"] in {"additive", "multiplicative"}
    assert set(haida["selectionMetrics"]) == {"additive", "multiplicative"}

    # A short-history regime must fall back instead of fitting 19 weather terms
    # on eight samples per hour; an abrupt holdout level shift also proves the
    # model selector uses a training-only baseline, not the held-out actual.
    short_samples, short_weather = [], {}
    short_start = datetime(2026, 10, 1)
    for index in range(24 * 10):
        short_stamp = short_start + timedelta(hours=index)
        actual = (400.0 if index >= 24 * 8 else 100.0) + short_stamp.hour
        short_samples.append({"time": stamp_text(short_stamp), "date": short_stamp.date().isoformat(),
                              "demand": actual})
        short_weather[short_stamp] = {"temperature_2m": 16.0, "relative_humidity_2m": 55.0,
                                      "shortwave_radiation": 100.0}
    short_model = fit_haida_hourly(
        short_samples, short_weather,
        holiday_calendar(short_start.date(), (short_start + timedelta(days=10)).date())
    )
    assert short_model["trendForm"] == "untrained" and short_model["trainedHours"] == 0
    assert short_model["selectionMetrics"]["additive"] > 100.0
    assert short_model["selectionMetrics"]["multiplicative"] > 100.0

    predictions = predict_path(
        now.replace(hour=0) - timedelta(days=3), 72, weather, holidays, cal, ridge, haida, lightgbm, demand_map
    )
    assert all(len(predictions[name]) == 72 for name in MODEL_NAMES)
    validation = rolling_backtest(samples, weather, now)
    assert validation["status"] == "validated" and validation["folds"] >= 3
    fingerprint = validation_input_fingerprint("東京", samples, weather, {})
    assert fingerprint == validation_input_fingerprint("東京", samples, weather, {})
    latest_sample_stamp = max(parse_dt(row["time"]) for row in samples)
    intraday_only = [dict(row) for row in samples if parse_dt(row["time"]) != latest_sample_stamp]
    intraday_only.append({
        "time": stamp_text(latest_sample_stamp),
        "date": latest_sample_stamp.date().isoformat(),
        "demand": float(samples[-1]["demand"]) + 999999.0,
    })
    assert fingerprint == validation_input_fingerprint("東京", intraday_only, weather, {})
    historical_change = [dict(row) for row in samples]
    historical_change[10]["demand"] += 1.0
    assert fingerprint != validation_input_fingerprint("東京", historical_change, weather, {})
    changed_weather = dict(weather)
    changed_weather[start] = {**weather[start], "temperature_2m": 999.0}
    assert fingerprint != validation_input_fingerprint("東京", samples, changed_weather, {})
    assert validation["samples"] > 0 and validation["mape"] is not None
    assert validation["wape"] is not None and validation["bias"] is not None
    assert set(validation["ensembleWeights"]) == set(MODEL_NAMES)
    assert set(validation["weightsByHorizon"]) == {"1-24h", "25-48h", "49-72h"}
    assert abs(sum(validation["ensembleWeights"].values()) - 1.0) < 1e-6
    assert all(abs(sum(row.values()) - 1.0) < 1e-6 for row in validation["weightsByHorizon"].values())
    assert all("errorP90" in row for row in validation["byHorizon"].values())
    sparse_validation = rolling_backtest(samples[::24], weather, now)
    assert sparse_validation["status"] == "insufficient-history"
    assert sparse_validation["reason"] is not None
    assert validation["intervalCalibration"]["targetCoverage"] == 0.90
    assert validation["intervalCalibration"]["samples"] > 0
    assert validation["intervalCalibration"]["observedCoverage"] is not None
    assert validation["baselineMetrics"]["mae"] is not None
    assert validation["skillVsCalendarMaePercent"] is not None
    assert validation["minimumFoldCount"] == 3
    assert validation["weatherValidation"]["lookAheadWeatherLeakage"] is False
    assert validation["weatherValidation"]["causalClimatologyFolds"] >= 1
    assert all(min(row[key] for key in ("1-24h", "25-48h", "49-72h")) >= 18
               for row in validation["foldCoverage"])
    assert all(abs(sum(row.values()) - 1.0) < 1e-6 for row in validation["weightsByRegime"].values())
    assert date(2026, 1, 1) in holiday_calendar(date(2026, 1, 1), date(2026, 1, 2))
    holidays_2019 = holiday_calendar(date(2019, 4, 29), date(2019, 10, 23))
    assert {date(2019, 4, 30), date(2019, 5, 1), date(2019, 5, 2), date(2019, 10, 22)}.issubset(holidays_2019)
    holidays_2020 = holiday_calendar(date(2020, 7, 1), date(2020, 10, 31))
    assert {date(2020, 7, 23), date(2020, 7, 24), date(2020, 8, 10)}.issubset(holidays_2020)
    assert date(2020, 7, 20) not in holidays_2020 and date(2020, 8, 11) not in holidays_2020 and date(2020, 10, 12) not in holidays_2020
    holidays_2021 = holiday_calendar(date(2021, 7, 1), date(2021, 10, 31))
    assert {date(2021, 7, 22), date(2021, 7, 23), date(2021, 8, 8), date(2021, 8, 9)}.issubset(holidays_2021)
    assert date(2021, 7, 19) not in holidays_2021 and date(2021, 8, 11) not in holidays_2021 and date(2021, 10, 11) not in holidays_2021
    past_weather = {
        start + timedelta(hours=i): {"temperature_2m": 10.0 + i / 24.0}
        for i in range(24 * 30)
    }
    causal_origin = start + timedelta(days=30)
    causal = causal_climatology_forecast(past_weather, causal_origin, 72)
    assert causal and all(stamp >= causal_origin and stamp not in past_weather for stamp in causal)
    polluted_weather = dict(past_weather)
    polluted_weather[causal_origin] = {"temperature_2m": 999.0}
    assert causal_climatology_forecast(polluted_weather, causal_origin, 72) == causal

    # MET Norway contributes independent exact-time observations to the forecast ensemble.
    met_issue = datetime(2026, 12, 26, 12, 5)
    met_payload = {"regions": [{
        "area": "東京",
        "sources": {
            "open_meteo": {"models": {}},
            "met_no": {
                "status": "ok", "checkedAt": met_issue.isoformat(),
                "hourly": [{
                    "time": stamp_text(met_issue.replace(minute=0) + timedelta(hours=1)),
                    "temperature_2m": 19.0, "relative_humidity_2m": 62.0,
                    "wind_speed_10m": 3.0, "wind_direction_10m": 240.0,
                    "precipitation": 0.1, "precipitation_probability": 30.0,
                }],
            },
        },
    }]}
    met_forecast = future_weather_by_area(met_payload, "東京", met_issue + timedelta(minutes=10))
    met_stamp = met_issue.replace(minute=0) + timedelta(hours=1)
    assert met_forecast[met_stamp]["temperature_2m"] == 19.0
    assert met_forecast[met_stamp]["weatherModels"] == 1

    # The archived forecast vintage can only be selected after its actual issue time.
    original_root = ROOT
    try:
        with tempfile.TemporaryDirectory() as temp:
            ROOT = Path(temp)
            issue = datetime(2026, 12, 26, 12, 5)
            wx_rows = []
            for step in range(80):
                target = issue.replace(minute=0) + timedelta(hours=step)
                wx_rows.append({
                    "time": stamp_text(target), "temperature_2m": 12.0 + step / 10.0,
                    "relative_humidity_2m": 60.0, "apparent_temperature": 11.0 + step / 10.0,
                    "precipitation": 0.0, "wind_speed_10m": 2.0, "cloud_cover": 40.0,
                    "shortwave_radiation": 100.0,
                })
            vintage_payload = {"regions": [{
                "area": area, "sources": {"open_meteo": {"models": {
                    "jma_msm": {"status": "ok", "checkedAt": issue.isoformat(), "hourly": wx_rows},
                    "ecmwf": {"status": "ok", "checkedAt": issue.isoformat(), "hourly": wx_rows},
                }}}
            } for area in AREAS]}
            assert archive_weather_forecast_vintage(vintage_payload, issue + timedelta(minutes=5)) == 9
            vintage_map = load_weather_forecast_vintages(issue + timedelta(hours=1))
            selected = select_archived_forecast_weather(
                "東京", issue.replace(minute=0) + timedelta(hours=2), vintage_map
            )
            assert selected and selected[issue.replace(minute=0) + timedelta(hours=2)]["temperature_2m"] > 12.0
            assert not select_archived_forecast_weather(
                "東京", issue.replace(minute=0) - timedelta(hours=1), vintage_map
            )
    finally:
        ROOT = original_root

    # OCCTO fills long-history gaps, monthly TSO archives replace it, and
    # complete recent raw TSO intervals have final priority over rebuilt hours.
    assert TARGET_WEATHER_HISTORY_MODEL == "era5_seamless"
    assert WEATHER_DELAY_DAYS >= 6
    assert WEATHER_MAX_CHUNKS_PER_RUN >= 1
    original_root = ROOT
    try:
        with tempfile.TemporaryDirectory() as temp:
            ROOT = Path(temp)
            occto_dir = ROOT / "occto_demand_history"
            current_dir = ROOT / "demand_history"
            raw_dir = ROOT / "power_history"
            raw_dir.mkdir(parents=True, exist_ok=True)
            official_hourly_dir = ROOT / "official_demand_history" / "hourly"
            official_hourly_dir.mkdir(parents=True, exist_ok=True)
            write_gzip_json(official_hourly_dir / "202001.json.gz", {
                "records": [
                    {"area": "東京", "time": "2020-01-01T00:00", "demand": 97.0},
                    {"area": "東京", "time": "2020-01-01T02:00", "demand": 112.0},
                ]
            })
            native_dir = ROOT / "official_demand_history"
            native_dir.mkdir(parents=True, exist_ok=True)
            write_gzip_json(native_dir / "202612.json.gz", {
                "records": [{
                    "area": "北海道", "ts": "2026-12-28 19:00", "demand": 5107.0,
                    "recordKind": "actual", "qualityStatus": "quarantined",
                    "qualityReason": "hokkaido_actual_exceeds_1000_man_kw",
                }]
            })
            write_gzip_json(occto_dir / "202001.json.gz", {
                "records": [
                    {"area": "東京", "time": "2020-01-01T00:00", "demand": 100.0},
                    {"area": "東京", "time": "2020-01-01T01:00", "demand": 105.0},
                ]
            })
            write_gzip_json(current_dir / "202001.json.gz", {
                "records": [
                    {"area": "東京", "time": "2020-01-01T00:00", "demand": 98.0},
                ]
            })
            write_gzip_json(occto_dir / "202612.json.gz", {
                "records": [
                    {"area": "北海道", "time": "2026-12-28T20:00", "demand": 420.0},
                    {"area": "北海道", "time": "2026-12-28T21:00", "demand": 421.0},
                ]
            })
            write_gzip_json(current_dir / "202612.json.gz", {
                "records": [
                    {"area": "北海道", "time": "2026-12-28T19:00", "demand": 5107.0},
                    {"area": "北海道", "time": "2026-12-28T20:00", "demand": 1099.0},
                    {"area": "北海道", "time": "2026-12-28T21:00", "demand": 1090.0},
                    {"area": "北海道", "time": "2026-12-28T22:00", "demand": 1070.0},
                ]
            })
            raw_records = []
            for hour, base in ((20, 440.0), (21, 430.0)):
                for slot in range(12):
                    raw_records.append({
                        "ts": f"2026-12-28 {hour:02d}:{slot * 5:02d}",
                        "area": "北海道", "demand": base + slot,
                        "measurementInterval": "5分値",
                        "fetchedAt": f"2026-12-28T22:{slot:02d}:00+09:00",
                    })
            # Two fresh readings cannot become an hourly average. When they
            # are far from a stale archive value, quarantine that archive point.
            raw_records.extend([
                {"ts": "2026-12-28 22:00", "area": "北海道", "demand": 418.0,
                 "measurementInterval": "5分値", "fetchedAt": "2026-12-28T22:01:00+09:00"},
                {"ts": "2026-12-28 22:05", "area": "北海道", "demand": 416.0,
                 "measurementInterval": "5分値", "fetchedAt": "2026-12-28T22:06:00+09:00"},
            ])
            (raw_dir / "202612.json").write_text(
                json.dumps({"records": raw_records}), encoding="utf-8"
            )

            loaded = load_demand_series(datetime(2026, 12, 28, 22, 10))
            tokyo = {row["time"]: row for row in loaded["東京"]}
            hokkaido = {row["time"]: row for row in loaded["北海道"]}
            assert tokyo["2020-01-01T00:00"]["demand"] == 97.0
            assert tokyo["2020-01-01T00:00"]["source"] == "TSO official native archive"
            assert tokyo["2020-01-01T01:00"]["demand"] == 105.0
            assert tokyo["2020-01-01T01:00"]["source"] == "OCCTO"
            assert tokyo["2020-01-01T02:00"]["demand"] == 112.0
            assert tokyo["2020-01-01T02:00"]["source"] == "TSO official native archive"
            assert "2026-12-28T19:00" not in hokkaido
            assert hokkaido["2026-12-28T20:00"]["demand"] == 445.5
            assert hokkaido["2026-12-28T20:00"]["source"] == "TSO raw high-resolution archive"
            assert hokkaido["2026-12-28T21:00"]["demand"] == 435.5
            assert hokkaido["2026-12-28T21:00"]["sourceSamples"] == 12
            assert "2026-12-28T22:00" not in hokkaido
    finally:
        ROOT = original_root

    self_test_forecast_history()
    print(f"[OK] forecast engine self-test: {validation['folds']} folds / {validation['samples']} samples / MAPE {validation['mape']}%")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    now = now_jst()
    demand = load_demand_series(now)
    weather_payload = safe_json(ROOT / "weather.json", {})
    if not isinstance(weather_payload, dict):
        weather_payload = {}
    weather_maps = weather_archive_maps()
    weather_meta, weather_error = refresh_weather_history(weather_payload, demand, weather_maps, now)
    archived_vintages = archive_weather_forecast_vintage(weather_payload, now)
    weather_vintages = load_weather_forecast_vintages(now)
    if archived_vintages:
        print(f"[OK] weather forecast vintages archived: {archived_vintages} area snapshots")
    previous_forecast = safe_json(ROOT / "demand_forecast.json", {})
    if not isinstance(previous_forecast, dict):
        previous_forecast = {}
    forecast = build_forecast(
        demand, weather_maps, weather_payload, weather_meta, now,
        weather_vintages, previous_forecast
    )
    if weather_error:
        forecast["weatherHistoryWarning"] = weather_error
        print(f"[WARN] weather history: {weather_error}")
    write_json(ROOT / "demand_forecast.json", forecast)
    archived_forecast_areas = archive_forecast_vintage(forecast, now, ROOT)
    comparison_status = update_forecast_comparisons(demand, now, ROOT)
    if archived_forecast_areas:
        print(f"[OK] operational demand forecast vintage archived: {archived_forecast_areas}/9 areas")
    print(f"[OK] forecast-vs-actual comparison: {comparison_status['availableDays']} days / "
          f"{comparison_status['samplesWritten']} lead-time comparisons refreshed")
    print(f"[OK] demand forecast ensemble: {forecast['summary']['availableAreaCount']}/9 areas / "
          f"{forecast['summary']['totalForecastPoints']} hours / "
          f"weather calibrated {forecast['summary']['weatherCalibratedAreaCount']}/9 / "
          f"backtest cache {forecast['summary']['validationCacheHitAreaCount']}/9 / "
          f"national {forecast['summary']['nationalForecastPoints']} hours")
    for row in forecast["areaStatus"]:
        if row["warning"]:
            print(f"[WARN] {row['area']}: {row['warning']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
