import io
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from mentat_wiki import util
from mentat_wiki.vault import VaultError
from tests.test_mentat import Base


class TestVaultAtomicity(Base):
    def files(self):
        return {p.relative_to(self.root): p.read_bytes()
                for p in self.root.rglob("*") if p.is_file()}

    def test_keep_rolls_back_index_and_answer(self):
        self.v.index.write_bytes(b"\xef\xbb\xbf" + self.v.index.read_bytes().replace(b"\n", b"\r\n"))
        for method in ("_index_add", "_answer"):
            with self.subTest(method=method):
                title = f"Retry {method}"
                self.v.propose("idea", title)
                before = self.files()
                original = getattr(self.v, method)

                def fail_after_write(*args, **kwargs):
                    original(*args, **kwargs)
                    raise OSError("simulated failure")

                with patch.object(self.v, method, side_effect=fail_after_write), self.assertRaises(OSError):
                    self.v.keep("idea", title, "Summary")
                self.assertEqual(self.files(), before)
                page = self.v.keep("idea", title, "Summary")
                self.assertEqual(page.stem, util.slugify(title))
                self.assertFalse(self.v.pending())

    def test_failed_page_write_releases_reservation(self):
        page = self.v.wiki / "ideas" / "retry.md"
        with patch.object(util, "write_atomic") as write:
            def fail(path, text):
                self.assertEqual(path, page)
                self.assertTrue(path.is_file())
                self.assertEqual(path.read_bytes(), b"")
                raise OSError("simulated failure")

            write.side_effect = fail
            with self.assertRaises(OSError):
                self.v.keep("idea", "Retry", "Summary")
        self.assertFalse(page.exists())
        self.assertEqual(self.v.keep("idea", "Retry", "Summary"), page)

    def test_symlinked_ideas_preserve_existing_page(self):
        folder = self.v.wiki / "ideas"
        target = self.root / "linked-ideas"
        folder.rename(target)
        try:
            folder.symlink_to(target, target_is_directory=True)
        except (OSError, NotImplementedError) as e:
            self.skipTest(f"directory symlinks unavailable: {e}")
        existing = target / "cache.md"
        existing.write_bytes(b"# Original\r\n")
        self.assertEqual(self.v.keep("idea", "Cache", "Summary").name, "cache-2.md")
        self.assertEqual(existing.read_bytes(), b"# Original\r\n")

    def test_exclusive_creation_handles_racing_writer(self):
        page = self.v.wiki / "ideas" / "cache.md"
        original = Path.open

        def open_after_writer(path, mode="r", *args, **kwargs):
            if path == page and mode == "x":
                page.write_bytes(b"# Original\n")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", open_after_writer):
            self.assertEqual(self.v.keep("idea", "Cache", "Summary").name, "cache-2.md")
        self.assertEqual(page.read_bytes(), b"# Original\n")

    def test_registration_repairs_only_missing_files_and_index_entry(self):
        project = self.v.register_project("my-app")
        missing = project / "open-threads.md"
        template = missing.read_bytes()
        for path in project.iterdir():
            path.write_bytes(b"custom\r\n" + path.name.encode())
        before = self.files()
        self.v.register_project("my-app")
        self.assertEqual(self.files(), before)
        missing.unlink()
        link = "- [[projects/my-app/status]]"
        lines = self.v.index.read_text(encoding="utf-8").splitlines(keepends=True)
        entry = next(line for line in lines if line.startswith(link))
        for count, expected in ((0, 1), (2, 2)):
            self.v.index.write_bytes("".join(entry * count if line == entry else line for line in lines).encode())
            self.v.register_project("my-app")
            self.assertEqual(self.v.index.read_bytes().count(link.encode()), expected)
            for p in project.iterdir():
                self.assertEqual(p.read_bytes(), template if p == missing else before[p.relative_to(self.root)])
            self.assertTrue(missing.exists())

    def test_pending_read_error_preserves_queue_and_corruption_is_backed_up(self):
        self.v.propose("idea", "Cache")
        path = self.v.state / "pending.json"
        before = path.read_bytes()
        with patch.object(Path, "read_text", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.v._load_pending(recover=True)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(self.v.state.glob("pending.json.bad-*")), [])
        path.write_bytes(b"[")
        with redirect_stderr(io.StringIO()):
            self.v.propose("idea", "Fresh")
        backup, = self.v.state.glob("pending.json.bad-*")
        self.assertEqual(backup.read_bytes(), b"[")
        self.assertEqual(self.v.pending()[0]["title"], "Fresh")

    def test_blank_inputs_write_nothing(self):
        self.v.register_project("my-app")
        before = self.files()
        for text in ("", " \t", " `'\u201c\u00a0\u201d "):
            for fn, args, kwargs in (
                (self.v.propose, ("idea", text), {}),
                (self.v.keep, ("idea", text, "Summary"), {}),
                (self.v.keep, ("idea", "Cache", text), {}),
                (self.v.keep, ("idea", "Cache", "Summary"), {"proposal_title": text}),
                (self.v.decide, ("my-app", text), {}),
                (self.v.decide, ("my-app", "Cache"), {"title": text}),
                (self.v.wrap, ("my-app", text), {}),
                (self.v.inbox_add, (text,), {}),
            ):
                with self.subTest(method=fn.__name__, args=args, kwargs=kwargs):
                    with self.assertRaises(VaultError):
                        fn(*args, **kwargs)
                    self.assertEqual(self.files(), before)

    def test_decide_recreates_missing_decisions_from_template(self):
        path = self.v.register_project("my-app") / "decisions.md"
        template = path.read_bytes()
        path.unlink()
        self.v.decide("my-app", "Cache by hash")
        self.assertTrue(path.read_bytes().startswith(template))
        self.assertIn(b"| Cache by hash |", path.read_bytes())
        self.assertEqual(self.v.events()[0]["type"], "decision")

    def test_wrap_reports_missing_log_before_writing(self):
        self.v.register_project("my-app")
        self.v.log.unlink()
        with patch.object(util, "write_atomic") as write, self.assertRaisesRegex(VaultError, "log.md"):
            self.v.wrap("my-app", "Ready", threads=["Review"])
        write.assert_not_called()

    def test_project_operations_roll_back_after_late_failure(self):
        self.v.register_project("my-app")
        for method, args, failure in (
            ("wrap", ("my-app", "Ready", "Review", ["Test"]), "append_log"),
            ("wrap", ("my-app", "Ready", "Review", ["Test"]), "record"),
            ("decide", ("my-app", "Cache by hash"), "_answer"),
            ("note", ("my-app", "Measured cache hits"), "record"),
        ):
            with self.subTest(method=method, failure=failure):
                before = self.files()
                with patch.object(self.v, failure, side_effect=OSError), self.assertRaises(OSError):
                    getattr(self.v, method)(*args)
                self.assertEqual(self.files(), before)

    def test_failed_queue_write_leaves_proposal_for_retry(self):
        self.v.register_project("my-app")
        for category in ("idea", "decision"):
            with self.subTest(category=category):
                self.v.propose(category, "Cache")
                proposal, = self.v.pending()
                before = self.files()

                def capture():
                    if category == "idea":
                        self.v.keep("idea", "Cache", "Summary")
                    else:
                        self.v.decide("my-app", "Cache")

                with patch.object(self.v, "_set_pending", side_effect=OSError), self.assertRaises(OSError):
                    capture()
                self.v.sweep_expired()
                self.assertEqual(self.files(), before)
                capture()
                self.assertEqual(self.v.events()[-1]["proposal"], proposal["id"])
                self.assertFalse(self.v.pending())

    def test_renamed_capture_consumes_original_proposal(self):
        self.v.propose("idea", "Cache parsed tracks")
        proposal, = self.v.pending()
        title = "Cache parsed tracks by hash"
        self.v.keep("idea", title, "Summary", proposal_title="Cache parsed tracks")
        event, = self.v.events()
        self.assertEqual((event["title"], event["outcome"], event["via"], event["proposal"]),
                         (title, "edited", "proposal", proposal["id"]))
        self.assertEqual(self.v._load_pending(), [])

    def test_proposal_match_prefers_original_then_falls_back_to_capture_title(self):
        for title in ("Cache", "Final"):
            self.v.propose("idea", title)
        first, second = self.v.pending()
        self.v.keep("idea", "Final", "Summary", proposal_title="Cache")
        self.assertEqual(self.v.pending(), [second])
        self.v.keep("idea", "FINAL!", "Summary", proposal_title="Final")
        self.v.propose("idea", "Fallback")
        third, = self.v.pending()
        self.v.keep("idea", "Fallback", "Summary", proposal_title="Earlier title")
        self.assertEqual([e["proposal"] for e in self.v.events()], [p["id"] for p in (first, second, third)])
