"""Exercise companion API publication without importing its GPU/service runtime."""
import ast
import os
import subprocess
import tempfile
import threading
import unittest
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace


def _locate_companion_api() -> Path:
    override = os.environ.get("FEIYU_COVER_API_APP", "").strip()
    if override:
        return Path(override)
    repo_root = Path(__file__).resolve().parents[1]
    for candidate in (
        repo_root.parent / "feiyu-cover-api" / "cover_api" / "app.py",
        repo_root.parent / "cover_api" / "app.py",
    ):
        if candidate.is_file():
            return candidate
    return repo_root.parent / "feiyu-cover-api" / "cover_api" / "app.py"


API = _locate_companion_api()


@unittest.skipUnless(API.is_file(), "companion API not installed here")
class AtomicAudioTests(unittest.TestCase):
    def load(self, run):
        tree = ast.parse(API.read_text(encoding="utf-8"))
        wanted_funcs = {"_audio_lock_for", "_atomic_audio_run"}
        wanted_classes = {"_PathLock"}
        wanted_assigns = {"_AUDIO_LOCKS_GUARD", "_AUDIO_ENCODE_LOCKS"}
        nodes = []
        for n in tree.body:
            if isinstance(n, ast.ClassDef) and n.name in wanted_classes:
                nodes.append(n)
            elif isinstance(n, ast.FunctionDef) and n.name in wanted_funcs:
                nodes.append(n)
            elif isinstance(n, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id in wanted_assigns for t in n.targets
            ):
                nodes.append(n)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and n.target.id in wanted_assigns:
                nodes.append(n)
        ns = {
            "Path": Path,
            "threading": threading,
            "uuid": uuid,
            "weakref": weakref,
            "subprocess": SimpleNamespace(run=run, CompletedProcess=subprocess.CompletedProcess),
        }
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(API), "exec"), ns)
        return ns["_atomic_audio_run"]

    def test_concurrent_encodes_coalesce_and_publish_complete_files(self):
        calls = {"count": 0}
        started = threading.Event()
        release = threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "clip.mp3"

            def run(command, **kwargs):
                calls["count"] += 1
                temp = Path(command[-1])
                temp.write_bytes(b"partial")
                started.set()
                release.wait(timeout=5)
                self.assertFalse(dest.exists())
                temp.write_bytes(b"complete-audio")
                return SimpleNamespace(returncode=0)

            encode = self.load(run)
            with ThreadPoolExecutor(2) as pool:
                f1 = pool.submit(encode, ["ffmpeg", str(dest)])
                self.assertTrue(started.wait(timeout=5))
                f2 = pool.submit(encode, ["ffmpeg", str(dest)])
                release.set()
                self.assertEqual(f1.result().returncode, 0)
                self.assertEqual(f2.result().returncode, 0)
            self.assertEqual(calls["count"], 1)
            self.assertEqual(dest.read_bytes(), b"complete-audio")
            self.assertEqual(list(Path(directory).iterdir()), [dest])

    def test_failure_never_publishes_partial_output(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "clip.mp3"

            def run(command, **kwargs):
                Path(command[-1]).write_bytes(b"partial")
                raise subprocess.TimeoutExpired(command, 120)

            with self.assertRaises(subprocess.TimeoutExpired):
                self.load(run)(["ffmpeg", str(dest)])
            self.assertEqual(list(Path(directory).iterdir()), [])
