"""The first time after an update, Waffler and the Claude connector can open
the meetings database at the same moment. Both see a column missing and
both add it; the second used to fail with "duplicate column". Adding the
columns is now safe whoever gets there first."""
import sqlite3
import threading

from _meeting_fakes import isolate
from meetings.store import Store

OLD_NOTES = """CREATE TABLE notes (id TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '',
  title_locked INTEGER NOT NULL DEFAULT 0, my_notes TEXT NOT NULL DEFAULT '',
  summary TEXT NOT NULL DEFAULT '', template_id TEXT NOT NULL DEFAULT 'general', folder_id TEXT,
  status TEXT NOT NULL DEFAULT 'idle', error TEXT NOT NULL DEFAULT '',
  duration_s REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE segments (id TEXT PRIMARY KEY, note_id TEXT NOT NULL, session_n INTEGER NOT NULL DEFAULT 1,
  source TEXT NOT NULL DEFAULT 'mic', start_s REAL NOT NULL, end_s REAL NOT NULL, text TEXT NOT NULL,
  created_at TEXT NOT NULL);"""


def _old_db(path):
    con = sqlite3.connect(path)
    con.executescript(OLD_NOTES)
    con.close()


class _LooksTooEarly:
    """A connection that saw the tables before the other process changed
    them: every look at a table's columns finds none."""

    def __init__(self, con):
        self._con = con

    def execute(self, sql, *args):
        if sql.lstrip().upper().startswith("PRAGMA TABLE_INFO"):
            return self._con.execute("SELECT 1 WHERE 0")
        return self._con.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._con, name)


class _StaleStore(Store):
    @property
    def db(self):
        return _LooksTooEarly(Store.db.fget(self))


def test_a_column_added_by_the_other_process_meanwhile_is_no_error(monkeypatch, tmp_path):
    """The other opener adds the columns between this one's look and its
    ALTER: what it saw is out of date."""
    isolate(monkeypatch)
    path = tmp_path / "meetings.db"
    _old_db(path)
    Store(path).close()                                  # the other process got there first
    s = _StaleStore(path)                                # ... after this one looked
    cols = {r["name"] for r in Store.db.fget(s).execute("PRAGMA table_info(segments)")}
    assert {"edited_at", "speaker"} <= cols


def test_two_openers_at_once_both_open(monkeypatch, tmp_path):
    isolate(monkeypatch)
    for round_n in range(20):
        path = tmp_path / f"m{round_n}.db"
        _old_db(path)
        go, errors = threading.Barrier(4), []

        def open_it():
            try:
                go.wait()
                Store(path).close()
            except Exception as e:  # noqa: BLE001
                errors.append(e)
        threads = [threading.Thread(target=open_it) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        assert errors == []
