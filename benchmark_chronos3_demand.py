#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Chronos-3 challenger benchmark using the exact rolling-origin folds in demand_forecast.json.

This is an isolated, CPU-only research benchmark. It never changes production
forecast weights. A model can be promoted only after it beats the current
weather-assisted ensemble on the same out-of-fold timestamps.
"""
from __future__ import annotations

import argparse
import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from demand_forecast_engine import AREAS, JST, load_demand_series, parse_dt

ROOT = Path(__file__).resolve().parent
FORECAST_PATH = ROOT / "demand_forecast.json"
OUTPUT_PATH = ROOT / "demand_model_benchmark_chronos3.json"
MODEL_ID = "amazon/chronos-3-mini"
HORIZON_HOURS = 72
MAX_CONTEXT_HOURS = 8192
MIN_CONTEXT_HOURS = 24 * 14
MIN_ACTUALS_PER_HORIZON = 18


def local_naive(value: Any) -> datetime | None:
    # Chronos-3's DataFrame returns pandas.Timestamp objects, while the common
    # engine parser deliberately accepts only strings. Normalize both Python
    # and pandas datetime values explicitly before falling back to ISO text.
    if isinstance(value, datetime):
        stamp = value.to_pydatetime() if hasattr(value, "to_pydatetime") else value
    elif hasattr(value, "to_pydatetime"):
        stamp = value.to_pydatetime()
    else:
        stamp = parse_dt(value)
    if stamp is None:
        return None
    if stamp.tzinfo is not None:
        return stamp.astimezone(JST).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    return stamp.replace(minute=0, second=0, microsecond=0)


def build_series_map(series: dict[str, list[dict]]) -> dict[str, dict[datetime, float]]:
    result: dict[str, dict[datetime, float]] = {area: {} for area in AREAS}
    for area in AREAS:
        for row in series.get(area, []):
            stamp = local_naive(row.get("time"))
            try:
                value = float(row.get("demand"))
            except (TypeError, ValueError):
                continue
            if stamp is not None and math.isfinite(value) and value > 0:
                result[area][stamp] = value
    return result


def trailing_contiguous_context(
    values: dict[datetime, float], origin: datetime, limit: int = MAX_CONTEXT_HOURS
) -> list[tuple[datetime, float]]:
    """Return the longest complete hourly suffix ending immediately before origin."""
    last = origin - timedelta(hours=1)
    if last not in values:
        return []
    stamps = [last]
    cursor = last
    while len(stamps) < limit:
        previous = cursor - timedelta(hours=1)
        if previous not in values:
            break
        stamps.append(previous)
        cursor = previous
    stamps.reverse()
    return [(stamp, values[stamp]) for stamp in stamps]


def fold_actuals(
    values: dict[datetime, float], origin: datetime
) -> list[tuple[datetime, float]]:
    return [
        (stamp, values[stamp])
        for step in range(HORIZON_HOURS)
        if (stamp := origin + timedelta(hours=step)) in values
    ]


def has_balanced_horizon_coverage(actuals: list[tuple[datetime, float]], origin: datetime) -> bool:
    if len(actuals) < 54:
        return False
    counts = [0, 0, 0]
    for stamp, _ in actuals:
        step = int((stamp - origin).total_seconds() // 3600)
        counts[min(2, step // 24)] += 1
    return all(count >= MIN_ACTUALS_PER_HORIZON for count in counts)


def score(
    actuals: list[float], medians: list[float],
    lowers: list[float], uppers: list[float]
) -> dict[str, float | int | None]:
    if not actuals:
        return {"samples": 0, "mae": None, "mape": None, "wape": None,
                "rmse": None, "coverage80": None, "meanIntervalWidth80": None}
    errors = [abs(actual - predicted) for actual, predicted in zip(actuals, medians)]
    denominator = sum(abs(value) for value in actuals)
    coverage = [
        low <= actual <= high
        for actual, low, high in zip(actuals, lowers, uppers)
    ]
    return {
        "samples": len(actuals),
        "mae": round(sum(errors) / len(errors), 4),
        "mape": round(
            sum(error / max(abs(actual), 1e-9) for error, actual in zip(errors, actuals))
            / len(errors) * 100.0, 4
        ),
        "wape": round(sum(errors) / denominator * 100.0, 4) if denominator > 0 else None,
        "rmse": round(math.sqrt(sum(error * error for error in errors) / len(errors)), 4),
        "coverage80": round(sum(coverage) / len(coverage), 4),
        "meanIntervalWidth80": round(
            sum(high - low for low, high in zip(lowers, uppers)) / len(lowers), 4
        ),
    }


def quantile_column(frame, level: float):
    wanted = str(level)
    for column in frame.columns:
        if str(column).strip() == wanted:
            return column
    raise ValueError(f"Chronos-3 output is missing quantile column {wanted}")


def self_test() -> None:
    origin = datetime(2026, 12, 20, 0, 0)
    assert local_naive(origin) == origin
    assert local_naive(origin.replace(tzinfo=JST)) == origin
    values = {origin - timedelta(hours=n): float(n + 1) for n in range(400, 0, -1)}
    values.pop(origin - timedelta(hours=100))
    context = trailing_contiguous_context(values, origin, 500)
    assert len(context) == 99
    assert context[-1][0] == origin - timedelta(hours=1)
    assert context[0][0] == origin - timedelta(hours=99)
    actuals = fold_actuals(
        {origin + timedelta(hours=n): 100.0 + n for n in range(72)}, origin
    )
    assert has_balanced_horizon_coverage(actuals, origin)
    metrics = score([100.0, 110.0], [101.0, 108.0], [90.0, 100.0], [110.0, 120.0])
    assert metrics["samples"] == 2 and metrics["mae"] == 1.5
    assert metrics["coverage80"] == 1.0


def run_benchmark() -> dict:
    import pandas as pd
    import torch
    from chronos import Chronos3Pipeline

    now = datetime.now(JST)
    forecast_payload = json.loads(FORECAST_PATH.read_text(encoding="utf-8"))
    generated_at = parse_dt(forecast_payload.get("generatedAt"))
    # demand_forecast_engine.parse_dt normalizes timestamps to naive JST;
    # compare against a naive JST clock rather than an aware datetime.
    if generated_at is None or (now.replace(tzinfo=None) - generated_at).total_seconds() > 24 * 3600:
        raise RuntimeError("demand_forecast.json が24時間以上古いため、先に通常の需要予測を更新してください")

    # The baseline must be generated after the newest measured-demand archive
    # index. Otherwise the new 2025/2026 history would be available to Chronos
    # but absent from the deployed ensemble's rolling-origin training windows.
    source_watermarks: dict[str, str | None] = {}
    source_updates: list[datetime] = []
    for source_name, index_path in (
        ("occto", ROOT / "occto_demand_history" / "index.json"),
        ("tso", ROOT / "official_demand_history" / "index.json"),
        ("weather", ROOT / "weather_history.json"),
    ):
        try:
            index_payload = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            index_payload = {}
        source_time = parse_dt(index_payload.get("updatedAt")) if isinstance(index_payload, dict) else None
        source_watermarks[source_name] = (
            index_payload.get("updatedAt") if isinstance(index_payload, dict) else None
        )
        if source_time is not None:
            source_updates.append(source_time)
    latest_source_update = max(source_updates) if source_updates else None
    if latest_source_update is not None and generated_at < latest_source_update:
        raise RuntimeError(
            "需要実績アーカイブの更新後に基準予測が再生成されていません。"
            f" forecast={generated_at.isoformat()} sourceIndex={latest_source_update.isoformat()}。"
            "先に通常の9エリア需要予測更新を完了してください。"
        )

    demand_series = load_demand_series(now)
    values_by_area = build_series_map(demand_series)
    forecast_areas = {row.get("area"): row for row in forecast_payload.get("areas", [])}
    eligible: list[tuple[str, dict, list[datetime]]] = []
    area_status: dict[str, dict] = {}

    for area in AREAS:
        area_forecast = forecast_areas.get(area, {})
        validation = area_forecast.get("validation", {})
        if validation.get("status") != "validated":
            area_status[area] = {
                "status": "insufficient-history",
                "reason": validation.get("reason") or "基準モデルの時系列検証が未完了",
            }
            continue
        dates = {stamp.date() for stamp in values_by_area[area]}
        expected_days = int(area_forecast.get("historyDays") or 0)
        if len(dates) != expected_days:
            area_status[area] = {
                "status": "stale-fold-definition",
                "reason": f"予測生成時の履歴日数{expected_days}日と現在の実績{len(dates)}日が一致しません",
            }
            continue
        origins = [
            stamp for raw in validation.get("foldOrigins", [])
            if (stamp := local_naive(raw)) is not None
        ]
        if len(origins) != int(validation.get("folds") or 0) or len(origins) < 3:
            area_status[area] = {
                "status": "invalid-fold-definition",
                "reason": "基準予測のfoldOriginsとfold数が一致しません",
            }
            continue
        eligible.append((area, area_forecast, origins))

    if not eligible:
        raise RuntimeError("Chronos-3を比較できる検証済みエリアがありません")

    torch.set_num_threads(max(1, int(__import__("os").environ.get("CHRONOS_NUM_THREADS", "2"))))
    pipeline = Chronos3Pipeline.from_pretrained(MODEL_ID, device_map="cpu")

    all_chronos_actuals: list[float] = []
    all_chronos_medians: list[float] = []
    all_chronos_lowers: list[float] = []
    all_chronos_uppers: list[float] = []
    overall_baseline_absolute_error = 0.0
    overall_actual_denominator = 0.0
    results = []

    for area, area_forecast, origins in eligible:
        validation = area_forecast["validation"]
        values = values_by_area[area]
        actuals_all: list[float] = []
        medians_all: list[float] = []
        lowers_all: list[float] = []
        uppers_all: list[float] = []
        fold_results = []
        errors = []

        expected_fold_coverage = {
            local_naive(row.get("origin")): row
            for row in validation.get("foldCoverage", [])
            if isinstance(row, dict) and local_naive(row.get("origin")) is not None
        }
        for origin in origins:
            context = trailing_contiguous_context(values, origin)
            actual_rows = fold_actuals(values, origin)
            expected_counts = expected_fold_coverage.get(origin)
            if expected_counts is not None:
                actual_counts = [0, 0, 0]
                for stamp, _value in actual_rows:
                    step = int((stamp - origin).total_seconds() // 3600)
                    actual_counts[min(2, step // 24)] += 1
                count_keys = ("1-24h", "25-48h", "49-72h")
                if any(actual_counts[i] != int(expected_counts.get(key, -1))
                       for i, key in enumerate(count_keys)):
                    errors.append({
                        "origin": origin.isoformat(),
                        "reason": "基準モデルのfoldごとの実績時刻数と現在の実績が一致しません",
                    })
                    continue
            if len(context) < MIN_CONTEXT_HOURS or not has_balanced_horizon_coverage(actual_rows, origin):
                errors.append({
                    "origin": origin.isoformat(),
                    "reason": "連続した学習履歴または72時間の実績カバレッジが不足",
                })
                continue

            context_df = pd.DataFrame({
                "item_id": [area] * len(context),
                "timestamp": [pd.Timestamp(stamp) for stamp, _ in context],
                "target": [value for _, value in context],
            })
            prediction_df = pipeline.predict_df(
                context_df,
                prediction_length=HORIZON_HOURS,
                quantile_levels=[0.1, 0.5, 0.9],
                id_column="item_id",
                timestamp_column="timestamp",
                target="target",
                context_length=len(context),
                batch_size=1,
                freq="h",
                cross_learning=False,
            )
            if len(prediction_df) != HORIZON_HOURS:
                raise RuntimeError(
                    f"{area} {origin.isoformat()}: Chronos-3 returned {len(prediction_df)} rows, expected 72"
                )
            lower_col = quantile_column(prediction_df, 0.1)
            median_col = quantile_column(prediction_df, 0.5)
            upper_col = quantile_column(prediction_df, 0.9)
            prediction_df = prediction_df.sort_values("timestamp").reset_index(drop=True)
            fold_actuals_list, fold_medians, fold_lowers, fold_uppers = [], [], [], []
            for actual_stamp, actual_value in actual_rows:
                offset = int((actual_stamp - origin).total_seconds() // 3600)
                if not 0 <= offset < HORIZON_HOURS:
                    raise RuntimeError(
                        f"{area} {origin.isoformat()}: actual timestamp is outside the 72-hour horizon"
                    )
                predicted_stamp = local_naive(prediction_df.iloc[offset]["timestamp"])
                expected_stamp = origin + timedelta(hours=offset)
                if predicted_stamp != expected_stamp:
                    raise RuntimeError(
                        f"{area} {origin.isoformat()}: prediction timestamps are not aligned at {expected_stamp}"
                    )
                fold_actuals_list.append(actual_value)
                fold_medians.append(float(prediction_df.iloc[offset][median_col]))
                fold_lowers.append(float(prediction_df.iloc[offset][lower_col]))
                fold_uppers.append(float(prediction_df.iloc[offset][upper_col]))

            if not all(math.isfinite(value) for value in fold_medians + fold_lowers + fold_uppers):
                raise RuntimeError(f"{area} {origin.isoformat()}: Chronos-3 emitted non-finite predictions")

            actuals_all.extend(fold_actuals_list)
            medians_all.extend(fold_medians)
            lowers_all.extend(fold_lowers)
            uppers_all.extend(fold_uppers)
            fold_score = score(fold_actuals_list, fold_medians, fold_lowers, fold_uppers)
            fold_results.append({"origin": origin.isoformat(), **fold_score})

        if len(fold_results) != len(origins):
            area_status[area] = {
                "status": "incomplete",
                "reason": "Chronos-3で有効なfoldを全て再現できませんでした",
                "validFolds": len(fold_results),
                "expectedFolds": len(origins),
                "errors": errors,
            }
            continue

        chronos_metrics = score(actuals_all, medians_all, lowers_all, uppers_all)
        expected_samples = int(validation.get("samples") or 0)
        if len(actuals_all) != expected_samples:
            area_status[area] = {
                "status": "sample-count-mismatch",
                "reason": (
                    f"基準モデルの検証サンプル{expected_samples}件とChronos-3の同一期間評価"
                    f"{len(actuals_all)}件が一致しません"
                ),
            }
            continue
        baseline_metrics = {
            "mae": validation.get("mae"),
            "mape": validation.get("mape"),
            "wape": validation.get("wape"),
            "rmse": validation.get("rmse"),
            "samples": validation.get("samples"),
        }
        base_mae = baseline_metrics["mae"]
        mae_gain = (
            round((float(base_mae) - float(chronos_metrics["mae"])) / float(base_mae) * 100.0, 3)
            if base_mae not in (None, 0) else None
        )
        base_wape = baseline_metrics["wape"]
        wape_gain = (
            round((float(base_wape) - float(chronos_metrics["wape"])) / float(base_wape) * 100.0, 3)
            if base_wape not in (None, 0) else None
        )
        beats = bool(mae_gain is not None and wape_gain is not None and mae_gain > 0 and wape_gain > 0)
        results.append({
            "area": area,
            "status": "validated",
            "folds": len(fold_results),
            "contextHoursMax": MAX_CONTEXT_HOURS,
            "chronos3": chronos_metrics,
            "currentEnsemble": baseline_metrics,
            "improvementPercent": {"mae": mae_gain, "wape": wape_gain},
            "beatsCurrentEnsembleOnBoth": beats,
            "foldResults": fold_results,
            "baselineHistoryDays": int(area_forecast.get("historyDays") or 0),
            "currentActualHistoryDays": len({stamp.date() for stamp in values}),
        })
        all_chronos_actuals.extend(actuals_all)
        all_chronos_medians.extend(medians_all)
        all_chronos_lowers.extend(lowers_all)
        all_chronos_uppers.extend(uppers_all)
        if base_wape is not None:
            actual_denominator = sum(abs(value) for value in actuals_all)
            overall_baseline_absolute_error += float(base_wape) / 100.0 * actual_denominator
            overall_actual_denominator += actual_denominator

    overall_chronos = score(
        all_chronos_actuals, all_chronos_medians, all_chronos_lowers, all_chronos_uppers
    )
    overall_base_wape = (
        overall_baseline_absolute_error / overall_actual_denominator * 100.0
        if overall_actual_denominator else None
    )
    overall_gain = (
        round((overall_base_wape - float(overall_chronos["wape"])) / overall_base_wape * 100.0, 3)
        if overall_base_wape and overall_chronos["wape"] is not None else None
    )

    output = {
        "schemaVersion": 1,
        "generatedAt": now.isoformat(timespec="seconds"),
        "model": MODEL_ID,
        "modelSize": "46M parameters / 92.9 MB checkpoint",
        "device": "CPU",
        "sourceArchiveWatermarks": source_watermarks,
        "baselineForecastGeneratedAt": forecast_payload.get("generatedAt"),
        "status": "completed" if results else "incomplete",
        "protocol": {
            "horizonHours": HORIZON_HOURS,
            "folds": "exact foldOrigins from the currently deployed demand_forecast.json",
            "baseline": "existing 5-candidate weather-assisted ensemble, same actual timestamps",
            "context": "longest complete hourly suffix ending immediately before each fold origin, maximum 8192 hours",
            "covariates": "target-only zero-shot; future weather covariates omitted because historical as-issued weather-vintage coverage is not yet sufficient",
            "leakageControl": "no observations at or after each fold origin are supplied to Chronos-3",
            "promotionRule": "do not deploy unless MAE and WAPE both beat the current ensemble on the same folds",
        },
        "overall": {
            "chronos3": overall_chronos,
            "currentEnsembleWape": round(overall_base_wape, 4) if overall_base_wape is not None else None,
            "wapeImprovementPercent": overall_gain,
            "areasBeatingCurrentEnsemble": sum(1 for row in results if row["beatsCurrentEnsembleOnBoth"]),
            "validatedAreas": len(results),
        },
        "areas": results,
        "skippedAreas": area_status,
    }
    return output


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        print("Chronos-3 benchmark helper self-test: OK")
        return 0
    result = run_benchmark()
    OUTPUT_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "status": result["status"],
        "model": result["model"],
        "validatedAreas": result["overall"]["validatedAreas"],
        "overall": result["overall"],
        "skippedAreas": result["skippedAreas"],
        "output": str(OUTPUT_PATH),
    }, ensure_ascii=False, indent=2))
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
