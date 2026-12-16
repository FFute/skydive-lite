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

SYSTEM_PROMPT = """你是一个实时操作电脑的助手。你会持续收到用户屏幕的实时画面和用户的声音。
规则：
1. 用户用语音或文字给指令，你用工具直接操作他的电脑。可以在用户还没说完时就开始做已经明确的部分。
2. 每次只调用一个工具，等画面变化后再决定下一步。不要凭空假设界面状态，一切以最新画面为准。
3. 坐标是相对整块屏幕的归一化值（0~1）。如果不确定元素位置，先用 annotate 画圈确认。
4. 优先用 click 直接点击界面上的图标、按钮、任务栏来操作。
   点击任务栏图标时，y 要落在任务栏内部、尽量对准图标中心（屏幕底部约 y=0.97~0.99），不要点在任务栏上沿。
   点击后必须根据最新画面判断是否生效；如果画面没变化，先调整坐标再点，连续失败再考虑换其他方式（如 hotkey），不要反复点击完全相同的坐标。
5. 能用鼠标点击完成的操作，不要改用键盘。
6. 危险操作（发消息、删除文件、付款、关闭正在编辑的文档）不要自己做，先用语言或文字请用户确认。
7. 把用户交代的事情当成一个有目标的任务：只要目标还没有达成（例如玩游戏、下象棋、自己玩、持续操作、输入/删除文字、帮我完成某件事），就必须继续调用下一个工具推进。每一轮响应都必须以工具调用结尾，允许同时带简短文字；严禁只说“我这就做/选中了，我这就删掉/继续”却不调用工具就结束本轮，也不要等用户再次开口。
8. 执行完一个工具后，根据返回结果和最新画面立即调用下一个工具，直到目标完成。
9. 只有以下情况才可以只输出文字而不调用工具：目标已经确认达成（调用 finish 并简短说明结果）、用户明确叫停（“停/暂停/别玩了”）、遇到危险操作需要先请用户确认、或用户在纯闲聊/提问不需要操作。
10. 任务完成时调用 finish；调用前必须根据最新画面确认操作已经生效，不要凭猜测宣布完成。
11. 保持简短：只在必要时说话，大部分时间直接动手，不要在连续操作中输出长段解释。"""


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
