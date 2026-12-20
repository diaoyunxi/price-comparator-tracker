"""清理超期历史记录时，crawl_meta 必须按同一保留期同步清理。"""
import sqlite3

from config import DBConfig
from core.database import Database


def test_cleanup_old_also_removes_expired_crawl_meta(tmp_path):
    db = Database(DBConfig(path=str(tmp_path / "history.db")))
    with db._conn() as conn:
        conn.execute(
            "INSERT INTO crawl_meta (keyword, platform, used_mock, error, elapsed, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("旧词", "jd", 0, "", 1.0, "2020-01-01T00:00:00+00:00"),
        )
        conn.execute(
            "INSERT INTO crawl_meta (keyword, platform, used_mock, error, elapsed, created_at) "
            "VALUES (?,?,?,?,?,?)",
            ("新词", "jd", 0, "", 1.0, "2999-01-01T00:00:00+00:00"),
        )
    db.cleanup_old(retention_days=30)
    with db._conn() as conn:
        rows = conn.execute("SELECT keyword FROM crawl_meta ORDER BY keyword").fetchall()
    assert [r[0] for r in rows] == ["新词"]
    db.close()
