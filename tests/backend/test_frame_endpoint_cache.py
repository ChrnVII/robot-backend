"""帧接口任务目录缓存：连续请求只解析一次，目录被删后重新解析并 404。"""
from __future__ import annotations

import asyncio

import pytest

from app.api.endpoints import inspection as endpoint
from app.common.exceptions import AppError

pytestmark = pytest.mark.no_database


def test_task_directory_cached_until_directory_removed(monkeypatch, tmp_path):
    repo_root = tmp_path / "repo"
    fake_file = repo_root / "app" / "api" / "endpoints" / "inspection.py"
    fake_file.parent.mkdir(parents=True)
    fake_file.write_text("", encoding="utf-8")
    task_dir = repo_root / "data" / "cams" / "2026.12.27-100000-死鸡"
    task_dir.mkdir(parents=True)

    monkeypatch.setattr(endpoint, "__file__", str(fake_file))
    monkeypatch.setattr(endpoint, "_TASK_DIR_CACHE", {})

    calls: list[str] = []

    class FakeInspection:
        async def status(self, task_run_id: str):
            calls.append(task_run_id)
            return {"outputDir": str(task_dir)}

    inspection = FakeInspection()
    first = asyncio.run(endpoint._task_directory(inspection, "task-run-1"))
    second = asyncio.run(endpoint._task_directory(inspection, "task-run-1"))
    assert first == task_dir.resolve()
    assert second == first
    assert calls == ["task-run-1"], "缓存命中时不应再走 inspection.status IPC"

    # 目录消失后缓存失效，重新解析仍拿不到目录 → 404 NOT_FOUND
    task_dir.rmdir()
    with pytest.raises(AppError) as error:
        asyncio.run(endpoint._task_directory(inspection, "task-run-1"))
    assert error.value.status_code == 404
    assert calls == ["task-run-1", "task-run-1"]
