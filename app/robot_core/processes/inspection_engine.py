"""主码流转封装录像 / 子码流取帧；帧检测模式只出结果图，不落视频。"""
from __future__ import annotations
import argparse
import logging
import math
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from app.common.cameras import ptz_camera_id
from app.robot_core.common.config import PlatformConfig, load_config
from app.robot_core.common import new_id
from app.robot_core.contracts import InferenceRequest
from app.robot_core.inference import (InferenceRuntime, build_configured_adapters,
                                       capability_profile, configured_model_settings,
                                       default_capability)
from app.robot_core.inspection.frames import FrameEvidenceWriter, frame_settings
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

def _camera_config(
    config: PlatformConfig, mode: str, camera_ids: Sequence[str] | None = None,
) -> dict[str, Mapping[str, Any]]:
    devices = config.values.get("devices", {})
    cameras = devices.get("cameras", {})
    items = cameras.get("items", []) if isinstance(cameras, Mapping) else []
    values: dict[str, Mapping[str, Any]] = {}
    for item in items:
        if item.get("enabled", True):
            camera_id = str(item.get("id", item.get("camera_id", ""))).strip()
            if camera_id:
                values[camera_id] = item
    if not values and isinstance(devices.get("camera"), Mapping):
        item = dict(devices["camera"])
        # 编号与相机目录共用同一兜底，避免两处各写一份（旧代码 str(None) 会得到 "None"）
        values[ptz_camera_id(config.values)] = item
    if mode not in {"single", "four", "eight", "custom"}:
        raise ValueError("mode must be single, four, eight, or custom")
    count = {"single": 1, "four": 4, "eight": 8}.get(mode, 0)
    if camera_ids:
        if not 1 <= len(camera_ids) <= 8:
            raise ValueError("camera_ids must contain between 1 and 8 cameras")
        if len(set(camera_ids)) != len(camera_ids):
            raise ValueError("camera_ids must not contain duplicates")
        missing = [camera_id for camera_id in camera_ids if camera_id not in values]
        if missing:
            raise ValueError(f"requested cameras are not enabled: {', '.join(missing)}")
        selected = [(camera_id, values[camera_id]) for camera_id in camera_ids]
    else:
        if mode == "custom":
            raise ValueError("mode=custom requires camera_ids")
        selected = list(values.items())[:count]
    if not camera_ids and len(selected) != count:
        raise ValueError(f"mode={mode} requires {count} enabled cameras, configured {len(selected)}")
    return dict(selected)



class InspectionFrameSlot(FrameSlot):
    def __init__(self, channel, timeline):
        super().__init__()
        self.channel = channel
        self.timeline = timeline
        self.reader = None

    def put(self, frame, pts_ms, src_pts_ms=None):
        # Snapshot at capture, so inference/reconnect cannot reinterpret an old frame.
        arrived_at = self.timeline.monotonic_at(pts_ms)
        timing = self.channel.arrival_timestamp(arrived_at)
        timing.update(src_pts=src_pts_ms, detection_session=self.reader.sessions)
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


def split_paired_detections(detections, left_width, right_width, right_height):
    """把拼接宽图上的检测框按中心 x 拆回左右两路，坐标各自映射回本路画幅。"""
    left, right = [], []
    for det in detections or []:
        bbox = det.get('bbox_xyxy') or ()
        if len(bbox) != 4:
            continue
        x1, y1, x2, y2 = (float(value) for value in bbox[:4])
        center_x = (x1 + x2) / 2.0
        if center_x < left_width:
            item = dict(det)
            item['bbox_xyxy'] = [max(0.0, min(float(left_width), x1)), max(0.0, y1),
                                 max(0.0, min(float(left_width), x2)), max(0.0, y2)]
            left.append(item)
        else:
            item = dict(det)
            item['bbox_xyxy'] = [max(0.0, x1 - left_width), max(0.0, y1),
                                 max(0.0, min(float(right_width), x2 - left_width)),
                                 max(0.0, min(float(right_height), y2))]
            right.append(item)
    return left, right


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
    # 检测频率随路数分档：路越多，单路检测频率越低，总推理量保持恒定。
    profile = resolve_profile(settings, len(cameras))
    capture_fps = profile['capture_fps']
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
    status.update(recording_stream='main' if records_video else None, detection_stream='sub',
                  capture_fps=capture_fps, video_time_basis='host_arrival_estimate',
                  bbox_coordinate_space='substream_pixels')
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
    # 单元测试的配置可能没有 robot 段；入库只用于 media_assets.robot_id，缺了不该让任务起不来。
    robot_id = str((config.values.get('robot') or {}).get('robot_id') or '')
    model_profile = capability_profile(config.values, capability) if pipeline == 'frames' else None
    paired_mode = bool(model_profile and model_profile.get('inference') == 'paired'
                       and model_profile.get('pairedInputs'))
    group_mode = bool(model_profile and model_profile.get('saveStrategy') == 'group'
                      and model_profile.get('groupRules'))
    if paired_mode and pipeline != 'frames':
        raise ValueError('paired 模型只支持检测（pipeline=frames），不能用于采集/只录像')
    if pipeline == 'frames':
        if group_mode:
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
    last_counts = {}
    next_detection = dict.fromkeys(cameras, 0.0)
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
    try:
        write_task_manifest(directory, {
            'taskRunId': task_run_id, 'taskName': task_name, 'mode': mode, 'pipeline': pipeline,
            'capability': capability,
            'model': model_info,
            'saveStrategy': 'group' if group_mode else 'single',
            'inferenceMode': 'paired' if paired_mode else 'single',
            'pairedInputs': [list(pair) for pair in (model_profile or {}).get('pairedInputs') or []],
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
                processed=counts[key],
                images=images.get(key, 0),
                labels=last_counts.get(key, {}),
                overwritten_frames=slot.dropped if slot is not None else 0,
                stale_frames=stale_frames[key],
                state=('down' if key in disabled else 'live' if key in ready_cameras else 'waiting'),
                error=disabled.get(key, ''),
            )
        return stats

    pairs: list[tuple[str, str]] = []
    if paired_mode:
        for pair in (model_profile or {}).get('pairedInputs') or []:
            left, right = str(pair[0]), str(pair[1])
            if left in cameras and right in cameras and left != right:
                pairs.append((left, right))
        if not pairs:
            raise RuntimeError('paired profile 缺少有效的 paired_inputs')

    max_pair_skew_ms = 1500.0

    def run_paired_tick(now, max_batch):
        """同层配对推理：两路左右拼 2560×720 送一次模型，半幅拆回各路。

        返回本轮是否消耗了帧（没有可取帧时调用方会短暂 sleep）。
        """
        consumed_any = False
        due_pairs = [(left, right) for (left, right) in pairs
                     if now >= next_detection[left] and left not in disabled and right not in disabled
                     and left in ready_cameras and right in ready_cameras]
        if not due_pairs:
            return False
        taken = []
        for left, right in due_pairs:
            if len(taken) >= max_batch:
                break
            if (stop_event is not None and stop_event.is_set()) or (
                    duration_seconds > 0 and time.monotonic() - started >= duration_seconds):
                break
            slot_l, slot_r = slots.get(left), slots.get(right)
            if slot_l is None or slot_r is None:
                continue
            item_l = slot_l.take(timeout=0)
            if item_l is None:
                continue
            item_r = slot_r.take(timeout=0)
            if item_r is None:
                continue
            consumed_any = True
            (frame_l, timing_l), pts_l, _ = item_l
            (frame_r, timing_r), pts_r, _ = item_r
            now_mono = time.monotonic()
            if (now_mono - timeline.monotonic_at(pts_l) > settings['max_frame_age_seconds'] or
                    timing_l['detection_session'] != sub_readers[left].sessions):
                stale_frames[left] += 1
                continue
            if (now_mono - timeline.monotonic_at(pts_r) > settings['max_frame_age_seconds'] or
                    timing_r['detection_session'] != sub_readers[right].sessions):
                stale_frames[right] += 1
                continue
            if abs(pts_l - pts_r) > max_pair_skew_ms:
                stale_frames[left] += 1
                stale_frames[right] += 1
                continue
            next_detection[left] = time.monotonic() + 1 / capture_fps
            next_detection[right] = next_detection[left]
            image_l = frame_l.to_ndarray(format='bgr24')
            image_r = frame_r.to_ndarray(format='bgr24')
            if image_l.shape[0] != image_r.shape[0]:
                import cv2
                width = max(1, int(round(image_r.shape[1] * image_l.shape[0] / image_r.shape[0])))
                image_r = cv2.resize(image_r, (width, image_l.shape[0]))
            taken.append((left, right, image_l, image_r, timing_l, timing_r, pts_l, pts_r))
        if not taken:
            return consumed_any
        requests = []
        for left, right, image_l, image_r, *_ in taken:
            import numpy as np
            combined = np.hstack([image_l, image_r])
            requests.append(InferenceRequest(capability=capability,
                                             asset_id=f'{left}+{right}-{counts[left] + 1}',
                                             task_run_id=task_run_id,
                                             context={'image': combined}))
        responses = _predict(runtime, requests, stop_event)
        evidence_items = []
        for index, (left, right, image_l, image_r, timing_l, timing_r, pts_l, pts_r) in enumerate(taken):
            response = responses[index] if index < len(responses) else None
            if response is None:
                continue
            if response.status != 'ok':
                inference_failures[left] += 1
                inference_failures[right] += 1
                if inference_failures[left] >= 3:
                    disable_camera(left, f'推理失败：{response.status}')
                if inference_failures[right] >= 3:
                    disable_camera(right, f'推理失败：{response.status}')
                continue
            inference_failures[left] = 0
            inference_failures[right] = 0
            raw = dict(response.result or {})
            left_dets, right_dets = split_paired_detections(
                raw.get('detections'), image_l.shape[1], image_r.shape[1], image_r.shape[0])
            base_meta = {key: raw[key] for key in ('model_id', 'model_version', 'model_sha256', 'latency_ms')
                         if key in raw}
            for camera_id, image, timing, pts, dets in (
                    (left, image_l, timing_l, pts_l, left_dets),
                    (right, image_r, timing_r, pts_r, right_dets)):
                counts[camera_id] += 1
                counts_by_label = {}
                for det in dets:
                    label = str(det.get('label') or '')
                    counts_by_label[label] = counts_by_label.get(label, 0) + 1
                result = {**base_meta, 'detections': dets, 'count_by_label': counts_by_label,
                          'pairedWith': right if camera_id == left else left}
                last_counts[camera_id] = counts_by_label
                record = dict(camera_id=camera_id, frame_id=counts[camera_id], pts=pts, **timing,
                              w=image.shape[1], h=image.shape[0], **result)
                output.add(record)
                channels[camera_id].publish(dict(t='det', **record))
                if evidence is not None:
                    evidence.write_live(camera_id, image, result)
                    evidence_items.append((camera_id, image, result, counts[camera_id]))
                status['processed'] += 1
                status['positive'] += bool(dets)
        if evidence is not None and evidence_items:
            try:
                created = evidence.process(evidence_items)
                if created:
                    status['lastEvents'] = created
            except Exception as error:  # noqa: BLE001 - 存图失败不能中断检测
                logger.warning('成组保存失败：%s', error)
        return consumed_any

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
            sub_readers[key] = RtspStreamReader(urls[key][1], channels[key], stop_event=stop,
                slot=slots.get(key), timeout_us=timeout_us,
                decode_threads=settings['decode_threads'], timeline=timeline)
            if key in slots:
                slots[key].reader = sub_readers[key]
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

            if paired_mode:
                consumed = run_paired_tick(now, batch_size)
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
                    detecting = pipeline in {'inference', 'frames'}
                    requests = [InferenceRequest(capability=capability,
                                                 asset_id=f'{key}-{counts[key]}', task_run_id=task_run_id,
                                                 context={'image': image})
                                for key, image, _, _ in batch] if detecting else []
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
                            evidence.consider(key, image, result, counts[key])
                        status['processed'] += 1
                        status['positive'] += bool(result.get('detections'))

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
        if live_writer is not None:
            live_writer.close()
        try:
            update_task_manifest(directory, state=status.get('state'),
                                 finishedAt=status.get('finished_at'),
                                 processed=status.get('processed', 0),
                                 positive=status.get('positive', 0),
                                 eventsSaved=status.get('eventsSaved', 0))
        except OSError as error:
            logger.warning('task.json 收尾更新失败：%s', error)
        status['processed_by_camera'] = counts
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
