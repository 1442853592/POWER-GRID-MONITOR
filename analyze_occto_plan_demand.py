#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Audit OCCTO 02 area-demand curves against aligned official actual demand.

The 02 archive is a published planning/forecast snapshot, not ground-truth
consumption. This job therefore creates a diagnostic comparison only. It never
adds 02 values to the measured-demand training archive or the live forecast.
"""
from __future__ import annotations

import argparse
import gzip
import json
import math
import statistics
import tempfile
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
AREAS = ("北海道", "東北", "東京", "中部", "北陸", "関西", "中国", "四国", "九州")
RESERVE_DIR = ROOT / "occto_reserve_history"
POWER_HISTORY_DIR = ROOT / "power_history"
OFFICIAL_HISTORY_DIR = ROOT / "official_demand_history"
REPORT_PATH = ROOT / "occto_plan_demand_analysis.json"
MIN_5MIN_SAMPLES = 4
MIN_CALIBRATION_TRAIN_DAYS = 90
MIN_CALIBRATION_TEST_DAYS = 30


def finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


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


def parse_stamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip().replace("Z", "+00:00")
    for parser in (datetime.fromisoformat,):
        try:
            stamp = parser(raw)
            if stamp.tzinfo is not None:
                return stamp.astimezone(JST).replace(tzinfo=None, second=0, microsecond=0)
            return stamp.replace(second=0, microsecond=0)
        except ValueError:
            pass
    for pattern in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, pattern)
        except ValueError:
            continue
    return None


def parse_interval_end(target_date: str, label: str) -> datetime | None:
    try:
        day = date.fromisoformat(str(target_date))
    except ValueError:
        return None
    raw = str(label or "").strip()
    try:
        hour_text, minute_text = raw.split(":", 1)
        hour, minute = int(hour_text), int(minute_text)
    except (ValueError, TypeError):
        return None
    if minute not in (0, 30):
        return None
    if hour == 24 and minute == 0:
        return datetime.combine(day + timedelta(days=1), datetime.min.time())
    if not 0 <= hour <= 23:
        return None
    return datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=minute)


def load_plan_history(root: Path) -> tuple[dict[tuple[str, datetime], dict], dict]:
    index = load_json(root / "occto_reserve_history" / "index.json", {})
    days = index.get("days", {}) if isinstance(index, dict) else {}
    plan: dict[tuple[str, datetime], dict] = {}
    daily_counts: dict[str, dict[str, int]] = {}
    source_updated: list[str] = []
    checked_dates: list[str] = []
    complete_dates: list[str] = []
    source_rows = 0
    invalid_rows = 0

    for day_key in sorted(days):
        entry = days.get(day_key, {})
        if not isinstance(entry, dict) or "02" not in (entry.get("dataTypes") or []):
            continue
        source_info = (entry.get("sources") or {}).get("02", {})
        if not isinstance(source_info, dict):
            source_info = {}
        if source_info.get("sourceDataUpdated"):
            source_updated.append(str(source_info["sourceDataUpdated"]))
        archive_name = entry.get("file") or f"{day_key}.json"
        payload = load_json(root / "occto_reserve_history" / archive_name, {})
        source = (payload.get("sources") or {}).get("02", {}) if isinstance(payload, dict) else {}
        records = source.get("records", []) if isinstance(source, dict) else []
        if not isinstance(records, list):
            records = []
        checked_dates.append(day_key)
        per_area: dict[str, int] = defaultdict(int)
        valid_count = 0

        for row in records:
            if not isinstance(row, dict):
                invalid_rows += 1
                continue
            area = row.get("area")
            if area not in AREAS:
                continue
            end = parse_interval_end(row.get("targetDate") or day_key, row.get("time"))
            mw = finite(row.get("area_demand_mw"))
            if end is None or mw is None or mw <= 0:
                invalid_rows += 1
                continue
            start = end - timedelta(minutes=30)
            key = (area, start)
            item = {
                "area": area,
                "time": start.strftime("%Y-%m-%dT%H:%M"),
                "intervalEnd": end.strftime("%Y-%m-%dT%H:%M"),
                "date": start.date().isoformat(),
                "slot": int((start.hour * 60 + start.minute) / 30),
                "demand": mw / 10.0,  # MW -> 10,000 kW
                "source": "OCCTO 02",
            }
            # Duplicate area/time pairs are invalid for model inputs.
            if key in plan:
                invalid_rows += 1
                continue
            plan[key] = item
            per_area[area] += 1
            valid_count += 1
        source_rows += len(records)
        daily_counts[day_key] = dict(per_area)
        if all(per_area.get(area, 0) == 48 for area in AREAS):
            complete_dates.append(day_key)

    area_days = {
        area: sum(1 for counts in daily_counts.values() if counts.get(area) == 48)
        for area in AREAS
    }
    coverage = {
        "start": min(checked_dates) if checked_dates else None,
        "end": max(checked_dates) if checked_dates else None,
        "dates": len(checked_dates),
        "completeNineAreaDates": len(complete_dates),
        "sourceRows": source_rows,
        "validNineAreaIntervals": len(plan),
        "invalidOrDuplicateRows": invalid_rows,
        "expectedIntervalsPerArea": len(checked_dates) * 48,
        "areaCompleteDates": area_days,
        "sourceUpdateLatest": max(source_updated) if source_updated else None,
    }
    return plan, coverage


def interval_kind(value: Any) -> str:
    label = str(value or "").replace(" ", "")
    if "30分" in label:
        return "30min"
    if "5分" in label:
        return "5min"
    if "1時間" in label:
        return "60min"
    return "unknown"


def load_actual_samples(root: Path, plan_dates: set[str]) -> tuple[dict, dict]:
    """Load official measured TSO demand, including the native historical archive.

    30-minute points match the OCCTO 02 half-hour curve directly. Five-minute
    points are averaged only when at least four observations exist in a slot.
    One-hour points remain excluded from this half-hour comparison.
    """
    candidates: dict[tuple[str, datetime, str], dict] = {}
    input_files = 0
    input_rows = 0
    native_archive_files = 0
    native_archive_rows = 0
    unsupported_one_hour = 0

    sources = []
    for path in sorted((root / "power_history").glob("*.json")):
        sources.append((path, False))
    for path in sorted((root / "official_demand_history").glob("*.json.gz")):
        sources.append((path, True))

    def ingest(rows: Any, is_native_archive: bool) -> None:
        nonlocal input_rows, native_archive_rows, unsupported_one_hour
        for row in rows if isinstance(rows, list) else []:
            input_rows += 1
            if is_native_archive:
                native_archive_rows += 1
            if not isinstance(row, dict) or row.get("area") not in AREAS:
                continue
            if row.get("recordKind") not in (None, "actual"):
                continue
            stamp = parse_stamp(row.get("ts"))
            demand = finite(row.get("demand"))
            source_url = str(row.get("source") or row.get("sourceUrl") or "")
            # Early Shikoku monthly imports could contain headerless MW values
            # stored as 万kW. Correct only this source family and known range.
            if (
                row.get("area") == "四国"
                and "/supply_demand/csv/eria_jukyu_" in source_url
                and demand is not None
                and 1000 < demand <= 10000
            ):
                demand = round(demand * 0.1, 3)
            kind = interval_kind(row.get("measurementInterval"))
            if kind == "60min":
                unsupported_one_hour += 1
                continue
            if stamp is None or demand is None or demand <= 0 or kind not in {"5min", "30min"}:
                continue
            if stamp.date().isoformat() not in plan_dates and (stamp - timedelta(days=1)).date().isoformat() not in plan_dates:
                continue
            key = (row["area"], stamp, kind)
            fetched = str(row.get("fetchedAt") or "")
            previous = candidates.get(key)
            if previous is None or fetched >= str(previous.get("fetchedAt") or ""):
                candidates[key] = {
                    "area": row["area"], "time": stamp, "demand": demand,
                    "kind": kind, "fetchedAt": fetched,
                    "sourceName": str(row.get("sourceName") or ""),
                    "source": "official-native-archive" if is_native_archive else "power-history",
                }

    for path, is_native in sources:
        payload = load_gzip_json(path, {}) if is_native else load_json(path, {})
        rows = payload.get("records", []) if isinstance(payload, dict) else []
        input_files += 1
        if is_native:
            native_archive_files += 1
        ingest(rows, is_native)

    # Keep current snapshot support in case it is newer than the monthly raw archive.
    current = load_json(root / "data.json", {})
    current_rows = current.get("records", []) if isinstance(current, dict) else []
    ingest(current_rows, False)

    samples: dict[tuple[str, datetime], dict] = {}
    five_minute: dict[tuple[str, datetime], list[float]] = defaultdict(list)
    for item in candidates.values():
        if item["kind"] == "30min":
            key = (item["area"], item["time"])
            previous = samples.get(key)
            if previous is None or item["fetchedAt"] >= previous.get("fetchedAt", ""):
                samples[key] = item
        else:
            bucket = item["time"].replace(minute=(item["time"].minute // 30) * 30, second=0, microsecond=0)
            five_minute[(item["area"], bucket)].append(item["demand"])

    for key, values in five_minute.items():
        if key in samples or len(values) < MIN_5MIN_SAMPLES:
            continue
        samples[key] = {
            "area": key[0], "time": key[1],
            "demand": float(statistics.mean(values)),
            "kind": "5min-mean", "sampleCount": len(values),
            "sourceName": "5分実績の30分区間平均",
            "source": "official-native-archive",
        }

    stats = {
        "sourceFiles": input_files,
        "sourceRowsExamined": input_rows,
        "officialArchiveFiles": native_archive_files,
        "officialArchiveRowsExamined": native_archive_rows,
        "matchedNativeIntervals": sum(1 for row in samples.values() if row.get("kind") == "30min"),
        "matchedFiveMinuteBuckets": sum(1 for row in samples.values() if row.get("kind") == "5min-mean"),
        "unsupportedOneHourRows": unsupported_one_hour,
        "intervalConvention": "OCCTO time label is the interval end; official TSO actual uses interval start",
    }
    return samples, stats


def metrics(pairs: list[tuple[float, float]]) -> dict:
    if not pairs:
        return {
            "samples": 0, "mae": None, "rmse": None, "mape": None,
            "smape": None, "wape": None, "bias": None,
        }
    errors = [plan - actual for plan, actual in pairs]
    abs_errors = [abs(error) for error in errors]
    actual_abs = sum(abs(actual) for _plan, actual in pairs)
    return {
        "samples": len(pairs),
        "mae": round(statistics.mean(abs_errors), 4),
        "rmse": round(math.sqrt(statistics.mean(error * error for error in errors)), 4),
        "mape": round(statistics.mean(abs(error) / abs(actual) for error, (_plan, actual) in zip(errors, pairs) if actual) * 100, 4),
        "smape": round(statistics.mean(2 * abs(plan - actual) / (abs(plan) + abs(actual)) for plan, actual in pairs if abs(plan) + abs(actual)) * 100, 4),
        "wape": round(sum(abs_errors) / actual_abs * 100, 4) if actual_abs else None,
        "bias": round(statistics.mean(errors), 4),
    }


def linear_calibration(train: list[tuple[float, float]]) -> tuple[float, float] | None:
    """Fit actual = intercept + slope * OCCTO-02 using training rows only."""
    if len(train) < 2:
        return None
    xs = [pair[0] for pair in train]
    ys = [pair[1] for pair in train]
    mean_x, mean_y = statistics.mean(xs), statistics.mean(ys)
    variance = sum((x - mean_x) ** 2 for x in xs)
    if variance <= 1e-9:
        return None
    slope = sum((x - mean_x) * (y - mean_y) for x, y in train) / variance
    intercept = mean_y - slope * mean_x
    if not math.isfinite(intercept) or not math.isfinite(slope) or not 0.0 < slope < 2.0:
        return None
    return intercept, slope


def evaluate_candidate(rows: list[dict]) -> dict:
    dates = sorted({row["date"] for row in rows})
    split = int(len(dates) * 0.8)
    train_dates, test_dates = set(dates[:split]), set(dates[split:])
    base = {
        "status": "not-eligible",
        "reason": "照合済み実績日数が不足しています",
        "trainingDays": len(train_dates), "testDays": len(test_dates),
        "calibrationAppliedToForecast": False,
    }
    if len(train_dates) < MIN_CALIBRATION_TRAIN_DAYS or len(test_dates) < MIN_CALIBRATION_TEST_DAYS:
        return base
    train = [(row["plan"], row["actual"]) for row in rows if row["date"] in train_dates]
    test = [(row["plan"], row["actual"]) for row in rows if row["date"] in test_dates]
    model = linear_calibration(train)
    if model is None:
        base["reason"] = "学習期間の回帰係数が安定しません"
        return base
    intercept, slope = model
    raw_metrics = metrics(test)
    adjusted_pairs = [(intercept + slope * plan, actual) for plan, actual in test]
    adjusted_metrics = metrics(adjusted_pairs)
    improvement = None
    if raw_metrics["wape"] is not None and adjusted_metrics["wape"] is not None:
        improvement = raw_metrics["wape"] - adjusted_metrics["wape"]
    positive = improvement is not None and improvement >= 0.2 and adjusted_metrics["wape"] < raw_metrics["wape"]
    return {
        "status": "promising" if positive else "no-improvement",
        "reason": "時系列ホールドアウトでWAPE改善を確認" if positive else "時系列ホールドアウトで十分な改善を確認できません",
        "trainingDays": len(train_dates), "testDays": len(test_dates),
        "trainingSamples": len(train), "testSamples": len(test),
        "intercept": round(intercept, 6), "slope": round(slope, 6),
        "rawTest": raw_metrics, "calibratedTest": adjusted_metrics,
        "wapeImprovementPercentagePoints": round(improvement, 4) if improvement is not None else None,
        "calibrationAppliedToForecast": False,
        "evaluationNote": "計画需要の保存版と実績の事後照合。公表時点の予報ビンテージを再現した72時間予測検証ではありません。",
    }


def load_official_history_coverage(root: Path) -> dict:
    index = load_json(root / "official_demand_history" / "index.json", {})
    if not isinstance(index, dict):
        return {"updatedAt": None, "period": {}, "areas": {}}
    raw_areas = index.get("areas", {})
    areas = {}
    if isinstance(raw_areas, dict):
        for area in AREAS:
            item = raw_areas.get(area, {})
            if not isinstance(item, dict):
                item = {}
            areas[area] = {
                "daysWithActuals": int(item.get("daysWithActuals") or 0),
                "rows": int(item.get("rows") or 0),
                "firstDate": item.get("firstDate"),
                "lastDate": item.get("lastDate"),
                "targetDays": int(item.get("targetDays") or 0),
                "coveragePercent": finite(item.get("coveragePercent")),
                "quarantinedRows": int(item.get("quarantinedRows") or 0),
                "intervals": item.get("intervals") if isinstance(item.get("intervals"), dict) else {},
                "valueMin": finite(item.get("valueMin")),
                "valueMedian": finite(item.get("valueMedian")),
                "valueMax": finite(item.get("valueMax")),
            }
    return {
        "updatedAt": index.get("updatedAt"),
        "period": index.get("period") if isinstance(index.get("period"), dict) else {},
        "areas": areas,
    }


def analyze(root: Path) -> dict:
    plan, coverage = load_plan_history(root)
    plan_dates = {row["date"] for row in plan.values()}
    actual, actual_stats = load_actual_samples(root, plan_dates)
    per_area_rows: dict[str, list[dict]] = {area: [] for area in AREAS}
    by_month_area: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    total_pairs: list[tuple[float, float]] = []
    source_counts: dict[str, int] = defaultdict(int)
    source_counts_by_area: dict[str, dict[str, int]] = {area: defaultdict(int) for area in AREAS}
    for key, planned in plan.items():
        area, interval_start = key
        observed = actual.get(key)
        if not observed:
            continue
        plan_value = planned["demand"]
        actual_value = observed["demand"]
        if plan_value <= 0 or actual_value <= 0:
            continue
        row = {
            "date": interval_start.date().isoformat(),
            "time": interval_start.strftime("%Y-%m-%dT%H:%M"),
            "plan": plan_value, "actual": actual_value,
            "error": plan_value - actual_value,
        }
        per_area_rows[area].append(row)
        pair = (plan_value, actual_value)
        total_pairs.append(pair)
        by_month_area[(area, interval_start.strftime("%Y-%m"))].append(pair)
        kind = observed.get("kind", "unknown")
        source_counts[kind] += 1
        source_counts_by_area[area][kind] += 1

    area_metrics = []
    calibration = {}
    for area in AREAS:
        rows = sorted(per_area_rows[area], key=lambda row: row["time"])
        result = metrics([(row["plan"], row["actual"]) for row in rows])
        result.update({
            "area": area,
            "medianPlanDemand": round(statistics.median(row["plan"] for row in rows), 3) if rows else None,
            "medianActualDemand": round(statistics.median(row["actual"] for row in rows), 3) if rows else None,
            "matchedDays": len({row["date"] for row in rows}),
            "firstMatchedDate": rows[0]["date"] if rows else None,
            "lastMatchedDate": rows[-1]["date"] if rows else None,
            "actualSourceIntervals": dict(source_counts_by_area[area]),
        })
        area_metrics.append(result)
        calibration[area] = evaluate_candidate(rows)

    monthly = []
    for (area, month), pairs in sorted(by_month_area.items()):
        monthly.append({"area": area, "month": month, **metrics(pairs)})

    # Median 48-point profile by weekday/weekend, kept as diagnostic features.
    profile_values: dict[tuple[str, str, int], list[float]] = defaultdict(list)
    for row in plan.values():
        stamp = datetime.strptime(row["time"], "%Y-%m-%dT%H:%M")
        day_type = "weekend" if stamp.weekday() >= 5 else "weekday"
        profile_values[(row["area"], day_type, row["slot"])].append(row["demand"])
    profiles = {}
    for area in AREAS:
        profiles[area] = {}
        for day_type in ("weekday", "weekend"):
            profiles[area][day_type] = [
                round(statistics.median(profile_values[(area, day_type, slot)]), 3)
                if profile_values[(area, day_type, slot)] else None
                for slot in range(48)
            ]

    matched_samples = len(total_pairs)
    matched_days = len({row["date"] for rows in per_area_rows.values() for row in rows})
    promising_areas = [row["area"] for row in area_metrics if calibration[row["area"]]["status"] == "promising"]
    enough_for_candidate = all(calibration[area]["status"] in {"promising", "no-improvement"} for area in AREAS)
    latest_inputs = []
    for path in sorted((root / "power_history").glob("*.json")):
        payload = load_json(path, {})
        if isinstance(payload, dict) and payload.get("updated"):
            latest_inputs.append(str(payload["updated"]))
    native_index = load_json(root / "official_demand_history" / "index.json", {})
    if isinstance(native_index, dict) and native_index.get("updatedAt"):
        latest_inputs.append(str(native_index["updatedAt"]))
    data_payload = load_json(root / "data.json", {})
    if isinstance(data_payload, dict) and data_payload.get("updated"):
        latest_inputs.append(str(data_payload["updated"]))
    official_history_coverage = load_official_history_coverage(root)
    if official_history_coverage.get("updatedAt"):
        latest_inputs.append(str(official_history_coverage["updatedAt"]))
    generated = max(latest_inputs) if latest_inputs else coverage.get("sourceUpdateLatest")
    return {
        "schemaVersion": 1,
        "generatedAt": generated,
        "source": "OCCTO 02 archive + official per-area actual records",
        "unit": "万kW",
        "purpose": "計画需要曲線の品質・実績乖離を調べる独立診断。現行予測モデルには未投入。",
        "planCoverage": coverage,
        "actualCoverage": {
            **actual_stats,
            "matchedSamples": matched_samples,
            "matchedDays": matched_days,
            "firstMatchedDate": min((row["firstMatchedDate"] for row in area_metrics if row["firstMatchedDate"]), default=None),
            "lastMatchedDate": max((row["lastMatchedDate"] for row in area_metrics if row["lastMatchedDate"]), default=None),
            "matchCoveragePercent": round(matched_samples / max(1, len(plan)) * 100, 4),
            "nativeIntervalCounts": dict(source_counts),
        },
        "officialHistoryCoverage": official_history_coverage,
        "overallMetrics": metrics(total_pairs),
        "areaMetrics": area_metrics,
        "monthlyMetrics": monthly,
        "calibrationCandidates": calibration,
        "candidateSummary": {
            "promisingAreas": promising_areas,
            "allAreasEvaluated": enough_for_candidate,
            "forecastIntegration": "disabled",
            "reason": "各エリアで90日学習・30日ホールドアウトを満たし、改善を確認するまで実運用予測へは投入しません",
        },
        "profileByArea": profiles,
        "method": {
            "timeAlignment": "OCCTOの00:30等は30分区間の終了時刻として扱い、公式実績の区間開始時刻（00:00等）へ30分戻して照合",
            "unitConversion": "OCCTO エリア需要 MW ÷ 10 = 万kW。送配電実績は既存アーカイブで正規化済みの万kWを使用",
            "actualAggregation": "公式の月別・日別ネイティブ実績アーカイブを優先的に読込。30分実績は区間開始時刻で直接照合。5分実績は区間内4点以上の算術平均。1時間値や時刻・エリアが異なる値は補間しない",
            "vintageLimitation": "日別02アーカイブは保存された更新版であり、各予測起点で公表済みだった過去の版を網羅しません。したがってこの比較は事後的な計画値・実績値の照合で、運用時点を再現した予測精度とは区別します",
            "noLookAheadClaim": "02データを現行需要の教師ラベルや実績履歴へ混ぜず、別レポートとして保持します",
        },
    }


def write_report(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        handle.write(body)
        temp = handle.name
    Path(temp).replace(path)


def self_test() -> None:
    import tempfile
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        reserve = root / "occto_reserve_history"
        power = root / "power_history"
        reserve.mkdir()
        power.mkdir()
        official_history = root / "official_demand_history"
        official_history.mkdir()
        days = {}
        records = []
        for area in AREAS:
            for label, mw in (("00:30", 1000.0), ("01:00", 1100.0), ("24:00", 1200.0)):
                records.append({
                    "targetDate": "2026-12-24", "time": label, "area": area,
                    "area_demand_mw": mw, "blockNo": 1,
                })
        # Include an Okinawa row to verify it is excluded from the nine-area report.
        records.append({"targetDate": "2026-12-24", "time": "00:30", "area": "沖縄", "area_demand_mw": 700})
        (reserve / "2026-12-24.json").write_text(json.dumps({
            "schemaVersion": 1, "date": "2026-12-24",
            "sources": {"02": {"records": records, "sourceDataUpdated": "2026-12-24T23:00+09:00"}},
        }), encoding="utf-8")
        days["2026-12-24"] = {"file": "2026-12-24.json", "dataTypes": ["02"],
                              "sources": {"02": {"records": len(records)}}}
        (reserve / "index.json").write_text(json.dumps({"days": days}), encoding="utf-8")

        # The 02 00:30 value describes 00:00-00:30. Six 5-minute actuals
        # in that window average to 99.0; the next interval averages to 110.0.
        actual_rows = []
        for area in AREAS:
            for minute, value in zip((0, 5, 10, 15, 20, 25), (98, 99, 100, 99, 98, 100)):
                actual_rows.append({
                    "ts": f"2026-12-24 00:{minute:02d}", "area": area,
                    "demand": value, "measurementInterval": "5分値",
                    "recordKind": "actual", "fetchedAt": "2026-12-24T01:00+09:00",
                })
            actual_rows.append({
                "ts": "2026-12-24 00:30", "area": area,
                "demand": 110.0, "measurementInterval": "30分値",
                "recordKind": "actual", "fetchedAt": "2026-12-24T01:00+09:00",
            })
        # A legacy Shikoku archive row of 3,000 MW must compare as 300 万kW.
        actual_rows.append({
            "ts": "2026-12-24 00:00", "area": "四国",
            "demand": 3000.0, "measurementInterval": "30分値",
            "source": "https://www.yonden.co.jp/nw/supply_demand/csv/eria_jukyu_202612_08.csv",
            "recordKind": "actual", "fetchedAt": "2026-12-24T02:00+09:00",
        })
        (power / "202612.json").write_text(json.dumps({"updated": "2026-12-24T01:00+09:00", "records": actual_rows}), encoding="utf-8")
        import gzip
        native_rows = [{
            "ts": "2026-12-24 00:30", "area": "東京", "demand": 111.0,
            "measurementInterval": "30分値", "nativeIntervalMinutes": 30,
            "recordKind": "actual", "fetchedAt": "2026-12-24T02:00+09:00",
        }]
        with gzip.open(official_history / "202612.json.gz", "wt", encoding="utf-8") as handle:
            json.dump({"records": native_rows}, handle, ensure_ascii=False)

        plan, coverage = load_plan_history(root)
        assert len(plan) == len(AREAS) * 3
        assert coverage["completeNineAreaDates"] == 0  # Test fixture is intentionally partial.
        actual, actual_stats = load_actual_samples(root, {"2026-12-24"})
        assert actual[("四国", datetime(2026, 12, 24, 0, 0))]["demand"] == 300.0
        assert actual[("東京", datetime(2026, 12, 24, 0, 0))]["demand"] == 99.0
        assert actual[("東京", datetime(2026, 12, 24, 0, 30))]["demand"] == 111.0
        assert actual_stats["officialArchiveFiles"] == 1
        assert actual_stats["officialArchiveRowsExamined"] == 1
        assert plan[("東京", datetime(2026, 12, 24, 0, 0))]["demand"] == 100.0
        end_24 = parse_interval_end("2026-12-24", "24:00")
        assert end_24 == datetime(2026, 12, 25, 0, 0)
        assert (end_24 - timedelta(minutes=30)).date() == date(2026, 12, 24)

        sample_pairs = [(100.0 + i, 99.0 + i) for i in range(100)]
        metric = metrics(sample_pairs)
        assert metric["samples"] == 100 and metric["mae"] == 1.0
    print("[OK] OCCTO 02 plan-demand audit self-test: unit/time alignment, 24:00, 5min aggregation, 9-area filtering")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    payload = analyze(ROOT)
    write_report(REPORT_PATH, payload)
    coverage = payload["planCoverage"]
    actual = payload["actualCoverage"]
    print(
        "[OK] OCCTO 02 demand audit: {dates} days / {validNineAreaIntervals} plan intervals / "
        "{matchedSamples} actual matches / {matchedDays} matched days / report={path}".format(
            dates=coverage["dates"], validNineAreaIntervals=coverage["validNineAreaIntervals"],
            matchedSamples=actual["matchedSamples"], matchedDays=actual["matchedDays"],
            path=REPORT_PATH.name,
        )
    )
    for row in payload["areaMetrics"]:
        print("[AREA] {area}: n={samples} WAPE={wape} bias={bias}".format(**row))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
