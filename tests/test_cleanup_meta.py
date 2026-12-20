"""保留期清理回归：crawl_meta 不应无限增长。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import DBConfig
from core.database import Database
from core.models import Product


def _db(tmp_path) -> Database:
    return Database(DBConfig(path=str(tmp_path / "history.db")))


def _insert_meta(db: Database, created_at: str) -> None:
    with db._conn() as conn:
        conn.execute(
            """INSERT INTO crawl_meta (keyword, platform, used_mock, error, elapsed, created_at)
               VALUES (?,?,?,?,?,?)""",
            ("手机", "jd", 0, "", 1.0, created_at),
        )


def _meta_count(db: Database) -> int:
    with db._conn() as conn:
        return conn.execute("SELECT COUNT(*) FROM crawl_meta").fetchone()[0]


def test_cleanup_old_also_removes_expired_crawl_meta(tmp_path):
    db = _db(tmp_path)
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=60)).isoformat(timespec="seconds")
    recent = (now - timedelta(days=1)).isoformat(timespec="seconds")
    _insert_meta(db, old)
    _insert_meta(db, recent)

    # 再造一条超期 products，确认原有清理语义没有被改变
    db.save_products("手机", [Product(platform="jd", title="A", price=10.0, url="https://a")])
    with db._conn() as conn:
        conn.execute(
            "UPDATE products SET fetched_date = ?, fetched_at = ?",
            ((now - timedelta(days=60)).strftime("%Y-%m-%d"), old),
        )

    deleted = db.cleanup_old(30)

    assert deleted == 1  # products 删除数语义不变
    assert db.count_total() == 0
    assert _meta_count(db) == 1  # 只剩最近那条采集元信息
    with db._conn() as conn:
        assert conn.execute("SELECT created_at FROM crawl_meta").fetchone()[0] == recent
    db.close()


def test_cleanup_disabled_keeps_meta(tmp_path):
    db = _db(tmp_path)
    _insert_meta(db, (datetime.now(timezone.utc) - timedelta(days=90)).isoformat(timespec="seconds"))
    assert db.cleanup_old(0) == 0
    assert _meta_count(db) == 1
    db.close()
