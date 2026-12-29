import os
import subprocess
import sys
from pathlib import Path

def test_full_history_filters(tmp_path):
    env=os.environ.copy()
    env["PYTHONPATH"]=str(Path(__file__).resolve().parents[1])
    script=r'''
import main_impl as core
from pathlib import Path
import request_logs_query as search
core.DB_PATH=Path("isolated.db")
core.init_database()
for index in range(225):
    stamp=f"2026-12-{1+index%28:02d}T12:00:00"
    kind=["chat","tts","stt"][index%3]
    core.insert_log("synthetic-secret-never-return", "Key A" if index%2 else "Key B", "requested","group","provider","actual",
        200 if index%3 else 500, stamp, stamp,stamp,10,index,"hello","answer",None,request_id=str(index),request_type=kind)
with core.get_db_connection() as conn:
    conn.execute("UPDATE Logs SET created_at=started_at")
    conn.execute("INSERT INTO ProviderAttempts(request_id,attempt_no,provider_name,provider_model,status_code,action,created_at,started_at,ended_at,input_tokens,output_tokens,total_tokens) VALUES ('7',1,'provider','actual',200,'success','2026-12-01','2026-12-01','2026-12-01',5,9,14)")
    conn.commit()
def q(**params): return search.query(search.parse({k:str(v) for k,v in params.items()}))
res=q(type="tts",api_key_name="Key A",sort="duration",dir="asc",page_size=10)
assert res["total"]>10
assert all(r["request_type"]=="tts" and r["api_key_name"]=="Key A" for r in res["logs"])
assert "synthetic-secret-never-return" not in repr(res)
assert [r["total_ms"] for r in res["logs"]] == sorted(r["total_ms"] for r in res["logs"])
second=q(type="tts",api_key_name="Key A",sort="duration",dir="asc",page=2,page_size=10,anchor_id=res["anchor_id"])
assert not {r["id"] for r in res["logs"]}&{r["id"] for r in second["logs"]}
assert q(total_tokens_min=14,total_tokens_max=14)["total"]==1
assert q(sort="total_tokens",dir="asc")["logs"][0]["total_tokens"]==14
assert q(api_key_name="x' OR 1=1 --")["total"]==0
assert q(state="error",type="chat")["total"]==75
assert q(date_from="2026-12-01",date_to="2026-12-01")["total"]>0
with core.get_db_connection() as conn:
    conn.execute("UPDATE Logs SET request_type=NULL,prompt='[speech synthesis]' WHERE request_id='15'")
    conn.execute("UPDATE Logs SET request_type=NULL,prompt='[audio transcription] filename' WHERE request_id='16'")
    conn.execute("UPDATE Logs SET request_type=NULL,prompt='historic unknown' WHERE request_id='17'")
    conn.execute("CREATE TABLE ComputeInferenceAttempts(request_id TEXT,phases_json TEXT)")
    conn.execute("INSERT INTO ComputeInferenceAttempts VALUES (?,?)",("17",'{"prompt_tokens": 2, "completion_tokens": 3}'))
    conn.execute("INSERT INTO ComputeInferenceAttempts VALUES (?,?)",("7",'{"prompt_tokens": 99, "completion_tokens": 99}'))
    conn.commit()
assert q(type="unknown")["total"]==1
assert q(type="unknown")["logs"][0]["total_tokens"]==5
assert q(type="unknown")["logs"][0]["token_source"]=="compute"
assert q(total_tokens_min=14,total_tokens_max=14)["total"]==1
assert q(total_tokens_min=14,total_tokens_max=14)["logs"][0]["token_source"]=="provider"
assert q(type="tts",state="error")["total"]==1
assert q(type="tts",state="error")["logs"][0]["type_source"]=="legacy inferred"
for params in ({"sort":"SQL"}, {"type":"made-up"},{"total_ms_min":"nan"}, {"date_from":"2026-13-01"}):
    try: search.parse(params)
    except ValueError: pass
    else: raise AssertionError(params)
'''
    r=subprocess.run([sys.executable,"-c",script],cwd=tmp_path,env=env,capture_output=True,text=True)
    assert r.returncode==0,r.stdout+r.stderr
