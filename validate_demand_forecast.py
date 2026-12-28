#!/usr/bin/env python3
"""Validate the published 9-area, 72-hour demand forecast and actual-comparison archive."""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

AREAS = {"北海道", "東北", "東京", "中部", "北陸", "関西", "中国", "四国", "九州"}
WEIGHTS = {"calendar", "lag", "ridge", "haida", "lightgbm"}
HORIZONS = {"1-24h", "25-48h", "49-72h"}
REGIMES = {"normal", "cold", "hot", "holiday"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def finite_nonnegative(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(value)
        and value >= 0
    )


def validate_weights(values: Any, label: str) -> None:
    require(isinstance(values, dict) and set(values) == WEIGHTS,
            f"{label}: モデル配分の項目が不足・過剰です")
    require(all(finite_nonnegative(value) for value in values.values()),
            f"{label}: モデル配分に不正な数値があります")
    require(abs(sum(values.values()) - 1.0) <= 1e-5,
            f"{label}: モデル配分の合計が1ではありません")


def validate_long_history_areas(areas: list[dict[str, Any]]) -> list[str]:
    """Reject missing long history, but surface low recent coverage as a warning.

    A region may have >700 days of trustworthy historical observations while
    its latest 14-day window is temporarily incomplete. That must not block
    publication for all nine areas, but it must remain explicitly unvalidated.
    """
    short_areas = [
        f"{row.get('area')}={row.get('historyDays')}日"
        for row in areas if int(row.get("historyDays") or 0) < 700
    ]
    recent_coverage_gaps: list[str] = []
    invalid_unvalidated: list[str] = []
    for row in areas:
        name = str(row.get("area") or "不明エリア")
        validation = row.get("validation", {})
        if not isinstance(validation, dict):
            invalid_unvalidated.append(f"{name}(検証情報なし)")
            continue
        status = validation.get("status")
        if status == "validated":
            continue
        if status != "insufficient-history":
            invalid_unvalidated.append(f"{name}(status={status})")
            continue

        coverage = validation.get("historyCoverage", {})
        recent = coverage.get("recent14dCoveragePercent") if isinstance(coverage, dict) else None
        minimum = coverage.get("minimumRecent14dCoveragePercent") if isinstance(coverage, dict) else None
        reason = validation.get("reason")
        if (
            finite_nonnegative(recent)
            and finite_nonnegative(minimum)
            and recent < minimum
            and isinstance(reason, str)
            and reason.strip()
        ):
            recent_coverage_gaps.append(
                f"{name}={recent:.1f}%（最低{minimum:.1f}%）"
            )
        else:
            invalid_unvalidated.append(f"{name}(最近実績不足以外の検証未完了)")
    require(
        not short_areas and not invalid_unvalidated,
        "OCCTO長期履歴の学習が不足: "
        f"履歴不足={short_areas} 検証未完了={invalid_unvalidated}",
    )
    return recent_coverage_gaps


def validate_forecast(root: Path) -> dict[str, Any]:
    forecast_path = root / "demand_forecast.json"
    require(forecast_path.is_file(), "demand_forecast.json が生成されていません")
    payload = json.loads(forecast_path.read_text(encoding="utf-8"))

    require(payload.get("schemaVersion") == 1 and payload.get("unit") == "万kW",
            "demand_forecast.json のスキーマまたは単位が不正です")
    require(payload.get("horizonHours") == 72, "需要予測の期間が72時間ではありません")
    areas = payload.get("areas")
    require(isinstance(areas, list) and {row.get("area") for row in areas} == AREAS,
            "需要予測の9エリアが揃っていません")

    # When the complete 2025-2026 OCCTO archive exists, prove it was consumed.
    occto_index_path = root / "occto_demand_history" / "index.json"
    if occto_index_path.is_file():
        occto_index = json.loads(occto_index_path.read_text(encoding="utf-8"))
        completed = occto_index.get("completedRequests", {})
        required_recent = {f"{year}:{area}" for year in (2025, 2026) for area in AREAS}
        if required_recent.issubset(set(completed)):
            history_sources = payload.get("summary", {}).get("demandHistorySources", {})
            occto_loaded = int(history_sources.get("OCCTO") or 0)
            require(occto_loaded >= 50000,
                    f"OCCTO過去実績の学習データ取込が不足しています: {occto_loaded:,}行")
            recent_coverage_gaps = validate_long_history_areas(areas)
            print(
                f"長期実績の統合検証OK: OCCTO {occto_loaded:,}時間値 / "
                "9エリアすべて700日以上"
            )
            if recent_coverage_gaps:
                print(
                    "[WARN] 直近実績不足のため時系列検証を保留（予測は公開、"
                    "当該エリアの精度は未検証）: " + " / ".join(recent_coverage_gaps)
                )
            else:
                print("9エリアすべて時系列検証済み")

    for area in areas:
        name = area.get("area")
        validate_weights(area.get("modelWeights"), f"{name}")
        validation = area.get("validation", {})
        require(isinstance(validation, dict), f"{name}: 検証情報がありません")
        if validation.get("status") == "validated":
            weather_validation = validation.get("weatherValidation")
            require(
                isinstance(weather_validation, dict)
                and weather_validation.get("lookAheadWeatherLeakage") is False,
                f"{name}: バックテストで将来の実気象を参照していない保証がありません",
            )
            require(
                weather_validation.get("method")
                == "forecast-vintage archive where available; otherwise train-only causal climatology",
                f"{name}: 気象検証方式が想定外です",
            )
            require(
                isinstance(weather_validation.get("forecastVintageFolds"), int)
                and isinstance(weather_validation.get("causalClimatologyFolds"), int),
                f"{name}: 気象予報履歴の検証件数が不正です",
            )
            require(isinstance(validation.get("folds"), int) and validation["folds"] >= 1,
                    f"{name}: ローリング検証fold数が不正です")
            require(
                isinstance(validation.get("candidateMetrics"), dict)
                and set(validation["candidateMetrics"]) == WEIGHTS,
                f"{name}: 候補モデルの比較結果がありません",
            )
            require(isinstance(validation.get("byHorizon"), dict)
                    and set(validation["byHorizon"]) == HORIZONS,
                    f"{name}: 予測先別の検証指標がありません")
            horizon_weights = validation.get("weightsByHorizon")
            require(isinstance(horizon_weights, dict) and set(horizon_weights) == HORIZONS,
                    f"{name}: 予測先別のモデル配分がありません")
            for horizon, values in horizon_weights.items():
                validate_weights(values, f"{name}/{horizon}")
            regime_weights = validation.get("weightsByRegime", {})
            require(isinstance(regime_weights, dict) and set(regime_weights).issubset(REGIMES),
                    f"{name}: 条件別のモデル配分が不正です")
            for regime, values in regime_weights.items():
                validate_weights(values, f"{name}/{regime}")
            require(
                all(row.get("errorP90") is not None for row in validation["byHorizon"].values()),
                f"{name}: 90%目標の残差幅が未計算です",
            )
            calibration = validation.get("intervalCalibration")
            require(isinstance(calibration, dict) and calibration.get("targetCoverage") == 0.90,
                    f"{name}: 予測区間の時系列検証がありません")
            observed = calibration.get("observedCoverage")
            require(
                finite_nonnegative(observed) and observed <= 1
                and isinstance(calibration.get("samples"), int),
                f"{name}: 過去foldによる予測区間被覆率が不正です",
            )

        history = area.get("history")
        require(isinstance(history, list) and len(history) <= 48,
                f"{name}: 直近実績履歴が不正です")
        prior_history_time = ""
        for item in history:
            stamp = item.get("time")
            require(isinstance(stamp, str) and stamp > prior_history_time,
                    f"{name}: 実績履歴の時刻順が不正です")
            require(finite_nonnegative(item.get("demand")),
                    f"{name}: 実績履歴の需要値が不正です")
            prior_history_time = stamp

        rows = area.get("forecasts")
        require(isinstance(rows, list) and len(rows) == 72,
                f"{name}: 72時間の予測値が揃っていません")
        previous_time = ""
        for row in rows:
            stamp = row.get("time")
            require(isinstance(stamp, str) and stamp > previous_time,
                    f"{name}: 予測時刻の順序が不正です")
            previous_time = stamp
            for key in ("predictedDemand", "lowerBound", "upperBound"):
                require(finite_nonnegative(row.get(key)), f"{name} {stamp}: {key} が不正です")
            require(row["lowerBound"] <= row["predictedDemand"] <= row["upperBound"],
                    f"{name} {stamp}: 予測幅と予測値の大小関係が不正です")

    national = payload.get("national")
    require(isinstance(national, list) and len(national) == 72,
            "全国合計の72時間予測が揃っていません")

    comparison_index_path = root / "demand_forecast_comparison" / "index.json"
    require(comparison_index_path.is_file(),
            "demand_forecast_comparison/index.json が生成されていません")
    comparison_index = json.loads(comparison_index_path.read_text(encoding="utf-8"))
    require(
        comparison_index.get("schemaVersion") == 1
        and isinstance(comparison_index.get("dates"), list),
        "demand_forecast_comparison/index.json の形式が不正です",
    )
    require(set(comparison_index.get("areas", [])) == AREAS,
            "予測・実績比較の対象9エリアが揃っていません")
    for comparison_date in comparison_index["dates"]:
        require(isinstance(comparison_date, str) and len(comparison_date) == 10,
                f"比較日付の形式が不正です: {comparison_date}")
        comparison_path = root / "demand_forecast_comparison" / (comparison_date.replace("-", "") + ".json")
        require(comparison_path.is_file(), f"比較履歴ファイルがありません: {comparison_path}")
        daily = json.loads(comparison_path.read_text(encoding="utf-8"))
        require(
            daily.get("schemaVersion") == 1
            and daily.get("date") == comparison_date
            and {row.get("area") for row in daily.get("areas", [])} == AREAS,
            f"比較履歴の構造または9エリアが不正です: {comparison_date}",
        )
        # New comparison files expose sample coverage and empirical prediction
        # interval coverage. Older retained files remain readable without them.
        for area_row in daily.get("areas", []):
            require(isinstance(area_row, dict), f"{comparison_date}: エリア行が不正です")
            metrics = area_row.get("metrics", {})
            if not isinstance(metrics, dict):
                continue
            for lead, metric in metrics.items():
                if lead not in HORIZONS or not isinstance(metric, dict):
                    continue
                samples = metric.get("samples")
                expected = metric.get("expectedSamples")
                coverage = metric.get("coveragePercent")
                require(
                    isinstance(samples, int) and samples >= 0
                    and isinstance(expected, int) and expected >= samples
                    and isinstance(coverage, (int, float))
                    and math.isfinite(coverage) and 0 <= coverage <= 100,
                    f"{comparison_date}/{area_row.get('area')}/{lead}: 実績カバー率が不正です",
                )
                interval_coverage = metric.get("intervalCoveragePercent")
                if interval_coverage is not None:
                    require(
                        isinstance(interval_coverage, (int, float))
                        and math.isfinite(interval_coverage)
                        and 0 <= interval_coverage <= 100
                        and isinstance(metric.get("intervalSamples"), int),
                        f"{comparison_date}/{area_row.get('area')}/{lead}: 予測幅内率が不正です",
                    )
            for item in area_row.get("rows", []):
                if not isinstance(item, dict):
                    continue
                for lead in HORIZONS:
                    comparison = item.get(lead)
                    if not isinstance(comparison, dict):
                        continue
                    lower, upper = comparison.get("lowerBound"), comparison.get("upperBound")
                    if lower is None and upper is None:
                        continue
                    require(
                        isinstance(lower, (int, float)) and isinstance(upper, (int, float))
                        and math.isfinite(lower) and math.isfinite(upper) and lower <= upper
                        and lower <= comparison.get("predictedDemand", lower)
                        <= upper,
                        f"{comparison_date}/{area_row.get('area')}/{lead}: 予測幅の上下限が不正です",
                    )
                    require(
                        comparison.get("intervalStatus") in {"inside", "below", "above"},
                        f"{comparison_date}/{area_row.get('area')}/{lead}: 予測幅の判定がありません",
                    )

    archive_status = comparison_index.get("archiveStatus")
    if archive_status is not None:
        require(
            isinstance(archive_status, dict)
            and isinstance(archive_status.get("snapshotCount"), int)
            and archive_status["snapshotCount"] >= 0
            and isinstance(archive_status.get("areaSnapshotCounts"), dict)
            and set(archive_status["areaSnapshotCounts"]) == AREAS,
            "予測版の保存状況が不正です",
        )

    calibrated = sum(1 for area in areas if area.get("weatherCalibrated") is True)
    stats = {
        "areas": len(areas),
        "forecastPoints": sum(len(row["forecasts"]) for row in areas),
        "nationalPoints": len(national),
        "calibratedAreas": calibrated,
        "comparisonDays": len(comparison_index["dates"]),
    }
    print(
        f"需要予測検証OK: 9/9エリア / 72時間×9 / 全国72時間 / "
        f"複数気象要素の学習データあり {calibrated}/9エリア"
    )
    print(f"予測と実績の比較履歴検証OK: {stats['comparisonDays']}日 / 9エリア")
    return stats


def self_test() -> None:
    long_history_fixture = [
        {
            "area": area,
            "historyDays": 1002,
            "validation": {"status": "validated"},
        }
        for area in sorted(AREAS)
    ]
    long_history_fixture[0] = {
        "area": long_history_fixture[0]["area"],
        "historyDays": 1002,
        "validation": {
            "status": "insufficient-history",
            "reason": "直近14日間の実績カバレッジが不足（35.4%／最低75%）",
            "historyCoverage": {
                "recent14dCoveragePercent": 35.4,
                "minimumRecent14dCoveragePercent": 75,
            },
        },
    }
    coverage_warnings = validate_long_history_areas(long_history_fixture)
    assert len(coverage_warnings) == 1 and "35.4%" in coverage_warnings[0]

    invalid_history_fixture = [dict(row) for row in long_history_fixture]
    invalid_history_fixture[0] = {
        "area": invalid_history_fixture[0]["area"],
        "historyDays": 1002,
        "validation": {"status": "insufficient-history", "reason": "原因不明"},
    }
    try:
        validate_long_history_areas(invalid_history_fixture)
    except ValueError:
        pass
    else:
        raise AssertionError("an unexplained unvalidated area was accepted")

    with TemporaryDirectory() as directory:
        root = Path(directory)
        forecast_rows = [
            {"time": f"2026-12-29T{hour:02d}:00", "predictedDemand": 100.0,
             "lowerBound": 90.0, "upperBound": 110.0}
            for hour in range(72)
        ]
        areas = [
            {"area": area, "modelWeights": {key: 0.2 for key in WEIGHTS},
             "validation": {"status": "insufficient-history"}, "history": [],
             "forecasts": forecast_rows, "weatherCalibrated": False}
            for area in sorted(AREAS)
        ]
        payload = {
            "schemaVersion": 1, "unit": "万kW", "horizonHours": 72,
            "areas": areas,
            "national": [{"time": row["time"], "predictedDemand": 900.0, "areaCount": 9}
                         for row in forecast_rows],
            "summary": {"demandHistorySources": {"OCCTO": 0}},
        }
        (root / "demand_forecast.json").write_text(json.dumps(payload), encoding="utf-8")
        comparison = root / "demand_forecast_comparison"
        comparison.mkdir()
        day = "2026-12-28"
        (comparison / "index.json").write_text(json.dumps({
            "schemaVersion": 1, "dates": [day], "areas": sorted(AREAS),
        }), encoding="utf-8")
        (comparison / "20261228.json").write_text(json.dumps({
            "schemaVersion": 1, "date": day,
            "areas": [{"area": area, "samples": []} for area in sorted(AREAS)],
        }), encoding="utf-8")
        assert validate_forecast(root)["forecastPoints"] == 9 * 72
        payload["areas"][0]["forecasts"] = payload["areas"][0]["forecasts"][:-1]
        (root / "demand_forecast.json").write_text(json.dumps(payload), encoding="utf-8")
        try:
            validate_forecast(root)
        except ValueError:
            pass
        else:
            raise AssertionError("a forecast missing one horizon point was accepted")
    print("[OK] demand forecast output validator self-test")


def main() -> int:
    if "--self-test" in sys.argv:
        self_test()
        return 0
    validate_forecast(Path(__file__).resolve().parent)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        raise SystemExit(1)
