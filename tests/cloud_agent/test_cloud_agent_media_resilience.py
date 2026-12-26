"""远程监控弱网恢复与 PTZ stop 插队安全性（纯内存/假 socket，不触数据库）。"""

from __future__ import annotations

import asyncio

import pytest

from app.cloud_agent import handlers
from app.cloud_agent.arbiter import CommandArbiter, parse_envelope
from app.cloud_agent.handlers import HandlerContext
from app.cloud_agent.media import MediaError, MediaSession
from app.cloud_agent.protocol import CommandName, Message, MessageType

pytestmark = pytest.mark.no_database


class _Config:
    backend_url = "http://127.0.0.1:8100"
    backend_token = "secret-jwt-token"
    server = "https://cloud.example.com"
    token = "agent-token"
    open_timeout = 3.0
    verify_tls = True
    media_ws_url = "wss://cloud.example.com/ws/inspection-robot/agent/media"

    @staticmethod
    def auth_headers():
        return {"Authorization": "Bearer agent-token"}

    @staticmethod
    def ws_ssl(url):
        return True


class ScriptedSocket:
    def __init__(self, items=None, *, close_code=None):
        self._items = list(items or [])
        self.close_code = close_code
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._items:
            return self._items.pop(0)
        raise StopAsyncIteration

    async def close(self, *args, **kwargs):
        self.closed = True


class HangingSocket(ScriptedSocket):
    async def __anext__(self):
        await asyncio.Event().wait()
        raise StopAsyncIteration


def make_session(cloud=None, local=None) -> MediaSession:
    session = MediaSession(_Config(), "med-1", "", "high")

    async def open_local():
        if local is not None:
            return local
        raise OSError("unused")

    async def open_cloud():
        if cloud is not None:
            return cloud
        raise OSError("unused")

    session._open_local = open_local  # type: ignore[assignment]
    session._open_cloud = open_cloud  # type: ignore[assignment]
    return session


@pytest.mark.asyncio
async def test_normal_close_1000_reconnects_instead_of_killing_upstream():
    """云端重启/排空用 1000 关连接：没有显式 stop 就必须继续重连。"""
    session = make_session(cloud=ScriptedSocket(close_code=1000), local=HangingSocket())
    with pytest.raises(MediaError) as raised:
        await session._connect_once()
    assert raised.value.retry is True
    assert session._stop.is_set() is False


@pytest.mark.asyncio
async def test_local_failure_does_not_open_cloud_ws():
    """本地预览连不上时不再跨公网白建一条云端 WS 再拆掉。"""
    session = make_session(local=None)
    cloud_calls = 0

    async def counting_cloud():
        nonlocal cloud_calls
        cloud_calls += 1
        return ScriptedSocket()

    async def refusing_local():
        raise ConnectionRefusedError(111, "Connection refused")

    session._open_cloud = counting_cloud  # type: ignore[assignment]
    session._open_local = refusing_local  # type: ignore[assignment]

    with pytest.raises(MediaError) as raised:
        await session._connect_once()

    assert cloud_calls == 0
    assert raised.value.code == "backend_unreachable"
    assert raised.value.retry is True
    # 报错可区分端口拒连，且绝不能泄露 query 里的 accessToken
    assert "拒绝" in raised.value.message
    assert "secret-jwt-token" not in raised.value.message


@pytest.mark.asyncio
async def test_local_auth_failure_hint_without_token_leak():
    class FakeResponse:
        status_code = 401

    class AuthRejected(Exception):
        response = FakeResponse()

    session = make_session()

    async def rejected_local():
        raise AuthRejected("unauthorized")

    session._open_local = rejected_local  # type: ignore[assignment]
    with pytest.raises(MediaError) as raised:
        await session._connect_once()
    assert "鉴权" in raised.value.message
    assert "secret-jwt-token" not in raised.value.message


@pytest.mark.asyncio
async def test_keyframe_requests_are_rate_limited():
    session = make_session()
    calls = 0
    original = session.gate.request_keyframe

    def spy():
        nonlocal calls
        calls += 1
        original()

    session.gate.request_keyframe = spy  # type: ignore[assignment]
    session.request_keyframe()
    session.request_keyframe()
    session.request_keyframe()
    assert calls == 1


# --- PTZ 执行锁：stop 可插队但绝不被迟到 start 反超 -------------------------


def _ptz_envelope(seq: int, action: str) -> dict:
    return {
        "command_id": f"cmd-{seq}",
        "session_id": "s1",
        "sequence": seq,
        "action": action,
        "target": "camera",
        "idempotency_key": f"k-{seq}",
    }


@pytest.mark.asyncio
async def test_ptz_lock_serializes_slow_start_then_stop_on_device():
    """旧版云端 stop 插队后，车端仍保证 start 执行完才执行 stop，顺序不乱。"""
    ctx = HandlerContext(sandbox=None, uploads=None)  # type: ignore[arg-type]
    events: list[str] = []
    started = asyncio.Event()

    async def fake_start(payload, _ctx):
        events.append("start_begin")
        started.set()
        await asyncio.sleep(0.05)
        events.append("start_end")
        return {"action": "start"}

    async def fake_stop(payload, _ctx):
        events.append("stop_begin")
        return {"action": "stop"}

    t_start = asyncio.create_task(
        handlers._dispatch_arbitrated(CommandName.CAMERA_PTZ, fake_start, _ptz_envelope(1, "start"), ctx)
    )
    await started.wait()
    # stop 在 start 还没执行完时并发到达（绕过了云端闸门）
    t_stop = asyncio.create_task(
        handlers._dispatch_arbitrated(CommandName.CAMERA_PTZ, fake_stop, _ptz_envelope(2, "stop"), ctx)
    )
    await asyncio.gather(t_start, t_stop)

    assert events == ["start_begin", "start_end", "stop_begin"]
    assert events[-1] == "stop_begin"


@pytest.mark.asyncio
async def test_ptz_late_lower_sequence_start_rejected_after_stop():
    """若 stop（大序号）先拿到执行权，随后赶到的小序号 start 必须被丢弃。"""
    ctx = HandlerContext(sandbox=None, uploads=None)  # type: ignore[arg-type]
    executed: list[str] = []

    async def handler(payload, _ctx):
        executed.append(payload["action"])
        return {"action": payload["action"]}

    # 模拟 stop 已执行并推进序号
    stop_env = parse_envelope(_ptz_envelope(2, "stop"), "fallback")
    ctx.arbiter.accept(stop_env)

    with pytest.raises(Exception) as raised:
        await handlers._dispatch_arbitrated(
            CommandName.CAMERA_PTZ, handler, _ptz_envelope(1, "start"), ctx
        )
    assert getattr(raised.value, "code", None) == "stale"
    assert executed == []

    # 即使绕过了外层 is_stale 模拟并发排队场景，锁内重查也挡住它
    lock = ctx.arbiter.lock_for(("camera-ptz", "camera"))
    async with lock:
        assert ctx.arbiter.is_stale(parse_envelope(_ptz_envelope(1, "start"), "fb")) is True


@pytest.mark.asyncio
async def test_ptz_lock_does_not_block_snapshot():
    """PTZ 慢时，抓图不能排进同一把 PTZ 锁里被卡死。"""
    ctx = HandlerContext(sandbox=None, uploads=None)  # type: ignore[arg-type]

    async def slow_ptz(payload, _ctx):
        await asyncio.sleep(0.25)
        return {"action": "start"}

    async def fast_snapshot(payload, _ctx):
        return {"jpeg": b"x"}

    t_ptz = asyncio.create_task(
        handlers._dispatch_arbitrated(CommandName.CAMERA_PTZ, slow_ptz, _ptz_envelope(1, "start"), ctx)
    )
    await asyncio.sleep(0.01)
    result = await asyncio.wait_for(
        handlers._dispatch_arbitrated(CommandName.CAMERA_SNAPSHOT, fast_snapshot, _ptz_envelope(2, "snap"), ctx),
        timeout=0.1,
    )
    assert result == {"jpeg": b"x"}
    await t_ptz


# --- 终态关闭码在真实 WebSocket 链路下必须收敛（P1 回归） --------------------


async def _run_with_real_cloud(handler) -> tuple[MediaSession, int]:
    import websockets

    connections = 0

    async def on_conn(ws):
        nonlocal connections
        connections += 1
        await handler(ws, connections)

    class LocalWithConfig(ScriptedSocket):
        def __init__(self):
            super().__init__(['{"t":"config","codec":"h264","t0":1,"size":[1280,720]}'])

        async def __anext__(self):
            if self._items:
                return self._items.pop(0)
            await asyncio.Event().wait()

    server = await websockets.serve(on_conn, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    session = make_session()

    async def open_local_fresh():
        return LocalWithConfig()

    session._open_local = open_local_fresh  # type: ignore[assignment]

    async def open_real_cloud():
        return await websockets.connect(f"ws://127.0.0.1:{port}/ws/media")

    session._open_cloud = open_real_cloud  # type: ignore[assignment]
    try:
        await asyncio.wait_for(session._run_upstream(), timeout=8.0)
    finally:
        server.close()
        await server.wait_closed()
    return session, connections


@pytest.mark.asyncio
async def test_post_accept_close_4404_converges_without_retrying():
    """accept 后 close(4404) 在 websockets 里抛 ConnectionClosedError：必须置停，不能无限重连。"""
    async def close_4404(ws, _n):
        await ws.close(code=4404, reason="session gone")

    session, count = await _run_with_real_cloud(close_4404)
    assert count == 1
    assert session._stop.is_set() is True


@pytest.mark.asyncio
async def test_mixed_version_old_cloud_1000_then_4404_still_converges():
    """旧版云端直接 close(1000)（不发 stop）：机器人先重连一次，收到 4404 后必须收敛。"""
    async def close_1000_then_4404(ws, n):
        if n == 1:
            await asyncio.sleep(0.05)  # 先让本地 config 到达、会话进入已出图状态
            await ws.close(code=1000)
        else:
            await ws.close(code=4404, reason="session recycled")

    session, count = await _run_with_real_cloud(close_1000_then_4404)
    assert count == 2  # 第一次 1000 触发了一次重连；第二次 4404 立即终态退出
    assert session._stop.is_set() is True


@pytest.mark.asyncio
async def test_explicit_media_control_stop_converges_without_retry():
    from app.cloud_agent.protocol import Message, MessageType

    async def send_stop_then_1000(ws, _n):
        await ws.send(Message(type=MessageType.MEDIA_CONTROL, payload={"action": "stop"}).to_json())
        await ws.close(code=1000)

    session, count = await _run_with_real_cloud(send_stop_then_1000)
    assert count == 1
    assert session._stop.is_set() is True


@pytest.mark.asyncio
async def test_close_4401_also_treated_as_terminal_for_media_session():
    async def close_4401(ws, _n):
        await ws.close(code=4401, reason="revoked")

    session, count = await _run_with_real_cloud(close_4401)
    assert count == 1
    assert session._stop.is_set() is True


# --- PTZ 本地短超时（P1：stop 不被慢 start 拖过云端 5s 超时） -----------------


@pytest.mark.asyncio
async def test_ptz_local_http_calls_use_short_timeout():
    from app.cloud_agent.handlers import LeaseKeeper, PTZ_LOCAL_TIMEOUT, _camera_ptz

    class RecordingBackend:
        def __init__(self):
            self.lease_timeouts = []
            self.command_timeouts = []

        async def acquire_lease(self, holder, mode="manual_remote", *, timeout=None):
            self.lease_timeouts.append(timeout)
            return {"leaseId": "L-1"}

        async def command(self, *, action, payload, lease_id, idempotency_key, trace_id, target="camera", timeout=None):
            self.command_timeouts.append(timeout)
            return {"state": "succeeded"}

    backend = RecordingBackend()
    ctx = HandlerContext(sandbox=None, uploads=None)  # type: ignore[arg-type]
    ctx.backend = backend  # type: ignore[assignment]
    ctx.leases = LeaseKeeper(backend)  # type: ignore[arg-type]

    await _camera_ptz({"action": "start", "direct": "up", "speed": 4, "session_id": "s1"}, ctx)
    await _camera_ptz({"action": "stop", "direct": "stop", "speed": 4, "session_id": "s1"}, ctx)

    assert backend.lease_timeouts == [PTZ_LOCAL_TIMEOUT]
    assert backend.command_timeouts == [PTZ_LOCAL_TIMEOUT, PTZ_LOCAL_TIMEOUT]
    assert PTZ_LOCAL_TIMEOUT * 2 < 5.0  # start 最坏占锁时长（租约+指令）必须小于云端 stop 总超时


@pytest.mark.asyncio
async def test_ptz_timeout_passed_down_to_localbackend_call():
    from app.cloud_agent.backend import LocalBackend

    lb = LocalBackend("http://127.0.0.1:8100")
    seen: list = []

    async def fake_call(method, path, **kw):
        seen.append(kw.get("timeout"))
        return {"leaseId": "L1", "state": "ok"}

    lb._call = fake_call  # type: ignore[assignment]
    await lb.acquire_lease("h", timeout=1.5)
    await lb.command(
        action="camera.ptz", payload={}, lease_id="L1", idempotency_key="i", trace_id="t", timeout=1.5
    )
    assert seen == [1.5, 1.5]
