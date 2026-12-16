"""集中配置：环境变量 + 命令行都往这里汇。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def load_dotenv(path: str | Path | None = None) -> None:
    """读取项目根目录的 .env（不覆盖已经存在的环境变量）。"""
    env_path = Path(path) if path is not None else Path(__file__).resolve().parent / ".env"
    if not env_path.is_file():
        return
    try:
        lines = env_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def _env_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    # ---- 模型 / 连接 ----
    api_key: str = ""
    # 通过环境变量 DASHSCOPE_WS_URL 配置，不在仓库里保存个人/业务空间地址。
    # 业务空间专属域名形如：
    #   wss://{WorkspaceId}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime
    # 旧型号也可用通用域名：
    #   wss://dashscope.aliyuncs.com/api-ws/v1/realtime
    ws_url: str = ""

    model: str = "qwen3.8-omni-flash-realtime"
    voice: str = "Tina"
    # 只输出文本，避免模型语音回放被麦克风录进去造成误触发 VAD
    output_modalities: tuple[str, ...] = ("text",)
    speak: bool = False  # True 时同时输出语音并播放（--speak / SKYDIVE_SPEAK）
    # None / "manual" = 关闭服务端 VAD，由客户端本地 VAD 决定何时 commit + response.create。
    # 原因：server_vad 模式会丢弃静音音频，工具调用后想提交最新截图时
    # input_audio_buffer.commit 会报 "buffer too small, or have no audio"。
    turn_detection: str | None = None  # None | "manual" | "server_vad" | "semantic_vad"

    # ---- 屏幕 ----
    monitor: int = 1  # mss 的 monitors 索引，1 = 主屏
    fps: float = 2.0  # 官方限制 ≤2 张/秒
    max_width: int = 1280
    jpeg_quality: int = 70
    max_image_bytes: int = 190_000  # 官方建议 Base64 前不超过 190KB（Base64 后 ≤256KB）
    frame_diff_threshold: float = 1.5  # 帧差均值阈值(0-255)，<=0 表示不做差分

    # ---- 麦克风 ----
    audio_sample_rate: int = 16_000
    audio_chunk_ms: int = 100
    vad_silence_ms: int = 500  # 本地 VAD 判定一句话结束所需静音时长
    auto_continue: bool = False  # 默认关闭：纯靠提示词让模型持续调工具；开启后文本回合会兜底自动催继续

    # ---- 执行 ----
    dry_run: bool = False  # 只打印动作，不真的注入鼠标键盘
    confirm_all: bool = False  # 每个动作前在终端确认
    coord_space: str = "auto"  # auto | image | normalized | screen

    # ---- 调试 ----
    log_events: bool = False
    log_file: str = ""  # 运行日志路径；为空则自动写到 logs/session-*.log
    fake: bool = False  # 用假屏幕/假麦克风，不碰真实设备

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv()
        return cls(
            api_key=os.getenv("DASHSCOPE_API_KEY", ""),
            ws_url=os.getenv("DASHSCOPE_WS_URL", cls.ws_url),
            model=os.getenv("SKYDIVE_MODEL", cls.model),
            voice=os.getenv("SKYDIVE_VOICE", cls.voice),
            fps=float(os.getenv("SKYDIVE_FPS", cls.fps)),
            max_width=int(os.getenv("SKYDIVE_MAX_WIDTH", cls.max_width)),
            monitor=int(os.getenv("SKYDIVE_MONITOR", cls.monitor)),
            coord_space=os.getenv("SKYDIVE_COORD_SPACE", cls.coord_space),
            dry_run=_env_bool("SKYDIVE_DRY_RUN"),
            confirm_all=_env_bool("SKYDIVE_CONFIRM_ALL"),
            log_events=_env_bool("SKYDIVE_LOG_EVENTS"),
            log_file=os.getenv("SKYDIVE_LOG_FILE", cls.log_file),
            fake=_env_bool("SKYDIVE_FAKE"),
            speak=_env_bool("SKYDIVE_SPEAK"),
            vad_silence_ms=int(os.getenv("SKYDIVE_VAD_SILENCE_MS", cls.vad_silence_ms)),
            auto_continue=_env_bool("SKYDIVE_AUTO_CONTINUE"),
            turn_detection=(
                None
                if os.getenv("SKYDIVE_TURN_DETECTION", "").strip().lower() in ("", "manual", "none")
                else os.getenv("SKYDIVE_TURN_DETECTION")
            ),
        )
