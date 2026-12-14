"""Read-only, admin-only usage analytics over existing SQLite metadata."""
from __future__ import annotations

import csv
import hashlib
import io
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

DIMENSIONS = {
    "key": ("key_id",), "route": ("route",), "model": ("requested_model",),
    "provider": ("provider",), "actual_model": ("provider_model",),
    "status": ("outcome",), "detail": ("key_id", "route", "requested_model", "provider", "provider_model"),
}
SORTS = {"requests": "requests", "time": "duration_s", "tokens": "total_tokens",
         "errors": "errors", "latency": "avg_ms"}
FILTERS = {"route": "route", "model": "requested_model", "provider": "provider",
           "actual_model": "provider_model", "status": "outcome"}
TOKENS = ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens", "reasoning_tokens")
TOKEN_SUMS = ", ".join(f"SUM({field}) AS {field}" for field in TOKENS)
REQUEST_METRICS = """
COUNT(*) AS requests,
COALESCE(SUM(outcome='success'),0) AS successful,
COALESCE(SUM(outcome='failed'),0) AS errors,
COALESCE(SUM(outcome IN ('cancelled','interrupted')),0) AS incomplete,
COALESCE(SUM(outcome='unknown'),0) AS unknown,
COUNT(total_ms) AS timed_requests, SUM(total_ms)/1000.0 AS duration_s,
AVG(total_ms) AS avg_ms, MAX(total_ms) AS max_ms,
AVG(first_response_ms) AS avg_ttft_ms, COUNT(first_response_ms) AS ttft_samples,
COALESCE(SUM(attempt_count),0) AS attempts,
COALESCE(SUM(reported_attempts),0) AS reported_attempts,
SUM(attempt_seconds) AS attempt_seconds, """ + TOKEN_SUMS
ATTEMPT_METRICS = """
COUNT(*) AS attempts, SUM(action='preflight_skip') AS preflight_skips,
COUNT(total_tokens) AS reported_attempts, SUM(status_code>=400) AS http_errors,
SUM(action='success') AS successful_attempts,
SUM(CASE WHEN total_ms>=0 THEN total_ms END)/1000.0 AS attempt_seconds, """ + TOKEN_SUMS


def key_identity(key, name):
    return ("key:" if key else "nonkey:") + hashlib.sha256((key or name or "").encode()).hexdigest()[:16]


def parse_time(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
    except (ValueError, OverflowError):
        raise HTTPException(422, "Invalid UTC date/time") from None


def time_range(start, end):
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0) + timedelta(seconds=1)
    finish = parse_time(end) if end else now
    begin = parse_time(start) if start else finish - timedelta(days=7)
    if not timedelta(0) < finish-begin <= timedelta(days=366):
        raise HTTPException(422, "Choose a positive UTC interval of at most 366 days")
    return begin, finish


def read_usage(conn, begin, finish, filters=None, by="key", sort="requests", limit=50, offset=0):
    """Deduplicate completed request IDs; count fallback attempts separately."""
    if by not in DIMENSIONS or sort not in SORTS or not 1 <= limit <= 500 or offset < 0:
        raise ValueError("Invalid analytics grouping or paging")
    filters = filters or {}
    conn.create_function("usage_key_id", 2, key_identity, deterministic=True)
    params = [begin.isoformat(), finish.isoformat()]
    conditions = []
    for field, column in FILTERS.items():
        if filters.get(field):
            conditions.append(f"{column}=?")
            params.append(filters[field])
    if filters.get("key"):
        conditions.append("(key_id=? OR key_name=?)")
        params.extend([filters["key"], filters["key"]])
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    cte = """
    WITH base AS (
        SELECT l.id,l.request_id,l.created_at,
               usage_key_id(l.api_key,l.api_key_name) AS key_id,
               COALESCE(NULLIF(l.api_key_name,''),'Unnamed / internal') AS key_name,
               COALESCE(NULLIF(l.group_name,''),NULLIF(l.requested_model,''),'Unknown') AS route,
               COALESCE(NULLIF(l.requested_model,''),'Unknown') AS requested_model,
               COALESCE(NULLIF(l.provider_name,''),'Unknown') AS provider,
               COALESCE(NULLIF(l.provider_model,''),'Unknown') AS provider_model,
               CASE WHEN l.total_ms>=0 THEN l.total_ms END AS total_ms,
               CASE WHEN l.first_response_ms>=0 THEN l.first_response_ms END AS first_response_ms,
               CASE WHEN l.stream_outcome IN ('cancelled','interrupted') THEN l.stream_outcome
                    WHEN l.status_code BETWEEN 200 AND 299 THEN 'success'
                    WHEN l.status_code IS NOT NULL THEN 'failed' ELSE 'unknown' END AS outcome
        FROM Logs AS l
        WHERE l.created_at>=? AND l.created_at<?
          AND (l.request_id IS NULL OR l.request_id='' OR l.id=(
              SELECT MAX(newer.id) FROM Logs AS newer WHERE newer.request_id=l.request_id))
    ), selected AS (SELECT * FROM base""" + where + """),
    attempts AS (
        SELECT a.request_id,a.provider_name,a.provider_model,a.action,a.status_code,a.total_ms,
               a.input_tokens,a.output_tokens,a.cached_input_tokens,a.total_tokens,a.reasoning_tokens,
               a.requested_reasoning_effort,a.sent_reasoning_effort
        FROM selected AS s JOIN ProviderAttempts AS a ON a.request_id=s.request_id
        WHERE s.request_id IS NOT NULL AND s.request_id!=''
    ), attempt_totals AS (
        SELECT request_id,COUNT(*) AS attempt_count,COUNT(total_tokens) AS reported_attempts,
               SUM(CASE WHEN total_ms>=0 THEN total_ms END)/1000.0 AS attempt_seconds,
               """ + TOKEN_SUMS + """
        FROM attempts GROUP BY request_id
    ), requests AS (
        SELECT s.*,t.attempt_count,t.reported_attempts,t.attempt_seconds,
               t.input_tokens,t.output_tokens,t.cached_input_tokens,t.total_tokens,t.reasoning_tokens
        FROM selected AS s LEFT JOIN attempt_totals AS t ON t.request_id=s.request_id
    )
    """

    def rows(sql, extra=()):
        return [dict(row) for row in conn.execute(cte+sql, [*params,*extra])]

    def breakdown(dimension, count, skip=0):
        group = ", ".join(DIMENSIONS[dimension])
        names = ", MAX(key_name) AS key_name" if "key_id" in DIMENSIONS[dimension] else ""
        return rows(f"SELECT {group}{names}, {REQUEST_METRICS} FROM requests GROUP BY {group} "
                    f"ORDER BY {SORTS[sort]} DESC,{group} LIMIT ? OFFSET ?", (count,skip))

    summary = rows("SELECT "+REQUEST_METRICS+" FROM requests")[0]
    summary.update(rows("""
        SELECT MAX(CASE WHEN n=(cnt+1)/2 THEN total_ms END) AS p50_ms,
               MAX(CASE WHEN n=(95*cnt+99)/100 THEN total_ms END) AS p95_ms
        FROM (SELECT total_ms,ROW_NUMBER() OVER (ORDER BY total_ms) AS n,
              COUNT(*) OVER () AS cnt FROM requests WHERE total_ms IS NOT NULL)
    """)[0])
    grain = "hour" if finish-begin <= timedelta(days=2) else "day"
    prefix = 13 if grain=="hour" else 10
    timeline = rows(f"SELECT substr(created_at,1,{prefix}) AS bucket,{REQUEST_METRICS} "
                    "FROM requests GROUP BY bucket ORDER BY bucket")
    # Keep real gaps on the timeline rather than compressing days without traffic.
    observed = {row["bucket"]:row for row in timeline}
    cursor = begin.replace(minute=0,second=0,microsecond=0)
    if grain=="day":
        cursor=cursor.replace(hour=0)
    timeline=[]
    while cursor<finish:
        bucket=cursor.isoformat()[:prefix]
        timeline.append(observed.get(bucket,{"bucket":bucket,"requests":0,"errors":0,
                                              "duration_s":0,"total_tokens":None}))
        cursor+=timedelta(hours=1) if grain=="hour" else timedelta(days=1)
    table=breakdown(by,limit+1,offset)
    charts={dim:breakdown(dim,8) for dim in DIMENSIONS if dim!="detail"}
    upstream=rows("SELECT COALESCE(NULLIF(provider_name,''),'Unknown') AS provider,"
                  " COALESCE(NULLIF(provider_model,''),'Unknown') AS provider_model,"
                  +ATTEMPT_METRICS+" FROM attempts GROUP BY 1,2 ORDER BY attempts DESC,1,2 LIMIT 100")
    reasoning=rows("SELECT COALESCE(NULLIF(requested_reasoning_effort,''),'Unknown') AS requested,"
                   " COALESCE(NULLIF(sent_reasoning_effort,''),'Unknown') AS sent,"
                   +ATTEMPT_METRICS+" FROM attempts GROUP BY 1,2 ORDER BY attempts DESC,1,2 LIMIT 100")
    return {"start":begin.isoformat(),"end":finish.isoformat(),"timezone":"UTC","grain":grain,
            "summary":summary,"timeline":timeline,"breakdowns":charts,"by":by,"sort":sort,
            "limit":limit,"offset":offset,"has_more":len(table)>limit,"columns":list(DIMENSIONS[by]),
            "table":table[:limit],"provider_attempts":upstream,"reasoning":reasoning,"filters":filters}


def options(
    start: str = Query("",max_length=40), end: str = Query("",max_length=40),
    key: str = Query("",max_length=200), route: str = Query("",max_length=200),
    model: str = Query("",max_length=200), provider: str = Query("",max_length=200),
    actual_model: str = Query("",max_length=200), status: str = Query("",max_length=20),
    by: Literal["key","route","model","provider","actual_model","status","detail"]="key",
    sort: Literal["requests","time","tokens","errors","latency"]="requests",
    limit: int = Query(50,ge=1,le=500), offset: int = Query(0,ge=0,le=1000000),
):
    begin,finish=time_range(start,end)
    return (begin,finish,{"key":key,"route":route,"model":model,"provider":provider,
                          "actual_model":actual_model,"status":status},by,sort,limit,offset)


def csv_cell(value):
    if isinstance(value,str) and value.lstrip().startswith(("=","+","-","@")):
        return "'"+value
    return value


def install(core):
    def get_report(opts):
        with closing(core.get_db_connection()) as conn:
            conn.execute("BEGIN")
            return read_usage(conn,*opts)

    @core.app.get("/admin/usage",response_class=HTMLResponse,dependencies=[Depends(core.verify_admin)])
    def usage_page(request:Request, opts=Depends(options)):
        data=get_report(opts)
        params=dict(data["filters"],start=data["start"],end=data["end"],by=data["by"],
                    sort=data["sort"],limit=data["limit"])
        def url(path,**extra):
            return path+"?"+urlencode(dict(params,**extra))
        response=core.templates.TemplateResponse(request=request,name="usage.html",context={
            "usage":data,"dimensions":DIMENSIONS,"sorts":SORTS,"url":url})
        response.headers["Cache-Control"]="no-store"
        return response

    @core.app.get("/admin/usage/data",dependencies=[Depends(core.verify_admin)])
    def usage_data(opts=Depends(options)):
        return JSONResponse(get_report(opts),headers={"Cache-Control":"no-store"})

    @core.app.get("/admin/usage/export.csv",dependencies=[Depends(core.verify_admin)])
    def usage_export(opts=Depends(options)):
        data=get_report(opts)
        out=io.StringIO(newline="")
        fields=list(data["table"][0]) if data["table"] else data["columns"]+["requests"]
        writer=csv.writer(out)
        writer.writerow(fields)
        for row in data["table"]:
            writer.writerow([csv_cell(row.get(field)) for field in fields])
        return Response(out.getvalue(),media_type="text/csv",headers={
            "Content-Disposition":'attachment; filename="usage-page.csv"',"Cache-Control":"no-store"})
