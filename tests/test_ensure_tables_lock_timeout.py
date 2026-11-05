"""ensure_tables must not kill the cron run when a migration ALTER is lock-blocked."""

import psycopg2
import pytest

import utils.supabase_db as db


class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.conn.sql.append(sql)
        if "to_regclass" in sql:
            self._row = (None if params[0] in self.conn.missing else params[0],)

    def fetchone(self):
        return self._row


class _Conn:
    def __init__(self, missing=()):
        self.sql, self.missing = [], {f"public.{t}" for t in missing}
        self.rollbacks = 0

    def cursor(self):
        return _Cur(self)

    def commit(self):
        pass

    def rollback(self):
        self.rollbacks += 1


def _boom(exc):
    def f(conn):
        raise exc("canceling statement due to statement timeout")
    return f


@pytest.mark.parametrize("exc", [psycopg2.errors.QueryCanceled, psycopg2.errors.LockNotAvailable])
def test_busy_table_is_skipped_when_schema_exists(monkeypatch, exc):
    monkeypatch.setattr(db, "_ensure_tables_impl", _boom(exc))
    conn = _Conn()
    db.ensure_tables(conn)  # must not raise
    assert any("lock_timeout = '5s'" in s for s in conn.sql)
    assert any("RESET lock_timeout" in s for s in conn.sql)
    assert conn.rollbacks >= 1


def test_busy_table_still_raises_when_schema_missing(monkeypatch):
    monkeypatch.setattr(db, "_ensure_tables_impl", _boom(psycopg2.errors.QueryCanceled))
    with pytest.raises(psycopg2.errors.QueryCanceled):
        db.ensure_tables(_Conn(missing=("job_content",)))


def test_other_errors_propagate(monkeypatch):
    def f(conn):
        raise RuntimeError("x")
    monkeypatch.setattr(db, "_ensure_tables_impl", f)
    with pytest.raises(RuntimeError):
        db.ensure_tables(_Conn())
