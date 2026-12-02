import json
import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from mentat_wiki import checkpoint, config, util
from scripts import make_demo_vault, smoke


class TestConcurrentStores(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, MENTAT_CONFIG=str(self.root / "config.json"))
        env.start()
        self.addCleanup(env.stop)

    def race(self, update):
        ready = threading.Barrier(2)
        atomic = util.write_atomic

        def slow_write(*args, **kwargs):
            # Widen the interval between the read and the atomic replacement.
            time.sleep(0.05)
            atomic(*args, **kwargs)

        def run(name):
            ready.wait(timeout=5)
            update(name)

        with patch.object(util, "write_atomic", slow_write), ThreadPoolExecutor(2) as pool:
            list(pool.map(run, ("one", "two")))

    def test_concurrent_registrations(self):
        self.race(lambda name: config.register(self.root / name, name))
        for name in ("one", "two"):
            self.assertEqual(config.project_for(self.root / name), name)

    def test_concurrent_checkpoints(self):
        self.race(lambda name: checkpoint.record({"session_id": name, "cwd": str(self.root)}))
        data = json.loads((self.root / "checkpoints.json").read_text(encoding="utf-8"))
        self.assertEqual(set(data[util.path_key(self.root)]), {"one", "two"})

    def test_checkpoint_written_while_waiting_for_the_lock_is_kept(self):
        # A writer that started earlier but got the lock later must not treat the newer entry as
        # being from the future and drop it.
        with util.lock(self.root / "locks" / "checkpoints"):
            waiting = threading.Thread(
                target=checkpoint.record, args=({"session_id": "two", "cwd": str(self.root)},))
            waiting.start()
            time.sleep(0.15)
            (self.root / "checkpoints.json").write_text(json.dumps(
                {util.path_key(self.root): {"one": {"id": "one", "ts": time.time(), "n": 1}}}),
                encoding="utf-8")
        waiting.join(timeout=5)
        data = json.loads((self.root / "checkpoints.json").read_text(encoding="utf-8"))
        self.assertEqual(set(data[util.path_key(self.root)]), {"one", "two"})

    def test_concurrent_sessions(self):
        self.race(lambda name: util.record_session(name, self.root / name))
        for name in ("one", "two"):
            self.assertEqual(util.recorded_session(self.root / name), name)

    def hook_updates(self):
        return [
            ("checkpoints.json", lambda: checkpoint.record({"session_id": "one", "cwd": str(self.root)})),
            ("sessions.json", lambda: util.record_session("one", self.root)),
        ]

    def test_held_store_locks_skip_updates(self):
        for name, record in self.hook_updates():
            with self.subTest(name=name), util.lock(self.root / "locks" / Path(name).stem):
                start = time.monotonic()
                record()
                self.assertLess(time.monotonic() - start, 1)
                self.assertFalse((self.root / name).exists())

    def test_hook_replace_budget_and_default_retries(self):
        with patch.object(os, "replace", side_effect=PermissionError) as replace:
            for name, record in self.hook_updates():
                with self.subTest(name=name):
                    start = time.monotonic()
                    record()
                    self.assertLess(time.monotonic() - start, 1)
                    self.assertFalse((self.root / name).exists())
                    self.assertFalse(list(self.root.glob(".tmp-*")))
            replace.reset_mock()
            with patch.object(time, "sleep") as sleep, self.assertRaises(PermissionError):
                util.write_atomic(self.root / "ordinary", "text")
            self.assertEqual(replace.call_count, 20)
            self.assertEqual([args[0] for args, _ in sleep.call_args_list],
                             [0.05 * i for i in range(1, 20)])

    def test_hook_read_errors_preserve_existing_stores(self):
        for name, record in self.hook_updates():
            path = self.root / name
            path.write_text("{}", encoding="utf-8")
            with patch.object(Path, "read_text", side_effect=PermissionError):
                record()
            self.assertEqual(path.read_text(encoding="utf-8"), "{}")

    def test_session_variable_order(self):
        with patch.dict(os.environ, MENTAT_SESSION="mentat01-extra", CLAUDE_CODE_SESSION_ID="abcd1234-extra",
                        CLAUDE_SESSION_ID="legacy01-extra"):
            self.assertEqual(util.default_origin(), "session:mentat01")
            del os.environ["MENTAT_SESSION"]
            self.assertEqual(util.default_origin(), "session:abcd1234")
            del os.environ["CLAUDE_CODE_SESSION_ID"]
            self.assertEqual(util.default_origin(), "session:legacy01")

    def test_script_environments_drop_claude_session(self):
        with patch.dict(os.environ, CLAUDE_CODE_SESSION_ID="abcd1234-extra", CLAUDECODE="1"):
            for env in (smoke.clean_env(self.root), make_demo_vault.demo_env(self.root)):
                self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
                self.assertNotIn("CLAUDECODE", env)
