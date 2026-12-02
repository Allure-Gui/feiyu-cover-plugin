"""Regression tests for G-01 shared voice tuning contract and G-10 quiz platform alias normalization."""
from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

PLUGIN = Path(__file__).resolve().parents[1] / "plugin.py"
TREE = ast.parse(PLUGIN.read_text(encoding="utf-8"))
CLASS = next(n for n in TREE.body if isinstance(n, ast.ClassDef) and n.name == "FeiyuCoverPlugin")

CONST_NAMES = {
    "VOICE_DEFAULTS", "VOICE_LIMITS", "VOICE_F0_METHODS",
    "VOICE_PITCH_MODES", "VOICE_OCTAVE_REPAIRS", "VOICE_MIX_PROFILES",
}
METHOD_NAMES = {
    "_voice_body", "_load_voice", "_save_voice", "_voice_equal", "_match_active_preset",
    "_normalize_delivery_platform", "_start_quiz_reserved",
}

FUTURE = next(n for n in TREE.body if isinstance(n, ast.ImportFrom) and n.module == "__future__")
CONSTS = [
    n for n in TREE.body
    if (isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id in CONST_NAMES)
    or (isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id in CONST_NAMES for t in n.targets))
]
STUB = ast.ClassDef(
    name="VoiceContractStub", bases=[], keywords=[], decorator_list=[],
    body=[n for n in CLASS.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in METHOD_NAMES],
)
for fn in STUB.body:
    fn.decorator_list = [
        d for d in fn.decorator_list
        if isinstance(d, ast.Name) and d.id in ("staticmethod", "classmethod")
    ]
MODULE = ast.Module(body=[FUTURE, *CONSTS, STUB], type_ignores=[])
ns = {"json": json, "Path": Path}
exec(compile(ast.fix_missing_locations(MODULE), str(PLUGIN), "exec"), ns)
VoiceContractStub = ns["VoiceContractStub"]


class FakeContractPlugin(VoiceContractStub):
    def __init__(self, tmp_dir: Path, *, platform: str = "WeChat-ClawBot"):
        self._dir = tmp_dir
        self._platform = platform
        self._quiz_preparing = set()
        self.config = SimpleNamespace(
            plugin=SimpleNamespace(enabled=True),
            features=SimpleNamespace(enable_quiz=True),
        )
        self.ctx = SimpleNamespace(logger=SimpleNamespace(warning=lambda *a: None))

    def _voice_path(self) -> Path:
        return self._dir / "voice.json"

    def _load_presets(self) -> dict:
        return {}

    async def _check_scope(self, stream_id, kwargs):
        return True, ""

    async def _resolve_platform(self, stream_id, kwargs):
        return self._platform


class VoiceContractAndQuizTests(unittest.IsolatedAsyncioTestCase):
    def test_tuning_fields_persist_and_match_between_workbench_and_chat(self):
        with TemporaryDirectory() as tmp:
            p = FakeContractPlugin(Path(tmp))
            saved = p._save_voice({
                "pitch": 0,
                "auto_pitch": True,
                "pitch_mode": "auto",
                "octave_repair": "conservative",
                "mix_profile": "soft",
                "formant_shifting": True,
                "formant_qfrency": 1.05,
                "formant_timbre": 1.08,
                "model": "/models/xiaoqi.pth",
                "index": "/models/xiaoqi.index",
            }, persist=True)
            reloaded = p._load_voice()
            self.assertEqual(reloaded["pitch_mode"], "auto")
            self.assertEqual(reloaded["octave_repair"], "conservative")
            self.assertEqual(reloaded["mix_profile"], "soft")
            self.assertAlmostEqual(reloaded["formant_timbre"], 1.08)

            body_from_saved = p._voice_body(saved)
            body_from_chat = p._voice_body(reloaded)
            self.assertEqual(body_from_saved, body_from_chat)
            self.assertEqual(body_from_chat["pitch_mode"], "auto")
            self.assertEqual(body_from_chat["octave_repair"], "conservative")
            self.assertEqual(body_from_chat["mix_profile"], "soft")
            self.assertAlmostEqual(body_from_chat["formant_timbre"], 1.08)

            # 群聊显式手动覆盖半音时自动切到 manual
            manual_override = p._voice_body(reloaded, pitch_override=3)
            self.assertEqual(manual_override["pitch"], 3)
            self.assertEqual(manual_override["pitch_mode"], "manual")
            self.assertFalse(manual_override["auto_pitch"])

    async def test_quiz_blocks_wechat_clawbot_aliases(self):
        with TemporaryDirectory() as tmp:
            for alias in ("weixin_clawbot", "WeChat-ClawBot", "clawbot", "weixin-clawbot-gateway"):
                with self.subTest(alias=alias):
                    p = FakeContractPlugin(Path(tmp), platform=alias)
                    res = await p._start_quiz_reserved("s1", {})
                    self.assertFalse(res["success"])
                    self.assertIn("暂不支持发送语音", res["message"])


if __name__ == "__main__":
    unittest.main()
