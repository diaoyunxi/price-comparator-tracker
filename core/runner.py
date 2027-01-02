"""
采集编排器

负责:
1. 并行/串行调度多平台爬虫
2. 汇总结果并清洗去重
3. 入库历史数据库
4. 计算对比 / 推荐统计
5. 生成最终结果对象 (供 CLI / Web / Viz 共用)
"""

from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from config import get_config
from core.compare import (
    PlatformStats,
    Recommendation,
    cheapest_vs_most_expensive,
    compute_recommendations,
    platform_stats,
)
from core.database import Database
from core.dedup import clean_products
from core.models import CrawlResult, Product
from scrapers import get_scraper

logger = logging.getLogger("runner")


@dataclass
class AggregatedResult:
    """
    采集编排最终结果

    包含完整链路产出: 原始统计 / 清洗后商品 / 平台对比 / 性价比推荐 / 价差信息
    Issue #180: 新增到手价口径价差字段 (cheapest_final / most_expensive_final /
    final_price_gap / final_price_gap_ratio)
    """

    keyword: str
    platforms: list[str]
    started_at: str
    elapsed: float = 0.0
    # 各平台原始采集结果 (用于展示 used_mock/error)
    raw_results: list[dict] = field(default_factory=list)
    # 本次未取得真实数据 (回退 Mock 且 Mock 未计入结果) 的平台列表
    mock_platforms: list[str] = field(default_factory=list)
    # 清洗后商品 (按价格升序)
    products: list[Product] = field(default_factory=list)
    # 清洗统计
    clean_stats: dict = field(default_factory=dict)
    # 平台对比统计
    platform_stats: list[PlatformStats] = field(default_factory=list)
    # 性价比推荐
    recommendations: list[Recommendation] = field(default_factory=list)
    # 挂牌价口径价差信息
    cheapest: Product | None = None
    most_expensive: Product | None = None
    price_gap: float = 0.0
    price_gap_ratio: float = 0.0
    # 到手价口径价差信息 (Issue #180; 无到手价数据时 cheapest_final=None)
    cheapest_final: Product | None = None
    most_expensive_final: Product | None = None
    final_price_gap: float = 0.0
    final_price_gap_ratio: float = 0.0
    # 总条数
    total: int = 0

    def to_dict(self) -> dict:
        d = asdict(self)
        # 处理 Product / Recommendation 嵌套 (asdict 已自动转换)
        return d


def run_crawl(
    keyword: str,
    platforms: list[str] | None = None,
    limit_per_platform: int | None = None,
    use_mock: bool = False,
    db: Database | None = None,
    parallel: bool = True,
) -> AggregatedResult:
    """
    执行完整采集流程: 抓取 → 清洗 → 入库 → 对比 → 推荐

    Args:
        keyword: 搜索关键词
        platforms: 平台列表, 默认 [jd, taobao, pdd]
        limit_per_platform: 每平台条数, 默认使用配置值
        use_mock: 强制使用 Mock 数据 (跳过真实爬虫)
        db: 数据库实例, 传入 None 则不持久化
        parallel: 是否并行采集多平台

    Returns:
        AggregatedResult
    """
    cfg = get_config()
    platforms = platforms or list(cfg.platforms.keys())
    limit = limit_per_platform or cfg.crawl.limit_per_platform
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    start_ts = time.time()

    logger.info("==== 开始采集: 关键词=%s 平台=%s 数量=%d mock=%s ====", keyword, platforms, limit, use_mock)

    # 1. 调度爬虫
    raw_results: list[CrawlResult] = []
    if use_mock:
        # 直接走 Mock (用户显式要求模拟数据, Mock 结果全部保留)
        from scrapers.mock import generate_mock_for_platform

        for plat in platforms:
            products = generate_mock_for_platform(keyword, plat, limit)
            raw_results.append(
                CrawlResult(
                    keyword=keyword,
                    platform=plat,
                    products=products,
                    used_mock=True,
                    elapsed=0.0,
                )
            )
    elif parallel and len(platforms) > 1:
        # 并行采集
        with ThreadPoolExecutor(max_workers=min(len(platforms), 5)) as pool:
            futures = {pool.submit(_crawl_one, kw=keyword, plat=plat, limit=limit): plat for plat in platforms}
            for fut in as_completed(futures):
                plat = futures[fut]
                try:
                    raw_results.append(fut.result())
                except Exception as e:
                    logger.error("[%s] 采集失败: %s", plat, e)
                    # 采集异常时并未真正使用 Mock 数据, used_mock 置为 False
                    raw_results.append(
                        CrawlResult(
                            keyword=keyword,
                            platform=plat,
                            error=f"crawl_failed:{type(e).__name__}",
                            used_mock=False,
                        )
                    )
    else:
        # 串行
        for plat in platforms:
            raw_results.append(_crawl_one(keyword, plat, limit))

    # 2. 合并所有商品
    # 注意: 真实采集失败时 BaseScraper 会回退到 Mock 数据。若把这些 Mock 商品
    # 一并并入, 模拟价格会与真实报价混在一起参与清洗/去重/最低价/性价比推荐,
    # 用户看到的"最低价"可能是随机生成的假数据。
    # 因此默认把回退产生的 Mock 商品排除在统计之外, 仅在 raw_results.used_mock
    # 中标记该平台本次未取得真实数据 (可用 include_mock_in_results=True 恢复旧行为)。
    all_products: list[Product] = []
    mock_platforms: list[str] = []
    # 按**结果对象**记录被排除的 Mock: 同一平台可被重复请求 (CLI / API 只做
    # 白名单过滤, 不去重), 若按平台名清空 products, 该平台成功的结果也会被
    # 一起清空。这里用 id(r) 精确定位, 只清掉那条真正回退 Mock 的结果。
    excluded_mock: set[int] = set()
    for r in raw_results:
        if r.used_mock and not use_mock and not cfg.crawl.include_mock_in_results:
            mock_platforms.append(r.platform)
            excluded_mock.add(id(r))
            logger.warning(
                "[%s] 真实采集失败, Mock 数据不计入结果 (该平台本次无真实报价): %s",
                r.platform,
                r.error or "unknown",
            )
            continue
        all_products.extend(r.products)

    # 3. 清洗去重排序
    cleaned, clean_stats = clean_products(all_products)

    # 4. 入库历史
    if db is not None:
        try:
            # 商品快照与采集元数据共用同一时间戳, 让"最近一次采集是否有报价"
            # 的判定不受两次 datetime.now() 的秒级差影响。
            batch_time = datetime.now(UTC).isoformat(timespec="seconds")
            db.save_products(keyword, cleaned, fetched_at=batch_time)
            for r in raw_results:
                db.save_meta(keyword, r.platform, r.used_mock, r.error, r.elapsed, created_at=batch_time)
            # 自动清理超期数据，防止数据库无限增长
            if cfg.db.retention_days > 0:
                deleted = db.cleanup_old(cfg.db.retention_days)
                if deleted:
                    logger.info("数据清理: 删除 %d 条超过 %d 天的历史记录", deleted, cfg.db.retention_days)
        except Exception as e:
            logger.error("入库失败: %s", e)

    # 5. 平台对比统计
    plat_stats = platform_stats(cleaned, cfg.platforms)

    # 6. 性价比推荐
    recs = compute_recommendations(cleaned, top_n=cfg.recommend_top_n)

    # 7. 价差信息
    gap_info = cheapest_vs_most_expensive(cleaned)

    elapsed = round(time.time() - start_ts, 2)
    result = AggregatedResult(
        keyword=keyword,
        platforms=platforms,
        started_at=started_at,
        elapsed=elapsed,
        raw_results=[{**r.to_dict(), "products": []} if id(r) in excluded_mock else r.to_dict() for r in raw_results],
        mock_platforms=list(dict.fromkeys(mock_platforms)),
        products=cleaned,
        clean_stats=clean_stats,
        platform_stats=plat_stats,
        recommendations=recs,
        cheapest=gap_info["cheapest"],
        most_expensive=gap_info["most_expensive"],
        price_gap=gap_info["price_gap"],
        price_gap_ratio=gap_info["price_gap_ratio"],
        cheapest_final=gap_info.get("cheapest_final"),
        most_expensive_final=gap_info.get("most_expensive_final"),
        final_price_gap=gap_info.get("final_price_gap", 0.0),
        final_price_gap_ratio=gap_info.get("final_price_gap_ratio", 0.0),
        total=len(cleaned),
    )
    logger.info("==== 采集完成: 关键词=%s 入库=%d 推荐=%d 耗时=%.2fs ====", keyword, len(cleaned), len(recs), elapsed)
    return result


def _crawl_one(kw: str, plat: str, limit: int) -> CrawlResult:
    """单平台采集 (供线程池调用)"""
    try:
        scraper = get_scraper(plat)
        return scraper.search(kw, limit)
    except Exception as e:
        logger.error("[%s] 爬虫实例化失败: %s", plat, e)
        # 异常时未使用 Mock 数据, used_mock 置为 False
        return CrawlResult(keyword=kw, platform=plat, error=f"crawl_failed:{type(e).__name__}", used_mock=False)


__all__ = ["AggregatedResult", "run_crawl"]
