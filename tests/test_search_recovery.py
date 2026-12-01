"""The search cache (.mentat/index.db) survives damage: writable paths rebuild it, read-only paths stay silent."""
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from mentat_wiki import cli, config, hook, search
from mentat_wiki.vault import Vault, VaultError

PROMPT = "how does zebra crossing paint guide people on roads?"
GARBAGE = b"this is not a sqlite database, a sync tool mangled it\n" * 80
_real_connect = sqlite3.connect


class _Conn:
    """A real connection that records close() and can fail its statements on demand."""

    def __init__(self, real, fail=None):
        self.real, self.fail, self.closed = real, fail, False

    def execute(self, sql, *args):
        if self.fail is not None:
            raise self.fail
        return self.real.execute(sql, *args)

    def close(self):
        self.closed = True
        self.real.close()

    def __getattr__(self, name):
        return getattr(self.real, name)


class TestSearchRecovery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, MENTAT_CONFIG=str(Path(self.tmp.name) / "config.json"))
        env.start()
        self.addCleanup(env.stop)
        for name in ("MENTAT_VAULT", "MENTAT_CMD"):
            os.environ.pop(name, None)
        self.root = Path(self.tmp.name) / "vault"
        self.v = Vault(self.root)
        self.v.scaffold()
        config.save({"vault": str(self.root)})
        self.v.keep("concept", "Zebra crossing paint", "Road stripes that guide people across",
                    "body text", domain="engineering")
        self.v.keep("idea", "Glow in the dark stripes", "Night visible crossings", "b",
                    domain="engineering", value=5, effort=2)
        self.idx = self.v.state / "index.db"
        self.conns = []

    # -- helpers -------------------------------------------------------
    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()

    def corrupt(self):
        self.idx.parent.mkdir(parents=True, exist_ok=True)
        self.idx.write_bytes(GARBAGE)

    def damage_fts_index(self):
        """A valid SQLite file whose FTS5 segments are gone: a plain scan works, MATCH does not."""
        search.sync(self.v)
        with closing(_real_connect(self.idx)) as db:
            db.execute("DELETE FROM pages_data WHERE id > 10")
            db.commit()
        with closing(_real_connect(self.idx)) as db:
            self.assertTrue(db.execute("SELECT 1 FROM pages LIMIT 1").fetchall())
            with self.assertRaises(sqlite3.DatabaseError):
                db.execute("SELECT path FROM pages WHERE pages MATCH ?", ('"zebra"*',)).fetchall()

    def assert_valid_index(self):
        self.assertEqual(self.idx.read_bytes()[:16], b"SQLite format 3\x00")
        with closing(_real_connect(self.idx)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT count(*) FROM seen").fetchone()[0], 2)

    def tracked(self, fail=None):
        def connect(*a, **k):
            c = _Conn(_real_connect(*a, **k), fail)
            self.conns.append(c)
            return c
        return patch.object(search.sqlite3, "connect", side_effect=connect)

    def titles(self, rows):
        return [r[3] for r in rows]

    # -- writable paths rebuild a damaged cache ------------------------
    def test_find_rebuilds_garbage_cache(self):
        self.corrupt()
        for sibling in ("-wal", "-shm"):
            self.idx.with_name(self.idx.name + sibling).write_bytes(GARBAGE)
        self.assertEqual(self.titles(search.find(self.v, "zebra")), ["Zebra crossing paint"])
        self.assert_valid_index()
        for sibling in ("-wal", "-shm", "-journal"):
            self.assertFalse(self.idx.with_name(self.idx.name + sibling).exists(), sibling)

    def test_cli_find_ideas_and_sync_rebuild_garbage_cache(self):
        self.corrupt()
        code, out, err = self.run_cli("find", "zebra")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Zebra crossing paint", out)
        self.assert_valid_index()
        self.corrupt()
        code, out, err = self.run_cli("find", "--ideas")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("Glow in the dark stripes", out)
        self.assert_valid_index()
        self.corrupt()
        search.sync(self.v)
        self.assert_valid_index()

    def test_find_rebuilds_when_only_the_fts_index_is_damaged(self):
        self.damage_fts_index()  # sync finds nothing to change; the MATCH query hits the damage
        self.assertEqual(self.titles(search.find(self.v, "zebra")), ["Zebra crossing paint"])
        self.assert_valid_index()

    def test_second_failure_is_one_line_vault_error_naming_the_cache(self):
        search.sync(self.v)
        with self.tracked(fail=sqlite3.DatabaseError("database disk image is malformed")):
            with self.assertRaises(VaultError) as cm:
                search.find(self.v, "zebra")
            code, out, err = self.run_cli("find", "zebra")
        msg = str(cm.exception)
        self.assertIn(str(self.idx), msg)
        self.assertIn("delete it", msg)
        self.assertNotIn("\n", msg)
        self.assertEqual(code, 2)
        self.assertIn(str(self.idx), err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertTrue(self.conns and all(c.closed for c in self.conns))

    def test_undeletable_damaged_cache_is_vault_error(self):
        self.corrupt()
        with patch.object(Path, "unlink", side_effect=PermissionError(13, "in use")):
            with self.assertRaises(VaultError) as cm:
                search.find(self.v, "zebra")
        self.assertIn(str(self.idx), str(cm.exception))
        self.assertIn("could not be deleted", str(cm.exception))
        self.assertEqual(self.idx.read_bytes(), GARBAGE)

    def test_locked_cache_is_not_deleted(self):
        search.sync(self.v)
        before = self.idx.read_bytes()
        with self.tracked(fail=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(VaultError) as cm:
                search.find(self.v, "zebra")
        self.assertIn("locked", str(cm.exception))
        self.assertEqual(self.idx.read_bytes(), before)

    # -- read-only path (hooks) ----------------------------------------
    def test_read_only_path_leaves_garbage_cache_untouched(self):
        self.corrupt()
        self.assertEqual(search.find(self.v, "zebra", sync=False), [])
        self.assertEqual(hook.hint_for(PROMPT, self.v), "")
        self.assertEqual(self.idx.read_bytes(), GARBAGE)
        self.assertEqual(sorted(p.name for p in self.v.state.iterdir() if p.name.startswith("index.db")),
                         ["index.db"])
        self.idx.unlink()  # no connection left open (Windows refuses to delete an open file)

    def test_read_only_path_with_damaged_fts_index_returns_nothing(self):
        self.damage_fts_index()
        before = self.idx.read_bytes()
        self.assertEqual(search.find(self.v, "zebra", sync=False), [])
        self.assertEqual(hook.hint_for(PROMPT, self.v), "")
        self.assertEqual(self.idx.read_bytes(), before)

    def test_read_only_path_hint_still_works_on_a_good_cache(self):
        search.sync(self.v)
        self.assertIn("zebra-crossing-paint", hook.hint_for(PROMPT, self.v))

    # -- missing FTS5 ----------------------------------------------------
    def test_missing_fts5_is_vault_error_for_cli_and_silent_for_hooks(self):
        search.sync(self.v)  # an index built by a Python that had FTS5
        before = self.idx.read_bytes()
        with self.tracked(fail=sqlite3.OperationalError("no such module: fts5")):
            for call in (lambda: search.find(self.v, "zebra"), lambda: search.ideas(self.v),
                         lambda: search.sync(self.v)):
                with self.assertRaises(VaultError) as cm:
                    call()
                self.assertIn("FTS5", str(cm.exception))
            code, out, err = self.run_cli("find", "zebra")
            self.assertEqual(code, 2)
            self.assertIn("FTS5", err)
            self.assertNotIn("Traceback", err)
            self.assertEqual(search.find(self.v, "zebra", sync=False), [])
            self.assertEqual(hook.hint_for(PROMPT, self.v), "")
        self.assertEqual(self.idx.read_bytes(), before)  # not a damaged cache: kept as is
        self.assertTrue(self.conns and all(c.closed for c in self.conns))

    # -- connections -----------------------------------------------------
    def test_every_connection_is_closed(self):
        self.corrupt()
        with self.tracked():
            self.assertEqual(search.find(self.v, "zebra", sync=False), [])  # read-only on a damaged file
            search.find(self.v, "zebra")                                    # rebuild
            search.find(self.v, "???")                                      # no searchable words
            search.find(self.v, "???", sync=False)
            search.find(self.v, "zebra", sync=False)
            search.ideas(self.v)
            search.sync(self.v)
        self.assertGreaterEqual(len(self.conns), 7)
        self.assertEqual([c for c in self.conns if not c.closed], [])


if __name__ == "__main__":
    unittest.main()
