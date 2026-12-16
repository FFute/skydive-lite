"""屏幕叠加层：模型调用 annotate 时在屏幕上画圈写字（Windows 透明 Tk 窗口）。"""
from __future__ import annotations

import queue
import threading
import time

TRANSPARENT = "#010101"


class Overlay:
    """独立线程里跑一个全屏透明置顶窗口，只用来画标注，不接收鼠标事件。"""

    def __init__(self, duration: float = 2.5, logger=print) -> None:
        self._q: "queue.Queue[tuple[float, float, str]]" = queue.Queue()
        self._board_q: "queue.Queue[str]" = queue.Queue()
        self._geom_q: "queue.Queue[tuple[int, int, int, int]]" = queue.Queue()
        self._duration = duration
        self._log = logger
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def annotate(self, x: float, y: float, text: str = "") -> None:
        self._q.put((x, y, text))

    def show_tool(self, name: str, args: dict, result: dict) -> None:
        """在题字板显示工具调用和输出（截断过长的内容）。"""
        try:
            import json

            arg_text = json.dumps(args, ensure_ascii=False)
            res_text = json.dumps(result, ensure_ascii=False)
        except Exception:
            arg_text, res_text = str(args), str(result)
        if len(arg_text) > 120:
            arg_text = arg_text[:120] + "…"
        if len(res_text) > 200:
            res_text = res_text[:200] + "…"
        self._board_q.put(f"工具 {name}({arg_text}) → {res_text}")

    def show_message(self, text: str) -> None:
        """在题字板显示助手对用户说的话。"""
        t = (text or "").strip()
        if t:
            self._board_q.put(f"助手：{t}")

    def set_screen_geometry(self, width: int, height: int, left: int = 0, top: int = 0) -> None:
        """按真实显示器的物理分辨率和偏移调整全屏叠加层位置（DPI/多屏时不再偏移）。"""
        self._geom_q.put((int(width), int(height), int(left), int(top)))

    def _run(self) -> None:
        try:
            import tkinter as tk
        except Exception as exc:  # 没装 tkinter 就静默降级
            self._log(f"[overlay] 不可用: {exc}")
            return

        root = tk.Tk()
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        try:
            root.attributes("-transparentcolor", TRANSPARENT)  # Windows 专有
            root.attributes("-disabled", True)  # 鼠标穿透
        except Exception:
            pass
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{sw}x{sh}+0+0")
        root.update_idletasks()
        root.update()
        try:  # 真正让鼠标事件穿透整层透明窗口（仅 -disabled 在 Windows 上不可靠）
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetParent(root.winfo_id()) or root.winfo_id()
            gwl_exstyle = -20
            ws_ex_layered = 0x00080000
            ws_ex_transparent = 0x00000020
            ws_ex_noactivate = 0x08000000
            ws_ex_toolwindow = 0x00000080
            ex = user32.GetWindowLongW(hwnd, gwl_exstyle)
            user32.SetWindowLongW(
                hwnd,
                gwl_exstyle,
                ex | ws_ex_layered | ws_ex_transparent | ws_ex_noactivate | ws_ex_toolwindow,
            )
        except Exception:
            pass
        canvas = tk.Canvas(root, bg=TRANSPARENT, highlightthickness=0)
        canvas.pack(fill="both", expand=True)

        items: list[tuple[float, int, int, int]] = []  # (过期时间, 圆, 文字, 文字底)

        # ---- 题字板（常驻在左上角，显示工具输出和助手消息）----
        board_lines: list[str] = []
        board_x, board_y, board_w, board_h = 18, 18, 460, 220
        board_bg = canvas.create_rectangle(
            board_x, board_y, board_x + board_w, board_y + board_h,
            fill="#111827", outline="#38BDF8", width=2, state="hidden",
        )
        board_title = canvas.create_text(
            board_x + 14, board_y + 12, text="提示板", anchor="nw",
            fill="#38BDF8", font=("Microsoft YaHei UI", 12, "bold"), state="hidden",
        )
        board_body = canvas.create_text(
            board_x + 14, board_y + 40, text="", anchor="nw", width=board_w - 28,
            justify="left", fill="white", font=("Microsoft YaHei UI", 10), state="hidden",
        )

        def update_board() -> None:
            if not board_lines:
                for iid in (board_bg, board_title, board_body):
                    canvas.itemconfigure(iid, state="hidden")
                return
            for iid in (board_bg, board_title, board_body):
                canvas.itemconfigure(iid, state="normal")
            canvas.itemconfigure(board_body, text="\n".join(board_lines))

        def draw(x: float, y: float, text: str) -> None:
            r = 26
            circle = canvas.create_oval(x - r, y - r, x + r, y + r, outline="#FF3B30", width=4)
            ids = [circle]
            if text:
                tx, ty = min(x + r + 8, sw - 320), min(y - 12, sh - 40)
                bg = canvas.create_rectangle(
                    tx - 6, ty - 4, tx + 9 * len(text) + 6, ty + 26, fill="#FF3B30", outline=""
                )
                label = canvas.create_text(tx, ty, text=text, anchor="nw", fill="white",
                                           font=("Microsoft YaHei UI", 12))
                ids += [bg, label]
            items.append((time.monotonic() + self._duration, *ids[:3]))

        def poll() -> None:
            now = time.monotonic()
            geom = None
            while True:
                try:
                    geom = self._geom_q.get_nowait()
                except queue.Empty:
                    break
            if geom is not None:
                gw, gh, gl, gt = geom
                root.geometry(f"{gw}x{gh}+{gl}+{gt}")
                root.update_idletasks()
            while True:
                try:
                    x, y, text = self._q.get_nowait()
                except queue.Empty:
                    break
                draw(x, y, text)
            board_changed = False
            while True:
                try:
                    line = self._board_q.get_nowait()
                except queue.Empty:
                    break
                board_lines.append(line)
                del board_lines[:-5]
                board_changed = True
            if board_changed:
                update_board()
            for entry in [e for e in items if e[0] <= now]:
                for item_id in entry[1:]:
                    canvas.delete(item_id)
                items.remove(entry)
            root.after(50, poll)

        root.after(50, poll)
        root.mainloop()
