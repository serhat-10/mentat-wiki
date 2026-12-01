"""The search cache (.mentat/index.db) survives damage: writable paths rebuild it, read-only paths stay silent."""
import io
import os
import sqlite3
import stat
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
    """A real connection that records close() and can fail its statements on demand
    (all of them, or only those for which when(sql) is true)."""

    def __init__(self, real, fail=None, when=None):
        self.real, self.fail, self.when, self.closed = real, fail, when, False

    def execute(self, sql, *args):
        if self.fail is not None and (self.when is None or self.when(sql)):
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

    def tracked(self, fail=None, when=None):
        def connect(*a, **k):
            c = _Conn(_real_connect(*a, **k), fail, when)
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

    # -- only confirmed corruption deletes the cache (B1) -----------------
    def test_io_readonly_and_full_errors_during_sync_keep_the_cache(self):
        search.sync(self.v)
        self.v.keep("thought", "Fresh stripe idea", "A page the index has not seen yet", "b")
        before = self.idx.read_bytes()
        writes = lambda sql: sql.lstrip().upper().startswith(("INSERT", "DELETE"))  # noqa: E731
        for message in ("disk I/O error", "attempt to write a readonly database",
                        "database or disk is full"):
            with self.subTest(message=message):
                with self.tracked(fail=sqlite3.OperationalError(message), when=writes), \
                        patch.object(search, "_discard", wraps=search._discard) as discard:
                    for call in (lambda: search.sync(self.v), lambda: search.find(self.v, "zebra"),
                                 lambda: search.ideas(self.v)):
                        with self.assertRaises(VaultError) as cm:
                            call()
                        msg = str(cm.exception)
                        self.assertIn(str(self.idx), msg)
                        self.assertIn(message, msg)
                        self.assertIn("not deleted", msg)
                        self.assertNotIn("damaged", msg)
                        self.assertNotIn("\n", msg)
                    code, out, err = self.run_cli("find", "zebra")
                discard.assert_not_called()
                self.assertEqual(code, 2)
                self.assertIn(str(self.idx), err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(len(err.strip().splitlines()), 1)
                self.assertEqual(self.idx.read_bytes(), before)
                self.assertFalse((self.v.state / "locks").exists())  # no recovery was attempted
        self.assertTrue(self.conns and all(c.closed for c in self.conns))

    def test_real_readonly_file_is_vault_error_and_kept(self):
        search.sync(self.v)
        self.v.keep("thought", "Fresh stripe idea", "A page the index has not seen yet", "b")
        before = self.idx.read_bytes()
        os.chmod(self.idx, stat.S_IREAD)
        self.addCleanup(os.chmod, self.idx, stat.S_IREAD | stat.S_IWRITE)
        if os.access(self.idx, os.W_OK):
            self.skipTest("the file stays writable after chmod (running as root?)")
        with self.assertRaises(VaultError) as cm:
            search.sync(self.v)  # a real SQLITE_READONLY error, with its result code on 3.11+
        self.assertIn(str(self.idx), str(cm.exception))
        self.assertNotIn("damaged", str(cm.exception))
        self.assertTrue(self.idx.exists())
        self.assertEqual(self.idx.read_bytes(), before)

    def test_corruption_is_confirmed_by_result_code_or_message(self):
        def err(message, code=None):
            e = sqlite3.DatabaseError(message)
            if code is not None:
                e.sqlite_errorcode = code
            return e
        corrupt = [err("file is not a database"), err("database disk image is malformed"),
                   err("malformed database schema (pages) - near x"),
                   err("anything", 11), err("anything", 26), err("anything", 267)]  # 267: CORRUPT_VTAB
        healthy = [err("disk I/O error"), err("attempt to write a readonly database"),
                   err("database or disk is full"), err("unable to open database file"),
                   err("database disk image is malformed", 10),  # the code wins: SQLITE_IOERR
                   err("file is not a database", 8)]             # SQLITE_READONLY
        for e in corrupt:
            self.assertTrue(search._corrupt(e), (str(e), getattr(e, "sqlite_errorcode", None)))
        for e in healthy:
            self.assertFalse(search._corrupt(e), (str(e), getattr(e, "sqlite_errorcode", None)))

    def test_real_errors_from_damaged_files_count_as_corruption(self):
        self.corrupt()
        with self.assertRaises(sqlite3.DatabaseError) as cm:
            with closing(_real_connect(self.idx)) as db:
                db.execute("SELECT 1 FROM sqlite_master").fetchall()
        self.assertTrue(search._corrupt(cm.exception))
        self.idx.unlink()
        self.damage_fts_index()
        with self.assertRaises(sqlite3.DatabaseError) as cm:
            with closing(_real_connect(self.idx)) as db:
                db.execute("SELECT path FROM pages WHERE pages MATCH ?", ('"zebra"*',)).fetchall()
        self.assertTrue(search._corrupt(cm.exception))

    def test_not_a_database_still_rebuilds_exactly_once(self):
        self.corrupt()
        with patch.object(search, "_discard", wraps=search._discard) as discard:
            self.assertEqual(self.titles(search.find(self.v, "zebra")), ["Zebra crossing paint"])
            self.assertEqual(discard.call_count, 1)
            self.assert_valid_index()
            self.assertEqual(self.titles(search.find(self.v, "zebra")), ["Zebra crossing paint"])
            self.assertEqual(discard.call_count, 1)  # a healthy cache is never deleted again
        self.assertFalse((self.v.state / "locks" / "search" / "lock").exists())  # lock released

    # -- recovery is serialized (B2) ---------------------------------------
    def hold_recovery_lock(self):
        lock = self.v.state / "locks" / "search" / "lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("held by another mentat-wiki process\n", encoding="utf-8")
        return lock

    def test_waiting_process_uses_cache_rebuilt_by_lock_holder(self):
        search.sync(self.v)
        healthy = self.idx.read_bytes()
        self.corrupt()
        lock = self.hold_recovery_lock()
        waits = []

        def other_holder_finishes(seconds):
            # Deterministic stand-in for the other process: while we wait for the lock,
            # it finishes its rebuild and releases the lock.
            waits.append(seconds)
            if lock.exists():
                self.idx.write_bytes(healthy)
                lock.unlink()

        with patch("mentat_wiki.util.time.sleep", side_effect=other_holder_finishes), \
                patch.object(search, "_discard", wraps=search._discard) as discard:
            rows = search.find(self.v, "zebra")
        self.assertTrue(waits)  # it did wait for the holder
        discard.assert_not_called()
        self.assertEqual(self.titles(rows), ["Zebra crossing paint"])
        self.assertEqual(self.idx.read_bytes(), healthy)  # the rebuilt cache was used, not replaced
        self.assertFalse(lock.exists())

    def test_recovery_lock_timeout_is_vault_error_and_deletes_nothing(self):
        self.corrupt()
        lock = self.hold_recovery_lock()
        with patch.object(search, "RECOVERY_LOCK_TIMEOUT", 0.05), \
                patch.object(search, "_discard", wraps=search._discard) as discard:
            with self.assertRaises(VaultError) as cm:
                search.find(self.v, "zebra")
        msg = str(cm.exception)
        self.assertIn(str(self.idx), msg)
        self.assertIn("another process", msg)
        self.assertNotIn("\n", msg)
        discard.assert_not_called()
        self.assertEqual(self.idx.read_bytes(), GARBAGE)
        self.assertTrue(lock.exists())  # the other holder's lock is left alone

    # -- failed rebuild after the damaged cache was removed (W3) -----------
    def test_failed_rebuild_reports_removed_cache_in_one_line(self):
        notadb = sqlite3.DatabaseError("file is not a database")
        for second in (sqlite3.OperationalError("disk I/O error\n  while writing\tpage 3"),
                       sqlite3.DatabaseError("database disk image is malformed\nsecond line")):
            with self.subTest(second=str(second)):
                self.corrupt()
                with patch.object(search, "_run", side_effect=[notadb, notadb, second]):
                    with self.assertRaises(VaultError) as cm:
                        search.find(self.v, "zebra")
                msg = str(cm.exception)
                self.assertIn(str(self.idx), msg)
                self.assertIn("removed", msg)
                self.assertIn("rebuild failed", msg)
                self.assertIn(" ".join(str(second).split()), msg)
                self.assertNotIn("not deleted", msg)
                self.assertNotIn("\n", msg)
                self.assertNotIn("\t", msg)
                self.assertFalse(self.idx.exists())  # it really was removed
                self.corrupt()
                with patch.object(search, "_run", side_effect=[notadb, notadb, second]):
                    code, out, err = self.run_cli("find", "zebra")
                self.assertEqual(code, 2)
                self.assertIn("removed", err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(len(err.strip().splitlines()), 1)

    def test_lock_or_missing_fts5_after_removal_says_cache_was_removed(self):
        notadb = sqlite3.DatabaseError("file is not a database")
        for second, advice in ((sqlite3.OperationalError("database is locked"), "locked by another process"),
                               (sqlite3.OperationalError("no such module: fts5"), search.NO_FTS5)):
            with self.subTest(second=str(second)):
                self.corrupt()
                with patch.object(search, "_run", side_effect=[notadb, notadb, second]):
                    with self.assertRaises(VaultError) as cm:
                        search.find(self.v, "zebra")
                msg = str(cm.exception)
                self.assertIn(str(self.idx), msg)
                self.assertIn("has been removed, but the rebuild failed", msg)
                self.assertIn(advice, msg)
                self.assertNotIn("\n", msg)
                self.assertFalse(self.idx.exists())  # it really was removed
                self.corrupt()
                with patch.object(search, "_run", side_effect=[notadb, notadb, second]):
                    code, out, err = self.run_cli("find", "zebra")
                self.assertEqual(code, 2)
                self.assertIn("removed", err)
                self.assertIn(advice, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(len(err.strip().splitlines()), 1)

    # -- busy timeout (W3) -------------------------------------------------
    def test_writable_connections_wait_at_most_two_seconds_on_a_busy_cache(self):
        with self.tracked() as connect:
            search.sync(self.v)
            search.find(self.v, "zebra")
            search.ideas(self.v)
        writable = [c for c in connect.call_args_list if not c.kwargs.get("uri")]
        self.assertEqual(len(writable), 3)
        for c in writable:
            self.assertEqual(c.kwargs.get("timeout"), 2.0, c)  # sqlite3's default would be 5 s

    def test_busy_cache_fails_fast_and_is_kept(self):
        search.sync(self.v)
        before = self.idx.read_bytes()
        with closing(_real_connect(self.idx, isolation_level=None)) as holder:
            holder.execute("BEGIN EXCLUSIVE")  # another process writing the cache
            try:
                with patch.object(search, "BUSY_TIMEOUT", 0.1):
                    with self.assertRaises(VaultError) as cm:
                        search.sync(self.v)
            finally:
                holder.execute("ROLLBACK")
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
