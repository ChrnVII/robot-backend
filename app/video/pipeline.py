"""低延迟管线原语：最新帧槽位、订阅者队列、跨线程广播。

三个组件的职责边界：

- :class:`FrameSlot` —— 解码线程与推理线程之间的解耦点，只保留**最新一帧**；
- :class:`ViewerClient` —— 单个浏览器的定长队列，溢出即丢并标记需要重同步；
- :class:`CameraBroadcaster` —— 订阅者集合，从拉流线程安全地广播到事件循环。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections import deque
from typing import Any

from app.video.codec import FLAG_KEY, FLAG_RST

logger = logging.getLogger(__name__)


class FrameSlot:
    """只保留**最新一帧**；可选环形缓冲保留最近 N 帧供“居中十帧窗口”取用。

    这是「推理慢不会拖垮视频」的关键：推理线程偶尔卡一下，中间帧直接丢弃，
    下一轮拿到的还是当前最新帧，永远不会出现越来越长的积压。
    """

    def __init__(self, ring_capacity: int = 0) -> None:
        self._cv = threading.Condition()
        self._frame: Any = None
        self._pts_ms = 0
        self._src_pts_ms: int | None = None
        self._fresh = False
        self.dropped = 0
        # 环形缓冲：capacity=0 表示关闭（旧链路零开销）。元素 (frame, pts, src_pts, seq)。
        self.ring_capacity = max(0, int(ring_capacity or 0))
        self._ring: deque | None = deque(maxlen=self.ring_capacity) if self.ring_capacity else None
        self._ring_seq = 0
        self.ring_overwritten = 0

    def put(self, frame: Any, pts_ms: int, src_pts_ms: int | None = None) -> None:
        with self._cv:
            if self._fresh:
                self.dropped += 1        # 上一帧还没被取走就被顶掉了
            self._frame = frame
            self._pts_ms = pts_ms
            self._src_pts_ms = src_pts_ms
            self._fresh = True
            if self._ring is not None:
                if len(self._ring) == self._ring.maxlen:
                    self.ring_overwritten += 1
                self._ring_seq += 1
                self._ring.append((frame, int(pts_ms), src_pts_ms, self._ring_seq))
            self._cv.notify()

    def take(self, timeout: float = 0.5) -> tuple[Any, int, int | None] | None:
        """返回 ``(frame, pts_ms, src_pts_ms)``，超时返回 None。"""
        with self._cv:
            if not self._fresh:
                self._cv.wait(timeout)
            if not self._fresh:
                return None
            item = (self._frame, self._pts_ms, self._src_pts_ms)
            self._frame = None
            self._fresh = False
            return item

    # ------------------------- 环形缓冲（仅 cage 窗口用） ------------------------- #

    def ring_ready(self) -> bool:
        return self._ring is not None

    def ring_snapshot(self) -> list[tuple[Any, int, int | None, int]]:
        with self._cv:
            return list(self._ring) if self._ring is not None else []

    def ring_latest(self) -> tuple[Any, int, int | None, int] | None:
        with self._cv:
            if not self._ring:
                return None
            return self._ring[-1]

    def ring_by_seq(self) -> dict[int, tuple[Any, int, int | None, int]]:
        with self._cv:
            return {item[3]: item for item in (self._ring or ())}

    def ring_window_by_seq(self, anchor_seq: int, before: int, after: int,
                           stride: int = 1) -> dict[int, tuple[Any, int, int | None, int]]:
        """以锚点 seq 为中心取“前 before + 锚点 + 后 after”目标帧（步长 stride）。

        返回 {目标序号: ring item}；环里没有的目标序号不出现（调用方判缺失）。
        """
        stride = max(1, int(stride))
        with self._cv:
            available = {item[3]: item for item in (self._ring or ())}
        wanted: dict[int, tuple[Any, int, int | None, int]] = {}
        for offset in range(-before * stride, after * stride + 1, stride):
            seq = anchor_seq + offset
            if seq in available:
                wanted[seq] = available[seq]
        return wanted

    def ring_anchor_by_pts(self, anchor_pts: int, tolerance_ms: int) -> tuple[Any, int, int | None, int] | None:
        """按到达时钟在环内找离 anchor_pts 最近且不超出容差的帧（跨相机配对锚点）。"""
        with self._cv:
            items = list(self._ring or ())
        best = None
        best_gap = None
        for item in items:
            gap = abs(int(item[1]) - int(anchor_pts))
            if best_gap is None or gap < best_gap:
                best, best_gap = item, gap
        if best is None or best_gap is None or best_gap > max(0, int(tolerance_ms)):
            return None
        return best

    def ring_window_by_pts(self, anchor_pts: int, before: int, after: int, stride: int = 1,
                           tolerance_ms: int = 60) -> tuple[tuple[Any, int, int | None, int] | None,
                                                              list[tuple[Any, int, int | None, int]]]:
        """跨相机窗口：先用到达时间对齐到锚点帧，再按 seq 取前/后帧。

        返回 (锚点帧或 None, 按序号排序的窗口帧列表)。
        """
        anchor = self.ring_anchor_by_pts(anchor_pts, tolerance_ms)
        if anchor is None:
            return None, []
        wanted = self.ring_window_by_seq(anchor[3], before, after, stride)
        return anchor, [wanted[seq] for seq in sorted(wanted)]

    def ring_at_or_after_seq(self, anchor_seq: int, after: int, stride: int = 1) -> int | None:
        """当前环里最新 seq；用于判断锚点后的 after 帧是否已到齐。"""
        with self._cv:
            if not self._ring:
                return None
            return self._ring[-1][3]


class ViewerClient:
    """一个 WebSocket 订阅者。队列定长，溢出即丢，绝不允许无界积压。

    队列里混着两类内容，优先级不同：

    - 视频帧：可丢，丢完等下一个关键帧重同步即可；
    - JSON 消息（检测结果 / 配置 / 停止）：体量小、频率低，溢出时优先保留最近两条。

    因此视频溢出只清视频帧；JSON 到达时若队列已满，牺牲最旧的一条视频帧。
    """

    __slots__ = ("dropped", "need_reset", "queue", "_json_keep")

    #: 清队时最多保留几条最近的 JSON 消息（检测 + 配置/停止）。
    JSON_KEEP = 2

    def __init__(self, max_queue: int = 8) -> None:
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=max(1, int(max_queue)))
        self.need_reset = False
        self.dropped = 0
        self._json_keep = min(self.JSON_KEEP, max(1, self.queue.maxsize - 1))

    def offer(self, item: Any) -> None:
        """只允许在事件循环线程里调用。"""
        if isinstance(item, str):        # 配置/检测等 JSON，体量小，优先送达
            if self.queue.full() and self._evict_oldest_video():
                self.need_reset = True   # 丢掉视频帧后必须从关键帧重新起步
                self.dropped += 1
            try:
                self.queue.put_nowait(item)
            except asyncio.QueueFull:
                pass
            return

        if self.queue.full():
            self.dropped += 1
            self.need_reset = True
            kept: list[str] = []
            while True:                  # 只清视频帧，JSON 原样保留
                try:
                    current = self.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if isinstance(current, str):
                    kept.append(current)
            for current in kept[-self._json_keep:]:
                try:
                    self.queue.put_nowait(current)
                except asyncio.QueueFull:
                    break

        if self.need_reset:
            if not (item[0] & FLAG_KEY):
                return                   # 丢过帧之后只等下一个关键帧重新起步
            item = bytes([item[0] | FLAG_RST]) + item[1:]
            self.need_reset = False

        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def _evict_oldest_video(self) -> bool:
        """丢掉队列里最早的一条视频帧；队列里没有视频帧时返回 False。"""
        pending: list[Any] = []
        removed = False
        while True:
            try:
                current = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not removed and not isinstance(current, str):
                removed = True
                continue
            pending.append(current)
        for current in pending:
            try:
                self.queue.put_nowait(current)
            except asyncio.QueueFull:
                break
        return removed


class CameraBroadcaster:
    """浏览器订阅者集合 + 广播。

    拉流线程调用 :meth:`broadcast`（线程安全，经 ``call_soon_threadsafe`` 投递），
    事件循环线程负责增删订阅者与消费队列。
    """

    def __init__(self, *, max_queue: int = 8) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._clients: set[ViewerClient] = set()
        self._codec: str | None = None
        self._size: tuple[int, int] = (0, 0)
        self._config_message: str | None = None
        self._t0_epoch_ms = 0
        self.max_queue = max(1, int(max_queue))

    # ---------- 生命周期 ---------- #

    def attach_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def detach_loop(self) -> None:
        self._loop = None

    # ---------- 订阅者 ---------- #

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def viewers(self) -> tuple[ViewerClient, ...]:
        return tuple(self._clients)

    @property
    def config_message(self) -> str | None:
        return self._config_message

    @property
    def codec(self) -> str | None:
        return self._codec

    @property
    def size(self) -> tuple[int, int]:
        return self._size

    def add_client(self) -> ViewerClient:
        client = ViewerClient(self.max_queue)
        client.need_reset = True
        self._clients.add(client)
        return client

    def remove_client(self, client: ViewerClient) -> None:
        self._clients.discard(client)

    def close_clients(self, code: int = 1001) -> None:
        """要求全部订阅者断开（服务停止时调用，由路由侧收尾）。"""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._drop_all, code)
        except RuntimeError:             # 事件循环已关闭
            pass

    def _drop_all(self, code: int) -> None:  # pragma: no cover - 需真实 WS 连接
        for client in list(self._clients):
            try:
                client.queue.put_nowait(json.dumps({"t": "stop", "code": code}))
            except asyncio.QueueFull:
                while not client.queue.empty():
                    client.queue.get_nowait()
                client.queue.put_nowait(json.dumps({"t": "stop", "code": code}))

    # ---------- 广播 ---------- #

    def broadcast(self, item: Any) -> None:
        """线程安全广播；无订阅者或循环不可用时为空操作。"""
        if not self._clients:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._fanout, item)
        except RuntimeError:             # 事件循环已关闭
            pass

    def _fanout(self, item: Any) -> None:
        for client in list(self._clients):
            client.offer(item)

    def publish(self, payload: dict[str, Any]) -> None:
        """广播一条 JSON 消息（检测结果等）。"""
        self.broadcast(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))

    # ---------- 编码信息 ---------- #

    def build_config_message(self) -> str:
        return json.dumps(
            {
                "t": "config",
                "codec": self._codec,
                "t0": self._t0_epoch_ms,
                "size": list(self._size),
            },
            separators=(",", ":"),
        )

    def set_size(self, size: tuple[int, int]) -> None:
        if not (size and size[0] and size[1]):
            return
        self._size = (int(size[0]), int(size[1]))
        if self._codec:
            self._config_message = self.build_config_message()

    def set_codec(self, codec: str | None) -> None:
        if not codec or codec == self._codec:
            return
        self._codec = codec
        self._config_message = self.build_config_message()
        logger.info("摄像头预览编码：codec=%s 分辨率=%sx%s", codec, self._size[0], self._size[1])
        self.broadcast(self._config_message)

    # ---------- 到达时钟 ---------- #

    def bind_timeline(self, t0_epoch_ms: int) -> None:
        self._t0_epoch_ms = int(t0_epoch_ms)
