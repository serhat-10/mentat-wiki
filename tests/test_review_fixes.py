import errno
import os
import site
import time
from pathlib import Path
from unittest.mock import patch

from mentat_wiki import checkpoint, config, installer, util
from mentat_wiki.vault import VaultError
from tests.test_mentat import Base


class TestReviewFixes(Base):
    def test_keep_rollback_preserves_concurrent_index_edit(self):
        page = self.v.wiki / "ideas" / "cache.md"
        self.v.propose("idea", "Cache")
        pending = self.v.pending()
        answer = self.v._answer

        def fail(*args, **kwargs):
            answer(*args, **kwargs)
            self.assertTrue(page.is_file())
            self.assertIn(b"[[cache]]", self.v.index.read_bytes())
            self.v.index.write_bytes(b"manual edit")
            raise OSError("late failure")

        with patch.object(self.v, "_answer", fail), self.assertRaisesRegex(VaultError, r"index\.md"):
            self.v.keep("idea", "Cache", "Summary")
        self.assertEqual(self.v.index.read_bytes(), b"manual edit")
        self.assertEqual(self.v.pending(), pending)
        self.assertFalse(page.exists())
        self.assertEqual(self.v.events(), [])

    def fail_after_answer(self, edit=None):
        """An `_answer` that records the outcome, runs `edit`, then fails like a late disk error."""
        answer = self.v._answer

        def fail(*args, **kwargs):
            answer(*args, **kwargs)
            self.assertEqual(self.v.pending(), [])
            self.assertEqual(len(self.v.events()), 1)
            if edit:
                edit()
            raise OSError("late failure")
        return fail

    def test_keep_rollback_keeps_externally_rewritten_page(self):
        page = self.v.wiki / "ideas" / "cache.md"
        edited = b"# Cache\n\nSaved by an editor while keep was running.\n"
        self.v.propose("idea", "Cache")
        pending, index = self.v.pending(), self.v.index.read_bytes()
        fail = self.fail_after_answer(lambda: page.write_bytes(edited))
        with patch.object(self.v, "_answer", fail), \
                self.assertRaisesRegex(VaultError, r"untouched: wiki/ideas/cache\.md") as caught:
            self.v.keep("idea", "Cache", "Summary")
        self.assertEqual(str(caught.exception.__cause__), "late failure")
        self.assertEqual(page.read_bytes(), edited)
        self.assertEqual(self.v.index.read_bytes(), index)
        self.assertEqual(self.v.pending(), pending)
        self.assertEqual(self.v.events(), [])

    def test_keep_rollback_restores_reused_reservation(self):
        page = self.v.wiki / "ideas" / "cache.md"
        page.touch()
        with patch.object(self.v, "_answer", self.fail_after_answer()), \
                self.assertRaisesRegex(OSError, "late failure"):
            self.v.keep("idea", "Cache", "Summary")
        self.assertEqual(page.read_bytes(), b"")
        with patch.object(util, "write_atomic_bytes", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            self.v.keep("idea", "Fresh", "Summary")
        self.assertFalse((self.v.wiki / "ideas" / "fresh.md").exists())

    def test_rollback_continues_after_failed_restore(self):
        page = self.v.wiki / "ideas" / "cache.md"
        self.v.propose("idea", "Cache")
        pending = (self.v.state / "pending.json").read_bytes()
        index = self.v.index.read_bytes()
        atomic = util.write_atomic_bytes

        def locked_index(path, data, **kwargs):
            if path == self.v.index and data == index:  # only the restoration of index.md
                raise PermissionError(13, "Access is denied", str(path))
            atomic(path, data, **kwargs)

        with patch.object(self.v, "_answer", self.fail_after_answer()), \
                patch.object(util, "write_atomic_bytes", locked_index), \
                self.assertRaisesRegex(VaultError, r"could not restore: wiki/index\.md") as caught:
            self.v.keep("idea", "Cache", "Summary")
        self.assertEqual(str(caught.exception.__cause__), "late failure")
        self.assertIn(b"[[cache]]", self.v.index.read_bytes())
        self.assertEqual((self.v.state / "pending.json").read_bytes(), pending)
        self.assertEqual(self.v.events(), [])
        self.assertFalse(page.exists())

    def partial_ledger_write(self, foreign=b""):
        """Ledger appends store the first half of the line (then `foreign`, another writer's bytes)
        and fail like a full disk."""
        real_open = open

        class HalfWrite:
            def __init__(self, f):
                self.f = f

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                self.f.close()

            def write(self, data):
                self.f.write(data[:len(data) // 2] + foreign)
                self.f.flush()
                raise OSError(errno.ENOSPC, "No space left on device")

        def fake_open(file, mode="r", *args, **kwargs):
            f = real_open(file, mode, *args, **kwargs)
            return HalfWrite(f) if Path(file).name == "feedback.jsonl" and "a" in mode else f
        return patch("mentat_wiki.vault.open", fake_open, create=True)

    def test_partial_ledger_append_is_truncated_on_rollback(self):
        self.v.register_project("my-app")
        self.v.note("my-app", "First note")
        ledger = self.v.state / "feedback.jsonl"
        page = self.v.project_dir("my-app") / "experiments.md"
        before, page_before = ledger.read_bytes(), page.read_bytes()
        with self.partial_ledger_write(), self.assertRaisesRegex(OSError, "No space left"):
            self.v.note("my-app", "Second note")
        self.assertEqual(ledger.read_bytes(), before)  # no half line for the next event to join
        self.assertEqual(page.read_bytes(), page_before)
        self.v.note("my-app", "Third note")
        self.assertEqual([e["title"] for e in self.v.events()], ["First note", "Third note"])

    def test_partial_first_ledger_append_removes_the_new_ledger(self):
        self.v.register_project("my-app")
        ledger = self.v.state / "feedback.jsonl"
        with self.partial_ledger_write(), self.assertRaisesRegex(OSError, "No space left"):
            self.v.note("my-app", "First note")
        self.assertFalse(ledger.exists())
        self.assertFalse((self.v.project_dir("my-app") / "experiments.md").exists())

    def test_foreign_bytes_after_partial_append_name_the_ledger(self):
        self.v.register_project("my-app")
        self.v.note("my-app", "First note")
        ledger = self.v.state / "feedback.jsonl"
        page = self.v.project_dir("my-app") / "experiments.md"
        before, page_before = ledger.read_bytes(), page.read_bytes()
        with self.partial_ledger_write(foreign=b"\nwritten by another tool\n"), \
                self.assertRaisesRegex(VaultError, r"untouched: \.mentat/feedback\.jsonl") as caught:
            self.v.note("my-app", "Second note")
        self.assertIsInstance(caught.exception.__cause__, OSError)
        after = ledger.read_bytes()
        self.assertTrue(after.startswith(before) and after.endswith(b"written by another tool\n"))
        self.assertEqual(page.read_bytes(), page_before)  # the page is still restored

    def test_wrap_restores_and_replaces_legacy_bytes(self):
        folder = self.v.register_project("my-app")
        paths = [folder / name for name in ("status.md", "open-threads.md")]
        for path in paths:
            path.write_bytes(b"legacy \x96 text\r\n")
        with patch.object(self.v, "record", side_effect=OSError), self.assertRaises(OSError):
            self.v.wrap("my-app", "Updated", threads=["Review"])
        for path in paths:
            self.assertEqual(path.read_bytes(), b"legacy \x96 text\r\n")
        self.v.wrap("my-app", "Updated", threads=["Review"])
        for path, marker in zip(paths, ("Updated", "Review")):
            self.assertIn(marker, path.read_text(encoding="utf-8"))

    def test_exact_duplicate_missing_from_glob(self):
        self.v.keep("idea", "Cache", "Summary")
        with patch.object(Path, "rglob", return_value=[]), self.assertRaisesRegex(VaultError, "already exists"):
            self.v.keep("idea", "Cache", "Again")

    def test_keep_reuses_empty_reservation(self):
        path = self.v.wiki / "ideas" / "cache.md"
        path.touch()
        self.assertEqual(self.v.keep("idea", "Cache", "Summary"), path)
        self.assertIn(b"# Cache", path.read_bytes())
        # A 0-byte file does not override a real page with the same slug in another folder.
        (self.v.wiki / "concepts" / "taken.md").write_text("# Taken\n", encoding="utf-8")
        (self.v.wiki / "ideas" / "taken.md").touch()
        self.assertEqual(self.v.keep("idea", "Taken", "Summary"), self.v.wiki / "ideas" / "taken-2.md")

    def test_equivalent_proposal_title_is_kept(self):
        self.v.propose("idea", "Cache plan")
        self.v.keep("idea", "Cache plan", "Summary", proposal_title='"CACHE   PLAN"')
        self.assertEqual(self.v.events()[-1]["outcome"], "kept")
        self.v.propose("idea", "Explicit edit")
        self.v.keep("idea", "Explicit edit", "Summary", edited=True, proposal_title="Explicit edit")
        self.assertEqual(self.v.events()[-1]["outcome"], "edited")

    def test_registration_preserves_moved_and_aliased_links(self):
        link = "projects/my-app/status"
        cases = (
            f"## Custom\r\n* [[{link}]]\r\n## Projects\r\n",
            f"## Custom\r\n* [[{link}|My project]]\r\n## Projects\r\n",
            f"## Projects\r\n- [[{link}]]: One (projects)\r\n- [[{link}]]: Two (projects)\r\n",
        )
        for text in cases:
            with self.subTest(text=text):
                original = text.encode()
                self.v.index.write_bytes(original)
                self.v.register_project("my-app")
                self.assertEqual(self.v.index.read_bytes(), original)
        self.v.index.write_text("## Projects\n\n_(none yet)_\n", encoding="utf-8")
        self.v.register_project("my-app")
        self.assertIn(f"- [[{link}]]:", self.v.index.read_text(encoding="utf-8"))

    def test_sweep_uses_short_lock_timeout(self):
        self.v.propose("idea", "Cache")
        with patch.object(util, "lock", side_effect=TimeoutError) as lock, self.assertRaises(TimeoutError):
            self.v.sweep_expired()
        args, kwargs = lock.call_args
        timeout = kwargs.get("timeout", args[1] if len(args) > 1 else 10)
        self.assertLessEqual(timeout, 1)

    def test_home_vault_and_config_locks_are_distinct(self):
        cfg = self.v.state / "config.json"
        with patch.dict(os.environ, MENTAT_CONFIG=str(cfg)):
            with util.lock(self.v.state):
                start = time.monotonic()
                with config.edit() as data:
                    self.assertTrue((cfg.parent / "locks" / "config" / "lock").is_file())
                    data["vault"] = str(self.root)
                self.assertLess(time.monotonic() - start, 1)
                config.save({"vault": str(self.root)})
                target = self.root / "applied.json"
                installer.apply({target: None}, {target: "{}\n"}, target, None)
            self.assertFalse((cfg.parent / "lock").exists())
            checkpoint.record({"session_id": "abcd1234", "cwd": str(self.root)})
            util.record_session("abcd1234", self.root)
            self.assertTrue((cfg.parent / "locks" / "checkpoints").is_dir())
            self.assertTrue((cfg.parent / "locks" / "sessions").is_dir())
            self.assertFalse((cfg.parent / "checkpoints.json.lock").exists())
            self.assertFalse((cfg.parent / "sessions.json.lock").exists())
            with config.edit():
                self.assertFalse((cfg.parent / "lock").exists())

    def test_user_launcher_requires_user_package(self):
        active, user, copies, user_site = (self.root / n for n in ("venv", "user", "copies", "site"))
        name = "mentat-wiki.exe" if os.name == "nt" else "mentat-wiki"
        for folder, data in ((active, b"active"), (user, b"user"), (copies, b"user")):
            folder.mkdir()
            (folder / name).write_bytes(data)

        def scripts(key, scheme=None):
            return str(user if scheme else active)

        with patch.object(installer.sysconfig, "get_path", side_effect=scripts), \
                patch.object(site, "getusersitepackages", return_value=str(user_site)):
            with patch.object(installer.shutil, "which", return_value=str(active / name)):
                self.assertEqual(installer.command(None, {}), "mentat-wiki")
            for folder in (user, copies):
                with patch.object(installer.shutil, "which", return_value=str(folder / name)):
                    self.assertTrue(installer.command(None, {}).endswith(" -m mentat_wiki"))
                    with patch.object(installer, "__file__", str(user_site / "mentat_wiki" / "installer.py")):
                        self.assertEqual(installer.command(None, {}), "mentat-wiki")

    def test_wrong_launcher_in_scripts_folder(self):
        name = "mentat-wiki.exe" if os.name == "nt" else "mentat-wiki"
        launcher = self.root / name
        launcher.write_bytes(b"launcher")
        other = self.root / "another-tool"
        other.write_bytes(b"another command")
        self.assertTrue(installer.launches_this(launcher, [self.root]))
        self.assertFalse(installer.launches_this(other, [self.root]))

    def test_symlink_to_wrong_command_in_scripts_folder(self):
        scripts = self.root / "bin"
        scripts.mkdir()
        (scripts / "mentat-wiki").write_bytes(b"launcher")
        other = scripts / "another-tool"
        other.write_bytes(b"another command")
        link = self.root / "mentat-wiki"
        try:
            link.symlink_to(other)
        except (OSError, NotImplementedError):
            self.skipTest("file symlinks unavailable")
        self.assertFalse(installer.launches_this(link, [scripts]))
