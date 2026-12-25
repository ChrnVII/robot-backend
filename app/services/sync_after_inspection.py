"""巡检「结束后立即同步」：跟踪本地巡检终态，确认收尾落盘后请求平台全量同步。

设计要点：
- 不侵入 inspection-worker 与本地 IPC 契约：StartInspectionRequest.syncAfterFinish
  只在本后端消费，状态查询复用 InspectionService.status（IPC）。
- 挂起标记落 ui_config（后端自有表），进程重启后由 lifespan 恢复继续跟踪；关闭时取消协程
  但保留标记，不丢“答应过要同步”的任务。
- 终态后等 task.json 出现 finishedAt 且无 .inspection.records 临时日志文件（表示合并与封盘完成）
  再请求同步；超时兜底触发，绝不因目录异常静默漏传。
- 平台同步仍由平台拉取（走现有取件队列）；本模块只负责发一次带设备凭据的同步请求。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from uuid import uuid4

from app.common.clock import utc_now_iso
from app.db.database import get_session_factory
from app.db.models import ConfigEntry, UiAlert

logger = logging.getLogger(__name__)

StatusFn = Callable[[str], Awaitable[dict[str, Any]]]

TERMINAL_STATES = {"completed", "stopped", "failed"}
SYNC_KEY_PREFIX = "sync_after:"
CAMS_ROOT = Path(__file__).resolve().parents[2] / "data" / "cams"


class SyncAfterInspectionService:
    def __init__(self) -> None:
        self.poll_interval_seconds = 2.0
        self.finalize_wait_max_seconds = 60.0
        self.finalize_poll_seconds = 1.0
        self.retry_delays = (5.0, 15.0, 30.0, 60.0, 120.0)
        self.max_track_seconds = 24 * 3600.0
        self._status_fn: StatusFn | None = None
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._dir_cache: dict[str, Path] = {}

    # ---------------- 对外接口 ----------------

    async def schedule(self, task_run_id: str, *, status_fn: StatusFn | None = None) -> None:
        task_run_id = str(task_run_id or "").strip()
        if not task_run_id:
            return
        if status_fn is not None:
            self._status_fn = status_fn
        await asyncio.to_thread(self._save_pending, task_run_id)
        self._ensure_task(task_run_id)

    async def resume_pending(self, *, status_fn: StatusFn | None = None) -> int:
        if status_fn is not None:
            self._status_fn = status_fn
        pending = await asyncio.to_thread(self._list_pending)
        for task_run_id in pending:
            self._ensure_task(task_run_id)
        return len(pending)

    async def shutdown(self) -> None:
        tasks = [t for t in self._tasks.values() if not t.done()]
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ---------------- 后台跟踪 ----------------

    def _ensure_task(self, task_run_id: str) -> None:
        current = self._tasks.get(task_run_id)
        if current is not None and not current.done():
            return
        self._tasks[task_run_id] = asyncio.create_task(
            self._watch(task_run_id), name=f"sync-after-{task_run_id}"
        )

    async def _default_status(self, task_run_id: str) -> dict[str, Any]:
        from app.api.deps import get_inspection_service

        return await get_inspection_service().status(task_run_id)

    async def _watch(self, task_run_id: str) -> None:
        started = time.monotonic()
        status_fn = self._status_fn or self._default_status
        try:
            # 1. 等任务进入终态
            while True:
                if time.monotonic() - started > self.max_track_seconds:
                    logger.warning("sync-after watch timed out: %s", task_run_id)
                    await asyncio.to_thread(self._clear_pending, task_run_id)
                    return
                try:
                    status = await status_fn(task_run_id)
                    state = str((status or {}).get("state") or "")
                except Exception as error:  # noqa: BLE001 - 偶发 IPC 抖动继续等
                    logger.info("sync-after status query failed (%s): %s", task_run_id, error)
                    state = ""
                if state in TERMINAL_STATES:
                    break
                await asyncio.sleep(self.poll_interval_seconds)

            # 2. 等收尾文件落盘（task.json finishedAt + 无 journal 残留）
            finalize_deadline = time.monotonic() + self.finalize_wait_max_seconds
            while time.monotonic() < finalize_deadline:
                if await asyncio.to_thread(self._task_folder_ready, task_run_id):
                    break
                await asyncio.sleep(self.finalize_poll_seconds)

            # 3. 请求平台同步（失败按退避重试）
            last_error: Any = None
            delays = (0.0, *self.retry_delays)
            for delay in delays:
                if delay:
                    await asyncio.sleep(delay)
                try:
                    from app.api.deps import get_cloud_agent_gateway

                    gateway = get_cloud_agent_gateway()
                    await gateway.call(
                        "request_sync", source="after_inspection", task_run_id=task_run_id
                    )
                    await asyncio.to_thread(self._clear_pending, task_run_id)
                    logger.info("sync-after requested platform sync for %s", task_run_id)
                    return
                except Exception as error:  # noqa: BLE001 - 重试所有可恢复错误
                    last_error = error
                    logger.warning(
                        "sync-after request failed (%s): %s", task_run_id, error
                    )

            await asyncio.to_thread(self._clear_pending, task_run_id)
            await asyncio.to_thread(
                self._write_alert, task_run_id, str(last_error or "请求超时")
            )
        except asyncio.CancelledError:
            # 进程退出/关闭：ui_config 中的挂起记录保留，下次启动 resume_pending 恢复
            raise
        finally:
            self._tasks.pop(task_run_id, None)
            self._dir_cache.pop(task_run_id, None)

    def _task_folder_ready(self, task_run_id: str) -> bool:
        # 找到目录后缓存路径：后续轮询只查该任务目录，避免每秒把历史几千个 task.json 全读一遍
        cached = self._dir_cache.get(task_run_id)
        if cached is not None:
            candidates = [cached]
        elif CAMS_ROOT.is_dir():
            candidates = [p for p in CAMS_ROOT.iterdir() if p.is_dir()]
        else:
            candidates = []
        for directory in candidates:
            manifest_path = directory / "task.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(manifest, dict):
                continue
            if str(manifest.get("taskRunId") or "") != str(task_run_id):
                continue
            self._dir_cache[task_run_id] = directory
            if not manifest.get("finishedAt"):
                return False
            return not list(directory.glob("*/.inspection.records"))
        if cached is not None:
            self._dir_cache.pop(task_run_id, None)
        return False

    # ---------------- 持久化 ----------------

    @staticmethod
    def _pending_key(task_run_id: str) -> str:
        # taskRunId 最长可达 128 字符，ui_config.key 上限也是 128：哈希后固定 43 字符防超长
        digest = hashlib.sha256(task_run_id.encode("utf-8")).hexdigest()[:32]
        return f"{SYNC_KEY_PREFIX}{digest}"

    @classmethod
    def _save_pending(cls, task_run_id: str) -> None:
        factory = get_session_factory()
        with factory() as session:
            key = cls._pending_key(task_run_id)
            row = session.get(ConfigEntry, key)
            if row is None:
                row = ConfigEntry(key=key, value={})
                session.add(row)
            row.value = {"task_run_id": task_run_id, "queued_at": utc_now_iso()}
            session.commit()

    @classmethod
    def _clear_pending(cls, task_run_id: str) -> None:
        factory = get_session_factory()
        with factory() as session:
            row = session.get(ConfigEntry, cls._pending_key(task_run_id))
            if row is not None:
                session.delete(row)
                session.commit()

    @staticmethod
    def _list_pending() -> list[str]:
        factory = get_session_factory()
        with factory() as session:
            from sqlalchemy import select

            rows = session.scalars(
                select(ConfigEntry).where(ConfigEntry.key.like(f"{SYNC_KEY_PREFIX}%"))
            ).all()
            result = []
            for row in rows:
                value = row.value if isinstance(row.value, dict) else {}
                tid = str(value.get("task_run_id") or "")
                if tid:
                    result.append(tid)
            return result

    @staticmethod
    def _write_alert(task_run_id: str, last_error: str) -> None:
        factory = get_session_factory()
        with factory() as session:
            session.add(
                UiAlert(
                    alert_id=f"sync-{uuid4().hex[:12]}",
                    level="warning",
                    status="open",
                    message="巡检结束自动同步未成功（云端多次未响应），网络恢复后可在「云端接入」手动同步。",
                    source="sync_after_inspection",
                    payload={"taskRunId": task_run_id, "error": last_error[:500]},
                    created_at=utc_now_iso(),
                    updated_at=utc_now_iso(),
                )
            )
            session.commit()


_service: SyncAfterInspectionService | None = None


def get_sync_after_service() -> SyncAfterInspectionService:
    global _service
    if _service is None:
        _service = SyncAfterInspectionService()
    return _service
