"""Pure failure-policy tests: no network or production data."""
import json
import unittest
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import patch

import httpx
import error_policy as ep
import routing_preferences as rp


class ErrorPolicyTests(unittest.TestCase):
    def test_transport(self):
        for kind in (httpx.ConnectError,httpx.ConnectTimeout,httpx.PoolTimeout,
                     httpx.ReadTimeout,httpx.WriteTimeout,httpx.ReadError,
                     httpx.WriteError,httpx.RemoteProtocolError,RuntimeError):
            for received in (False,True):
                with self.subTest(kind=kind,received=received):
                    safe=kind in ep.SAFE_CONNECT_ERRORS and not received
                    error=kind("private token")
                    item=ep.transport(error,received)
                    self.assertEqual(item.code,"network_error" if safe else "execution_uncertain")
                    self.assertNotIn("private token",ep.persist(item))

    def test_http_status(self):
        for code in (408,500,502,503,504):
            for body in ("", '{"error":{"message":"overloaded_error"}}',
                         '{"error":{"code":"unknown"}}', "secret"):
                with self.subTest(code=code,body=body):
                    self.assertTrue(ep.ambiguous_status(code,body))
        for code in (400,401,403,404,410,413,422,425,429):
            with self.subTest(code=code):
                self.assertFalse(ep.ambiguous_status(code,""))
        self.assertFalse(ep.ambiguous_status(503,'{"error":{"code":"overloaded_error"}}'))
        self.assertTrue(ep.ambiguous_status(500,'{"error":{"code":"overloaded_error"}}'))

    def test_codes(self):
        table=[(401,{}, "provider_auth_failed"),(403,{}, "provider_auth_failed"),
               (429,{}, "rate_limit_exceeded"),(429,{"code":"insufficient_quota"}, "quota_exhausted"),
               (400,{"code":"context_length_exceeded"}, "context_length_exceeded"),
               (404,{"code":"model_not_found"}, "model_unavailable"),(410,{}, "model_unavailable"),
               (422,{}, "invalid_request"),(502,{}, "execution_uncertain")]
        for status,body,code in table:
            with self.subTest(status=status,code=code):
                d=ep.status_diagnostic(status,json.dumps({"error":body}))
                self.assertEqual(d.code,code)
                self.assertEqual(ep.stored(ep.persist(d)).code,code)

    def test_preflight(self):
        small=ep.Diagnostic("context_length_exceeded",estimated_tokens=8000,limit_tokens=4096,secret="x")
        large=ep.Diagnostic("context_length_exceeded",estimated_tokens=8000,limit_tokens=6000)
        self.assertEqual(ep.aggregate_preflight([small,large],2).numbers["limit_tokens"],6000)
        self.assertEqual(ep.public_status(small),400)
        self.assertIsNone(ep.aggregate_preflight([small],2))
        self.assertIsNone(ep.aggregate_preflight([small,ep.Diagnostic("request_token_limit_exceeded")],2))
        self.assertNotIn("secret",ep.persist(small))
        self.assertEqual(ep.stored(ep.persist(small)).metadata(),small.metadata())
        self.assertIsNone(ep.stored("aiproxy-error/v1 malicious"))

    def test_hermes_queue_budget(self):
        with patch.object(rp.time,"monotonic",side_effect=[1000,1300,1600]):
            b=ep.queue_budget(None,300,"hermes-main")
            self.assertEqual(b.options()["queue_timeout"],600)
            self.assertEqual(b.options()["queue_timeout"],300)
            self.assertEqual(b.options()["queue_timeout"],0)
        # Use the same deterministic clock for exact-duration assertions.
        # Real monotonic timestamps can introduce floating-point cancellation.
        with patch.object(rp.time,"monotonic",return_value=1000):
            self.assertEqual(ep.queue_budget(None,300,"other").options()["queue_timeout"],300)
            self.assertEqual(ep.queue_budget(rp.parse({"profile":"fastest"}),300,"hermes-main").options()["queue_timeout"],0)
        with patch.object(rp.time,"monotonic",side_effect=[1000,1005,1010]):
            b=ep.queue_budget(rp.parse({"max_queue_wait_seconds":10}),300,"hermes-main")
            self.assertEqual(b.options()["queue_timeout"],10)
            self.assertEqual(b.options()["queue_timeout"],5)
            self.assertEqual(b.options()["queue_timeout"],0)

    def test_valid_json(self):
        for body in (b'{"choices":[{"message":{"content":"hi"}}]}',
                     b'{"choices":[{"message":{"content":null,"tool_calls":[{"id":"test"}]}}]}'):
            self.assertIsInstance(ep.chat_json(body),dict)
        for body in (b'html',b'{}',b'{"error":{"message":"bad"}}',b'{"choices":[]}',b'{"choices":[{"delta":{}}]}'):
            with self.subTest(body=body), self.assertRaises(ep.InvalidProviderResponse):
                ep.chat_json(body)
        for body in (b'{"output_text":"OK"}',b'{"output":[{"type":"function_call"}]}'):
            ep.responses_json(body)
        for body in (b'{}',b'{"output":[],"status":"failed"}',b'{"output":[],"error":"bad"}'):
            with self.assertRaises(ep.InvalidProviderResponse):
                ep.responses_json(body)

    def test_sse(self):
        for mode,end in (("chat",b'data: [DONE]\n\n'),
                         ("responses",b'data: {"type":"response.completed"}\n\n')):
            for size in (1,5,1000):
                with self.subTest(mode=mode,size=size):
                    t=ep.SSECompletion(mode)
                    data=b'data: {"type":"chunk"}\r\n\r\n'+end
                    for i in range(0,len(data),size): t.feed(data[i:i+size])
                    t.finish()
            t=ep.SSECompletion(mode);t.feed(b'data: {"type":"chunk"}\n\n')
            with self.assertRaises(ep.InvalidProviderResponse): t.finish()
            t=ep.SSECompletion(mode);t.feed(b'data: {"type":"error"}\n\n'+end)
            with self.assertRaises(ep.InvalidProviderResponse): t.finish()

    def test_background_uncertain_not_released(self):
        import background_jobs as bg
        with tempfile.TemporaryDirectory() as td:
            db=Path(td)/"test.db"
            bg.init_job_schema(db)
            job=bg.create_job(db,model_profile="test",worker_type="llamacpp_rpc_worker",
                              request_payload={"model":"m"},max_attempts=3)
            bg.lease_next_job(db,"w")
            failed=bg.fail_or_retry_job(db,job["id"],"w","uncertain",replay_safe=False)
            self.assertEqual(failed["status"],"failed")
            self.assertIsNone(bg.lease_next_job(db,"w"))
            job=bg.create_job(db,model_profile="test",worker_type="llamacpp_rpc_worker",
                              request_payload={"model":"m"},max_attempts=3)
            bg.lease_next_job(db,"w")
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE BackgroundJobs SET lease_expires_at='2000-01-01' WHERE id=?",(job["id"],))
            self.assertIsNone(bg.lease_next_job(db,"other"))
            self.assertEqual(bg.get_job(db,job["id"])["status"],"failed")

    def test_transcription(self):
        ep.transcription(b'{"text":""}',"json")
        ep.transcription(b'{"text":"ciao","segments":[]}',"verbose_json")
        ep.transcription(b'ciao',"text")
        for raw,fmt in [(b'{}',"json"),(b'{}',"verbose_json"),(b'<html>bad</html>',"text"),(b'{"error":"bad"}',None),(b'\xff',"text")]:
            with self.subTest(raw=raw,fmt=fmt), self.assertRaises(ep.InvalidProviderResponse):
                ep.transcription(raw,fmt)


if __name__=="__main__":
    unittest.main()
