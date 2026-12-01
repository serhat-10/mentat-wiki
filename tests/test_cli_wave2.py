"""CLI wiring for 0.1.1: live session in resume, --proposal-title, stdin encodings, quiet context in
unrelated folders, sqlite backstop, locked config edits."""
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mentat_wiki import checkpoint, cli, config, statusline, util
from tests.test_checkpoint import SID_A, SID_B, CheckpointBase
from tests.test_mentat import Base

REPO = Path(__file__).resolve().parent.parent


class TestResumeLiveSession(CheckpointBase):
    """B1: run inside a Claude Code session, `resume` must not name that same session."""

    def setUp(self):
        super().setUp()
        now = time.time()
        checkpoint.record({"session_id": SID_A, "cwd": str(self.work)}, now=now - 100)  # older session
        checkpoint.record({"session_id": SID_B, "cwd": str(self.work)}, now=now - 10)   # live session

    def resume(self, **env):
        with patch.dict(os.environ, env):
            code, out, err = self.run_cli("resume", "--folder", str(self.work))
        self.assertEqual(code, 0, err)
        return out

    def assert_reports_a_skips_b(self, out):
        self.assertIn(f"claude --resume {SID_A}", out)
        self.assertNotIn(f"claude --resume {SID_B}", out)
        self.assertIn("Skipped the live session bbbbbbbb", out)

    def test_mentat_session_is_skipped(self):
        self.assert_reports_a_skips_b(self.resume(MENTAT_SESSION=SID_B[:8]))

    def test_claude_code_session_id_alone_is_skipped(self):
        self.assert_reports_a_skips_b(self.resume(CLAUDE_CODE_SESSION_ID=SID_B))

    def chdir(self, folder):
        old = os.getcwd()
        os.chdir(folder)
        self.addCleanup(os.chdir, old)  # runs before the temp folder is removed

    def test_claudecode_falls_back_to_recorded_session(self):
        util.record_session(SID_B, self.work)
        self.chdir(self.work)  # the live session runs in this folder
        self.assert_reports_a_skips_b(self.resume(CLAUDECODE="1"))

    def test_claudecode_elsewhere_does_not_skip_other_folders_session(self):
        # B crashed in self.work (its id is still recorded there); the live session runs in another
        # folder and asks about self.work: B is the session to resume, not the live one.
        sid_c = "cccccccc-1111-2222-3333-444444444444"
        other = Path(self.tmp.name) / "work" / "other"
        other.mkdir(parents=True)
        util.record_session(SID_B, self.work)
        util.record_session(sid_c, other)
        self.chdir(other)
        out = self.resume(CLAUDECODE="1")
        self.assertIn(f"claude --resume {SID_B}", out)
        self.assertNotIn("Skipped", out)  # C has no checkpoint in self.work: nothing was skipped

    def test_live_session_from_another_folder_is_not_reported_skipped(self):
        sid_c = "cccccccc-1111-2222-3333-444444444444"
        other = Path(self.tmp.name) / "elsewhere"
        other.mkdir()
        checkpoint.record({"session_id": sid_c, "cwd": str(other)})  # C's checkpoint is in another folder
        out = self.resume(CLAUDE_CODE_SESSION_ID=sid_c)
        self.assertIn(f"claude --resume {SID_B}", out)
        self.assertNotIn("Skipped", out)
        self.store.write_text("{}", encoding="utf-8")
        checkpoint.record({"session_id": sid_c, "cwd": str(other)})
        out = self.resume(CLAUDE_CODE_SESSION_ID=sid_c)  # no checkpoint for self.work at all
        self.assertIn("No session checkpoint", out)
        self.assertNotIn("Skipped", out)

    def test_plain_terminal_reports_latest_session(self):
        util.record_session(SID_B, self.work)  # without CLAUDECODE the recorded slot is not used
        out = self.resume()
        self.assertIn(f"claude --resume {SID_B}", out)
        self.assertNotIn("Skipped", out)

    def test_only_live_session_gives_no_checkpoint_message(self):
        self.store.write_text("{}", encoding="utf-8")
        checkpoint.record({"session_id": SID_B, "cwd": str(self.work)})
        out = self.resume(MENTAT_SESSION=SID_B[:8])
        self.assertIn("No session checkpoint", out)
        self.assertIn("Skipped the live session bbbbbbbb", out)


class TestProposalTitle(Base):
    """B4: a kept item whose title the user changed still answers the original proposal."""

    def test_keep_with_changed_title_answers_proposal_as_edited(self):
        self.assertEqual(self.run_cli("propose", "--type", "idea", "--title", "Offline sync")[0], 0)
        self.assertEqual(len(self.v.pending()), 1)
        code, out, err = self.run_cli("keep", "--type", "idea", "--title", "Offline sync v2",
                                      "--proposal-title", "Offline sync", "--summary", "sync later")
        self.assertEqual(code, 0, err)
        self.assertIn("wiki/ideas/offline-sync-v2.md", out)
        answers = [e for e in self.v.events() if e.get("proposal")]
        self.assertEqual([(e["outcome"], e["via"]) for e in answers], [("edited", "proposal")])
        self.assertEqual(self.v.pending(max_age_hours=None), [])
        self.assertEqual(json.loads((self.v.state / "pending.json").read_text(encoding="utf-8")), [])
        self.assertIn("kept 1 today", statusline.render(""))

    def test_protocol_names_the_flag(self):
        self.assertIn('--proposal-title "<proposed title>"', cli.protocol())


class TestBodyStdin(Base):
    """C5: `keep --body -` decodes stdin bytes itself and refuses what is not UTF-8."""

    TEXT = "Crème brûlée, Łódź, çğış İ 日本\nsecond line"

    def keep(self, stdin, title="Body test"):
        with patch("sys.stdin", stdin):
            return self.run_cli("keep", "--type", "thought", "--title", title, "--summary", "s", "--body", "-")

    def body(self, slug="body-test"):
        return util.parse_frontmatter((self.root / "wiki/thoughts" / f"{slug}.md").read_text(encoding="utf-8"))[1]

    def test_utf8_bom_and_utf16_are_stored_correctly(self):
        cases = {"utf-8": self.TEXT.encode("utf-8"),
                 "utf-8 crlf": self.TEXT.replace("\n", "\r\n").encode("utf-8"),
                 "utf-8 bom": b"\xef\xbb\xbf" + self.TEXT.encode("utf-8"),
                 "utf-16 le bom": b"\xff\xfe" + self.TEXT.encode("utf-16-le"),
                 "utf-16 be bom": b"\xfe\xff" + self.TEXT.encode("utf-16-be")}
        for n, (name, data) in enumerate(cases.items()):
            with self.subTest(name):
                code, _, err = self.keep(io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"), f"Body {n}")
                self.assertEqual(code, 0, err)
                self.assertEqual(self.body(f"body-{n}"), f"# Body {n}\n\n{self.TEXT}\n")

    def test_text_only_stream_still_works(self):
        code, _, err = self.keep(io.StringIO(self.TEXT))
        self.assertEqual(code, 0, err)
        self.assertIn(self.TEXT, self.body())

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_legacy_codepage_and_bomless_utf16_refused_before_writing(self):
        cases = {"cp1254": "Merhaba dünya, çğış".encode("cp1254"),
                 "utf-16 without bom": self.TEXT.encode("utf-16-le")}
        before = self.snapshot()
        for name, data in cases.items():
            with self.subTest(name):
                code, out, err = self.keep(io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"))
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertEqual(len(err.strip().splitlines()), 1, err)
                self.assertIn("send the body as UTF-8", err)
                self.assertEqual(self.snapshot(), before)

    def _keep_process(self, data):
        env = dict(os.environ, MENTAT_VAULT=str(self.root))
        return subprocess.run([sys.executable, "-m", "mentat_wiki", "keep", "--type", "thought", "--title",
                               "Body test", "--summary", "s", "--body", "-"], input=data,
                              capture_output=True, cwd=REPO, env=env, timeout=30)

    def test_real_stdin_pipe(self):
        r = self._keep_process("Merhaba dünya, çğış".encode("cp1254"))
        self.assertEqual(r.returncode, 2)
        self.assertNotIn(b"Traceback", r.stderr)
        self.assertFalse((self.root / "wiki/thoughts/body-test.md").exists())
        r = self._keep_process(b"\xff\xfe" + self.TEXT.encode("utf-16-le"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.body(), f"# Body test\n\n{self.TEXT}\n")


class TestContextUnrelatedFolder(CheckpointBase):
    """C10: in an unregistered folder outside the vault, `context` only records the session id."""

    def setUp(self):
        super().setUp()
        self.pending = self.v.state / "pending.json"
        self.pending.write_text(json.dumps([{"id": "p1", "type": "idea", "title": "Old one",
                                             "state": "open", "ts": 1}]), encoding="utf-8")  # long expired
        self.index_db = self.v.state / "index.db"
        self.ledger = self.v.state / "feedback.jsonl"

    def context(self, folder):
        return self._run("mentat_wiki", json.dumps({"session_id": SID_A, "cwd": str(folder)}), "context")

    def test_unrelated_folder_touches_nothing_but_records_session(self):
        other = Path(self.tmp.name) / "elsewhere"
        other.mkdir()
        before = (self.pending.read_bytes(), self.pending.stat().st_mtime_ns)
        r = self.context(other)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"", b""))
        self.assertFalse(self.index_db.exists())
        self.assertEqual((self.pending.read_bytes(), self.pending.stat().st_mtime_ns), before)
        self.assertFalse(self.ledger.exists())  # no "ignored" outcome from a sweep
        self.assertEqual(util.recorded_session(other), SID_A[:8])

    def test_registered_folder_still_syncs_and_sweeps(self):
        r = self.context(self.work)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"Mentat capture protocol", r.stdout)
        self.assertTrue(self.index_db.is_file())
        self.assertEqual(json.loads(self.pending.read_text(encoding="utf-8")), [])
        self.assertEqual([e["outcome"] for e in self.v.events()], ["ignored"])


class TestSqliteBackstop(Base):
    def test_uncaught_sqlite_error_is_one_line_and_exit_2(self):
        boom = sqlite3.OperationalError("disk I/O error\nat page 7")
        with patch("mentat_wiki.search.find", side_effect=boom):
            code, out, err = self.run_cli("find", "anything")
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertEqual(err.splitlines(), ["mentat-wiki: database error: disk I/O error at page 7"])


class TestConfigTransactions(Base):
    """`config` and `init` mutate the config under its lock, so a registration made after a lock-free
    read is never overwritten by an older snapshot."""

    def race(self):
        """Make every lock-free config.load() be followed at once by another process's registration."""
        real_load, folders = config.load, []

        def racing_load():
            snapshot = real_load()
            folders.append(Path(self.tmp.name) / f"race{len(folders)}")
            config.register(folders[-1], f"race-{len(folders)}")
            return snapshot
        return patch.object(config, "load", racing_load), folders, real_load

    def assert_all_registered(self, folders, real_load):
        self.assertTrue(folders)
        projects = config._projects(real_load())
        for folder in folders:
            self.assertIn(util.path_key(folder), projects)

    def test_config_keeps_concurrent_registration(self):
        racing, folders, real_load = self.race()
        new_vault = Path(self.tmp.name) / "vault2"
        with racing:
            code, out, err = self.run_cli("config", "--vault", str(new_vault), "--command", "py -3 -m mentat_wiki")
        self.assertEqual(code, 0, err)
        self.assertIn(f"vault: {new_vault.resolve()}", out)
        cfg = real_load()
        self.assertEqual((cfg["vault"], cfg["command"]), (str(new_vault.resolve()), "py -3 -m mentat_wiki"))
        self.assert_all_registered(folders, real_load)

    def test_init_keeps_concurrent_registration(self):
        config.save({})
        racing, folders, real_load = self.race()
        new_vault = Path(self.tmp.name) / "fresh"
        with racing:
            code, out, err = self.run_cli("init", str(new_vault))
        self.assertEqual(code, 0, err)
        self.assertIn("config vault set to", out)
        self.assertEqual(real_load()["vault"], str(new_vault.resolve()))
        self.assert_all_registered(folders, real_load)

    def test_init_leaves_existing_vault_setting(self):
        code, out, err = self.run_cli("init", str(Path(self.tmp.name) / "second"))
        self.assertEqual(code, 0, err)
        self.assertIn("config vault stays", out)
        self.assertEqual(config.load()["vault"], str(self.root))


class TestOriginHelp(Base):
    def test_origin_help_names_current_variables(self):
        code, out, _ = self.run_cli("keep", "--help")
        self.assertEqual(code, 0)
        flat = " ".join(out.split())
        self.assertIn("$MENTAT_SESSION / $CLAUDE_CODE_SESSION_ID", flat)
        self.assertNotIn("$CLAUDE_SESSION_ID", flat)
        self.assertIn("--proposal-title", flat)


if __name__ == "__main__":
    unittest.main()
