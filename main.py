"""Skydive-lite demo：实时屏幕视频流 + 语音 → 国产 Omni 模型 → 直接操作 Windows 电脑。

用法见 README.md。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import threading
import time
from pathlib import Path

from actions import ActionExecutor
from capture import AudioPlayer, FakeMicSource, FakeScreenSource, MicSource, ScreenSource
from config import Config
from overlay import Overlay
from pumps import AudioPump, ScreenPump
from realtime import RealtimeClient, WebsocketsTransport


def parse_args(argv: list[str]) -> tuple[Config, str, bool]:
    p = argparse.ArgumentParser(description="Skydive-lite：语音 + 屏幕视频流实时操控电脑")
    p.add_argument("--dry-run", action="store_true", help="只打印动作，不真的动鼠标键盘")
    p.add_argument("--confirm-all", action="store_true", help="每个动作前在终端确认")
    p.add_argument("--fake", action="store_true", help="用假屏幕/假麦克风（不碰真实设备）")
    p.add_argument("--say", default="", help="开场用文字下指令（不用麦克风也能测）")
    p.add_argument("--fps", type=float, default=None, help="屏幕帧率，官方上限 2")
    p.add_argument("--max-width", type=int, default=None, help="送进模型的画面最大宽度")
    p.add_argument("--monitor", type=int, default=None, help="mss 显示器索引，1=主屏")
    p.add_argument("--coord-space", choices=["auto", "image", "normalized", "screen"], default=None)
    p.add_argument("--ws-url", default=None, help="Realtime WebSocket 地址")
    p.add_argument("--model", default=None)
    p.add_argument("--play-audio", action="store_true", help="播放模型语音（建议戴耳机）")
    p.add_argument("--speak", action="store_true", help="让模型用语音播报想法和动作（同时输出文字）")
    p.add_argument("--auto-continue", action="store_true", help="模型只回文字没调工具时，自动补一帧画面催它继续（也可设 SKYDIVE_AUTO_CONTINUE=1）")
    p.add_argument("--log-events", action="store_true", help="在终端打印原始服务端事件，排查协议用（文件日志默认总是记录收发事件）")
    p.add_argument("--log-file", default=None, help="运行日志文件路径（默认 logs/session-时间戳.log）")
    p.add_argument("--no-diff", action="store_true", help="关闭帧差，屏幕没变也照发")
    a = p.parse_args(argv)

    cfg = Config.from_env()
    if a.dry_run:
        cfg.dry_run = True
    if a.confirm_all:
        cfg.confirm_all = True
    if a.fake:
        cfg.fake = True
    if a.fps is not None:
        cfg.fps = a.fps
    if a.max_width is not None:
        cfg.max_width = a.max_width
    if a.monitor is not None:
        cfg.monitor = a.monitor
    if a.coord_space:
        cfg.coord_space = a.coord_space
    if a.ws_url:
        cfg.ws_url = a.ws_url
    if a.model:
        cfg.model = a.model
    if a.log_events:
        cfg.log_events = True
    if a.log_file:
        cfg.log_file = a.log_file
    if a.no_diff:
        cfg.frame_diff_threshold = 0
    if a.speak:
        cfg.speak = True
    if a.auto_continue:
        cfg.auto_continue = True
    if cfg.speak:
        cfg.output_modalities = ("text", "audio")
    return cfg, a.say, a.play_audio


def get_screen_size(cfg: Config) -> tuple[int, int, int, int]:
    """返回所选显示器的物理分辨率与虚拟桌面偏移 (width, height, left, top)。"""
    if cfg.fake:
        return 1920, 1080, 0, 0
    import mss

    with mss.MSS() as sct:
        mon = sct.monitors[cfg.monitor]
        return (
            int(mon["width"]),
            int(mon["height"]),
            int(mon.get("left", 0)),
            int(mon.get("top", 0)),
        )


class AbortWatcher:
    """双击 Esc 立即中止（pynput 全局键盘监听）。"""

    def __init__(self, on_abort) -> None:
        self._on_abort = on_abort
        self._last = 0.0

    def start(self) -> None:
        from pynput import keyboard

        def on_press(key) -> None:
            if key != keyboard.Key.esc:
                return
            now = time.monotonic()
            if now - self._last < 0.5:
                self._last = 0.0
                self._on_abort()
            else:
                self._last = now

        listener = keyboard.Listener(on_press=on_press)
        listener.daemon = True
        listener.start()


async def amain(cfg: Config, say: str, play_audio: bool, event_log=None) -> None:
    if not cfg.api_key:
        print("缺少 DASHSCOPE_API_KEY（见 README / .env.example）", file=sys.stderr)
        return
    if not cfg.ws_url:
        print(
            "缺少 DASHSCOPE_WS_URL：请设置业务空间专属地址 "
            "wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime "
            "（旧型号可用 wss://dashscope.aliyuncs.com/api-ws/v1/realtime）",
            file=sys.stderr,
        )
        return

    screen_w, screen_h, screen_left, screen_top = get_screen_size(cfg)
    print(
        f"屏幕 {screen_w}x{screen_h} 偏移({screen_left},{screen_top})，坐标空间 {cfg.coord_space}"
    )
    overlay = None if cfg.fake else Overlay()
    if overlay:
        overlay.start()
        overlay.set_screen_geometry(screen_w, screen_h, screen_left, screen_top)

    executor = ActionExecutor(cfg, (screen_w, screen_h), overlay=overlay)
    player = AudioPlayer() if (play_audio or cfg.speak) else None
    if player:
        player.start()

    transport = WebsocketsTransport(cfg.ws_url, cfg.api_key, cfg.model)
    client = RealtimeClient(
        cfg,
        transport,
        on_tool_call=lambda name, args: executor.execute(name, args),
        on_audio=player.write if player else None,
        event_log=event_log,
    )

    gate = asyncio.Event()  # 发过音频之后才允许发图像

    audio_source = FakeMicSource(cfg.audio_sample_rate, cfg.audio_chunk_ms) if cfg.fake else MicSource(
        cfg.audio_sample_rate, cfg.audio_chunk_ms
    )
    screen_source = (
        FakeScreenSource() if cfg.fake else ScreenSource(
            cfg.monitor, cfg.max_width, cfg.jpeg_quality, cfg.max_image_bytes
        )
    )

    async def send_audio(pcm: bytes) -> None:
        # 助手正在播报语音时，把麦克风输入替换为静音，避免扬声器回声触发本地 VAD / 被当成用户说话
        if player and player.is_playing():
            await client.append_audio(b"\x00" * len(pcm))
        else:
            await client.append_audio(pcm)

    audio_pump = AudioPump(audio_source, send_audio, on_first_chunk=gate.set)

    last_geom = [screen_w, screen_h, screen_left, screen_top]

    async def send_frame(frame) -> bool:
        executor.set_frame_size(frame.width, frame.height)
        geom = (
            frame.screen_width,
            frame.screen_height,
            getattr(frame, "screen_left", 0),
            getattr(frame, "screen_top", 0),
        )
        executor.set_screen_geometry(*geom)
        if geom != tuple(last_geom):
            print(f"[屏幕] 分辨率/显示器变化: {geom[0]}x{geom[1]} 偏移({geom[2]},{geom[3]})")
            last_geom[:] = list(geom)
            if overlay:
                overlay.set_screen_geometry(*geom)
        return await client.append_image(frame.jpeg)

    screen_pump = ScreenPump(
        screen_source,
        send_frame,
        fps=min(cfg.fps, 2.0),
        diff_threshold=cfg.frame_diff_threshold,
        audio_gate=gate,
    )
    client.set_frame_requester(screen_pump.force_next)

    def abort() -> None:
        executor.abort()
        print("\n[中止] 已停止执行动作")
        asyncio.create_task(client.cancel_response())

    if not cfg.fake:
        AbortWatcher(abort).start()

    print(f"连接 {cfg.ws_url} (model={cfg.model}) ...")
    try:
        await client.start()
        await client.wait_created()
        await client.configure()
        await client.wait_ready()
    except Exception as exc:
        print(f"\n[握手失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        print("可加 --log-events 打印服务端原始事件；核对域名/模型/API Key 与业务空间。",
              file=sys.stderr)
        if player:
            player.stop()
        await client.close()
        return
    print("就绪。直接说话，或用 --say 下指令；双击 Esc 中止，Ctrl+C 退出。")
    if cfg.dry_run:
        print("!! dry-run 模式：只会打印动作，不会真的操作电脑")

    tasks = [
        asyncio.create_task(audio_pump.run(), name="audio"),
        asyncio.create_task(screen_pump.run(), name="screen"),
    ]
    if say:
        await client.say(say)

    try:
        await client.wait_closed()  # 读循环结束即退出
    except asyncio.CancelledError:
        pass
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if player:
            player.stop()
        await client.finish()
        await client.close()


class _TeeStream:
    """把终端输出同时按行加时间戳写入日志文件。"""

    def __init__(self, stream, logfile, lock: threading.Lock) -> None:
        self._stream = stream
        self._logfile = logfile
        self._lock = lock
        self._line_start = True

    def write(self, text: str) -> int:
        if not text:
            return 0
        with self._lock:
            try:
                self._stream.write(text)
            except Exception:
                pass
            try:
                for piece in text.splitlines(keepends=True):
                    if self._line_start:
                        self._logfile.write(time.strftime("%H:%M:%S ") + "")
                    self._logfile.write(piece)
                    self._line_start = piece.endswith("\n")
                self._logfile.flush()
            except Exception:
                pass
        return len(text)

    def flush(self) -> None:
        try:
            self._stream.flush()
        except Exception:
            pass
        try:
            self._logfile.flush()
        except Exception:
            pass

    def isatty(self) -> bool:
        return bool(getattr(self._stream, "isatty", lambda: False)())

    def __getattr__(self, name):
        return getattr(self._stream, name)


def setup_run_log(cfg: Config):
    """始终写一份带时间戳的运行日志（终端输出 + 服务端收发事件）。"""
    path = Path(cfg.log_file) if cfg.log_file else Path(__file__).resolve().parent / "logs" / f"session-{time.strftime('%Y%m%d-%H%M%S')}.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a", encoding="utf-8", buffering=1)
    fh.write(f"===== Skydive session {time.strftime('%Y-%m-%d %H:%M:%S')} =====\n")
    lock = threading.Lock()
    orig_out, orig_err = sys.stdout, sys.stderr
    sys.stdout = _TeeStream(orig_out, fh, lock)
    sys.stderr = _TeeStream(orig_err, fh, lock)

    def event_log(line: str) -> None:
        with lock:
            try:
                fh.write(f"{time.strftime('%H:%M:%S')}.{int((time.time() % 1) * 1000):03d} {line}\n")
                fh.flush()
            except Exception:
                pass

    print(f"[日志] 本次运行日志：{path}")

    def close() -> None:
        sys.stdout, sys.stderr = orig_out, orig_err
        try:
            fh.close()
        except Exception:
            pass

    return path, event_log, close


def main(argv: list[str] | None = None) -> None:
    cfg, say, play_audio = parse_args(list(sys.argv[1:] if argv is None else argv))
    log_path, event_log, close_log = setup_run_log(cfg)
    try:
        asyncio.run(amain(cfg, say, play_audio, event_log=event_log))
    except KeyboardInterrupt:
        print("\n退出")
    finally:
        close_log()


if __name__ == "__main__":
    main()
