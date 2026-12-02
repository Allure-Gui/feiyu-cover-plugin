"""插件端后端 API 版本提醒与事务级零损一键更新（含维护锁、真实端口监听、抗取消回滚）回归测试。"""
from __future__ import annotations

import asyncio
import http.server
import socketserver
import sys
import threading
import types
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


def _install_sdk_stub() -> None:
    if "maibot_sdk" in sys.modules:
        return
    sdk = types.ModuleType("maibot_sdk")

    class _Base:
        def __init__(self, **kw):
            for k, v in kw.items():
                setattr(self, k, v)

    class _Plugin:
        def __init__(self):
            self.config = None
            self.ctx = SimpleNamespace(
                logger=SimpleNamespace(info=lambda *a, **k: None, warning=lambda *a, **k: None, error=lambda *a, **k: None),
                paths=SimpleNamespace(data_dir="."),
            )

    def _dec(*a, **k):
        return lambda fn: fn

    sdk.API = _dec
    sdk.Command = _dec
    sdk.Tool = _dec
    sdk.Field = lambda default=None, **kw: default
    sdk.MaiBotPlugin = _Plugin
    sdk.PluginConfigBase = _Base

    sdk_types = types.ModuleType("maibot_sdk.types")
    sdk_types.ToolParameterInfo = _Base
    sdk_types.ToolParamType = SimpleNamespace(STRING="string", INTEGER="integer", BOOLEAN="boolean")

    sdk_widgets = types.ModuleType("maibot_sdk.config_widgets")

    class ConfigWidget:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    class ConfigWidgetState:
        def __init__(self, **kw):
            self.__dict__.update(kw)

    sdk_widgets.ConfigWidget = ConfigWidget
    sdk_widgets.ConfigWidgetState = ConfigWidgetState

    sys.modules["maibot_sdk"] = sdk
    sys.modules["maibot_sdk.types"] = sdk_types
    sys.modules["maibot_sdk.config_widgets"] = sdk_widgets


_install_sdk_stub()
import plugin as feiyu_plugin  # noqa: E402
api_updater = feiyu_plugin.api_updater


def _make_plugin(api_base: str = "http://127.0.0.1:19655", api_dir: str = "") -> feiyu_plugin.FeiyuCoverPlugin:
    p = feiyu_plugin.FeiyuCoverPlugin()
    p.config = SimpleNamespace(
        cover=SimpleNamespace(
            api_base=api_base,
            api_key="",
            auto_start_api=True,
            auto_stop_api=True,
            api_dir=api_dir,
            api_runtime="auto",
            api_start_cmd="",
            api_stop_cmd="",
        )
    )
    return p


def _make_api_tree(root: Path, version: str = "0.3.1") -> None:
    (root / "cover_api").mkdir(parents=True, exist_ok=True)
    (root / "assets").mkdir(parents=True, exist_ok=True)
    (root / "runtime").mkdir(parents=True, exist_ok=True)
    (root / "cover_api" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "cover_api" / "app.py").write_text("# old app\n", encoding="utf-8")
    (root / "assets" / "orig.txt").write_text("orig\n", encoding="utf-8")
    (root / "requirements.txt").write_text("fastapi>=0.110\n", encoding="utf-8")
    (root / "config.json").write_text('{"keep": true}\n', encoding="utf-8")
    (root / "runtime" / "keep.bin").write_bytes(b"keep-runtime")


def _write_release_zip(dest: Path, version: str = "0.3.2", *, extra_files: dict[str, str] | None = None) -> None:
    with zipfile.ZipFile(dest, "w") as zf:
        zf.writestr(f"feiyu-cover-api-{version}/cover_api/__init__.py", f'__version__ = "{version}"\n')
        zf.writestr(f"feiyu-cover-api-{version}/cover_api/app.py", f"# app {version}\n")
        zf.writestr(f"feiyu-cover-api-{version}/requirements.txt", "fastapi>=0.110\n")
        for rel, content in (extra_files or {}).items():
            zf.writestr(f"feiyu-cover-api-{version}/{rel}", content)


class _Always404Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(404)
        self.end_headers()

    def log_message(self, format, *args):  # noqa: A002
        pass


class ApiUpdateFlowTests(unittest.TestCase):
    def test_config_widget_warns_when_local_api_outdated_and_shows_clean_when_latest(self):
        with TemporaryDirectory() as tmp:
            api_root = Path(tmp) / "feiyu-cover-api"
            _make_api_tree(api_root, version="0.3.1")
            p = _make_plugin(api_dir=str(api_root))

            with (
                patch.object(p, "_maybe_schedule_remote_check"),
                patch.object(p, "_health_info", AsyncMock(return_value={"status": "ok", "version": "0.3.1"})),
            ):
                st_old = asyncio.run(p.get_config_widget_state())
            self.assertEqual(st_old["api_status"].tone, "warning")
            self.assertIn("0.3.2", st_old["api_status"].text)
            self.assertEqual(st_old["update_api"].tone, "warning")
            self.assertFalse(getattr(st_old["update_api"], "disabled", False))

            with (
                patch.object(p, "_maybe_schedule_remote_check"),
                patch.object(p, "_health_info", AsyncMock(return_value={"status": "ok", "version": "0.3.2"})),
            ):
                st_new = asyncio.run(p.get_config_widget_state())
            self.assertEqual(st_new["api_status"].tone, "success")
            self.assertTrue(getattr(st_new["update_api"], "disabled", False))

    def test_remote_legacy_api_shows_real_manual_guide_without_nonexistent_update_flag(self):
        p = _make_plugin(api_base="http://10.0.0.88:19655", api_dir="")
        with (
            patch.object(p, "_maybe_schedule_remote_check"),
            patch.object(p, "_health_info", AsyncMock(return_value={"status": "ok", "version": "0.3.1"})),
        ):
            st = asyncio.run(p.get_config_widget_state())
        self.assertEqual(st["api_status"].tone, "warning")
        # 旧版 <=0.3.1 不包含 --update 参数，绝不可提示执行 bash install.sh --update
        self.assertNotIn("install.sh --update", st["api_status"].text)
        self.assertIn("git pull", st["api_status"].text)
        self.assertTrue(getattr(st["update_api"], "disabled", False))

        # >=0.3.2 的远程部署支持 bash install.sh --update
        p._remote_api_cache = {"tag": "v0.3.3", "version": "0.3.3", "html_url": "https://example.com"}
        with (
            patch.object(p, "_maybe_schedule_remote_check"),
            patch.object(p, "_health_info", AsyncMock(return_value={"status": "ok", "version": "0.3.2"})),
        ):
            st_new = asyncio.run(p.get_config_widget_state())
        self.assertIn("install.sh --update", st_new["api_status"].text)

        res = asyncio.run(p._run_api_update())
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("conflict_code"), "remote_only")

    def test_jobs_503_and_late_queued_task_before_stop_block_update(self):
        with TemporaryDirectory() as tmp:
            api_root = Path(tmp) / "feiyu-cover-api"
            _make_api_tree(api_root, version="0.3.1")
            p = _make_plugin(api_dir=str(api_root))

            # 1) /jobs 返回 503 时必须拒绝，绝不能当空闲
            fake_client = SimpleNamespace(
                get=AsyncMock(return_value=SimpleNamespace(status_code=503, json=lambda: {})),
            )
            with (
                patch.object(p, "_health_info", AsyncMock(return_value={"status": "ok", "version": "0.3.1"})),
                patch.object(p, "_client", return_value=fake_client),
            ):
                busy, reason = asyncio.run(p._check_api_busy_for_update())
            self.assertTrue(busy)
            self.assertIn("503", reason)

            # 2) 旧版无 /system/maintenance 时：下载前空闲，下载完成停服前有新任务入队 -> 二次复核拦截且绝不调用停服
            def _fake_download(tag, dest_zip, **kw):
                _write_release_zip(dest_zip, "0.3.2")
                return "mock://zip"

            busy_seq = AsyncMock(side_effect=[(False, ""), (True, "下载期间新任务已入队")])
            with (
                patch.object(p, "_health_info", AsyncMock(return_value={"status": "ok", "version": "0.3.1"})),
                patch.object(api_updater, "is_port_listening", return_value=True),
                patch.object(p, "_enter_api_maintenance", AsyncMock(return_value=("unsupported", ""))),
                patch.object(p, "_check_api_busy_for_update", busy_seq),
                patch.object(api_updater, "download_release_zip", side_effect=_fake_download),
                patch.object(p, "_stop_listener") as mock_stop,
            ):
                res = asyncio.run(p._run_api_update())

            self.assertFalse(res["ok"])
            self.assertTrue(res.get("busy"))
            self.assertEqual(busy_seq.await_count, 2)
            mock_stop.assert_not_called()
            self.assertEqual(api_updater.detect_local_version(api_root), "0.3.1")

    def test_real_404_listening_server_blocks_overwrite_without_modifying_files(self):
        with TemporaryDirectory() as tmp:
            api_root = Path(tmp) / "feiyu-cover-api"
            _make_api_tree(api_root, version="0.3.1")

            # 在真实本机临时端口拉起一个返回 404 的陌生 HTTP 服务
            httpd = socketserver.TCPServer(("127.0.0.1", 0), _Always404Handler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                p = _make_plugin(api_base=f"http://127.0.0.1:{port}", api_dir=str(api_root))
                res = asyncio.run(p._run_api_update())
                self.assertFalse(res["ok"])
                self.assertEqual(res.get("conflict_code"), "port_occupied")
                self.assertEqual(api_updater.detect_local_version(api_root), "0.3.1")
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_stale_version_after_restart_triggers_full_rollback_and_cleans_added_assets(self):
        with TemporaryDirectory() as tmp:
            api_root = Path(tmp) / "feiyu-cover-api"
            _make_api_tree(api_root, version="0.3.1")
            p = _make_plugin(api_dir=str(api_root))

            def _fake_download(tag, dest_zip, **kw):
                _write_release_zip(dest_zip, "0.3.2", extra_files={"assets/new-release-note.txt": "must-rollback"})
                return "mock://zip"

            # 更新前 0.3.1 -> 重启后仍错报 0.3.1（非预期目标 0.3.2）-> 必须触发回滚并恢复旧服务验证 0.3.1
            health_seq = [
                {"status": "ok", "version": "0.3.1"},  # 更新前在线
                {"status": "ok", "version": "0.3.1"},  # 重启后误报旧版本！
                {"status": "ok", "version": "0.3.1"},  # 回滚重拉旧版验证
            ]
            port_seq = [True, False, True, False]  # 初始监听 -> 停服释放 -> 回滚前先停残留 -> 释放
            with (
                patch.object(p, "_health_info", AsyncMock(side_effect=health_seq)),
                patch.object(api_updater, "is_port_listening", side_effect=port_seq),
                patch.object(p, "_check_api_busy_for_update", AsyncMock(return_value=(False, ""))),
                patch.object(p, "_enter_api_maintenance", AsyncMock(return_value=("locked", ""))),
                patch.object(p, "_stop_listener", return_value=12345) as mock_stop,
                patch.object(p, "_start_api", AsyncMock(return_value=(True, "ok"))),
                patch.object(api_updater, "download_release_zip", side_effect=_fake_download),
            ):
                res = asyncio.run(p._run_api_update())

            self.assertFalse(res["ok"])
            self.assertTrue(res.get("rolled_back"))
            self.assertEqual(res.get("conflict_code"), "rolled_back")
            self.assertGreaterEqual(mock_stop.call_count, 2)  # 更新前停服 + 回滚前确保新版退出
            self.assertEqual(api_updater.detect_local_version(api_root), "0.3.1")
            self.assertFalse((api_root / "assets" / "new-release-note.txt").exists())
            self.assertTrue((api_root / "assets" / "orig.txt").is_file())

    def test_cancel_during_file_write_waits_for_thread_and_rolls_back_atomically(self):
        with TemporaryDirectory() as tmp:
            api_root = Path(tmp) / "feiyu-cover-api"
            _make_api_tree(api_root, version="0.3.1")
            p = _make_plugin(api_dir=str(api_root))

            entered_write = threading.Event()
            release_write = threading.Event()
            write_finished = threading.Event()
            orig_apply = api_updater.apply_whitelist_update

            def _slow_apply(src_root, dest_root, *, backup_dir=None):
                entered_write.set()
                release_write.wait(timeout=5.0)
                out = orig_apply(src_root, dest_root, backup_dir=backup_dir)
                write_finished.set()
                return out

            def _fake_download(tag, dest_zip, **kw):
                _write_release_zip(dest_zip, "0.3.2", extra_files={"assets/cancelled_extra.txt": "extra"})
                return "mock://zip"

            async def _scenario():
                with (
                    patch.object(p, "_health_info", AsyncMock(return_value=None)),
                    patch.object(api_updater, "is_port_listening", return_value=False),
                    patch.object(api_updater, "download_release_zip", side_effect=_fake_download),
                    patch.object(api_updater, "apply_whitelist_update", side_effect=_slow_apply),
                ):
                    task = asyncio.create_task(p._run_api_update())
                    # 等后台写盘线程进入阻塞点
                    for _ in range(100):
                        if entered_write.is_set():
                            break
                        await asyncio.sleep(0.02)
                    self.assertTrue(entered_write.is_set())

                    # 模拟插件卸载取消更新协程，随后放行写盘线程
                    task.cancel()
                    await asyncio.sleep(0.05)
                    # 写盘线程尚未结束前，更新锁和 updating 标志必须保持占用，绝不提前释放
                    self.assertTrue(p._updating_api)
                    self.assertTrue(p._get_update_lock().locked())

                    release_write.set()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

                    self.assertTrue(write_finished.is_set())
                    self.assertFalse(p._updating_api)
                    self.assertFalse(p._get_update_lock().locked())

            asyncio.run(_scenario())
            # 取消后事务已完整回滚：代码回到 0.3.1，新增非 .py 资源也已清除
            self.assertEqual(api_updater.detect_local_version(api_root), "0.3.1")
            self.assertFalse((api_root / "assets" / "cancelled_extra.txt").exists())
            self.assertTrue((api_root / "assets" / "orig.txt").is_file())

    def test_successful_local_update_verifies_target_version_and_preserves_assets(self):
        with TemporaryDirectory() as tmp:
            api_root = Path(tmp) / "feiyu-cover-api"
            _make_api_tree(api_root, version="0.3.1")
            p = _make_plugin(api_dir=str(api_root))

            health_seq = [
                {"status": "ok", "version": "0.3.1"},  # 更新前在线
                {"status": "ok", "version": "0.3.2"},  # 重启后校验目标版本通过
            ]

            def _fake_download(tag, dest_zip, **kw):
                _write_release_zip(dest_zip, "0.3.2")
                return "mock://zip"

            with (
                patch.object(p, "_health_info", AsyncMock(side_effect=health_seq)),
                patch.object(api_updater, "is_port_listening", side_effect=[True, False]),
                patch.object(p, "_check_api_busy_for_update", AsyncMock(return_value=(False, ""))),
                patch.object(p, "_enter_api_maintenance", AsyncMock(return_value=("locked", ""))),
                patch.object(p, "_stop_listener", return_value=12345),
                patch.object(p, "_start_api", AsyncMock(return_value=(True, "ok"))),
                patch.object(api_updater, "download_release_zip", side_effect=_fake_download),
            ):
                res = asyncio.run(p._run_api_update())

            self.assertTrue(res["ok"], res)
            self.assertEqual(res["old_version"], "0.3.1")
            self.assertEqual(res["new_version"], "0.3.2")
            self.assertEqual(api_updater.detect_local_version(api_root), "0.3.2")
            self.assertIn('"keep": true', (api_root / "config.json").read_text(encoding="utf-8"))
            self.assertEqual((api_root / "runtime" / "keep.bin").read_bytes(), b"keep-runtime")

    def test_maintenance_timeout_still_unlocks_and_rollback_aborts_if_port_stuck(self):
        with TemporaryDirectory() as tmp:
            api_root = Path(tmp) / "feiyu-cover-api"
            _make_api_tree(api_root, version="0.3.1")
            p = _make_plugin(api_dir=str(api_root))

            def _fake_download(tag, dest_zip, **kw):
                _write_release_zip(dest_zip, "0.3.2")
                return "mock://zip"

            # 1) 申请维护锁应答超时 -> finally 仍须携带同一 token 幂等尝试解锁
            leave_mock = AsyncMock()
            with (
                patch.object(p, "_health_info", AsyncMock(return_value={"status": "ok", "version": "0.3.1"})),
                patch.object(api_updater, "is_port_listening", return_value=True),
                patch.object(p, "_check_api_busy_for_update", AsyncMock(return_value=(False, ""))),
                patch.object(api_updater, "download_release_zip", side_effect=_fake_download),
                patch.object(p, "_enter_api_maintenance", AsyncMock(return_value=("error", "timeout"))),
                patch.object(p, "_leave_api_maintenance", leave_mock),
            ):
                res_to = asyncio.run(p._run_api_update())
            self.assertFalse(res_to["ok"])
            leave_mock.assert_awaited_once()
            self.assertTrue(leave_mock.call_args.kwargs.get("token"))

            # 2) 新版启动失败且回滚前端口仍未释放 -> 绝不硬覆写磁盘，必须返回 rolled_back=False
            with (
                patch.object(p, "_health_info", AsyncMock(return_value={"status": "ok", "version": "0.3.1"})),
                patch.object(api_updater, "is_port_listening", side_effect=[True, True]),
                patch.object(p, "_wait_port_free", AsyncMock(side_effect=[True, False])),
                patch.object(p, "_check_api_busy_for_update", AsyncMock(return_value=(False, ""))),
                patch.object(p, "_enter_api_maintenance", AsyncMock(return_value=("locked", ""))),
                patch.object(p, "_stop_listener", return_value=12345),
                patch.object(p, "_start_api", AsyncMock(return_value=(False, "new crash"))),
                patch.object(api_updater, "download_release_zip", side_effect=_fake_download),
                patch.object(api_updater, "restore_backup") as mock_restore,
            ):
                res_stuck = asyncio.run(p._run_api_update())
            self.assertFalse(res_stuck["ok"])
            self.assertFalse(res_stuck.get("rolled_back"))
            self.assertEqual(res_stuck.get("conflict_code"), "rollback_blocked")
            mock_restore.assert_not_called()


if __name__ == "__main__":
    unittest.main()
