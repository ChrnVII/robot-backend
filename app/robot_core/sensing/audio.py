"""麦克风采集的 robot_core 适配层。

真正的采集实现（设置、设备解析、流式读写、质量判定）已经下沉到
``app.common.audio_capture``：``app.services.audio_recording`` 也要用它，而分层约束
禁止服务层反向 import ``robot_core``。这里只保留两件 robot_core 专属的事：

- ``SoundDeviceAudioProvider.capture()``：把 ``CaptureRequest/CaptureResult`` 适配到
  底层采集（sensor-worker 的一次性抓取仍走这条）；
- ``simulate_audio_capture``：模拟模式的等长静音 WAV。

旧名字继续 re-export，``sensing/__init__`` 与既有测试的 import 不需要改。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, List, Optional

from app.common.audio_capture import (
    DEFAULT_DURATION_SECONDS, DEFAULT_SAMPLE_RATE, QUALITY_DEGRADED, QUALITY_INVALID, QUALITY_VALID,
    AudioCaptureError, AudioCaptureProvider, AudioSettings,
    _analyse, _dbfs, _encode_wav, _quality_state, _samples, _to_bytes,
)
from app.common.audio_capture import is_retryable as _is_retryable
from app.robot_core.contracts import CaptureRequest, CaptureResult

logger = logging.getLogger(__name__)

__all__ = [
    "AudioCaptureError", "AudioCaptureProvider", "AudioSettings",
    "DEFAULT_DURATION_SECONDS", "DEFAULT_SAMPLE_RATE",
    "QUALITY_DEGRADED", "QUALITY_INVALID", "QUALITY_VALID",
    "SoundDeviceAudioProvider", "simulate_audio_capture",
]


class SoundDeviceAudioProvider(AudioCaptureProvider):
    """在流式采集之上补齐 CaptureRequest → CaptureResult 的一次性抓取。"""

    def capture(self, request: CaptureRequest, *, stop_event: Optional[threading.Event] = None) -> CaptureResult:
        settings = self._settings_for(request)
        if not self._lock.acquire(blocking=False):
            raise AudioCaptureError("audio capture already in progress on this device")
        try:
            attempt = 0
            while True:
                try:
                    return self._capture_once(settings, stop_event, attempt)
                except AudioCaptureError as error:
                    if attempt >= settings.max_retries or not _is_retryable(error):
                        raise
                    attempt += 1
                    logger.warning("audio capture retry %s/%s: %s", attempt, settings.max_retries, error)
                    time.sleep(settings.retry_delay_seconds)
        finally:
            self._lock.release()

    # -- 内部实现 ---------------------------------------------------------
    def _capture_once(self, settings: AudioSettings, stop_event: Optional[threading.Event],
                      attempt: int) -> CaptureResult:
        sd = self._load_sounddevice()
        device, device_label = self._resolve_device(sd, settings.device)
        target_frames = max(1, round(settings.duration_seconds * settings.sample_rate))
        block_frames = max(1, min(settings.block_frames, target_frames))
        deadline = time.monotonic() + settings.duration_seconds + settings.timeout_margin_seconds
        chunks: List[bytes] = []
        frames_read = 0
        overflows = 0
        timed_out = False

        try:
            stream = sd.InputStream(
                samplerate=settings.sample_rate,
                channels=settings.channels,
                dtype="int16",
                device=device,
                blocksize=block_frames,
            )
        except Exception as error:  # noqa: BLE001 - 驱动异常类型不稳定，统一转领域异常
            raise AudioCaptureError(f"audio device unavailable ({device_label}): {error}") from error

        try:
            with stream:
                while frames_read < target_frames:
                    if stop_event is not None and stop_event.is_set():
                        break
                    if time.monotonic() > deadline:
                        timed_out = True
                        logger.warning("audio capture timed out after %.1fs", settings.duration_seconds)
                        break
                    want = min(block_frames, target_frames - frames_read)
                    try:
                        data, overflowed = stream.read(want)
                    except Exception as error:  # noqa: BLE001
                        raise AudioCaptureError(f"audio read failed ({device_label}): {error}") from error
                    payload = _to_bytes(data)
                    if not payload:
                        break
                    chunks.append(payload)
                    frames_read += len(payload) // (2 * settings.channels)
                    overflows += 1 if overflowed else 0
        except AudioCaptureError:
            raise
        except Exception as error:  # noqa: BLE001 - 端口层/驱动层的其余异常
            raise AudioCaptureError(f"audio capture failed ({device_label}): {error}") from error

        if frames_read <= 0 or not chunks:
            raise AudioCaptureError(f"audio capture returned no frames ({device_label})")

        pcm = b"".join(chunks)
        analysis = _analyse(_samples(pcm))
        quality_state = _quality_state(analysis, frames_read, target_frames, timed_out, settings)
        metrics = {
            "device": device_label,
            "sampleRate": settings.sample_rate,
            "channels": settings.channels,
            "frames": frames_read,
            "durationSeconds": round(frames_read / settings.sample_rate, 3),
            "requestedSeconds": settings.duration_seconds,
            "rmsDbfs": round(analysis["rms_dbfs"], 2),
            "peakDbfs": round(analysis["peak_dbfs"], 2),
            "clippedRatio": round(analysis["clipped_ratio"], 6),
            "gainDb": settings.gain_db,
            "overflows": overflows,
            "timedOut": timed_out,
            "attempt": attempt + 1,
        }
        try:
            content = _encode_wav(pcm, settings.sample_rate, settings.channels)
        except Exception as error:  # noqa: BLE001
            raise AudioCaptureError("audio WAV encoding failed") from error
        logger.info("audio captured: %s", metrics)
        return CaptureResult(content=content, quality_state=quality_state, metrics=metrics)

    def _settings_for(self, request: CaptureRequest) -> AudioSettings:
        if not request.parameters:
            return self.settings
        values = {
            "device": request.parameters.get("device", self.settings.device),
            "sample_rate": request.parameters.get("sample_rate", self.settings.sample_rate),
            "channels": request.parameters.get("channels", self.settings.channels),
            "duration_seconds": request.parameters.get("duration_seconds", self.settings.duration_seconds),
        }
        override = AudioSettings.from_mapping({**self._settings_mapping(), **values})
        return override

    def _settings_mapping(self) -> dict[str, Any]:
        settings = self.settings
        return {
            "device": settings.device,
            "sample_rate": settings.sample_rate,
            "channels": settings.channels,
            "duration_seconds": settings.duration_seconds,
            "gain_db": settings.gain_db,
            "silence_rms_dbfs": settings.silence_rms_dbfs,
            "clip_ratio_threshold": settings.clip_ratio_threshold,
            "block_frames": settings.block_frames,
            "timeout_margin_seconds": settings.timeout_margin_seconds,
            "max_retries": settings.max_retries,
            "retry_delay_seconds": settings.retry_delay_seconds,
        }


def simulate_audio_capture(request: CaptureRequest, *, sample_rate: int = DEFAULT_SAMPLE_RATE,
                           duration_seconds: float = 1.0) -> CaptureResult:
    """模拟模式：产出**合法的静音 WAV**（而不是 `simulated:...` 文本字节）。

    以前模拟模式把字符串写进 `.wav`，任何播放器/训练脚本读到都是损坏文件；
    这里给等长静音，既能让前端播放器跑通，也不会被误当成可用训练样本
    （``metrics.simulated=True`` 可事后筛掉）。
    """
    parameters = request.parameters or {}
    rate = int(parameters.get("sample_rate", sample_rate) or sample_rate)
    duration = float(parameters.get("duration_seconds", duration_seconds) or duration_seconds)
    duration = max(0.1, min(duration, 60.0))
    frames = max(1, round(duration * rate))
    content = _encode_wav(b"\x00\x00" * frames, rate, 1)
    return CaptureResult(content=content, quality_state=QUALITY_VALID, metrics={
        "simulated": True, "sampleRate": rate, "channels": 1,
        "durationSeconds": round(frames / rate, 3), "rmsDbfs": None, "peakDbfs": None,
    })
