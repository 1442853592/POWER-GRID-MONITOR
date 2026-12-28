#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Persist issued demand forecast vintages and compare them with observed demand.

Only forecasts that were actually archived at issue time are eligible. Actual
values are matched on the same interval-start timestamp; missing hours are
reported as missing coverage and are never interpolated.
"""
from __future__ import annotations

import gzip
import json
import math
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

JST = timezone(timedelta(hours=9))
AREAS = ("北海道", "東北", "東京", "中部", "北陸", "関西", "中国", "四国", "九州")
LEAD_TARGETS = {"1-24h": 24.0, "25-48h": 48.0, "49-72h": 72.0}
LEAD_TOLERANCE_HOURS = 2.25
VINTAGE_RETENTION_DAYS = 180
COMPARISON_RETENTION_DAYS = 90
HOURS_PER_AREA_DAY = 24


def _dt(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        stamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp.astimezone(JST).replace(tzinfo=None) if stamp.tzinfo else stamp


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _read_gzip(path: Path) -> dict:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, EOFError, ValueError):
        return {}


def _write_gzip(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode()
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
        temp = handle.name
        with gzip.GzipFile(filename="", mode="wb", fileobj=handle, mtime=0, compresslevel=7) as zipped:
            zipped.write(raw)
    Path(temp).replace(path)


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        json.dump(data, handle, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        handle.write("\n")
        temp = handle.name
    Path(temp).replace(path)


def _jst_text(stamp: datetime) -> str:
    aware = stamp.astimezone(JST) if stamp.tzinfo else stamp.replace(tzinfo=JST)
    return aware.isoformat(timespec="seconds")


def archive_forecast_vintage(forecast: dict, now: datetime, root: Path) -> int:
    """Keep one immutable, validated issued forecast snapshot per issue-hour."""
    issued = _dt(forecast.get("generatedAt")) if isinstance(forecast, dict) else None
    areas = forecast.get("areas", []) if isinstance(forecast, dict) else []
    if issued is None or not isinstance(areas, list):
        return 0

    issue_key = issued.strftime("%Y-%m-%dT%H")
    directory = root / "demand_forecast_history"
    path = directory / f"{issued:%Y%m%d}.json.gz"
    payload = _read_gzip(path) if path.exists() else {
        "schemaVersion": 1, "date": issued.date().isoformat(), "snapshots": []
    }
    snapshots = payload.get("snapshots", [])
    if not isinstance(snapshots, list):
        snapshots = []
    if any(isinstance(snapshot, dict) and snapshot.get("issueHour") == issue_key for snapshot in snapshots):
        return 0

    archived = []
    for area in areas:
        if not isinstance(area, dict) or area.get("area") not in AREAS:
            continue
        forecasts = []
        source_rows = area.get("forecasts", [])
        for row in source_rows if isinstance(source_rows, list) else []:
            if not isinstance(row, dict):
                continue
            target = _dt(row.get("time"))
            predicted = _num(row.get("predictedDemand"))
            if target is None or predicted is None or target <= issued:
                continue
            item = {
                "time": target.strftime("%Y-%m-%dT%H:%M"),
                "predictedDemand": round(predicted, 3),
            }
            lower = _num(row.get("lowerBound"))
            upper = _num(row.get("upperBound"))
            if lower is not None and upper is not None and lower <= predicted <= upper:
                item["lowerBound"] = round(lower, 3)
                item["upperBound"] = round(upper, 3)
            forecasts.append(item)
        if forecasts:
            forecasts.sort(key=lambda item: item["time"])
            archived.append({"area": area["area"], "forecasts": forecasts[:72]})

    if not archived:
        return 0

    snapshots.append({
        "generatedAt": issued.strftime("%Y-%m-%dT%H:%M:%S"),
        "issueHour": issue_key,
        "areas": archived,
    })
    snapshots.sort(key=lambda item: str(item.get("generatedAt", "")))
    payload.update({"schemaVersion": 1, "date": issued.date().isoformat(), "snapshots": snapshots})
    _write_gzip(path, payload)

    today = now.astimezone(JST).date() if now.tzinfo else now.date()
    cutoff = today - timedelta(days=VINTAGE_RETENTION_DAYS)
    for old in directory.glob("????????.json.gz"):
        try:
            old_date = datetime.strptime(old.stem, "%Y%m%d").date()
        except ValueError:
            continue
        if old_date < cutoff:
            old.unlink(missing_ok=True)
    return len(archived)


def _metrics(
    actuals: list[float],
    forecasts: list[float],
    lower_bounds: list[float | None] | None = None,
    upper_bounds: list[float | None] | None = None,
    expected_samples: int | None = None,
) -> dict:
    """Calculate error, coverage and prediction-range calibration metrics."""
    count = min(len(actuals), len(forecasts))
    actuals = actuals[:count]
    forecasts = forecasts[:count]
    expected = max(count, int(expected_samples or count))
    coverage = min(100.0, count / expected * 100.0) if expected else 0.0

    if not count:
        return {
            "samples": 0, "expectedSamples": expected, "coveragePercent": round(coverage, 2),
            "mae": None, "rmse": None, "mape": None, "wape": None, "bias": None,
            "actualTotal": 0.0, "forecastTotal": 0.0, "overForecast": 0, "underForecast": 0,
            "intervalSamples": 0, "intervalCoveragePercent": None, "meanIntervalWidth": None,
            "intervalBelow": 0, "intervalAbove": 0,
        }

    errors = [predicted - actual for actual, predicted in zip(actuals, forecasts)]
    absolute = [abs(error) for error in errors]
    actual_total = sum(actuals)
    valid_mape = [(error, actual) for error, actual in zip(absolute, actuals) if actual > 0]

    lower_bounds = lower_bounds if isinstance(lower_bounds, list) else []
    upper_bounds = upper_bounds if isinstance(upper_bounds, list) else []
    interval_rows = []
    for index, actual in enumerate(actuals):
        lower = _num(lower_bounds[index]) if index < len(lower_bounds) else None
        upper = _num(upper_bounds[index]) if index < len(upper_bounds) else None
        if lower is not None and upper is not None and lower <= upper:
            interval_rows.append((actual, lower, upper))
    inside = sum(lower <= actual <= upper for actual, lower, upper in interval_rows)
    below = sum(actual < lower for actual, lower, _upper in interval_rows)
    above = sum(actual > upper for actual, _lower, upper in interval_rows)
    widths = [upper - lower for _actual, lower, upper in interval_rows]

    return {
        "samples": count,
        "expectedSamples": expected,
        "coveragePercent": round(coverage, 2),
        "mae": round(sum(absolute) / count, 3),
        "rmse": round(math.sqrt(sum(error * error for error in errors) / count), 3),
        "mape": round(sum(error / actual * 100 for error, actual in valid_mape) / len(valid_mape), 3) if valid_mape else None,
        "wape": round(sum(absolute) / actual_total * 100, 3) if actual_total > 0 else None,
        "bias": round(sum(errors) / count, 3),
        "actualTotal": round(actual_total, 3),
        "forecastTotal": round(sum(forecasts), 3),
        "overForecast": sum(error > 0 for error in errors),
        "underForecast": sum(error < 0 for error in errors),
        "intervalSamples": len(interval_rows),
        "intervalCoveragePercent": round(inside / len(interval_rows) * 100, 2) if interval_rows else None,
        "meanIntervalWidth": round(sum(widths) / len(widths), 3) if widths else None,
        "intervalBelow": below,
        "intervalAbove": above,
    }


def build_daily_comparison(
    demand_series: dict[str, list[dict]],
    target_date: date,
    now: datetime,
    root: Path,
) -> dict | None:
    """Join actual hours with the closest archived 24/48/72-hour-ahead forecasts."""
    day = target_date.isoformat()
    best: dict[tuple[str, str], dict[str, tuple[tuple[float, float], dict]]] = {}
    directory = root / "demand_forecast_history"

    # Five calendar files cover the complete maximum 73-hour forecast lead.
    for offset in range(5):
        path = directory / f"{target_date - timedelta(days=4 - offset):%Y%m%d}.json.gz"
        if not path.exists():
            continue
        archive = _read_gzip(path)
        snapshots = archive.get("snapshots", [])
        for snapshot in snapshots if isinstance(snapshots, list) else []:
            if not isinstance(snapshot, dict):
                continue
            issued = _dt(snapshot.get("generatedAt"))
            if issued is None:
                continue
            for area_row in snapshot.get("areas", []):
                if not isinstance(area_row, dict) or area_row.get("area") not in AREAS:
                    continue
                area = area_row["area"]
                for forecast in area_row.get("forecasts", []):
                    if not isinstance(forecast, dict):
                        continue
                    target = _dt(forecast.get("time"))
                    predicted = _num(forecast.get("predictedDemand"))
                    if target is None or target.date().isoformat() != day or predicted is None:
                        continue
                    lead = (target - issued).total_seconds() / 3600
                    if lead <= 0 or lead > 73:
                        continue
                    key = (area, target.strftime("%Y-%m-%dT%H:%M"))
                    choices = best.setdefault(key, {})
                    for label, wanted in LEAD_TARGETS.items():
                        distance = abs(lead - wanted)
                        if distance > LEAD_TOLERANCE_HOURS:
                            continue
                        rank = (distance, -issued.timestamp())
                        if label not in choices or rank < choices[label][0]:
                            comparison = {
                                "predictedDemand": round(predicted, 3),
                                "forecastIssuedAt": issued.strftime("%Y-%m-%dT%H:%M"),
                                "leadHours": round(lead, 2),
                            }
                            lower = _num(forecast.get("lowerBound"))
                            upper = _num(forecast.get("upperBound"))
                            if lower is not None and upper is not None and lower <= predicted <= upper:
                                comparison["lowerBound"] = round(lower, 3)
                                comparison["upperBound"] = round(upper, 3)
                            choices[label] = (rank, comparison)

    areas_out = []
    all_values = {
        label: {"actuals": [], "forecasts": [], "lower": [], "upper": []}
        for label in LEAD_TARGETS
    }

    for area in AREAS:
        rows = []
        seen_times = set()
        source_rows = demand_series.get(area, [])
        for actual_row in source_rows if isinstance(source_rows, list) else []:
            if not isinstance(actual_row, dict):
                continue
            stamp = _dt(actual_row.get("time"))
            actual = _num(actual_row.get("demand"))
            if stamp is None or stamp.date().isoformat() != day or actual is None or actual <= 0:
                continue
            time_key = stamp.strftime("%Y-%m-%dT%H:%M")
            if time_key in seen_times:
                continue
            seen_times.add(time_key)
            row = {"time": time_key, "actualDemand": round(actual, 3)}
            if isinstance(actual_row.get("source"), str):
                row["actualSource"] = actual_row["source"]

            for label in LEAD_TARGETS:
                selected = best.get((area, time_key), {}).get(label)
                if selected is None:
                    continue
                comparison = dict(selected[1])
                difference = comparison["predictedDemand"] - actual
                comparison["difference"] = round(difference, 3)
                comparison["percentageError"] = round(difference / actual * 100, 3)
                lower = _num(comparison.get("lowerBound"))
                upper = _num(comparison.get("upperBound"))
                if lower is not None and upper is not None:
                    comparison["intervalStatus"] = (
                        "inside" if lower <= actual <= upper else ("below" if actual < lower else "above")
                    )
                row[label] = comparison
                values = all_values[label]
                values["actuals"].append(actual)
                values["forecasts"].append(comparison["predictedDemand"])
                values["lower"].append(lower)
                values["upper"].append(upper)
            rows.append(row)

        rows.sort(key=lambda item: item["time"])
        area_metrics = {}
        for label in LEAD_TARGETS:
            matched = [row[label] for row in rows if isinstance(row.get(label), dict)]
            area_metrics[label] = _metrics(
                [row["actualDemand"] for row in rows if isinstance(row.get(label), dict)],
                [row["predictedDemand"] for row in matched],
                [row.get("lowerBound") for row in matched],
                [row.get("upperBound") for row in matched],
                expected_samples=HOURS_PER_AREA_DAY,
            )
        areas_out.append({"area": area, "rows": rows, "metrics": area_metrics})

    summary = {
        label: _metrics(
            values["actuals"], values["forecasts"], values["lower"], values["upper"],
            expected_samples=len(AREAS) * HOURS_PER_AREA_DAY,
        )
        for label, values in all_values.items()
    }
    samples = sum(values["samples"] for values in summary.values())
    if samples == 0:
        return None

    return {
        "schemaVersion": 1,
        "date": day,
        "generatedAt": _jst_text(now),
        "unit": "万kW",
        "leadOptions": [{"value": key, "targetHours": value} for key, value in LEAD_TARGETS.items()],
        "areas": areas_out,
        "summary": summary,
        "summarySamples": samples,
        "coverage": {
            "expectedHoursPerArea": HOURS_PER_AREA_DAY,
            "expectedHoursAllAreas": len(AREAS) * HOURS_PER_AREA_DAY,
            "areasWithActuals": sum(bool(area["rows"]) for area in areas_out),
            "areasWith24hForecastMatches": {
                label: sum(area["metrics"][label]["samples"] > 0 for area in areas_out)
                for label in LEAD_TARGETS
            },
        },
        "selectionRule": "対象時刻の約24/48/72時間前に最も近い保存済み予測を選択。許容差±2.25時間。実績との照合は同一時刻のみ。欠損値は補間しない。",
    }


def _archive_status(directory: Path) -> dict:
    """Summarize the real stored forecast-vintage coverage for the UI."""
    snapshot_count = 0
    area_counts = {area: 0 for area in AREAS}
    first_issued = None
    latest_issued = None
    latest_target = None
    for path in sorted(directory.glob("????????.json.gz")):
        archive = _read_gzip(path)
        snapshots = archive.get("snapshots", [])
        for snapshot in snapshots if isinstance(snapshots, list) else []:
            if not isinstance(snapshot, dict):
                continue
            issued_text = snapshot.get("generatedAt")
            issued = _dt(issued_text)
            if issued is None:
                continue
            snapshot_count += 1
            stamp = issued.strftime("%Y-%m-%dT%H:%M")
            if first_issued is None or stamp < first_issued:
                first_issued = stamp
            if latest_issued is None or stamp > latest_issued:
                latest_issued = stamp
            for area_row in snapshot.get("areas", []):
                if not isinstance(area_row, dict) or area_row.get("area") not in area_counts:
                    continue
                area_counts[area_row["area"]] += 1
                for forecast in area_row.get("forecasts", []):
                    if isinstance(forecast, dict):
                        target = str(forecast.get("time") or "")
                        if len(target) >= 16 and (latest_target is None or target > latest_target):
                            latest_target = target[:16]
    return {
        "snapshotCount": snapshot_count,
        "areasWithSnapshots": sum(count > 0 for count in area_counts.values()),
        "areaSnapshotCounts": area_counts,
        "firstIssuedAt": first_issued,
        "latestIssuedAt": latest_issued,
        "latestTargetTime": latest_target,
        "captureIntervalHours": 1,
        "retentionDays": VINTAGE_RETENTION_DAYS,
    }


def update_forecast_comparisons(
    demand_series: dict[str, list[dict]], now: datetime, root: Path
) -> dict:
    """Refresh recent comparisons and retain a rolling 30-day index."""
    today = now.astimezone(JST).date() if now.tzinfo else now.date()
    directory = root / "demand_forecast_comparison"
    directory.mkdir(parents=True, exist_ok=True)
    updated = samples = 0

    for offset in range(3, -1, -1):
        target = today - timedelta(days=offset)
        payload = build_daily_comparison(demand_series, target, now, root)
        if payload:
            _write_json(directory / f"{target:%Y%m%d}.json", payload)
            updated += 1
            samples += int(payload.get("summarySamples", 0))

    cutoff = today - timedelta(days=COMPARISON_RETENTION_DAYS - 1)
    for path in directory.glob("????????.json"):
        try:
            day = datetime.strptime(path.stem, "%Y%m%d").date()
        except ValueError:
            continue
        if day < cutoff:
            path.unlink(missing_ok=True)

    dates = []
    for path in directory.glob("????????.json"):
        try:
            day = datetime.strptime(path.stem, "%Y%m%d").date()
        except ValueError:
            continue
        if cutoff <= day <= today:
            dates.append(day.isoformat())
    dates.sort(reverse=True)

    index = {
        "schemaVersion": 1,
        "updatedAt": _jst_text(now),
        "retentionDays": COMPARISON_RETENTION_DAYS,
        "dates": dates,
        "leadOptions": [{"value": key, "targetHours": value} for key, value in LEAD_TARGETS.items()],
        "areas": list(AREAS),
        "archiveStatus": _archive_status(root / "demand_forecast_history"),
        "comparisonStatus": {
            "availableDays": len(dates),
            "latestComparisonDate": dates[0] if dates else None,
            "latestComparisonUpdatedAt": max(
                (_dt(json.loads(path.read_text(encoding="utf-8")).get("generatedAt"))
                 for path in (directory / f"{day.replace('-', '')}.json" for day in dates)
                 if path.exists()),
                default=None,
            ).isoformat(timespec="minutes") if dates else None,
        },
    }
    _write_json(directory / "index.json", index)
    return {"updatedFiles": updated, "availableDays": len(dates), "dates": dates, "samplesWritten": samples,
            "snapshotCount": index["archiveStatus"]["snapshotCount"]}


def self_test_forecast_history() -> None:
    import tempfile

    issue = datetime(2026, 12, 1, 0, 5, tzinfo=JST)
    examples = [
        ("2026-12-02T00:00", 110.0, 100.0, "1-24h"),
        ("2026-12-03T00:00", 180.0, 200.0, "25-48h"),
        ("2026-12-04T00:00", 320.0, 300.0, "49-72h"),
    ]
    forecast = {
        "generatedAt": issue.isoformat(),
        "areas": [{
            "area": "北海道",
            "forecasts": [
                {"time": stamp, "predictedDemand": predicted,
                 "lowerBound": predicted - 10, "upperBound": predicted + 10}
                for stamp, predicted, _actual, _lead in examples
            ],
        }],
    }
    actuals = {
        "北海道": [
            {"time": stamp, "demand": actual, "source": "self-test"}
            for stamp, _predicted, actual, _lead in examples
        ]
    }

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        assert archive_forecast_vintage(forecast, issue, root) == 1
        assert archive_forecast_vintage(forecast, issue, root) == 0
        now = datetime(2026, 12, 5, 12, tzinfo=JST)

        for stamp, predicted, actual, lead in examples:
            daily = build_daily_comparison(actuals, date.fromisoformat(stamp[:10]), now, root)
            assert daily is not None
            area = next(item for item in daily["areas"] if item["area"] == "北海道")
            row = next(item for item in area["rows"] if item["time"] == stamp)
            assert row[lead]["predictedDemand"] == predicted
            assert row[lead]["difference"] == predicted - actual
            expected_interval = {"1-24h": "inside", "25-48h": "above", "49-72h": "below"}
            assert row[lead]["intervalStatus"] == expected_interval[lead]
            metric = area["metrics"][lead]
            assert metric["samples"] == 1
            assert metric["expectedSamples"] == 24
            assert metric["coveragePercent"] == round(100 / 24, 2)
            assert metric["intervalCoveragePercent"] == (100.0 if lead == "1-24h" else 0.0)

        result = update_forecast_comparisons(actuals, now, root)
        index = json.loads((root / "demand_forecast_comparison" / "index.json").read_text(encoding="utf-8"))
        assert result["availableDays"] == 3
        assert index["dates"] == ["2026-12-04", "2026-12-03", "2026-12-02"]
        assert index["archiveStatus"]["snapshotCount"] == 1
        assert index["archiveStatus"]["areasWithSnapshots"] == 1
        assert index["comparisonStatus"]["availableDays"] == 3

    # Missing bounds and missing actual hours are exposed, not silently counted.
    incomplete = _metrics([100.0, 200.0], [110.0, 190.0], [90.0, None], [120.0, None], 24)
    assert incomplete["samples"] == 2 and incomplete["coveragePercent"] == round(2 / 24 * 100, 2)
    assert incomplete["intervalSamples"] == 1 and incomplete["intervalCoveragePercent"] == 100.0
    print("[OK] forecast vintage archive, exact-hour comparison, coverage and interval calibration self-test")
