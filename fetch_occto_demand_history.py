#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Backfill hourly area-demand history from OCCTO's public system-information service.

The importer uses the public "需要実績（日別）" download screen (CF01S010C),
requests one area/year at a time, and keeps source MW values alongside the
forecast-model unit (万kW). Existing live demand archives are not overwritten:
the forecast engine gives those records precedence when timestamps overlap.
"""
from __future__ import annotations

from urllib.parse import urljoin
import argparse
import csv
import gzip
import io
import json
import math
import re
import tempfile
import time
from datetime import date, datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent
ARCHIVE_DIR = ROOT / "occto_demand_history"
INDEX_PATH = ARCHIVE_DIR / "index.json"

OCCTO_ROOT = "https://occtonet3.occto.or.jp/public/dfw/RP11/OCCTO/SD/"
LOGIN_URL = OCCTO_ROOT + "LOGIN_login"
SCREEN = "CF01S010C"
SCREEN_URL = OCCTO_ROOT + SCREEN
DAILY_DEMAND_DATA_KIND = "12"
USER_AGENT = "Mozilla/5.0 (compatible; POWER-GRID-MONITOR/1.0)"
REQUEST_TIMEOUT = 180

# Checkbox name, checkbox value and the exact area column in OCCTO's CSV.
AREAS = (
    ("北海道", "hkd", "01"),
    ("東北", "thk", "02"),
    ("東京", "tko", "03"),
    ("中部", "chb", "04"),
    ("北陸", "hkr", "05"),
    ("関西", "kns", "06"),
    ("中国", "cgk", "07"),
    ("四国", "skk", "08"),
    ("九州", "kys", "09"),
)
AREA_NAMES = tuple(row[0] for row in AREAS)
SOURCE_NAME = "OCCTO 系統情報サービス・需要実績（日別）"


def finite(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    raw = str(value).strip().replace(",", "").replace("，", "").replace("−", "-")
    if raw in {"", "-", "--", "—", "***", "N/A", "null"}:
        return None
    try:
        result = float(raw)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def decode_text(raw: bytes) -> str:
    for encoding in ("cp932", "utf-8-sig", "shift_jis"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError("OCCTO応答の文字コードを判定できません")

def decode_json(raw: bytes) -> Any:
    """Decode JSON responses separately from the Shift-JIS CSV payload."""
    errors = []
    for encoding in ("utf-8-sig", "cp932", "utf-8"):
        try:
            return json.loads(raw.decode(encoding))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            errors.append(f"{encoding}: {exc}")
    raise ValueError("OCCTO JSON応答を解析できません: " + " / ".join(errors))


class FormFields(HTMLParser):
    """Read default fields and enumerate selectable controls of the public form."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: list[tuple[str, str]] = []
        self.controls: list[dict[str, str]] = []
        self.current_select: dict[str, Any] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        name = values.get("name", "")
        if tag == "input" and name:
            kind = values.get("type", "text").lower()
            item = {
                "tag": "input", "name": name, "type": kind,
                "value": values.get("value", ""), "checked": "checked" in values,
                "disabled": "disabled" in values,
                "id": values.get("id", ""),
            }
            self.controls.append(item)
            if kind in {"checkbox", "radio"}:
                if "checked" in values:
                    self.fields.append((name, values.get("value", "on")))
            elif kind not in {"button", "submit", "image", "reset"}:
                self.fields.append((name, values.get("value", "")))
        elif tag == "select" and name:
            self.current_select = {
                "name": name, "value": None, "first": None, "options": [],
                "id": values.get("id", ""),
            }
        elif tag == "option" and self.current_select is not None:
            option = {
                "value": values.get("value", ""), "selected": "selected" in values,
                "label": "",
            }
            self.current_select["options"].append(option)
            if self.current_select["first"] is None:
                self.current_select["first"] = option["value"]
            if option["selected"]:
                self.current_select["value"] = option["value"]
        elif tag == "textarea" and name:
            self.controls.append({
                "tag": "textarea", "name": name, "type": "textarea",
                "value": "", "checked": False, "id": values.get("id", ""),
            })

    def handle_data(self, data: str) -> None:
        if self.current_select is not None and self.current_select["options"]:
            self.current_select["options"][-1]["label"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "select" and self.current_select is not None:
            current = self.current_select
            value = current["value"]
            if value is None:
                value = current["first"] or ""
            self.fields.append((current["name"], value))
            self.controls.append({
                "tag": "select", "name": current["name"], "type": "select",
                "value": str(value), "checked": False, "id": current["id"],
                "options": json.dumps(current["options"], ensure_ascii=False),
            })
            self.current_select = None

def replace_fields(
    fields: list[tuple[str, str]], replacements: dict[str, str]
) -> list[tuple[str, str]]:
    return [(key, value) for key, value in fields if key not in replacements] + list(replacements.items())


def find_named_values(value: Any, names: set[str]) -> dict[str, str]:
    found: dict[str, str] = {}
    if isinstance(value, dict):
        name = value.get("name")
        if name in names:
            found[str(name)] = str(value.get("value", ""))
        for child in value.values():
            found.update(find_named_values(child, names))
    elif isinstance(value, list):
        for child in value:
            found.update(find_named_values(child, names))
    return found


class OcctoDemandClient:
    """Cookie-backed OCCTO public download session using its form workflow."""

    def __init__(self, timeout: int = REQUEST_TIMEOUT) -> None:
        try:
            import requests
        except ImportError as exc:
            raise RuntimeError("OCCTOの実データ取得には requests が必要です（pip install requests）") from exc
        self.timeout = timeout
        self.session = requests.Session()
        self.form_fields: list[tuple[str, str]] | None = None
        self.form_controls: list[dict[str, Any]] = []

    def open_download_screen(self) -> None:
        # Match the public service's browser/session sequence.
        self.session.get(LOGIN_URL, timeout=self.timeout).raise_for_status()
        query = urlencode({"fwExtention.pathInfo": SCREEN, "fwExtention.prgbrh": "0"})
        screen = self.session.post(SCREEN_URL + "?" + query, data={}, timeout=self.timeout)
        screen.raise_for_status()
        parser = FormFields()
        parser.feed(screen.text)
        if not parser.fields:
            raise RuntimeError("OCCTOの需要実績ダウンロード画面からフォーム項目を取得できません")
        self.form_fields = parser.fields
        self.form_controls = parser.controls
        print("[INFO] OCCTO download form fields: " + ", ".join(name for name, _value in parser.fields))

        # The area selector is dynamically populated by first-party JavaScript.
        # Capture only the relevant selector logic to make future public-form
        # changes diagnosable without dumping unrelated page source.
        script_urls = re.findall(
            r"""<script\b[^>]*\bsrc\s*=\s*["']([^"']+)["']""", screen.text, re.I
        )
        print("[INFO] OCCTO script assets: " + json.dumps(script_urls[:40], ensure_ascii=False))
        inspected = 0
        for script_url in script_urls:
            absolute = urljoin(SCREEN_URL, script_url)
            try:
                script_response = self.session.get(absolute, timeout=self.timeout)
                script_response.raise_for_status()
                script_text = script_response.text
            except Exception:
                continue
            if not re.search(r"(?:OCCTO|RP11|area|demand|common)", absolute + script_text[:400], re.I):
                continue
            positions = [
                match.start() for match in re.finditer(
                    r"areaNndHdn|areaNnd|areaSum|areaDataKnd|allAreaSectDwld", script_text
                )
            ]
            if positions:
                excerpts = []
                for position in positions[:20]:
                    excerpt = re.sub(r"\s+", " ", script_text[max(0, position - 360):position + 900])
                    excerpts.append(excerpt[:1250])
                print("[INFO] OCCTO selector JS " + absolute + ": " + json.dumps(excerpts, ensure_ascii=False))
                inspected += 1
            if absolute.split("?")[0].endswith("CF01S010P.js"):
                function_names = (
                    "areaDataKndChange", "areaAllTermDwldChange",
                    "toAreaEditMode", "sendAjaxAction_csv", "getAreaNnd",
                )
                function_details = []
                for function_name in function_names:
                    patterns = (
                        rf"function\s+{function_name}\s*\([^)]*\)\s*\{{",
                        rf"{function_name}\s*=\s*function\s*\([^)]*\)\s*\{{",
                    )
                    for pattern in patterns:
                        match = re.search(pattern, script_text)
                        if not match:
                            continue
                        start_pos = match.start()
                        brace = script_text.find("{", match.start())
                        depth = 0
                        finish = brace
                        while finish < len(script_text):
                            if script_text[finish] == "{":
                                depth += 1
                            elif script_text[finish] == "}":
                                depth -= 1
                                if depth == 0:
                                    finish += 1
                                    break
                            finish += 1
                        snippet = re.sub(r"\s+", " ", script_text[start_pos:min(finish, start_pos + 9000)])
                        function_details.append({"name": function_name, "body": snippet[:8500]})
                        break
                print("[INFO] OCCTO selector functions: " + json.dumps(function_details, ensure_ascii=False))
            if inspected >= 4:
                break
        inline_scripts = re.findall(r"<script\b[^>]*>(.*?)</script\s*>", screen.text, re.I | re.S)
        for inline in inline_scripts:
            if re.search(r"areaNndHdn|areaNnd|areaSum|areaDataKnd", inline):
                snippets = []
                for match in list(re.finditer(r"areaNndHdn|areaNnd|areaSum|areaDataKnd", inline))[:8]:
                    snippets.append(re.sub(r"\s+", " ", inline[max(0, match.start()-240):match.start()+620])[:900])
                print("[INFO] OCCTO selector inline JS: " + json.dumps(snippets, ensure_ascii=False))
        # The HTML parser is local to open_download_screen(); use the
        # parsed state retained on this client instead of that out-of-scope name.
        focus = [(name, value) for name, value in (self.form_fields or [])
                 if any(token in name.lower() for token in ("jyyu", "area", "ajax", "request", "download", "transition", "tab"))]
        controls = [item for item in (self.form_controls or [])
                    if any(token in item["name"].lower() for token in ("jyyu", "area", "ajax", "request", "download", "transition", "tab"))]
        print("[INFO] OCCTO selected form values: " + repr(focus))
        print("[INFO] OCCTO selectable form controls: " + json.dumps(controls, ensure_ascii=False))

    def _post_action(
        self, fields: list[tuple[str, str]], action: str
    ) -> tuple[bytes, dict[str, str]]:
        # The downloaded form includes empty action fields. Remove them before
        # appending one authoritative action/sub-action pair; duplicate keys
        # can make the server ignore the requested AJAX action.
        pairs = [
            (name, value) for name, value in fields
            if name not in {"fwExtention.actionType", "fwExtention.actionSubType"}
        ] + [
            ("fwExtention.actionType", "reference"),
            ("fwExtention.actionSubType", action),
        ]
        headers = {} if action == "download" else {"sdReqType": "AJAX"}
        response = self.session.post(
            SCREEN_URL, data=pairs, headers=headers, timeout=self.timeout
        )
        response.raise_for_status()
        response_headers = dict(response.headers)
        response_headers["_final_url"] = response.url
        response_headers["_status"] = str(response.status_code)

        if action != "download":
            try:
                payload = response.json()
            except ValueError as exc:
                plain = re.sub(r"<script\b[^>]*>.*?</script>", " ", response.text, flags=re.I | re.S)
                plain = re.sub(r"<style\b[^>]*>.*?</style>", " ", plain, flags=re.I | re.S)
                plain = unescape(re.sub(r"<[^>]+>", " ", plain))
                plain = " ".join(plain.split())
                sample = plain[:1800]
                field_names = ", ".join(name for name, _value in fields)
                raise RuntimeError(
                    f"OCCTOの{action}応答がJSONではありません"
                    f" (status={response.status_code}, "
                    f"content-type={response.headers.get('Content-Type', '')}, "
                    f"url={response.url}, fields={field_names}, message={sample!r})"
                ) from exc
            root = payload.get("root", {}) if isinstance(payload, dict) else {}
            if root.get("errMessage"):
                raise RuntimeError("OCCTOがCSV保存要求を拒否しました: " + str(root["errMessage"]))
        return response.content, response_headers

    def download_area_year(self, area: str, start: date, end: date) -> bytes:
        """Download one area's annual daily-demand CSV using the current area selector."""
        if self.form_fields is None:
            self.open_download_screen()
        area_config = next((item for item in AREAS if item[0] == area), None)
        if area_config is None:
            raise ValueError(f"未対応のOCCTOエリアです: {area}")
        _area_name, area_checkbox, area_code = area_config
        # For daily demand (areaDataKnd=12), OCCTO enables the area checkboxes
        # (hkd/thk/...); areaNnd is a disabled dropdown and must stay blank.
        # Posting areaNnd caused YA000020SE: "対象エリアが入力されていません".
        selected = replace_fields(self.form_fields or [], {
            "areaDataKnd": DAILY_DEMAND_DATA_KIND,
            area_checkbox: area_code,
            "areaNngpFrom": start.strftime("%Y/%m/%d"),
            "areaNngpTo": end.strftime("%Y/%m/%d"),
        })
        print("[INFO] OCCTO area selection payload: " + json.dumps(
            [(name, value) for name, value in selected
             if "area" in name.lower() or name in {"hkd", "thk", "tko", "chb", "hkr", "kns", "cgk", "skk", "kys", "oki"}],
            ensure_ascii=False
        ))
        region_ids = {"hkd", "thk", "tko", "chb", "hkr", "kns", "cgk", "skk", "kys", "oki"}
        region_controls = [item for item in self.form_controls
                           if item.get("id") in region_ids or item.get("name") in region_ids]
        print("[INFO] OCCTO region checkbox definitions: " + json.dumps(
            region_controls, ensure_ascii=False
        ))
        region_definition = next(
            (item for item in region_controls
             if item.get("id") == area_checkbox or item.get("name") == area_checkbox),
            None,
        )
        if region_definition is None:
            raise RuntimeError(
                f"OCCTOフォームにエリア選択チェックボックスがありません: {area_checkbox}"
            )
        if region_definition.get("value") and region_definition["value"] != area_code:
            raise RuntimeError(
                f"OCCTOエリア選択値が公式フォームと一致しません: "
                f"{area_checkbox} expected={area_code!r} actual={region_definition['value']!r}"
            )
        print_body, _print_headers = self._post_action(selected, "print")
        try:
            print_payload = decode_json(print_body)
            print_root = print_payload.get("root", {}) if isinstance(print_payload, dict) else {}
            print_area_values = find_named_values(
                print_root, {"areaNnd", "areaNndHdn", "areaNngpFrom", "areaNngpTo", "areaNngp"}
            )
            print_area_keys = []
            def walk_area(value: Any, path: str = "root") -> None:
                if isinstance(value, dict):
                    for key, child in value.items():
                        if any(token in str(key).lower() for token in ("area", "option", "select", "list")):
                            print_area_keys.append((path + "." + str(key), str(child)[:500]))
                        walk_area(child, path + "." + str(key))
                elif isinstance(value, list):
                    for index, child in enumerate(value[:20]):
                        walk_area(child, path + f"[{index}]")
            walk_area(print_root)
            print("[INFO] OCCTO print selector values: " + json.dumps(print_area_values, ensure_ascii=False))
            print("[INFO] OCCTO print selector structures: " + json.dumps(print_area_keys[:30], ensure_ascii=False))
        except Exception as exc:
            print(f"[WARN] OCCTO print selector diagnostics failed: {exc}")
        ok_body, _ok_headers = self._post_action(selected, "ok")
        payload = decode_json(ok_body)
        root = payload.get("root", {}) if isinstance(payload, dict) else {}
        tokens = find_named_values(root.get("bizRoot", {}).get("header", {}), {"downloadKey", "requestToken"})
        if not {"downloadKey", "requestToken"}.issubset(tokens):
            raise RuntimeError("OCCTO応答にCSV保存用トークンがありません")
        final_fields = replace_fields(selected, tokens)
        content, headers = self._post_action(final_fields, "download")
        content_type = next((value for key, value in headers.items() if key.lower() == "content-type"), "")
        if not content or "text/html" in content_type.lower():
            raise RuntimeError(
                f"OCCTOがCSVではなく画面を返しました（Content-Type={content_type or '不明'}）"
            )
        return content


def parse_attempt_datetime(value: Any) -> datetime | None:
    """Parse persisted error timestamps into timezone-aware JST datetimes."""
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=JST)
    return parsed.astimezone(JST)


def parse_date(value: str) -> date | None:
    value = str(value or "").strip()
    for pattern in ("%Y/%m/%d", "%Y-%m-%d", "%Y年%m月%d日"):
        try:
            return datetime.strptime(value, pattern).date()
        except ValueError:
            pass
    return None


def parse_interval_start(value: str) -> tuple[int, int] | None:
    match = re.search(r"(?<!\d)(\d{1,2}):(\d{2})", str(value or ""))
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if not 0 <= hour <= 23 or minute != 0:
        return None
    return hour, minute


def parse_csv_records(
    raw_csv: bytes, area: str | None, start: date, end: date, fetched_at: str
) -> list[dict[str, Any]]:
    """Parse one selected area or all nine area columns from a daily OCCTO CSV."""
    text = decode_text(raw_csv)
    rows = list(csv.reader(io.StringIO(text)))
    header_index = None
    date_index = time_index = None
    area_indices: dict[str, int] = {}
    for index, row in enumerate(rows):
        cells = [str(cell).strip().lstrip("\ufeff") for cell in row]
        date_candidates = [i for i, cell in enumerate(cells) if cell in {"年月日", "日付"}]
        time_candidates = [i for i, cell in enumerate(cells) if cell in {"時間帯", "時刻"}]
        candidate_areas = {name: cells.index(name) for name in AREA_NAMES if name in cells}
        has_areas = len(candidate_areas) >= 9 if area is None else area in candidate_areas
        if date_candidates and time_candidates and has_areas:
            header_index = index
            date_index, time_index = date_candidates[0], time_candidates[0]
            area_indices = candidate_areas if area is None else {area: candidate_areas[area]}
            break
    if header_index is None or date_index is None or time_index is None or not area_indices:
        raise RuntimeError(
            "OCCTO CSVに年月日・時間帯・対象エリア列がありません"
            f" (targetArea={area!r}, headerRows={rows[:8]!r})"
        )

    records: list[dict[str, Any]] = []
    nonempty_counts = {name: 0 for name in area_indices}
    for row in rows[header_index + 1:]:
        if max([date_index, time_index, *area_indices.values()]) >= len(row):
            continue
        day = parse_date(row[date_index])
        interval = parse_interval_start(row[time_index])
        if day is None or interval is None or day < start or day > end:
            continue
        hour, minute = interval
        time_text = datetime(day.year, day.month, day.day, hour, minute).strftime("%Y-%m-%dT%H:%M")
        for area_name, column_index in area_indices.items():
            source_mw = finite(row[column_index])
            if source_mw is None or source_mw <= 0:
                continue
            nonempty_counts[area_name] += 1
            # OCCTO reports MWh for a one-hour period, numerically equal to
            # interval-average MW. Convert MW to the model unit 万kW.
            records.append({
                "area": area_name,
                "time": time_text,
                "demand": round(source_mw / 10.0, 3),
                "sourceValueMW": round(source_mw, 3),
                "source": "OCCTO_daily_actual",
                "sourceRetrievedAt": fetched_at,
            })
    if not records:
        header = rows[header_index] if header_index is not None else []
        sample_rows = rows[header_index + 1:header_index + 7] if header_index is not None else rows[:8]
        raise RuntimeError(
            "OCCTO CSVに需要実績の時間値がありません"
            f" (targetArea={area!r}, areaColumns={area_indices!r}, "
            f"nonemptyAreaValues={nonempty_counts!r}, header={header!r}, "
            f"sampleRows={sample_rows!r})"
        )
    unique_days = {row["time"][:10] for row in records}
    if len(unique_days) < min(20, (end - start).days + 1):
        raise RuntimeError(
            f"OCCTO {start.year}: 取得日数が少なすぎます（{len(unique_days)}日）"
        )
    return records


def read_gzip_json(path: Path, default: Any = None) -> Any:
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, EOFError, ValueError):
        return default


def write_gzip_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile("wb", dir=path.parent, delete=False) as handle:
        temp_name = handle.name
        with gzip.GzipFile(filename="", mode="wb", fileobj=handle, mtime=0, compresslevel=9) as zipped:
            zipped.write(raw)
    Path(temp_name).replace(path)


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        handle.write(raw)
        temp_name = handle.name
    Path(temp_name).replace(path)


def archive_records(
    records: list[dict[str, Any]], fetched_at: str, out_dir: Path = ARCHIVE_DIR
) -> tuple[int, int]:
    by_month: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for row in records:
        month = str(row["time"])[:7].replace("-", "")
        by_month.setdefault(month, {})[(row["area"], row["time"])] = row
    changed_months = 0
    point_count = 0
    for month, incoming in sorted(by_month.items()):
        path = out_dir / f"{month}.json.gz"
        old_payload = read_gzip_json(path, {}) if path.exists() else {}
        old_rows = old_payload.get("records", []) if isinstance(old_payload, dict) else []
        merged: dict[tuple[str, str], dict[str, Any]] = {}
        for row in old_rows if isinstance(old_rows, list) else []:
            if isinstance(row, dict) and row.get("area") in AREA_NAMES and row.get("time"):
                demand = finite(row.get("demand"))
                if demand is not None and demand > 0:
                    merged[(row["area"], row["time"])] = row
        merged.update(incoming)
        ordered = sorted(merged.values(), key=lambda row: (row["time"], AREA_NAMES.index(row["area"])))
        payload = {
            "schemaVersion": 1,
            "month": month,
            "unit": "万kW",
            "source": SOURCE_NAME,
            "sourceUnit": "MW (1時間コマのMWhと数値同値)",
            "conversion": "model demand = OCCTO hourly value in MW / 10",
            "updatedAt": fetched_at,
            "records": ordered,
        }
        if old_rows != ordered or old_payload.get("month") != month:
            write_gzip_json_atomic(path, payload)
            changed_months += 1
        point_count += len(ordered)
    return changed_months, point_count


def load_state(path: Path = INDEX_PATH) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            value.setdefault("completedRequests", {})
            value.setdefault("lastErrors", {})
            return value
    except (OSError, ValueError):
        pass
    return {
        "schemaVersion": 1,
        "source": SOURCE_NAME,
        "coverageStart": "2016-04-01",
        "unit": "万kW",
        "completedRequests": {},
        "lastErrors": {},
    }


def request_key(year: int, area: str) -> str:
    return f"{year}:{area}"


def backfill(
    max_requests: int,
    start_year: int = 2016,
    end_date: date | None = None,
    force: bool = False,
    sleep_seconds: float = 1.0,
) -> dict[str, Any]:
    """Fetch one area's annual CSV per request and resume by area/year."""
    end_date = end_date or (datetime.now(JST).date() - timedelta(days=1))
    state = load_state()
    completed = state.get("completedRequests", {})
    if not isinstance(completed, dict):
        completed = {}
    errors = state.get("lastErrors", {})
    if not isinstance(errors, dict):
        errors = {}

    # Old index entries stored the requested year range, not the actual
    # first/last observation dates. Normalize them from the parsed CSV bounds
    # so a partial-year archive is never presented as a full-year history.
    index_normalized = False
    for entry in completed.values():
        if not isinstance(entry, dict):
            continue
        first_stamp = parse_attempt_datetime(entry.get("firstTime"))
        last_stamp = parse_attempt_datetime(entry.get("lastTime"))
        if first_stamp is None or last_stamp is None:
            continue
        actual_from = first_stamp.date().isoformat()
        actual_to = last_stamp.date().isoformat()
        if entry.get("dateFrom") != actual_from or entry.get("dateTo") != actual_to:
            entry["dateFrom"] = actual_from
            entry["dateTo"] = actual_to
            index_normalized = True
    if index_normalized:
        state["completedRequests"] = completed
        state["updatedAt"] = datetime.now(JST).isoformat(timespec="seconds")
        write_json_atomic(INDEX_PATH, state)

    attempted = successful = failed = changed_months = imported_points = 0

    for year in range(start_year, end_date.year + 1):
        range_start = date(2016, 4, 1) if year == 2016 else date(year, 1, 1)
        range_end = min(date(year, 12, 31), end_date)
        if range_end < range_start:
            continue
        for area in AREA_NAMES:
            key = request_key(year, area)
            previous = completed.get(key)
            if not force and isinstance(previous, dict):
                # Reuse a completed archive if it already reaches the requested
                # end date. For the current year, refresh only when a new day
                # has become available instead of skipping that year forever.
                if str(previous.get("dateTo", "")) >= range_end.isoformat():
                    continue
            previous_error = errors.get(key)
            if not force and isinstance(previous_error, dict):
                last_attempt = parse_attempt_datetime(previous_error.get("at"))
                # A single unavailable/invalid area-year must not block the
                # remaining 9-area backfill queue. Retry failed slots after
                # 24 hours, while continuing with the next area immediately.
                if last_attempt and datetime.now(JST) - last_attempt < timedelta(hours=24):
                    continue
            if attempted >= max_requests:
                state["completedRequests"] = completed
                state["lastErrors"] = errors
                state["updatedAt"] = datetime.now(JST).isoformat(timespec="seconds")
                write_json_atomic(INDEX_PATH, state)
                return {
                    "attempted": attempted, "successful": successful, "failed": failed,
                    "changedMonths": changed_months, "importedPoints": imported_points,
                    "complete": False, "nextRequest": key,
                }

            attempted += 1
            fetched_at = datetime.now(JST).isoformat(timespec="seconds")
            try:
                client = OcctoDemandClient()
                raw = client.download_area_year(area, range_start, range_end)
                rows = parse_csv_records(raw, area, range_start, range_end, fetched_at)
                month_changes, _month_points = archive_records(rows, fetched_at)
                first_time = min(row["time"] for row in rows)
                last_time = max(row["time"] for row in rows)
                completed[key] = {
                    "area": area, "year": year, "dateFrom": first_time[:10],
                    "dateTo": last_time[:10], "points": len(rows),
                    "firstTime": first_time,
                    "lastTime": last_time,
                    "completedAt": fetched_at,
                }
                errors.pop(key, None)
                successful += 1
                imported_points += len(rows)
                changed_months += month_changes
                state["completedRequests"] = completed
                state["lastErrors"] = errors
                state["updatedAt"] = fetched_at
                write_json_atomic(INDEX_PATH, state)
                print(
                    f"[OK] OCCTO {year} {area}: {len(rows):,} hourly rows "
                    f"({min(row['time'] for row in rows)}〜{max(row['time'] for row in rows)})"
                )
            except Exception as exc:
                failed += 1
                errors[key] = {
                    "area": area, "year": year, "at": fetched_at,
                    "error": f"{type(exc).__name__}: {exc}",
                }
                state["completedRequests"] = completed
                state["lastErrors"] = errors
                state["updatedAt"] = fetched_at
                write_json_atomic(INDEX_PATH, state)
                print(f"[WARN] OCCTO {year} {area}: {type(exc).__name__}: {exc}")
            if sleep_seconds > 0:
                time.sleep(sleep_seconds)

    total_requests = (end_date.year - start_year + 1) * len(AREA_NAMES)
    is_complete = sum(
        1 for year in range(start_year, end_date.year + 1)
        for area in AREA_NAMES
        if request_key(year, area) in completed
    ) >= total_requests
    previous_complete = state.get("complete")
    state["completedRequests"] = completed
    state["lastErrors"] = errors
    state["requestedStartYear"] = start_year
    state["requestedEndDate"] = end_date.isoformat()
    state["complete"] = is_complete
    if attempted or previous_complete != is_complete:
        state["updatedAt"] = datetime.now(JST).isoformat(timespec="seconds")
        write_json_atomic(INDEX_PATH, state)
    return {
        "attempted": attempted, "successful": successful, "failed": failed,
        "changedMonths": changed_months, "importedPoints": imported_points,
        "complete": is_complete, "nextRequest": None,
    }


def run_self_test() -> None:
    from tempfile import TemporaryDirectory

    html = (
        '<input type="hidden" name="csrf" value="abc">'
        '<select name="kind"><option value="1">A</option><option value="12" selected>B</option></select>'
        '<input type="checkbox" name="hkd" value="01">'
    )
    form = FormFields()
    form.feed(html)
    assert ("csrf", "abc") in form.fields
    assert ("kind", "12") in form.fields
    assert ("hkd", "01") not in form.fields
    updated = replace_fields(form.fields, {"kind": "12", "hkd": "01"})
    assert ("kind", "12") in updated and ("hkd", "01") in updated
    # Daily actuals use region checkboxes; areaNnd is disabled for this data kind.
    occto_area_fields = replace_fields(
        [("areaDataKnd", "11"), ("areaNnd", ""), ("areaNndHdn", "")],
        {"areaDataKnd": DAILY_DEMAND_DATA_KIND, "hkd": "01",
         "areaNngpFrom": "2016/04/01", "areaNngpTo": "2016/12/31"},
    )
    assert ("hkd", "01") in occto_area_fields
    assert any(item.get("name") == "hkd" for item in form.controls)
    assert ("areaNnd", "01") not in occto_area_fields
    assert parse_attempt_datetime("2026-12-27T18:54:22+09:00") == datetime(2026, 12, 27, 18, 54, 22, tzinfo=JST)
    assert parse_attempt_datetime("2026-12-27T09:54:22Z") == datetime(2026, 12, 27, 18, 54, 22, tzinfo=JST)
    assert parse_attempt_datetime("invalid") is None

    sample = (
        "年月日,時間帯,北海道,東北,東京,中部,北陸,関西,中国,四国,九州\n"
        "2020/01/01,00:00～01:00,1000,1100,1200,1300,1400,1500,1600,1700,1800\n"
        "2020/01/01,01:00～02:00,1010,1110,1210,1310,1410,1510,1610,1710,1810\n"
        "2020/01/01,日電力量,,,,,,,,,\n"
    ).encode("cp932")
    rows = parse_csv_records(sample, "東京", date(2020, 1, 1), date(2020, 1, 1), "2026-12-26T00:00:00+09:00")
    assert len(rows) == 2
    assert rows[0]["time"] == "2020-01-01T00:00"
    assert rows[0]["sourceValueMW"] == 1200.0 and rows[0]["demand"] == 120.0
    all_rows = parse_csv_records(sample, None, date(2020, 1, 1), date(2020, 1, 1), "2026-12-26T00:00:00+09:00")
    assert len(all_rows) == 18 and len({row["area"] for row in all_rows}) == 9
    with TemporaryDirectory() as temp:
        changed, total = archive_records(rows, "2026-12-26T00:00:00+09:00", Path(temp))
        assert changed == 1 and total == 2
        archived = read_gzip_json(Path(temp) / "202001.json.gz", {})
        assert archived["unit"] == "万kW" and len(archived["records"]) == 2
    print("[OK] OCCTO historical demand parser / unit conversion / monthly archive self-test")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--max-requests", type=int, default=18,
                        help="最大取得リクエスト数（1リクエスト＝全9エリア×1年、既定18）")
    parser.add_argument("--start-year", type=int, default=2025, help="取得開始年（直近実績から確認するため既定2025）")
    parser.add_argument("--force", action="store_true",
                        help="取得済みのエリア・年も再取得してOCCTOの訂正値を反映")
    parser.add_argument("--no-wait", action="store_true",
                        help="リクエスト間の待機を行わない（通常は使用しない）")
    args = parser.parse_args()
    if args.self_test:
        run_self_test()
        return 0
    if args.max_requests < 1:
        parser.error("--max-requests は1以上を指定してください")
    if args.start_year < 2016 or args.start_year > datetime.now(JST).year:
        parser.error("--start-year は2016年以降の現在年以下を指定してください")
    result = backfill(
        args.max_requests, start_year=args.start_year, force=args.force,
        sleep_seconds=0 if args.no_wait else 1.0,
    )
    print(
        "[SUMMARY] OCCTO需要実績: attempted={attempted} success={successful} "
        "failed={failed} imported={importedPoints:,} hourly rows / "
        "{changedMonths} monthly archives changed / complete={complete}".format(**result)
    )
    if result.get("nextRequest"):
        print("[NEXT] 次回の再開位置: " + result["nextRequest"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
