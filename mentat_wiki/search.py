"""Local full-text search (SQLite FTS5). Returns titles and summaries, not page bodies.

.mentat/index.db is a disposable cache built from the vault pages. Paths that may write (sync, find,
ideas) delete a damaged cache and rebuild it once. The read-only path (find with sync=False, used by
hooks) never writes, never deletes and never raises."""
import re
import sqlite3
from contextlib import closing

from . import util
from .vault import Vault, VaultError

_COLS = "path UNINDEXED, type UNINDEXED, domain UNINDEXED, value UNINDEXED, effort UNINDEXED, " \
        "idea_status UNINDEXED, title, summary, body"

NO_FTS5 = "search needs SQLite with the FTS5 extension, and this Python's sqlite3 module does not have it"


def _db(v: Vault) -> sqlite3.Connection:
    v.state.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(v.state / "index.db")
    try:
        db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS pages USING fts5({_COLS})")
        db.execute("CREATE TABLE IF NOT EXISTS seen(path TEXT PRIMARY KEY, sig TEXT)")
    except BaseException:
        db.close()
        raise
    return db


def _db_readonly(v: Vault):
    """Open the existing index read-only (no mkdir, no DDL, no sync). None if it is missing or unusable."""
    path = v.state / "index.db"
    db = None
    try:
        if not path.is_file():
            return None
        db = sqlite3.connect(f"{path.absolute().as_uri()}?mode=ro", uri=True, timeout=0.2)
        db.execute("SELECT 1 FROM pages LIMIT 1")
        return db
    except (sqlite3.Error, OSError, ValueError):
        if db is not None:
            db.close()
        return None


def _no_fts5(e: Exception) -> bool:
    msg = str(e).lower()
    return "no such module" in msg and "fts5" in msg


def _locked(e: Exception) -> bool:
    return isinstance(e, sqlite3.OperationalError) and "locked" in str(e).lower()


def _discard(path) -> None:
    """Delete the cache file and its journal siblings."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        path.with_name(path.name + suffix).unlink(missing_ok=True)


def _writable(v: Vault, work):
    """Return work(db) on the writable index. A damaged cache is deleted and rebuilt once;
    a second failure, a locked index or missing FTS5 raise VaultError."""
    path = v.state / "index.db"
    for attempt in (1, 2):
        try:
            with closing(_db(v)) as db:
                return work(db)
        except sqlite3.DatabaseError as e:  # OperationalError is a subclass
            if _no_fts5(e):
                raise VaultError(NO_FTS5) from e
            if _locked(e):
                raise VaultError(f"search index {path} is locked by another process; try again") from e
            if attempt == 2:
                raise VaultError(f"search index {path} is damaged and the rebuild failed ({e}); "
                                 "it is a disposable cache, delete it and retry") from e
            try:
                _discard(path)
            except OSError as oe:
                raise VaultError(f"search index {path} is damaged and could not be deleted "
                                 f"({oe.strerror or oe}); it is a disposable cache, delete it and retry") from e


def _title(body: str, fallback: str) -> str:
    m = re.search(r"^#\s+(.+)$", body, re.M)
    return m.group(1).strip() if m else fallback


def _sync_into(v: Vault, db: sqlite3.Connection) -> None:
    seen = dict(db.execute("SELECT path, sig FROM seen"))
    current = set()
    for p in v.pages():
        rel = p.relative_to(v.root).as_posix()
        current.add(rel)
        st = p.stat()
        sig = f"{st.st_mtime_ns}:{st.st_size}"
        if seen.get(rel) == sig:
            continue
        meta, body = util.parse_frontmatter(p.read_text(encoding="utf-8-sig", errors="replace"))
        db.execute("DELETE FROM pages WHERE path = ?", (rel,))
        db.execute("INSERT INTO pages VALUES (?,?,?,?,?,?,?,?,?)", (
            rel, meta.get("type", ""), meta.get("domain", ""), meta.get("value", ""),
            meta.get("effort", ""), meta.get("idea_status", ""), _title(body, p.stem),
            meta.get("summary", ""), body))
        db.execute("INSERT OR REPLACE INTO seen VALUES (?,?)", (rel, sig))
    for rel in set(seen) - current:
        db.execute("DELETE FROM pages WHERE path = ?", (rel,))
        db.execute("DELETE FROM seen WHERE path = ?", (rel,))
    db.commit()


def sync(v: Vault) -> None:
    _writable(v, lambda db: _sync_into(v, db))


def _fts_query(q: str) -> str:
    terms = re.findall(r"[^\W_]+", q.lower())
    return " OR ".join(f'"{t}"*' for t in terms)


def _query(db: sqlite3.Connection, query: str, type_, limit: int) -> list:
    where, args = [], []
    if type_:
        where.append("type = ?")
        args.append(type_)
    fq = _fts_query(query)
    if query.strip() and not fq:
        return []  # the query had no searchable words: no results, not arbitrary pages
    if fq:
        sql = ("SELECT path, type, domain, title, summary FROM pages WHERE pages MATCH ? "
               + ("AND " + " AND ".join(where) if where else "")
               + " ORDER BY bm25(pages, 1,1,1,1,1,1, 8, 5, 1) LIMIT ?")
        return db.execute(sql, [fq, *args, limit]).fetchall()
    sql = ("SELECT path, type, domain, title, summary FROM pages"
           + (" WHERE " + " AND ".join(where) if where else "") + " LIMIT ?")
    return db.execute(sql, [*args, limit]).fetchall()


def find(v: Vault, query: str = "", type_: str = None, limit: int = 5, sync: bool = True) -> list:
    """Rows: (path, type, domain, title, summary). Ranked; title and summary weigh most.
    sync=False is read-only: it never writes the index and returns [] when no index exists
    or it cannot be read."""
    if sync:
        def work(db):
            _sync_into(v, db)
            return _query(db, query, type_, limit)
        return _writable(v, work)
    db = _db_readonly(v)
    if db is None:
        return []
    try:
        with closing(db):
            return _query(db, query, type_, limit)
    except sqlite3.Error:
        return []


def ideas(v: Vault, limit: int = 10, status: str = "parked") -> list:
    """Ideas ranked by value minus effort (best payoff for the time first)."""
    def work(db):
        _sync_into(v, db)
        return db.execute(
            "SELECT path, title, summary, value, effort FROM pages WHERE type = 'idea' AND idea_status = ?",
            (status,)).fetchall()
    rows = _writable(v, work)

    def score(r):
        try:
            return int(r[3]) - int(r[4]), int(r[3])
        except ValueError:
            return (-99, 0)
    return sorted(rows, key=score, reverse=True)[:limit]
