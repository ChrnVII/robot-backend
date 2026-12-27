"""Time-aligned cache of chassis aisle samples for inspection evidence."""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class _RowSample:
    observed_at: datetime
    sampled_at: datetime | None
    state: dict[str, Any]
    status: str
    reason: str | None = None

    @property
    def signature(self) -> tuple[Any, ...]:
        state = self.state
        return (state.get("kind"), state.get("rowNo"), state.get("fromCard"), state.get("toCard"),
                state.get("missionId"), state.get("missionStepNumber"))


class RowLocationSampler:
    """Poll 9101 off the inference thread and match states to original frame times.

    ``sampledAtUtc`` is the chassis sample time. A frame gets a row only when a
    nearby sample is an aisle state and samples around a transition do not
    disagree. Missing, stale, or unaligned data stays explicitly unverified.
    """

    def __init__(self, *, base_url: str | None = None, interval: float = 0.35,
                 timeout: float = 0.65, max_offset_seconds: float = 1.5,
                 transition_guard_seconds: float = 0.45, max_samples: int = 240):
        self.base_url = str(base_url or os.environ.get("CHASSIS_API_URL") or "http://127.0.0.1:9101").rstrip("/")
        self.interval = max(0.05, float(interval))
        self.timeout = max(0.1, float(timeout))
        self.max_offset_seconds = max(0.1, float(max_offset_seconds))
        self.transition_guard_seconds = max(0.0, float(transition_guard_seconds))
        self._samples: deque[_RowSample] = deque(maxlen=max(8, int(max_samples)))
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="chassis-row-sampler", daemon=True)
        self._thread.start()

    def close(self, timeout: float = 1.5) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=max(0.0, timeout))

    def _fetch(self) -> dict[str, Any]:
        request = urllib.request.Request(
            f"{self.base_url}/api/timed-turn-test",
            headers={"Accept": "application/json"}, method="GET")
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            if response.status != 200:
                raise RuntimeError(f"chassis_http_{response.status}")
            payload = response.read(1_048_577)
        if len(payload) > 1_048_576:
            raise RuntimeError("chassis_response_too_large")
        body = json.loads(payload.decode("utf-8"))
        test = body.get("test") if isinstance(body, dict) else None
        test = test if isinstance(test, dict) else {}
        location = test.get("cameraLocation") if isinstance(test.get("cameraLocation"), dict) else {}
        return {
            "kind": location.get("kind"),
            "rowNo": location.get("rowNo"),
            "fromCard": location.get("fromCard"),
            "toCard": location.get("toCard"),
            "sampledAtUtc": location.get("sampledAtUtc"),
            "missionId": test.get("missionId"),
            "missionStepNumber": test.get("missionStepNumber"),
        }

    def sample_once(self) -> None:
        observed_at = datetime.now(timezone.utc)
        try:
            state = self._fetch()
        except TimeoutError:
            sample = _RowSample(observed_at, None, {}, "unverified", "chassis_timeout")
        except urllib.error.URLError as error:
            reason = "chassis_timeout" if "timed out" in str(error.reason).lower() else "chassis_unavailable"
            sample = _RowSample(observed_at, None, {}, "unverified", reason)
        except OSError:
            sample = _RowSample(observed_at, None, {}, "unverified", "chassis_unavailable")
        except RuntimeError as error:
            reason = str(error)
            if not reason.startswith(("chassis_http_", "chassis_response_too_large")):
                reason = "chassis_unavailable"
            sample = _RowSample(observed_at, None, {}, "unverified", reason)
        except ValueError:
            sample = _RowSample(observed_at, None, {}, "unverified", "invalid_chassis_response")
        else:
            sampled_at = _parse_utc(state.get("sampledAtUtc"))
            if sampled_at is None:
                sample = _RowSample(observed_at, None, state, "unverified", "invalid_sample_time")
            else:
                row = state.get("rowNo")
                valid_row = (state.get("kind") == "aisle" and isinstance(row, int)
                             and not isinstance(row, bool) and row > 0)
                context_valid = state.get("missionId") not in (None, "") and state.get("missionStepNumber") is not None
                reason = (None if valid_row and context_valid else
                          "missing_mission_context" if valid_row else
                          f"state_{state.get('kind') or 'unknown'}" if state.get("kind") != "aisle" else
                          "invalid_row_number")
                sample = _RowSample(observed_at, sampled_at, state,
                                    "ok" if reason is None else "unverified", reason)
        with self._lock:
            # 9101 may return the same chassis sample more than once. Keep only
            # one copy for matching while preserving timestamp collisions that
            # contain different state, since those must remain ambiguous.
            if sample.sampled_at is not None:
                self._samples = deque(
                    (item for item in self._samples
                     if not (item.sampled_at == sample.sampled_at and item.signature == sample.signature)),
                    maxlen=self._samples.maxlen)
            self._samples.append(sample)

    def _run(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            self.sample_once()
            self._stop.wait(max(0.0, self.interval - (time.monotonic() - started)))

    @staticmethod
    def _unverified(captured_at: datetime, reason: str, sample: _RowSample | None = None) -> dict[str, Any]:
        state = sample.state if sample else {}
        sampled_at = sample.sampled_at if sample else None
        offset = (sampled_at - captured_at).total_seconds() * 1000 if sampled_at else None
        return {
            "rowStatus": "unverified", "rowNo": None, "rowReviewReason": reason,
            "rowKind": state.get("kind"), "rowFromCard": state.get("fromCard"),
            "rowToCard": state.get("toCard"), "rowMissionId": state.get("missionId"),
            "rowMissionStepNumber": state.get("missionStepNumber"),
            "rowCapturedAtUtc": _iso_utc(captured_at),
            "rowSampledAtUtc": _iso_utc(sampled_at) if sampled_at else None,
            "rowSampledOffsetMs": round(offset, 1) if offset is not None else None,
        }

    def match(self, captured_at: datetime | str) -> dict[str, Any]:
        if isinstance(captured_at, str):
            parsed = _parse_utc(captured_at)
        else:
            parsed = captured_at.astimezone(timezone.utc) if captured_at.tzinfo else None
        if parsed is None:
            return self._unverified(datetime.now(timezone.utc), "invalid_frame_time")
        with self._lock:
            samples = list(self._samples)
        if not samples:
            return self._unverified(parsed, "no_chassis_samples")

        nearby_failures = [sample for sample in samples if sample.sampled_at is None
                           and abs((sample.observed_at - parsed).total_seconds()) <= self.max_offset_seconds]
        if nearby_failures:
            failure = nearby_failures[-1]
            return self._unverified(parsed, failure.reason or "chassis_sample_unavailable", failure)

        timed = [sample for sample in samples if sample.sampled_at is not None]
        if not timed:
            return self._unverified(parsed, "no_timestamped_chassis_samples")
        nearest = min(timed, key=lambda sample: abs((sample.sampled_at - parsed).total_seconds()))
        offset = (nearest.sampled_at - parsed).total_seconds()
        if abs(offset) > self.max_offset_seconds:
            return self._unverified(parsed, "chassis_sample_stale", nearest)
        if nearest.status != "ok":
            return self._unverified(parsed, nearest.reason or "chassis_state_unverified", nearest)

        around_capture = [sample for sample in timed
                          if abs((sample.sampled_at - parsed).total_seconds()) <= self.transition_guard_seconds]
        if len({sample.signature for sample in around_capture}) > 1:
            return self._unverified(parsed, "state_transition_near_capture", nearest)
        before = [sample for sample in timed if sample.sampled_at <= parsed
                  and (parsed - sample.sampled_at).total_seconds() <= self.max_offset_seconds]
        after = [sample for sample in timed if sample.sampled_at >= parsed
                 and (sample.sampled_at - parsed).total_seconds() <= self.max_offset_seconds]
        closest_before = max(before, key=lambda sample: sample.sampled_at) if before else None
        closest_after = min(after, key=lambda sample: sample.sampled_at) if after else None
        if closest_before and closest_after and closest_before.signature != closest_after.signature:
            return self._unverified(parsed, "state_transition_near_capture", nearest)

        state = nearest.state
        row = state.get("rowNo")
        return {
            "rowStatus": "ok", "rowNo": row, "rowReviewReason": None,
            "rowKind": state.get("kind"), "rowFromCard": state.get("fromCard"),
            "rowToCard": state.get("toCard"), "rowMissionId": state.get("missionId"),
            "rowMissionStepNumber": state.get("missionStepNumber"),
            "rowCapturedAtUtc": _iso_utc(parsed), "rowSampledAtUtc": _iso_utc(nearest.sampled_at),
            "rowSampledOffsetMs": round(offset * 1000.0, 1),
        }
