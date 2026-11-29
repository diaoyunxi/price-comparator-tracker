"""
SQLite 历史数据存储

存储所有采集到的商品快照, 用于:
1. 价格趋势图 (按商品 URL hash 聚合多日价格)
2. 历史采集记录查询
3. 性价比对比基线

采用 sqlite3 标准库, 无需额外 ORM 依赖。
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import DBConfig, get_config
from core.models import Product

logger = logging.getLogger("database")

# 模块级线程锁 (SQLite 默认连接非线程安全)
_lock = threading.Lock()


class Database:
    """SQLite 历史数据库封装"""

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS products (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        keyword         TEXT    NOT NULL,
        platform        TEXT    NOT NULL,
        title           TEXT    NOT NULL,
        price           REAL    NOT NULL,
        sales           INTEGER NOT NULL,
        shop            TEXT    NOT NULL DEFAULT '',
        shop_rating     REAL    NOT NULL DEFAULT -1,
        url             TEXT    NOT NULL DEFAULT '',
        url_hash        TEXT    NOT NULL DEFAULT '',
        image_url       TEXT    NOT NULL DEFAULT '',
        sku_id          TEXT    NOT NULL DEFAULT '',
        fetched_at      TEXT    NOT NULL,
        fetched_date    TEXT    NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_url_hash ON products(url_hash);
    CREATE INDEX IF NOT EXISTS idx_keyword  ON products(keyword);
    CREATE INDEX IF NOT EXISTS idx_date     ON products(fetched_date);
    CREATE INDEX IF NOT EXISTS idx_keyword_date ON products(keyword, fetched_date DESC, fetched_at DESC);

    CREATE TABLE IF NOT EXISTS crawl_meta (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        keyword         TEXT    NOT NULL,
        platform        TEXT    NOT NULL,
        used_mock       INTEGER NOT NULL DEFAULT 0,
        error           TEXT    NOT NULL DEFAULT '',
        elapsed         REAL    NOT NULL DEFAULT 0,
        created_at      TEXT    NOT NULL
    );
    """

    def __init__(self, cfg: DBConfig | None = None) -> None:
        self.cfg = cfg or get_config().db
        Path(self.cfg.path).parent.mkdir(parents=True, exist_ok=True)
        # 使用长连接复用，避免每次操作都创建/关闭连接
        self._db_conn: sqlite3.Connection | None = None
        self._init_schema()

    # ------------------------------------------------------------------
    # 连接管理
    # ------------------------------------------------------------------

    def __enter__(self):
        """上下文管理器入口"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器出口，确保连接关闭"""
        self.close()

    def close(self):
        """关闭数据库连接（置空底层句柄，后续访问会懒重建）。

        原实现用 ``hasattr(self, "_connection")`` 判断，而 ``_connection``
        是 property，hasattr 恒为 True 且会顺带懒创建一个连接；末尾
        ``self._connection = None`` 又因 property 没有 setter 抛
        AttributeError。直接操作底层 ``_db_conn`` 即可。
        """
        conn = self._db_conn
        if conn is not None:
            conn.close()
            self._db_conn = None

    @property
    def _connection(self) -> sqlite3.Connection:
        """获取复用的数据库连接 (懒初始化, 线程安全通过 _lock 保护写入)"""
        if self._db_conn is None:
            self._db_conn = sqlite3.connect(self.cfg.path, timeout=30, check_same_thread=False)
            self._db_conn.row_factory = sqlite3.Row
            # 启用 WAL 模式, 提升并发读写性能并减少锁冲突
            if getattr(self.cfg, "enable_wal", True):
                try:
                    self._db_conn.execute("PRAGMA journal_mode=WAL")
                except sqlite3.DatabaseError as e:
                    logger.warning("启用 WAL 模式失败: %s", e)
        return self._db_conn

    @contextmanager
    def _conn(self):
        """获取数据库连接 (上下文管理, 自动提交/回滚)"""
        # _connection 是 @property，不是方法；写 self._connection() 会把返回的
        # sqlite3.Connection 当函数调用，构造 Database 时即抛 TypeError，
        # 所有依赖持久化的入口（main.py 模块级 db、cli.py）都会失效。
        conn = self._connection
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _init_schema(self) -> None:
        """初始化数据库 schema"""
        with self._conn() as conn:
            conn.executescript(self.SCHEMA)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def save_products(self, keyword: str, products: list[Product]) -> int:
        """
        批量保存商品快照

        Args:
            keyword: 搜索关键词
            products: 商品列表

        Returns:
            成功写入的条数
        """
        if not products:
            return 0
        now = datetime.now(timezone.utc)
        date_str = now.strftime("%Y-%m-%d")
        rows = [
            (
                keyword,
                p.platform,
                p.title,
                p.price,
                p.sales,
                p.shop,
                p.shop_rating,
                p.url,
                p.url_hash,
                p.image_url,
                p.sku_id,
                now.isoformat(timespec="seconds"),
                date_str,
            )
            for p in products
        ]
        # SQLite 默认 SQLITE_MAX_VARIABLE_NUMBER=999，每行 13 个绑定变量，
        # 安全批次上限为 999//13=76 行；超出时分批 executemany 防止
        # "too many SQL variables" 错误
        BATCH_SIZE = 76
        total = 0
        with self._conn() as conn:
            with _lock:
                for i in range(0, len(rows), BATCH_SIZE):
                    batch = rows[i : i + BATCH_SIZE]
                    conn.executemany(
                        """INSERT INTO products
                           (keyword, platform, title, price, sales, shop, shop_rating,
                            url, url_hash, image_url, sku_id, fetched_at, fetched_date)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        batch,
                    )
                    total += len(batch)
        return total

    def save_meta(self, keyword: str, platform: str, used_mock: bool, error: str, elapsed: float) -> None:
        """记录采集任务元信息"""
        with self._conn() as conn:
            with _lock:
                conn.execute(
                    """INSERT INTO crawl_meta
                       (keyword, platform, used_mock, error, elapsed, created_at)
                       VALUES (?,?,?,?,?,?)""",
                    (
                        keyword,
                        platform,
                        int(used_mock),
                        error,
                        elapsed,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    ),
                )

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def get_latest_by_keyword(self, keyword: str) -> list[Product]:
        """
        获取某关键词最近一次采集的所有商品 (按 url_hash + 最新 fetched_at)

        使用 SQL 子查询直接定位最新一批记录, 避免 Python 端二次过滤。

        Args:
            keyword: 搜索关键词

        Returns:
            Product 列表
        """
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT * FROM products
                   WHERE keyword = ?
                     AND fetched_at = (
                       SELECT MAX(fetched_at) FROM products WHERE keyword = ?
                     )
                   ORDER BY fetched_date DESC, fetched_at DESC
                   LIMIT 1000""",
                (keyword, keyword),
            ).fetchall()
        return [self._row_to_product(r) for r in rows]

    def get_price_trend(self, url_hash: str, days: int = 30) -> list[tuple[str, float]]:
        """
        查询某商品最近 N 天的价格趋势

        Args:
            url_hash: 商品 URL 哈希
            days: 天数

        Returns:
            [(date_str, min_price), ...] 按日期升序, 取当日最低价
        """
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT fetched_date, MIN(price) AS price
                   FROM products
                   WHERE url_hash = ? AND fetched_date >= ?
                   GROUP BY fetched_date
                   ORDER BY fetched_date ASC""",
                (url_hash, since),
            ).fetchall()
        return [(r["fetched_date"], r["price"]) for r in rows]

    def get_trend_for_keyword(self, keyword: str, days: int = 30) -> dict[str, list[tuple[str, float]]]:
        """
        批量查询关键词下所有商品的价格趋势

        Returns:
            {url_hash: [(date, price), ...], ...}
        """
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT url_hash, fetched_date, MIN(price) AS price
                   FROM products
                   WHERE keyword = ? AND fetched_date >= ? AND url_hash != ''
                   GROUP BY url_hash, fetched_date
                   ORDER BY url_hash, fetched_date""",
                (keyword, since),
            ).fetchall()
        result: dict[str, list[tuple[str, float]]] = {}
        for r in rows:
            result.setdefault(r["url_hash"], []).append((r["fetched_date"], r["price"]))
        return result

    def list_keywords(self, limit: int = 50) -> list[tuple[str, str]]:
        """列出最近采集的关键词及时间"""
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT DISTINCT keyword, MAX(fetched_at) AS last
                   FROM products GROUP BY keyword ORDER BY last DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        return [(r["keyword"], r["last"]) for r in rows]

    def count_total(self) -> int:
        """总记录数"""
        with self._conn() as conn:
            return conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------
    def cleanup_old(self, retention_days: int) -> int:
        """
        清理超过保留期的历史记录

        Args:
            retention_days: 保留天数, 0 表示不清理

        Returns:
            删除条数
        """
        if retention_days <= 0:
            return 0
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).strftime("%Y-%m-%d")
        with self._conn() as conn:
            with _lock:
                cur = conn.execute("DELETE FROM products WHERE fetched_date < ?", (cutoff,))
                return cur.rowcount

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_product(row: sqlite3.Row) -> Product:
        return Product(
            platform=row["platform"],
            title=row["title"],
            price=row["price"],
            sales=row["sales"],
            shop=row["shop"],
            shop_rating=row["shop_rating"],
            url=row["url"],
            image_url=row["image_url"],
            sku_id=row["sku_id"],
            fetched_at=row["fetched_at"],
        )


__all__ = ["Database"]
