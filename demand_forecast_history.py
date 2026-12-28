#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Persist issued demand forecast vintages and compare them with observed demand."""
from __future__ import annotations
import gzip, json, math, tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

JST = timezone(timedelta(hours=9))
AREAS = ("北海道","東北","東京","中部","北陸","関西","中国","四国","九州")
LEAD_TARGETS = {"1-24h":24.0,"25-48h":48.0,"49-72h":72.0}
LEAD_TOLERANCE_HOURS = 2.25
VINTAGE_RETENTION_DAYS = 180
COMPARISON_RETENTION_DAYS = 30

def _dt(value: Any) -> datetime | None:
    if not isinstance(value,str) or not value.strip(): return None
    try: stamp = datetime.fromisoformat(value.strip().replace("Z","+00:00"))
    except ValueError: return None
    return stamp.astimezone(JST).replace(tzinfo=None) if stamp.tzinfo else stamp

def _num(value: Any) -> float | None:
    if isinstance(value,bool) or value is None: return None
    try: number=float(value)
    except (TypeError,ValueError): return None
    return number if math.isfinite(number) else None

def _read_gzip(path: Path) -> dict:
    try:
        with gzip.open(path,"rt",encoding="utf-8") as handle: data=json.load(handle)
        return data if isinstance(data,dict) else {}
    except (OSError,EOFError,ValueError): return {}

def _write_gzip(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True,exist_ok=True)
    raw=(json.dumps(data,ensure_ascii=False,separators=(",",":"),allow_nan=False)+"\n").encode()
    with tempfile.NamedTemporaryFile("wb",dir=path.parent,delete=False) as handle:
        temp=handle.name
        with gzip.GzipFile(filename="",mode="wb",fileobj=handle,mtime=0,compresslevel=7) as zipped: zipped.write(raw)
    Path(temp).replace(path)

def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile("w",encoding="utf-8",dir=path.parent,delete=False) as handle:
        json.dump(data,handle,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        handle.write("\n"); temp=handle.name
    Path(temp).replace(path)

def archive_forecast_vintage(forecast: dict, now: datetime, root: Path) -> int:
    """Keep one immutable issued forecast snapshot per issue-hour."""
    issued=_dt(forecast.get("generatedAt")) if isinstance(forecast,dict) else None
    areas=forecast.get("areas",[]) if isinstance(forecast,dict) else []
    if issued is None or not isinstance(areas,list): return 0
    issue_key=issued.strftime("%Y-%m-%dT%H")
    directory=root/"demand_forecast_history"
    path=directory/f"{issued:%Y%m%d}.json.gz"
    payload=_read_gzip(path) if path.exists() else {"schemaVersion":1,"date":issued.date().isoformat(),"snapshots":[]}
    snapshots=payload.get("snapshots",[])
    if not isinstance(snapshots,list): snapshots=[]
    if any(isinstance(s,dict) and s.get("issueHour")==issue_key for s in snapshots): return 0
    archived=[]
    for area in areas:
        if not isinstance(area,dict) or area.get("area") not in AREAS: continue
        forecasts=[]
        for row in area.get("forecasts",[]) if isinstance(area.get("forecasts"),list) else []:
            if not isinstance(row,dict): continue
            target,predicted=_dt(row.get("time")),_num(row.get("predictedDemand"))
            if target is None or predicted is None or target<=issued: continue
            item={"time":target.strftime("%Y-%m-%dT%H:%M"),"predictedDemand":round(predicted,3)}
            for key in ("lowerBound","upperBound"):
                value=_num(row.get(key))
                if value is not None: item[key]=round(value,3)
            forecasts.append(item)
        if forecasts:
            forecasts.sort(key=lambda x:x["time"])
            archived.append({"area":area["area"],"forecasts":forecasts[:72]})
    if not archived: return 0
    snapshots.append({"generatedAt":issued.strftime("%Y-%m-%dT%H:%M:%S"),"issueHour":issue_key,"areas":archived})
    snapshots.sort(key=lambda x:str(x.get("generatedAt","")))
    payload.update({"schemaVersion":1,"date":issued.date().isoformat(),"snapshots":snapshots})
    _write_gzip(path,payload)
    today=now.astimezone(JST).date() if now.tzinfo else now.date()
    cutoff=today-timedelta(days=VINTAGE_RETENTION_DAYS)
    for old in directory.glob("????????.json.gz"):
        try: old_date=datetime.strptime(old.stem,"%Y%m%d").date()
        except ValueError: continue
        if old_date<cutoff: old.unlink(missing_ok=True)
    return len(archived)

def _metrics(actuals: list[float], forecasts: list[float]) -> dict:
    count=len(actuals)
    if not count:
        return {"samples":0,"mae":None,"rmse":None,"mape":None,"wape":None,"bias":None,
                "actualTotal":0.0,"forecastTotal":0.0,"overForecast":0,"underForecast":0}
    errors=[p-a for a,p in zip(actuals,forecasts)]
    absolute=[abs(e) for e in errors]
    total=sum(actuals)
    valid=[(e,a) for e,a in zip(absolute,actuals) if a>0]
    return {
        "samples":count,"mae":round(sum(absolute)/count,3),
        "rmse":round(math.sqrt(sum(e*e for e in errors)/count),3),
        "mape":round(sum(e/a*100 for e,a in valid)/len(valid),3) if valid else None,
        "wape":round(sum(absolute)/total*100,3) if total>0 else None,
        "bias":round(sum(errors)/count,3),"actualTotal":round(total,3),
        "forecastTotal":round(sum(forecasts),3),
        "overForecast":sum(e>0 for e in errors),"underForecast":sum(e<0 for e in errors),
    }

def build_daily_comparison(demand_series: dict[str,list[dict]], target_date: date,
                           now: datetime, root: Path) -> dict | None:
    """Join actual hours with the closest archived 24/48/72-hour-ahead forecasts."""
    day=target_date.isoformat()
    best: dict[tuple[str,str],dict[str,tuple[tuple[float,float],dict]]]={}
    directory=root/"demand_forecast_history"
    for offset in range(5):
        path=directory/f"{target_date-timedelta(days=4-offset):%Y%m%d}.json.gz"
        if not path.exists(): continue
        archive=_read_gzip(path)
        for snapshot in archive.get("snapshots",[]) if isinstance(archive.get("snapshots"),list) else []:
            if not isinstance(snapshot,dict): continue
            issued=_dt(snapshot.get("generatedAt"))
            if issued is None: continue
            for area_row in snapshot.get("areas",[]):
                if not isinstance(area_row,dict) or area_row.get("area") not in AREAS: continue
                area=area_row["area"]
                for forecast in area_row.get("forecasts",[]):
                    if not isinstance(forecast,dict): continue
                    target,predicted=_dt(forecast.get("time")),_num(forecast.get("predictedDemand"))
                    if target is None or target.date().isoformat()!=day or predicted is None: continue
                    lead=(target-issued).total_seconds()/3600
                    if lead<=0 or lead>73: continue
                    key=(area,target.strftime("%Y-%m-%dT%H:%M"))
                    choices=best.setdefault(key,{})
                    for label,wanted in LEAD_TARGETS.items():
                        distance=abs(lead-wanted)
                        if distance>LEAD_TOLERANCE_HOURS: continue
                        rank=(distance,-issued.timestamp())
                        if label not in choices or rank<choices[label][0]:
                            choices[label]=(rank,{"predictedDemand":round(predicted,3),
                                "forecastIssuedAt":issued.strftime("%Y-%m-%dT%H:%M"),"leadHours":round(lead,2)})
    areas_out=[]
    all_values={key:{"actuals":[],"forecasts":[]} for key in LEAD_TARGETS}
    for area in AREAS:
        rows=[]
        for actual_row in demand_series.get(area,[]):
            if not isinstance(actual_row,dict): continue
            stamp,actual=_dt(actual_row.get("time")),_num(actual_row.get("demand"))
            if stamp is None or stamp.date().isoformat()!=day or actual is None or actual<=0: continue
            time_key=stamp.strftime("%Y-%m-%dT%H:%M")
            row={"time":time_key,"actualDemand":round(actual,3)}
            if isinstance(actual_row.get("source"),str): row["actualSource"]=actual_row["source"]
            for label in LEAD_TARGETS:
                selected=best.get((area,time_key),{}).get(label)
                if selected is None: continue
                comparison=dict(selected[1])
                difference=comparison["predictedDemand"]-actual
                comparison["difference"]=round(difference,3)
                comparison["percentageError"]=round(difference/actual*100,3)
                row[label]=comparison
                all_values[label]["actuals"].append(actual)
                all_values[label]["forecasts"].append(comparison["predictedDemand"])
            rows.append(row)
        rows.sort(key=lambda x:x["time"])
        area_metrics={}
        for label in LEAD_TARGETS:
            pairs=[(r["actualDemand"],r[label]["predictedDemand"]) for r in rows if isinstance(r.get(label),dict)]
            area_metrics[label]=_metrics([p[0] for p in pairs],[p[1] for p in pairs])
        areas_out.append({"area":area,"rows":rows,"metrics":area_metrics})
    summary={label:_metrics(v["actuals"],v["forecasts"]) for label,v in all_values.items()}
    samples=sum(v["samples"] for v in summary.values())
    if samples==0: return None
    return {"schemaVersion":1,"date":day,
        "generatedAt":(now.astimezone(JST) if now.tzinfo else now.replace(tzinfo=JST)).isoformat(timespec="seconds"),
        "unit":"万kW","leadOptions":[{"value":k,"targetHours":v} for k,v in LEAD_TARGETS.items()],
        "areas":areas_out,"summary":summary,"summarySamples":samples,
        "selectionRule":"対象時刻の約24/48/72時間前に最も近い保存済み予測を選択。許容差±2.25時間。"}

def update_forecast_comparisons(demand_series: dict[str,list[dict]], now: datetime, root: Path) -> dict:
    """Refresh recent comparisons and retain a rolling 30-day index."""
    today=now.astimezone(JST).date() if now.tzinfo else now.date()
    directory=root/"demand_forecast_comparison"
    directory.mkdir(parents=True,exist_ok=True)
    updated=samples=0
    for offset in range(3,-1,-1):
        target=today-timedelta(days=offset)
        payload=build_daily_comparison(demand_series,target,now,root)
        if payload:
            _write_json(directory/f"{target:%Y%m%d}.json",payload)
            updated+=1
            samples+=int(payload.get("summarySamples",0))
    cutoff=today-timedelta(days=COMPARISON_RETENTION_DAYS-1)
    for path in directory.glob("????????.json"):
        try: day=datetime.strptime(path.stem,"%Y%m%d").date()
        except ValueError: continue
        if day<cutoff: path.unlink(missing_ok=True)
    dates=[]
    for path in directory.glob("????????.json"):
        try: day=datetime.strptime(path.stem,"%Y%m%d").date()
        except ValueError: continue
        if cutoff<=day<=today: dates.append(day.isoformat())
    dates.sort(reverse=True)
    index={"schemaVersion":1,
        "updatedAt":(now.astimezone(JST) if now.tzinfo else now.replace(tzinfo=JST)).isoformat(timespec="seconds"),
        "retentionDays":COMPARISON_RETENTION_DAYS,"dates":dates,
        "leadOptions":[{"value":k,"targetHours":v} for k,v in LEAD_TARGETS.items()],
        "areas":list(AREAS)}
    _write_json(directory/"index.json",index)
    return {"updatedFiles":updated,"availableDays":len(dates),"dates":dates,"samplesWritten":samples}

def self_test_forecast_history() -> None:
    import tempfile
    issue=datetime(2026,12,1,0,5,tzinfo=JST)
    examples=[("2026-12-02T00:00",110.0,100.0,"1-24h"),
              ("2026-12-03T00:00",180.0,200.0,"25-48h"),
              ("2026-12-04T00:00",320.0,300.0,"49-72h")]
    forecast={"generatedAt":issue.isoformat(),"areas":[{"area":"北海道","forecasts":[
        {"time":t,"predictedDemand":p,"lowerBound":p-10,"upperBound":p+10} for t,p,_a,_l in examples]}]}
    actuals={"北海道":[{"time":t,"demand":a,"source":"self-test"} for t,_p,a,_l in examples]}
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)
        assert archive_forecast_vintage(forecast,issue,root)==1
        assert archive_forecast_vintage(forecast,issue,root)==0
        now=datetime(2026,12,5,12,tzinfo=JST)
        for stamp,predicted,actual,lead in examples:
            daily=build_daily_comparison(actuals,date.fromisoformat(stamp[:10]),now,root)
            assert daily is not None
            area=next(x for x in daily["areas"] if x["area"]=="北海道")
            row=next(x for x in area["rows"] if x["time"]==stamp)
            assert row[lead]["predictedDemand"]==predicted
            assert row[lead]["difference"]==predicted-actual
            assert area["metrics"][lead]["samples"]==1
        result=update_forecast_comparisons(actuals,now,root)
        index=json.loads((root/"demand_forecast_comparison"/"index.json").read_text(encoding="utf-8"))
        assert result["availableDays"]==3
        assert index["dates"]==["2026-12-04","2026-12-03","2026-12-02"]
    print("[OK] forecast vintage archive and actual comparison self-test")
