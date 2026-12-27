"""平台底盘白名单代理：白名单匹配、禁止 /api/vision/*、原样透传、502/504 与 413。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.api.endpoints import chassis as proxy
from app.gateways.chassis import ChassisClient, ChassisTransportError

pytestmark = pytest.mark.no_database


def _request(method="GET", body=b""):
    class FakeRequest:
        def __init__(self):
            self.method = method
            self.scope = {"query_string": b"limit=1"}
            self.app = SimpleNamespace(state=SimpleNamespace(chassis_base_url="http://127.0.0.1:9101"))

        async def body(self):
            return body

    return FakeRequest()


class FakeClient:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.result = result
        self.error = error

    def request(self, method, path, *, query="", body=None, timeout=1.5):
        self.calls.append((method, path, query, body, timeout))
        if self.error is not None:
            raise self.error
        return self.result


def test_whitelist_covers_ui_routes_and_blocks_vision():
    assert proxy._match("GET", "/api/status") is not None
    assert proxy._match("GET", "/api/health") is not None
    assert proxy._match("GET", "/api/capabilities") is not None
    assert proxy._match("POST", "/api/control") is not None
    assert proxy._match("GET", "/api/rfid-locations") is not None
    assert proxy._match("POST", "/api/rfid-locations") is not None
    assert proxy._match("GET", "/api/manual/status") is not None
    assert proxy._match("POST", "/api/manual/start") is not None
    assert proxy._match("POST", "/api/manual/heartbeat") is not None
    assert proxy._match("POST", "/api/manual/stop") is not None
    assert proxy._match("POST", "/api/timed-turn-test") is not None
    assert proxy._match("POST", "/api/full-house-mission") is not None
    for kind in ("routes", "tasks", "stations", "tracking"):
        assert proxy._match("GET", f"/api/catalog/{kind}") is not None
        assert proxy._match("POST", f"/api/catalog/{kind}") is not None
    assert proxy._match("POST", "/api/routes/preview") is not None
    assert proxy._match("POST", "/api/tasks/preview") is not None
    # vision 与未列出的路径永不转发
    assert proxy._match("POST", "/api/vision/events") is None
    assert proxy._match("GET", "/api/vision/events") is None
    assert proxy._match("POST", "/api/stations/preview") is None
    assert proxy._match("GET", "/api/catalog/secret") is None
    assert proxy._match("DELETE", "/api/status") is None


def test_upstream_path_and_forbidden_patterns():
    assert proxy._upstream_path("status") == "/api/status"
    assert proxy._upstream_path("//vision/events") == "/api/vision/events"
    assert proxy._FORBIDDEN.search("vision/events")
    assert proxy._FORBIDDEN.search("../settings")
    assert proxy._FORBIDDEN.search("%2e%2e/status")


def test_proxy_forwards_whitelisted_post_and_passes_through(monkeypatch):
    fake = FakeClient(result=(200, json.dumps({"ok": True, "command": "stop"}).encode(), "application/json"))
    monkeypatch.setattr(proxy, "_client", lambda request: fake)
    response = asyncio.run(proxy.proxy_chassis("control", _request("POST", b'{"command":"stop"}')))
    assert response.status_code == 200
    assert json.loads(response.body)["command"] == "stop"
    assert len(fake.calls) == 1
    method, path, query, body, timeout = fake.calls[0]
    assert (method, path) == ("POST", "/api/control")
    assert query == "limit=1"
    assert body == b'{"command":"stop"}'
    assert timeout == 2.0


def test_proxy_rejects_vision_and_unknown_routes_without_upstream_call(monkeypatch):
    fake = FakeClient(result=(200, b"{}", "application/json"))
    monkeypatch.setattr(proxy, "_client", lambda request: fake)
    vision = asyncio.run(proxy.proxy_chassis("vision/events", _request("POST", b"{}")))
    assert vision.status_code == 404
    assert json.loads(vision.body)["error"] == "chassis_route_not_allowed"
    unknown = asyncio.run(proxy.proxy_chassis("unknown/path", _request("GET")))
    assert unknown.status_code == 404
    assert fake.calls == []


def test_proxy_rejects_oversized_body(monkeypatch):
    fake = FakeClient(result=(200, b"{}", "application/json"))
    monkeypatch.setattr(proxy, "_client", lambda request: fake)
    huge = b"x" * (proxy._MAX_BODY_BYTES + 1)
    response = asyncio.run(proxy.proxy_chassis("control", _request("POST", huge)))
    assert response.status_code == 413
    assert json.loads(response.body)["error"] == "chassis_body_too_large"
    assert fake.calls == []


def test_proxy_maps_transport_errors_to_502_and_504(monkeypatch):
    unreachable = FakeClient(error=ChassisTransportError("底盘服务不可达", status_code=502))
    monkeypatch.setattr(proxy, "_client", lambda request: unreachable)
    response = asyncio.run(proxy.proxy_chassis("status", _request("GET")))
    assert response.status_code == 502
    assert json.loads(response.body)["error"] == "chassis_unreachable"

    timeout = FakeClient(error=ChassisTransportError("底盘服务超时", code="chassis_timeout", status_code=504))
    monkeypatch.setattr(proxy, "_client", lambda request: timeout)
    response = asyncio.run(proxy.proxy_chassis("status", _request("GET")))
    assert response.status_code == 504
    assert json.loads(response.body)["error"] == "chassis_timeout"


def test_read_row_sample_uses_actual_sample_timestamp(monkeypatch):
    sampled_at = datetime.now(timezone.utc) + timedelta(milliseconds=500)
    client = ChassisClient()
    monkeypatch.setattr(client, "timed_turn_test", lambda timeout: {
        "test": {
            "missionId": "mission-1", "missionStepNumber": 2,
            "cameraLocation": {
                "kind": "aisle", "rowNo": 7, "fromCard": 6, "toCard": 1,
                "sampledAtUtc": sampled_at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            },
        },
    })
    result = client.read_row_sample()
    assert result["status"] == "ok"
    assert result["rowNo"] == 7
    assert result["sampledAtUtc"].endswith("Z")
    assert 450 <= result["sampledOffsetMs"] <= 550
