"""云端监控「任务实时结果」：inspection.frame 命令、任务状态分组与纯内存回传测试。"""

from __future__ import annotations

import pytest

from app.cloud_agent import handlers
from app.cloud_agent.backend import LocalBackend
from app.cloud_agent.errors import AgentCommandError
from app.cloud_agent.protocol import CommandName, ErrorCode, Message
from app.cloud_agent.state_reporter import StateReporter

pytestmark = pytest.mark.no_database

JPEG = b"\xff\xd8\xff\xe0fake-jpeg-bytes\xff\xd9"


class FakeBackend:
    def __init__(self, *, active: dict | None = None, frame: bytes | Exception = JPEG) -> None:
        self._active = active or {"state": "idle"}
        self._frame = frame
        self.frame_calls: list[tuple[str, str]] = []

    async def active_inspection(self) -> dict:
        if isinstance(self._active, Exception):
            raise self._active
        return self._active

    async def inspection_frame(self, task_run_id: str, camera_id: str) -> bytes:
        self.frame_calls.append((task_run_id, camera_id))
        if isinstance(self._frame, Exception):
            raise self._frame
        return self._frame


@pytest.mark.asyncio
async def test_inspection_frame_handler_pushes_jpeg_via_snapshot_sink():
    backend = FakeBackend()
    sent: list[tuple[str, bytes, dict]] = []

    async def sink(request_id: str, image: bytes, meta: dict) -> None:
        sent.append((request_id, image, meta))

    ctx = handlers.HandlerContext(sandbox=None, uploads=None, backend=backend, snapshots=sink)  # type: ignore[arg-type]
    result = await handlers.dispatch(
        CommandName.INSPECTION_FRAME,
        {"command_id": "req-123", "task_run_id": "run-abc", "camera_id": "cam03"},
        ctx,
    )
    assert result["request_id"] == "req-123" and result["size"] == len(JPEG)
    assert backend.frame_calls == [("run-abc", "cam03")]
    assert len(sent) == 1 and sent[0][0] == "req-123" and sent[0][1] == JPEG


@pytest.mark.asyncio
async def test_inspection_frame_handler_rejects_bad_task_run_id_and_missing_frame():
    backend = FakeBackend(frame=AgentCommandError(ErrorCode.FILE_NOT_FOUND, "暂无实时结果图"))
    sink_calls = []

    async def sink(*args):
        sink_calls.append(args)

    ctx = handlers.HandlerContext(sandbox=None, uploads=None, backend=backend, snapshots=sink)  # type: ignore[arg-type]
    with pytest.raises(AgentCommandError) as bad:
        await handlers.dispatch(
            CommandName.INSPECTION_FRAME,
            {"task_run_id": "../secret", "camera_id": "cam01"},
            ctx,
        )
    assert bad.value.code is ErrorCode.INVALID_ARGUMENTS
    assert backend.frame_calls == []  # 参数非法时绝不调本机接口

    with pytest.raises(AgentCommandError) as missing:
        await handlers.dispatch(
            CommandName.INSPECTION_FRAME,
            {"command_id": "r2", "task_run_id": "run-1", "camera_id": "cam01"},
            ctx,
        )
    assert missing.value.code is ErrorCode.FILE_NOT_FOUND
    assert sink_calls == []  # 失败时不发空图


@pytest.mark.asyncio
async def test_local_backend_inspection_frame_maps_404_and_checks_jpeg():
    backend = LocalBackend("http://127.0.0.1:8100", token="t")

    async def fake_call(method, path, **kwargs):
        raise AgentCommandError(ErrorCode.CAMERA_UNAVAILABLE, "404")

    backend._call = fake_call  # type: ignore[method-assign]
    with pytest.raises(AgentCommandError) as exc_info:
        await backend.inspection_frame("run/1", "cam01")
    assert exc_info.value.code is ErrorCode.FILE_NOT_FOUND
    await backend.close()


@pytest.mark.asyncio
async def test_state_reporter_inspection_group_idle_running_and_fallback():
    media = type("M", (), {"snapshot": lambda self: {"sessions": []}})()
    backend = FakeBackend(active={"state": "idle"})
    reporter = StateReporter(backend, media, lambda payload: None)  # type: ignore[arg-type]

    idle = await reporter._inspection_group()
    assert idle == {"active": False}

    backend._active = {
        "state": "running",
        "taskName": "下视角死鸡巡检",
        "taskRunId": "run-9",
        "cameraIds": ["cam01", "cam03", "cam05"],
        "processed": 120,
        "positive": 3,
        "eventsSaved": 2,
    }
    frame = await reporter.build()
    assert frame["inspection"]["active"] is True
    assert frame["inspection"]["task_name"] == "下视角死鸡巡检"
    assert frame["inspection"]["task_run_id"] == "run-9"
    assert frame["inspection"]["camera_ids"] == ["cam01", "cam03", "cam05"]
    assert "eventsSaved" not in frame["inspection"]  # 精简摘要字段
    # 帧能被协议模型解析（state 负载允许自定义分组）
    msg = Message(
        type="state", id="m1",
        payload={k: v for k, v in frame.items() if k != "epoch"},
    )
    assert msg.type.value == "state"

    # 本地 backend 抖动时沿用上一拍，不让任务状态闪成无任务
    backend._active = RuntimeError("backend temporary down")
    fallback = await reporter._inspection_group()
    assert fallback is not None and fallback["active"] is True

    # 任务结束回到 idle
    backend._active = {"state": "idle"}
    stopped = await reporter._inspection_group()
    assert stopped == {"active": False}
