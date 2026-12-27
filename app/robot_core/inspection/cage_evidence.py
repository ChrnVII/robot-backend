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
    key: tuple[str, str]
    trigger: str
    layer: str
    cage: int | str | None
    reading: dict[str, Any]
    detections: list[dict[str, Any]]
    best_score: float
    trigger_snapshot: _Snapshot
    snapshots: dict[str, _Snapshot]
    frame_time: float
    first_hit: float
    last_hit: float
    hits: int
    observations: list


def publish_registration(path: Path, persist):
    """Replay an entire event in one idempotent DB transaction."""
    registration = json.loads(path.read_text(encoding="utf-8"))
    assets = [registration["original_asset"], registration["result_asset"], *registration["evidence_assets"]]
    files = {p.resolve().as_uri(): p for p in path.parent.glob("*.jpg") if not p.is_symlink()}
    for asset in assets:
        image = files.get(asset["uri"])
        if image is None or hashlib.sha256(image.read_bytes()).hexdigest() != asset["sha256"]:
            raise ValueError(f"证据缺失或摘要不一致 {path.parent.name}")
    event_path = path.parent / "event.json"
    event = json.loads(event_path.read_text(encoding="utf-8"))
    if event.get("revision"):
        registration.pop("location_query", None)
    persist(**registration)
    path.unlink(missing_ok=True)


def recover_staged_events(root: Path):
    """At worker startup only, publish complete staged sets without overwriting existing events."""
    for stage in root.glob("*/events/.tmp-*"):
        try:
            if stage.is_symlink() or stage.resolve().parents[2] != root.resolve():
                continue
            if not (stage / ".ready").is_file():
                logger.warning("未完整写入的事件保留待核实 %s", stage)
                continue
            data = json.loads((stage / "event.json").read_text(encoding="utf8"))
            if stage.name != ".tmp-" + data["eventId"] or not data["files"]:
                raise ValueError("临时目录与事件不匹配")
            for name, info in data["files"].items():
                path = stage / name
                if (path.resolve().parent != stage.resolve() or path.stat().st_size != info["size"]
                        or hashlib.sha256(path.read_bytes()).hexdigest() != info["sha256"]):
                    raise ValueError("临时证据摘要不匹配")
            final = stage.with_name(data["eventId"])
            if not final.exists():
                stage.rename(final)
                index = stage.parent / "index.json"
                rows = json.loads(index.read_text(encoding="utf8")) if index.exists() else []
                if not any(row.get("eventId") == data["eventId"] for row in rows):
                    rows.append({k: data.get(k) for k in ("eventId", "time", "layer", "layerLabel",
                                 "triggerCameras", "savedCameras", "missingCameras", "images", "cageNumber",
                                 "rowNo", "rowStatus", "rowReviewReason", "rowCapturedAtUtc", "rowSampledAtUtc")})
                    _write_atomic(index, json.dumps(rows, ensure_ascii=False).encode("utf8"))
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            logger.exception("无法恢复暂存证据 %s", stage)


def recover_registrations(root: Path, persist, limit=100):
    recovered = 0
    for path in root.glob("*/events/*/.registration.json"):
        if path.parent.name.startswith(".") or path.resolve().parents[3] != root.resolve():
            continue
        try:
            publish_registration(path, persist)
            recovered += 1
            if recovered >= limit:
                break
        except (ValueError, KeyError, TypeError, OSError) as error:
            logger.warning("证据补登记失败 %s: %s", path, error)
        except Exception:
            logger.exception("存储未就绪，暂停补登记")
            break
    return recovered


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
        self._active: dict[tuple[str, str], _Candidate] = {}
        self._images_saved: dict[str, int] = {key: 0 for key in self.camera_ids}
        self._images_skipped = 0
        self._events_saved = 0
        self._register_errors = 0
        self._quota_exceeded = False
        self._day = date.today()
        self._save_errors = 0
        self._saved_today = self._count_today()
        self._free_checked = float('-inf')
        self._free_mb = float("inf")
        self._lock = threading.Lock()
        self._event_seq = 0
        self._live_at: dict[str, float] = {}
        self.layers_seen: set[str] = set()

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
                   cage_reading: Mapping[str, Any], now: float | None = None) -> None:
        """某个下视角相机在当前笼号居中经过中检出了死鸡。

        ``cage_reading`` 需含 ``number`` / ``centerX`` / ``score``。
        """
        trigger = str(trigger)
        detections = [dict(item) for item in detections]
        if not detections:
            return
        moment = self._clock() if now is None else float(now)
        number = cage_reading.get("number")
        if number in (None, ""):
            if not cage_reading.get("passageId"):
                return
            number = None
        elif not str(number).isascii() or not str(number).isdigit() or len(str(number)) > 3:
            return
        elif str(number).startswith("0"):
            number = str(number)
        layer = layer_of(trigger)
        key = (layer, str(cage_reading.get("passageId") or number))
        best_score = max(float(item.get("confidence") or 0) for item in detections)
        with self._lock:
            trigger_snapshot = self._latest.get(trigger)
            if trigger_snapshot is None:
                return
            saved_cameras = self.group_rules.get(trigger) or [trigger]
            times = cage_reading.get("frameTimesMs")
            snapshots = {cam: snapshot for cam in set(saved_cameras) | {self.cage_camera}
                         if (times is None or cam in times)
                         and (snapshot := self._latest.get(cam)) is not None}
            reading = {
                **cage_reading,
                "number": number,
                "centerX": round(float(cage_reading.get("centerX") or 0), 4),
                "score": round(float(cage_reading.get("score") or 0), 4),
            }
            observation = {"frameId": trigger_snapshot.frame_id, "detections": detections}
            current = self._active.get(key)
            if current and moment - current.last_hit > self.merge_gap_seconds:
                self._try_save(current)
                self._active.pop(key)
                current = None
            if current is not None:
                current.last_hit = max(moment, current.last_hit)
                current.hits += 1
                current.observations.append(observation)
                current.observations = current.observations[-32:]
                if (len(snapshots), best_score) > (len(current.snapshots), current.best_score):
                    current.cage = number
                    current.best_score = best_score
                    current.detections = detections
                    current.trigger_snapshot = trigger_snapshot
                    current.snapshots = snapshots
                    current.reading = reading
                    current.frame_time = time.time() - (self._clock() - moment)
                return
            self._active[key] = _Candidate(
                key=key, trigger=trigger, layer=layer, cage=number, reading=reading, observations=[observation],
                detections=detections, best_score=best_score,
                trigger_snapshot=trigger_snapshot, snapshots=snapshots,
                frame_time=time.time() - (self._clock() - moment), first_hit=moment, last_hit=moment, hits=1,
            )

    def flush_expired(self, now: float | None = None) -> list[str]:
        moment = self._clock() if now is None else float(now)
        with self._lock:
            expired = [key for key, cand in self._active.items()
                       if moment - cand.last_hit > self.merge_gap_seconds]
            created: list[str] = []
            for key in expired:
                candidate = self._active.pop(key)
                created.extend(self._try_save(candidate))
            return created

    def flush_all(self) -> list[str]:
        with self._lock:
            created: list[str] = []
            for key in sorted(self._active):
                created.extend(self._try_save(self._active.pop(key)))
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
            "eventSaveErrors": self._save_errors,
            "policy": "cage_group",
            "activeEvents": len(self._active),
        }

    # ------------------------------ 落盘 ------------------------------ #

    def _count_today(self):
        total = 0
        for image in self.root.parent.glob("*/events/*/*.jpg"):
            try:
                total += date.fromtimestamp(image.stat().st_mtime) == self._day
            except OSError:
                continue
        return total

    def _allowed(self, now: float) -> bool:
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
                self._free_mb = 0
        if self._free_mb < self.settings.min_free_mb:
            self._quota_exceeded = True
            logger.warning("磁盘剩余 %.0f MB，低于阈值，暂停存图", self._free_mb)
            return False
        self._quota_exceeded = False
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

    def _try_save(self, candidate):
        try:
            return self._save(candidate)
        except Exception:
            self._save_errors += 1
            logger.exception("事件落盘失败 layer=%s passage=%s", *candidate.key)
            return []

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
        assets = {}
        original_name = f'{trigger}_original.jpg'
        raw_cage = None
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
                if camera_id == trigger:
                    original = _encode(snapshot.image, quality)
                    if not original:
                        raise ValueError("触发原图编码失败")
                    _write_atomic(temporary / original_name, original)
                    if trigger == self.cage_camera:
                        raw_cage = original_name
            if trigger not in saved_images:
                raise ValueError("缺少触发图，事件未发布")
            required = len(saved_images) + 1
            if self._saved_today + required > self.settings.max_daily_images:
                self._quota_exceeded = True
                self._images_skipped += required
                shutil.rmtree(temporary)
                return []
            import cv2
            import numpy as np
            for cam, filename in [*saved_images.items(), (trigger, original_name)]:
                data = (temporary / filename).read_bytes()
                if cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR) is None:
                    raise ValueError(f"结果图不可读 {filename}")
                frame_at = moment.timestamp() + candidate.snapshots[cam].at - reference_at
                assets[filename] = {
                    "asset_id": new_id("asset"), "robot_id": self.robot_id,
                    "task_run_id": self.task_run_id, "waypoint_id": event_id,
                    "device_id": cam, "media_type": "image", "uri": (final / filename).resolve().as_uri(),
                    "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data),
                    "mime_type": "image/jpeg", "quality_state": "valid",
                    "captured_at": datetime.fromtimestamp(frame_at, TZ).isoformat(),
                    "created_at": utc_now(), "cage_id": None,
                }
            usable = self.cage_camera in saved_images
            number = candidate.cage if usable else None
            event_payload = {
                **{k: candidate.reading.get(k) for k in ("segmentId", "direction", "startMs", "endMs",
                   "referenceSpan", "calibrationId", "locationQuery", "pairedTimesMs", "rawSkewMs")},
                "revision": 0, "cageId": None,
                "locationStatus": "pending" if number and candidate.reading.get("locationQuery") else "unresolved",
                "triggerOriginal": original_name,
                "files": {name: {"sha256": a["sha256"], "size": a["size_bytes"]} for name, a in assets.items()},
                "passageId": candidate.reading.get("passageId"),
                "rawReadings": candidate.reading.get("rawReadings", []),
                "suggestedCageNumber": None if number else candidate.cage or candidate.reading.get("suggestedCageNumber"),
                "reviewReason": None if number else candidate.reading.get("reviewReason") or "missing_evidence",
                "clock": "host_monotonic", "sourcePtsMs": candidate.reading.get("sourcePtsMs", {}),
                "frameTimesMs": candidate.reading.get("frameTimesMs", {}),
                "frameSessions": candidate.reading.get("frameSessions", {}),
                "skewMs": candidate.reading.get("skewMs"),
                "referenceFrameId": frame_ids.get(self.cage_camera),
                "cageImage": raw_cage or saved_images.get(self.cage_camera),
                "confirmation": "multi_frame" if number and candidate.reading.get("passageId") else None,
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
                "cageNumber": number,
                "cageNumberSource": "ocr_centered" if number else "pending",
                "rowNo": candidate.reading.get("rowNo") if candidate.reading.get("rowStatus") == "ok" else None,
                "rowStatus": candidate.reading.get("rowStatus") or "unverified",
                "rowReviewReason": candidate.reading.get("rowReviewReason") or (
                    None if candidate.reading.get("rowStatus") == "ok" else "row_not_sampled"),
                "rowKind": candidate.reading.get("rowKind"),
                "rowFromCard": candidate.reading.get("rowFromCard"),
                "rowToCard": candidate.reading.get("rowToCard"),
                "rowMissionId": candidate.reading.get("rowMissionId"),
                "rowMissionStepNumber": candidate.reading.get("rowMissionStepNumber"),
                "rowCapturedAtUtc": candidate.reading.get("rowCapturedAtUtc"),
                "rowSampledAtUtc": candidate.reading.get("rowSampledAtUtc"),
                "rowSampledOffsetMs": candidate.reading.get("rowSampledOffsetMs"),
                "cageCenterX": candidate.reading.get("centerX"),
                "cageScore": candidate.reading.get("score"),
                "views": self._views(trigger, saved_cameras),
                "mergedHits": candidate.hits, "observations": candidate.observations,
                "taskRunId": self.task_run_id,
                "capability": self.capability,
            }
            (temporary / "event.json").write_text(
                json.dumps(event_payload, ensure_ascii=False, indent=2), encoding="utf-8")
            if self._persist is not None:
                registration = self._registration(candidate, event_id, assets, original_name, saved_images)
                _write_atomic(temporary / ".registration.json", json.dumps(registration).encode("utf-8"))
            _write_atomic(temporary / ".ready", b"1")
            temporary.rename(final)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise

        for camera_id in saved_images:
            self._images_saved[camera_id] = self._images_saved.get(camera_id, 0) + 1
        self._saved_today += required
        self._images_saved[trigger] += 1
        if self._persist is not None:
            try:
                publish_registration(final / ".registration.json", self._persist)
            except Exception:
                self._register_errors += 1
                logger.exception("事件 %s 等待补登记", event_id)
        self._events_saved += 1
        self.layers_seen.add(candidate.layer)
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
            "layer": event_payload.get("layer"),
            "triggerCameras": event_payload["triggerCameras"],
            "savedCameras": event_payload["savedCameras"],
            "missingCameras": event_payload["missingCameras"],
            "images": event_payload["images"],
            "cageNumber": event_payload.get("cageNumber"),
            "rowNo": event_payload.get("rowNo"),
            "rowStatus": event_payload.get("rowStatus"),
            "rowReviewReason": event_payload.get("rowReviewReason"),
            "rowCapturedAtUtc": event_payload.get("rowCapturedAtUtc"),
            "rowSampledAtUtc": event_payload.get("rowSampledAtUtc"),
            "layerLabel": event_payload.get("layerLabel"),
        })
        _write_atomic(path, json.dumps(current, ensure_ascii=False, indent=2).encode("utf-8"))

    def _registration(self, candidate, event_id, assets, original, images):
        camera = candidate.trigger
        result = candidate.trigger_snapshot.result
        frame_id = candidate.trigger_snapshot.frame_id
        captured = assets[original]["captured_at"]
        return {
            **({"location_query": dict(candidate.reading["locationQuery"], layer_no=int(candidate.layer[1:]))}
               if candidate.reading.get("locationQuery") and self.cage_camera in images else {}),
            "original_asset": assets[original],
            "result_asset": assets[images[camera]],
            "evidence_assets": [assets[name] for cam, name in images.items() if cam != camera],
            "detections": candidate.detections,
            "inference": {
                "request_id": f"{self.task_run_id}:{event_id}:{camera}:{frame_id}",
                "trace_id": new_id("trace"), "capability": self.capability or "unknown",
                "model_version": result.get("model_version") or "unknown",
                "model_sha256": result.get("model_sha256"), "status": "ok",
                "result": {**{k: v for k, v in result.items() if k != "detections"}, "eventId": event_id},
                "camera_id": camera, "frame_id": frame_id,
                "started_at": result.get("started_at") or captured,
                "finished_at": result.get("finished_at") or captured,
            },
        }
