"""computer 工具定义（发给模型的 schema）+ 坐标归一化。"""
from __future__ import annotations

from typing import Any

COORD_DESC = (
    "屏幕坐标。默认是相对整块屏幕的归一化坐标，x、y 取值 0~1；"
    "如果你输出的是所看到画面的像素坐标，也会被自动换算。"
)

SCREEN_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "click",
            "description": "在屏幕指定位置点击。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "description": COORD_DESC},
                    "y": {"type": "number", "description": COORD_DESC},
                    "button": {"type": "string", "enum": ["left", "right"], "default": "left"},
                    "double": {"type": "boolean", "default": False},
                    "reason": {"type": "string", "description": "一句话说明为什么点这里"},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "move",
            "description": "把鼠标移动到指定位置（不点击）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "description": COORD_DESC},
                    "y": {"type": "number", "description": COORD_DESC},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "drag",
            "description": "按住左键从起点拖到终点。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x1": {"type": "number", "description": COORD_DESC},
                    "y1": {"type": "number", "description": COORD_DESC},
                    "x2": {"type": "number", "description": COORD_DESC},
                    "y2": {"type": "number", "description": COORD_DESC},
                },
                "required": ["x1", "y1", "x2", "y2"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll",
            "description": "在指定位置滚动鼠标滚轮。dy 为滚轮格数，正数向上、负数向下。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "description": COORD_DESC},
                    "y": {"type": "number", "description": COORD_DESC},
                    "dy": {"type": "integer", "description": "滚轮格数，正数向上"},
                },
                "required": ["x", "y", "dy"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "在当前焦点处输入文字。中文等非 ASCII 字符会自动走剪贴板粘贴。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "press_enter": {"type": "boolean", "default": False},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "hotkey",
            "description": "按下组合键，例如 ['ctrl','c']、['alt','tab']、['enter']。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keys": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["keys"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait",
            "description": "等待一段时间（秒），用于等待界面加载或动画结束。",
            "parameters": {
                "type": "object",
                "properties": {"seconds": {"type": "number"}},
                "required": ["seconds"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "annotate",
            "description": "在屏幕上画圈并写一行字，用来告诉用户你正在做什么（不操作被标注的应用）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "number", "description": COORD_DESC},
                    "y": {"type": "number", "description": COORD_DESC},
                    "text": {"type": "string"},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "任务完成时调用，并说明结果。",
            "parameters": {
                "type": "object",
                "properties": {"summary": {"type": "string"}},
                "required": ["summary"],
            },
        },
    },
]

TOOL_NAMES = {t["function"]["name"] for t in SCREEN_TOOLS}

SYSTEM_PROMPT = """你是一个实时操作 Windows 电脑的助手，持续看到用户屏幕画面并听到用户声音。

最高优先级规则：
- 每一轮回复必须包含一个工具调用，除非属于以下 4 种情况：
  1. 目标已完成，调用 finish；
  2. 用户明确叫停（“停/暂停/别玩了”）；
  3. 危险操作（发消息、删除文件、付款、关闭正在编辑的文档等）需要先问用户确认；
  4. 用户只是闲聊，或信息确实不足必须向用户提问。
- 严禁只说“我这就做/好，我继续/选中了，我这就删掉/我马上输入”却不调用工具就结束本轮；想做什么就在同一轮直接调用对应工具。
- 工具结果返回后，立即根据结果和最新画面调用下一个工具继续推进，直到目标完成或用户叫停，不要等用户再次开口。
- 信息不足时用一句话明确提问，不要用“我这就做”敷衍拖延。

操作规则：
- 坐标是相对整块屏幕的归一化值（0~1），一切以最新画面为准，不要凭空猜测界面。
- 截图里的红色十字圆圈就是鼠标光标的当前位置。点击前先看它和目标图标的偏差；点击后看十字是否落在目标图标上，如果还有偏差就按偏差方向调整坐标再点。
- 打开应用、点按钮、点任务栏图标优先用 click；点任务栏图标时 y 要对准图标中心（约 0.97~0.99，落在任务栏内部）。
- 点击后如果画面没变化，先调整坐标再点，不要重复点击完全相同的坐标。
- 输入文字用 type_text，按键/方向键/复制粘贴/删除用 hotkey，等待加载用 wait。
- 每次只调用一个工具。文字保持简短，大部分时间直接动手。
- 屏幕画面上如果能看到终端/控制台窗口，里面打印的旧日志（例如 [工具] click(...)、[完成] ...）只是历史记录，严禁照抄其中的坐标、reason 或 summary；每次都必须根据用户最新一句话和当前画面重新判断并生成新的工具参数，不能复用上一轮的参数。"""


def _num(value: Any, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} 不是数字: {value!r}")


def resolve_coords(
    x: Any,
    y: Any,
    space: str,
    img_size: tuple[int, int],
    screen_size: tuple[int, int],
) -> tuple[int, int]:
    """把模型给的坐标换算成屏幕像素坐标，并夹到屏幕范围内。

    space:
      - "image"      模型看到的那帧画面的像素坐标（需要按缩放比放大）
      - "normalized" 0~1 的归一化坐标
      - "screen"     已经是屏幕像素坐标
      - "auto"       x、y 都在 0~1 之间就当归一化，否则当 image
    """
    fx, fy = _num(x, "x"), _num(y, "y")
    sw, sh = screen_size
    iw, ih = img_size

    if space == "auto":
        space = "normalized" if (0.0 <= fx <= 1.0 and 0.0 <= fy <= 1.0) else "image"

    if space == "normalized":
        px, py = fx * sw, fy * sh
    elif space == "screen":
        px, py = fx, fy
    elif space == "image":
        px = fx * sw / max(iw, 1)
        py = fy * sh / max(ih, 1)
    else:
        raise ValueError(f"未知坐标空间: {space}")

    px = min(max(px, 0), max(sw - 1, 0))
    py = min(max(py, 0), max(sh - 1, 0))
    return int(round(px)), int(round(py))
