"""Database 连接管理回归测试：确保 _connection property 被正确使用。

_conn 曾把连接属性当方法调用，导致 Database() 在 _init_schema 就抛 TypeError，
Web 应用、CLI 与所有历史/趋势查询完全不可用。
"""

from __future__ import annotations

from config import DBConfig
from core.database import Database
from core.models import Product


def _db(tmp_path) -> Database:
    return Database(DBConfig(path=str(tmp_path / "history.db")))


def test_database_init_and_basic_read_write(tmp_path):
    db = _db(tmp_path)
    assert db.count_total() == 0
    products = [
        Product(platform="jd", title="测试商品A", price=99.5, url="https://example.com/a"),
        Product(platform="pdd", title="测试商品B", price=88.0, url="https://example.com/b"),
    ]
    assert db.save_products("手机", products) == 2
    assert db.count_total() == 2
    assert [k for k, _ in db.list_keywords()] == ["手机"]
    assert len(db.get_latest_by_keyword("手机")) == 2
    trend = db.get_price_trend(products[0].url_hash, days=30)
    assert trend and trend[0][1] == 99.5
    db.close()


def test_close_is_idempotent_and_connection_is_reusable(tmp_path):
    db = _db(tmp_path)
    db.close()
    db.close()  # 重复关闭不应抛 AttributeError
    assert db.count_total() == 0  # 关闭后懒重连仍可用
    assert db.get_trend_for_keyword("不存在", days=7) == {}
    db.close()


def test_context_manager_closes_connection(tmp_path):
    with _db(tmp_path) as db:
        assert db.count_total() == 0
    assert db._db_conn is None


def test_get_latest_by_keyword_filters_correctly(tmp_path):
    """确保 get_latest_by_keyword 按 keyword 筛选，不是返回全部历史。"""
    db = Database(DBConfig(path=str(tmp_path / "history.db")))
    db.save_products("手机", [Product(platform="jd", title="A", price=10.0, url="https://a")])
    db.save_products("平板", [Product(platform="jd", title="B", price=20.0, url="https://b")])
    phones = db.get_latest_by_keyword("手机")
    assert len(phones) == 1
    assert phones[0].title == "A"
    assert all(p.title != "B" for p in phones)
    db.close()


def test_trend_ignores_invalid_price_snapshots(tmp_path):
    """解析失败的 -1 快照不应把当日最低价拉成负数"""
    db = Database(DBConfig(path=str(tmp_path / "history.db")))
    good = Product(platform="jd", title="有效", price=99.5, url="https://example.com/a")
    bad = Product(platform="jd", title="解析失败", price=-1.0, url="https://example.com/a")
    db.save_products("手机", [good, bad])
    trend = db.get_price_trend(good.url_hash)
    assert trend and all(price > 0 for _date, price in trend), trend
    kw_trend = db.get_trend_for_keyword("手机")
    assert all(price > 0 for series in kw_trend.values() for _date, price in series)
    db.close()


def test_trend_empty_when_only_invalid_snapshots(tmp_path):
    db = Database(DBConfig(path=str(tmp_path / "history.db")))
    bad = Product(platform="jd", title="解析失败", price=-1.0, url="https://example.com/b")
    db.save_products("手机", [bad])
    assert db.get_price_trend(bad.url_hash) == []
    assert db.get_trend_for_keyword("手机") == {}
    db.close()
