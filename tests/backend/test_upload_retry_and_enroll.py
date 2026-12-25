"""BUG-01 分片上传网络重试、BUG-04 凭据轮换 401 原因码解析回归测试（不依赖 PostgreSQL）。"""
from __future__ import annotations

import httpx
import pytest

from app.cloud_agent import enroll as enroll_mod
from app.cloud_agent.config import AgentConfig
from app.cloud_agent.enroll import _rejection
from app.cloud_agent.errors import UploadFailed
from app.cloud_agent.protocol import ErrorCode
from app.cloud_agent.uploader import RETRY_ATTEMPTS, UploadJob, UploadManager


def _job() -> UploadJob:
    return UploadJob(
        upload_id="a1b2c3d4", rel="a.txt", filename="a.txt",
        total_size=3, chunk_size=3, total_chunks=1,
    )


def _manager_with_client(client) -> UploadManager:
    mgr = object.__new__(UploadManager)
    mgr._client = client
    mgr._cancelled = set()
    return mgr


@pytest.mark.no_database
async def test_bug01_network_fails_twice_then_succeeds_on_third(monkeypatch):
    monkeypatch.setattr("app.cloud_agent.uploader.RETRY_BASE_DELAY", 0)
    attempts = 0

    class FlakyClient:
        async def request(self, method, url, **kw):
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise httpx.ConnectError("simulated connection reset")
            return httpx.Response(200, json={"ok": True})

    mgr = _manager_with_client(FlakyClient())
    await mgr._put_chunk(_job(), 0, b"abc")  # 不应抛异常
    assert attempts == 3


@pytest.mark.no_database
async def test_bug01_network_all_fail_after_exactly_retry_attempts(monkeypatch):
    monkeypatch.setattr("app.cloud_agent.uploader.RETRY_BASE_DELAY", 0)
    attempts = 0

    class DownClient:
        async def request(self, method, url, **kw):
            nonlocal attempts
            attempts += 1
            raise httpx.ReadTimeout("simulated read timeout")

    mgr = _manager_with_client(DownClient())
    with pytest.raises(UploadFailed) as exc_info:
        await mgr._put_chunk(_job(), 0, b"abc")
    assert attempts == RETRY_ATTEMPTS == 3
    assert "重试 3 次仍失败" in exc_info.value.message


@pytest.mark.no_database
async def test_bug01_non_retryable_status_and_business_error_not_retried(monkeypatch):
    monkeypatch.setattr("app.cloud_agent.uploader.RETRY_BASE_DELAY", 0)
    calls = 0

    class BadRequestClient:
        async def request(self, method, url, **kw):
            nonlocal calls
            calls += 1
            return httpx.Response(413, json={"code": "file_too_large", "message": "块过大"})

    mgr = _manager_with_client(BadRequestClient())
    with pytest.raises(UploadFailed):
        await mgr._put_chunk(_job(), 0, b"abc")
    assert calls == 1  # 4xx 业务拒绝立刻失败，不重试

    # 非网络来源的 UploadFailed（__cause__ 不是 httpx.HTTPError）同样不重试
    direct_calls = 0

    async def fake_request(method, url, **kw):
        nonlocal direct_calls
        direct_calls += 1
        raise UploadFailed(ErrorCode.FORBIDDEN, "直接业务错误")

    mgr2 = _manager_with_client(None)
    monkeypatch.setattr(mgr2, "_request", fake_request)
    with pytest.raises(UploadFailed):
        await mgr2._put_chunk(_job(), 0, b"abc")
    assert direct_calls == 1


@pytest.mark.no_database
@pytest.mark.parametrize("code", ["revoked", "token_mismatch", "unknown_agent"])
async def test_bug04_rejection_reads_top_level_and_legacy_detail(code):
    # 平台现行顶层格式
    r_new = httpx.Response(401, json={"code": code, "message": "具体原因", "request_id": "req-1"})
    parsed_code, parsed_msg = _rejection(r_new)
    assert parsed_code == code
    assert "具体原因" in parsed_msg

    # 旧版 detail 嵌套格式兼容
    r_old = httpx.Response(401, json={"detail": {"code": code, "message": "旧格式原因"}})
    old_code, _ = _rejection(r_old)
    assert old_code == code


@pytest.mark.no_database
@pytest.mark.parametrize("code", ["revoked", "token_mismatch"])
async def test_bug04_rotate_end_to_end_returns_matching_code(monkeypatch, code):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"code": code, "message": f"平台返回的 {code} 原因"})

    monkeypatch.setattr(
        enroll_mod,
        "_client",
        lambda config: httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://fake-platform"
        ),
    )
    cfg = AgentConfig(
        server="http://fake-platform", tenant_code="ROBOT-A",
        token="old-token", agent_id="agent-01",
    )
    outcome = await enroll_mod.rotate(cfg)
    assert outcome.ok is False
    assert outcome.code == code
    assert code in (outcome.message or "") or "原因" in (outcome.message or "")
