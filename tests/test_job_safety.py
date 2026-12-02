"""Concurrency and authorization regressions; no host/API/production data access."""
import asyncio
import time
import unittest
from types import SimpleNamespace
from test_deliver_modes import _load_method, FakePlugin


class JobSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_submit_reservation_and_release(self):
        entered, release = asyncio.Event(), asyncio.Event()
        calls = []
        async def submit(song, kwargs, *, from_tool):
            calls.append(song)
            entered.set()
            await release.wait()
            return {"success": True}
        p = SimpleNamespace(_extract=lambda kw, keys: kw.get("user_id", ""), _submit_reserved=submit)
        method = _load_method("_submit")
        first = asyncio.create_task(method(p, "a", {"stream_id": "s"}, from_tool=True))
        await entered.wait()
        self.assertFalse((await method(p, "b", {"stream_id": "s"}, from_tool=True))["success"])
        release.set()
        await first
        self.assertEqual(calls, ["a"])
        self.assertEqual(p._submitting, set())

    async def test_cross_stream_cancel_denied(self):
        async def allowed(*args): return True, ""
        async def cancel(*args): raise AssertionError("must not call remote cancellation")
        p = SimpleNamespace(_pending={"other": {"stream_id": "b"}}, _check_scope=allowed, jingge_cancel=cancel)
        result = await _load_method("handle_cancel")(p, "other", stream_id="a")
        self.assertFalse(result["success"])

    async def test_cancel_business_rejection_preserves_pending(self):
        class Response:
            status_code = 200
            def raise_for_status(self): pass
            def json(self): return {"ok": False, "message": "already done"}
        async def post(*args, **kwargs): return Response()
        p = SimpleNamespace(_pending={"j": {}}, _client=lambda: SimpleNamespace(post=post))
        result = await _load_method("jingge_cancel")(p, "j")
        self.assertFalse(result["ok"])
        self.assertIn("j", p._pending)

    async def test_quiz_reserves_cached_path(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def start(*args, **kwargs):
            entered.set()
            await release.wait()
            return {"success": True}
        p = SimpleNamespace(_quiz_preparing=set(), _quizzes={}, _start_quiz_reserved=start)
        method = _load_method("_start_quiz", {"time": time})
        first = asyncio.create_task(method(p, "s"))
        await entered.wait()
        self.assertFalse((await method(p, "s"))["success"])
        release.set()
        await first
        self.assertFalse(p._quiz_starting)

    async def test_disconnect_on_second_part_preserves_confirmed_delivery(self):
        p = FakePlugin("full_voice", total_parts=3, card=False)
        p.replies = iter((True, RuntimeError("adapter disconnected")))
        await p.deliver("qq")
        self.assertEqual(p.events, ["part-0", "part-1", "text"])
        self.assertIn("先送出了 1 段", p.texts[0])
        self.assertIn("发送结果未确认", p.notes[0])

    async def test_reload_during_send_does_not_resend(self):
        p = SimpleNamespace()
        await _load_method("_watch_active", {"time": time})(p, "j", {"delivery_status": "sending"})

    async def test_status_cross_stream_explicit_job_denied(self):
        async def allowed(*args): return True, ""
        async def fail_get(*args): raise AssertionError("must not query job belonging to another stream")
        p = SimpleNamespace(
            _pending={"other-job": {"stream_id": "stream-b", "song": "秘密歌"}},
            _recent_done={"stream-b": {"job_id": "done-b", "title": "私聊歌", "finished_at": time.time()}},
            _check_scope=allowed,
            _extract=lambda kw, keys: "",
            _get_job=fail_get,
            _describe=lambda data: str(data),
            _format_recent_done_message=_load_method("_format_recent_done_message"),
        )
        method = _load_method("handle_status", {"time": time})
        r1 = await method(p, "other-job", stream_id="stream-a")
        self.assertFalse(r1["success"])
        self.assertNotIn("秘密歌", r1["message"])
        r2 = await method(p, "done-b", stream_id="stream-a")
        self.assertFalse(r2["success"])
        self.assertNotIn("私聊歌", r2["message"])

    async def test_status_without_job_id_filters_by_stream(self):
        queried = []
        async def allowed(*args): return True, ""
        async def get_job(jid):
            queried.append(jid)
            return {"status": "running", "song": "群A的歌", "message": "换声中", "progress": 0.5}
        p = SimpleNamespace(
            _pending={
                "job-a": {"stream_id": "stream-a", "song": "群A的歌"},
                "job-b": {"stream_id": "stream-b", "song": "群B的歌"},
            },
            _recent_done={},
            _check_scope=allowed,
            _extract=lambda kw, keys: "",
            _get_job=get_job,
            _describe=_load_method("_describe"),
            _format_recent_done_message=_load_method("_format_recent_done_message"),
        )
        result = await _load_method("handle_status", {"time": time})(p, stream_id="stream-a")
        self.assertTrue(result["success"])
        self.assertEqual(queried, ["job-a"])
        self.assertIn("群A的歌", result["message"])
        self.assertNotIn("群B的歌", result["message"])

    async def test_status_idle_does_not_leak_global_jobs(self):
        async def allowed(*args): return True, ""
        def fail_client(): raise AssertionError("must not fetch global /jobs in handle_status")
        p = SimpleNamespace(
            _pending={"job-b": {"stream_id": "stream-b", "song": "群B的歌"}},
            _recent_done={"stream-b": {"job_id": "done-b", "title": "群B已完成", "finished_at": time.time()}},
            _check_scope=allowed,
            _extract=lambda kw, keys: "",
            _client=fail_client,
            _get_job=fail_client,
            _describe=_load_method("_describe"),
            _format_recent_done_message=_load_method("_format_recent_done_message"),
        )
        result = await _load_method("handle_status", {"time": time})(p, stream_id="stream-a")
        self.assertTrue(result["success"])
        self.assertNotIn("群B", result["message"])
        self.assertIn("当前会话目前没有正在进行的翻唱任务", result["message"])

    async def test_status_idle_returns_same_stream_recent_done(self):
        async def allowed(*args): return True, ""
        p = SimpleNamespace(
            _pending={},
            _recent_done={
                "stream-a": {
                    "job_id": "done-a",
                    "title": "起风了",
                    "cache_hit": True,
                    "mode": "highlight",
                    "delivered": True,
                    "finished_at": time.time(),
                },
                "stream-s": {
                    "job_id": "done-s",
                    "title": "大鱼",
                    "cache_hit": False,
                    "mode": "studio",
                    "delivered": False,
                    "finished_at": time.time(),
                },
            },
            _check_scope=allowed,
            _extract=lambda kw, keys: "",
            _format_recent_done_message=_load_method("_format_recent_done_message"),
        )
        method = _load_method("handle_status", {"time": time})
        r1 = await method(p, stream_id="stream-a")
        self.assertTrue(r1["success"])
        self.assertIn("起风了", r1["message"])
        self.assertIn("现成缓存", r1["message"])
        r2 = await method(p, "done-s", stream_id="stream-s")
        self.assertTrue(r2["success"])
        self.assertIn("大鱼", r2["message"])
        self.assertIn("试听工坊", r2["message"])

    async def test_status_requires_stream_id_and_scope(self):
        async def denied(*args): return False, "当前群聊不在翻唱白名单内"
        async def allowed(*args): return True, ""
        p_denied = SimpleNamespace(
            _pending={"job-a": {"stream_id": "stream-a"}},
            _recent_done={},
            _check_scope=denied,
            _extract=lambda kw, keys: "",
        )
        r1 = await _load_method("handle_status", {"time": time})(p_denied, stream_id="stream-a")
        self.assertFalse(r1["success"])
        self.assertIn("白名单", r1["message"])

        p_no_sid = SimpleNamespace(
            _pending={"job-a": {"stream_id": "stream-a"}},
            _recent_done={},
            _check_scope=allowed,
            _extract=lambda kw, keys: "",
        )
        r2 = await _load_method("handle_status", {"time": time})(p_no_sid)
        self.assertFalse(r2["success"])
        self.assertIn("缺少会话信息", r2["message"])

    async def test_status_blocks_remote_stream_mismatch(self):
        async def allowed(*args): return True, ""
        async def get_job(jid):
            return {"status": "running", "song": "越权歌", "stream_id": "stream-b", "progress": 0.4}
        p = SimpleNamespace(
            _pending={"job-a": {"stream_id": "stream-a"}},
            _recent_done={},
            _check_scope=allowed,
            _extract=lambda kw, keys: "",
            _get_job=get_job,
            _describe=_load_method("_describe"),
            _format_recent_done_message=_load_method("_format_recent_done_message"),
        )
        result = await _load_method("handle_status", {"time": time})(p, "job-a", stream_id="stream-a")
        self.assertFalse(result["success"])
        self.assertNotIn("越权歌", result["message"])
