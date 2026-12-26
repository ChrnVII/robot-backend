"""识别后端（inspection-worker）直连底盘 9101 的两个能力（本机回环，无令牌）：

1. 每 1s 采样 GET /api/timed-turn-test，缓存最近样本，供事件按“拍摄时刻”对齐排号；
2. 疑似死鸡事件 POST /api/vision/events（四字段，队列 + 重试，重试复用同一 eventId）。

只允许识别后端本机调用；平台前端/代理不会暴露 /api/vision/*。
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from typing import Any, Callable, Mapping

logger = logging.getLogger(__name__)

_MAX_RESPONSE_BYTES = 1_048_576


def _post_json(url: str, payload: Mapping[str, Any], timeout: float) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST",
                                     headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(_MAX_RESPONSE_BYTES)
            try:
                parsed = json.loads(body.decode("utf-8")) if body else {}
            except ValueError:
                parsed = {}
            return response.status, parsed if isinstance(parsed, dict) else {}
    except urllib.error.HTTPError as error:
        try:
            body = error.read(_MAX_RESPONSE_BYTES)
            parsed = json.loads(body.decode("utf-8")) if body else {}
        except Exception:  # noqa: BLE001
            parsed = {}
        return error.code, parsed if isinstance(parsed, dict) else {}


class ChassisBridge:
    """worker 侧的底盘状态采样 + 停车事件发送器（两个 daemon 线程）。"""

    def __init__(
        self,
        base_url: str,
        *,
        poll_interval: float = 1.0,
        timeout: float = 1.5,
        row_tolerance: float = 2.0,
        vision_config: Mapping[str, Any] | None = None,
        on_stop_result: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.poll_interval = max(0.2, float(poll_interval))
        self.timeout = max(0.2, float(timeout))
        self.row_tolerance = max(0.1, float(row_tolerance))
        self.vision_config = dict(vision_config or {})
        self.on_stop_result = on_stop_result
        self._samples: deque[dict[str, Any]] = deque(maxlen=30)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._queue: queue.Queue = queue.Queue(maxsize=64)
        self._threads: list[threading.Thread] = []
        self.last_error = ""
        self.last_sample_at = 0.0

    # ------------------------------ 生命周期 ------------------------------ #

    def start(self) -> None:
        for target, name in ((self._poll_loop, "chassis-poll"), (self._send_loop, "chassis-event")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def close(self) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        for thread in self._threads:
            thread.join(timeout=1.5)

    # ------------------------------ 采样 ------------------------------ #

    def _fetch_test(self) -> dict[str, Any]:
        request = urllib.request.Request(self.base_url + "/api/timed-turn-test", method="GET",
                                         headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            body = response.read(_MAX_RESPONSE_BYTES)
        parsed = json.loads(body.decode("utf-8")) if body else {}
        test = parsed.get("test") if isinstance(parsed, dict) else None
        return test if isinstance(test, dict) else {}

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                test = self._fetch_test()
                with self._lock:
                    self._samples.append({"received": time.time(), "test": test})
                    self.last_sample_at = time.time()
                self.last_error = ""
            except Exception as error:  # noqa: BLE001 - 底盘不可达不影响检测
                self.last_error = str(error)[:160]
            self._stop.wait(self.poll_interval)

    def aligned_sample(self, epoch_seconds: float, tolerance: float | None = None) -> dict[str, Any]:
        """按采集时刻在样本缓存里取最近样本；对不上/无效排号 → status='unverified'。"""
        limit = self.row_tolerance if tolerance is None else float(tolerance)
        with self._lock:
            samples = list(self._samples)
        best = None
        gap = None
        for sample in samples:
            distance = abs(float(sample["received"]) - float(epoch_seconds))
            if gap is None or distance < gap:
                best, gap = sample, distance
        empty = {
            "status": "unverified", "rowNo": None, "kind": None, "fromCard": None, "toCard": None,
            "missionId": None, "missionStepNumber": None, "sampledAtUtc": None, "phase": None,
            "sampledOffsetMs": None,
        }
        if best is None or gap is None or gap > limit:
            return empty
        test = best.get("test") or {}
        location = test.get("cameraLocation") if isinstance(test.get("cameraLocation"), dict) else {}
        row = location.get("rowNo")
        row_ok = (location.get("kind") == "aisle" and isinstance(row, int) and not isinstance(row, bool) and row > 0)
        mission_id = test.get("missionId") if test.get("mode") == "mission" else None
        return {
            "status": "ok" if row_ok else "unverified",
            "rowNo": row if row_ok else None,
            "kind": location.get("kind"),
            "fromCard": location.get("fromCard"),
            "toCard": location.get("toCard"),
            "missionId": mission_id or None,
            "missionStepNumber": test.get("missionStepNumber"),
            "sampledAtUtc": location.get("sampledAtUtc"),
            "phase": test.get("phase"),
            "sampledOffsetMs": round((float(best["received"]) - float(epoch_seconds)) * 1000.0, 1),
        }

    # ------------------------------ 停车事件 ------------------------------ #

    def submit_stop(self, event_id: str, cage_id: str, mission_id: str, event_type: str = "suspected_dead_chicken") -> bool:
        payload = {"eventId": event_id, "eventType": event_type, "cageId": cage_id, "missionId": mission_id}
        try:
            self._queue.put_nowait(payload)
            return True
        except queue.Full:
            logger.warning("底盘停车事件队列已满，丢弃 %s（cageId=%s）", event_id, cage_id)
            self._notify(event_id, {"status": "failed", "attempts": 0, "lastError": "queue_full"})
            return False

    def _notify(self, event_id: str, result: dict[str, Any]) -> None:
        if self.on_stop_result is None:
            return
        try:
            self.on_stop_result(event_id, result)
        except Exception:  # noqa: BLE001
            logger.debug("停车回执回调失败", exc_info=True)

    def _send_loop(self) -> None:
        backoffs = list(self.vision_config.get("retryBackoffSeconds") or [0.5, 1, 2, 4])
        max_attempts = max(1, int(self.vision_config.get("maxAttempts") or 5))
        url = self.base_url + "/api/vision/events"
        while not self._stop.is_set():
            try:
                payload = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if payload is None:
                break
            event_id = str(payload["eventId"])
            attempts = 0
            result: dict[str, Any] = {"status": "failed", "attempts": 0, "eventId": event_id}
            while attempts < max_attempts and not self._stop.is_set():
                attempts += 1
                result["attempts"] = attempts
                try:
                    status, body = _post_json(url, payload, self.timeout)
                except Exception as error:  # noqa: BLE001 - 连接失败重试
                    result.update(status="failed", lastError=str(error)[:160])
                    if attempts < max_attempts:
                        time.sleep(float(backoffs[min(attempts - 1, len(backoffs) - 1)]))
                    continue
                event = body.get("event") if isinstance(body.get("event"), dict) else {}
                if status == 200 and body.get("ok") is True:
                    if event.get("duplicateEvent"):
                        state = "duplicate"
                    elif event.get("sameCageAlreadyCounted"):
                        state = "same_cage"
                    else:
                        state = "accepted"
                    result.update(status=state, code=event.get("code"), phase=event.get("phase"),
                                  eventAccepted=bool(event.get("eventAccepted")),
                                  duplicateEvent=bool(event.get("duplicateEvent")),
                                  sameCageAlreadyCounted=bool(event.get("sameCageAlreadyCounted")))
                    break
                message = str(body.get("message") or body.get("error") or f"HTTP {status}")[:160]
                if status in (400, 403, 415):
                    result.update(status="failed", httpStatus=status, lastError=message)
                    break
                if status == 409:
                    result.update(status="rejected_409", httpStatus=409, lastError=message)
                    break
                result.update(status="failed", httpStatus=status, lastError=message)
                if attempts < max_attempts:
                    time.sleep(float(backoffs[min(attempts - 1, len(backoffs) - 1)]))
            if not self._stop.is_set():
                self._notify(event_id, result)
