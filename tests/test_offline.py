"""离线测试：不联网、不装第三方依赖，验证协议状态机、坐标换算和采集节流逻辑。

运行： python -m unittest tests.test_offline -v
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from actions import ActionExecutor  # noqa: E402
from capture import THUMB_H, THUMB_W, Frame  # noqa: E402
from config import Config  # noqa: E402
from pumps import AudioPump, ScreenPump, mean_abs_diff  # noqa: E402
from realtime import RealtimeClient  # noqa: E402
from tools import SCREEN_TOOLS, resolve_coords  # noqa: E402


class FakeTransport:
    """内存版 WebSocket：预先排好服务端事件，记录客户端发出的事件。"""

    def __init__(self, server_events: list[dict] | None = None) -> None:
        self.sent: list[dict] = []
        self.auto_ack_commit = True
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        for event in server_events or []:
            self._queue.put_nowait(json.dumps(event))

    async def connect(self) -> None:
        pass

    async def send(self, data: str) -> None:
        event = json.loads(data)
        self.sent.append(event)
        if self.auto_ack_commit and event.get("type") == "input_audio_buffer.commit":
            self._queue.put_nowait(json.dumps({"type": "input_audio_buffer.committed"}))

    async def recv(self) -> str:
        return await self._queue.get()

    async def close(self) -> None:
        pass

    def types(self) -> list[str]:
        return [e.get("type") for e in self.sent]


def make_client(cfg: Config, events: list[dict], on_tool_call):
    transport = FakeTransport(events)
    client = RealtimeClient(cfg, transport, on_tool_call=on_tool_call, logger=lambda *a: None)
    return transport, client


def run(coro):
    return asyncio.run(coro)


class ProtocolTests(unittest.TestCase):
    def test_session_update_contains_tools_and_video(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [{"type": "session.created"}], lambda n, a: {})
            await client.start()
            await client.configure()
            await asyncio.sleep(0)
            await client.close()
            return transport

        transport = run(scenario())
        first = transport.sent[0]
        self.assertEqual(first["type"], "session.update")
        session = first["session"]
        self.assertNotIn("input_modalities", session)
        self.assertNotIn("tool_choice", session)
        self.assertEqual(session["audio"]["input"]["format"]["type"], "pcm")
        self.assertEqual(session["audio"]["input"]["format"]["sample_rate"], 16000)
        self.assertEqual(session["audio"]["output"]["format"]["type"], "pcm")
        self.assertEqual(session["audio"]["output"]["voice"], "Tina")
        self.assertIsNone(session["turn_detection"])
        self.assertEqual(session["modalities"], ["text"])
        names = {t["function"]["name"] for t in session["tools"]}
        self.assertIn("click", names)
        self.assertIn("type_text", names)
        self.assertTrue(first["event_id"].startswith("evt_"))

    def test_handshake_order(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(
                cfg,
                [{"type": "session.created"}, {"type": "session.updated"}],
                lambda n, a: {},
            )
            await client.start()
            await client.wait_created(timeout=2)
            await client.configure()
            await client.wait_ready(timeout=2)
            await client.close()
            return transport

        transport = run(scenario())
        self.assertEqual(transport.types()[0], "session.update")

    def test_error_event_fails_wait_ready_immediately(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            await client.send_event({"type": "session.update", "session": {}})
            await transport._queue.put(json.dumps({
                "type": "error",
                "error": {
                    "type": "invalid_request_error",
                    "code": "invalid_value",
                    "message": "Invalid modalities",
                    "param": "session.modalities",
                },
            }))
            try:
                await client.wait_ready(timeout=2)
                return ""
            except RuntimeError as exc:
                return str(exc)
            finally:
                await client.close()

        msg = run(scenario())
        self.assertIn("invalid_value", msg)
        self.assertIn("session.modalities", msg)

    def test_websocket_url_uses_api_ws_path(self):
        from realtime import WebsocketsTransport

        cfg = Config(
            api_key="k",
            ws_url="wss://example.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime",
        )
        t = WebsocketsTransport(cfg.ws_url, cfg.api_key, cfg.model)
        self.assertTrue(t.url.startswith(
            "wss://example.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime"
        ))
        self.assertIn(f"model={cfg.model}", t.url)
        self.assertEqual(Config().ws_url, "")

    def test_wait_ready_requires_session_updated(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            try:
                await client.wait_ready(timeout=0.1)
                return False
            except asyncio.TimeoutError:
                return True
            finally:
                await client.close()

        self.assertTrue(run(scenario()))

    def test_streamed_function_call_dispatches_and_replies(self):
        cfg = Config(api_key="k", dry_run=True, coord_space="normalized")
        executor = ActionExecutor(cfg, (1920, 1080), logger=lambda *a: None)
        executor.set_frame_size(1280, 720)
        calls = []

        def on_tool_call(name, args):
            calls.append((name, args))
            return executor.execute(name, args)

        events = [
            {"type": "session.updated"},
            {"type": "response.created", "response": {"id": "resp_1"}},
            {
                "type": "response.output_item.added",
                "item": {"type": "function_call", "call_id": "call_1", "name": "click"},
            },
            {"type": "response.function_call_arguments.delta", "call_id": "call_1",
             "delta": '{"x": 0.5, "y": 0.25'},
            {"type": "response.function_call_arguments.delta", "call_id": "call_1", "delta": '}'},
            {"type": "response.function_call_arguments.done", "call_id": "call_1",
             "name": "click", "arguments": '{"x": 0.5, "y": 0.25}'},
            # 重复的 done 事件不应该重复执行
            {"type": "response.function_call_arguments.done", "call_id": "call_1",
             "name": "click", "arguments": '{"x": 0.5, "y": 0.25}'},
        ]

        async def scenario():
            transport, client = make_client(cfg, events, on_tool_call)
            await client.start()
            await client.wait_ready(timeout=2)
            await asyncio.sleep(0.05)
            # 响应结束后回传工具结果，并等一帧新画面再继续
            await transport._queue.put(json.dumps(
                {"type": "response.done", "response": {"id": "resp_1"}}
            ))
            await asyncio.sleep(0.25)
            await client.append_audio(b"\x00" * 8000)
            await client.append_image(b"\xff\xd8\xff")
            await asyncio.sleep(0.1)
            await client.close()
            return transport

        transport = run(scenario())
        self.assertEqual(calls, [("click", {"x": 0.5, "y": 0.25})])
        self.assertEqual(executor.log[0]["result"]["x"], 960)
        self.assertEqual(executor.log[0]["result"]["y"], 270)

        types = transport.types()
        self.assertIn("conversation.item.create", types)
        self.assertIn("input_audio_buffer.commit", types)
        self.assertIn("response.create", types)
        image_idx = types.index("input_image_buffer.append")
        commit_idx = types.index("input_audio_buffer.commit")
        create_idx = types.index("response.create")
        self.assertLess(image_idx, commit_idx)
        self.assertLess(commit_idx, create_idx)
        output = next(e for e in transport.sent if e["type"] == "conversation.item.create")
        self.assertEqual(output["item"]["type"], "function_call_output")
        self.assertEqual(output["item"]["call_id"], "call_1")
        self.assertTrue(json.loads(output["item"]["output"])["dry_run"])

    def test_output_item_done_fallback(self):
        cfg = Config(api_key="k", dry_run=True)
        executor = ActionExecutor(cfg, (1920, 1080), logger=lambda *a: None)
        executor.set_frame_size(1920, 1080)
        events = [
            {"type": "session.updated"},
            {"type": "response.created", "response": {"id": "resp_2"}},
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "function_call",
                    "call_id": "call_9",
                    "name": "hotkey",
                    "arguments": '{"keys": ["ctrl", "c"]}',
                },
            },
        ]

        async def scenario():
            transport, client = make_client(
                cfg, events, lambda n, a: executor.execute(n, a)
            )
            await client.start()
            await client.wait_ready(timeout=2)
            await asyncio.sleep(0.05)
            await transport._queue.put(json.dumps(
                {"type": "response.done", "response": {"id": "resp_2"}}
            ))
            await asyncio.sleep(0.25)
            await client.append_audio(b"\x00" * 8000)
            await client.append_image(b"\xff\xd8\xff")
            await asyncio.sleep(0.1)
            await client.close()
            return transport

        transport = run(scenario())
        self.assertEqual(executor.log[0]["result"]["keys"], ["ctrl", "c"])
        self.assertIn("response.create", transport.types())

    def test_audio_and_image_are_base64_encoded(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            await client.append_audio(b"\x01\x02")
            await client.append_image(b"\xff\xd8\xff")
            await client.close()
            return transport

        transport = run(scenario())
        audio = transport.sent[0]
        image = transport.sent[1]
        self.assertEqual(audio["type"], "input_audio_buffer.append")
        self.assertEqual(base64.b64decode(audio["audio"]), b"\x01\x02")
        self.assertEqual(image["type"], "input_image_buffer.append")
        self.assertEqual(base64.b64decode(image["image"]), b"\xff\xd8\xff")

    def test_image_gated_by_audio_and_response_state(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()

            async def push(event):
                await transport._queue.put(json.dumps(event))
                await asyncio.sleep(0)  # 让读循环处理

            # 1) 从未发过音频：图像应被跳过
            ok0 = await client.append_image(b"\xff\xd8\xff")
            await client.append_audio(b"\x00" * 320)
            ok1 = await client.append_image(b"\xff\xd8\xff")
            # 2) 发起响应后（模型响应期间）不能发图像
            await client.say("hi")
            await push({"type": "response.created", "response": {"id": "resp_1"}})
            await client.append_audio(b"\x00" * 320)
            ok2 = await client.append_image(b"\xff\xd8\xff")
            # 3) response.done 后响应结束；缓冲区里已有音频，可直接发图
            await push({"type": "response.done", "response": {"id": "resp_1"}})
            ok3 = await client.append_image(b"\xff\xd8\xff")
            await client.close()
            return transport, ok0, ok1, ok2, ok3

        transport, ok0, ok1, ok2, ok3 = run(scenario())
        self.assertEqual((ok0, ok1, ok2, ok3), (False, True, False, True))
        images = [e for e in transport.sent if e["type"] == "input_image_buffer.append"]
        self.assertEqual(len(images), 2)

    def test_local_vad_commits_after_speech_with_manual_mode(self):
        cfg = Config(api_key="k", audio_sample_rate=16000, audio_chunk_ms=100)
        loud = (10000).to_bytes(2, "little", signed=True) * 1600  # 100ms 强音
        quiet = b"\x00" * 3200

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            for _ in range(3):  # 300ms 说话
                await client.append_audio(loud)
            for _ in range(9):  # 900ms 静音 -> 触发结束
                await client.append_audio(quiet)
            await asyncio.sleep(0.05)
            await client.close()
            return transport

        transport = run(scenario())
        types = transport.types()
        self.assertIn("input_audio_buffer.commit", types)
        self.assertEqual(types.count("input_audio_buffer.commit"), 1)
        idx = types.index("input_audio_buffer.commit")
        self.assertEqual(types[idx + 1], "response.create")

    def test_local_vad_ignores_pure_silence(self):
        cfg = Config(api_key="k", audio_sample_rate=16000, audio_chunk_ms=100)
        quiet = b"\x00" * 3200

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            for _ in range(20):
                await client.append_audio(quiet)
            await client.close()
            return transport

        transport = run(scenario())
        self.assertNotIn("input_audio_buffer.commit", transport.types())
        self.assertNotIn("response.create", transport.types())

    def test_say_sends_text_item_then_response(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            await client.say("打开记事本")
            await client.close()
            return transport

        transport = run(scenario())
        self.assertEqual(transport.types(), ["conversation.item.create", "response.create"])
        self.assertEqual(
            transport.sent[0]["item"]["content"][0]["text"], "打开记事本"
        )


class AutonomousModeTests(unittest.TestCase):
    def test_autonomous_keyword_detection(self):
        cfg = Config(api_key="k")
        client = RealtimeClient(cfg, FakeTransport(), on_tool_call=lambda n, a: {}, logger=lambda *a: None)
        client._update_autonomous("新开一局，自己玩。")
        self.assertTrue(client._autonomous)
        client._update_autonomous("继续啊，我没说停，你就不要停。")
        self.assertTrue(client._autonomous)
        client._update_autonomous("你怎么停下来了？")
        self.assertTrue(client._autonomous)
        client._update_autonomous("好了，停下来别玩了")
        self.assertFalse(client._autonomous)


class AutoContinueFlowTests(unittest.TestCase):
    def test_text_only_response_in_autonomous_mode_triggers_continue(self):
        cfg = Config(api_key="k", auto_continue=True)

        async def scenario():
            events = [
                {"type": "session.updated"},
                {"type": "response.created", "response": {"id": "resp_a"}},
                {"type": "response.text.delta", "delta": "好的，我继续"},
                {"type": "response.done", "response": {"id": "resp_a"}},
            ]
            transport, client = make_client(cfg, events, lambda n, a: {})
            client._update_autonomous("新开一局，自己玩。")
            await client.append_audio(b"\x00" * 8000)

            def request_frame():
                asyncio.create_task(client.append_image(b"\xff\xd8\xff"))

            client.set_frame_requester(request_frame)
            await client.start()
            await asyncio.sleep(0.5)
            # 自动继续后模型又开始响应，确认新一轮已经触发
            client._autonomous = False
            await client.close()
            return transport

        transport = run(scenario())
        types = transport.types()
        self.assertIn("input_audio_buffer.commit", types)
        creates = [e for e in transport.sent if e.get("type") == "response.create"]
        self.assertTrue(creates)
        self.assertEqual(creates[0].get("response", {}).get("tool_choice"), "required")


class CommitAckOrderTests(unittest.TestCase):
    def test_response_create_waits_for_commit_ack(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            transport.auto_ack_commit = False
            await client.start()
            await client.append_audio(b"\x00" * 320)
            task = asyncio.create_task(client._commit_and_respond())
            await asyncio.sleep(0.05)
            before = list(transport.types())
            await transport._queue.put(json.dumps({"type": "input_audio_buffer.committed"}))
            await asyncio.sleep(0.05)
            after = list(transport.types())
            await task
            await client.close()
            return before, after

        before, after = run(scenario())
        self.assertIn("input_audio_buffer.commit", before)
        self.assertNotIn("response.create", before)
        self.assertIn("response.create", after)


class InterruptCancelTests(unittest.TestCase):
    def test_pending_response_defers_cancel_until_created(self):
        cfg = Config(api_key="k", vad_silence_ms=200)

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            await client.send_event({"type": "response.create"})
            loud = (10000).to_bytes(2, "little", signed=True) * 1600
            await client.append_audio(loud)
            await client.append_audio(loud)
            await asyncio.sleep(0.05)
            before = [e for e in transport.sent if e.get("type") == "response.cancel"]
            await transport._queue.put(json.dumps({"type": "response.created", "response": {"id": "r1"}}))
            await asyncio.sleep(0.05)
            after = [e for e in transport.sent if e.get("type") == "response.cancel"]
            await client.close()
            return before, after

        before, after = run(scenario())
        self.assertEqual(before, [])
        self.assertEqual(len(after), 1)

    def test_cancel_too_early_error_keeps_pending_state(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            await client.send_event({"type": "response.create"})
            await transport._queue.put(json.dumps({
                "type": "error",
                "error": {"type": "invalid_request_error", "message": "Cannot cancel response before response.created", "param": "response"},
            }))
            await asyncio.sleep(0.05)
            pending = client._pending_response
            idle = client._response_idle.is_set()
            await client.close()
            return pending, idle

        pending, idle = run(scenario())
        self.assertTrue(pending)
        self.assertFalse(idle)


class AutoContinueClassificationTests(unittest.TestCase):
    def test_completion_and_question_do_not_trigger_continue(self):
        cfg = Config(api_key="k", auto_continue=True)

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            client._task_active = True
            client._last_assistant_text = "小猫点好了，接下来需要我做什么？"
            client._maybe_autocontinue()
            await asyncio.sleep(0.2)
            active = client._task_active
            tasks = client._autocontinue_task
            await client.close()
            return transport, active, tasks

        transport, active, tasks = run(scenario())
        self.assertNotIn("response.create", transport.types())
        self.assertFalse(active)
        self.assertIsNone(tasks)

    def test_promise_without_tool_still_triggers_required_tool(self):
        cfg = Config(api_key="k", auto_continue=True)

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            client._task_active = True
            client._last_assistant_text = "Chrome 打开了，我点一下地址栏输入百度网址。"
            await client.append_audio(b"\x00" * 8000)

            def request_frame():
                asyncio.create_task(client.append_image(b"\xff\xd8\xff"))

            client.set_frame_requester(request_frame)
            await client.start()
            client._maybe_autocontinue()
            await asyncio.sleep(0.5)
            await client.close()
            return transport

        transport = run(scenario())
        creates = [e for e in transport.sent if e.get("type") == "response.create"]
        self.assertTrue(creates)
        self.assertEqual(creates[0].get("response", {}).get("tool_choice"), "required")


class AudioSuppressionTests(unittest.TestCase):
    def test_no_audio_between_commit_and_response_created(self):
        cfg = Config(api_key="k")

        async def scenario():
            transport, client = make_client(cfg, [], lambda n, a: {})
            await client.start()
            await client.append_audio(b"\x01\x00" * 1600)
            await client._commit_buffer_and_wait()
            commit_idx = max(
                i for i, e in enumerate(transport.sent) if e.get("type") == "input_audio_buffer.commit"
            )
            await client.append_audio(b"\x02\x00" * 1600)
            await client._send_response_create()
            mid = transport.types()[commit_idx + 1:]
            await transport._queue.put(json.dumps({
                "type": "response.created", "response": {"id": "r_audio"},
            }))
            await asyncio.sleep(0.05)
            after = transport.types()[commit_idx + 1:]
            await client.close()
            return mid, after

        mid, after = run(scenario())
        self.assertNotIn("input_audio_buffer.append", mid)
        self.assertEqual(mid[-1], "response.create")
        self.assertIn("input_audio_buffer.append", after)


class FinishStopsLoopTests(unittest.TestCase):
    def test_finish_closes_turn_without_tools(self):
        cfg = Config(api_key="k")
        events = [
            {"type": "session.updated"},
            {"type": "response.created", "response": {"id": "resp_f"}},
            {
                "type": "response.function_call_arguments.done",
                "response_id": "resp_f",
                "call_id": "call_f",
                "name": "finish",
                "arguments": '{"summary": "done"}',
            },
            {"type": "response.done", "response": {"id": "resp_f"}},
        ]

        async def scenario():
            transport, client = make_client(
                cfg, events, lambda n, a: {"ok": True, "action": "finish", "summary": "done"}
            )
            await client.start()
            await asyncio.sleep(0.3)
            await client.close()
            return transport

        transport = run(scenario())
        self.assertIn("conversation.item.create", transport.types())
        creates = [e for e in transport.sent if e.get("type") == "response.create"]
        self.assertEqual(len(creates), 1)
        self.assertEqual(creates[0].get("response", {}).get("tool_choice"), "none")


class TextCallbackTests(unittest.TestCase):
    def test_assistant_text_is_reported_on_response_done(self):
        cfg = Config(api_key="k")
        got = []

        async def scenario():
            events = [
                {"type": "response.text.delta", "delta": "已经"},
                {"type": "response.text.delta", "delta": "打开浏览器"},
                {"type": "response.done", "response": {"id": "r1"}},
            ]
            transport = FakeTransport(events)
            client = RealtimeClient(
                cfg, transport, on_tool_call=lambda n, a: {},
                on_text=got.append, logger=lambda *a: None,
            )
            await client.start()
            await asyncio.sleep(0.1)
            await client.close()

        run(scenario())
        self.assertEqual(got, ["已经打开浏览器"])


class AutoContinueTaskActiveTests(unittest.TestCase):
    def test_task_active_triggers_continue_without_keyword(self):
        cfg = Config(api_key="k", auto_continue=True)

        async def scenario():
            events = [
                {"type": "session.updated"},
                {"type": "response.created", "response": {"id": "resp_t"}},
                {"type": "response.done", "response": {"id": "resp_t"}},
            ]
            transport, client = make_client(cfg, events, lambda n, a: {})
            client._task_active = True  # 之前已经调用过工具
            await client.append_audio(b"\x00" * 8000)

            def request_frame():
                asyncio.create_task(client.append_image(b"\xff\xd8\xff"))

            client.set_frame_requester(request_frame)
            await client.start()
            await asyncio.sleep(0.5)
            await client.close()
            return transport

        transport = run(scenario())
        self.assertIn("response.create", transport.types())


class AutoContinueDisabledByDefaultTests(unittest.TestCase):
    def test_auto_continue_is_off_by_default(self):
        cfg = Config(api_key="k")

        async def scenario():
            events = [
                {"type": "session.updated"},
                {"type": "response.created", "response": {"id": "resp_a"}},
                {"type": "response.text.delta", "delta": "好，继续玩。"},
                {"type": "response.done", "response": {"id": "resp_a"}},
            ]
            transport, client = make_client(cfg, events, lambda n, a: {})
            client._update_autonomous("自己玩")
            await client.append_audio(b"\x00" * 8000)
            await client.start()
            await asyncio.sleep(0.4)
            await client.close()
            return transport

        transport = run(scenario())
        self.assertNotIn("response.create", transport.types())


class ClickGuardTests(unittest.TestCase):
    def test_duplicate_click_is_blocked_without_screen_refresh(self):
        cfg = Config(api_key="k", dry_run=True)
        ex = ActionExecutor(cfg, (1920, 1080), logger=lambda *a: None)
        r1 = ex.execute("click", {"x": 0.5, "y": 0.5})
        r2 = ex.execute("click", {"x": 0.5, "y": 0.5})
        r3 = ex.execute("click", {"x": 0.6, "y": 0.5})
        self.assertTrue(r1["ok"])
        self.assertFalse(r2["ok"])
        self.assertTrue(r2.get("no_screen_refresh"))
        self.assertTrue(r3["ok"])
        # 中间做过其他操作后，允许再次点击同一个按钮（例如重新点 New Game）
        ex.execute("hotkey", {"keys": ["left"]})
        r4 = ex.execute("click", {"x": 0.6, "y": 0.5})
        self.assertTrue(r4["ok"])


class DotenvTests(unittest.TestCase):
    def test_load_dotenv_sets_missing_and_keeps_existing(self):
        import os
        import tempfile
        from config import load_dotenv

        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False, encoding="utf-8") as f:
            f.write("# comment\nDASHSCOPE_API_KEY=from-file\nDASHSCOPE_WS_URL=\"wss://example\"\n")
            path = f.name
        old_key = os.environ.get("DASHSCOPE_API_KEY")
        old_url = os.environ.pop("DASHSCOPE_WS_URL", None)
        try:
            os.environ["DASHSCOPE_API_KEY"] = "from-env"
            load_dotenv(path)
            self.assertEqual(os.environ["DASHSCOPE_API_KEY"], "from-env")
            self.assertEqual(os.environ["DASHSCOPE_WS_URL"], "wss://example")
        finally:
            os.unlink(path)
            if old_key is None:
                os.environ.pop("DASHSCOPE_API_KEY", None)
            else:
                os.environ["DASHSCOPE_API_KEY"] = old_key
            if old_url is None:
                os.environ.pop("DASHSCOPE_WS_URL", None)
            else:
                os.environ["DASHSCOPE_WS_URL"] = old_url


class CoordinateTests(unittest.TestCase):
    def test_normalized(self):
        self.assertEqual(resolve_coords(0.5, 0.5, "normalized", (1280, 720), (1920, 1080)),
                         (960, 540))

    def test_image_pixels_are_scaled(self):
        self.assertEqual(resolve_coords(640, 360, "image", (1280, 720), (1920, 1080)),
                         (960, 540))

    def test_screen_pixels_passthrough(self):
        self.assertEqual(resolve_coords(100, 200, "screen", (1280, 720), (1920, 1080)),
                         (100, 200))

    def test_auto_picks_space(self):
        self.assertEqual(resolve_coords(0.25, 0.5, "auto", (1280, 720), (1920, 1080)),
                         (480, 540))
        self.assertEqual(resolve_coords(640, 360, "auto", (1280, 720), (1920, 1080)),
                         (960, 540))

    def test_clamped_to_screen(self):
        self.assertEqual(resolve_coords(99999, -50, "screen", (1280, 720), (1920, 1080)),
                         (1919, 0))

    def test_bad_value_raises(self):
        with self.assertRaises(ValueError):
            resolve_coords("abc", 1, "normalized", (1280, 720), (1920, 1080))


class SafetyTests(unittest.TestCase):
    def test_dangerous_hotkey_blocked(self):
        cfg = Config(api_key="k")
        executor = ActionExecutor(cfg, (1920, 1080), logger=lambda *a: None)
        result = executor.execute("hotkey", {"keys": ["alt", "f4"]})
        self.assertFalse(result["ok"])
        self.assertIn("拦截", result["error"])

    def test_unknown_tool(self):
        cfg = Config(api_key="k")
        executor = ActionExecutor(cfg, (1920, 1080), logger=lambda *a: None)
        self.assertFalse(executor.execute("rm_rf", {})["ok"])

    def test_abort_stops_execution(self):
        cfg = Config(api_key="k")
        executor = ActionExecutor(cfg, (1920, 1080), logger=lambda *a: None)
        executor.abort()
        self.assertFalse(executor.execute("click", {"x": 1, "y": 1})["ok"])

    def test_tool_schemas_are_wellformed(self):
        for tool in SCREEN_TOOLS:
            self.assertEqual(tool["type"], "function")
            func = tool["function"]
            self.assertTrue(func["name"] and func["description"])
            self.assertEqual(func["parameters"]["type"], "object")
            self.assertIn("required", func["parameters"])


class StaticScreenSource:
    def __init__(self) -> None:
        self.n = 0

    def grab(self) -> Frame:
        self.n += 1
        thumb = bytes([10]) * (THUMB_W * THUMB_H)
        return Frame(b"jpeg", 1280, 720, 1920, 1080, thumb)

    def close(self) -> None:
        pass


class ChangingScreenSource(StaticScreenSource):
    def grab(self) -> Frame:
        self.n += 1
        thumb = bytes([(self.n * 9) % 256]) * (THUMB_W * THUMB_H)
        return Frame(b"jpeg", 1280, 720, 1920, 1080, thumb)


class PumpTests(unittest.TestCase):
    def test_mean_abs_diff(self):
        self.assertEqual(mean_abs_diff(b"\x00\x00", b"\x00\x00"), 0.0)
        self.assertEqual(mean_abs_diff(b"\x00\x00", b"\x04\x04"), 4.0)
        self.assertEqual(mean_abs_diff(b"\x00", b""), 255.0)

    def test_images_wait_for_first_audio(self):
        sent: list[Frame] = []

        async def send(frame):
            sent.append(frame)

        async def scenario():
            gate = asyncio.Event()
            pump = ScreenPump(ChangingScreenSource(), send, fps=10, diff_threshold=0,
                              audio_gate=gate)
            task = asyncio.create_task(pump.run())
            await asyncio.sleep(0.25)
            before = len(sent)
            gate.set()
            await asyncio.sleep(0.25)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return before, len(sent)

        before, after = run(scenario())
        self.assertEqual(before, 0, "音频没发之前不应该发图像")
        self.assertGreater(after, 0)

    def test_rate_limit_respected(self):
        sent: list[float] = []

        async def send(frame):
            sent.append(asyncio.get_running_loop().time())

        async def scenario():
            pump = ScreenPump(ChangingScreenSource(), send, fps=10, diff_threshold=0)
            task = asyncio.create_task(pump.run())
            await asyncio.sleep(0.55)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return sent

        stamps = run(scenario())
        self.assertGreaterEqual(len(stamps), 3)
        for a, b in zip(stamps, stamps[1:]):
            self.assertGreaterEqual(b - a, 0.09, "帧间隔必须 ≥ 1/fps")

    def test_identical_frames_are_skipped(self):
        sent: list[Frame] = []

        async def send(frame):
            sent.append(frame)

        async def scenario():
            pump = ScreenPump(StaticScreenSource(), send, fps=20, diff_threshold=1.5)
            task = asyncio.create_task(pump.run())
            await asyncio.sleep(0.4)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            return pump

        pump = run(scenario())
        self.assertEqual(len(sent), 1, "屏幕没变化时只应发第一帧")
        self.assertGreater(pump.skipped, 3)

    def test_audio_pump_signals_first_chunk(self):
        chunks = []

        class Source:
            def start(self, on_chunk):
                import threading

                threading.Timer(0.05, lambda: on_chunk(b"\x00" * 320)).start()

            def stop(self):
                pass

        first = []

        async def send(data):
            chunks.append(data)

        async def scenario():
            pump = AudioPump(Source(), send, on_first_chunk=lambda: first.append(True))
            task = asyncio.create_task(pump.run())
            await asyncio.sleep(0.3)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        run(scenario())
        self.assertEqual(len(chunks), 1)
        self.assertEqual(first, [True])


if __name__ == "__main__":
    unittest.main(verbosity=2)
