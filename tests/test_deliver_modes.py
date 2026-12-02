"""Offline tests for cover delivery. The backend and host send RPCs are fakes."""
from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import hashlib
import html as html_lib
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

PLUGIN = Path(__file__).resolve().parents[1] / "plugin.py"
TREE = ast.parse(PLUGIN.read_text(encoding="utf-8"))
CLASS = next(n for n in TREE.body if isinstance(n, ast.ClassDef) and n.name == "FeiyuCoverPlugin")
METHODS = {
    "_normalize_delivery_platform", "_should_use_qq_master", "_platform_from_kwargs",
    "_resolve_platform", "_resolve_stream_meta", "_group_id", "_extract", "_unwrap_streams",
    "_stream_is_group", "_send_ok", "_normalize_deliver_mode", "_build_song_card_html",
    "_send_song_card", "_send_media_segment", "_voice_segment", "_send_highlight",
    "_deliver", "_send_voice_parts", "_send_file", "jingge_send",
}
# Exercise the real plugin methods without imports, SDK setup or a live plugin context.
STUB = ast.ClassDef(
    name="PluginMethods", bases=[], keywords=[], decorator_list=[],
    body=[n for n in CLASS.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in METHODS],
)
next(n for n in STUB.body if n.name == "jingge_send").decorator_list = []
FUTURE = next(n for n in TREE.body if isinstance(n, ast.ImportFrom) and n.module == "__future__")
MODULE = ast.Module(body=[FUTURE, STUB], type_ignores=[])
ns = {"base64": base64, "hashlib": hashlib, "html_lib": html_lib, "time": time,
      "asyncio": SimpleNamespace(sleep=AsyncMock())}
exec(compile(ast.fix_missing_locations(MODULE), str(PLUGIN), "exec"), ns)
PluginMethods = ns["PluginMethods"]


def _load_method(name, extra_ns=None):
    """Load individual job safety methods without creating the plugin context."""
    node = next(n for n in CLASS.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    node = ast.parse(ast.unparse(node)).body[0]
    node.decorator_list = []
    module = ast.Module(body=[FUTURE, node], type_ignores=[])
    scope = {**ns, "asyncio": asyncio, "contextlib": contextlib, **(extra_ns or {})}
    exec(compile(ast.fix_missing_locations(module), str(PLUGIN), "exec"), scope)
    return scope[name]


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b"audio"):
        self.status_code = status_code
        self._json = json_data or {}
        self.content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("backend details omitted from outbound messages")

    def json(self):
        return self._json

    async def aiter_bytes(self):
        yield self.content


class FakeClient:
    def __init__(self, total_parts):
        self.total_parts = total_parts
        self.highlight = FakeResponse(content=b"highlight")
        self.audio = FakeResponse(content=b"ID3audio")
        self.voice_info_status = 200
        self.unavailable_part = None
        self.job_response = FakeResponse(json_data={"status": "done", "meta": {"title": "雨爱"}})
        self.calls = []

    async def get(self, path, params=None, timeout=None):
        self.calls.append((path, params))
        if path.endswith("/highlight"):
            return self.highlight
        if path.endswith("/voice-info"):
            return FakeResponse(self.voice_info_status, {"parts": self.total_parts})
        if "/voice-part/" in path:
            idx = int(path.rsplit("/", 1)[1])
            if idx == self.unavailable_part:
                return FakeResponse(404)
            return FakeResponse(content=f"part-{idx}".encode())
        if path == "/jobs/job1":
            if isinstance(self.job_response, Exception):
                raise self.job_response
            return self.job_response
        raise AssertionError(path)

    @asynccontextmanager
    async def stream(self, method, path, timeout=None):
        assert method == "GET" and path.endswith("/audio")
        self.calls.append((path, None))
        yield self.audio


class FakePlugin(PluginMethods):
    def __init__(self, mode="highlight", *, observed="", total_parts=5, max_parts=8, card=True):
        self.config = SimpleNamespace(cover=SimpleNamespace(
            deliver_mode=mode, max_voice_parts=max_parts, voice_part_interval=0.5, send_song_card=card,
        ))
        self.client = FakeClient(total_parts)
        self.events = []
        self.payloads = []
        self.cards = []
        self.texts = []
        self.notes = []
        self.logs = []
        self.replies = iter(())
        self._pending = {}
        self._stream_cache = {}
        self._stream_cache_ts = 0
        self.saved = []
        self.tasks = []

        def log(fmt, *args):
            self.logs.append(fmt % args)

        async def hybrid(segments, stream_id, processed_plain_text=""):
            assert stream_id == "stream1" and len(segments) == 1
            seg = segments[0]
            self.payloads.append(seg)
            if seg["type"] == "voice":
                binary = base64.b64decode(seg["binary_data_base64"], validate=True)
                assert seg["hash"] == hashlib.sha256(binary).hexdigest()
                self.events.append(binary.decode())
            else:
                self.events.append(seg["type"])
            result = next(self.replies, {"success": True})
            if isinstance(result, Exception):
                raise result
            return result

        async def image(b64, stream_id):
            assert b64 == "card-png" and stream_id == "stream1"
            self.events.append("image")
            return self.image_reply

        async def text(msg, stream_id):
            assert stream_id == "stream1"
            self.events.append("text")
            self.texts.append(msg)
            return self.text_reply

        async def render(html, **kwargs):
            assert kwargs["allow_network"] is False
            self.cards.append(html)
            if isinstance(self.render_reply, Exception):
                raise self.render_reply
            return self.render_reply

        async def streams(platform):
            assert platform in ("all_platforms", "qq")
            # Do not infer QQ from a different stream, including from the legacy QQ query.
            items = [{"session_id": "other-stream", "platform": "qq"}]
            if observed:
                items.append({"session_id": "stream1", "platform": observed})
            return {"success": True, "streams": items}

        self.image_reply = {"sent": True}
        self.text_reply = True
        self.render_reply = {"image_base64": "card-png"}
        self.ctx = SimpleNamespace(
            logger=SimpleNamespace(warning=log, error=log, info=log, debug=log),
            send=SimpleNamespace(hybrid=hybrid, image=image, text=text),
            chat=SimpleNamespace(get_all_streams=streams),
            render=SimpleNamespace(html2png=render),
        )

    def _client(self):
        return self.client

    def _spawn(self, coro):
        if coro.cr_code.co_name == "send_once":
            self.tasks.append(coro)
        else:
            coro.close()

    def _save_state(self):
        self.saved.append(self._pending["job1"]["delivery_result"])

    async def _get_bot_nickname(self):
        return "麦弦"

    async def _pet_notify(self, *args, **kwargs):
        pass

    async def _append_planner_note(self, stream_id, note):
        self.notes.append(note)

    async def deliver(self, platform="", *, pending=False, **kwargs):
        record = {"stream_id": "stream1", "platform": platform, **kwargs}
        if pending:
            self._pending["job1"] = record
        await self._deliver("job1", {"meta": {"title": "雨爱", "duration": 290}}, record)


class DeliverModeTests(unittest.IsolatedAsyncioTestCase):
    def test_normalize_all_four_modes(self):
        for label, key in (
            ("副歌高潮直出（58秒·推荐）", "highlight"),
            ("从头分段发送（前2段×60秒）", "two_parts"),
            ("整首完整分段发送（每段60秒·连续发完）", "full_voice"),
            ("直接发送完整 MP3 音频文件", "full_file"),
        ):
            with self.subTest(key=key):
                self.assertEqual(PluginMethods._normalize_deliver_mode(label), key)
                self.assertEqual(PluginMethods._normalize_deliver_mode(key), key)

    def test_qq_master_only_for_explicit_aliases(self):
        for name in ("qq", " QQ-Official_Adapter ", "onebot-v11", "NapCat", "SnowLuma-Gateway"):
            self.assertTrue(PluginMethods._should_use_qq_master(name), name)
        for name in ("", "qq-other", "discord", "telegram", "weixin_clawbot"):
            self.assertFalse(PluginMethods._should_use_qq_master(name), name)

    async def test_telegram_stream_overrides_qq_override_and_full_file_uses_voice(self):
        p = FakePlugin("full_file", observed=" Telegram ", total_parts=3)
        await p.deliver("qq_official")
        self.assertEqual(p.events, ["image", "part-0", "part-1", "part-2"])
        self.assertIn("整首分段 · 最多8段", p.cards[0])
        self.assertNotIn("计划 ·", p.cards[0])
        self.assertNotIn("44.1kHz", p.cards[0])
        self.assertEqual([params["for_qq"] for path, params in p.client.calls if "/voice-part/" in path], [0, 0, 0])
        self.assertIn("已确认 3 段", p.notes[0])

    async def test_file_mode_uses_only_inline_bytes_when_qq_official_is_identified(self):
        p = FakePlugin("full_file")
        await p.deliver(" QQ-Official-Adapter ")
        self.assertEqual(p.events, ["image", "file"])
        self.assertIn("完整音频", p.cards[0])
        self.assertNotIn("计划 ·", p.cards[0])
        self.assertEqual(p.payloads, [{"type": "file", "data": {
            "name": "雨爱.mp3", "mime_type": "audio/mpeg", "size": "8", "base64": "SUQzYXVkaW8=",
        }}])
        self.assertIn("已发送完整 MP3 音频文件", p.notes[0])

    async def test_bare_qq_and_onebot_use_silk_without_unsupported_file_payload(self):
        for alias, observed in (("qq_official", "qq"), ("SnowLuma", ""), (" NapCat-Adapter ", "")):
            with self.subTest(alias=alias, observed=observed):
                p = FakePlugin("full_file", observed=observed, total_parts=2)
                await p.deliver(alias)
                self.assertEqual(p.events, ["image", "part-0", "part-1"])
                self.assertEqual([params["for_qq"] for path, params in p.client.calls if "/voice-part/" in path], [1, 1])
                self.assertIn("整首分段", p.cards[0])

    async def test_weixin_card_says_studio_and_only_sends_supported_types(self):
        p = FakePlugin("full_file", observed="WeChat-ClawBot")
        await p.deliver("telegram")
        self.assertEqual(p.events, ["image", "text"])
        self.assertIn("试听工坊收听", p.cards[0])
        self.assertNotIn("320k", p.cards[0])
        self.assertIn("当前微信适配器暂不支持", p.texts[0])
        self.assertEqual(p.client.calls, [])

    async def test_unknown_platform_sends_one_text_even_if_hinted_qq(self):
        for observed, hint in (("", ""), ("new-adapter?secret=fixture", "qq"), ("", "qq-unrelated")):
            with self.subTest(observed=observed, hint=hint):
                p = FakePlugin("full_file", observed=observed)
                p.text_reply = False
                await p.deliver(hint)
                self.assertEqual(p.events, ["text"])
                self.assertIn("试听工坊", p.texts[0])
                self.assertNotIn("secret", repr((p.texts, p.logs, p.notes)))
                self.assertNotIn("已提示", p.notes[0])
                self.assertEqual(p.client.calls, [])

    async def test_ordered_segments_retry_only_rejected_index_then_report_cap_once(self):
        p = FakePlugin("full_voice", total_parts=5, max_parts=4)
        p.replies = iter((True, {"sent": False}, {"sent": True}, {"success": True}, True))
        await p.deliver("onebot11", pending=True)
        self.assertEqual(p.events, ["image", "part-0", "part-1", "part-1", "part-2", "part-3", "text"])
        self.assertEqual([path.rsplit("/", 1)[1] for path, _ in p.client.calls if "/voice-part/" in path], ["0", "1", "2", "3"])
        self.assertIn("整首分段 · 最多4段", p.cards[0])
        self.assertIn("先给你唱前 4 段", p.texts[0])
        self.assertNotIn("试听工坊", p.texts[0])
        self.assertEqual(p.saved, [{"total_parts": 5, "requested_parts": 4, "sent_indices": [0, 1, 2, 3],
                                    "truncated": True, "status": "partial"}])

    async def test_two_parts_mode_stays_silent_after_normal_two_part_delivery(self):
        p = FakePlugin("two_parts", total_parts=5)
        await p.deliver("onebot11", pending=True)
        self.assertEqual(p.events, ["image", "part-0", "part-1"])
        self.assertEqual(p.texts, [])
        self.assertIn("分段演唱 · 前2段", p.cards[0])

    async def test_partial_delivery_stops_without_sending_full_file_or_later_parts(self):
        p = FakePlugin("full_voice")
        p.replies = iter((True, False, {"success": False}))
        await p.deliver("qq_official")
        self.assertEqual(p.events, ["image", "part-0", "part-1", "part-1", "text"])
        self.assertIn("已经发出的 1 段", p.texts[0])
        self.assertNotIn("试听工坊", p.texts[0])
        self.assertIn("已确认 1 段", p.notes[0])

    async def test_highlight_unavailable_falls_back_to_two_parts(self):
        p = FakePlugin(observed="tg", card=False)
        p.client.highlight = FakeResponse(404)
        await p.deliver()
        self.assertEqual(p.events, ["part-0", "part-1"])
        self.assertEqual(p.texts, [])
        self.assertIn("已确认 2 段", p.notes[0])
        self.assertEqual(p.client.calls[0][1], {"seconds": 58, "for_qq": 0})

    async def test_card_failure_does_not_block_highlight_or_add_failure_notice(self):
        p = FakePlugin(observed="qq")
        p.render_reply = RuntimeError("private fixture")
        await p.deliver()
        self.assertEqual(p.events, ["highlight"])
        self.assertIn("副歌高潮直出", p.cards[0])
        self.assertNotIn("计划 ·", p.cards[0])
        self.assertIn("已发送副歌高潮语音条", p.notes[0])
        self.assertEqual(p.client.calls[0][1], {"seconds": 58, "for_qq": 1})
        self.assertNotIn("private fixture", repr(p.logs))

    async def test_voice_failure_not_announced_when_file_fallback_succeeds(self):
        p = FakePlugin("two_parts")
        p.replies = iter((False, {"success": False}, {"sent": True}))
        await p.deliver("qq_official")
        self.assertEqual(p.events, ["image", "part-0", "part-0", "file"])
        self.assertIn("分段演唱 · 前2段", p.cards[0])
        self.assertIn("已发送完整 MP3 音频文件", p.notes[0])

    async def test_file_failure_falls_back_to_ordered_voice_and_is_never_retried(self):
        p = FakePlugin("full_file", total_parts=2)
        p.replies = iter((False, True, True))
        await p.deliver("qq_official")
        self.assertEqual(p.events, ["image", "file", "part-0", "part-1"])
        self.assertNotIn("MP3", p.notes[0])

    async def test_total_failures_send_exactly_one_final_notice(self):
        p = FakePlugin("full_file")
        p.replies = iter((False, False, False))
        await p.deliver("qq_official")
        self.assertEqual(p.events, ["image", "file", "part-0", "part-0", "text"])
        self.assertIn("这次语音没能顺利发出来", p.texts[0])
        self.assertNotIn("已发出的 0 段", p.texts[0])
        self.assertIn("未能发送", p.notes[0])

    async def test_unconfirmed_segment_keeps_confirmed_prefix_and_does_not_replay(self):
        for result in (TimeoutError("private fixture"), {"success": False, "error": "private fixture"}, {"ok": True}):
            with self.subTest(result=type(result)):
                p = FakePlugin("two_parts")
                p.replies = iter((True, result))
                await p.deliver("qq_official", pending=True)
                self.assertEqual(p.events, ["image", "part-0", "part-1", "text"])
                self.assertEqual(p.saved[0]["status"], "unconfirmed")
                self.assertEqual(p.saved[0]["sent_indices"], [0])
                self.assertIn("没太确认到", p.texts[0])
                self.assertNotIn("private fixture", repr((p.logs, p.texts, p.notes)))

    async def test_unconfirmed_primary_does_not_trigger_alternate_audio(self):
        for mode, primary in (("highlight", "highlight"), ("full_file", "file")):
            with self.subTest(mode=mode):
                p = FakePlugin(mode)
                p.replies = iter((TimeoutError(),))
                await p.deliver("qq_official")
                self.assertEqual(p.events, ["image", primary, "text"])
                self.assertIn("没确认到", p.texts[0])

    async def test_oversized_file_falls_back_without_sending_file(self):
        p = FakePlugin("full_file", total_parts=2)
        p.client.audio = FakeResponse(content=b"x" * (10 * 1024 * 1024 + 1))
        await p.deliver("qq_official")
        self.assertEqual(p.events, ["image", "part-0", "part-1"])

    async def test_manual_rpc_queues_delivery_and_redacts_job_read_error(self):
        p = FakePlugin("two_parts", observed="telegram", total_parts=1)
        p.client.job_response = TimeoutError("private fixture")
        failed = await p.jingge_send("job1", "stream1")
        self.assertFalse(failed["ok"])
        self.assertNotIn("private fixture", repr((failed, p.logs)))
        p.client.job_response = FakeResponse(json_data={"status": "done"})
        queued = await p.jingge_send("job1", "stream1", platform="qq_official")
        self.assertTrue(queued["ok"])
        self.assertIn("正在发送", queued["message"])
        self.assertEqual(p.events, [])
        await p.tasks.pop()
        self.assertEqual(p.events, ["image", "part-0"])


if __name__ == "__main__":
    unittest.main()
