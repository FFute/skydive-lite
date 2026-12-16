"""Qwen-Omni Realtime（WebSocket）协议客户端。

事件流程（官方文档口径）：
  连接 → 收 session.created → 发 session.update → 收 session.updated → 之后才发输入
  音频：input_audio_buffer.append   （16k PCM，base64）
  图像：input_image_buffer.append   （JPG，≤500KB，≤2 张/秒，且必须先发过音频）
  工具：服务端下发 function call → 客户端执行 → conversation.item.create(function_call_output)
        → response.create 让模型继续

注意：服务端事件的字段名以官方"服务端事件"文档为准，不同模型版本可能有差异。
用 --log-events 打印原始事件，方便对照文档校正本文件里的解析逻辑。
"""
from __future__ import annotations

import array
import asyncio
import base64
import json
import time
import math
import re
import sys
import uuid
from typing import Any, Callable

from config import Config
from tools import SCREEN_TOOLS, SYSTEM_PROMPT


def _event_id() -> str:
    return "evt_" + uuid.uuid4().hex[:16]


class WebsocketsTransport:
    """真实的 WebSocket 传输（延迟导入 websockets，缺依赖时不影响离线测试）。"""

    def __init__(self, url: str, api_key: str, model: str) -> None:
        sep = "&" if "?" in url else "?"
        self.url = f"{url}{sep}model={model}"
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self._ws = None
        self._cm = None

    async def connect(self) -> None:
        import websockets

        kwargs: dict[str, Any] = {"max_size": None, "ping_interval": 20, "ping_timeout": 20}
        try:
            self._cm = websockets.connect(self.url, additional_headers=self.headers, **kwargs)
        except TypeError:  # 老版本参数名是 extra_headers
            self._cm = websockets.connect(self.url, extra_headers=self.headers, **kwargs)
        try:
            self._ws = await self._cm.__aenter__()
        except Exception as exc:
            resp = getattr(exc, "response", None)
            status = getattr(resp, "status_code", None)
            if status is not None:
                body = getattr(resp, "body", b"") or b""
                if isinstance(body, (bytes, bytearray)):
                    body = body.decode("utf-8", "ignore")
                try:
                    data = json.loads(body)
                    detail = f"code={data.get('code')}, message={data.get('message')}"
                    if data.get("request_id"):
                        detail += f", request_id={data['request_id']}"
                except Exception:
                    detail = str(body).strip()[:300]
                raise RuntimeError(f"WebSocket 握手被拒绝 HTTP {status}: {detail}") from exc
            raise

    async def send(self, data: str) -> None:
        await self._ws.send(data)

    async def recv(self) -> str:
        return await self._ws.recv()

    async def close(self) -> None:
        if self._cm is not None:
            await self._cm.__aexit__(None, None, None)
            self._cm = None
            self._ws = None


class RealtimeClient:
    def __init__(
        self,
        cfg: Config,
        transport: Any,
        on_tool_call: Callable[[str, dict[str, Any]], Any],
        on_audio: Callable[[bytes], None] | None = None,
        on_text: Callable[[str], None] | None = None,
        logger: Callable[..., None] = print,
        event_log: Callable[[str], None] | None = None,
    ) -> None:
        self._cfg = cfg
        self._t = transport
        self._on_tool_call = on_tool_call
        self._on_audio = on_audio
        self._on_text = on_text
        self._ready = asyncio.Event()
        self._created = asyncio.Event()
        self._closed = asyncio.Event()
        self._failed = asyncio.Event()
        self._error: str | None = None
        self._log = logger if logger is not None else (lambda *a, **k: print(*a, flush=True))
        self._event_log = event_log
        self._send_lock = asyncio.Lock()
        # 服务端要求：当前输入缓冲里必须先有音频，才能追加图像。
        # 新建对话项 / 触发响应 / 提交清空输入缓冲之后，缓冲会重新开始，需要再发一段音频。
        self._input_audio_ready = asyncio.Event()
        self._audio_bytes_since_reset = 0
        self._audio_event = asyncio.Event()
        self._commit_acked = asyncio.Event()
        self._commit_acked.set()
        self._turn_lock = asyncio.Lock()
        # 模型响应进行中（含刚发出 response.create 等待 response.created）时，服务端不接受图像追加
        self._active_responses: set[str] = set()
        self._pending_response = False
        self._cancel_when_created = False
        self._pending_user_turn = False
        self._pending_user_task: asyncio.Task[None] | None = None
        self._last_vad_end_at = 0.0
        self._last_commit_at = 0.0
        # commit 到 response.create 之间暂停音频发送：
        # 否则服务端会把 commit 之后到达的那一小段音频自动再提交成一个额外 user turn，
        # 每次工具调用多出一条无人响应的 turn，累积 8 条就会 Turn queue overflow。
        self._suppress_audio_send = False
        self._held_audio: list[bytes] = []
        self._audio_pause_gen = 0
        self._response_idle = asyncio.Event()
        self._response_idle.set()
        self._pending_outputs: list[tuple[str, str]] = []
        self._flush_task: asyncio.Task[None] | None = None
        self._image_count = 0
        self._image_cond = asyncio.Condition()
        self._request_frame: Callable[[], None] | None = None
        self._reader: asyncio.Task[None] | None = None
        # 本地 VAD 状态（turn_detection=None 时使用）
        self._vad_speaking = False
        self._vad_speech_ms = 0
        self._vad_silence_ms = 0
        self._vad_loud_chunks = 0
        self._noise_floor = 120.0
        self._autonomous = False
        self._task_active = False
        self._autocontinue_task: asyncio.Task[None] | None = None
        self._autocontinue_streak = 0
        self._calls: dict[str, dict[str, str]] = {}
        self._handled: set[str] = set()
        self._closing_after_finish = False
        self._text = ""
        self._last_assistant_text = ""

    # ---------------- 生命周期 ----------------
    async def start(self) -> None:
        await self._t.connect()
        self._reader = asyncio.create_task(self._read_loop())

    async def _wait_event(self, event: asyncio.Event, timeout: float, what: str) -> None:
        """等某个服务端事件；期间收到 error 或连接断开就立刻报错，不干等到超时。"""
        if event.is_set():
            return
        if self._error:
            raise RuntimeError(f"服务端返回错误: {self._error}")
        ev_task = asyncio.create_task(event.wait())
        fail_task = asyncio.create_task(self._failed.wait())
        try:
            done, pending = await asyncio.wait(
                {ev_task, fail_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if event.is_set():
                return
            if self._error:
                raise RuntimeError(f"服务端返回错误: {self._error}")
            if not done:
                raise asyncio.TimeoutError(f"等待 {what} 超时（{timeout:g}s）")
            raise RuntimeError(f"连接在收到 {what} 前已断开")
        finally:
            for task in (ev_task, fail_task):
                task.cancel()
            await asyncio.gather(ev_task, fail_task, return_exceptions=True)

    async def wait_ready(self, timeout: float = 20.0) -> None:
        await self._wait_event(self._ready, timeout, "session.updated")

    async def wait_created(self, timeout: float = 15.0) -> None:
        """协议要求：收到 session.created 之后才能发 session.update。"""
        await self._wait_event(self._created, timeout, "session.created")

    async def wait_closed(self) -> None:
        """读循环结束（服务端关闭或网络断开）时返回。"""
        await self._closed.wait()

    def set_frame_requester(self, fn: Callable[[], None] | None) -> None:
        """注册“立刻抓一帧最新画面”的回调（工具执行后用来让模型看到新画面）。"""
        self._request_frame = fn

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):
                pass
        await self._t.close()

    # ---------------- 发送 ----------------
    # 只有 commit/clear 会真正清空服务端输入缓冲区；
    # conversation.item.create / response.create 不会清空，音频可以继续累积。
    _INPUT_RESET_EVENTS = frozenset(
        {
            "input_audio_buffer.commit",
            "input_audio_buffer.clear",
        }
    )

    async def send_event(self, event: dict[str, Any]) -> None:
        event.setdefault("event_id", _event_id())
        payload = json.dumps(event, ensure_ascii=False)
        kind = event.get("type", "")
        async with self._send_lock:
            if kind == "input_audio_buffer.append" and self._suppress_audio_send:
                # commit 等待确认/准备 response.create 期间先扣住音频，稍后再发，避免被自动提交成额外 turn
                try:
                    self._held_audio.append(base64.b64decode(event.get("audio", "")))
                except Exception:
                    pass
                return
            if self._event_log is not None:
                try:
                    self._event_log(f"[SEND] {_brief_event(event)}")
                except Exception:
                    pass
            await self._t.send(payload)
            if kind == "input_audio_buffer.append":
                self._input_audio_ready.set()
                self._audio_bytes_since_reset += len(event.get("audio", "")) * 3 // 4
                self._audio_event.set()
            elif kind in self._INPUT_RESET_EVENTS:
                self._input_audio_ready.clear()
                self._audio_bytes_since_reset = 0
                self._audio_event.clear()
            if kind == "response.create":
                self._pending_response = True
                self._refresh_response_idle()

    async def _resume_audio(self) -> None:
        """恢复音频发送并把暂停期间扣住的 PCM 补发到新输入缓冲。"""
        held, self._held_audio = self._held_audio, []
        self._suppress_audio_send = False
        for chunk in held:
            await self.send_event(
                {"type": "input_audio_buffer.append", "audio": base64.b64encode(chunk).decode()}
            )

    async def _send_response_create(self, response: dict[str, Any] | None = None) -> None:
        event: dict[str, Any] = {"type": "response.create"}
        if response is not None:
            event["response"] = response
        await self.send_event(event)
        if not self._suppress_audio_send:
            return
        # commit 后继续按住音频，直到服务端真正 response.created 再补发，
        # 否则紧跟在 response.create 后面的音频会被服务端自动提交成额外 user turn。
        self._audio_pause_gen += 1
        gen = self._audio_pause_gen

        async def fallback_resume() -> None:
            await asyncio.sleep(5.0)
            if self._suppress_audio_send and self._audio_pause_gen == gen:
                await self._resume_audio()

        asyncio.create_task(fallback_resume())

    def _refresh_response_idle(self) -> None:
        if self._active_responses or self._pending_response:
            self._response_idle.clear()
        else:
            self._response_idle.set()

    async def configure(self) -> None:
        # 字段口径对齐 Qwen-Omni-Realtime 官方文档（qwen3.8-omni-flash-realtime）：
        # 没有 input_modalities / tool_choice 这两个 OpenAI 风格字段，传了会被判为
        # invalid_request_error 而不回 session.updated；音色与音频格式走 audio.*。
        session: dict[str, Any] = {
            "modalities": list(self._cfg.output_modalities),
            "audio": {
                "input": {
                    "format": {
                        "type": "pcm",
                        "sample_rate": self._cfg.audio_sample_rate,
                    }
                },
                "output": {
                    "format": {"type": "pcm"},
                    "voice": self._cfg.voice,
                },
            },
            "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
            "turn_detection": (
                None
                if self._cfg.turn_detection in (None, "", "manual")
                else {"type": self._cfg.turn_detection}
            ),
            "tools": SCREEN_TOOLS,
            "instructions": SYSTEM_PROMPT,
        }
        await self.send_event({"type": "session.update", "session": session})

    async def append_audio(self, pcm: bytes) -> None:
        await self._feed_vad(pcm)
        await self.send_event(
            {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()}
        )

    async def _feed_vad(self, pcm: bytes) -> None:
        """本地能量 VAD：turn_detection=None（manual）时，用户说完一句后自己 commit + response.create。"""
        if self._cfg.turn_detection not in (None, "", "manual"):
            return
        rms = _pcm_rms(pcm)
        n_samples = len(pcm) // 2
        chunk_ms = n_samples * 1000 / max(self._cfg.audio_sample_rate, 1)
        threshold = max(240.0, self._noise_floor * 3.0 + 80.0)
        if not self._vad_speaking:
            self._noise_floor = 0.95 * self._noise_floor + 0.05 * min(rms, 2000.0)
            if rms > threshold:
                self._vad_loud_chunks += 1
                if self._vad_loud_chunks >= 2:
                    self._vad_speaking = True
                    self._vad_speech_ms = 0
                    self._vad_silence_ms = 0
                    self._log("[语音] 开始")
                    if self._active_responses:
                        asyncio.create_task(self.cancel_response())
                    elif self._pending_response:
                        # 还没收到 response.created 时不能 cancel，等 created 再取消
                        self._cancel_when_created = True
            else:
                self._vad_loud_chunks = 0
            return
        self._vad_speech_ms += chunk_ms
        if rms < threshold * 0.7:
            self._vad_silence_ms += chunk_ms
        else:
            self._vad_silence_ms = 0
        if self._vad_silence_ms >= max(200, self._cfg.vad_silence_ms):
            self._vad_speaking = False
            self._log("[语音] 结束")
            if self._vad_speech_ms >= 200:
                self._last_vad_end_at = time.monotonic()
                if self._pending_user_task is None or self._pending_user_task.done():
                    self._pending_user_task = asyncio.create_task(self._commit_and_respond())
                else:
                    self._pending_user_turn = True

    async def _commit_buffer_and_wait(self, timeout: float = 2.0) -> None:
        """提交输入缓冲并等待服务端确认（input_audio_buffer.committed），
        否则紧接着的 response.create 可能赶在用户消息创建前到达，模型会响应上一轮旧输入。"""
        self._commit_acked.clear()
        self._suppress_audio_send = True
        try:
            await self.send_event({"type": "input_audio_buffer.commit"})
            self._last_commit_at = time.monotonic()
            try:
                await asyncio.wait_for(self._commit_acked.wait(), timeout)
            except asyncio.TimeoutError:
                pass
        except Exception:
            await self._resume_audio()
            raise

    async def _commit_and_respond(self) -> None:
        if not self._input_audio_ready.is_set():
            return
        # 若上一轮响应还在生成/排队，先等它结束（说话开始时已发过 cancel），
        # 不要叠加 response.create 把服务端 turn 队列撑爆。
        if not self._response_idle.is_set():
            try:
                await asyncio.wait_for(self._response_idle.wait(), 2.0)
            except asyncio.TimeoutError:
                pass
        async with self._turn_lock:
            if self._last_vad_end_at and self._last_commit_at >= self._last_vad_end_at:
                # 这句话的音频已经被工具回传/自动继续等流程顺便 commit 过了，避免重复建 turn
                self._last_vad_end_at = 0.0
                return
            if not self._response_idle.is_set() or self._vad_speaking:
                # 忙的时候不要先 commit，否则会产生一条没人响应的用户 turn，
                # 多来几次就把服务端 turn 队列(容量 8)撑爆。等空闲后再提交。
                self._pending_user_turn = True
                return
            self._pending_user_turn = False
            self._last_vad_end_at = 0.0
            await self._commit_buffer_and_wait()
            if self._response_idle.is_set() and not self._vad_speaking:
                await self._send_response_create()
            else:
                await self._resume_audio()

    def _schedule_pending_user_turn(self) -> None:
        if not self._pending_user_turn:
            return
        if not self._response_idle.is_set() or self._vad_speaking:
            return
        if self._pending_outputs or self._pending_response:
            return
        if self._pending_user_task is not None and not self._pending_user_task.done():
            return
        self._pending_user_task = asyncio.create_task(self._commit_and_respond())

    async def _wait_images_allowed(self, timeout: float = 1.0) -> bool:
        """等“当前有音频且不在响应中”这个条件成立，超时返回 False。"""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            if self._response_idle.is_set() and self._input_audio_ready.is_set():
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            waiters = []
            if not self._response_idle.is_set():
                waiters.append(asyncio.create_task(self._response_idle.wait()))
            if not self._input_audio_ready.is_set():
                waiters.append(asyncio.create_task(self._input_audio_ready.wait()))
            if not waiters:
                return True
            try:
                done, pending = await asyncio.wait(
                    waiters, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for task in waiters:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*waiters, return_exceptions=True)

    async def append_image(self, jpeg: bytes) -> bool:
        """追加一帧图像；必须“不在响应中且当前输入缓冲已有音频”，否则等一会儿，等不到就跳过。"""
        if not await self._wait_images_allowed(1.0):
            if self._cfg.log_events:
                self._log("[跳过] 模型响应中或缓冲里还没有音频，跳过这帧图像")
            return False
        event = {
            "type": "input_image_buffer.append",
            "event_id": _event_id(),
            "image": base64.b64encode(jpeg).decode(),
        }
        payload = json.dumps(event, ensure_ascii=False)
        async with self._send_lock:
            # 等锁期间可能有新的重置事件发出，再确认一次
            if not (self._response_idle.is_set() and self._input_audio_ready.is_set()):
                return False
            await self._t.send(payload)
        async with self._image_cond:
            self._image_count += 1
            self._image_cond.notify_all()
        return True

    async def _wait_audio_bytes(self, min_bytes: int, timeout: float) -> bool:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while self._audio_bytes_since_reset < min_bytes:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            self._audio_event.clear()
            if self._audio_bytes_since_reset >= min_bytes:
                return True
            try:
                await asyncio.wait_for(self._audio_event.wait(), remaining)
            except asyncio.TimeoutError:
                return False
        return True

    async def _wait_new_image(self, after_count: int, timeout: float) -> bool:
        async with self._image_cond:
            try:
                await asyncio.wait_for(
                    self._image_cond.wait_for(lambda: self._image_count > after_count),
                    timeout,
                )
                return True
            except asyncio.TimeoutError:
                return False

    async def say(self, text: str) -> None:
        """用文字下指令（等价于用户说了一句话）。"""
        self._closing_after_finish = False
        self._update_autonomous(text)
        await self.send_event(
            {
                "type": "conversation.item.create",
                "item": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            }
        )
        await self._send_response_create()

    async def cancel_response(self) -> None:
        try:
            await self.send_event({"type": "response.cancel"})
        except Exception:
            pass

    async def finish(self) -> None:
        try:
            await self.send_event({"type": "session.finish"})
        except Exception:
            pass

    # ---------------- 接收 ----------------
    async def _read_loop(self) -> None:
        try:
            while True:
                raw = await self._t.recv()
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", "ignore")
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    if self._event_log is not None:
                        try:
                            self._event_log(f"[RECV-RAW] {raw[:1000]}")
                        except Exception:
                            pass
                    continue
                if self._event_log is not None:
                    try:
                        self._event_log(f"[RECV] {_brief_event(event)}")
                    except Exception:
                        pass
                if self._cfg.log_events:
                    self._log("[evt]", raw[:600])
                await self._dispatch(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log(f"[ws] 连接结束: {type(exc).__name__}: {exc}")
        finally:
            self._failed.set()
            self._closed.set()

    async def _dispatch(self, event: dict[str, Any]) -> None:
        kind = event.get("type", "")

        if not kind and ("code" in event or "message" in event):
            # 服务端有时不带 type 直接发错误信封（如欠费 Arrearage），随会关闭连接
            code = event.get("code", "")
            message = event.get("message", "")
            request_id = event.get("request_id", "")
            detail = f"code={code}, message={message}"
            if request_id:
                detail += f", request_id={request_id}"
            self._error = detail
            self._log(f"[error] {detail}")
            self._failed.set()
        elif kind == "session.created":
            self._log("[session] 已连接")
            self._created.set()
        elif kind == "session.updated":
            self._log("[session] 配置已生效")
            self._ready.set()
        elif kind == "error":
            err = event.get("error", event)
            if isinstance(err, dict):
                detail = ", ".join(
                    f"{k}={err[k]}" for k in ("type", "code", "message", "param") if k in err
                )
                self._error = detail or json.dumps(err, ensure_ascii=False)
            else:
                self._error = str(err)
            self._log(f"[error] {self._error}")
            msg = self._error or ""
            if "Cannot cancel response before response.created" in msg:
                # 取消发得太早，但 response.create 可能仍会被服务端接受；
                # 不能因此把本地 pending/idle 状态清掉，否则会重复发 response.create。
                self._cancel_when_created = True
            elif "Turn queue overflow" in msg or "Conversation already has an active response" in msg:
                self._pending_response = False
                self._refresh_response_idle()
                self._commit_acked.set()
                if self._suppress_audio_send:
                    self._audio_pause_gen += 1
                    asyncio.create_task(self._resume_audio())
            elif "Error committing input audio buffer" in msg:
                self._commit_acked.set()
                if self._suppress_audio_send:
                    self._audio_pause_gen += 1
                    asyncio.create_task(self._resume_audio())
            else:
                self._failed.set()
                self._commit_acked.set()
        elif kind == "input_audio_buffer.speech_started":
            self._log("[语音] 开始")
        elif kind == "input_audio_buffer.speech_stopped":
            self._log("[语音] 结束")
        elif kind in ("input_audio_buffer.committed", "input_audio_buffer.cleared"):
            # 服务端提交/清空输入缓冲后，图像缓冲需要等新的音频先到
            self._input_audio_ready.clear()
            self._audio_bytes_since_reset = 0
            self._audio_event.clear()
            self._commit_acked.set()
            if kind == "input_audio_buffer.committed":
                self._closing_after_finish = False
        elif kind == "response.created":
            response = event.get("response") or {}
            rid = str(response.get("id") or event.get("response_id") or "")
            if rid:
                self._active_responses.add(rid)
            else:
                self._active_responses.add("<active>")
            self._pending_response = False
            self._refresh_response_idle()
            if self._suppress_audio_send:
                self._audio_pause_gen += 1
                asyncio.create_task(self._resume_audio())
            if self._cancel_when_created:
                self._cancel_when_created = False
                asyncio.create_task(self.cancel_response())
        elif kind == "response.done":
            self._last_assistant_text = self._text
            if self._text:
                print(flush=True)
                if self._on_text:
                    self._on_text(self._text)
                self._text = ""
            response = event.get("response") or {}
            rid = str(response.get("id") or event.get("response_id") or "")
            if rid:
                self._active_responses.discard(rid)
                if not self._active_responses and rid not in ("<active>",):
                    self._active_responses.discard("<active>")
            else:
                self._active_responses.clear()
            self._cancel_when_created = False
            if self._suppress_audio_send:
                self._audio_pause_gen += 1
                asyncio.create_task(self._resume_audio())
            self._refresh_response_idle()
            self._schedule_flush()
            self._maybe_autocontinue()
            self._schedule_pending_user_turn()
        elif kind == "conversation.item.input_audio_transcription.completed":
            transcript = event.get("transcript", "")
            self._log(f"[听到] {transcript}")
            self._update_autonomous(transcript)
            self._maybe_autocontinue()
        elif kind in ("response.text.delta", "response.audio_transcript.delta"):
            delta = event.get("delta", "")
            if delta:
                self._text += delta
                print(delta, end="", flush=True)
        elif kind == "response.audio.delta":
            if self._on_audio:
                self._on_audio(base64.b64decode(event.get("delta", "")))
        elif kind == "response.output_item.added":
            item = event.get("item", {})
            if item.get("type") == "function_call":
                key = item.get("call_id") or item.get("id") or ""
                self._calls[key] = {"name": item.get("name", ""), "args": ""}
        elif kind == "response.function_call_arguments.delta":
            key = _call_key(event)
            call = self._calls.setdefault(key, {"name": "", "args": ""})
            call["args"] += event.get("delta", "")
        elif kind == "response.function_call_arguments.done":
            key = _call_key(event)
            call = self._calls.get(key, {})
            name = event.get("name") or call.get("name", "")
            args = event.get("arguments") or call.get("args", "")
            await self._handle_call(key, name, args)
        elif kind == "response.output_item.done":
            item = event.get("item", {})
            if item.get("type") == "function_call":
                key = item.get("call_id") or item.get("id") or ""
                await self._handle_call(key, item.get("name", ""), item.get("arguments", ""))

    def _update_autonomous(self, text: str) -> None:
        """用户说“自己玩/继续/不要停”时进入自动连续模式，说“停/暂停”时退出。"""
        t = (text or "").strip()
        if not t:
            return
        if re.search(r"(继续|接着|自己玩|自己操作|不要停|别停|一直玩|一直操作)", t):
            self._autonomous = True
            self._autocontinue_streak = 0
            self._log("[模式] 自动连续操作")
        elif re.search(r"(停下|停止|停一下|别玩|别动|暂停|先停|不用了|结束吧|^停$)", t) and not re.search(
            r"(怎么|为什么|咋|吗|？|\?)", t
        ):
            self._autonomous = False
            self._task_active = False
            self._log("[模式] 停止自动连续操作")

    @staticmethod
    def _looks_like_unfinished_action(text: str) -> bool:
        """判断一句纯文字回复是否表示“本来还要动手但漏了工具调用”。
        已完成/询问用户的句子不再催促，避免反复操作或自言自语。"""
        t = (text or "").strip()
        if not t:
            return True
        if re.search(r"[？?]|请问|需要我|要不要|是否|可以吗|你希望|告诉我|有什么.*(帮|需要)", t):
            return False
        if re.search(r"我这就|这就去|马上|现在就|我来|正在|准备|接下来|下一步|然后|先去?|再点|再输入|会去|让我|需要先", t):
            return True
        if re.search(r"我.*(点一下|点击|输入|打开|移动|拖动|滚动|按|切|选)", t):
            return True
        return False

    def _maybe_autocontinue(self) -> None:
        if not self._cfg.auto_continue or not (self._autonomous or self._task_active):
            return
        if self._pending_outputs or self._active_responses or self._pending_response:
            return
        if self._vad_speaking:
            return
        if self._autocontinue_task is not None and not self._autocontinue_task.done():
            return
        if not self._autonomous and not self._looks_like_unfinished_action(self._last_assistant_text):
            self._task_active = False
            return
        if self._autocontinue_streak >= 3:
            self._autonomous = False
            self._task_active = False
            self._log("[模式] 连续 3 次未执行动作，已停止自动继续")
            return
        self._autocontinue_task = asyncio.create_task(self._auto_continue())

    async def _auto_continue(self) -> None:
        """自动连续模式下，模型只回了文字没调工具时，补一帧新画面并催它继续动手。"""
        try:
            await asyncio.sleep(0.15)
            if not self._cfg.auto_continue or not (self._autonomous or self._task_active):
                return
            if self._pending_outputs or self._active_responses or self._pending_response:
                return
            if self._vad_speaking:
                return
            if self._autocontinue_streak >= 3:
                return
            self._autocontinue_streak += 1
            # 先等新画面并提交，让模型看到最新棋盘/界面
            await asyncio.sleep(0.05)
            base = self._image_count
            if self._request_frame is not None:
                self._request_frame()
            await self._wait_new_image(base, 1.5)
            async with self._turn_lock:
                if self._response_idle.is_set() and not self._vad_speaking:
                    if await self._wait_audio_bytes(8000, 1.0):
                        if not (self._response_idle.is_set() and not self._vad_speaking):
                            return
                        self._pending_user_turn = False
                        await self._commit_buffer_and_wait()
                    if not (self._response_idle.is_set() and not self._vad_speaking):
                        await self._resume_audio()
                        return
                    # 用 tool_choice=required 强制这一轮必须产出工具调用，而不是又只回文字；
                    # 不额外插入用户消息，避免多占一轮 turn。
                    await self._send_response_create({"tool_choice": "required"})
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log(f"[自动继续] 失败: {type(exc).__name__}: {exc}")
        finally:
            self._autocontinue_task = None

    async def _handle_call(self, call_id: str, name: str, raw_args: Any) -> None:
        if not name or (call_id and call_id in self._handled):
            return
        if call_id:
            self._handled.add(call_id)
        if self._closing_after_finish:
            self._log(f"[忽略] 任务已结束，不再执行工具 {name}")
            return
        if isinstance(raw_args, str):
            try:
                args = json.loads(raw_args or "{}")
            except json.JSONDecodeError:
                args = {}
        else:
            args = raw_args or {}

        self._autocontinue_streak = 0
        self._log(f"[工具] {name}({args})")
        result = self._on_tool_call(name, args)
        if asyncio.iscoroutine(result):
            result = await result

        if name == "finish" or (isinstance(result, dict) and result.get("action") == "finish"):
            self._autonomous = False
            self._task_active = False
        else:
            self._task_active = True
        self._pending_outputs.append(
            (call_id, json.dumps(result, ensure_ascii=False))
        )
        self._schedule_flush()

    def _schedule_flush(self) -> None:
        if not self._pending_outputs:
            return
        if self._flush_task is not None and not self._flush_task.done():
            return
        self._flush_task = asyncio.create_task(self._flush_outputs())

    async def _flush_outputs(self) -> None:
        """等当前响应结束后回传工具结果；先发一帧新画面再触发下一轮，保证模型能看到操作后的屏幕。
        工具结果回传、commit 和 response.create 在同一把锁里完成，避免留下没人响应的 turn。"""
        try:
            # 1) 等模型当前响应结束
            if not self._response_idle.is_set():
                try:
                    await asyncio.wait_for(self._response_idle.wait(), 10.0)
                except asyncio.TimeoutError:
                    self._pending_response = False
                    self._active_responses.clear()
                    self._refresh_response_idle()
            outputs, self._pending_outputs = self._pending_outputs, []
            is_finish = False
            for _, output in outputs:
                try:
                    data = json.loads(output)
                except Exception:
                    data = {}
                if isinstance(data, dict) and data.get("action") == "finish":
                    is_finish = True
            skip_refresh = True
            for _, output in outputs:
                try:
                    if not json.loads(output).get("no_screen_refresh"):
                        skip_refresh = False
                        break
                except Exception:
                    skip_refresh = False
                    break
            has_audio = False
            if not is_finish and not skip_refresh:
                await asyncio.sleep(0.1)
                base = self._image_count
                if self._request_frame is not None:
                    self._request_frame()
                await self._wait_new_image(base, 1.5)
                has_audio = await self._wait_audio_bytes(8000, 1.5)
                if not has_audio and self._cfg.log_events:
                    self._log("[跳过] 音频缓冲不足，未提交图像")
            # 等空闲且用户没在说话；这期间若用户插话，让用户的回合先走完
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 15.0
            while True:
                if self._response_idle.is_set() and not self._vad_speaking:
                    break
                if loop.time() >= deadline:
                    self._pending_outputs = outputs + self._pending_outputs
                    return
                await asyncio.sleep(0.05)
            async with self._turn_lock:
                if not (self._response_idle.is_set() and not self._vad_speaking):
                    self._pending_outputs = outputs + self._pending_outputs
                    return
                # 2) 回传工具结果
                for call_id, output in outputs:
                    await self.send_event(
                        {
                            "type": "conversation.item.create",
                            "item": {
                                "type": "function_call_output",
                                "call_id": call_id,
                                "output": output,
                            },
                        }
                    )
                if is_finish:
                    # finish 收尾：用 tool_choice=none 关闭本轮 turn，防止再调工具或留下未关闭 turn
                    self._closing_after_finish = True
                    await self._send_response_create(
                        {
                            "tool_choice": "none",
                            "instructions": "任务已经完成。不要调用任何工具，只用一句简短自然的话确认结果。",
                        }
                    )
                    return
                if not skip_refresh and has_audio:
                    self._pending_user_turn = False
                    await self._commit_buffer_and_wait()
                # 3) 触发模型继续
                await self._send_response_create()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._log(f"[flush] 回传工具结果失败: {type(exc).__name__}: {exc}")
        finally:
            self._flush_task = None
            if self._pending_outputs:
                self._schedule_flush()


def _brief_event(event: dict[str, Any]) -> str:
    """把事件压缩成单行用于文件日志：音频/图像大字段只记长度，其余 JSON 保留。"""
    kind = event.get("type", "")
    if kind == "input_audio_buffer.append":
        return f"input_audio_buffer.append audio_chars={len(str(event.get('audio', '')))}"
    if kind == "input_image_buffer.append":
        return f"input_image_buffer.append image_chars={len(str(event.get('image', '')))}"
    if kind == "response.audio.delta":
        return f"response.audio.delta chars={len(str(event.get('delta', '')))}"
    def shrink(obj: Any, depth: int = 0) -> Any:
        if isinstance(obj, str):
            return obj if len(obj) <= 2000 else obj[:1000] + f"...<{len(obj)} chars>"
        if isinstance(obj, dict):
            return {k: shrink(v, depth + 1) for k, v in obj.items()}
        if isinstance(obj, list):
            if depth > 6:
                return f"<list len={len(obj)}>"
            return [shrink(v, depth + 1) for v in obj]
        return obj
    try:
        return json.dumps(shrink(event), ensure_ascii=False)
    except Exception:
        return str(event)[:1000]


def _pcm_rms(pcm: bytes) -> float:
    """16-bit 单声道 PCM 的能量（RMS），用于本地 VAD。"""
    if len(pcm) < 2:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    total = 0
    for s in samples:
        total += s * s
    return math.sqrt(total / len(samples))


def _call_key(event: dict[str, Any]) -> str:
    return str(event.get("call_id") or event.get("item_id") or event.get("id") or "")
