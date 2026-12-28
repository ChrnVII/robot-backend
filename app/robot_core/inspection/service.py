from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from app.robot_core.common import new_id
from app.robot_core.common.config import PlatformConfig
from app.robot_core.storage.runs import InspectionRunStore
from app.common.models import capability_profile, default_capability
from app.common.json_safe import json_safe
from .selection import camera_config, detection_cameras
from . import records
from .paths import camera_journal_path, camera_records_path, data_root, task_directory

logger = logging.getLogger(__name__)


class InspectionService:
    """Controls one realtime inspection run and exposes its persisted evidence."""

    TERMINAL_STATES = {"completed", "stopped", "failed"}
    PIPELINES = {"inference", "passthrough", "frames"}

    def __init__(self, config: PlatformConfig, run_function: Callable[..., Any],
                 run_store: InspectionRunStore | None = None) -> None:
        self.config = config
        self.output_root = data_root(config) / "inspection-state"
        self.output_root.mkdir(parents=True, exist_ok=True)
        self._run_function = run_function
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_event: threading.Event | None = None
        self._active: dict[str, Any] | None = None
        self._camera_errors: dict[str, dict[str, str]] = {}
        self._run_store = run_store
        self._last_write = 0.0
        self._persisted_state = None

    def recover(self) -> None:
        # Adopt old file-based runs and expose interrupted tasks using an existing state.
        for path in self.output_root.glob("*/status.json"):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError("checkpoint must be an object")
                self._validate_id(str(value.get("task_run_id", "")), "task_run_id")
            except (OSError, ValueError, TypeError):
                logger.warning("ignoring invalid inspection checkpoint: %s", path, exc_info=True)
                continue
            task_run_id = value.get("task_run_id")
            if not task_run_id:
                continue
            if value.get("state") not in self.TERMINAL_STATES:
                value.update(state="failed", error="inspection worker restarted before task completion")
            self._write_status(value, force=True)
        if self._run_store is not None:
            self._run_store.recover()

    def close(self, timeout: float = 30.0) -> None:
        with self._lock:
            thread, stop = self._thread, self._stop_event
            if stop is not None:
                stop.set()
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                raise RuntimeError("inspection thread did not stop before shutdown deadline")

    def start(self, request: Mapping[str, Any]) -> dict[str, Any]:
        mode = str(request.get("mode", "single"))
        if mode not in {"single", "four", "eight", "custom"}:
            raise ValueError("mode must be single, four, eight, or custom")
        camera_ids = tuple(str(value) for value in request.get("camera_ids", ()))
        expected_count = {"single": 1, "four": 4, "eight": 8}.get(mode)
        if camera_ids:
            if not 1 <= len(camera_ids) <= 8:
                raise ValueError("camera_ids must contain between 1 and 8 cameras")
            if len(set(camera_ids)) != len(camera_ids):
                raise ValueError("camera_ids must not contain duplicates")
            # An explicit selection is authoritative. This makes it possible
            # to run any subset (for example cameras 2, 5 and 8) while keeping
            # single/four/eight requests backward compatible. ``mode`` is
            # retained as the caller's layout/capacity hint in the status.
        elif mode == "custom":
            raise ValueError("mode=custom requires camera_ids")
        elif expected_count is None:
            raise ValueError("mode must be single, four, eight, or custom")
        for camera_id in camera_ids:
            self._validate_id(camera_id, "camera_id")
        camera_count = len(camera_ids) or int(expected_count or 0)
        duration_seconds = max(0.0, float(request.get("duration_seconds", 0.0)))
        task_name = str(request.get("task_name") or "巡检").strip()
        if not task_name or len(task_name) > 80:
            raise ValueError("task_name must contain 1 to 80 characters")
        pipeline = str(request.get("pipeline", "inference"))
        if pipeline not in self.PIPELINES:
            raise ValueError("pipeline must be inference, passthrough or frames")
        # 只录像的任务默认不解码；打开 live_frames 才出帧图（非安全上下文的兜底预览）。
        live_frames = bool(request.get("live_frames", False))
        capability = request.get("capability")
        if capability is not None:
            capability = str(capability).strip()
            if (not capability or len(capability) > 64
                    or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
                           for char in capability)):
                raise ValueError("invalid capability")
        if pipeline != "passthrough":
            values = self.config.values
            profile = capability_profile(values, capability or default_capability(values))
            if profile and profile.get("saveStrategy") == "group":
                detection_cameras(profile, pipeline, camera_config(self.config, mode, camera_ids))
        task_run_id = str(request.get("task_run_id") or new_id("inspection"))
        self._validate_id(task_run_id, "task_run_id")
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("an inspection task is already running")
            if (self.output_root / task_run_id).exists():
                raise ValueError("task_run_id already exists")
            if self._run_store and self._run_store.status(task_run_id) is not None:
                raise ValueError("task_run_id already exists")
            self._stop_event = threading.Event()
            output_dir = task_directory(self.config, task_name, task_run_id)
            output_dir.mkdir(parents=True, exist_ok=False)
            self._active = {
                "task_run_id": task_run_id,
                "task_name": task_name,
                "output_dir": str(output_dir),
                "mode": mode,
                "pipeline": pipeline,
                "liveFrames": live_frames,
                "capability": capability,
                "state": "starting",
                "processed": 0,
                "positive": 0,
                "camera_ids": list(camera_ids),
                "camera_count": camera_count,
            }
            try:
                self._write_status(self._active, force=True)
            except Exception:
                self._active = None
                self._stop_event = None
                raise
            self._thread = threading.Thread(
                target=self._run,
                args=(task_run_id, mode, pipeline, duration_seconds, camera_ids, capability, live_frames),
                daemon=True,
                name=f"inspection-{task_run_id}",
            )
            self._thread.start()
            return dict(self._active)

    def stop(self, task_run_id: str) -> dict[str, Any]:
        self._validate_id(task_run_id, "task_run_id")
        with self._lock:
            if self._active is None or self._active.get("task_run_id") != task_run_id:
                status = self.status(task_run_id)
                if status.get("state") in self.TERMINAL_STATES | {"stopping"}:
                    return status
                # The worker can finish between two clicks. If its active
                # handle is already gone but a checkpoint remains, close the
                # orphaned task and make repeated stop requests idempotent.
                status = dict(status)
                status["state"] = "stopped"
                status.setdefault("error", "inspection worker is no longer active")
                self._write_status(status, force=True)
                return status
            if self._active.get("state") in self.TERMINAL_STATES:
                return dict(self._active)
            if self._stop_event is not None:
                self._stop_event.set()
            self._active["state"] = "stopping"
            self._write_status(self._active)
            return dict(self._active)

    def status(self, task_run_id: str | None = None) -> dict[str, Any]:
        if task_run_id:
            self._validate_id(task_run_id, "task_run_id")
        with self._lock:
            if self._active is not None and (
                task_run_id is None or self._active.get("task_run_id") == task_run_id
            ):
                return dict(self._active)
        if task_run_id is None:
            return {"state": "idle"}
        if self._run_store is not None:
            stored = self._run_store.status(task_run_id)
            if stored is not None:
                return stored
        task_root = self.output_root / task_run_id
        for name in ("summary.json", "status.json"):
            path = task_root / name
            if path.is_file():
                return dict(json.loads(path.read_text(encoding="utf-8")))
        raise KeyError("inspection task not found")

    def detections(self, task_run_id: str, *, offset: int = 0, limit: int = 50,
                   camera_id: str | None = None) -> dict[str, Any]:
        """分页读取检测记录。

        每个摄像头一个子目录，记录按 camera_id 分开存。运行中的记录只存在于 journal
        （JSON Lines），收尾后合并进该路的 ``inspection.json``；两者都走流式解析，
        内存占用只与单条记录有关。指定 ``camera_id`` 只读该路；不指定则按相机顺序
        把所有路拼起来统一分页。
        """
        self._validate_id(task_run_id, "task_run_id")
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 200))
        status = self.status(task_run_id)
        directory = Path(status["output_dir"])
        if camera_id:
            self._validate_id(camera_id, "camera_id")
            path = self._records_path(directory, camera_id)
            items, total = records.page(path, offset, limit)
            return {"items": items, "cameraId": camera_id, "offset": offset,
                    "limit": limit, "total": total}
        items: list[dict[str, Any]] = []
        remaining = limit
        total = 0
        for key in self._camera_ids(directory, status):
            path = self._records_path(directory, key)
            if not path.is_file():
                continue
            camera_total = records.count(path)
            start = max(0, offset - total)
            if start < camera_total and remaining > 0:
                page, _ = records.page(path, start, min(remaining, camera_total - start))
                items.extend(page)
                remaining -= len(page)
            total += camera_total
        return {"items": items, "offset": offset, "limit": limit, "total": total}

    @staticmethod
    def _records_path(directory: Path, camera_id: str) -> Path:
        journal = camera_journal_path(directory, camera_id)
        return journal if journal.is_file() else camera_records_path(directory, camera_id)

    @staticmethod
    def _camera_ids(directory: Path, status: Mapping[str, Any]) -> list[str]:
        known = [str(item) for item in (status.get("camera_ids") or [])]
        if known:
            return known
        # 恢复/旧检查点可能没有 camera_ids：直接看磁盘上有哪些相机目录。
        found = []
        for path in directory.iterdir() if directory.is_dir() else ():
            if path.is_dir() and (camera_records_path(directory, path.name).is_file()
                                  or camera_journal_path(directory, path.name).is_file()):
                found.append(path.name)
        return sorted(found)

    def health(self):
        return {"state": "ok", "active": self.status()}

    def _run(
        self, task_run_id: str, mode: str, pipeline: str, duration_seconds: float,
        camera_ids: tuple[str, ...], capability: str | None = None, live_frames: bool = False,
    ) -> None:
        try:
            result = self._run_function(
                self.config,
                mode=mode,
                pipeline=pipeline,
                capability=capability,
                task_run_id=task_run_id,
                duration_seconds=duration_seconds,
                headless=True,
                stop_event=self._stop_event,
                status_callback=lambda value: self._update(task_run_id, mode, value),
                camera_ids=camera_ids or None,
                output_directory=self._active["output_dir"],
                task_name=self._active["task_name"],
                live_frames=live_frames,
            )
            if isinstance(result, Mapping):
                self._update(task_run_id, mode, result)
            with self._lock:
                if self._active is not None and self._active.get("state") not in self.TERMINAL_STATES:
                    self._update(task_run_id, mode, {"state": "completed"})
        except Exception as error:
            try:
                self._update(task_run_id, mode, {
                    "state": "failed", "error": str(error),
                    "camera_errors": dict(self._camera_errors.get(task_run_id, {})),
                })
            except Exception:
                logger.exception("inspection failed; checkpoint retained for recovery: %s", task_run_id)
        finally:
            with self._lock:
                self._camera_errors.pop(task_run_id, None)
                if self._active is not None and self._active.get("task_run_id") == task_run_id:
                    self._active = None
                    self._stop_event = None
                if self._thread is threading.current_thread():
                    self._thread = None

    def _update(self, task_run_id: str, mode: str, values: Mapping[str, Any]) -> None:
        with self._lock:
            current = dict(self._active or {})
            if current and current.get("task_run_id") != task_run_id:
                return
            current.update(values)
            if self._stop_event is not None and self._stop_event.is_set() and current.get("state") == "running":
                current["state"] = "stopping"
            if "camera_errors" in values:
                self._camera_errors[task_run_id] = dict(values.get("camera_errors") or {})
            current["task_run_id"] = task_run_id
            current["mode"] = mode
            self._active = current
            self._write_status(current)

    def _write_status(self, status: Mapping[str, Any], *, force: bool = False) -> None:
        state = status.get("state")
        if not force and state == self._persisted_state and time.monotonic() - self._last_write < 0.5:
            return
        task_run_id = str(status["task_run_id"])
        task_root = self.output_root / task_run_id
        task_root.mkdir(parents=True, exist_ok=True)
        temporary = task_root / ".status.json.tmp"
        temporary.write_text(json.dumps(json_safe(status), ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(task_root / "status.json")
        # Keep a recovery checkpoint even when the database write fails. The
        # task fails visibly and restart replays this checkpoint before DB-only runs.
        if self._run_store is not None:
            self._run_store.save(status)
        self._last_write = time.monotonic()
        self._persisted_state = state

    @staticmethod
    def _validate_id(value: str, name: str) -> None:
        if not value or len(value) > 128 or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for char in value):
            raise ValueError(f"invalid {name}")
