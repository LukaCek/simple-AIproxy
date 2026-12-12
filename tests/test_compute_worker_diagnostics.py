"""Authenticated worker diagnostic transport, privacy, replay and access tests."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from test_zz_compute_plane import ADMIN, enroll_node, fixture_client
from compute_worker_diagnostics import CODES, backend_error_code, describe, error_code, validate

WRITE = {"X-SimpleAI-Admin-Action": "1"}


def record(seq=1, code="ram_limit", level="error", model="qwen35-0.8b-q4"):
    return {
        "type": "diagnostic", "seq": seq,
        "kind": "model_test", "code": code, "level": level,
        "model": model, "occurred_at": int(time.time()),
        "metrics": {"ram_limit_mib": 2048, "ram_available_mib": 422,
                    "disk_limit_mib": 8192, "model_size_mib": 1280},
    }


def test_only_known_structured_fields_can_reach_admin_logs():
    raw = record()
    raw["messages"] = [{"role": "user", "content": "SECRET_PRIVATE_PROMPT"}]
    raw["api_key"] = "sk-SECRET-NEVER-LOG"
    raw["exception"] = "https://example.com/?token=SECRET"
    raw["worker_stderr"] = "private reply"
    clean = validate(raw)
    serialized = repr(clean) + describe(clean)
    assert "SECRET" not in serialized
    assert "private reply" not in serialized
    assert "https://" not in serialized
    assert set(clean) == {"seq", "kind", "code", "level", "model",
                          "occurred_at", "metrics"}
    assert "ram_limit" in CODES


@pytest.mark.parametrize("changed", [
    {"kind": "shell"}, {"code": "credential=sk-secret"},
    {"level": "critical"}, {"model": "../../mysecrets"},
    {"metrics": {"prompt": "private"}},
    {"metrics": {"ram_limit_mib": -1}},
    {"seq": -5}, {"seq": True},
    {"occurred_at": int(time.time()) - 9 * 86400},
])
def test_reject_invalid_and_private_diagnostic_fields(changed):
    with pytest.raises(ValueError):
        validate({**record(), **changed})


def test_exception_classifier_never_returns_raw_text():
    raw = "HTTP 403 download from https://example.com?token=PRIVATE_TOKEN"
    assert error_code(raw) == "download_forbidden"
    assert "PRIVATE_TOKEN" not in error_code(raw)
    assert error_code("Model plus runtime safety margin exceeds configured cgroup RAM") == "ram_limit"
    assert error_code("Exceeds configured model disk limit") == "disk_limit"
    assert error_code("llama-server crashed during startup") == "llama_crashed"


def test_backend_stderr_classifier_discards_private_text():
    raw = b"llama_model: unsupported model architecture gemma4 secret prompt user@email.test"
    assert backend_error_code(raw) == "backend_unsupported"
    assert backend_error_code(b"failed to allocate 4096 MiB") == "backend_out_of_memory"
    assert backend_error_code(b"failed to load model") == "backend_load_failed"
    assert backend_error_code(b"Hello secret input") is None


def test_authenticated_wss_worker_events_are_persisted_without_secrets(tmp_path, monkeypatch):
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node_id = identity["node_id"]
        assert client.get("/admin/api/compute/events").status_code == 401
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            item = record()
            item["occurred_at"] = int(time.time()) - 120
            item["prompt"] = "NEVER_STORE_THIS_PROMPT"
            item["node_secret"] = "NEVER_STORE_THIS_SECRET"
            ws.send_json(item)
            assert ws.receive_json() == {"type": "diagnostic_ack", "seq": 1}
            # A malformed event is ignored, while the WSS session stays live.
            ws.send_json({**record(seq=2), "code": "raw stderr PRIVATE"})
            ws.send_json(record(seq=3, code="download_not_found"))
            assert ws.receive_json() == {"type": "diagnostic_ack", "seq": 3}
            events = client.get("/admin/api/compute/events",
                                auth=ADMIN, params={"node_id": node_id}).json()["events"]
            diagnostics = [e for e in events if e["event"] == "worker_diagnostic"]
            assert len(diagnostics) == 2
            assert diagnostics[0]["detail"].startswith("model_test/download_not_found")
            assert diagnostics[1]["detail"].startswith("model_test/ram_limit")
            assert diagnostics[1]["status"] == "error"
            assert diagnostics[1]["model"] == "qwen35-0.8b-q4"
            assert "ram_free=422MiB" in diagnostics[1]["detail"]
            assert diagnostics[1]["occurred_at"] == item["occurred_at"]
            assert diagnostics[1]["created_at"] >= item["occurred_at"] + 120
            assert diagnostics[1]["delivery_delay_seconds"] >= 120
            blob = repr(diagnostics)
            assert "NEVER_STORE_THIS" not in blob
            assert "PRIVATE" not in blob
            assert "node_secret" not in blob
        with sqlite3.connect(str(tmp_path / "proxy.db")) as db:
            rows = db.execute("SELECT detail FROM ComputeEvents WHERE event='worker_diagnostic'").fetchall()
            assert len(rows) == 2
            assert all("NEVER" not in row[0] for row in rows)


def test_worker_diagnostic_events_deleted_with_permanent_registration(tmp_path, monkeypatch):
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node_id = identity["node_id"]
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            ws.send_json(record())
            assert ws.receive_json()["type"] == "diagnostic_ack"
        deleted = client.delete("/admin/api/compute/nodes/" + node_id,
                                auth=ADMIN, headers=WRITE)
        assert deleted.status_code == 200
        events = client.get("/admin/api/compute/events",
                            auth=ADMIN, params={"node_id": node_id}).json()["events"]
        assert events == []


def test_websocket_reconnect_errors_are_classified_without_raw_messages():
    assert error_code("no close frame received or sent") == "transport_error"
    assert error_code("keepalive ping timeout; no close frame received") == "ping_timeout"
    assert error_code("received 1006 (abnormal closure)") == "transport_error"


def test_websocket_close_codes_are_classified_without_private_reasons():
    from compute_worker_diagnostics import websocket_close_code
    class Close:
        def __init__(self, code): self.code = code
    class FakeDisconnect(Exception):
        def __init__(self, code, message="SECRET_PRIVATE_PROMPT"):
            super().__init__(message)
            self.rcvd = Close(code)
            self.sent = None
    assert websocket_close_code(FakeDisconnect(1000)) == "clean_close"
    assert websocket_close_code(FakeDisconnect(1001)) == "clean_close"
    assert websocket_close_code(FakeDisconnect(1012)) == "server_restart"
    assert websocket_close_code(FakeDisconnect(1006)) == "transport_error"
    assert websocket_close_code(FakeDisconnect(1011)) == "server_error"
    assert websocket_close_code(FakeDisconnect(1008)) == "protocol_rejected"
    assert websocket_close_code(FakeDisconnect(1013)) == "server_overloaded"
    import socket
    from types import SimpleNamespace
    assert websocket_close_code(socket.gaierror("SECRET_PRIVATE_PROMPT")) == "dns_error"
    probe = FakeDisconnect(1011)
    probe.rcvd = None
    probe.sent = SimpleNamespace(code=1011, reason="keepalive ping timeout PRIVATE")
    assert websocket_close_code(probe) == "ping_timeout"
    handshake = RuntimeError("SECRET_PRIVATE_PROMPT")
    handshake.response = SimpleNamespace(status_code=401)
    assert websocket_close_code(handshake) == "handshake_rejected"
    assert "SECRET_PRIVATE_PROMPT" not in websocket_close_code(FakeDisconnect(1012))


def test_compute_event_migrates_old_schema_and_preserves_historical_unknown_time(tmp_path, monkeypatch):
    import compute_plane, main_impl as core
    monkeypatch.setattr(core, "DB_PATH", tmp_path / "legacy.db")
    core.init_database()
    with sqlite3.connect(str(core.DB_PATH)) as db:
        db.executescript("""
          CREATE TABLE ComputeEvents (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              node_id TEXT NOT NULL, event TEXT NOT NULL,
              model TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT '',
              detail TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL
          );
        """)
        db.execute("INSERT INTO ComputeEvents(node_id,event,created_at) VALUES(?,?,?)",
                   ("test", "connected", 123))
    compute_plane._setup()
    compute_plane._setup()
    with sqlite3.connect(str(core.DB_PATH)) as db:
        cols = {row[1] for row in db.execute("PRAGMA table_info(ComputeEvents)")}
        assert "occurred_at" in cols
        old = db.execute("SELECT created_at,occurred_at FROM ComputeEvents").fetchone()
        assert old == (123, None)


def test_wss_replay_after_lost_ack_does_not_duplicate_events(tmp_path, monkeypatch):
    # A diagnostic can be committed before its ACK is lost on a broken socket.
    # Replaying the same sequence after reconnect must not inflate warnings.
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        item = record(seq=714, code="transport_error", level="warning")
        for _ in range(2):
            with client.websocket_connect("/compute/ws") as ws:
                ws.send_json({"type": "auth", "protocol": 1, **identity})
                assert ws.receive_json()["type"] == "auth_ok"
                ws.send_json(item)
                assert ws.receive_json() == {"type": "diagnostic_ack", "seq": 714}
                ws.send_json(item)
                assert ws.receive_json() == {"type": "diagnostic_ack", "seq": 714}
        with sqlite3.connect(str(tmp_path / "proxy.db")) as db:
            rows = db.execute(
                "SELECT diagnostic_seq,detail FROM ComputeEvents "
                "WHERE node_id=? AND event='worker_diagnostic'",
                (identity["node_id"],)).fetchall()
            assert len(rows) == 1
            assert rows[0][0] == 714
            assert rows[0][1].startswith("model_test/transport_error")


@pytest.mark.parametrize(("rc", "before", "after", "expected"), [
    (-9, 2, 3, "backend_cgroup_oom_kill_observed"),
    (-9, 2, 2, "backend_process_signaled"),
    (-9, None, 3, "backend_process_signaled"),
    (-4, 2, 2, "backend_illegal_instruction"),
    (-11, 2, 2, "backend_segmentation_fault"),
    (1, 2, 2, "backend_process_exited"),
])
def test_backend_exit_evidence(rc, before, after, expected):
    from compute_worker_diagnostics import backend_exit_diagnostic
    code, metrics = backend_exit_diagnostic(rc, before, after)
    assert code == expected
    assert metrics["exit_signal" if rc < 0 else "exit_status"] == abs(rc)
    item = validate({**record(code=code), "metrics": metrics})
    rendered = describe(item)
    assert ("exit_signal=" if rc < 0 else "exit_status=") in rendered
    assert "MiB" not in rendered


def test_cgroup_snapshot_missing_and_oom_counter(tmp_path):
    from compute_worker_diagnostics import cgroup_memory_metrics, cgroup_oom_kills
    assert cgroup_oom_kills(tmp_path) is None
    assert cgroup_memory_metrics(tmp_path) == {}
    (tmp_path / "memory.events").write_text("low 0\\noom 3\\noom_kill 2\\n".replace("\\n", "\n"))
    (tmp_path / "memory.current").write_text(str(1024 ** 2 * 64))
    (tmp_path / "memory.peak").write_text(str(1024 ** 2 * 128))
    assert cgroup_oom_kills(tmp_path) == 2
    assert cgroup_memory_metrics(tmp_path) == {"ram_used_mib": 64, "cgroup_peak_mib": 128}


def test_exit_diagnostic_rejects_unbounded_or_private_fields():
    for metrics in ({"exit_signal": 256}, {"exit_status": -1},
                    {"stderr": "private"}, {"cgroup_oom_kill_delta": True}):
        with pytest.raises(ValueError):
            validate({**record(code="backend_process_exited"), "metrics": metrics})


def test_full_exit_evidence_survives_authenticated_transport(tmp_path, monkeypatch):
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        metrics = {"ram_limit_mib": 1638, "ram_available_mib": 0,
                   "disk_limit_mib": 102400, "disk_used_mib": 1729,
                   "model_size_mib": 508, "ram_used_mib": 1638,
                   "cgroup_peak_mib": 1638, "swap_used_mib": 256,
                   "exit_signal": 9, "cgroup_oom_kill_delta": 1}
        item = {**record(code="backend_cgroup_oom_kill_observed"), "metrics": metrics}
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            ws.send_json(item)
            assert ws.receive_json() == {"type": "diagnostic_ack", "seq": 1}
        events = client.get("/admin/api/compute/events", auth=ADMIN,
                            params={"node_id": identity["node_id"]}).json()["events"]
        detail = next(e["detail"] for e in events if e["event"] == "worker_diagnostic")
        assert detail == describe(validate(item))
        assert len(detail) > 120
        assert "exit_signal=9" in detail
        assert "cgroup_oom_kill_delta=1" in detail


def test_update_drain_fences_new_leases_without_cancelling_existing(tmp_path, monkeypatch):
    import asyncio
    import compute_plane as plane
    with fixture_client(tmp_path, monkeypatch) as client:
        identity = enroll_node(client)
        node_id = identity["node_id"]
        body = {**identity, "lease": "a" * 32, "action": "acquire"}
        assert client.post("/compute/update-drain", json={**body, "node_secret": "invalid"}).status_code == 401
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            with plane._reservation_lock:
                plane._reservations[node_id] = "existing"
            try:
                reply = client.post("/compute/update-drain", json=body)
                assert reply.status_code == 200
                assert reply.json()["draining"] is True
                assert reply.json()["drained"] is False
                assert plane._reservations[node_id] == "existing"
                assert client.post("/compute/update-drain",
                                   json={**body, "lease": "b" * 32}).status_code == 409
            finally:
                plane._release(node_id, "existing")
            assert client.post("/compute/update-drain", json=body).json()["drained"] is True
            with pytest.raises(plane.ComputeQueueError):
                asyncio.run(plane._reserve_pool([{"node_id": node_id}], timeout=0))
        # Reconnection must not clear a persisted drain.
        with client.websocket_connect("/compute/ws") as ws:
            ws.send_json({"type": "auth", "protocol": 1, **identity})
            assert ws.receive_json()["type"] == "auth_ok"
            with pytest.raises(plane.ComputeQueueError):
                asyncio.run(plane._reserve_pool([{"node_id": node_id}], timeout=0))
            assert client.post("/compute/update-drain", json={**body, "action": "release"}).json()["draining"] is False
            _, token, _, _, _ = asyncio.run(plane._reserve_pool([{"node_id": node_id}], timeout=0))
            plane._release(node_id, token)
