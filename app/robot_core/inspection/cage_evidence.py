"""下视角死鸡巡检成组取证：笼号居中门控 + 同层同笼合并。

与 ``GroupEvidenceWriter`` 的区别：
- 只在 cam05 笼号居中时由引擎送入命中（命中判定在引擎里做）；
- 同层同笼的连续命中按 ``merge_gap_seconds``（默认 7.36 s）合并为一条事件，取置信度最高帧；
- 保存的图：仅触发相机（下视角）画框；同组上视角（偶数 cam）与 cam05 编号图保持原图；
- 事件记录 ``layer`` / ``views``（lower/upper/cage）/ ``cageNumber``，供 PDF 报告排版。
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

from app.robot_core.common import new_id, utc_now

from .frames import _encode, _write_atomic, annotate
from .group_evidence import GroupSaveSettings
from .paths import event_directory, event_index_path, events_directory, live_frame_path

logger = logging.getLogger(__name__)
TZ = ZoneInfo("Asia/Shanghai")

LAYER_LABELS = {"L1": "第1层", "L2": "第2层", "L3": "第3层", "L4": "第4层"}


def layer_of(camera_id: str) -> str:
    """cam01/02→L1，cam03/04→L2，cam05/06→L3，cam07/08→L4。"""
    digits = "".join(ch for ch in str(camera_id) if ch.isdigit())
    number = int(digits) if digits else 0
    return f"L{(number + 1) // 2}" if number >= 1 else "L0"


@dataclass
class _Snapshot:
    image: Any
    frame_id: int
    at: float
    result: dict[str, Any]
    detections: list[dict[str, Any]]


@dataclass
class _Candidate:
    key: tuple
    trigger: str
    layer: str
    cage: int
    reading: dict[str, Any] | None
    detections: list[dict[str, Any]]
    best_score: float
    trigger_snapshot: _Snapshot
    snapshots: dict[str, _Snapshot]
    frame_time: float
    first_hit: float
    last_hit: float
    hits: int
    cage_source: str = "ocr_centered"
    method: str = "单帧识别"
    votes: dict[str, Any] | None = None
    selected_score: float = 0.0
    frames: int = 1
    first: float | None = None
    last: float | None = None
    window: dict[str, Any] | None = None
    chassis: dict[str, Any] | None = None
    cage_id: str | None = None
    chassis_stop: dict[str, Any] | None = None


class CageEvidenceWriter:
    """下视角死鸡任务的成组取证器（线程内使用）。"""

    def __init__(
        self,
        directory,
        camera_ids: Sequence[str],
        settings: GroupSaveSettings,
        *,
        group_rules: Mapping[str, Sequence[str]] | None = None,
        trigger_classes: Sequence[str] | None = None,
        cage_camera: str = "cam05",
        merge_gap_seconds: float = 7.36,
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
        self.cage_camera = str(cage_camera)
        self.merge_gap_seconds = float(merge_gap_seconds)
        self.task_run_id = task_run_id
        self.robot_id = robot_id
        self.capability = capability
        self._persist = persist
        self._clock = clock
        self._latest: dict[str, _Snapshot] = {}
        self._active: dict[tuple[str, int], _Candidate] = {}
        self._images_saved: dict[str, int] = {key: 0 for key in self.camera_ids}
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
        self._live_at: dict[str, float] = {}
        self.layers_seen: set[str] = set()
        self._stop_paths: dict[str, Path] = {}

    # ------------------------------ 预览 ------------------------------ #

    def write_live(self, camera_id: str, image, result: Mapping[str, Any] | None = None) -> None:
        if camera_id not in self.camera_ids:
            return
        now = self._clock()
        if now - self._live_at.get(camera_id, float("-inf")) < 1.0 / max(0.2, self.settings.live_fps):
            return
        self._live_at[camera_id] = now
        detections = list((result or {}).get("detections") or ())
        payload = _encode(annotate(image, detections), self.settings.jpeg_quality)
        if payload is None:
            return
        try:
            _write_atomic(live_frame_path(self.root, camera_id), payload)
        except OSError as error:
            logger.debug("写入实时帧失败 %s: %s", camera_id, error)

    @staticmethod
    def snapshot(image, frame_id: int, at: float,
                 result: Mapping[str, Any] | None = None,
                 detections: Sequence[Mapping[str, Any]] | None = None) -> _Snapshot:
        """构造显式取证快照（十帧窗口在收窗时用环帧组装，不依赖最近的 observe）。"""
        return _Snapshot(image=image, frame_id=int(frame_id), at=float(at),
                         result=dict(result or {}), detections=[dict(item) for item in (detections or ())])

    # ------------------------------ 快照与命中 ------------------------------ #

    def observe(self, camera_id: str, image, result: Mapping[str, Any] | None, frame_id: int,
                at: float | None = None) -> None:
        """记录该路最新一帧（含原图与结果），供同组取证取图。"""
        camera_id = str(camera_id)
        with self._lock:
            self._latest[camera_id] = _Snapshot(
                image=image,
                frame_id=int(frame_id),
                at=self._clock() if at is None else float(at),
                result=dict(result or {}),
                detections=list((result or {}).get("detections") or ()),
            )

    def record_hit(self, trigger: str, detections: Sequence[Mapping[str, Any]],
                   cage_reading: Mapping[str, Any] | None, now: float | None = None, *,
                   snapshots: Mapping[str, _Snapshot] | None = None,
                   cage_source: str | None = None, method: str | None = None,
                   votes: Mapping[str, Any] | None = None,
                   selected_score: float | None = None,
                   window: Mapping[str, Any] | None = None,
                   frame_at: float | None = None,
                   chassis: Mapping[str, Any] | None = None,
                   cage_id: str | None = None,
                   chassis_stop: Mapping[str, Any] | None = None) -> bool:
        """某个下视角相机在窗口内命中了疑似目标。

        ``cage_reading`` 可为 None（多帧读数冲突 → 待核实，cage_source='unverified'）；
        ``snapshots`` 显式给出每组相机在该窗口内的取证帧（不传则沿用最近 observe）。
        """
        trigger = str(trigger)
        detections = [dict(item) for item in detections]
        if not detections:
            return False
        moment = self._clock() if now is None else float(now)
        reading_obj = dict(cage_reading) if cage_reading else None
        number = int((reading_obj or {}).get("number") or 0)
        if number <= 0:
            reading_obj, number = None, 0
        source = str(cage_source or ("ocr_centered" if reading_obj else "unverified"))
        method_name = str(method or ("单帧识别" if reading_obj else "待核实"))
        layer = layer_of(trigger)
        key: tuple = (layer, number if number > 0 else "unverified")
        best_score = max(float(item.get("confidence") or 0) for item in detections)
        stamp = time.time() if frame_at is None else float(frame_at)
        with self._lock:
            if snapshots is not None:
                trigger_snapshot = snapshots.get(trigger)
                if trigger_snapshot is None:
                    return False
                lookup = dict(snapshots)
            else:
                trigger_snapshot = self._latest.get(trigger)
                if trigger_snapshot is None:
                    return False
                lookup = self._latest
            saved_cameras = self.group_rules.get(trigger) or [trigger]
            snaps = {cam: snapshot for cam in saved_cameras
                     if (snapshot := lookup.get(cam)) is not None}
            reading = None
            if reading_obj is not None:
                center = reading_obj.get("centerX", reading_obj.get("center_x", 0))
                reading = {
                    "number": number,
                    "centerX": round(float(center or 0), 4),
                    "score": round(float(reading_obj.get("score") or 0), 4),
                }
            current = self._active.get(key)
            if current is not None and moment - current.last_hit <= self.merge_gap_seconds:
                current.last_hit = moment
                current.hits += len(detections)
                current.frames += 1
                current.last = stamp
                if best_score > current.best_score:
                    current.best_score = best_score
                    current.selected_score = best_score if selected_score is None else float(selected_score)
                    current.detections = detections
                    current.trigger_snapshot = trigger_snapshot
                    current.snapshots = snaps
                    current.reading = reading
                    current.frame_time = stamp
                    current.cage_source = source
                    current.method = method_name
                    current.votes = dict(votes or {})
                    current.window = dict(window or {})
                    if chassis is not None:
                        current.chassis = dict(chassis)
                    if cage_id:
                        current.cage_id = cage_id
                return False
            self._active[key] = _Candidate(
                key=key, trigger=trigger, layer=layer, cage=number, reading=reading,
                detections=detections, best_score=best_score,
                trigger_snapshot=trigger_snapshot, snapshots=snaps,
                frame_time=stamp, first_hit=moment, last_hit=moment,
                hits=len(detections), cage_source=source, method=method_name,
                votes=dict(votes or {}), selected_score=float(selected_score if selected_score is not None else best_score),
                frames=1, first=stamp, last=stamp, window=dict(window or {}),
                chassis=dict(chassis) if chassis is not None else None,
                cage_id=cage_id,
                chassis_stop=dict(chassis_stop) if chassis_stop is not None else None,
            )
            return True

    def flush_expired(self, now: float | None = None) -> list[str]:
        moment = self._clock() if now is None else float(now)
        with self._lock:
            expired = [key for key, cand in self._active.items()
                       if moment - cand.last_hit > self.merge_gap_seconds]
            created: list[str] = []
            for key in expired:
                candidate = self._active.pop(key)
                created.extend(self._save(candidate))
            return created

    def flush_all(self) -> list[str]:
        with self._lock:
            created: list[str] = []
            for key in sorted(self._active, key=lambda item: (str(item[0]), str(item[1]))):
                created.extend(self._save(self._active.pop(key)))
            return created

    def close(self) -> None:
        try:
            self.flush_all()
        except Exception as error:  # noqa: BLE001 - 收尾失败不能吞掉任务状态
            logger.warning("收尾保存事件失败：%s", error)
        for camera_id in self.camera_ids:
            try:
                live_frame_path(self.root, camera_id).unlink(missing_ok=True)
            except OSError:
                pass

    @property
    def stats(self) -> dict[str, Any]:
        return {
            "imagesSaved": sum(self._images_saved.values()),
            "imagesSkipped": self._images_skipped,
            "imagesQuotaExceeded": self._quota_exceeded,
            "imagesRegisterErrors": self._register_errors,
            "imagesByCamera": dict(self._images_saved),
            "eventsSaved": self._events_saved,
            "policy": "cage_group",
            "activeEvents": len(self._active),
        }

    # ------------------------------ 落盘 ------------------------------ #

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

    def _views(self, trigger: str, saved_cameras: Sequence[str]) -> dict[str, str | None]:
        upper = None
        for camera_id in saved_cameras:
            if camera_id in {trigger, self.cage_camera}:
                continue
            upper = camera_id
            break
        if upper is None and self.cage_camera != trigger and self.cage_camera in saved_cameras:
            upper = None
        return {"lower": trigger, "upper": upper, "cage": self.cage_camera}

    def _save(self, candidate: _Candidate) -> list[str]:
        now = self._clock()
        if not self._allowed(now):
            self._images_skipped += 1
            return []
        trigger = candidate.trigger
        saved_cameras = list(self.group_rules.get(trigger) or [trigger])
        if self.cage_camera not in saved_cameras and self.cage_camera in self.camera_ids:
            saved_cameras.append(self.cage_camera)
        quality = self.settings.jpeg_quality
        # 快照新鲜度按“命中时刻”判断：合并事件要等窗口结束才落盘，不能用落盘时刻
        # 去比最佳帧的时刻（否则 7.36s 合并窗口后全部被误判为 frame_too_old）。
        reference_at = candidate.trigger_snapshot.at
        moment = datetime.fromtimestamp(candidate.frame_time, TZ)
        self._event_seq += 1
        event_id = f"{moment.strftime('%Y%m%d-%H%M%S')}_{trigger}"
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
        missing: dict[str, str] = {}
        frame_ids: dict[str, int] = {}
        try:
            for camera_id in saved_cameras:
                snapshot = candidate.snapshots.get(camera_id)
                if snapshot is None:
                    missing[camera_id] = "no_frame"
                    continue
                if abs(reference_at - snapshot.at) > self.settings.max_snapshot_age:
                    missing[camera_id] = "frame_too_old"
                    continue
                # 只有触发相机（下视角、检出的奇数 cam）画框；上视角/编号图保持原图。
                image = annotate(snapshot.image, candidate.detections) if camera_id == trigger else snapshot.image
                payload = _encode(image, quality)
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
                frame_ids[camera_id] = snapshot.frame_id
                self._images_saved[camera_id] = self._images_saved.get(camera_id, 0) + 1
                self._saved_today += 1
                if self._persist is not None:
                    detections = candidate.detections if camera_id == trigger else []
                    result = snapshot.result if camera_id == trigger else {}
                    self._register(camera_id, temporary / filename, payload, snapshot, event_id,
                                   result, detections)

            reading = candidate.reading or {}
            has_cage = candidate.cage > 0 and candidate.reading is not None
            boxes = []
            for item in candidate.detections:
                bbox = [round(float(v), 2) for v in (item.get("bbox_xyxy") or [])][:4]
                if len(bbox) != 4:
                    continue
                boxes.append({
                    "label": str(item.get("label") or ""),
                    "score": round(float(item.get("confidence") or 0), 4),
                    "xyxy": bbox,
                    "centerX": round(float(item.get("center_x") or ((bbox[0] + bbox[2]) / 2.0)), 4),
                })
            event_payload = {
                "eventId": event_id,
                "time": moment.isoformat(timespec="seconds"),
                "layer": candidate.layer,
                "layerLabel": LAYER_LABELS.get(candidate.layer, candidate.layer),
                "triggerCameras": [trigger],
                "savedCameras": saved_cameras,
                "missingCameras": missing,
                "images": saved_images,
                "detections": {trigger: candidate.detections},
                "frameIds": frame_ids,
                "cageNumber": candidate.cage if has_cage else None,
                "cageNumberSource": candidate.cage_source,
                "method": candidate.method,
                "cageId": candidate.cage_id,
                "anomalyType": "疑似死鸡",
                "chassis": candidate.chassis,
                "chassisStop": candidate.chassis_stop,
                "cageCenterX": reading.get("centerX"),
                "cageScore": reading.get("score"),
                "selectedScore": round(float(candidate.selected_score or candidate.best_score), 4),
                "maxScore": round(float(candidate.best_score), 4),
                "hits": int(candidate.hits),
                "frames": int(candidate.frames),
                "first": datetime.fromtimestamp(candidate.first, TZ).isoformat(timespec="seconds")
                         if candidate.first else moment.isoformat(timespec="seconds"),
                "last": datetime.fromtimestamp(candidate.last, TZ).isoformat(timespec="seconds")
                        if candidate.last else moment.isoformat(timespec="seconds"),
                "boxes": boxes,
                "cageVotes": candidate.votes or {},
                "window": candidate.window or {},
                "views": self._views(trigger, saved_cameras),
                "mergedHits": candidate.frames,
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
        self.layers_seen.add(candidate.layer)
        if candidate.chassis_stop and candidate.chassis_stop.get("eventId"):
            self._stop_paths[str(candidate.chassis_stop["eventId"])] = final / "event.json"
        self._append_index(event_payload)
        return [event_id]

    def note_stop_result(self, stop_event_id: str, result: Mapping[str, Any]) -> None:
        """停车事件回执（异步线程回调）：写入活跃候选与已落盘的 event.json。"""
        path = None
        with self._lock:
            for candidate in self._active.values():
                if candidate.chassis_stop and candidate.chassis_stop.get("eventId") == stop_event_id:
                    candidate.chassis_stop = {**(candidate.chassis_stop or {}), **dict(result)}
            path = self._stop_paths.pop(str(stop_event_id), None)
        if path is not None and Path(path).is_file():
            try:
                payload = json.loads(Path(path).read_text(encoding="utf-8"))
                payload["chassisStop"] = {**(payload.get("chassisStop") or {}), **dict(result)}
                _write_atomic(Path(path), json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
            except Exception as error:  # noqa: BLE001
                logger.debug("更新 chassisStop 失败：%s", error)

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
            "layer": event_payload.get("layer"),
            "triggerCameras": event_payload["triggerCameras"],
            "savedCameras": event_payload["savedCameras"],
            "missingCameras": event_payload["missingCameras"],
            "images": event_payload["images"],
            "cageNumber": event_payload.get("cageNumber"),
            "layerLabel": event_payload.get("layerLabel"),
            "method": event_payload.get("method"),
        })
        _write_atomic(path, json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8"))

    def _register(self, camera_id: str, target: Path, payload: bytes, snapshot: _Snapshot,
                  event_id: str, result: Mapping[str, Any], detections: Sequence[Mapping[str, Any]]) -> None:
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
                "model_version": result.get("model_version") or "unknown",
                "model_sha256": result.get("model_sha256"),
                "status": "ok",
                "result": {key: value for key, value in result.items() if key != "detections"},
                "camera_id": camera_id,
                "frame_id": int(snapshot.frame_id),
                "started_at": captured,
                "finished_at": captured,
            }
            self._persist(original_asset=asset, result_asset=None, inference=inference,
                          detections=[dict(item) for item in detections])
        except Exception as error:  # 入库失败不能中断检测
            self._register_errors += 1
            if self._register_errors <= 3:
                logger.warning("事件图入库失败 %s/%s: %s", event_id, camera_id, error)
