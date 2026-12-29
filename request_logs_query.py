"""Authenticated admin request-log search; SQL values are always bound."""
from datetime import date, datetime, timedelta
import math

import main_impl as core

TYPE = """CASE WHEN request_type IN ('chat','tts','stt') THEN request_type
 WHEN request_type IS NOT NULL THEN 'unknown'
 WHEN prompt='[speech synthesis]' THEN 'tts'
 WHEN substr(prompt,1,22)='[audio transcription] ' THEN 'stt'
 WHEN group_name='admin-playground' THEN 'chat'
 WHEN json_valid(prompt) THEN CASE WHEN json_type(prompt)='array'
 AND json_extract(prompt,'$[0].role') IN ('system','user','assistant','developer','tool') THEN 'chat' ELSE 'unknown' END
 ELSE 'unknown' END"""
STATE = """CASE WHEN stream_outcome IN ('cancelled','interrupted') THEN stream_outcome
 WHEN status_code BETWEEN 200 AND 299 THEN 'completed'
 WHEN status_code IS NOT NULL THEN 'error' ELSE 'unknown' END"""
TEXT = ("api_key_name", "requested_model", "provider_name", "provider_model")
NUM = ("total_ms", "first_response_ms", "input_tokens", "output_tokens", "total_tokens")
SORT = {"time": "created_at", "duration": "total_ms", "ttft": "first_response_ms",
        "input_tokens": "input_tokens", "output_tokens": "output_tokens", "total_tokens": "total_tokens"}
ENUM = {"type": {"chat","tts","stt","unknown"}, "state": {"running","completed","error","cancelled","interrupted","unknown"},
        "stream": {"yes","no","unknown"}, "errors": {"yes","no"}}
MISSING = "Unnamed / internal"


def parse(params):
    q = {}
    for key in TEXT:
        val = params.get(key, "").strip()
        if len(val)>256: raise ValueError(f"{key} is too long")
        if val: q[key] = val
    for key, allowed in ENUM.items():
        val = params.get(key, "")
        if val and val not in allowed: raise ValueError(f"Invalid {key}")
        if val: q[key] = val
    for key in ("date_from","date_to"):
        val=params.get(key,"")
        if val:
            d=date.fromisoformat(val)
            q[key]=(d+timedelta(days=(key=="date_to"))).isoformat()
    if q.get("date_from","") >= q.get("date_to","9999"): raise ValueError("Invalid date range")
    for field in NUM:
        for edge in ("min","max"):
            key=f"{field}_{edge}"; value=params.get(key,"")
            if value:
                n=float(value)
                if not math.isfinite(n) or not 0<=n<=1e12 or ("tokens" in field and not n.is_integer()):
                    raise ValueError(f"Invalid {key}")
                q[key]=n
        if q.get(field+"_min",0)>q.get(field+"_max",1e12): raise ValueError(f"Invalid {field} range")
    q["sort"]=params.get("sort","time")
    q["dir"]=params.get("dir","desc")
    if q["sort"] not in SORT or q["dir"] not in ("asc","desc"): raise ValueError("Invalid sort")
    for key, default, low, high in (("page",1,1,10000000),("page_size",50,1,100),("anchor_id",0,0,2**63-1)):
        q[key]=int(params.get(key,default))
        if not low<=q[key]<=high: raise ValueError(f"Invalid {key}")
    return q


def conditions(q):
    clauses=[]; args=[]
    def add(expr,val): clauses.append(expr);args.append(val)
    for field in TEXT:
        if field in q: add(f"COALESCE(NULLIF({field},''),'"+MISSING+"')=?" if field=="api_key_name" else f"{field}=?",q[field])
    if "type" in q: add("("+TYPE+")=?",q["type"])
    if "state" in q: add("("+STATE+")=?",q["state"])
    if "stream" in q:
        add("CASE WHEN stream_outcome IN ('completed','cancelled','interrupted') THEN 'yes' WHEN stream_outcome='not_streamed' THEN 'no' ELSE 'unknown' END=?",q["stream"])
    if "errors" in q: add("CASE WHEN COALESCE(error,'')='' THEN 'no' ELSE 'yes' END=?",q["errors"])
    for key,op in (("date_from",">="),("date_to","<")):
        if key in q: add("created_at "+op+" ?",q[key])
    for field in NUM:
        if "tokens" in field: continue
        for edge,op in (("min",">="),("max","<=")):
            if field+"_"+edge in q: add(field+op+"?",q[field+"_"+edge])
    return clauses,args


def token_ctes(conn, base):
    # Provider usage is authoritative where available. Local-worker phase
    # counters are a fallback, not an additional billable usage count.
    cte=f"""ids AS (SELECT DISTINCT request_id FROM {base} WHERE request_id IS NOT NULL),
      p AS (SELECT a.request_id,
        SUM(CASE WHEN a.input_tokens>=0 THEN a.input_tokens END) pi,
        SUM(CASE WHEN a.output_tokens>=0 THEN a.output_tokens END) po,
        SUM(CASE WHEN a.total_tokens>=0 THEN a.total_tokens END) pt
        FROM ids JOIN ProviderAttempts a USING(request_id) GROUP BY a.request_id)"""
    cols={row[1] for row in conn.execute("PRAGMA table_info(ComputeInferenceAttempts)")}
    if "phases_json" in cols:
        cte+=""", cp AS (SELECT a.request_id,
          CASE WHEN json_valid(phases_json) THEN json_extract(phases_json,'$.prompt_tokens') END ci,
          CASE WHEN json_valid(phases_json) THEN json_extract(phases_json,'$.completion_tokens') END co
          FROM ids JOIN ComputeInferenceAttempts a USING(request_id)),
          c AS (SELECT request_id, SUM(CASE WHEN typeof(ci)='integer' AND ci>=0 THEN ci END) ci,
          SUM(CASE WHEN typeof(co)='integer' AND co>=0 THEN co END) co,
          SUM(CASE WHEN typeof(ci)='integer' AND typeof(co)='integer' AND ci>=0 AND co>=0 THEN ci+co END) ct
          FROM cp GROUP BY request_id)"""
    else: cte+=", c AS (SELECT request_id,NULL ci,NULL co,NULL ct FROM ids WHERE 0)"
    cte+=f""", enriched AS (SELECT b.*, COALESCE(pi,ci) input_tokens, COALESCE(po,co) output_tokens,
      COALESCE(pt,ct) total_tokens,
      CASE WHEN (pi IS NOT NULL OR po IS NOT NULL OR pt IS NOT NULL) AND
      ((pi IS NULL AND ci IS NOT NULL) OR (po IS NULL AND co IS NOT NULL) OR (pt IS NULL AND ct IS NOT NULL))
      THEN 'mixed' WHEN pi IS NOT NULL OR po IS NOT NULL OR pt IS NOT NULL THEN 'provider'
      WHEN ci IS NOT NULL OR co IS NOT NULL OR ct IS NOT NULL THEN 'compute' ELSE 'unknown' END token_source
      FROM {base} b LEFT JOIN p USING(request_id) LEFT JOIN c USING(request_id))"""
    return cte


def serialize(rows):
    for row in rows:
        explicit=row.get("request_type")
        row["request_type"]=row.pop("resolved_type", explicit or "unknown")
        row["type_source"]="explicit" if explicit else ("legacy inferred" if row["request_type"]!="unknown" else "unknown")
    return core.format_log_rows(rows)


def query(q, preview_id=None, choices=False):
    with core.get_db_connection() as conn:
        maximum=conn.execute("SELECT COALESCE(MAX(id),0) FROM Logs").fetchone()[0]
        anchor=min(q["anchor_id"] or maximum, maximum)
        clauses,args=conditions(q)
        clauses.append("id<=?"); args.append(anchor)
        base="base AS (SELECT *, ("+TYPE+") resolved_type FROM Logs WHERE "+" AND ".join(clauses)+")"
        col=SORT[q["sort"]]; direction=q["dir"].upper()
        order=f"ORDER BY {col} {direction}, id {direction}" if col=="created_at" else f"ORDER BY ({col} IS NULL), {col} {direction}, id {direction}"
        tokens=col.endswith("_tokens") or any(k.startswith(("input_tokens_","output_tokens_","total_tokens_")) for k in q)
        # Token filters are applied to the full matching set, never just one page.
        tclauses=[
            f"{field}{op}?" for field in NUM[2:] for edge,op in (("min",">="),("max","<=")) if field+"_"+edge in q]
        targs=[q[field+"_"+edge] for field in NUM[2:] for edge in ("min","max") if field+"_"+edge in q]
        where=(" WHERE "+" AND ".join(tclauses)) if tclauses else ""
        if tokens:
            prefix="WITH "+base+", "+token_ctes(conn,"base")
            total=conn.execute(prefix+" SELECT COUNT(*) FROM enriched"+where,args+targs).fetchone()[0]
        else:
            total=conn.execute("WITH "+base+" SELECT COUNT(*) FROM base",args).fetchone()[0]
        page=min(q["page"],max(1,(total+q["page_size"]-1)//q["page_size"]))
        paging=[q["page_size"],(page-1)*q["page_size"]]
        if tokens:
            rows=conn.execute(prefix+" SELECT * FROM enriched"+where+" "+order+" LIMIT ? OFFSET ?",args+targs+paging)
        else:
            prefix="WITH "+base+", page_base AS (SELECT * FROM base "+order+" LIMIT ? OFFSET ?), "+token_ctes(conn,"page_base")
            rows=conn.execute(prefix+" SELECT * FROM enriched "+order,args+paging)
        logs=serialize([dict(row) for row in rows])
        selected=None
        if preview_id:
            row=conn.execute("WITH base AS (SELECT *, ("+TYPE+") resolved_type FROM Logs WHERE request_id=? ORDER BY id DESC LIMIT 1), "+token_ctes(conn,"base")+" SELECT * FROM enriched",(preview_id,)).fetchone()
            if row: selected=serialize([dict(row)])[0]
        options={}
        if choices:
            for field in TEXT:
                expr="COALESCE(NULLIF(api_key_name,''),'Unnamed / internal')" if field=="api_key_name" else field
                options[field]=[r[0] for r in conn.execute(
                    f"SELECT DISTINCT {expr} FROM Logs WHERE {field} IS NOT NULL ORDER BY {expr} COLLATE NOCASE LIMIT 200"
                ) if r[0]]
    return {"logs":logs,"total":total,"page":page,"page_size":q["page_size"],"anchor_id":anchor,"preview_terminal":selected,"options":options}


def matches_tracked(row,q):
    row["request_type"]="chat"; row["type"]="Chat"; row["type_source"]="tracked"
    row["modal_payload"].update(request_type="chat",type="Chat",type_source="tracked")
    for field in TEXT:
        if field in q and q[field]!=(row.get(field) or (MISSING if field=="api_key_name" else "")): return False
    if q.get("type","chat")!="chat": return False
    state="running" if row.get("running") else "interrupted"
    if q.get("state",state)!=state: return False
    stream={1:"yes",0:"no"}.get(row.get("stream_requested"),"unknown")
    if q.get("stream",stream)!=stream: return False
    errors="yes" if row.get("error") else "no"
    if q.get("errors",errors)!=errors: return False
    created=row.get("created_at") or ""
    if created<q.get("date_from","") or created>=q.get("date_to","9999"): return False
    for field in NUM:
        value=row.get(field)
        if field=="total_ms" and row.get("running"):
            try: value=max(0,(datetime.utcnow()-datetime.fromisoformat(row["started_at"])).total_seconds()*1000)
            except ValueError: pass
        for edge in ("min","max"):
            if field+"_"+edge in q and (value is None or (value<q[field+"_"+edge] if edge=="min" else value>q[field+"_"+edge])): return False
    return True
