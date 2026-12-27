"""主码流转封装录像 / 子码流取帧；帧检测模式只出结果图，不落视频。"""
from __future__ import annotations
import argparse
import json
from collections import Counter
from datetime import datetime, timezone
import logging
import math
import threading
import time
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote

from app.robot_core.inspection.selection import camera_config as _camera_config, detection_cameras
from app.robot_core.common.config import PlatformConfig, load_config
from app.robot_core.common import new_id, utc_now
from app.robot_core.contracts import InferenceRequest
from app.robot_core.inference import (InferenceRuntime, build_configured_adapters,
                                       capability_profile, configured_model_settings,
                                       default_capability)
from app.robot_core.inspection.frames import FrameEvidenceWriter, frame_settings
from app.robot_core.inspection.cage_evidence import CageEvidenceWriter
from app.robot_core.inspection.cage_sync import recognize_number as recognize_cage_number
from app.robot_core.inspection.cage_tracking import History, PassageTracker, nearest_group, layer_group, filter_targets, pair_time
from app.robot_core.inspection.row_location import RowLocationSampler
from app.robot_core.inspection.group_evidence import GroupEvidenceWriter, group_settings
from app.robot_core.inspection.manifest import update_task_manifest, write_task_manifest
from app.robot_core.inspection.output import InspectionOutput
from app.robot_core.inspection.paths import camera_results_dir, camera_video_path, task_directory
from app.video.pipeline import CameraBroadcaster, FrameSlot
from app.video.codec import Timeline
from app.video.reader import RtspStreamReader
from app.video.inspection_recorder import InspectionRecorder

logger = logging.getLogger(__name__)

#: inference = 边录边检测；passthrough = 只录像；frames = 只取帧检测并出结果图。
PIPELINES = {'inference', 'passthrough', 'frames'}

class InspectionFrameSlot(FrameSlot):
    def __init__(self, channel, timeline):
        super().__init__()
        self.channel = channel
        self.timeline = timeline
        self.reader = None
        self.history = None

    def put(self, frame, pts_ms, src_pts_ms=None):
        # Snapshot at capture, so inference/reconnect cannot reinterpret an old frame.
        arrived_at = self.timeline.monotonic_at(pts_ms)
        timing = self.channel.arrival_timestamp(arrived_at)
        timing.update(src_pts=src_pts_ms, detection_session=self.reader.sessions)
        if self.history is not None:
            self.history.add(frame, pts_ms, timing)
            return
        super().put((frame, timing), pts_ms, src_pts_ms)


class FrameTimingChannel:
    """frames 模式没有主码流：没有可换算的视频时间轴，只保留到达时刻语义。

    ``InspectionFrameSlot`` 需要 ``arrival_timestamp``；录像模式由 RecordingChannel 提供
    （把主码流 PTS 折算到宿主时钟）。这里如实返回「无视频时间轴」，不去伪造一个。
    """

    def arrival_timestamp(self, arrived_at, max_age=1.0):
        return dict(video_pts=None, session=None, track_index=None,
                    video_time_basis='host_arrival_estimate')


def camera_url(values, *, detection=False):
    if values.get('transport') != 'rtsp':
        raise ValueError('实时检测需要 RTSP 摄像头，请检查平台配置')
    user = quote(str(values.get('username') or ''), safe='')
    password = quote(str(values.get('password') or ''), safe='')
    auth = f'{user}:{password}@' if user else ''
    path = values.get('path') or '/avstream/channel=1/stream=0.sdp'
    if detection:
        # Unknown vendors must configure their real substream, never silently use main.
        subpath = values.get('detection_path')
        if not subpath and str(path).endswith('/stream=0.sdp'):
            subpath = str(path)[:-len('0.sdp')] + '1.sdp'
        if not subpath or subpath == path:
            raise ValueError('请为摄像头配置独立子码流 detection_path')
        path = subpath
    if not isinstance(path, str) or not path.startswith('/'):
        raise ValueError('摄像头码流路径必须以 / 开头')
    return f"rtsp://{auth}{values['host']}:{values.get('port', 554)}{path}"


def _rate(container, key, default, prefix='inspection'):
    """读取一个频率上限（>0 且 <=60），非法值直接报错而不是静默回落。"""
    value = container.get(key, default)
    if isinstance(value, bool):
        raise ValueError(f'{prefix}.{key} must be a number')
    try:
        rate = float(value)
    except (TypeError, ValueError):
        raise ValueError(f'{prefix}.{key} must be a number') from None
    if not math.isfinite(rate) or not 0 < rate <= 60:
        raise ValueError(f'{prefix}.{key} must be > 0 and <= 60')
    return rate


def inspection_settings(config):
    settings = config.values.get('inspection', {})
    result = {}
    for key, default, maximum in [('capture_fps', 2, 60),
                                  ('camera_startup_timeout_seconds', 30, 300),
                                  ('stream_stall_timeout_seconds', 15, 300),
                                  ('max_frame_age_seconds', 1, 10)]:
        value = float(settings.get(key, default))
        if not math.isfinite(value) or not 0 < value <= maximum:
            raise ValueError(f'inspection.{key} must be > 0 and <= {maximum}')
        result[key] = value
    # 全部路都掉线后的宽限期：0 表示立刻失败（单路任务等于「唯一一路挂了」）。
    grace = float(settings.get('camera_all_failed_grace_seconds', 60))
    if not math.isfinite(grace) or not 0 <= grace <= 3600:
        raise ValueError('inspection.camera_all_failed_grace_seconds must be >= 0 and <= 3600')
    result['camera_all_failed_grace_seconds'] = grace
    threads = settings.get('decode_threads', 1)
    if isinstance(threads, bool) or not isinstance(threads, int) or not 1 <= threads <= 8:
        raise ValueError('inspection.decode_threads must be an integer between 1 and 8')
    result['decode_threads'] = threads
    batch = settings.get('inference_batch_size', 4)
    if isinstance(batch, bool) or not isinstance(batch, int) or not 1 <= batch <= 8:
        raise ValueError('inspection.inference_batch_size must be an integer between 1 and 8')
    result['inference_batch_size'] = batch
    result['profiles'] = _profiles(settings, result)
    return result


def _profiles(settings, defaults):
    """解析路数档位表；缺省为空列表，表示所有路数都用 capture_fps。"""
    raw = settings.get('profiles') or []
    if not isinstance(raw, (list, tuple)):
        raise ValueError('inspection.profiles must be a list')
    profiles = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, Mapping):
            raise ValueError(f'inspection.profiles[{index}] must be a mapping')
        limit = entry.get('max_cameras')
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 64:
            raise ValueError(f'inspection.profiles[{index}].max_cameras must be an integer between 1 and 64')
        profiles.append(dict(
            max_cameras=limit,
            capture_fps=_rate(entry, 'capture_fps', defaults['capture_fps'], f'inspection.profiles[{index}]'),
        ))
    profiles.sort(key=lambda item: item['max_cameras'])
    return profiles


def resolve_profile(settings, camera_count):
    """按实际路数选检测频率：第一个 ``max_cameras >= 路数`` 的档，都不满足时用最后一档。

    档位只决定检测频率，不改录像与预览：主码流始终按源帧率全帧转封装，预览按源帧率绘制。
    """
    profiles = settings.get('profiles') or []
    for profile in profiles:
        if int(camera_count) <= profile['max_cameras']:
            return profile
    if profiles:
        return profiles[-1]
    return dict(capture_fps=settings['capture_fps'])


def _cleanup_failed(status, message):
    status['state'] = 'failed'
    if status.get('error'):
        status.setdefault('cleanup_errors', []).append(message)
    else:
        status['error'] = message


def _note_cleanup(status, message):
    """记录单路收尾问题但不改任务状态：一路的录像坏了不影响其他路的结果。"""
    status.setdefault('cleanup_errors', []).append(message)


def _reader_progress(reader):
    """该 reader 的「有效进展」时刻：录像看写入、解码看帧、其余看收包。"""
    return (reader.last_recorded_at if reader.recorder is not None else
            reader.last_frame_at if reader.slot is not None else reader.last_packet_at)


def _reader_alive(reader, now, window=2.0):
    """是否还在收数据（用于故障恢复判定，比「有效进展」宽松）。"""
    latest = max(reader.last_packet_at, reader.last_frame_at, reader.last_recorded_at)
    return bool(latest) and now - latest <= window


def _camera_recovered(main, sub, now, window=2.0):
    """恢复判定要看到真的出帧：只收到包、解不出帧的流仍然不能用于检测。

    ``main`` 为 None 表示 frames 模式（没有主码流），只看子码流。
    """
    if main is not None and not main.keyframes_rx:
        return False
    if not sub.keyframes_rx:
        return False
    if sub.slot is not None:
        if not sub.decoded_frames or not sub.last_frame_at or now - sub.last_frame_at > window:
            return False
    return _reader_alive(sub if main is None else main, now, window)


def _camera_ready(main, sub):
    """主、子码流都解出关键帧（子码流还要出帧）才算这一路可用。"""
    if main is not None and not main.keyframes_rx:
        return False
    if not sub.keyframes_rx:
        return False
    return not (sub.slot is not None and not sub.decoded_frames)


def _missing_roles(main, sub):
    roles = []
    if main is not None and not main.keyframes_rx:
        roles.append('main')
    if not sub.keyframes_rx or (sub.slot is not None and not sub.decoded_frames):
        roles.append('sub')
    return roles


def _predict(runtime, requests, stop_event):
    """批量推理；运行时没有批量能力（含测试替身）时退化为逐帧，且可被停止打断。"""
    batch_predict = getattr(runtime, 'predict_batch', None)
    if callable(batch_predict):
        return list(batch_predict(requests))
    responses = []
    for request in requests:
        if stop_event is not None and stop_event.is_set():
            break
        responses.append(runtime.predict(request))
    return responses


def _require_capability(runtime, capability):
    """启动前确认这个能力真的装载且可用，错误要能直接说清是哪一步没成。

    - 注入的运行时若没有 ``adapters``（单测里的假运行时），跳过校验并原样返回；
    - 只有测试替身（simulated/开发环境）时，保留旧行为：降级到替身能力跑完任务，
      只打 warning，否则本地一开「智能检测」就直接失败；
    - 生产环境能力没装载/没就绪，直接报错，不静默跑成 0 检出。
    """
    adapters = getattr(runtime, 'adapters', None)
    if adapters is None:
        return capability
    adapter = adapters.get(capability)
    if adapter is None:
        from app.robot_core.inference import TestModelAdapter

        if len(adapters) == 1:
            fallback = next(iter(adapters))
            if isinstance(adapters[fallback], TestModelAdapter):
                logger.warning("未装载模型能力 %s，开发环境降级到测试替身 %s", capability, fallback)
                return fallback
        available = '、'.join(sorted(adapters)) or '无'
        raise RuntimeError(f'模型能力未启用：{capability}（已装载：{available}）')
    health = adapter.health() if hasattr(adapter, 'health') else 'ok'
    if health != 'ok':
        detail = runtime.load_error(capability) if hasattr(runtime, 'load_error') else None
        raise RuntimeError(f'模型未就绪：{capability}（{detail or "加载失败"}）')
    return capability


def run(config, *, mode, task_run_id, duration_seconds, headless=True, pipeline='inference',
        capability=None, stop_event=None, status_callback=None, camera_ids=None,
        inference_runtime=None, output_directory=None, preview=None, task_name='巡检',
        persist=None, live_frames=False):
    if pipeline not in PIPELINES:
        raise ValueError('pipeline must be inference, passthrough or frames')
    # frames 模式不录像：不建 recorder、不开主码流。live_frames 让只录像的任务也解码出帧，
    # 给「浏览器不支持 WebCodecs」时的 1 fps 帧图兜底用（否则 passthrough 根本不解码）。
    records_video = pipeline != 'frames'
    need_slots = pipeline in {'inference', 'frames'} or bool(live_frames)
    # 任务没指定能力时用配置里的默认能力；两者都没有才回落历史默认，保持旧调用可用。
    capability = str(capability or default_capability(config) or 'heat_stress_detection').strip()
    cameras = _camera_config(config, mode, camera_ids)
    settings = inspection_settings(config)
    model_profile = capability_profile(config.values, capability) if pipeline != 'passthrough' else None
    cage_mode = bool(model_profile and model_profile.get('cageGate')
                     and model_profile.get('detectCameras')
                     and model_profile.get('saveStrategy') == 'group')
    group_mode = bool(model_profile and model_profile.get('saveStrategy') == 'group'
                      and model_profile.get('groupRules'))
    detect_cameras = detection_cameras(model_profile, pipeline, cameras)
    cage_gate = (model_profile or {}).get('cageGate') or {}
    cage_camera = str(cage_gate.get('camera') or 'cam05')
    cage_min_score = float(cage_gate.get('minScore', 0.70))
    target_range = tuple((model_profile or {}).get('targetCenterRange') or (0.38, 0.62))
    # 检测频率随路数分档：路越多，单路检测频率越低，总推理量保持恒定。
    profile = resolve_profile(settings, len(cameras))
    capture_fps = profile['capture_fps']
    if cage_mode and model_profile.get('captureFps'):
        capture_fps = float(model_profile['captureFps'])
    # frames 模式：主码流解码取帧（不录像、不开子码流），满足 1280×720 推理与笼号识别。
    if pipeline == 'frames':
        urls = {key: (camera_url(value), None) for key, value in cameras.items()}
    else:
        urls = {key: (camera_url(value), camera_url(value, detection=True)) for key, value in cameras.items()}
    directory = Path(output_directory) if output_directory else task_directory(config, task_name, task_run_id)
    directory.mkdir(parents=True, exist_ok=True)
    stop = threading.Event()
    started = time.monotonic()
    status = dict(task_run_id=task_run_id, task_name=task_name, mode=mode, pipeline=pipeline,
                  capability=capability, state='starting',
                  processed=0, positive=0, camera_ids=list(cameras), camera_count=len(cameras),
                  output_dir=str(directory), started_at=time.time(), camera_errors={})
    # camera_waiting 与 camera_errors 分开：前者只是"还没收到数据"，后者才是真实故障。
    status.update(camera_waiting={}, camera_disabled={},
                  camera_total=len(cameras) * (2 if records_video else 1), camera_ready=0)
    detection_stream = 'main' if pipeline == 'frames' else 'sub'
    status.update(recording_stream='main' if records_video else None, detection_stream=detection_stream,
                  capture_fps=capture_fps, video_time_basis='host_arrival_estimate',
                  bbox_coordinate_space='mainstream_pixels' if detection_stream == 'main' else 'substream_pixels')
    output = InspectionOutput(directory, status, cameras)
    #: 每路一个 recorder（一个单轨 MKV、一个写盘线程），互不影响；frames 模式没有。
    recorders: dict[str, InspectionRecorder] = {}
    readers = {}
    main_readers, sub_readers = {}, {}
    slots = {}
    channels = {key: CameraBroadcaster() for key in cameras}
    runtime = inference_runtime
    own_runtime = runtime is None and pipeline in {'inference', 'frames'}
    #: frames 模式的结果图落盘器；其它模式为 None（图片只走 /media/captures 抓拍）。
    evidence = None
    row_sampler = RowLocationSampler() if pipeline == 'frames' and cage_mode else None
    # 单元测试的配置可能没有 robot 段；入库只用于 media_assets.robot_id，缺了不该让任务起不来。
    robot_id = str((config.values.get('robot') or {}).get('robot_id') or '')
    if pipeline == 'frames':
        if cage_mode:
            evidence = CageEvidenceWriter(
                directory, list(cameras), group_settings(config),
                group_rules=model_profile.get('groupRules'),
                trigger_classes=model_profile.get('triggerClasses'),
                cage_camera=cage_camera,
                merge_gap_seconds=float(model_profile.get('mergeGapSeconds') or 7.36),
                task_run_id=task_run_id, robot_id=robot_id,
                capability=capability, persist=persist)
        elif group_mode:
            evidence = GroupEvidenceWriter(directory, list(cameras), group_settings(config),
                                           group_rules=model_profile.get('groupRules'),
                                           trigger_classes=model_profile.get('triggerClasses'),
                                           trusted_cameras=model_profile.get('trustedTriggerCameras'),
                                           task_run_id=task_run_id, robot_id=robot_id,
                                           capability=capability, persist=persist)
        else:
            evidence = FrameEvidenceWriter(directory, list(cameras), frame_settings(config),
                                           task_run_id=task_run_id, robot_id=robot_id,
                                           capability=capability, persist=persist)
    #: 只录像的任务在 live_frames 时也要出帧图，但不需要存结果图/入库。
    live_writer = None
    if evidence is None and need_slots:
        live_writer = FrameEvidenceWriter(directory, list(cameras), frame_settings(config),
                                          task_run_id=task_run_id, robot_id=robot_id,
                                          capability=capability, persist=None)
    counts = dict.fromkeys(cameras, 0)
    processed_counts = dict.fromkeys(cameras, 0)
    last_counts = {}
    next_detection = dict.fromkeys(cameras, 0.0)
    calibration = (model_profile or {}).get("calibration", {})
    delay = max((item.get("delay_ms", 0) for item in calibration.values()), default=0)
    policy = (model_profile or {}).get("strategy", "auto")
    tracker = PassageTracker(model_profile) if cage_mode else None
    last_ocr_ms = last_backup_ms = -math.inf
    last_valid_ms = None
    last_sample = dict.fromkeys(cameras, 0)
    backup_serial = dict.fromkeys(cameras, 0)
    gaps = {}
    gap_counts = Counter()

    def track_gap(key, kind, missing, stamp):
        token = key, kind
        if missing and token not in gaps:
            gaps[token] = stamp
        elif not missing and token in gaps:
            start = gaps.pop(token)
            if stamp > start:
                gap_counts[key] += 1
                log_passage(dict(type="gap", camera=key, reason=kind, startMs=start, endMs=stamp))

    active = list(cameras)
    rejected = Counter()
    submitted = Counter()
    if cage_mode:
        status.update(rejected=rejected, submitted=submitted, fallback_frames=0, missing_pairs=0)
    stale_frames = dict.fromkeys(cameras, 0)
    inference_failures = dict.fromkeys(cameras, 0)
    stalled_since = {}
    # 单路故障隔离：disabled 里的相机只停自己的推理/录像，其余各照常跑。
    disabled: dict[str, str] = {}
    ready_cameras: set[str] = set()
    recovered_since: dict[str, float] = {}
    all_down_since = None
    last_status = 0
    batch_size = settings['inference_batch_size']
    startup_deadline = 0.0
    stall_timeout = settings['stream_stall_timeout_seconds']
    # 恢复判定所需的连续健康时长：抖动的流不要反复启停。
    recovery_dwell = max(2.0, min(stall_timeout, 10.0))
    model_info: dict[str, Any] = {}
    if capability:
        for model_id, model_settings in configured_model_settings(config).items():
            if str(model_settings.get('capability') or '') == capability:
                model_info = {
                    'modelId': str(model_id),
                    'displayName': str(model_settings.get('display_name') or model_id),
                    'adapter': str(model_settings.get('adapter') or ''),
                    'format': str(model_settings.get('format') or ''),
                    'conf': model_settings.get('conf'),
                    'iou': model_settings.get('iou'),
                    'imgsz': model_settings.get('imgsz'),
                    'sha256': str(model_settings.get('sha256') or ''),
                }
                break
    model_conf = float(model_info.get('conf') or 0.0) if model_info else 0.0
    status['detect_cameras'] = list(detect_cameras) if cage_mode else None
    try:
        write_task_manifest(directory, {
            'taskRunId': task_run_id, 'taskName': task_name, 'mode': mode, 'pipeline': pipeline,
            'capability': capability,
            'model': model_info,
            'saveStrategy': 'group' if group_mode else 'single',
            'inferenceMode': 'single',
            'detectCameras': list(detect_cameras) if cage_mode else list(cameras),
            'cageGate': dict(cage_gate) if cage_mode else None,
            'captureFps': capture_fps,
            'schemaVersion': 2,
            'profile': model_profile,
            'targetCenterRange': list(target_range) if cage_mode else None,
            'selectionCenterRange': model_profile['selectionCenterRange'] if cage_mode else None,
            'cameraIds': list(cameras),
            'startedAt': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
            'state': 'starting',
        })
    except OSError as error:
        logger.warning('task.json 写入失败：%s', error)

    def disable_camera(key, reason):
        """把这一路停掉，其余各路继续跑；码流恢复后会自动回到检测（见循环里的恢复分支）。

        每路一个录像文件，所以这里不需要动录像：该路的主码流还在就继续录，
        断流就自然停下来，收尾时该路文件单独合并/报错。
        """
        if key in disabled:
            return
        disabled[key] = reason
        next_detection[key] = 0.0
        logger.warning('摄像头已停用（%s）：%s', key, reason)

    def progress_of(key, reader):
        """该 reader 的有效进展时刻。"""
        return _reader_progress(reader)

    def camera_stats():
        """每路诊断指标（前端「每路指标」面板直接消费）。"""
        stats = {}
        images = evidence.stats['imagesByCamera'] if evidence is not None else {}
        for key in cameras:
            main, sub, slot = main_readers.get(key), sub_readers.get(key), slots.get(key)
            stats[key] = dict(
                main=main.stats() if main is not None else {},
                sub=sub.stats() if sub is not None else {},
                detect=(not cage_mode) or key in detect_cameras,
                processed=processed_counts[key] if cage_mode else counts[key],
                images=images.get(key, 0),
                labels=last_counts.get(key, {}),
                overwritten_frames=slot.dropped if slot is not None else 0,
                stale_frames=stale_frames[key],
                state=('down' if key in disabled else 'live' if key in ready_cameras else 'waiting'),
                error=disabled.get(key, ''),
            )
        return stats

    def log_passage(data):
        try:
            with (directory / 'passages.jsonl').open('a', encoding='utf8') as stream:
                stream.write(json.dumps(data, ensure_ascii=False) + '\n')
        except OSError:
            rejected['journal_error'] += 1
            if rejected['journal_error'] == 1:
                logger.exception('经过记录写入失败')

    def submit_passages(jobs, drain=False):
        # Images belong to a completed selection. Never re-read the latest frame here.
        used = set()
        for reading, group in jobs:
            todo = []
            for key in detect_cameras:
                if key in disabled:
                    continue
                sample = group.get(key)
                if sample is None:
                    status['missing_pairs'] += 1
                    continue
                if (key, sample.serial) in used:
                    continue
                used.add((key, sample.serial))
                todo.append(key)
            log_passage(dict(reading, type="selection", strategy=policy, cameras=todo,
                              frameIds={cam: f.serial for cam, f in group.items()},
                              missing=[cam for cam in detect_cameras if cam not in group]))
            for offset in range(0, len(todo), batch_size):
                if not drain and stop_event is not None and stop_event.is_set():
                    return
                keys = todo[offset:offset + batch_size]
                images = {key: group[key].image() for key in keys}
                requests = [InferenceRequest(capability=capability,
                                             asset_id=f'{key}-{group[key].serial}',
                                             task_run_id=task_run_id,
                                             context={'image': images[key]}) for key in keys]
                submitted.update(keys)
                started_at = utc_now()
                if reading.get('fallback'):
                    status['fallback_frames'] += len(keys)
                try:
                    responses = _predict(runtime, requests, None if drain else stop_event)
                except Exception:
                    logger.exception("笼位推理失败 %s", keys)
                    responses = []
                if len(responses) != len(keys) and not any(getattr(r, 'request_id', None) for r in responses):
                    responses = []  # Partial anonymous batches cannot be matched safely.
                identified = {resp.request_id: resp for resp in responses if hasattr(resp, 'request_id')}
                for index, key in enumerate(keys):
                    sample = group[key]
                    response = (identified.get(requests[index].request_id) if identified else
                                responses[index] if index < len(responses) else None)
                    if response is None or response.status != 'ok':
                        inference_failures[key] += 1
                        rejected['model_error'] += 1
                        if inference_failures[key] >= 3:
                            disable_camera(key, '连续推理失败')
                        continue
                    inference_failures[key] = 0
                    raw = dict(response.result or {})
                    view = calibration.get(key, {})
                    band = view.get('target_range', target_range)
                    dets = filter_targets(raw.get('detections'), images[key], evidence.trigger_classes,
                                          band, model_conf, rejected)
                    decision = dict(reading)
                    reason = None
                    if policy != 'auto':
                        reason = policy
                    elif calibration and (not view.get('verified') or
                            str(reading['number']) not in view.get('columns', {})):
                        reason = 'view_unmapped'
                    elif view and any(float(d['bbox_xyxy'][0]) < images[key].shape[1] * band[0]
                                      or float(d['bbox_xyxy'][2]) > images[key].shape[1] * band[1] for d in dets):
                        reason = 'target_ambiguous'
                    if reason and decision['number'] is not None:
                        decision.update(suggestedCageNumber=decision['number'], number=None, reviewReason=reason)
                    number = decision['number']
                    if number is not None and view.get('verified') and str(number) in view.get('columns', {}):
                        decision['locationQuery'] = dict(coop_id=view['coop_id'], row_no=view['row_no'],
                                                         column_no=view['columns'][str(number)])
                    labels = dict(Counter(str(d.get('label') or '') for d in dets))
                    result = dict(raw, detections=dets, count_by_label=labels, started_at=started_at, finished_at=utc_now(),
                                  model_id=response.model_id, model_version=response.model_version,
                                  model_sha256=response.model_sha256, latency_ms=response.latency_ms)
                    last_counts[key] = labels
                    record = dict(camera_id=key, frame_id=sample.serial, pts=sample.pts, **sample.timing,
                                  w=images[key].shape[1], h=images[key].shape[0], **result)
                    record.update(passage_id=reading['passageId'], cage_number=decision['number'],
                                  review_reason=decision.get('reviewReason'))
                    output.add(record)
                    channels[key].publish(dict(t='det', **record))
                    processed_counts[key] += 1
                    status['processed'] += 1
                    status['positive'] += bool(dets)
                    if not dets or policy == 'shadow':
                        continue
                    selected = layer_group(group, key, cage_camera, evidence.group_rules.get(key, []),
                                           model_profile['maxSkewMs'], calibration)
                    for cam, frame in selected.items():
                        if cam not in images:
                            images[cam] = frame.image()
                        evidence.observe(cam, images[cam], result if cam == key else {}, frame.serial,
                                         at=timeline.monotonic_at(frame.pts))
                    times = {cam: f.pts for cam, f in selected.items()}
                    paired = {cam: pair_time(cam, f, calibration) for cam, f in selected.items()}
                    if cage_camera not in selected:
                        row_binding = {'rowStatus': 'unverified', 'rowNo': None,
                                       'rowReviewReason': 'cage_frame_missing'}
                    elif row_sampler is not None:
                        captured_at = datetime.fromtimestamp(
                            timeline.epoch_at(selected[cage_camera].pts), timezone.utc)
                        row_binding = row_sampler.match(captured_at)
                    else:
                        row_binding = {}
                    evidence.record_hit(key, dets, dict(decision, frameTimesMs=times, pairedTimesMs=paired,
                                        **row_binding,
                                        calibrationId=model_profile.get('calibrationId'),
                                        rawSkewMs=max(times.values()) - min(times.values()),
                                        sourcePtsMs={cam: f.timing.get('src_pts') for cam, f in selected.items()},
                                        frameSessions={cam: f.timing['detection_session'] for cam, f in selected.items()},
                                        skewMs=max(paired.values()) - min(paired.values())),
                                        now=timeline.monotonic_at(sample.pts))

    def run_cage_tick(now, final=False):
        nonlocal last_ocr_ms, last_backup_ms, last_valid_ms
        stamp = timeline.now_ms()
        skew = model_profile['maxSkewMs']
        ref_session = sub_readers[cage_camera].sessions
        streams = {key: slots[key].history.recent(sub_readers[key].sessions,
                    stamp - settings['max_frame_age_seconds'] * 1000) for key in active}
        for key in detect_cameras:
            samples = streams.get(key, [])
            stale = not samples or stamp - samples[-1].pts > tracker.timeout
            track_gap(key, 'no_frame', stale, stamp)
        refs = streams.get(cage_camera, [])
        ref_session = (ref_session, refs[-1].timing["source_epoch"] if refs else slots[cage_camera].history.epoch)
        consumed = False
        for key, frames in streams.items():
            if not frames or now < next_detection[key] or last_sample[key] == frames[-1].serial:
                continue
            latest = frames[-1]
            next_detection[key] = now + 1 / capture_fps
            last_sample[key] = latest.serial
            counts[key] += 1
            evidence.write_live(key, latest.image(), {})
            consumed = True
        jobs = []
        # Wait briefly for other cameras, including on first entry into a cage.
        for ref in streams.get(cage_camera, []):
            if ref.pts < last_ocr_ms + 1000 / model_profile['ocrFps'] - 1:
                continue
            if not final and stamp - ref.pts < skew + delay:
                break
            last_ocr_ms = ref.pts
            consumed = True
            options = {'roi': cage_gate['roi']} if cage_gate.get('roi') else {}
            if calibration:
                options['preserve_zeros'] = True
            reading = recognize_cage_number(ref.image(), min_score=cage_min_score, **options)
            group = nearest_group(cage_camera, ref, streams, skew, calibration)
            jobs.extend(tracker.feed(ref.pts, ref_session, reading, group))
            if tracker.last_seen is not None:
                last_valid_ms = tracker.last_seen
        # OCR intentionally lags the newest frame by the pairing window.
        latest = streams.get(cage_camera, [])
        fresh = bool(latest and stamp - latest[-1].pts <= tracker.timeout)
        jobs.extend(tracker.expire(stamp - skew - delay if fresh else stamp, ref_session, final))
        track_gap(cage_camera, 'no_reference', not fresh, stamp)
        if not final:
            status['cage'] = dict(tracker.status, referenceOnline=fresh)
        fallback = model_profile['fallbackFps']
        silent = stamp - (last_valid_ms if last_valid_ms is not None else 0)
        if (not final and not jobs and fallback and (not fresh or silent > tracker.timeout)
                and stamp > tracker.timeout
                and stamp - last_backup_ms >= 1000 / fallback):
            last_backup_ms = stamp
            recent = {k: fs[-1] for k, fs in streams.items()
                      if fs and stamp - fs[-1].pts <= tracker.timeout and fs[-1].serial != backup_serial[k]}
            if any(k in recent for k in detect_cameras):
                backup_serial.update({k: f.serial for k, f in recent.items()})
                jobs.append((dict(passageId=f'unknown-{ref_session}-{int(stamp / tracker.period)}',
                                  number=None, reviewReason='no_reference', fallback=True), recent))
        submit_passages(jobs, drain=final)
        try:
            created = evidence.flush_expired(now)
            if created:
                status['lastEvents'] = created
        except OSError as error:
            logger.warning('成组保存失败：%s', error)
        return consumed or bool(jobs)

    try:
        if pipeline in {'inference', 'frames'} and own_runtime:
            runtime = InferenceRuntime(build_configured_adapters(config))
            # 容错启动：某个模型权重缺失/哈希不符只让该能力不可用，其余模型照常服务。
            runtime.start(tolerant=True)
        if pipeline in {'inference', 'frames'}:
            capability = _require_capability(runtime, capability)
            status['capability'] = capability
            if evidence is not None:
                evidence.capability = capability
        started = time.monotonic()
        startup_deadline = started + settings['camera_startup_timeout_seconds']
        if records_video:
            for key in cameras:
                # 每路一个目录：<任务>/<camera>/video.mkv + inspection.json
                recorders[key] = InspectionRecorder(camera_video_path(directory, key), [key])
        timeline = Timeline()
        if row_sampler is not None:
            row_sampler.start()
        if need_slots:
            slots = {
                key: InspectionFrameSlot(
                    recorders[key].channels[key] if key in recorders else FrameTimingChannel(), timeline)
                for key in cameras
            }
        if preview:
            preview.bind(task_run_id, channels)
        for key in cameras:
            timeout_us = int(float(cameras[key].get('timeout_seconds', 5)) * 1_000_000)
            if records_video:
                main_readers[key] = RtspStreamReader(urls[key][0], None, stop_event=stop,
                    recorder=recorders[key].channels[key], timeout_us=timeout_us)
                readers[f'{key}/main'] = main_readers[key]
                decode_url = urls[key][1]
            else:
                # frames 模式：主码流解码取帧（不录像、不开子码流）
                decode_url = urls[key][0]
            sub_readers[key] = RtspStreamReader(decode_url, channels[key], stop_event=stop,
                slot=slots.get(key), timeout_us=timeout_us,
                decode_threads=settings['decode_threads'], timeline=timeline)
            if key in slots:
                slots[key].reader = sub_readers[key]
                if cage_mode:
                    slots[key].history = History(model_profile['bufferBudgetMb'] * 1024**2 // len(cameras))
            readers[f'{key}/sub'] = sub_readers[key]
            channels[key].bind_timeline(timeline.t0_epoch_ms)
        # 主码流先起、子码流后起：子码流出帧时录像通常已经建好模板，
        # 检测记录里的 recording_size 才有值（反过来的话前几帧会是 0×0）。
        for reader in main_readers.values():
            reader.start()
        for reader in sub_readers.values():
            reader.start()

        while True:
            # 单路的录像写盘故障只停这一路，不再整场失败。
            for key, rec in recorders.items():
                if key in disabled:
                    continue
                try:
                    rec.check()
                except RuntimeError as exc:
                    disable_camera(key, str(exc))
            if output.error:
                raise RuntimeError(output.error)
            if stop_event is not None and stop_event.is_set():
                status['state'] = 'stopped'
                break
            now = time.monotonic()
            if duration_seconds > 0 and now - started >= duration_seconds:
                # 到期按正常完成收尾；掉线的路已记在 camera_disabled 里。
                status['state'] = 'completed'
                break

            # ---------- 每路健康判定：就绪 / 恢复 / 掉线 ---------- #
            for key in cameras:
                main, sub = main_readers.get(key), sub_readers[key]
                if key in disabled:
                    # 拉流线程会一直重连；连续健康一小段时间后才允许回到检测。
                    # 要求「持续」是为了避免抖动流反复启用/停用刷日志。
                    if _camera_recovered(main, sub, now):
                        since = recovered_since.setdefault(key, now)
                        if now - since >= recovery_dwell:
                            disabled.pop(key, None)
                            recovered_since.pop(key, None)
                            next_detection[key] = 0.0
                            inference_failures[key] = 0
                            status['camera_recoveries'] = int(status.get('camera_recoveries', 0)) + 1
                            logger.info('摄像头已恢复（%s），重新参与检测', key)
                    else:
                        recovered_since.pop(key, None)
                    continue
                if (main is not None and main.fatal) or sub.fatal:
                    disable_camera(key, f'拉流不可用（{(main.fatal if main is not None else None) or sub.fatal}）')
                    continue
                if key not in ready_cameras:
                    if _camera_ready(main, sub):
                        ready_cameras.add(key)
                        continue
                    if now > startup_deadline:
                        roles = '/'.join(_missing_roles(main, sub)) or 'main/sub'
                        disable_camera(key, f'启动超时（{roles} 无数据）')
                    continue
                stalled = [role for role, reader in (('main', main), ('sub', sub))
                           if reader is not None
                           and (progress := progress_of(key, reader)) and now - progress > stall_timeout]
                if stalled:
                    disable_camera(key, f'{"/".join(stalled)} 持续无有效视频，重连超时')

            active = [key for key in cameras if key not in disabled]
            # ---------- 全部路都掉了才算失败（且给在线任务一个宽限期） ---------- #
            if not active:
                summary = '；'.join(f'{key} {reason}' for key, reason in disabled.items())
                if not ready_cameras:
                    raise RuntimeError('所有摄像头均不可用：' + summary)
                if all_down_since is None:
                    all_down_since = now
                if now - all_down_since >= settings['camera_all_failed_grace_seconds']:
                    raise RuntimeError(f'所有摄像头均不可用（已持续 {now - all_down_since:.0f}s）：{summary}')
            else:
                all_down_since = None
                if status['state'] in {'starting', 'running'}:
                    status['state'] = 'running' if all(key in ready_cameras for key in active) else 'starting'

            if cage_mode:
                consumed = run_cage_tick(now)
            else:
                consumed = False
                # ---------- 攒一批到期相机的最新帧，一次模型调用 ---------- #
                due = [key for key in active if now >= next_detection[key]]
                # 谁等得最久谁先上车。若按固定相机顺序切片，推理慢于节拍时列表头部
                # 的路永远先到期、永远占据批次，尾部的路会一直轮不到（表现为 8 路
                # 只有前 batch_size 路出检测结果，其余路已检测恒为 0）。
                due.sort(key=lambda key: next_detection[key])
                batch = []
                for key in due:
                    if len(batch) >= batch_size:
                        break
                    if (stop_event is not None and stop_event.is_set()) or (
                            duration_seconds > 0 and time.monotonic() - started >= duration_seconds):
                        break
                    slot = slots.get(key)
                    if slot is None:      # 只录像且没开帧图：没有解码帧可取
                        continue
                    item = slot.take(timeout=0)
                    if item is None:
                        continue          # 取不到帧不占批次名额，后面的路仍有机会上车
                    consumed = True
                    (frame, timing), pts, source_pts = item
                    if (time.monotonic() - timeline.monotonic_at(pts) > settings['max_frame_age_seconds'] or
                            timing['detection_session'] != sub_readers[key].sessions):
                        stale_frames[key] += 1
                        continue
                    # Rate limit before expensive conversion/inference. Never catch up old work.
                    next_detection[key] = time.monotonic() + 1 / capture_fps
                    if key in recorders:
                        timing['track_index'] = recorders[key].track_indices.get(key)
                    image = frame.to_ndarray(format='bgr24')
                    counts[key] += 1
                    batch.append((key, image, timing, pts))

                if batch:
                    evidence_items: list[tuple[str, Any, Mapping[str, Any], int]] = []
                    detecting = pipeline in {'inference', 'frames'}
                    requests = [InferenceRequest(capability=capability,
                                                 asset_id=f'{key}-{counts[key]}', task_run_id=task_run_id,
                                                 context={'image': image})
                                for key, image, _, _ in batch] if detecting else []
                    if requests:
                        # Measure cadence at dispatch, including slow image conversion.
                        due_at = time.monotonic() + 1 / capture_fps
                        for key, *_ in batch:
                            next_detection[key] = due_at
                    responses = _predict(runtime, requests, stop_event) if requests else []
                    for index, (key, image, timing, pts) in enumerate(batch):
                        if not detecting:
                            # 只录像的任务：解码只为「浏览器不支持 WebCodecs」时的帧图兜底，
                            # 不写检测记录，保持 passthrough 的既有语义。
                            if live_writer is not None:
                                live_writer.write_live(key, image, {})
                            continue
                        result = {}
                        if requests:
                            response = responses[index] if index < len(responses) else None
                            if response is None:      # 停止打断时留下的空位
                                continue
                            if response.status != 'ok':
                                # 单次推理失败不摘相机（瞬抖很常见），连续失败才摘。
                                inference_failures[key] += 1
                                if inference_failures[key] >= 3:
                                    disable_camera(key, f'推理失败：{response.status}')
                                continue
                            inference_failures[key] = 0
                            result = dict(response.result)
                            result.update(model_id=response.model_id, model_version=response.model_version,
                                          model_sha256=response.model_sha256, latency_ms=response.latency_ms)
                        record = dict(camera_id=key, frame_id=counts[key], pts=pts, **timing,
                                      w=image.shape[1], h=image.shape[0], **result)
                        if key in main_readers:
                            record['recording_size'] = list(main_readers[key].size)
                        output.add(record)
                        channels[key].publish(dict(t='det', **record))
                        if evidence is not None:
                            evidence.write_live(key, image, result)
                            if hasattr(evidence, 'observe'):
                                evidence.observe(key, image, result, counts[key])
                                evidence_items.append((key, image, result, counts[key]))
                            else:
                                evidence.consider(key, image, result, counts[key])
                        status['processed'] += 1
                        status['positive'] += bool(result.get('detections'))
                    if evidence is not None and hasattr(evidence, 'process') and evidence_items:
                        try:
                            created = evidence.process(evidence_items)
                            if created:
                                status['lastEvents'] = created
                        except Exception as error:  # noqa: BLE001 - 存图失败不能中断检测
                            logger.warning('成组保存失败：%s', error)

            if time.monotonic() - last_status >= .5:
                # camera_errors 只放真实故障（拒绝连接/鉴权失败/路径不存在/断流），
                # "还没收到数据"另放 camera_waiting 交给前端做"连接中"提示 ——
                # 否则每次启动都要刷出一屏与故障同级的黄条，真正有问题的那路反而被淹没。
                stamp = time.monotonic()
                errors, waiting = {}, {}
                for key, reader in readers.items():
                    if key.split('/')[0] in disabled:
                        continue          # 已停用的路单独放在 camera_disabled
                    reason = reader.last_error or reader.fatal
                    if reason:
                        errors[key] = reason
                        stalled_since.pop(key, None)
                        continue
                    progress = progress_of(key, reader)
                    if progress and stamp - progress <= 2:
                        stalled_since.pop(key, None)
                        continue
                    waiting[key] = round(stamp - stalled_since.setdefault(key, stamp), 1)
                status['camera_errors'] = errors
                status['camera_waiting'] = waiting
                status['camera_disabled'] = dict(disabled)
                status['camera_total'] = len(readers)
                status['camera_ready'] = sum(1 for key in readers
                                             if key.split('/')[0] not in disabled
                                             and key not in errors and key not in waiting)
                status['recorded_packets'] = sum(rec.written for rec in recorders.values())
                status['records_total'] = output.count
                if evidence is not None:
                    status.update(evidence.stats)
                status['camera_stats'] = camera_stats()
                if status_callback:
                    status_callback(dict(status))
                last_status = time.monotonic()
            if not consumed:
                stop.wait(.01)
        if cage_mode and status['state'] in {'completed', 'stopped'}:
            run_cage_tick(time.monotonic(), final=True)
            if status['state'] == 'completed' and not status['processed'] and model_profile['fallbackFps']:
                status.update(state='failed', error='本次巡检没有有效推理帧，请检查摄像头与模型')
    except Exception as exc:
        status.update(state='failed', error=str(exc))
    finally:
        stop.set()
        # Input containers own codec templates: drain the recorders before closing them.
        join_deadline = time.monotonic() + max((r._io_timeout for r in readers.values()), default=5) + 5
        for reader in readers.values():
            if reader.ident is None:
                continue
            reader.join(timeout=max(0, join_deadline - time.monotonic()))
            if reader.is_alive():
                _cleanup_failed(status, '摄像头拉流线程未能及时退出')
        if preview:
            preview.clear()
        if recorders:
            # 逐路收尾，共用一个截止时间：某一路磁盘/关键帧问题只影响它自己的文件。
            deadline = time.monotonic() + 20
            for key, rec in recorders.items():
                try:
                    rec.close(timeout=max(1.0, deadline - time.monotonic()))
                except Exception as exc:
                    _note_cleanup(status, f'{key} 录像收尾失败：{exc}')
        if own_runtime and runtime:
            try:
                runtime.stop()
            except Exception as exc:
                _cleanup_failed(status, str(exc))
        status['finished_at'] = time.time()
        status['camera_files'] = {key: {
            'records': f'{key}/inspection.json',
            'packets': recorders[key].written if key in recorders else 0,
            **({'video': f'{key}/video.mkv'} if records_video else
               {'results': f'{key}/results'}),
        } for key in cameras}
        status['recorded_packets'] = sum(rec.written for rec in recorders.values())
        if evidence is not None:
            evidence.close()
            status.update(evidence.stats)
        if row_sampler is not None:
            row_sampler.close()
        if live_writer is not None:
            live_writer.close()
        for key, kind in list(gaps):
            track_gap(key, kind, False, timeline.now_ms())
        try:
            update_task_manifest(directory, state=status.get('state'),
                                 finishedAt=status.get('finished_at'),
                                 processed=status.get('processed', 0),
                                 positive=status.get('positive', 0),
                                 eventsSaved=status.get('eventsSaved', 0),
                                 submitted=dict(submitted), rejected=dict(rejected),
                                 processedByCamera=processed_counts if cage_mode else counts,
                                 streamGaps=dict(gap_counts),
                                 frameBudgetDrops={key: slot.history.skipped for key, slot in slots.items()
                                                   if slot is not None and slot.history is not None} if cage_mode else {},
                                 imagesSkipped=status.get('imagesSkipped', 0),
                                 eventSaveErrors=status.get('eventSaveErrors', 0),
                                 registerErrors=status.get('imagesRegisterErrors', 0),
                                 uncoveredCameras=[k for k in detect_cameras if not processed_counts[k]] if cage_mode else [],
                                 fallbackFrames=status.get('fallback_frames', 0),
                                 missingPairs=status.get('missing_pairs', 0))
        except OSError as error:
            logger.warning('task.json 收尾更新失败：%s', error)
        status['sampled_by_camera'] = counts
        status['processed_by_camera'] = processed_counts if cage_mode else counts
        # 收尾时拉流线程必然报"流已结束/正在重连"，那是我们自己停的，不该留在终态里。
        status['camera_errors'] = {}
        status['camera_waiting'] = {}
        # camera_disabled 保留：那是本次任务里真实被摘掉的相机，排障要用。
        status['camera_disabled'] = dict(disabled)
        status['camera_stats'] = camera_stats()
        status['records_total'] = output.count
        try:
            output.close(status, timeout=15)
        except Exception as exc:
            _cleanup_failed(status, str(exc))
        if status_callback:
            status_callback(dict(status))
    return status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config')
    parser.add_argument('--mode', default='single')
    parser.add_argument('--camera-ids', nargs='+')
    parser.add_argument('--capability', help='检测能力名，缺省用 models.default_capability')
    parser.add_argument('--duration-seconds', type=float, default=0)
    args = parser.parse_args()
    run(load_config(args.config), mode=args.mode, camera_ids=args.camera_ids, capability=args.capability,
        task_run_id=new_id('inspection'), duration_seconds=args.duration_seconds)


if __name__ == '__main__':
    main()
