"""动作执行层：把模型给的工具调用变成真实的鼠标键盘事件。

这是整个 demo 里唯一会改动用户电脑状态的地方，所以：
  - dry_run=True 时只记录，不注入任何事件；
  - 有一份组合键黑名单；
  - confirm_all=True 时每个动作都要在终端敲 y 才执行。
"""
from __future__ import annotations

import re
import time
from typing import Any, Callable

from config import Config
from tools import resolve_coords

KEY_ALIASES = {
    "cmd": "win",
    "super": "win",
    "meta": "win",
    "esc": "escape",
    "return": "enter",
    "del": "delete",
    "ctrl": "ctrl",
    "control": "ctrl",
}

# 演示用的最小黑名单：关窗口、锁屏、任务管理器
DENY_HOTKEYS = {
    frozenset({"alt", "f4"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"ctrl", "shift", "escape"}),
    frozenset({"win", "l"}),
}


class ActionExecutor:
    def __init__(
        self,
        cfg: Config,
        screen_size: tuple[int, int],
        overlay: Any = None,
        logger: Callable[..., None] = print,
    ) -> None:
        self._cfg = cfg
        self._screen = screen_size
        self._origin = (0, 0)
        self._overlay = overlay
        self._log = logger
        self._pg = None
        self._img_size: tuple[int, int] = screen_size
        self.aborted = False
        self.finished = False
        self.log: list[dict[str, Any]] = []
        self._last_click: tuple[int, int, str, bool] | None = None
        self._last_click_at = 0.0
        self._same_click_count = 0

    # ---- 外部状态 ----
    def set_frame_size(self, width: int, height: int) -> None:
        """模型实际看到的那帧画面的尺寸，用于坐标换算。"""
        self._img_size = (width, height)

    def set_screen_geometry(
        self, width: int, height: int, left: int = 0, top: int = 0
    ) -> None:
        """用最新抓到的帧更新真实屏幕尺寸/显示器偏移（分辨率或被录屏软件改动后仍能点准）。"""
        self._screen = (width, height)
        self._origin = (left, top)

    def abort(self) -> None:
        self.aborted = True

    # ---- 入口 ----
    def execute(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if self.aborted:
            return {"ok": False, "error": "用户已中止"}
        handler = getattr(self, f"_do_{name}", None)
        if handler is None:
            return {"ok": False, "error": f"未知工具: {name}"}
        if name != "click":
            self._last_click = None
            self._same_click_count = 0
        if self._cfg.confirm_all and not self._confirm(name, args):
            return {"ok": False, "error": "用户拒绝执行"}
        try:
            result = handler(args)
        except Exception as exc:  # 模型乱给参数时不要把进程炸掉
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        result.setdefault("ok", True)
        self.log.append({"tool": name, "args": args, "result": result})
        return result

    # ---- 各工具 ----
    def _do_click(self, args: dict[str, Any]) -> dict[str, Any]:
        x, y = self._xy(args)
        button = str(args.get("button", "left")).lower()
        double = bool(args.get("double", False))
        sig = (x, y, button, double)
        now = time.monotonic()
        if sig == self._last_click and now - self._last_click_at < 5.0:
            self._same_click_count += 1
        else:
            self._last_click = sig
            self._last_click_at = now
            self._same_click_count = 1
        if self._same_click_count > 1:
            self._log(f"[拦截] 连续重复点击同一坐标 ({x}, {y})，本次未执行")
            return {
                "ok": False,
                "error": (
                    f"坐标 ({x}, {y}) 刚刚已经点过且没有其他操作，已拦截重复点击。"
                    "请立即改用其他坐标，或改用 hotkey/其他工具，禁止再次点击同一坐标。"
                ),
                "action": "click",
                "x": x,
                "y": y,
                "no_screen_refresh": True,
            }
        if self._cfg.dry_run:
            return {"dry_run": True, "action": "click", "x": x, "y": y,
                    "button": button, "double": double}
        pg = self._pyautogui()
        self._log(f"[点击] 屏幕坐标 ({x}, {y}) 屏幕尺寸 {self._screen}")
        pg.moveTo(x, y)
        pos = pg.position()
        if abs(pos[0] - x) > 2 or abs(pos[1] - y) > 2:
            self._log(f"[警告] 鼠标实际位置 {pos} 与目标 ({x}, {y}) 不一致（可能是 DPI 缩放或多屏坐标偏移）")
        if double:
            pg.doubleClick(x, y, button=button)
        elif button == "right":
            pg.rightClick(x, y)
        else:
            pg.click(x, y, button=button)
        return {"action": "click", "x": x, "y": y}

    def _do_move(self, args: dict[str, Any]) -> dict[str, Any]:
        x, y = self._xy(args)
        if not self._cfg.dry_run:
            self._pyautogui().moveTo(x, y)
        return {"action": "move", "x": x, "y": y, "dry_run": self._cfg.dry_run}

    def _do_drag(self, args: dict[str, Any]) -> dict[str, Any]:
        x1, y1 = self._xy({"x": args.get("x1"), "y": args.get("y1")})
        x2, y2 = self._xy({"x": args.get("x2"), "y": args.get("y2")})
        if self._cfg.dry_run:
            return {"dry_run": True, "action": "drag", "from": [x1, y1], "to": [x2, y2]}
        pg = self._pyautogui()
        pg.moveTo(x1, y1)
        pg.dragTo(x2, y2, duration=0.4, button="left")
        return {"action": "drag", "from": [x1, y1], "to": [x2, y2]}

    def _do_scroll(self, args: dict[str, Any]) -> dict[str, Any]:
        x, y = self._xy(args)
        dy = int(float(args.get("dy", 0)))
        if self._cfg.dry_run:
            return {"dry_run": True, "action": "scroll", "x": x, "y": y, "dy": dy}
        pg = self._pyautogui()
        pg.moveTo(x, y)
        pg.scroll(dy)
        return {"action": "scroll", "x": x, "y": y, "dy": dy}

    def _do_type_text(self, args: dict[str, Any]) -> dict[str, Any]:
        text = str(args.get("text", ""))
        enter = bool(args.get("press_enter", False))
        if not text and not enter:
            return {"ok": False, "error": "text 为空"}
        if self._cfg.dry_run:
            return {"dry_run": True, "action": "type_text", "text": text, "press_enter": enter}
        pg = self._pyautogui()
        if text:
            if text.isascii():
                pg.write(text, interval=0.02)
            else:  # pyautogui.write 打不了中文，走剪贴板
                import pyperclip

                pyperclip.copy(text)
                pg.hotkey("ctrl", "v")
                time.sleep(0.1)
        if enter:
            pg.press("enter")
        return {"action": "type_text", "chars": len(text), "press_enter": enter}

    def _do_hotkey(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = args.get("keys") or []
        if isinstance(raw, str):
            raw = [k for k in re.split(r"[+\s]+", raw) if k]
        keys = [KEY_ALIASES.get(str(k).lower(), str(k).lower()) for k in raw]
        if not keys:
            return {"ok": False, "error": "keys 为空"}
        if frozenset(keys) in DENY_HOTKEYS:
            return {"ok": False, "error": f"组合键被安全策略拦截: {'+'.join(keys)}"}
        if self._cfg.dry_run:
            return {"dry_run": True, "action": "hotkey", "keys": keys}
        self._pyautogui().hotkey(*keys)
        return {"action": "hotkey", "keys": keys}

    def _do_wait(self, args: dict[str, Any]) -> dict[str, Any]:
        seconds = min(max(float(args.get("seconds", 0.5)), 0.0), 10.0)
        if not self._cfg.dry_run:
            time.sleep(seconds)
        return {"action": "wait", "seconds": seconds, "dry_run": self._cfg.dry_run}

    def _do_annotate(self, args: dict[str, Any]) -> dict[str, Any]:
        x, y = self._xy(args)
        text = str(args.get("text", ""))
        if self._overlay is not None:
            self._overlay.annotate(x, y, text)
        return {"action": "annotate", "x": x, "y": y, "text": text}

    def _do_finish(self, args: dict[str, Any]) -> dict[str, Any]:
        self.finished = True
        summary = str(args.get("summary", ""))
        self._log(f"[完成] {summary}")
        return {"action": "finish", "summary": summary, "no_screen_refresh": True}

    # ---- 内部 ----
    def _xy(self, args: dict[str, Any]) -> tuple[int, int]:
        x, y = resolve_coords(
            args.get("x"), args.get("y"), self._cfg.coord_space, self._img_size, self._screen
        )
        return x + self._origin[0], y + self._origin[1]

    def _pyautogui(self):
        if self._pg is None:
            import pyautogui

            pyautogui.FAILSAFE = False  # 我们自己注入移动，不能被"移到角落"误判打断
            pyautogui.PAUSE = 0.02
            self._pg = pyautogui
        return self._pg

    def _confirm(self, name: str, args: dict[str, Any]) -> bool:
        try:
            ans = input(f"执行 {name}({args}) ? [y/N] ").strip().lower()
        except EOFError:
            return False
        return ans in ("y", "yes")
