"""检测专用的结果图落盘：判定哪些帧值得存、画框、写 JPEG、按需入库。

与录像模式的分工：

- ``pipeline=inference`` / ``passthrough``：主码流转封装 MKV，图片不在这里；
- ``pipeline=frames``：不录像，只把「值得留的帧」画框后存成 JPEG。

为什么需要"值得留"的判定：8 路每秒都在出结果，每帧都存一天约 69 万张（≈83 GB）。
默认 ``event`` 档只在**目标数变化**时存（出现 / 显著增减 / 消失），数量稳定期间一张不存；
``interval`` 是定时兜底（默认 10 s）；``all`` 只用于短时调试。

判定要防抖：框抖动会让目标数 3→4→3 反复横跳，连续两帧结论一致且变化幅度够大才算数。
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

import cv2

from app.robot_core.common import new_id, utc_now

from .paths import camera_directory, live_frame_path

logger = logging.getLogger(__name__)

POLICIES = {"event", "interval", "all"}

#: 结果图上的框颜色（BGR，对应界面里的 #4ade80）。
_BOX_COLOR = (128, 222, 74)


@dataclass
class FrameSaveSettings:
    policy: str = "event"
    interval_seconds: float = 10.0
    event_interval_seconds: float = 0.0
    interval_register: bool = False
    save_original: bool = False
    jpeg_quality: int = 85
    max_daily_images: int = 20000
    min_streak: int = 2
    min_delta: int = 2
    min_ratio: float = 0.2
    live_fps: float = 2.0
    #: 剩余空间低于这个值就停止存图（MB）。磁盘写满比少存几张更糟。
    min_free_mb: int = 500


def _number(container: Mapping[str, Any], key: str, default, *, minimum: float, maximum: float,
            integer: bool = False) -> float:
    value = container.get(key, default)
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


def frame_settings(config_or_section: Any) -> FrameSaveSettings:
    """从 ``inspection.frames`` 解析配置；缺省值就是生产默认。"""
    section = config_or_section
    # PlatformConfig 有 values；普通 dict 也有 .values 方法，必须先排除 Mapping。
    if not isinstance(config_or_section, Mapping) and hasattr(config_or_section, "values"):
        section = (config_or_section.values.get("inspection") or {}).get("frames") or {}
    if not isinstance(section, Mapping):
        raise ValueError("inspection.frames must be a mapping")
    policy = str(section.get("save_policy", "event")).strip().lower()
    if policy not in POLICIES:
        raise ValueError(f"inspection.frames.save_policy must be one of {sorted(POLICIES)}")
    return FrameSaveSettings(
        policy=policy,
        interval_seconds=_number(section, "interval_seconds", 10.0, minimum=0.2, maximum=3600),
        event_interval_seconds=_number(section, "event_interval_seconds", 0.0, minimum=0, maximum=3600),
        interval_register=bool(section.get("interval_register", False)),
        save_original=bool(section.get("save_original", False)),
        jpeg_quality=_number(section, "jpeg_quality", 85, minimum=40, maximum=100, integer=True),
        max_daily_images=_number(section, "max_daily_images", 20000, minimum=1, maximum=2_000_000, integer=True),
        min_streak=_number(section, "event_min_streak", 2, minimum=1, maximum=30, integer=True),
        min_delta=_number(section, "event_min_delta", 2, minimum=1, maximum=100, integer=True),
        min_ratio=_number(section, "event_min_ratio", 0.2, minimum=0, maximum=1),
        live_fps=_number(section, "live_fps", 2.0, minimum=0.2, maximum=15),
        min_free_mb=_number(section, "min_free_mb", 500, minimum=0, maximum=1_000_000, integer=True),
    )


@dataclass
class _CameraState:
    candidate: int = -1
    streak: int = 0
    saved_count: int = -1
    # 用 -inf 而不是 0：否则 monotonic 时钟起点附近会被误判成"刚存过"。
    last_saved: float = float("-inf")
    last_live: float = float("-inf")
    images_saved: int = 0


def annotate(image, detections: Iterable[Mapping[str, Any]]):
    """在副本上画框；坐标是子码流像素，与图像尺寸一一对应。"""
    canvas = image.copy()
    for box in detections:
        bbox = box.get("bbox_xyxy") or ()
        if len(bbox) != 4:
            continue
        try:
            x1, y1, x2, y2 = (int(round(float(value))) for value in bbox)
            confidence = float(box.get("confidence") or 0)
        except (TypeError, ValueError):
            continue
        cv2.rectangle(canvas, (x1, y1), (x2, y2), _BOX_COLOR, 2)
        label = f"{box.get('label') or ''} {int(round(confidence * 100))}%".strip()
        cv2.putText(canvas, label, (x1, max(14, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.5,
                    _BOX_COLOR, 1, cv2.LINE_AA)
    return canvas


def _encode(image, quality: int) -> bytes | None:
    ok, buffer = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, int(quality)])
    return buffer.tobytes() if ok else None


def _write_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(payload)
    temporary.replace(path)


class FrameEvidenceWriter:
    """一个任务一个实例；线程内使用，不需要额外加锁。"""

    def __init__(self, directory, camera_ids: Sequence[str], settings: FrameSaveSettings, *,
                 task_run_id: str = "", robot_id: str = "", capability: str = "",
                 persist: Callable[..., Any] | None = None, clock: Callable[[], float] = time.monotonic):
        self.root = Path(directory)
        self.camera_ids = [str(item) for item in camera_ids]
        self.settings = settings
        self.task_run_id = task_run_id
        self.robot_id = robot_id
        self.capability = capability
        self._persist = persist
        self._clock = clock
        self._states = {key: _CameraState() for key in self.camera_ids}
        self._saved_total = 0
        self._skipped_total = 0
        self._register_errors = 0
        self._quota_exceeded = False
        self._day = date.today()
        self._saved_today = 0
        self._free_checked = 0.0
        self._free_mb = float("inf")
        self._lock = threading.Lock()

    # ------------------------------ 对外 ------------------------------ #

    def consider(self, camera_id: str, image, result: Mapping[str, Any], frame_id: int) -> bool:
        """按策略决定这一帧要不要落盘；返回是否真的写了文件。"""
        detections = list(result.get("detections") or ())
        now = self._clock()
        with self._lock:
            state = self._states.get(camera_id)
            if state is None:
                return False
            if not self._allowed(now):
                self._skipped_total += 1
                return False
            if not self._should_save(state, len(detections), now):
                self._skipped_total += 1
                return False
            saved = self._save(camera_id, image, result, detections, frame_id, state, now)
            if not saved:
                self._skipped_total += 1
            return saved

    def write_live(self, camera_id: str, image, result: Mapping[str, Any] | None = None) -> None:
        """给帧墙用的最新一帧：覆盖写同一个文件，不占额外磁盘。"""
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
        except OSError as error:  # 预览写失败不能拖垮检测
            logger.debug("写入实时帧失败 %s: %s", camera_id, error)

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
            "imagesSaved": self._saved_total,
            "imagesSkipped": self._skipped_total,
            "imagesQuotaExceeded": self._quota_exceeded,
            "imagesRegisterErrors": self._register_errors,
            "imagesByCamera": {key: value.images_saved for key, value in self._states.items()},
            "policy": self.settings.policy,
        }

    # ------------------------------ 判定 ------------------------------ #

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

    def _should_save(self, state: _CameraState, count: int, now: float) -> bool:
        policy = self.settings.policy
        if policy == "all":
            return True
        if policy == "interval":
            return now - state.last_saved >= self.settings.interval_seconds

        # event：先防抖，再看变化幅度。
        if count == state.candidate:
            state.streak += 1
        else:
            state.candidate, state.streak = count, 1
        if state.streak < self.settings.min_streak:
            return False
        previous = state.saved_count
        if previous < 0:
            # 第一帧只建立基线：没有"变化"可言，存了也只是空画面。
            state.saved_count = count
            return count > 0
        delta = abs(count - previous)
        ratio = delta / max(previous, 1)
        if count == 0 and previous > 0:
            return True
        if count > 0 and previous == 0:
            return True
        if delta >= self.settings.min_delta or ratio >= self.settings.min_ratio:
            return True
        if self.settings.event_interval_seconds > 0 and count > 0 \
                and now - state.last_saved >= self.settings.event_interval_seconds:
            return True
        return False

    # ------------------------------ 落盘 ------------------------------ #

    def _save(self, camera_id: str, image, result: Mapping[str, Any], detections: list,
              frame_id: int, state: _CameraState, now: float) -> bool:
        quality = self.settings.jpeg_quality
        annotated = annotate(image, detections)
        payload = _encode(annotated, quality)
        if payload is None:
            return False
        directory = camera_directory(self.root, camera_id) / "results"
        name = f"{int(frame_id):08d}_result.jpg"
        target = directory / name
        try:
            _write_atomic(target, payload)
            originals = []
            if self.settings.save_original:
                original = _encode(image, quality)
                if original is not None:
                    original_path = directory / f"{int(frame_id):08d}_original.jpg"
                    _write_atomic(original_path, original)
                    originals.append(original_path)
        except OSError as error:
            logger.warning("结果图写入失败 %s/%s: %s", camera_id, name, error)
            return False

        state.saved_count = len(detections)
        state.last_saved = now
        state.images_saved += 1
        self._saved_total += 1
        self._saved_today += 1
        if self._should_register():
            self._register(camera_id, target, payload, result, detections, frame_id, now)
        return True

    def _should_register(self) -> bool:
        if self._persist is None:
            return False
        # interval 档默认只落盘：一天 6.9 万行会把媒体库与云端同步拖慢。
        return self.settings.policy == "event" or self.settings.interval_register

    def _register(self, camera_id: str, target: Path, payload: bytes, result: Mapping[str, Any],
                  detections: list, frame_id: int, now: float) -> None:
        try:
            captured = utc_now()
            asset = {
                "asset_id": new_id("asset"),
                "robot_id": self.robot_id,
                "task_run_id": self.task_run_id,
                "waypoint_id": "",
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
                "request_id": f"{self.task_run_id}:{camera_id}:{int(frame_id)}",
                "trace_id": new_id("trace"),
                "capability": self.capability or "unknown",
                "model_version": result.get("model_version") or "unknown",
                "model_sha256": result.get("model_sha256"),
                "status": "ok",
                "result": {key: value for key, value in result.items() if key != "detections"},
                "camera_id": camera_id,
                "frame_id": int(frame_id),
                "started_at": captured,
                "finished_at": captured,
            }
            # 只存结果图时 asset_id 指向它本身：inference_runs.asset_id 非空且被视图 INNER JOIN，
            # 而同一个 asset_id 既当 original 又当 result 会主键冲突，所以 result 传 None。
            self._persist(original_asset=asset, result_asset=None, inference=inference,
                          detections=[dict(item) for item in detections])
        except Exception as error:  # 入库失败不能中断检测
            self._register_errors += 1
            if self._register_errors <= 3:
                logger.warning("结果图入库失败 %s/%s: %s", camera_id, frame_id, error)


def draw_or_copy(image, detections: Iterable[Mapping[str, Any]]):
    """没有检测框时返回原图，避免无意义的整帧拷贝。"""
    items = list(detections)
    return annotate(image, items) if items else image
