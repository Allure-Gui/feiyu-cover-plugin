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
