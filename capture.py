"""采集层：屏幕帧（JPEG）+ 麦克风 PCM。第三方依赖全部延迟导入，方便离线测试。"""
from __future__ import annotations

import io
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable

THUMB_W, THUMB_H = 64, 36


@dataclass
class Frame:
    jpeg: bytes
    width: int  # 实际编码后的宽高（模型看到的就是这个尺寸）
    height: int
    screen_width: int  # 真实屏幕分辨率（执行层按它换算坐标）
    screen_height: int
    thumb: bytes  # 64x36 灰度，用于帧差
    screen_left: int = 0  # 该显示器在虚拟桌面中的左上角偏移（多屏/虚拟显示器时用）
    screen_top: int = 0


class ScreenSource:
    """mss 抓屏 → 等比缩放 → JPEG 编码（保证 ≤ max_bytes）。"""

    def __init__(
        self,
        monitor: int = 1,
        max_width: int = 1280,
        quality: int = 70,
        max_bytes: int = 500_000,
    ) -> None:
        self.monitor = monitor
        self.max_width = max_width
        self.quality = quality
        self.max_bytes = max_bytes
        self._sct = None
        self._last_monitor_refresh = 0.0

    def grab(self) -> Frame:
        import mss
        from PIL import Image

        if self._sct is None:
            self._sct = mss.MSS()
        # mss 会缓存 monitors；每秒刷新一次，录屏/投屏软件改分辨率或增减显示器时能及时跟上
        now = time.monotonic()
        if now - self._last_monitor_refresh > 1.0:
            self._sct._monitors = None
            self._last_monitor_refresh = now
        mon = self._sct.monitors[self.monitor]
        shot = self._sct.grab(mon)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        sw, sh = img.size
        if sw > self.max_width:
            img = img.resize((self.max_width, round(sh * self.max_width / sw)), Image.LANCZOS)

        # 把鼠标位置用红色十字圆圈画进截图，让模型能对照光标和目标位置校准点击
        try:
            import ctypes
            from PIL import ImageDraw

            class _POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

            pt = _POINT()
            if ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
                cx = (pt.x - int(mon.get("left", 0))) * img.width / max(sw, 1)
                cy = (pt.y - int(mon.get("top", 0))) * img.height / max(sh, 1)
                if 0 <= cx < img.width and 0 <= cy < img.height:
                    draw = ImageDraw.Draw(img)
                    # 小号准星：不穿过中心、不遮挡目标，方便看清光标压在哪个图标/文字上
                    r = 6
                    draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(255, 40, 40), width=2)
                    draw.line((cx - r - 6, cy, cx - r, cy), fill=(255, 40, 40), width=2)
                    draw.line((cx + r, cy, cx + r + 6, cy), fill=(255, 40, 40), width=2)
                    draw.line((cx, cy - r - 6, cx, cy - r), fill=(255, 40, 40), width=2)
                    draw.line((cx, cy + r, cx, cy + r + 6), fill=(255, 40, 40), width=2)
                    draw.rectangle((cx - 1, cy - 1, cx + 1, cy + 1), fill=(255, 40, 40))
        except Exception:
            pass

        quality = self.quality
        while True:
            buf = io.BytesIO()
            img.save(buf, "JPEG", quality=quality)
            data = buf.getvalue()
            if len(data) <= self.max_bytes or quality <= 30:
                break
            quality -= 10

        thumb = img.convert("L").resize((THUMB_W, THUMB_H)).tobytes()
        return Frame(
            data,
            img.width,
            img.height,
            sw,
            sh,
            thumb,
            int(mon.get("left", 0)),
            int(mon.get("top", 0)),
        )

    def close(self) -> None:
        if self._sct is not None:
            self._sct.close()
            self._sct = None


class MicSource:
    """sounddevice 采集 16k 单声道 PCM。"""

    def __init__(self, sample_rate: int = 16_000, chunk_ms: int = 100) -> None:
        self.sample_rate = sample_rate
        self.chunk_ms = chunk_ms
        self._stream = None

    def start(self, on_chunk: Callable[[bytes], None]) -> None:
        import sounddevice as sd

        blocksize = int(self.sample_rate * self.chunk_ms / 1000)

        def callback(indata, frames, time_info, status):  # noqa: ANN001
            on_chunk(indata.tobytes())

        self._stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="int16",
            blocksize=blocksize,
            callback=callback,
        )
        self._stream.start()

    def stop(self) -> None:
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None


# ---------------- 假数据源（--fake / 离线测试用，不碰真实设备） ----------------


class FakeScreenSource:
    """每秒变化一次的"假屏幕"，thumb 会变所以能触发帧差逻辑。"""

    def __init__(self, width: int = 1280, height: int = 720) -> None:
        self._w, self._h = width, height
        self._n = 0

    def grab(self) -> Frame:
        self._n += 1
        thumb = bytes([(self._n * 7) % 256]) * (THUMB_W * THUMB_H)
        return Frame(b"\xff\xd8\xff\xd9" + b"x" * 16, self._w, self._h,
                     1920, 1080, thumb)

    def close(self) -> None:
        pass


class FakeMicSource:
    """持续产出静音 PCM。"""

    def __init__(self, sample_rate: int = 16_000, chunk_ms: int = 100) -> None:
        self.sample_rate = sample_rate
        self.chunk_ms = chunk_ms
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, on_chunk: Callable[[bytes], None]) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, args=(on_chunk,), daemon=True)
        self._thread.start()

    def _loop(self, on_chunk: Callable[[bytes], None]) -> None:
        size = int(self.sample_rate * self.chunk_ms / 1000) * 2  # int16
        while not self._stop.is_set():
            on_chunk(b"\x00" * size)
            time.sleep(self.chunk_ms / 1000)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1)
            self._thread = None


class AudioPlayer:
    """可选：把模型返回的 24k PCM 播出来（队列+播放线程，避免阻塞事件循环）。"""

    def __init__(self, sample_rate: int = 24_000) -> None:
        self.sample_rate = sample_rate
        self._stream = None
        self._q: "queue.Queue[bytes | None]" = queue.Queue()
        self._thread: threading.Thread | None = None
        self._busy_until = 0.0
        self._lock = threading.Lock()

    def start(self) -> None:
        import sounddevice as sd

        self._stream = sd.OutputStream(samplerate=self.sample_rate, channels=1, dtype="int16")
        self._stream.start()
        self._thread = threading.Thread(target=self._play_loop, daemon=True)
        self._thread.start()

    def _play_loop(self) -> None:
        while True:
            pcm = self._q.get()
            if pcm is None:
                break
            try:
                if self._stream is not None:
                    self._stream.write(pcm)
            except Exception:
                pass

    def write(self, pcm: bytes) -> None:
        if self._stream is None or not pcm:
            return
        duration = len(pcm) / max(self.sample_rate * 2, 1)
        with self._lock:
            now = time.monotonic()
            base = max(now, self._busy_until)
            self._busy_until = base + duration
        self._q.put(bytes(pcm))

    def is_playing(self) -> bool:
        with self._lock:
            return time.monotonic() < self._busy_until + 0.15

    def stop(self) -> None:
        self._q.put(None)
        if self._thread is not None:
            self._thread.join(timeout=1)
            self._thread = None
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None
        with self._lock:
            self._busy_until = 0.0
