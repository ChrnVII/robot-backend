"""本地手动同步入口与「巡检结束后同步」单元测试（不依赖 PostgreSQL）。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.cloud_agent.control import ControlError
from app.cloud_agent.errors import UploadFailed
from app.cloud_agent.protocol import ErrorCode
from app.db.models import ConfigEntry, UiAlert
from app.schemas.inspection import StartInspectionRequest
from app.services.inspection import InspectionService
from app.services import sync_after_inspection as mod


@pytest.fixture
def sqlite_factory(monkeypatch):
    engine = create_engine(
        "sqlite+pysqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    ConfigEntry.__table__.create(engine)
    UiAlert.__table__.create(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(mod, "get_session_factory", lambda: factory)
    yield factory
    engine.dispose()


@pytest.mark.no_database
async def test_waits_for_terminal_and_finalize_then_syncs(sqlite_factory, tmp_path, monkeypatch):
    monkeypatch.setattr(mod, "CAMS_ROOT", tmp_path)
    folder = tmp_path / "2026.12.25.180000.000000-测试巡检"
    folder.mkdir()
    (folder / "task.json").write_text(
        json.dumps({"taskRunId": "insp-1", "state": "completed", "startedAt": "x"}), encoding="utf-8"
    )
    journal = folder / "cam01"
    journal.mkdir()
    (journal / ".inspection.records").write_text("partial", encoding="utf-8")

    calls: list[dict] = []

    class FakeGateway:
        async def call(self, op, **params):
            calls.append({"op": op, **params})
            return {"id": 9}

    import app.api.deps as deps_mod

    monkeypatch.setattr(deps_mod, "get_cloud_agent_gateway", lambda: FakeGateway())

    async def status_fn(_tid):
        return {"state": "completed"}

    service = mod.SyncAfterInspectionService()
    service.poll_interval_seconds = 0.03
    service.finalize_poll_seconds = 0.03
    service.finalize_wait_max_seconds = 3.0
    service.retry_delays = (0.02, 0.02)

    await service.schedule("insp-1", status_fn=status_fn)
    import asyncio

    # 还有 .inspection.records 残留 → 必须等待收尾，不能立刻触发
    await asyncio.sleep(0.25)
    assert calls == []

    # 模拟收尾完成：写 finishedAt、删 journal
    (folder / "task.json").write_text(
        json.dumps({"taskRunId": "insp-1", "state": "completed", "finishedAt": "y"}), encoding="utf-8"
    )
    (journal / ".inspection.records").unlink()

    for _ in range(50):
        if calls:
            break
        await asyncio.sleep(0.05)

    assert len(calls) == 1
    assert calls[0]["op"] == "request_sync"
    assert calls[0]["source"] == "after_inspection"
    assert calls[0]["task_run_id"] == "insp-1"
    with sqlite_factory() as session:
        assert session.query(ConfigEntry).count() == 0


@pytest.mark.no_database
async def test_start_does_not_pass_flag_to_worker(monkeypatch):
    captured: list[dict] = []

    class FakeWorkerGateway:
        async def call(self, payload):
            captured.append(payload)
            return {"task_run_id": "insp-2", "state": "running"}

    scheduled: list[str] = []

    class FakeSyncService:
        async def schedule(self, task_run_id, *, status_fn=None):
            scheduled.append(task_run_id)

    import app.services.inspection as insp_mod

    monkeypatch.setattr(insp_mod, "get_sync_after_service", lambda: FakeSyncService(), raising=False)
    import app.services.sync_after_inspection as sa_mod

    monkeypatch.setattr(sa_mod, "get_sync_after_service", lambda: FakeSyncService())

    service = InspectionService(FakeWorkerGateway(), SimpleNamespace(configured=False))
    result = await service.start(StartInspectionRequest(taskName="早班", syncAfterFinish=True))
    assert result["syncAfterFinish"] is True
    assert scheduled == ["insp-2"]
    # 发给 worker 的载荷绝不能包含后端的 sync 标志（wire 模型严格校验字段）
    assert "sync_after_finish" not in captured[0]
    assert "syncAfterFinish" not in captured[0]


@pytest.mark.no_database
async def test_control_op_request_sync_and_error_mapping():
    from app.cloud_agent.control import AgentControl

    class FakeAgent:
        async def request_sync(self, source="robot_manual", task_run_id=None):
            if source == "fail":
                raise UploadFailed(ErrorCode.AGENT_OFFLINE, "机器人不在线，无法同步共享目录")
            return {"id": 3, "status": "scanning", "source": source}

    ctl = AgentControl(FakeAgent())
    assert "request_sync" in ctl.ops
    ok_res = await ctl.handle({"op": "request_sync", "source": "robot_manual"})
    assert ok_res["id"] == 3

    with pytest.raises(ControlError) as exc_info:
        await ctl.handle({"op": "request_sync", "source": "fail"})
    assert exc_info.value.code == "agent_offline"
    assert "不在线" in exc_info.value.message


@pytest.mark.no_database
async def test_failed_sync_writes_alert(sqlite_factory, monkeypatch):
    class FailGateway:
        async def call(self, op, **params):
            raise RuntimeError("connection refused")

    import app.api.deps as deps_mod

    monkeypatch.setattr(deps_mod, "get_cloud_agent_gateway", lambda: FailGateway())
    monkeypatch.setattr(mod.SyncAfterInspectionService, "_task_folder_ready", staticmethod(lambda tid: True))

    async def status_fn(_tid):
        return {"state": "completed"}

    service = mod.SyncAfterInspectionService()
    service.poll_interval_seconds = 0.01
    service.retry_delays = (0.01, 0.01)

    await service.schedule("insp-err", status_fn=status_fn)
    import asyncio

    for _ in range(80):
        with sqlite_factory() as session:
            alerts = session.scalars(select(UiAlert)).all()
            if alerts:
                break
        await asyncio.sleep(0.03)

    assert len(alerts) == 1
    assert alerts[0].source == "sync_after_inspection"


@pytest.mark.no_database
async def test_pending_key_supports_128_char_task_run_id(sqlite_factory):
    long_tid = "t" * 128
    service = mod.SyncAfterInspectionService()
    assert len(service._pending_key(long_tid)) <= 128
    service._save_pending(long_tid)
    assert service._list_pending() == [long_tid]
    service._clear_pending(long_tid)
    assert service._list_pending() == []


@pytest.mark.no_database
async def test_uploader_request_sync_wraps_network_error():
    import httpx
    from app.cloud_agent.uploader import UploadManager

    class BoomClient:
        async def request(self, *args, **kwargs):
            raise httpx.ConnectError("connection refused")

    mgr = object.__new__(UploadManager)
    mgr._client = BoomClient()
    with pytest.raises(UploadFailed):
        await mgr.request_sync(source="robot_manual")


@pytest.mark.no_database
async def test_pending_key_supports_128_char_task_run_id(sqlite_factory):
    long_tid = "t" * 128
    service = mod.SyncAfterInspectionService()
    assert len(service._pending_key(long_tid)) <= 128
    service._save_pending(long_tid)
    assert service._list_pending() == [long_tid]
    service._clear_pending(long_tid)
    assert service._list_pending() == []


@pytest.mark.no_database
async def test_uploader_request_sync_wraps_network_error():
    import httpx
    from app.cloud_agent.uploader import UploadManager

    class BoomClient:
        async def request(self, *args, **kwargs):
            raise httpx.ConnectError("connection refused")

    mgr = object.__new__(UploadManager)
    mgr._client = BoomClient()
    with pytest.raises(UploadFailed):
        await mgr.request_sync(source="robot_manual")
