from datetime import datetime
import sqlite3

import pytest

from usage_analytics import read_usage, key_identity, time_range, csv_cell
from quota_manager import usage_of


@pytest.fixture
def database():
    conn=sqlite3.connect(":memory:")
    conn.row_factory=sqlite3.Row
    conn.executescript("""
      CREATE TABLE Logs (id INTEGER PRIMARY KEY,request_id TEXT,created_at TEXT,
        api_key TEXT,api_key_name TEXT,group_name TEXT,requested_model TEXT,
        provider_name TEXT,provider_model TEXT,total_ms REAL,first_response_ms REAL,
        stream_outcome TEXT,status_code INTEGER);
      CREATE TABLE ProviderAttempts (request_id TEXT,provider_name TEXT,provider_model TEXT,
        action TEXT,status_code INTEGER,total_ms REAL,input_tokens INTEGER,
        output_tokens INTEGER,cached_input_tokens INTEGER,total_tokens INTEGER,
        reasoning_tokens INTEGER,requested_reasoning_effort TEXT,sent_reasoning_effort TEXT);
      INSERT INTO Logs VALUES
        (1,'r1','2026-12-14T10:00:00','secret-a','Same name','group-a','group-a','p2','m2',2000,500,'completed',200),
        (2,'r2','2026-12-14T11:00:00','secret-b','Same name','group-b','group-b','p1','m1',3000,1000,'not_streamed',500),
        (3,'r3','2026-12-14T12:00:00','secret-a','Same name','group-a','group-a','p2','m2',4000,NULL,'cancelled',200),
        (4,'old','2026-12-13T23:59:59','secret-a','Same name','group-a','group-a','p2','m2',9000,NULL,'completed',200),
        (5,'r1','2026-12-14T10:00:00','secret-a','Same name','group-a','group-a','p2','m2',2000,500,'completed',200);
      INSERT INTO ProviderAttempts VALUES
        ('r1','p1','m1','retry',429,500,10,5,3,15,2,'high','high'),
        ('r1','p2','m2','success',200,1000,20,10,4,30,3,'high','high'),
        ('r2','p1','m1','returned_error',500,2000,NULL,NULL,NULL,NULL,NULL,NULL,NULL),
        ('orphan','p9','m9','success',200,1000,100,100,0,200,0,NULL,NULL);
    """)
    yield conn
    conn.close()


def report(conn,**kwargs):
    return read_usage(conn,datetime(2026,12,14),datetime(2026,12,15),**kwargs)


def test_totals_do_not_double_count_fallbacks_or_duplicate_logs(database):
    data=report(database)
    s=data["summary"]
    assert s["requests"]==3
    assert s["successful"]==s["errors"]==s["incomplete"]==1
    assert s["duration_s"]==9
    assert s["avg_ttft_ms"]==750
    assert s["p95_ms"]==4000
    assert s["attempts"]==3
    assert s["reported_attempts"]==2
    assert s["total_tokens"]==45
    assert s["cached_input_tokens"]==7
    assert s["reasoning_tokens"]==5
    assert len(data["table"])==2
    assert "secret-a" not in repr(data) and "secret-b" not in repr(data)
    assert len(data["timeline"])==24
    p1=next(x for x in data["provider_attempts"] if x["provider"]=="p1")
    assert p1["attempts"]==2 and p1["total_tokens"]==15


def test_key_filter_paging_and_missing_data(database):
    data=report(database,filters={"key":key_identity("secret-b","Same name")})
    assert data["summary"]["requests"]==1 and data["summary"]["total_tokens"] is None
    assert data["summary"]["reported_attempts"]==0
    first=report(database,by="detail",limit=1)
    second=report(database,by="detail",limit=1,offset=1)
    assert first["has_more"] and first["table"]!=second["table"]
    empty=report(database,filters={"route":"does-not-exist"})
    assert empty["summary"]["requests"]==0
    assert empty["summary"]["duration_s"] is None and empty["summary"]["total_tokens"] is None


def test_filters_csv_and_cache(database):
    assert report(database,filters={"route":"group-a","provider":"p2"})["summary"]["requests"]==2
    assert report(database,filters={"route":"' OR 1=1 --"})["summary"]["requests"]==0
    assert csv_cell("=HYPERLINK(1)")=="'=HYPERLINK(1)"
    assert usage_of({"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,
                              "prompt_tokens_details":{"cached_tokens":3}}})["cached_input_tokens"]==3
    assert "cached_input_tokens" not in usage_of({"usage":{"input_tokens":10,"output_tokens":5,"total_tokens":15,
                              "input_tokens_details":{"cached_tokens":11}}})


def test_utc_range_and_template(database):
    from pathlib import Path
    from types import SimpleNamespace
    from jinja2 import Environment,FileSystemLoader,select_autoescape
    from usage_analytics import DIMENSIONS,SORTS
    from urllib.parse import urlencode
    a,b=time_range("2026-12-14T10:00:00+01:00","2026-12-14T12:00:00+01:00")
    assert a.hour==9 and b.hour==11
    env=Environment(loader=FileSystemLoader(Path(__file__).resolve().parents[1]/"templates"),
                    autoescape=select_autoescape())
    result=env.get_template("usage.html").render(usage=report(database),dimensions=DIMENSIONS,sorts=SORTS,
        request=SimpleNamespace(url=SimpleNamespace(path="/admin/usage")),
        url=lambda path,**params:path+"?"+urlencode(params))
    assert "Usage Analytics" in result and "secret-a" not in result and "aria-current" in result
