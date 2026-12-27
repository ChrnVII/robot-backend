r"""笼号识别、居中判断和多路画面同步。Python 3.10+，输入为 OpenCV BGR uint8。

示例
----
    from cage_sync import SyncConfig, recognize_number, is_centered, iter_video

    result = recognize_number("cam5.jpg")
    if is_centered(result):
        print(result.number, result.center_x, result.score)

    cfg = SyncConfig(reference_cam=5, center_range=(0.25, 0.75), max_skew_s=0.20)
    for group in iter_video(r"D:\projects\Robot\datasets\死鸡检测\video", cfg):
        print(group.number_label, group.timestamp, group.missing, group.method)
        if group.is_inferred:
            print(group.anchor_numbers, group.estimated_center_time, group.estimated_center_x)
        # group.frames[1] 和 group.frames[2] 为第一层的下、上视角，依此类推。

相机编号用 1～8 的整数。时间戳使用同一时钟的秒值，不可把不同设备的帧序号当作时间戳。
同步指同一居中事件的时间对齐，不对不同相机执行透视变换。数字模板针对本项目 cam5
上沿红色手写笼号，score 为字模相似度。单帧可能误读；视频支持相邻笼号校验。
"""
from __future__ import annotations

import base64
import math
import re
import subprocess
import zlib
from collections import deque
from collections.abc import Iterable, Iterator, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from queue import Queue
from threading import Thread

import cv2
import numpy as np

__all__ = ["SyncConfig", "CageReading", "SyncedCage", "recognize_number",
           "is_centered", "synchronize_frames", "iter_centered", "iter_video"]

_DEFAULT_BAND = (0.25, 0.75)
Frame = np.ndarray
TimedFrame = tuple[float, Frame]


def _check_band(band):
    if len(band) != 2 or not 0 <= band[0] < band[1] <= 1:
        raise ValueError("center_range 需为 0 到 1 之间的 (左界, 右界)，左界小于右界")


@dataclass(frozen=True)
class SyncConfig:
    """center_range 为编号中心横坐标占画宽的比例，含边界。

    require_all=True 时只有指定相机全部到齐才返回结果。否则仅返回时间窗内
    的画面，缺失相机列在 missing。max_skew_s 限制整组最大时间差。
    period_s 为行进一笼的标称秒数，编号向左移动取负。max_missing 控制前后
    两个可靠编号之间最多补几笼，设为 0 可关闭整笼缺号推测。笼号可以连续
    递增或递减，编号的增减方向与图像移动方向分开判断。
    """
    reference_cam: int = 5
    center_range: tuple[float, float] = _DEFAULT_BAND
    max_skew_s: float = 0.20
    min_score: float = 0.70
    cameras: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7, 8)
    require_all: bool = False
    fps: float = 1.0
    period_s: float = 4.6
    max_missing: int = 4

    def __post_init__(self):
        _check_band(self.center_range)
        if type(self.max_missing) is not int or self.max_missing < 0:
            raise ValueError("max_missing 必须是非负整数")
        if not 0 <= self.max_skew_s < math.inf or not 0 <= self.min_score <= 1:
            raise ValueError("时间差应非负，相似度应在 0 到 1 之间")
        if not 0 < self.fps <= 120 or not 0 < abs(self.period_s) < math.inf:
            raise ValueError("fps 需在 (0,120] 内，period_s 应为非零有限数")
        if (self.reference_cam not in self.cameras or len(set(self.cameras)) != len(self.cameras)
                or any(not isinstance(i,int) or i < 1 for i in self.cameras)):
            raise ValueError("cameras 需为不重复的正整数，并包含编号相机")


@dataclass(frozen=True)
class CageReading:
    """单帧读数。center_x 为横向中心比例，span_px 为原图左右像素边界。"""
    number: int | str
    center_x: float
    score: float
    span_px: tuple[int, int]
    margin: float = 1.0
    alternatives: tuple[CageReading, ...] = ()
    clipped: bool = False
    weak_prefix: str | None = None


@dataclass
class SyncedCage:
    """timestamp 始终是实际选中帧的 PTS（秒），number 是可供程序使用的整数。

    reading 保留原始 OCR，完全缺号时为 None。推测结果用 is_inferred 和
    number_label 标识。estimated_center_time 是预计经过中心带中点的 PTS，
    estimated_center_x 是实际所选帧上编号的估计横坐标比例。
    """
    number: int | None
    timestamp: float
    reading: CageReading | None
    frames: dict[int, Frame]
    timestamps: dict[int, float]
    missing: tuple[int, ...]
    method: str = "单帧识别"
    is_inferred: bool = False
    estimated_center_time: float | None = None
    estimated_center_x: float | None = None
    anchor_numbers: tuple[int, int] | None = None

    @property
    def number_label(self) -> str:
        if self.number is None:
            return "待核实"
        return f"{self.number}（推测）" if self.is_inferred else str(self.number)

    @property
    def skew_s(self) -> float:
        return max(self.timestamps.values()) - min(self.timestamps.values())


def is_centered(reading: CageReading | float | None,
                center_range: tuple[float, float] = _DEFAULT_BAND) -> bool:
    """判断读数或归一化横坐标是否在指定范围内。没有读数时返回 False。"""
    _check_band(center_range)
    if reading is None:
        return False
    x = reading.center_x if isinstance(reading, CageReading) else reading
    return bool(center_range[0] <= x <= center_range[1])


def _image(source):
    if isinstance(source, (str, Path)):
        raw = np.fromfile(source, dtype=np.uint8)
        source = cv2.imdecode(raw, cv2.IMREAD_COLOR) if raw.size else None
    if (not isinstance(source, np.ndarray) or source.ndim != 3 or source.shape[2] != 3
            or source.dtype != np.uint8 or not source.size):
        raise ValueError("请输入有效图片路径或 H×W×3 的 BGR uint8 画面")
    return source


def recognize_number(image: Frame | str | Path | Mapping[int, Frame],
                     reference_cam: int = 5, *, min_score: float = 0.70, roi=None, preserve_zeros=False) -> CageReading | None:
    """识别路径、单张图或 {相机号: 画面} 中的红色编号。缺少参考路或无可靠编号返回 None。

    也接受从原始 1280×720 画面上沿直接截取的宽条图。此时中心比例相对裁剪图；
    跨相机同步请传完整画面，以保留原始位置。
    """
    if not 0 <= min_score <= 1:
        raise ValueError("min_score 超出 0 到 1 的范围")
    if isinstance(image, Mapping):
        image = image.get(reference_cam)
        if image is None:
            return None
    im = _image(image)
    height, width = im.shape[:2]
    offset, scale = 0, 1280 / width
    if width >= 2.4 * height:
        # 编号条保持字形和原始比例，左右对称补边后再换算回传入图的坐标。
        scale = min(1., 1280 / width)
        if scale < 1:
            im = cv2.resize(im, (1280, max(1, round(height * scale))))
        offset = (1280 - im.shape[1]) // 2
        im = cv2.copyMakeBorder(im, 0, 0, offset, 1280-im.shape[1]-offset, cv2.BORDER_CONSTANT)
    elif im.shape[:2] != (720, 1280):
        im = cv2.resize(im, (1280, 720))
    x0, y0, x1, y1 = (0, 0, 1280, 182)
    if roi is not None:
        x0, y0, x1, y1 = [round(v * size) for v, size in zip(roi, (1280, 720, 1280, 720))]
    region = im[y0:y1, x0:x1]
    if not region.size:
        return None
    candidates = []
    weak = None
    for number, score, left, right, margin in _read_groups(region):
        if score < min_score or (isinstance(number, str) and not preserve_zeros):
            continue
        # A faint leading digit can disappear completely at the normal threshold.
        # A second segmentation is a veto, never a second vote for this frame.
        weak_prefix = None
        if len(str(number)) < 3:
            if weak is None:
                weak = list(_read_groups(region, red_min=7))
            for code, confidence, x0w, x1w, separation in weak:
                if (confidence >= min_score and separation >= .015 and abs(x1w-right) <= 8
                        and 8 < left-x0w <= 180 and len(str(code)) > len(str(number))
                        and str(code).endswith(str(number))):
                    weak_prefix = str(code)
                    break
        clipped = left < 15 or right > region.shape[1] - 15
        left, right = left+x0-offset, right+x0-offset
        x = (left+right)*.5/(width*scale)
        candidates.append(CageReading(number, x, score, (round(left/scale), round(right/scale)), margin, clipped=clipped,
                                      weak_prefix=weak_prefix))
    if not candidates:
        return None
    candidates.sort(key=lambda r: abs(r.center_x - .5))
    return replace(candidates[0], alternatives=tuple(candidates[1:]))


def _align(frames, timestamps, cfg, reading):
    """在包含参考相机的窗口中优先保留最多通道，再最小化相对参考时刻的偏差。"""
    ref = cfg.reference_cam
    available = {i:float(timestamps[i]) for i in cfg.cameras
                 if frames.get(i) is not None and i in timestamps}
    if ref not in available:
        return None
    if not all(map(math.isfinite, available.values())):
        raise ValueError("时间戳必须是有限的秒值")
    t = available[ref]
    eps = cfg.max_skew_s + 1e-9
    windows = [[i for i, v in available.items() if start <= v <= start+eps]
               for start in available.values() if start <= t <= start+eps]
    keep = min(windows, key=lambda ids: (-len(ids),sum(abs(available[i]-t) for i in ids)))
    missing = tuple(i for i in cfg.cameras if i not in keep)
    if cfg.require_all and missing:
        return None
    return SyncedCage(reading.number if reading else None, t, reading, {i:_image(frames[i]) for i in keep},
                      {i:available[i] for i in keep}, missing)


def synchronize_frames(frames: Mapping[int, Frame], timestamps: Mapping[int, float],
                       config: SyncConfig = SyncConfig()) -> SyncedCage | None:
    """立即检查一批画面，cam5 居中时返回同一时间窗口内的画面。

    frames 和 timestamps 使用相同的相机号。返回图像引用，调用方重用缓冲区时请先拷贝。
    没有参考时间、未居中或严格模式缺路时返回 None。单批没有前后文，
    不能补号。需要补号和去重时请使用 iter_centered 或 iter_video。
    """
    reading = recognize_number(frames, config.reference_cam, min_score=config.min_score)
    if not is_centered(reading, config.center_range):
        return None
    return _align(frames, timestamps, config, reading)


def _ordered(source):
    previous = -math.inf
    for pts, frame in source:
        pts = float(pts)
        if not math.isfinite(pts) or pts <= previous:
            raise ValueError("每路时间戳应为严格递增的有限秒值")
        previous = pts
        yield pts, frame


class _Cursor:
    """保留参考时刻前后两侧的候选帧，不复用已选中的帧。"""
    def __init__(self, source):
        self.source = iter(_ordered(source))
        self.ahead = None

    def nearest(self, t, limit):
        before = None
        if self.ahead is None:
            self.ahead = next(self.source, None)
        while self.ahead is not None and self.ahead[0] < t:
            before = self.ahead
            self.ahead = next(self.source, None)
        choices = [v for v in (before, self.ahead) if v is not None and abs(v[0]-t)<=limit+1e-9]
        if not choices:
            return None
        chosen = min(choices, key=lambda v:abs(v[0]-t))
        if chosen is self.ahead:
            self.ahead = None
        return chosen


@dataclass
class _Point:
    """只在参考路保留帧，确认缺号后才按时间顺序读取其余相机。"""
    t: float
    image: Frame
    reading: CageReading | None
    velocity: float | None = None


def _local_velocity(point, samples, cfg):
    # 同一组红字在相邻帧上的实际位移，单位为画宽/秒。排除换笼跳变。
    rates = []
    for t, reading in samples:
        dt = t - point.t
        if not dt or abs(dt) > .46*abs(cfg.period_s):
            continue
        speed = (reading.center_x - point.reading.center_x)/dt
        if .4 <= speed*cfg.period_s <= 2.2:
            rates.append(speed)
    return float(np.median(rates)) if rates else None


def _passages(source, cfg, history):
    """每次经过中心带挑出最近的一帧。history 在两次经过之间保留参考帧。"""
    mid = sum(cfg.center_range)/2
    recent = deque()
    previous = best = None
    alternatives = []
    last_in_band = -math.inf
    last_saved = -math.inf
    # 默认 1 FPS 全保留。高帧率时仅对回溯缓存降采样，正常识别不降采样。
    spacing = min(.25, .5*abs(cfg.period_s)*(cfg.center_range[1]-cfg.center_range[0]))
    for t, image in _ordered(source):
        reading = recognize_number(image, min_score=0) if image is not None else None
        tracked = False
        if reading and previous:
            pt, prior = previous
            tracked = (t-pt <= 1.6/cfg.fps and prior.score >= .60
                       and abs(reading.center_x-prior.center_x-(t-pt)/cfg.period_s) < .08)
        previous = (t, reading) if reading else None
        if reading and reading.score >= .60:
            recent.append((t, reading))
        inside = (is_centered(reading, cfg.center_range)
                  and (reading.score >= cfg.min_score or tracked))
        if best and (not inside or t-last_in_band > 1.6/cfg.fps):
            best.velocity = _local_velocity(best, recent, cfg) or best.velocity
            yield best, alternatives
            alternatives = []
            best = None
        while recent and recent[0][0] < t-abs(cfg.period_s):
            recent.popleft()
        if image is None:
            continue
        point = _Point(t, image, reading)
        if cfg.max_missing and t-last_saved >= spacing-1e-6:
            window_s = (cfg.max_missing+1)*abs(cfg.period_s)*2
            while history and t-history[0].t > window_s:
                history.popleft()
            history.append(point)
            last_saved = t
        if inside:
            last_in_band = t
            # 严格模式：最居中的帧可能恰巧缺路，保留同一次经过的备选帧。
            if cfg.require_all:
                alternatives.append(point)
                alternatives.sort(key=lambda p: abs(p.reading.center_x-mid))
                del alternatives[8:]
            if best is None or abs(reading.center_x-mid) < abs(best.reading.center_x-mid):
                best = point
                best.velocity = _local_velocity(best, recent, cfg)
    if best is not None:
        best.velocity = _local_velocity(best, recent, cfg) or best.velocity
        yield best, alternatives


def _crossing(point, cfg):
    mid = sum(cfg.center_range)/2
    return point.t + (mid-point.reading.center_x)/(point.velocity or 1/cfg.period_s)


def _gap_frames(left, right, history, cfg):
    """根据两端速度估计缺号居中时刻，只交付中心带内有真实画面的笼位。"""
    if not cfg.max_missing or left is None:
        return
    a, b = left.reading, right.reading
    steps = abs(b.number-a.number)
    if not 2 <= steps <= cfg.max_missing+1 or min(a.score,b.score) < cfg.min_score:
        return
    # 左侧编号刚进入中心区就被遮挡时，稍后离开中心区的帧仍可能提供速度。
    if left.velocity is None:
        samples = ((p.t, p.reading) for p in history if p.reading and p.reading.score >= .60)
        left = replace(left, velocity=_local_velocity(left, samples, cfg))
    t0, t1 = _crossing(left, cfg), _crossing(right, cfg)
    dt = t1-t0
    if dt <= 0:
        return
    period = dt/steps
    # 检查笼号跨度、名义速度和实测速度是否相符，防止停车或跳号造成误补。
    speeds = [abs(p.velocity) for p in (left,right) if p.velocity is not None]
    if not .65 <= period/abs(cfg.period_s) <= 1.35:
        if len(speeds) < 2 or abs(period*sum(speeds)/2-1) > .20:
            return
    if speeds and abs(period*sum(speeds)/len(speeds)-1) > .45:
        return

    # 将首尾速度归一化，积分后的总行程恰好等于编号跨度。速度不足时匀速插值。
    v0 = 2*speeds[0]/sum(speeds) if len(speeds)==2 else 1.
    dv = 2*(1-v0)
    direction = 1 if b.number>a.number else -1
    motion = 1 if cfg.period_s>0 else -1
    mid = sum(cfg.center_range)/2
    for j in range(1,steps):
        fraction = j/steps
        # 解 v0*u + dv*u²/2 = fraction，u 为归一化时间。
        u = 2*fraction/(v0 + math.sqrt(v0*v0 + 2*dv*fraction))
        target = t0 + dt*u
        candidates = []
        for point in history:
            if not left.t < point.t < right.t or not t0 < point.t < t1:
                continue
            f = (point.t-t0)/dt
            # 消除积分计算带来的末位浮点误差，保留闭区间两端。
            position = round(mid + motion*(steps*f*(v0 + .5*dv*f)-j), 12)
            if is_centered(position, cfg.center_range):
                candidates.append((point,position))
        if candidates:
            yield a.number+direction*j, target, candidates


def _events(streams, cfg):
    ref = cfg.reference_cam
    if ref not in streams:
        raise ValueError(f"缺少参考相机 cam{ref}")
    cursors = {i:_Cursor(streams[i]) for i in cfg.cameras if i != ref and i in streams}

    def align(point):
        frames, stamps = {ref:point.image}, {ref:point.t}
        for cam, cursor in cursors.items():
            pair = cursor.nearest(point.t, cfg.max_skew_s)
            if pair is not None:
                stamps[cam], frames[cam] = pair
        return _align(frames, stamps, cfg, point.reading)

    # 只缓存参考路，限制长时间无编号时的内存占用。其余各路游标按时间向前读取。
    history = deque(maxlen=128)
    left = None
    for right, alternatives in _passages(streams[ref], cfg, history):
        for number, target, candidates in _gap_frames(left, right, history, cfg):
            selected = None
            for point, x in candidates:
                group = align(point)
                if group is None or (selected and abs(selected.timestamp-target) <= abs(point.t-target)):
                    continue
                selected = replace(group, number=number, is_inferred=True,
                                   method="缺号推测，待核实", estimated_center_time=target,
                                   estimated_center_x=x,
                                   anchor_numbers=(left.reading.number,right.reading.number))
            if selected:
                yield selected
        # 游标不可回退，按时间顺序读取后按居中程度选取一组。
        group = None
        choices = alternatives or [right]
        rank = len(choices)
        for i, point in sorted(enumerate(choices), key=lambda pair:pair[1].t):
            if i < rank:
                candidate = align(point)
                if candidate is not None:
                    group, rank = candidate, i
        if group is not None:
            if group.reading.score < cfg.min_score:
                group.number, group.method = None, "轨迹居中，编号待核实"
            yield group
        left = right
        history.clear()


def _at_center(event, period):
    return event.timestamp + (.5-event.reading.center_x)*period


def _verified_events(events, cfg):
    """保留原有的相邻纠错逻辑，不让推测值再次充当锚点。"""
    last = pending = None
    interval = abs(cfg.period_s)
    for current in events:
        if pending:
            if (last and not pending.is_inferred and not current.is_inferred
                    and last.number is not None and current.number is not None
                    and abs(current.number-last.number)==2
                    and last.reading.score >= cfg.min_score and current.reading.score >= cfg.min_score):
                left, mid, right = (_at_center(g,cfg.period_s) for g in (last,pending,current))
                if max(abs((mid-left)/interval-1), abs((right-mid)/interval-1)) <= .30:
                    expected = (last.number+current.number)//2
                    if expected == pending.number:
                        pending = replace(pending, method="邻号校验")
                    else:
                        pending = replace(pending, number=expected, is_inferred=True,
                                          method="邻号推测，待核实", anchor_numbers=(last.number,current.number),
                                          estimated_center_time=(left+right)/2,
                                          estimated_center_x=pending.reading.center_x)
            last = pending if not pending.is_inferred else None
            yield pending
        pending = current
    if pending:
        yield pending


def iter_centered(streams: Mapping[int, Iterable[TimedFrame]], config: SyncConfig = SyncConfig(),
                  *, verify_neighbors: bool = False) -> Iterator[SyncedCage]:
    """按编号相机的居中位置对齐各路已采样的帧流，每次连续居中选最靠近范围中点的一组。

    streams 为 {1: [(时间戳秒, BGR帧), ...], ...}，也可传迭代器。
    输入应已按 config.fps 等间隔抽样。要求共同时间基准，帧内容在使用期间不可变。
    默认等到后一个可靠编号出现，按编号顺序和移动速度回找缺笼的实际帧。
    只在有前后依据和居中画面时补号，不能提前预报，也不在片头片尾外推。
    verify_neighbors=True 额外等待一个事件，校验已有但可能读错的中间编号。
    推测结果的 is_inferred 为 True，原始读数 reading 可能为 None。
    若要关闭全部推测，设置 config.max_missing=0 且 verify_neighbors=False。
    立即处理单批画面请用 synchronize_frames。
    """
    events = _events(streams, config)
    yield from (_verified_events(events, config) if verify_neighbors else events)


def _timed(stream, duration):
    start = None
    while True:
        item = stream.read()
        if item is None:
            break
        if start is None:
            start = item[0]
        if duration is not None and item[0]-start >= duration-1e-6:
            break
        yield item


def iter_video(root: str | Path | Mapping[int, str | Path], config: SyncConfig = SyncConfig(),
               *, start: float = 0, duration: float | None = None,
               verify_neighbors: bool = True) -> Iterator[SyncedCage]:
    """从录像目录（cam1–cam8 或 cam01–cam08）或 {相机号: 路径} 提取居中事件。

    默认每路 1 帧/秒，start、duration 是相对录像起点的秒数，返回原始 PTS 秒。
    缺号回找使用最多 128 张参考帧，默认 1 FPS 全保留，高帧率时约每秒保留 4 张。
    缺路在 missing 标记，严格模式下目录缺路会报错，某一帧缺路会跳过。
    若提前退出遍历，请用 contextlib.closing(iter_video(...)) 确保及时关闭解码器。
    """
    if not 0 <= start < math.inf or (duration is not None and not 0 < duration < math.inf):
        raise ValueError("start 应非负，duration 应为正数")
    if isinstance(root, Mapping):
        files = {i:Path(root[i]) for i in config.cameras if i in root}
    else:
        files = _discover(Path(root), config.cameras)
    for i in config.cameras:
        if i not in files and (config.require_all or i==config.reference_cam):
            raise FileNotFoundError(f"找不到 cam{i} 录像")
    with ExitStack() as stack:
        streams = {}
        for i, path in files.items():
            if not path.is_file():
                raise FileNotFoundError(path)
            decoder = _Stream(path, config.fps, start)
            stack.callback(decoder.close)
            streams[i] = _timed(decoder,duration)
        yield from iter_centered(streams, config, verify_neighbors=verify_neighbors)


def _discover(root, cameras):
    files = {}
    for i in cameras:
        candidates = [p for name in (f"cam{i}", f"cam{i:02d}")
                      for p in (root / name).glob("*") if p.is_file()
                      and p.suffix.lower() in (".mp4", ".avi", ".mkv", ".mov", ".ts", ".m4v")]
        if not candidates:
            continue
        if len(candidates) != 1:
            raise ValueError(f"{root} 下 cam{i} 应有一个视频，实际找到 {candidates}")
        files[i] = candidates[0]
    return files


class _Stream:
    """保留原始 PTS。独立消费 stderr，避免视频管道和时间戳管道相互阻塞。"""

    def __init__(self, path, fps, seek=0):
        from imageio_ffmpeg import get_ffmpeg_exe
        self.seek = seek
        cmd = [get_ffmpeg_exe(), "-nostdin", "-hide_banner", "-nostats", "-copyts",
               "-threads", "1"]
        if seek:
            cmd += ["-ss", str(seek)]
        vf = "showinfo=checksum=0"
        if fps == 0:
            cmd += ["-skip_frame", "nokey"]
        else:
            # 锚定各路首帧，每个媒体时间区间只取一帧，容忍毫秒级 PTS 舍入。
            vf = (f"select='isnan(prev_selected_t)+gt(floor((t-start_t+0.001)*{fps}),"
                  f"floor((prev_selected_t-start_t+0.001)*{fps}))'," + vf)
        cmd += ["-i", str(path), "-map", "0:v:0", "-an", "-filter_threads", "1",
                "-vf", vf, "-fps_mode", "passthrough", "-threads", "1",
                "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.meta = Queue()
        self.warnings = deque(maxlen=4)
        self.thread = Thread(target=self._log, daemon=True)
        self.thread.start()
        self.stats = dict(path=str(path), frames=0, first=None, last=None, gaps=[])

    def _log(self):
        try:
            for line in self.proc.stderr:
                m = re.search(rb"pts_time:(\S+).*?\bs:(\d+)x(\d+)", line)
                if m:
                    self.meta.put((float(m[1]), int(m[2]), int(m[3])))
                elif re.search(rb"premature|error|invalid|corrupt|failed", line, re.I):
                    self.warnings.append(line.decode("utf8", "replace").strip())
        finally:
            self.meta.put(None)

    def read(self):
        item = self.meta.get(timeout=60)
        if item is None:
            code = self.proc.wait(timeout=10)
            self.stats["warnings"] = list(self.warnings)
            if code or (not self.stats["frames"] and not self.seek):
                raise RuntimeError(f"视频解码失败 {self.stats['path']} {list(self.warnings)}")
            return None
        pts, w, h = item
        raw = self.proc.stdout.read(w*h*3)
        if len(raw) != w*h*3:
            raise IOError(f"帧不完整 {self.stats['path']} @ {pts}")
        s = self.stats
        if s["last"] is None:
            s["first"] = pts
        elif pts < s["last"]:
            raise ValueError(f"时间戳回退 {s['path']} @ {pts}")
        elif pts - s["last"] > 1.6:
            s["gaps"].append([s["last"], pts])
        s.update(frames=s["frames"]+1, last=pts)
        return pts, np.frombuffer(raw, np.uint8).reshape(h, w, 3)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.thread.join()
        self.proc.stdout.close()
        self.proc.stderr.close()


@lru_cache(maxsize=1)
def _templates():
    raw = zlib.decompress(base64.b64decode(
        b"eNp9WluLJMl1jqyoruiGVsdYXsw8FBWLLVlm1suM5qKZ1dZmzGikXesCNottMNhibLBX+EUtjKAMRWa2+6FfjPofrP9KNAV"
        b"uP6n+QhQFWy/GFU0/VC6kMnzOichL9YxdD4eZqs6IE+fyne+cyORe7qWvvF/6KvcXvozi3FfKG1/JPVFLb3PPvROeKcf04C"
        b"fScM/yUvLCvThJDBszEPdZUrBHjDP2hg1Z9xnhFyP20sOW1pf8FZuy3GncsU6WxdjSAtywGRP4pyeMOyYL+I5ZJhk7xSXDJ"
        b"y+G38X/Oabwj7QVE3ZjJxN+ZWcTebayk3GyNpOKe+9ZYnEJg8+9hEVhseOD1DDpnfeXvnRhbdgyr4R3uV/4WnnLcpbg8kFY"
        b"NmHcKjADbDZKWQmaKzBTnfOdEXMmDKuYvLJ4ttKLSzOt+BLF1kwzcV3DU0nNpGU1Ez9jYuvDR8M+KR55ykQRzm1BxcYQU1x"
        b"3hj+VqCRqevRxJi7MvBLLYl7yZZGWfFukuE86F2tb6/yG7Ksr1vkD3OME7GySbyg4Y+n9Ne59i2Lt6ygW6PQzX0pf+JL+RU"
        b"LDMV1eJ96w5yyEwgosJG6NfpFs2LFlv0XxP2xiExAuWbJxCf7MMrXBZa98CXuDDX8/txhFoJ2jMNOwD2hj8hpFyX2hXYKRB"
        b"UI65gtZMW9DrGWJ1AaMj7vXZLrc76LwfoPRe+YtPlCIkumCBwFKK/iOJb+nHA8R7KICEOJ0ZFQwRDc5X+AfKH8T/gq+g0UH"
        b"nwhQx2j8H3x/7mw/LMjCdz4qLoZhnHyT1xAtTQKhuMEtVsHmpa5BM13COXMLhvIOj2lljWevGH8AgahKfNCnCr40oEsGIZE"
        b"4XmHs0H4QKymDH3ImNgzss/AUqUXyzQRWh4RetklOPrmN7m8Piuem04Ykh4esKod/BqsqA/toA6rkRlZo0Clfm2wq1kX+ux"
        b"jG4IfrLpJBvAAISO7lNSYD5FjY2/st+m7b812dB99dNCqAIPgxBx8lsGaVR4GJA9mDxqGshe/gf5j7nSsoZRxoAec+YRrCR"
        b"mN++/bwrehpQWaQwekrPHyRF6OHmAKVKjiZ2rTZp2N+X3iTzvimGFPi58ecEMOjDyXkmK5l77SNiKeBI8eU850fUMB3Rjvx"
        b"Kg8KbjwiLXrUsDlCwGnALkppMHIBRuZFAK4oOEu+wdFSFOwan0dREqTFJKfNKP5oxyXaJ6YfO/pTjHMAAdAtwwioKX+C2Jq"
        b"JTyh4VpgqbeQnYBmIl5oNfsAxaQFgFtapE+aM7GkWCsKjUASG+NQj+ClBPFBg/Zo9BTcCbKG+oKXL52JndNUqAKlcgNiZyT"
        b"y5duP8ig6XQEDAcc0ghYQHhcEz6OCrqhT/GSzVmesUnUilAOvAMQNdc8KDOpFgZAXFwqIfO1RcBIgodVsZQ+miNCbMKGH3w"
        b"acqVEFBGX5hy4lk7k13+FFbCN9ngwgQEgIZoaYeTAXgncmrsPCVc7KtOxPUt6ugWBGhjIHmkI54dFEPfiwt4CY9XacycS+7"
        b"bamWTEI2dp8knDDf3DrFv8c9+XtTZTXC7ynWUiYsBBw5CxabhbJDAmJrCm4AcMK8GKSkOaKiq7U8K0t5EYrVbE+BDh+BKED"
        b"wBNAZfpR8yTTEKftXJy7ZqRvRJiecvTkdiYs6AgtABFKAVoUgTgc/JTCeT0ThSiHh8b0IizV0GlQ4xn/rKoC3dxk7+CSmvK"
        b"SqbRBbMBAheMZweLJ93IoQXkJwYOpCIAAUDH6MPAHr4MZWqTyzp5NYCGwAv2mvYCsMcdVWlYqNnmoEATia05hUwWKReVx8X"
        b"c3FttAU7LNkV0Cwr+1YLQ0WykK6wcetzW2pIMxsMHcRwiye+wUaguAimB3yguL88AMOuQSnAGzBohMyK+PrEuKnIGcAq1mc"
        b"l2OdbCzsvTFjYBugKdSdYvCSw96FxjyZT2RhXfBY2JZF3ndvrw5yTCTC2aPHUNUxTgFb8pjaBWW1nomdDfAEnDOfR87zm8R"
        b"VqcDKCO7hutZLA1kNrOeUjiwLgfqi0gXUJmUhcClvgttu3ATxvARcgj//PpZUYDMLm6VibTSatkGUPTHnG5umfFHOFRZheB"
        b"oY7kdG/VcCW5gESYV0QOQUsjnaW9HedSy+AGFM3nI48hbR/rw0/CkcH9mux8zC3xUwCsxZwAswJhR0WErY8DQIWBmfLhH+D"
        b"f+rlofhX4qOR/p2x7gtYr7CfCFSCxBds+Gv+xWGmNIW44AvYri+SzT+tPzjnmGAwSDQSKQCjPTVRLw7AUTtqsZaYpErFgd/"
        b"SXpQ6UF9M0SPtE+pXdgvxR/mwJ2ReAbOAws+wTMVhC2QpmB4hZQuB+vHQxfgEYEqhyRz85rwGCqwNqMHWLkcmS4FGh6SvBH"
        b"XoNSmyjPWEPc5aqA50UCkO3+OT1ukZRYrDLgO2U8wfN/mIG5tRq5GUgFVEC3zgMVEAgcAYyqxJDoIJB2JW2AyGD7E9gr8i9"
        b"AYgHr8U1KTV1TMOHreSLR9cHp/bwm28WFvZE8lPHP4ilgaWIYMDn+mijfzAWyZHic3hbrPbgr5gt3CnnAm4Fo7Kr7Ev0HpV"
        b"0FZJM3IPjHZeVyKvIw5YJGgl4AOKdIYahLR5qo4+pELP1GQ7KzMz25DaUfwa5KzEfqeWDviTBXGtBl+kU74yk4n4qqe691y"
        b"jyFeQm2Dps6aO5F6jKBzyFjBPq96RKUn0Ik7qzO+c1qfr8sscjwotwR/EEbcDZ8h3Bg0aWg/wHsfOfFlaChXNlOfhVpUYy+"
        b"5H7/MJO/BImFDippAugjNI1XAZgmboLs/YbQNp4xCMIaEQsSZW/EbAPbJCbewNxFG+pybEkshCaqwjwYpkhbqn6AlOe6qFo"
        b"sWGgfeM0Qb0aeqIw7sfDV8hWEfMcslazZ5kayL6Qu+KGYvxHkRiTJ8ZpSjexBh+BNKkJw6aPlbFltgHZgatjOgF+YLoUO0b"
        b"U5ZBTg6/EWqFqsq1Zu2hyP7QhYZOojat3Rb+IlZDE9nenfuc999MA/qtv34P0SgzMO/kWO2MicgivH95AoEvyqm98VZMRvL"
        b"3po1YG73dBxsHOgG8xCeiKxeeYJ/vY9rE6JLb8Tyghg21VA2/LvxSWLs9IQbOzsRhZ2pxsiNBUx52tT0ThDVvzd6FTAslcu"
        b"y66iwmOgGqTHsd0bNk51VmoeSSsVH2uHn6svkxqoJCMq2dCJWDhuw/pH9ReLe3yvslgis+FbENQRohLQEJyEcU4gQjNKGIA"
        b"3bRMQ1F1q2CvUfno7HyZWZjvmVmfecTvAFyeDShEeuOH5bHL6m3CIgFDRv8ubrSgo4wpivzORe4JugdcA1PAjBE/XAw5/Pp"
        b"2IB2y4Xtd8LmdLegaU7AQeHf3P0umWioPQ+pHEXqldmxH9j2i6LMhRfrILAWyp28JrSFWwABR972xAtBOVN5Yyb8lsDzGNt"
        b"M2ywiI/Z5D1yMPXIbTdSIZjUbRvSTjR6grpYe/CjUCmQ+GLzAk9b36Vk/+hUmqFMVA7UD7Oewc+IJD3qzTkivYUYLBJahOo"
        b"2/jukN/GW0O0e/JAiNWrX9LNTcVPou+dGCjCFSKVBjEOiUfCHTb0m2oWtnWgPeO6BhZnAweKwSDsshgaO6SA4Dz4jLIL6h7"
        b"HAm3N3Gdo2EhYDOUt2VbA5+EjZ4d+eHDNrSFCuhoSVok3TWzTiXjfStjvvHzzOXZPQlV4SWgczUMKS59NeFUNzVppsDql08"
        b"CxWC1CmsQ6WlCsaL/zKR9PZMJSorLpEZ1PxBkMdPD/ll81wrAhTA4izkqrOue9X8k6osIByo+8i6QDOtPi6yti1ZZEaofo0"
        b"8/Bbl1aBr+yMnCe3NtU08wBPFAffb4YcJjyI7LYbpaZ9DA/CpDhnQuxSVujWtD4mVcRrqnNdRTO9BmvWNNcHzzCzqggmiA+"
        b"OpmU0JDJvH5mvCuIB2Lvr4vChDD3K1tJYQ3mIB5VfrctUL4iTElO3pZ8A29Nz4BNZLkMv6M3Bs70Jjw0EL+/qAr9TwHaFTA"
        b"MsF3lx9GEctS5sPcWeaB6wm5qynWtnUy1Hpg6EuAM4a/QAkgA7qlWda/ZFjAqyPh4elcI/7OgQlIT8/JZKgrbsMeZwgXMEU"
        b"ODcTqd8U6Qz/q7GaGvSChqjOQ7mKEPN6MNAIStZOs8J5RuGHaPluqwz6B/VHKMlZTdupNib6gQeAqg4Rgh/C7YCdFLTQLOy"
        b"RRw2qeAgGjOC20Yf4AQjhRBHPh1G6nR4fDAM1h0NMKE8b20K4rZqNWeDTwT0EYEdQgG8cjM5YvvtfhIjLCJjzlTDmerRQ0R"
        b"fpw1FaWPuedh7E2pxsBrZHMvwJOdElAG0+APkgBipRczleIQEHknoWkWXbYMFJ/qKzYndEyqOnudhcrC1dc0vm4Yma7AFfq"
        b"hTf7ZzKk9AaH5b5rFYWVkOXwcsrdknFrjtr6w8YRYIbnJlxxO+rJuCfGOriWS9NpBo9ugFbdYR0HLejHbh3C4DELUyQ9qfs"
        b"lsnNbspT+QiTBWlPXjePFiH8CDf3qdmqpeXsRfMrLw+KxG58RLDs9Ez7dewBfslhRl1Sps4BC6u3SBjzy2fs+eGT9kTI1L2"
        b"L06q4u890hDNRo8xi3JdfKfpnBzVQ9CillszgeguUODtxVds8ogvzAt9ScM1wLXRQ0ltBJbuTFz2O0lEizIOdMHS+vy21Gq"
        b"98tOmvZBOPGF5x67s27jWFdV5gLRmZoRhOHpay0s7q9DVjf3C9Qn6u8xySEmdAQ4rndw4pc5cpRtMlfbwYS0w+pMtRGCyKS"
        b"d6sfYpDlhokAC8DfgUPJdKYU+zkYBeY0KQDccVJdocqEYuNrgEmfKXvVir8sXGpZDfVpG/VWGrE+Q8RNPKoycNKroajGxru"
        b"uUJA7iOR61bzwsLsZmfR44sHtLtDwuDFkM3OSFPiA7QHCD8qA3xzw4HwC3sB4hhOgr/LjQDf9O1HL92Mx3GK4z8LY34MOwd"
        b"5jtGhIIXukL64u7eDculKWXyB92lVF/c+cSCQY17mRNXhCBj4nl/iAQ0G/soF+sZzgOo36LRI13RdfdEOFkY/FvInmm4QKV"
        b"wUayBqRi2OKiu95UiVUrxrXhXQDcwNm8m3FftHWBsWzu8pnIZMpz/BFXBBiBQdLyAYH6/7qLZWLhgytupBXbgTPxxN6Vq74"
        b"Tq5uInDN7D3RQevshpTOTCuaE3mXcdP6JQT+TJLbT9HNv+i1UdZhVYzpEk6gJKqSgO/6FS2yv4bWvqCuAgbyLVhA0BZFovx"
        b"puTOlyuwuYloA7vBXGA8oqqCymKj0dbVXE6BbtzDGLA1cO/oCuFub+4rmb6+qxyastqJ7csw8EiUg2jc76r8ry9IlJhKVhl"
        b"+M/RTLs2rug2K1m9u6GZsB6ovzz8PF63XcSErvXyiiwAuQpmmAPXyVNx43J10VyY4oUQxiTg+S/2h4/9MWRIn68SWPEy3Jf"
        b"0LJDjPPZQU6XDyDHYQQd2Cnjjai3W6LHbKFQIsnAdqcPeo9cNFl7a9mqxzi83tp6LjcFZD6FiLIB6u47jFwiYjB0+pSYWoS"
        b"DM17Rfrsn94Sa6anTKff9yEBVAPJ+0V8Sh9yKmTldE+0HaZigFKWIGZOZhqnG8gylt4j1nqNr9K1gvdmWeXwNjoVhrundhD"
        b"39Ii2FrTSKoD9veVDmUwwyg2mWNT9tbWQgZsJpwh59WTi5h72Z6SgUAwhHqOF+5VIHQKnFOyTM3180xNVWD6mhKoyuIxXh5"
        b"GOMBzyci580izBTdkFwjdk/Y0RN6O6GCSoR5CY656LXRCvGtnYsiwgPaE+Ii2YWofZrJDUVlYKf6Dp5Tl4o3FWkGzfNcN5C"
        b"FuuXm6HvtvSHsfVup3rZt906db7jnplsQ0tzhyOe9d9wd791lbyJa7V+uhlvko8+69xRwyupZMwDOwlxEte1tv8ARERqzwT"
        b"+1XKt5yaWnZ04jXMLC3pyu3a88okqMCNjzGGZRKJJNOQjOCuNkQq6gB//rprMOw+CqvXXIunQfCuhQ8rai5eH+Bm3+uo9HO"
        b"G89j8yuM3fWU0A150rwzmz489lUnJvZVJ6bMpW9i0DYzHz27tleMykqjj6O7080xZFqAw8DSWxvySyU6r0yQkUcwnf07/Rz"
        b"EL2CuAGytdzEmRKlO0WYigvQSAwKyrdj89K9RnXdzm1WAbtr2Yc05Pv0sgsa5At6AaYRRjdQZAOkAdsDLS7X7RDIhN4OZ29"
        b"g1X/ce7oIJQyv0PNMYMeK43Z9Gacs8HTRFCPcPfl2IDz/v5C2GejJru/B0eSvaamyqZwZEs8sQzzK5brs3rIp49tFgWzR8B"
        b"AC4AO/R0XeFjHlSt+9JUIzD6wlyfuxwuyZW/XNHYGMo7+S6DQyPJzmp1jssgBPweZUPDoWgWUEib3eNCtGlguU6+hll9+xU"
        b"Ni8bolojOjIVwVup7AWkLsdSx53Z+wqeb73Rkjv9Zz4toOlt5mEST68wyn7dLN7xSMOk+r4Lh85Ca8rT2N73BcY5+Cxy03Z"
        b"DRzLPXqsESJEkfzJW5p3CLiKyC4jzkY6yeN7WMD0vxM92r0Os3mH6N6OuYkviIQx1x+2296h2W8vQRuco/r4lkgF9se93zZ"
        b"Yq3kvQ6MIlI1KAmDzH90Jzb4C3bbdSyPnFOw5Pq2KwX+0ORMTp9dMMwUxu2gHqHc+q2Lyv7iyzt4="
    ))
    rows = np.frombuffer(raw, dtype=np.uint8).reshape(-1,62)
    masks = np.unpackbits(rows[:,2:],axis=1).astype(np.float32)
    return rows[:,0], rows[:,1]/75, masks / np.linalg.norm(masks,axis=1,keepdims=True)


# cam5 上沿红色手写数字。字模从本次录像中按单个数字标注，包含上沿截断的样本。
def _glyphs(im, red_min=11):
    b,g,r = cv2.split(cv2.GaussianBlur(im, (7,7), 0))
    mask = ((cv2.subtract(r,g) >= red_min) & (cv2.subtract(b,r) < 18)).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((4,4),np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((11,7),np.uint8))
    _,_,stats,_ = cv2.connectedComponentsWithStats(mask)
    spans = []
    for x,y,w,h,a in sorted(stats[1:].tolist()):
        if a < 100 or w < 5 or w > 150 or y > 160 or h < 7:
            continue
        # 裁切或反光会切断同一笔画，合并水平重叠或仅隔 1–2 像素的碎片。
        if spans and x <= spans[-1][1]+2:
            spans[-1][1] = max(x+w, spans[-1][1])
        else:
            spans.append([x,x+w])
    result = []
    for x,end in spans:
        strip = mask[:,x:end]
        if strip[:4].any() and not strip[90:115].any():
            strip = strip[:90]
        _,y,w,h = cv2.boundingRect(strip)
        if not 30 <= h <= 178 or w > 148 or y > 120 or h < w*.36:
            continue
        sample = mask[y:y+h,x:end]
        if sample.mean() < 0.1 or sample.sum() < 235:
            continue
        small = cv2.resize(sample*255,(20,24),interpolation=cv2.INTER_AREA)
        result.append((x,end,w/h,(small>115).astype(np.uint8)))
    return result



def _read_groups(im, red_min=11):
    labels, aspects, bank = _templates()
    parts = []
    for x,end,ar,m in _glyphs(im, red_min):
        if not parts or x-parts[-1][-1][1] > 108:
            parts.append([])
        parts[-1].append((x,end,ar,m))
    for digits in parts:
        if len(digits) > 3:
            continue
        code, quality, margin = "", 1., 1.
        for _, _, ar, m in digits:
            vec = m.ravel().astype(np.float32)
            sims = (bank * vec).sum(1) / max(1,np.linalg.norm(vec))
            sims -= np.minimum(.45, .25*np.abs(np.log(aspects/ar)))
            k = sims.argmax()
            code += str(labels[k])
            quality = min(quality, float(sims[k]))
            margin = min(margin, float(sims[k] - sims[labels != labels[k]].max()))
        yield (code if code.startswith("0") else int(code)), round(quality, 3), digits[0][0], digits[-1][1], round(margin, 4)
