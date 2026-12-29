#!/usr/bin/env python3
"""Static contract tests for every GitHub Actions workflow in this repository."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def load_workflow(path: Path) -> dict:
    try:
        payload = yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    except Exception as exc:
        raise AssertionError(f"{path.relative_to(ROOT)}: YAML parse error: {exc}") from exc
    require(isinstance(payload, dict), f"{path.name}: root YAML value must be a mapping")
    require(bool(payload.get("name")), f"{path.name}: workflow name is missing")
    require(isinstance(payload.get("on"), dict), f"{path.name}: event triggers are missing")
    require(isinstance(payload.get("jobs"), dict) and bool(payload["jobs"]), f"{path.name}: jobs are missing")

    allowed_events = {"push", "pull_request", "workflow_dispatch", "schedule", "workflow_call", "workflow_run", "repository_dispatch"}
    require(
        bool(allowed_events.intersection(payload["on"])),
        f"{path.name}: no supported workflow trigger is configured",
    )

    for job_name, job in payload["jobs"].items():
        require(isinstance(job, dict), f"{path.name}/{job_name}: job must be a mapping")
        require(bool(job.get("runs-on") or job.get("uses")),
                f"{path.name}/{job_name}: runs-on or reusable workflow is required")
        if "uses" not in job:
            steps = job.get("steps")
            require(isinstance(steps, list) and bool(steps),
                    f"{path.name}/{job_name}: steps are missing")
            for step in steps:
                if isinstance(step, dict) and step.get("uses"):
                    reference = str(step["uses"])
                    require(reference.startswith("./") or "@" in reference,
                            f"{path.name}/{job_name}: action is not version-pinned: {reference}")

    permissions = payload.get("permissions", {})
    if isinstance(permissions, dict) and permissions.get("contents") == "write":
        concurrency = payload.get("concurrency")
        require(isinstance(concurrency, dict) and bool(concurrency.get("group")),
                f"{path.name}: a contents:write workflow must define a concurrency group")

    schedule = payload["on"].get("schedule", [])
    if schedule:
        require(isinstance(schedule, list), f"{path.name}: schedule must be a list")
        for item in schedule:
            require(isinstance(item, dict) and bool(item.get("cron")),
                    f"{path.name}: every schedule entry must define cron")

    return payload


def main() -> int:
    files = sorted(WORKFLOW_DIR.glob("*.yml")) + sorted(WORKFLOW_DIR.glob("*.yaml"))
    require(bool(files), "No workflow YAML files were found")

    names: dict[str, str] = {}
    payloads: dict[str, dict] = {}
    for path in files:
        payload = load_workflow(path)
        name = str(payload["name"])
        require(name not in names,
                f"duplicate workflow name {name!r}: {names.get(name)} and {path.name}")
        names[name] = path.name
        payloads[path.name] = payload

    updater_path = WORKFLOW_DIR / "updata.yml"
    official_path = WORKFLOW_DIR / "backfill-official-demand-history.yml"
    require(updater_path.is_file(), "five-minute updater workflow is missing")
    require(official_path.is_file(), "official demand backfill workflow is missing")

    updater = updater_path.read_text(encoding="utf-8")
    expected_official_exclusion = ":(exclude)official_demand_history/**"
    expected_forecast_exclusion = ":(exclude)demand_forecast.json"
    require(updater.count("git add -A -- .") == 2,
            "both updater commit points must stage generated live data")
    require(updater.count(expected_official_exclusion) == 2,
            "both updater commit points must exclude the official demand archive")
    require(updater.count(expected_forecast_exclusion) == 2,
            "both updater commit points must exclude forecast-owned output")
    require(updater.count("git status --short --untracked-files=all -- official_demand_history/ demand_forecast.json") == 2,
            "both updater commit points must fail closed if dedicated archives are modified")
    require("python fetch_demand_forecast.py" not in updater,
            "the 5-minute updater must not run the long 9-area forecast fitting process")
    require('path.name.removesuffix(".json.gz")' in updater
            and "expectedMonth" in updater and 'path.stem' not in updater,
            "compound .json.gz archive month keys must be parsed without Path.stem truncation")
    archive_check = updater.split(
        "      - name: Validate committed official demand model archive (read-only)", 1
    )[1].split("      - name: Fetch and validate OCCTO reserve-rate CSV", 1)[0]
    require("import math" in archive_check and "math.isfinite(demand)" in archive_check,
            "the read-only official model archive validator must import its finite-number dependency")
    require("coverageMinutes" in updater,
            "official model-hour archives must verify their hourly interval coverage")

    forecast_workflow_path = WORKFLOW_DIR / "demand-forecast-refresh.yml"
    require(forecast_workflow_path.is_file(), "dedicated demand forecast workflow is missing")
    forecast_workflow = forecast_workflow_path.read_text(encoding="utf-8")
    require("python fetch_demand_forecast.py" in forecast_workflow
            and "python validate_demand_forecast.py" in forecast_workflow,
            "the forecast workflow must fit and validate the production forecast")
    require('- cron: "7 * * * *"' in forecast_workflow
            and 'timezone: "Asia/Tokyo"' in forecast_workflow,
            "the forecast workflow must refresh hourly in Japan time")
    for protected in ("weather_history_archive", "weather_forecast_history",
                      "demand_forecast_history", "demand_forecast_comparison"):
        require(protected in forecast_workflow,
                f"the forecast workflow must own its output tree: {protected}")

    # Check for a real shell invocation, not the regex string inside this guard.
    rebuild_invocation = re.compile(
        r"^\s*python\s+backfill_official_demand_history\.py\s+--rebuild-model-history-only(?:\s|$)",
        re.MULTILINE,
    )
    require(not rebuild_invocation.search(updater),
            "the five-minute updater must not write the official native/hourly archive")

    triggers = payloads["updata.yml"]["on"]
    scheduled = triggers.get("schedule", [])
    require(any(item.get("cron") == "*/5 * * * *" and item.get("timezone") == "Asia/Tokyo"
                for item in scheduled),
            "the data updater must run every five minutes in Asia/Tokyo")
    updater_concurrency = payloads["updata.yml"].get("concurrency", {})
    require(updater_concurrency.get("queue") == "max",
            "the five-minute updater must retain queued refreshes")
    require("github.event_name" not in str(updater_concurrency.get("group", "")),
            "schedule, push and manual refreshes must share one serialized writer queue")
    priority_step_markers = [
        "      - name: Fetch and validate data.json",
        "      - name: Fetch and validate OCCTO reserve-rate CSV",
        "      - name: Validate OCCTO daily history archive",
        "      - name: Fetch and validate OCCTO day-after reserve-rate CSV",
        "      - name: Fetch official imbalance prices and basis data",
        "      - name: Validate official imbalance dataset",
        "      - name: Publish priority feeds early (power, wide-area reserve and imbalance)",
        "      - name: Fetch and validate nine-area generation mix",
    ]
    require(all(marker in updater for marker in priority_step_markers),
            "the five-minute updater must contain the complete priority data sequence")
    priority_positions = [updater.index(marker) for marker in priority_step_markers]
    require(priority_positions == sorted(priority_positions),
            "both OCCTO reserve feeds and ICS imbalance prices must be fetched, validated and published before secondary feeds")

    watchdog_path = WORKFLOW_DIR / "five-minute-refresh-watchdog.yml"
    require(watchdog_path.is_file(), "five-minute refresh watchdog is missing")
    watchdog = watchdog_path.read_text(encoding="utf-8")
    watchdog_triggers = payloads[watchdog_path.name]["on"].get("schedule", [])
    require(any(item.get("cron") == "2-57/5 * * * *"
                and item.get("timezone") == "Asia/Tokyo"
                for item in watchdog_triggers),
            "the watchdog must run every five minutes on an offset JST schedule")
    require(payloads[watchdog_path.name].get("permissions", {}).get("actions") == "write",
            "the watchdog needs Actions write permission to dispatch recovery")
    watchdog_events = payloads[watchdog_path.name]["on"]
    require("Update power grid data" in watchdog_events.get("workflow_run", {}).get("workflows", [])
            and "completed" in watchdog_events.get("workflow_run", {}).get("types", []),
            "the watchdog must react to completed primary updater runs")
    require("run.get(\"display_title\") == \"Watchdog recovery\"" in watchdog
            and 'inputs": {"recovery": "true"}' in watchdog
            and "actions/workflows/updata.yml/dispatches" in watchdog
            and "success_age < 300" in watchdog
            and "latest_failed" in watchdog
            and "recent_rescues" in watchdog,
            "the watchdog must recover failed or stale runs and cool down only its own rescue dispatches")
    require("inputs.recovery" in updater and "type: boolean" in updater,
            "the updater must label watchdog recovery runs separately from normal manual refreshes")

    writers = {
        path.name
        for path in files
        if re.search(r"^\s*git add\s+official_demand_history/", path.read_text(encoding="utf-8"), re.MULTILINE)
    }
    require(writers == {official_path.name},
            f"official_demand_history must have exactly one workflow writer; found {sorted(writers)}")

    hokuriku_path = WORKFLOW_DIR / "official-area-demand-snapshot.yml"
    require(hokuriku_path.is_file(), "official area-demand snapshot recovery workflow is missing")
    hokuriku_workflow = hokuriku_path.read_text(encoding="utf-8")
    require("python fetch_official_power.py --self-test" in hokuriku_workflow
            and "python fetch_official_power.py --previous-data data.json" in hokuriku_workflow,
            "official area-demand recovery must run parser tests and fetch with last-good fallback")
    require('row.get("area") == "北陸"' in hokuriku_workflow
            and 'hokuriku.get("status") == "error"' in hokuriku_workflow,
            "official area-demand recovery must fail closed when Hokuriku remains in error")

    browser_path = WORKFLOW_DIR / "browser-smoke.yml"
    require(browser_path.is_file(), "browser smoke workflow is missing")
    browser = browser_path.read_text(encoding="utf-8")
    require("tests/test_dashboard_browser.py" in browser,
            "browser smoke workflow must execute the dashboard browser test")

    # Verify the browser re-requests published data when its generation timestamp is stale.
    dashboard_html = (ROOT / "index.html").read_text(encoding="utf-8")
    service_worker = (ROOT / "service-worker.js").read_text(encoding="utf-8")
    require("const SITE_DATA_STALE_MS=5*60*1000" in dashboard_html
            and "SITE_DATA_MONITOR_STARTED_AT=Date.now()" in dashboard_html
            and "function requestSiteRefreshIfStale(activeView)" in dashboard_html
            and "data.json?__pgm_retry=" in dashboard_html
            and "setInterval(checkSiteDataStaleness,15*1000)" in dashboard_html
            and "staleAge=age==null?Date.now()-SITE_DATA_MONITOR_STARTED_AT:age" in dashboard_html
            and "SITE_DATA_FETCH_TIMEOUT_MS=30000" in dashboard_html
            and "5分後に再リクエストします。" in dashboard_html,
            "the open dashboard must keep retrying every five minutes when the published JSON is stale or has no timestamp, with bounded requests")
    require("fetch(request,{cache:'no-store'})" in service_worker
            and "searchParams.delete('__pgm_retry')" in service_worker,
            "the service worker must bypass HTTP cache on refresh while keeping one normalized offline cache key")

    # Primary tabs have a stable priority order and stay pinned to the top on every viewport.
    main_nav_match = re.search(
        r'<nav class="tabs" id="mainTabs"[^>]*>([\s\S]*?)</nav>',
        dashboard_html,
    )
    require(main_nav_match is not None, "the primary navigation must exist")
    main_tab_order = re.findall(r'data-view="([^"]+)"', main_nav_match.group(1))
    expected_main_tab_order = [
        "overview",
        "wide-reserve",
        "solar-sources",
        "imbalance",
        "weather",
        "demand-forecast",
        "area",
        "renewable",
        "alerts",
        "advanced-monitor",
    ]
    require(main_tab_order == expected_main_tab_order,
            "primary tabs must put the six requested destinations first in the requested order")
    require("pgm_tab_order_revision_v1" in dashboard_html
            and "20261229-priority-nav-v1" in dashboard_html
            and "saved=defaultOrder.slice()" in dashboard_html,
            "existing saved tab orders must migrate once to the new priority order")
    require("const MAIN_TAB_DEFAULT_ORDER=['overview','wide-reserve','solar-sources','imbalance','weather','demand-forecast','area','renewable','alerts','advanced-monitor'];" in (ROOT / "advanced-monitor.js").read_text(encoding="utf-8"),
            "the site settings editor must use the same default tab order")
    pinned_navigation_css = (ROOT / "responsive-system.css").read_text(encoding="utf-8")
    require("body[data-pgm-theme] header" in pinned_navigation_css
            and "position:relative!important" in pinned_navigation_css
            and "body[data-pgm-theme] #mainTabs.tabs" in pinned_navigation_css
            and "position:sticky!important;" in pinned_navigation_css
            and "top:0!important;" in pinned_navigation_css,
            "the site header must scroll away while the primary navigation stays pinned to viewport top")

    # The main navigation is placed directly below the site masthead.
    header_end = dashboard_html.index("</header>")
    main_open = dashboard_html.index("<main>", header_end)
    nav_open = dashboard_html.index('<nav class="tabs" id="mainTabs"')
    require(header_end < nav_open < main_open,
            "the primary navigation must sit between the system masthead and main content")
    site_ui_js = (ROOT / "site-ui.js").read_text(encoding="utf-8")
    require("mainTabs.after(bar)" in site_ui_js,
            "the secondary search command bar must follow, not precede, the primary tabs")
    require("background:#213b50!important" in pinned_navigation_css
            and "background:#176e4b!important" in pinned_navigation_css
            and "color:#f0f6fa!important" in pinned_navigation_css,
            "inactive and active main tabs must use a readable high-contrast palette")
    tepcon_js = (ROOT / "tepcon-widget.js").read_text(encoding="utf-8")
    tepcon_css = (ROOT / "tepcon-widget.css").read_text(encoding="utf-8")
    require("activeId==='overview'" in tepcon_js
            and "is-tab-hidden" in tepcon_js
            and "chatPanel.hidden=true" in tepcon_js
            and ".tepcon-card.is-tab-hidden" in tepcon_css
            and "z-index:12000!important" in tepcon_css,
            "TEPCON must float above the dashboard on overview and hide on other tabs")

    # Add contracts for the phone table layout and archived same-hour comparison.
    advanced_js = (ROOT / "advanced-monitor.js").read_text(encoding="utf-8")
    device_css = (ROOT / "responsive-system.css").read_text(encoding="utf-8")
    responsive_sections = (
        "01 / PC BASELINE",
        "02 / RESPONSIVE BREAKPOINTS",
        "03 / MOBILE EXPERIENCE",
        "04 / FINAL DEVICE SAFEGUARDS",
        "05 / CONTROL BARS + AREA TABLES",
        "06 / FINAL GLOBAL POLISH",
    )
    section_positions = [device_css.find(section) for section in responsive_sections]
    require(all(position >= 0 for position in section_positions)
            and section_positions == sorted(section_positions),
            "the unified responsive stylesheet must preserve its ordered cascade")
    retired_layout_files = (
        "desktop-optimization.css",
        "responsive-layout.css",
        "mobile-experience.css",
        "device-finish.css",
        "site-control-bars.css",
        "site-polish.css",
    )
    require(not any((ROOT / name).exists() for name in retired_layout_files),
            "retired responsive stylesheet fragments must not return")
    require("'official_demand_history/hourly/'+ym+'.json.gz'" in advanced_js
            and "DecompressionStream('gzip')" in advanced_js,
            "historical comparisons must load the official hourly gzip archive")
    require("_archiveResolutionMinutes:60" in advanced_js
            and "hourStart" in advanced_js
            and "hourlyAverage" in advanced_js,
            "historical demand comparisons must align to the same hour")
    require("#area #areaUnifiedTable" in device_css
            and "#imbalance .imb-detail-table tbody tr" in device_css
            and "min-width: 0 !important" in device_css,
            "mobile area and imbalance tables must use compact responsive layouts")

    print(f"[OK] workflow contracts: {len(files)} workflows parsed; triggers, jobs, action pins and permissions verified")
    print("[OK] writer isolation: official native/hourly history is written only by the official backfill workflow")
    print("[OK] five-minute updater: JST schedule, no long forecast fit, dedicated archives excluded from staging")
    print("[OK] forecast owner: standalone hourly workflow builds, validates and commits forecast history")
    print("[OK] browser smoke workflow is connected to its test suite")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        raise SystemExit(1)
