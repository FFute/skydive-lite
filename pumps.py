"""把采集到的音视频按协议要求泵给服务端。

两个协议约束在这里落地：
  1. 图像必须先发过至少一次音频（audio_gate）；
  2. 图像频率不超过 2 张/秒。
"""
from __future__ import annotations

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Awaitable, Callable

from capture import THUMB_H, THUMB_W, Frame


def mean_abs_diff(a: bytes, b: bytes) -> float:
    """两张灰度缩略图的平均绝对差（0~255）。纯 Python，不依赖 numpy。"""
    if not a or len(a) != len(b):
        return 255.0
    total = 0
    for x, y in zip(a, b):
        total += x - y if x >= y else y - x
    return total / len(a)


class AudioPump:
    def __init__(
        self,
        source: Any,
        send: Callable[[bytes], Awaitable[None]],
        on_first_chunk: Callable[[], None] | None = None,
    ) -> None:
        self._source = source
        self._send = send
        self._on_first_chunk = on_first_chunk
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=50)
        self._first = False

    async def run(self) -> None:
        loop = asyncio.get_running_loop()

        def on_chunk(data: bytes) -> None:
            loop.call_soon_threadsafe(self._offer, data)

        self._source.start(on_chunk)
        try:
            while True:
                chunk = await self._queue.get()
                await self._send(chunk)
                if not self._first:
                    self._first = True
                    if self._on_first_chunk:
                        self._on_first_chunk()
        finally:
            self._source.stop()

    def _offer(self, data: bytes) -> None:
        if self._queue.full():  # 网络慢就丢最旧的，不让内存涨
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        self._queue.put_nowait(data)


class ScreenPump:
    def __init__(
        self,
        source: Any,
        send: Callable[[Frame], Awaitable[None]],
        fps: float = 2.0,
        diff_threshold: float = 1.5,
        audio_gate: asyncio.Event | None = None,
        on_frame: Callable[[Frame], None] | None = None,
        logger: Callable[..., None] = print,
    ) -> None:
        self._source = source
        self._send = send
        self._interval = 1.0 / max(fps, 0.1)
        self._threshold = diff_threshold
        self._gate = audio_gate
        self._on_frame = on_frame
        self._log = logger
        self._last_thumb: bytes = b""
        self._force_once = False
        self._wake = asyncio.Event()
        self.sent = 0
        self.skipped = 0

    def force_next(self) -> None:
        """让下一帧忽略帧差立刻抓取并发送（工具执行后给模型看最新画面用）。"""
        self._force_once = True
        self._wake.set()

    async def run(self) -> None:
        if self._gate is not None:
            await self._gate.wait()  # 协议要求：先有音频，才能发图像
        # mss 句柄不是线程安全的，所以固定用同一个工作线程抓屏
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screen")
        try:
            while True:
                started = time.monotonic()
                frame = await asyncio.get_running_loop().run_in_executor(
                    executor, self._source.grab
                )
                forced = self._force_once
                if forced:
                    self._force_once = False
                if forced or self._should_send(frame):
                    result = await self._send(frame)
                    if result is False:
                        self.skipped += 1
                        if forced:
                            self._force_once = True
                    else:
                        self.sent += 1
                        self._last_thumb = frame.thumb
                        if self._on_frame:
                            self._on_frame(frame)
                else:
                    self.skipped += 1
                elapsed = time.monotonic() - started
                delay = max(0.0, self._interval - elapsed)
                if delay > 0:
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                self._wake.clear()
        finally:
            self._source.close()
            executor.shutdown(wait=False)

    def _should_send(self, frame: Frame) -> bool:
        if self._threshold <= 0 or not self._last_thumb:
            return True
        if len(frame.thumb) != THUMB_W * THUMB_H:
            return True
        return mean_abs_diff(frame.thumb, self._last_thumb) >= self._threshold
