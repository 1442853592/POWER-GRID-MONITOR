#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Safely import externally downloaded OCCTO reserve-block CSV files.

Put downloaded CSVs in occto_reserve_import/ and run this script. Each target
date must contain all 10 areas x 48 half-hour intervals. Existing newer
snapshots are never overwritten by an older CSV revision.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from fetch_occto_reserve import (
    ALL_AREAS,
    ARCHIVE_DIR,
    DATA_TYPES,
    JST,
    archive_daily_records,
    parse_csv_text,
)
from rebuild_occto_reserve_history_index import rebuild as rebuild_archive_index

EXPECTED_TIMES = {
    f"{minute // 60:02d}:{minute % 60:02d}"
    for minute in range(30, 1441, 30)
}
AREA_ORDER = {area: index for index, area in enumerate(ALL_AREAS)}


def decode_csv(path: Path) -> str:
    body = path.read_bytes()
    for encoding in ("utf-8-sig", "cp932", "shift_jis"):
        try:
            return body.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise RuntimeError(f"{path}: CSVの文字コードを判定できません")


def parse_source_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=JST)
    return parsed.astimezone(JST)


def sort_records(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda row: (
            str(row.get("time", "")),
            AREA_ORDER.get(str(row.get("area", "")), 999),
        ),
    )


def validate_daily_shape(day: str, rows: list[dict[str, Any]]) -> None:
    """Reject truncated days, duplicate area/interval rows and unknown areas."""
    areas = {str(row.get("area", "")) for row in rows}
    times = {str(row.get("time", "")) for row in rows}
    pairs = {
        (str(row.get("area", "")), str(row.get("time", "")))
        for row in rows
    }
    valid = (
        len(rows) == len(ALL_AREAS) * 48
        and areas == set(ALL_AREAS)
        and times == EXPECTED_TIMES
        and len(pairs) == len(ALL_AREAS) * 48
        and all(str(row.get("targetDate", "")) == day for row in rows)
    )
    if not valid:
        raise RuntimeError(
            f"{day}: 30分データの完全性チェック失敗 "
            f"(rows={len(rows)}/480, areas={len(areas)}/10, "
            f"intervals={len(times)}/48, unique area×time={len(pairs)}/480)"
        )


def existing_source(archive_dir: Path, day: str, data_type: str) -> dict[str, Any] | None:
    path = archive_dir / f"{day}.json"
    if not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    source = payload.get("sources", {}).get(data_type)
    return source if isinstance(source, dict) else None


def import_one_csv(
    path: Path,
    data_type: str,
    archive_dir: Path = ARCHIVE_DIR,
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    """Import complete date snapshots while protecting newer published revisions."""
    if data_type not in {"02", "05"}:
        raise ValueError("data_type は 02 または 05 を指定してください")

    columns, records, source_update = parse_csv_text(decode_csv(path))
    if not records:
        raise RuntimeError(f"{path}: 取込対象レコードがありません")

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in records:
        grouped[str(row["targetDate"])].append(row)

    ordered_days = sorted(grouped)
    for day in ordered_days:
        grouped[day] = sort_records(grouped[day])
        validate_daily_shape(day, grouped[day])

    incoming_updated = parse_source_timestamp(source_update)
    accepted_rows: list[dict[str, Any]] = []
    skipped_stale = 0
    skipped_identical = 0

    for day in ordered_days:
        incoming_rows = grouped[day]
        previous = existing_source(archive_dir, day, data_type)
        if previous is None:
            accepted_rows.extend(incoming_rows)
            continue

        previous_rows = previous.get("records", [])
        previous_rows = sort_records(previous_rows) if isinstance(previous_rows, list) else []
        previous_updated = parse_source_timestamp(previous.get("sourceDataUpdated"))

        if previous_rows == incoming_rows:
            if (
                incoming_updated is not None
                and previous_updated is not None
                and incoming_updated > previous_updated
            ):
                accepted_rows.extend(incoming_rows)
            else:
                skipped_identical += 1
            continue

        if incoming_updated is None:
            skipped_stale += 1
            print(
                f"[SKIP-UNVERIFIABLE] {day}: CSVにUPDATE時刻がないため既存値を保護",
                file=sys.stderr,
            )
            continue

        if previous_updated is not None and incoming_updated < previous_updated:
            skipped_stale += 1
            print(
                f"[SKIP-STALE] {day}: 既存公表 {previous_updated.isoformat()} "
                f"> CSV公表 {incoming_updated.isoformat()}",
                file=sys.stderr,
            )
            continue

        if previous_updated is not None and incoming_updated == previous_updated:
            raise RuntimeError(
                f"{day}: UPDATE時刻が同一なのに既存データと内容が異なります。"
                "安全のため上書きしません"
            )

        accepted_rows.extend(incoming_rows)

    result = {
        "dates_in_file": len(ordered_days),
        "imported_dates": len({str(row["targetDate"]) for row in accepted_rows}),
        "records_to_import": len(accepted_rows),
        "skipped_stale": skipped_stale,
        "skipped_identical": skipped_identical,
        "changed_days": 0,
    }
    if not accepted_rows:
        print(
            f"[SKIP] {path.name}: 新規・更新対象なし "
            f"(同一={skipped_identical}日 / 古い・時刻不明={skipped_stale}日)"
        )
        return result

    data_type_name = next(
        label for label, (code, _name) in {
            "next": ("02", DATA_TYPES["next"][1]),
            "day-after": ("05", DATA_TYPES["day-after"][1]),
        }.items() if code == data_type
    )
    now = datetime.now(JST).isoformat(timespec="seconds")
    min_day, max_day = min(str(row["targetDate"]) for row in accepted_rows), max(
        str(row["targetDate"]) for row in accepted_rows
    )
    metadata = {
        "updated": now,
        "sourceDataUpdated": source_update,
        "dataTypeName": data_type_name,
        "sourcePageTitle": "広域予備率情報表示（CSV取込）",
        "sourcePageUrl": "https://web-kohyo.occto.or.jp/kks-web-public/",
        "downloadPageTitle": "情報ダウンロード（外部取得CSV）",
        "downloadPageUrl": "https://web-kohyo.occto.or.jp/kks-web-public/download",
        "downloadedFileName": path.name,
        "requestUrl": None,
        "queryDateFrom": min_day.replace("-", "/"),
        "queryDateTo": max_day.replace("-", "/"),
        "csvColumns": columns,
    }

    if not dry_run:
        archive_dir.mkdir(parents=True, exist_ok=True)
        archived = archive_daily_records(accepted_rows, data_type, metadata, archive_dir)
        result["changed_days"] = archived["changed_days"]
    print(
        f"[OK] {path.name}: {result['imported_dates']}日 / "
        f"{result['records_to_import']:,}行 / "
        f"同一={skipped_identical}日 / 古い・時刻不明={skipped_stale}日"
        + (" / dry-run" if dry_run else f" / 更新日別ファイル={result['changed_days']}日")
    )
    return result


def collect_files(explicit_files: list[Path], directory: Path | None) -> list[Path]:
    paths: list[Path] = []
    if directory is not None and directory.exists():
        paths.extend(directory.glob("*.csv"))
    paths.extend(explicit_files)
    unique = {str(path.resolve()): path for path in paths}
    return sorted(unique.values(), key=lambda item: item.name.lower())


def self_test() -> None:
    import tempfile

    def make_csv(day: str, update: str, first_rate: float) -> str:
        output = io.StringIO(newline="")
        output.write(f'"{update} UPDATE"\n')
        writer = csv.writer(output, lineterminator="\n", quoting=csv.QUOTE_ALL)
        writer.writerow([
            "対象年月日", "時刻", "ブロックNo", "エリア名",
            "広域ブロック需要(MW)", "広域ブロック供給力(MW)",
            "広域ブロック予備力(MW)", "広域予備率(%)", "広域使用率(%)",
            "エリア需要(MW)", "エリア供給力(MW)", "エリア予備力(MW)",
        ])
        for time_label in sorted(EXPECTED_TIMES, key=lambda x: (int(x[:2]) * 60 + int(x[3:]))):
            for block_index, area in enumerate(ALL_AREAS, start=1):
                rate = first_rate if time_label == "00:30" and area == "北海道" else 15.0
                demand = 1000.0 + block_index
                supply = demand * (1 + rate / 100.0)
                writer.writerow([
                    day.replace("-", "/"), time_label, block_index, area,
                    demand, supply, supply - demand, rate, 100.0 - rate,
                    demand, supply, supply - demand,
                ])
        return output.getvalue()

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        inbox = root / "inbox"
        archive = root / "archive"
        inbox.mkdir()
        sample = inbox / "sample.csv"
        sample.write_text(
            "\ufeff" + make_csv("2026-12-24", "2026/12/24 15:28", 12.43),
            encoding="utf-8",
        )

        first = import_one_csv(sample, "02", archive)
        assert first["imported_dates"] == 1 and first["records_to_import"] == 480
        saved_path = archive / "2026-12-24.json"
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        assert len(saved["sources"]["02"]["records"]) == 480
        assert saved["sources"]["02"]["records"][0]["time"] == "00:30"
        assert saved["sources"]["02"]["records"][-1]["time"] == "24:00"

        identical = import_one_csv(sample, "02", archive)
        assert identical["skipped_identical"] == 1 and identical["changed_days"] == 0

        # Older data is never allowed to overwrite a newer daily snapshot.
        older = inbox / "older.csv"
        older.write_text(
            make_csv("2026-12-24", "2026/12/24 14:00", 9.99),
            encoding="utf-8",
        )
        stale = import_one_csv(older, "02", archive)
        assert stale["skipped_stale"] == 1 and stale["changed_days"] == 0
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        assert saved["sources"]["02"]["records"][0]["wide_reserve_rate"] == 12.43

        # A newer revision replaces type 02 without creating duplicates.
        newer = inbox / "newer.csv"
        newer.write_text(
            make_csv("2026-12-24", "2026/12/24 23:58", 18.25),
            encoding="utf-8",
        )
        upgraded = import_one_csv(newer, "02", archive)
        assert upgraded["changed_days"] == 1
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        assert len(saved["sources"]["02"]["records"]) == 480
        assert saved["sources"]["02"]["records"][0]["wide_reserve_rate"] == 18.25

        # Type 05 can coexist with type 02 for the same date.
        type05 = inbox / "day-after.csv"
        type05.write_text(
            make_csv("2026-12-24", "2026/12/24 23:59", 22.0),
            encoding="utf-8",
        )
        import_one_csv(type05, "05", archive)
        saved = json.loads(saved_path.read_text(encoding="utf-8"))
        assert set(saved["sources"]) == {"02", "05"}
        assert len(saved["sources"]["02"]["records"]) == 480
        assert len(saved["sources"]["05"]["records"]) == 480

        rebuilt = rebuild_archive_index(archive)
        assert rebuilt["dateCount"] == 1
        assert rebuilt["days"]["2026-12-24"]["sources"]["02"]["records"] == 480

    print("[OK] OCCTO external CSV import self-test (UTF-8 BOM / quoted rows / 480-row validation / stale protection / 02+05 coexistence)")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="OCCTO広域予備率ブロック情報CSVを日別アーカイブへ安全に取り込みます"
    )
    parser.add_argument("--data-type", choices=("02", "05"), default="02")
    parser.add_argument("--directory", type=Path, help="CSV取込フォルダー")
    parser.add_argument("--archive-dir", type=Path, default=ARCHIVE_DIR)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args()

    if args.self_test:
        self_test()
        return 0

    files = collect_files(args.files, args.directory)
    if not files:
        print("[INFO] 取り込むCSVがありません。")
        return 0

    total = {
        "files": 0, "dates": 0, "imported_dates": 0,
        "records": 0, "stale": 0, "identical": 0, "changed_days": 0,
    }
    for path in files:
        result = import_one_csv(path, args.data_type, args.archive_dir, dry_run=args.dry_run)
        total["files"] += 1
        total["dates"] += result["dates_in_file"]
        total["imported_dates"] += result["imported_dates"]
        total["records"] += result["records_to_import"]
        total["stale"] += result["skipped_stale"]
        total["identical"] += result["skipped_identical"]
        total["changed_days"] += result["changed_days"]

    if not args.dry_run and total["changed_days"]:
        index = rebuild_archive_index(args.archive_dir)
        print(
            f"[INDEX] {index['dateCount']}日 / "
            f"{index['dates'][0]}〜{index['dates'][-1]}"
        )
    print(
        f"[SUMMARY] files={total['files']} dates={total['dates']} "
        f"imported={total['imported_dates']} records={total['records']} "
        f"identical={total['identical']} stale={total['stale']} "
        f"changed={total['changed_days']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
