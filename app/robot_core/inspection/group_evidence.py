"""成组保存（死鸡双视角模型）：任意阳性触发一组，组内两路 + cam05 编号图。

与 ``FrameEvidenceWriter``（逐路、变化触发）不同：
- 不看目标数变化，只看“当前帧有没有超过阈值的检测”（按 ``trigger_classes`` 与
  ``trusted_trigger_cameras`` 过滤）；
- 一条事件一个目录：``events/<时间>_<触发相机>/``，内含 ``event.json`` 与 3–4 张带框图；
- 同时维护 ``events/index.json`` 与 ``task.json``；
- 支持同帧多相机命中取并集；配对的另一路/编号图用最近快照（≤ ``max_snapshot_age`` 秒）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from app.robot_core.common import new_id, utc_now

from .frames import _encode, _write_atomic, annotate
from .paths import event_directory, event_index_path, events_directory, live_frame_path

logger = logging.getLogger(__name__)

TZ = ZoneInfo("Asia/Shanghai")


@dataclass
class GroupSaveSettings:
    live_fps: float = 2.0
    jpeg_quality: int = 85
    #: 同一相机连续多少帧都有目标才算一次触发（防单帧抖动刷事件）。
    debounce_frames: int = 2
    #: 同一相机两次触发之间的冷却（秒）。
    cooldown_seconds: float = 5.0
    #: 组内其它相机最新快照可接受的最大时间差（秒）。
    max_snapshot_age: float = 2.5
    max_daily_images: int = 20000
    min_free_mb: int = 500


def _num(section: Mapping[str, Any], key: str, default, *, minimum: float, maximum: float,
         integer: bool = False):
    value = section.get(key, default)
    if isinstance(value, bool):
        raise ValueError(f"inspection.frames.{key} must be a number")
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"inspection.frames.{key} must be a number") from None
    if not minimum <= parsed <= maximum:
        raise ValueError(f"inspection.frames.{key} must be between {minimum} and {maximum}")
    if integer and parsed != int(parsed):
        raise ValueError(f"inspection.frames.{key} must be an integer")
    return int(parsed) if integer else parsed


def group_settings(config_or_section: Any) -> GroupSaveSettings:
    section = config_or_section
    if not isinstance(config_or_section, Mapping) and hasattr(config_or_section, "values"):
        section = (config_or_section.values.get("inspection") or {}).get("frames") or {}
    if not isinstance(section, Mapping):
        raise ValueError("inspection.frames must be a mapping")
    return GroupSaveSettings(
        live_fps=_num(section, "live_fps", 2.0, minimum=0.2, maximum=15),
        jpeg_quality=_num(section, "jpeg_quality", 85, minimum=40, maximum=100, integer=True),
        debounce_frames=_num(section, "group_debounce_frames", 2, minimum=1, maximum=30, integer=True),
        cooldown_seconds=_num(section, "group_cooldown_seconds", 5.0, minimum=0, maximum=3600),
        max_snapshot_age=_num(section, "group_max_snapshot_age", 2.5, minimum=0.1, maximum=30),
        max_daily_images=_num(section, "max_daily_images", 20000, minimum=1, maximum=2_000_000, integer=True),
        min_free_mb=_num(section, "min_free_mb", 500, minimum=0, maximum=1_000_000, integer=True),
    )


@dataclass
class _Snapshot:
    image: Any
    detections: list[dict[str, Any]]
    result: dict[str, Any]
    frame_id: int
    at: float


@dataclass
class _CameraState:
    streak: int = 0
    cooldown_until: float = 0.0
    last_live: float = float("-inf")
    images_saved: int = 0


class GroupEvidenceWriter:
    """一个任务一个实例，线程内使用。"""

    def __init__(
        self,
        directory,
        camera_ids: Sequence[str],
        settings: GroupSaveSettings,
        *,
        group_rules: Mapping[str, Sequence[str]] | None = None,
        trigger_classes: Sequence[str] | None = None,
        trusted_cameras: Sequence[str] | None = None,
        task_run_id: str = "",
        robot_id: str = "",
        capability: str = "",
        persist: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.root = Path(directory)
        self.camera_ids = [str(item) for item in camera_ids]
        self.settings = settings
        self.group_rules = {str(key): [str(cam) for cam in value]
                            for key, value in dict(group_rules or {}).items()}
        self.trigger_classes = {str(item) for item in (trigger_classes or [])}
        self.trusted_cameras = {str(item) for item in (trusted_cameras or [])}
        self.task_run_id = task_run_id
        self.robot_id = robot_id
        self.capability = capability
        self._persist = persist
        self._clock = clock
        self._states = {key: _CameraState() for key in self.camera_ids}
        self._latest: dict[str, _Snapshot] = {}
        self._images_saved = 0
        self._images_skipped = 0
        self._events_saved = 0
        self._register_errors = 0
        self._quota_exceeded = False
        self._day = date.today()
        self._saved_today = 0
        self._free_checked = 0.0
        self._free_mb = float("inf")
        self._lock = threading.Lock()
        self._event_seq = 0

    # ------------------------------ 对外 ------------------------------ #

    def write_live(self, camera_id: str, image, result: Mapping[str, Any] | None = None) -> None:
        state = self._states.get(camera_id)
        if state is None:
            return
        now = self._clock()
        if now - state.last_live < 1.0 / max(0.2, self.settings.live_fps):
            return
        state.last_live = now
        detections = list((result or {}).get("detections") or ())
        payload = _encode(annotate(image, detections), self.settings.jpeg_quality)
        if payload is None:
            return
        try:
            _write_atomic(live_frame_path(self.root, camera_id), payload)
        except OSError as error:
            logger.debug("写入实时帧失败 %s: %s", camera_id, error)

    def observe(self, camera_id: str, image, result: Mapping[str, Any], frame_id: int) -> None:
        """记录该路最新一帧（不论有没有目标），供同组事件配对取图。"""
        with self._lock:
            self._latest[str(camera_id)] = _Snapshot(
                image=image,
                detections=list(result.get("detections") or ()),
                result=dict(result),
                frame_id=int(frame_id),
                at=self._clock(),
            )

    def process(self, items: Iterable[tuple[str, Any, Mapping[str, Any], int]]) -> list[str]:
        """一轮处理所有相机结果：更新快照 → 判定触发 → 取并集成组落盘。

        返回本轮新产生的事件 id 列表。
        """
        items = list(items)
        if not items:
            return []
        with self._lock:
            now = self._clock()
            for camera_id, image, result, frame_id in items:
                # 已持锁：直接写快照，不能再调 observe()（非重入锁会死锁）。
                self._latest[str(camera_id)] = _Snapshot(
                    image=image,
                    detections=list(result.get("detections") or ()),
                    result=dict(result),
                    frame_id=int(frame_id),
                    at=now,
                )
            if not self._allowed(now):
                return []
            triggers: list[str] = []
            for camera_id in self.camera_ids:
                state = self._states.get(camera_id)
                if state is None:
                    continue
                snapshot = self._latest.get(camera_id)
                if snapshot is None:
                    continue
                if not self._triggered(camera_id, snapshot):
                    state.streak = 0
                    continue
                state.streak += 1
                if state.streak >= self.settings.debounce_frames and now >= state.cooldown_until:
                    state.cooldown_until = now + self.settings.cooldown_seconds
                    state.streak = 0
                    triggers.append(camera_id)
            if not triggers:
                self._images_skipped += 1
                return []
            return self._save_event(triggers, now)

    def close(self) -> None:
        for camera_id in self.camera_ids:
            path = live_frame_path(self.root, camera_id)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "imagesSaved": self._images_saved,
            "imagesSkipped": self._images_skipped,
            "imagesQuotaExceeded": self._quota_exceeded,
            "imagesRegisterErrors": self._register_errors,
            "imagesByCamera": {key: value.images_saved for key, value in self._states.items()},
            "eventsSaved": self._events_saved,
            "policy": "group",
        }

    # ------------------------------ 判定 ------------------------------ #

    def _filtered(self, camera_id: str, snapshot: _Snapshot) -> list[dict[str, Any]]:
        if self.trusted_cameras and camera_id not in self.trusted_cameras:
            return []
        detections = snapshot.detections
        if self.trigger_classes:
            detections = [item for item in detections
                          if str(item.get("label") or item.get("class") or "") in self.trigger_classes]
        return list(detections)

    def _triggered(self, camera_id: str, snapshot: _Snapshot) -> bool:
        return bool(self._filtered(camera_id, snapshot))

    def _allowed(self, now: float) -> bool:
        if self._quota_exceeded:
            return False
        today = date.today()
        if today != self._day:
            self._day, self._saved_today = today, 0
            self._quota_exceeded = False
        if self._saved_today >= self.settings.max_daily_images:
            self._quota_exceeded = True
            logger.warning("结果图已达每日上限 %d 张，暂停存图", self.settings.max_daily_images)
            return False
        if now - self._free_checked >= 60:
            self._free_checked = now
            try:
                self._free_mb = shutil.disk_usage(self.root).free / (1024 * 1024)
            except OSError:
                self._free_mb = float("inf")
        if self._free_mb < self.settings.min_free_mb:
            self._quota_exceeded = True
            logger.warning("磁盘剩余 %.0f MB，低于阈值，暂停存图", self._free_mb)
            return False
        return True

    # ------------------------------ 落盘 ------------------------------ #

    def _save_event(self, triggers: list[str], now: float) -> list[str]:
        saved_cameras: list[str] = []
        for camera_id in triggers:
            for item in self.group_rules.get(camera_id) or [camera_id]:
                if item not in saved_cameras:
                    saved_cameras.append(item)
        quality = self.settings.jpeg_quality
        moment = datetime.now(TZ)
        self._event_seq += 1
        event_id = f"{moment.strftime('%Y%m%d-%H%M%S')}_{'+'.join(triggers)}"
        events_root = events_directory(self.root)
        events_root.mkdir(parents=True, exist_ok=True)
        temporary = events_root / f".tmp-{event_id}"
        final = event_directory(self.root, event_id)
        if final.exists() or temporary.exists():
            event_id = f"{event_id}_{self._event_seq}"
            temporary = events_root / f".tmp-{event_id}"
            final = event_directory(self.root, event_id)
        temporary.mkdir(parents=True, exist_ok=True)

        saved_images: dict[str, str] = {}
        saved_detections: dict[str, list[dict[str, Any]]] = {}
        missing: dict[str, str] = {}
        frame_ids: dict[str, int] = {}
        saved_snapshots: dict[str, _Snapshot] = {}
        try:
            for camera_id in saved_cameras:
                snapshot = self._latest.get(camera_id)
                if snapshot is None:
                    missing[camera_id] = "no_frame"
                    continue
                if now - snapshot.at > self.settings.max_snapshot_age:
                    missing[camera_id] = "frame_too_old"
                    continue
                saved_snapshots[camera_id] = snapshot
            # 触发相机必须是本轮/最近的有效帧
            for camera_id in triggers:
                if camera_id not in saved_snapshots and camera_id not in missing:
                    missing[camera_id] = "no_frame"
            for camera_id in saved_cameras:
                snapshot = saved_snapshots.get(camera_id)
                if snapshot is None:
                    continue
                annotated = annotate(snapshot.image, snapshot.detections)
                payload = _encode(annotated, quality)
                if payload is None:
                    missing[camera_id] = "encode_failed"
                    continue
                filename = f"{camera_id}_result.jpg"
                try:
                    _write_atomic(temporary / filename, payload)
                except OSError as error:
                    logger.warning("事件图写入失败 %s/%s: %s", event_id, filename, error)
                    missing[camera_id] = "write_failed"
                    continue
                saved_images[camera_id] = filename
                saved_detections[camera_id] = snapshot.detections
                frame_ids[camera_id] = snapshot.frame_id
                state = self._states.get(camera_id)
                if state is not None:
                    state.images_saved += 1
                self._images_saved += 1
                self._saved_today += 1
                if self._persist is not None:
                    self._register(camera_id, temporary / filename, payload, snapshot, event_id)

            event_payload = {
                "eventId": event_id,
                "time": moment.isoformat(timespec="seconds"),
                "triggerCameras": list(triggers),
                "savedCameras": saved_cameras,
                "missingCameras": missing,
                "images": saved_images,
                "detections": saved_detections,
                "frameIds": frame_ids,
                "cageNumber": None,
                "cageNumberSource": None,
                "taskRunId": self.task_run_id,
                "capability": self.capability,
            }
            (temporary / "event.json").write_text(
                json.dumps(event_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.rename(final)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise

        self._events_saved += 1
        self._append_index(event_payload)
        return [event_id]

    def _append_index(self, event_payload: Mapping[str, Any]) -> None:
        path = event_index_path(self.root)
        current: list[dict[str, Any]] = []
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    current = loaded
            except (OSError, ValueError):
                current = []
        current.append({
            "eventId": event_payload["eventId"],
            "time": event_payload["time"],
            "triggerCameras": event_payload["triggerCameras"],
            "savedCameras": event_payload["savedCameras"],
            "missingCameras": event_payload["missingCameras"],
            "images": event_payload["images"],
            "cageNumber": event_payload.get("cageNumber"),
        })
        _write_atomic(path, json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8"))

    def _register(self, camera_id: str, target: Path, payload: bytes, snapshot: _Snapshot,
                  event_id: str) -> None:
        try:
            captured = utc_now()
            asset = {
                "asset_id": new_id("asset"),
                "robot_id": self.robot_id,
                "task_run_id": self.task_run_id,
                "waypoint_id": event_id,
                "device_id": camera_id,
                "media_type": "image",
                "uri": target.resolve().as_uri(),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "size_bytes": len(payload),
                "mime_type": "image/jpeg",
                "quality_state": "valid",
                "captured_at": captured,
                "created_at": captured,
                "cage_id": None,
            }
            inference = {
                "request_id": f"{self.task_run_id}:{camera_id}:{snapshot.frame_id}",
                "trace_id": new_id("trace"),
                "capability": self.capability or "unknown",
                "model_version": snapshot.result.get("model_version") or "unknown",
                "model_sha256": snapshot.result.get("model_sha256"),
                "status": "ok",
                "result": {key: value for key, value in snapshot.result.items() if key != "detections"},
                "camera_id": camera_id,
                "frame_id": int(snapshot.frame_id),
                "started_at": captured,
                "finished_at": captured,
            }
            self._persist(original_asset=asset, result_asset=None, inference=inference,
                          detections=[dict(item) for item in snapshot.detections])
        except Exception as error:  # 入库失败不能中断检测
            self._register_errors += 1
            if self._register_errors <= 3:
                logger.warning("事件图入库失败 %s/%s: %s", event_id, camera_id, error)
