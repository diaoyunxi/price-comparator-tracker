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
from datetime import UTC, datetime, timedelta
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
        coupon_type     TEXT    NOT NULL DEFAULT '',
        coupon_name     TEXT    NOT NULL DEFAULT '',
        coupon_amount   REAL    NOT NULL DEFAULT 0,
        final_price     REAL    NOT NULL DEFAULT -1,
        coupon_rate     REAL    NOT NULL DEFAULT 0,
        fetched_at      TEXT    NOT NULL,
        fetched_date    TEXT    NOT NULL,
        is_mock         INTEGER NOT NULL DEFAULT 0,
        coupon_detail   TEXT    NOT NULL DEFAULT '',
        min_spend       REAL    NOT NULL DEFAULT 0,
        repeat_flag     INTEGER NOT NULL DEFAULT 0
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

    # 老库迁移: 检查并添加新列 (用 tuple 避免 RUF012 可变类属性问题)
    _MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
        ("coupon_type", "TEXT NOT NULL DEFAULT ''"),
        ("coupon_name", "TEXT NOT NULL DEFAULT ''"),
        ("coupon_amount", "REAL NOT NULL DEFAULT 0"),
        ("final_price", "REAL NOT NULL DEFAULT -1"),
        ("coupon_rate", "REAL NOT NULL DEFAULT 0"),
        ("is_mock", "INTEGER NOT NULL DEFAULT 0"),
        ("coupon_detail", "TEXT NOT NULL DEFAULT ''"),
        ("min_spend", "REAL NOT NULL DEFAULT 0"),
        ("repeat_flag", "INTEGER NOT NULL DEFAULT 0"),
    )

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
        """关闭数据库连接（可重复调用；再次访问时会重新懒初始化）"""
        with _lock:
            conn, self._db_conn = self._db_conn, None
        if conn is not None:
            conn.close()

    @property
    def _connection(self) -> sqlite3.Connection:
        """获取复用的数据库连接 (懒初始化由 _lock 保护, 避免并发创建/丢失连接)"""
        with _lock:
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
        conn = self._connection  # property 返回复用的连接，不是可调用方法
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def _init_schema(self) -> None:
        """初始化数据库 schema (含老库列迁移)"""
        with self._conn() as conn:
            conn.executescript(self.SCHEMA)
            # 老库迁移: 检查 products 表是否缺少新列, 缺则 ALTER TABLE ADD COLUMN
            self._migrate_columns(conn)
            self._mark_legacy_mock_snapshots(conn)

    @staticmethod
    def _mark_legacy_mock_snapshots(conn: sqlite3.Connection) -> None:
        """把升级前已写入历史库的 Mock 快照标记出来, 避免旧假价继续出现在趋势里。

        Mock 商品本身与真实商品形态一致, 但同轮采集会在 crawl_meta 留下
        used_mock=1 的记录; 用 keyword + platform + 时间窗口 (±60 秒) 匹配
        products.fetched_at 与 crawl_meta.created_at 即可定位同批次的假数据。
        只做标记不删数据, 便于审计, 且重复执行幂等。
        """
        metas = conn.execute("SELECT keyword, platform, created_at FROM crawl_meta WHERE used_mock = 1").fetchall()
        window = timedelta(seconds=60)
        for meta in metas:
            try:
                center = datetime.fromisoformat(meta["created_at"])
            except (TypeError, ValueError):
                continue
            lo = (center - window).isoformat(timespec="seconds")
            hi = (center + window).isoformat(timespec="seconds")
            conn.execute(
                """UPDATE products SET is_mock = 1
                   WHERE keyword = ? AND platform = ? AND fetched_at BETWEEN ? AND ? AND is_mock = 0""",
                (meta["keyword"], meta["platform"], lo, hi),
            )

    def _migrate_columns(self, conn: sqlite3.Connection) -> None:
        """为老数据库添加缺失的新列 (Issue #180)"""
        try:
            rows = conn.execute("PRAGMA table_info(products)").fetchall()
            existing_cols = {r["name"] for r in rows}
        except Exception:
            return
        for col_name, col_def in self._MIGRATION_COLUMNS:
            if col_name not in existing_cols:
                try:
                    conn.execute(f"ALTER TABLE products ADD COLUMN {col_name} {col_def}")
                    logger.info("迁移: 为 products 表添加列 %s", col_name)
                except Exception as e:
                    logger.warning("迁移: 添加列 %s 失败: %s", col_name, e)

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------
    def save_products(self, keyword: str, products: list[Product], fetched_at: str | None = None) -> int:
        """
        批量保存商品快照

        Args:
            keyword: 搜索关键词
            products: 商品列表
            fetched_at: 本轮统一的时间戳 (与 save_meta 的 created_at 一致),
                        便于"最新一次采集"的判定; 未传时取当前时间。

        Returns:
            成功写入的条数
        """
        if not products:
            return 0
        fetched_at = fetched_at or datetime.now(UTC).isoformat(timespec="seconds")
        date_str = fetched_at[:10]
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
                p.coupon.type if p.coupon else "",
                p.coupon.name if p.coupon else "",
                p.coupon.discount if p.coupon else 0.0,
                p.final_price,
                p.coupon_rate,
                fetched_at,
                date_str,
                0,
                p.coupon.detail if p.coupon else "",
                p.coupon.min_spend if p.coupon else 0.0,
                int(bool(p.coupon.repeat)) if p.coupon else 0,
            )
            for p in products
        ]
        # SQLite 默认 SQLITE_MAX_VARIABLE_NUMBER=999，每行 22 个绑定变量，
        # 安全批次上限为 999//22=45 行；超出时分批 executemany 防止
        # "too many SQL variables" 错误
        BATCH_SIZE = 45
        total = 0
        with self._conn() as conn:
            with _lock:
                for i in range(0, len(rows), BATCH_SIZE):
                    batch = rows[i : i + BATCH_SIZE]
                    conn.executemany(
                        """INSERT INTO products
                           (keyword, platform, title, price, sales, shop, shop_rating,
                            url, url_hash, image_url, sku_id,
                            coupon_type, coupon_name, coupon_amount, final_price, coupon_rate,
                            fetched_at, fetched_date,
                            is_mock, coupon_detail, min_spend, repeat_flag)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        batch,
                    )
                    total += len(batch)
        return total

    def save_meta(
        self,
        keyword: str,
        platform: str,
        used_mock: bool,
        error: str,
        elapsed: float,
        created_at: str | None = None,
    ) -> None:
        """记录采集任务元信息 (created_at 可与同轮 save_products 共用)"""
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
                        created_at or datetime.now(UTC).isoformat(timespec="seconds"),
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
            latest_attempt = conn.execute(
                "SELECT MAX(created_at) FROM crawl_meta WHERE keyword = ?", (keyword,)
            ).fetchone()[0]
            latest_product = conn.execute(
                "SELECT MAX(fetched_at) FROM products WHERE keyword = ? AND is_mock = 0", (keyword,)
            ).fetchone()[0]
            # 最近一次采集全部失败时只写了 crawl_meta 没有商品快照,
            # 不能把更早一轮的旧报价当作"最新结果"返回。
            if latest_attempt and (latest_product is None or latest_attempt > latest_product):
                return []
            rows = conn.execute(
                """SELECT * FROM products
                   WHERE keyword = ? AND is_mock = 0
                     AND fetched_at = (
                       SELECT MAX(fetched_at) FROM products WHERE keyword = ? AND is_mock = 0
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
        since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT fetched_date, MIN(price) AS price
                   FROM products
                   WHERE url_hash = ? AND fetched_date >= ? AND price > 0 AND is_mock = 0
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
        since = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        with self._conn() as conn:
            rows = conn.execute(
                """SELECT url_hash, fetched_date, MIN(price) AS price
                   FROM products
                   WHERE keyword = ? AND fetched_date >= ? AND url_hash != '' AND price > 0 AND is_mock = 0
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
        cutoff = (datetime.now(UTC) - timedelta(days=retention_days)).strftime("%Y-%m-%d")
        with self._conn() as conn:
            with _lock:
                cur = conn.execute("DELETE FROM products WHERE fetched_date < ?", (cutoff,))
                # crawl_meta 每轮每平台都会写一行，只清 products 会让这张表
                # 无限增长，与「清理过期数据、防止数据库无限增长」的初衷不符。
                # created_at 是 UTC ISO 字符串，与 %Y-%m-%d 的 cutoff 可直接按序比较。
                conn.execute("DELETE FROM crawl_meta WHERE created_at < ?", (cutoff,))
                return cur.rowcount

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    @staticmethod
    def _row_to_product(row: sqlite3.Row) -> Product:
        from core.models import Promotion

        coupon = None
        # 兼容老库: 新列可能不存在
        try:
            coupon_type = row["coupon_type"] or ""
            coupon_name = row["coupon_name"] or ""
            coupon_amount = row["coupon_amount"] or 0.0
            final_price = row["final_price"] if "final_price" in row.keys() else -1.0
            coupon_rate = row["coupon_rate"] if "coupon_rate" in row.keys() else 0.0
            if coupon_type or coupon_amount > 0:
                keys = row.keys()
                coupon = Promotion(
                    type=coupon_type,
                    name=coupon_name,
                    discount=coupon_amount,
                    source="db",
                    detail=row["coupon_detail"] if "coupon_detail" in keys else coupon_name,
                    min_spend=float(row["min_spend"] or 0) if "min_spend" in keys else 0.0,
                    repeat=bool(row["repeat_flag"]) if "repeat_flag" in keys else False,
                )
        except (IndexError, KeyError):
            coupon = None
            final_price = -1.0
            coupon_rate = 0.0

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
            coupon=coupon,
            final_price=final_price,
            coupon_rate=coupon_rate,
            fetched_at=row["fetched_at"],
        )


__all__ = ["Database"]
