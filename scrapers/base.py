"""
爬虫基类

定义所有平台爬虫的统一接口与共用逻辑:
- search(keyword, limit) -> CrawlResult
- 内置反爬会话 (AntiCrawlSession)
- 失败自动回退 Mock 数据
- 解析钩子 _parse(html/json) -> List[Product] 由子类实现
"""

from __future__ import annotations

import logging
import threading
import time
from abc import ABC, abstractmethod
from typing import Any, ClassVar

from config import get_config
from core.anti_crawl import AntiCrawlSession
from core.models import CrawlResult, Product

logger = logging.getLogger("scraper")


class BaseScraper(ABC):
    """
    平台爬虫抽象基类

    子类需实现:
        platform: str                平台标识
        search_url(keyword) -> str  构造搜索 URL
        parse(text) -> List[Product] 解析响应为商品列表
    """

    #: 平台标识 (jd/taobao/pdd/suning)
    platform: str = "base"
    #: 平台中文名
    platform_name: str = "未知"
    # 超时后仍未结束的真实采集线程 (类级共享), 反复超时时防止无限堆积
    _orphan_workers: ClassVar[set[threading.Thread]] = set()
    _orphan_lock: ClassVar[threading.Lock] = threading.Lock()
    #: 允许同时存在的超时遗留线程上限
    MAX_ORPHAN_WORKERS: ClassVar[int] = 3

    @classmethod
    def _prune_orphans(cls) -> int:
        """清理已结束的遗留线程, 返回仍在运行的线程数 (所有子类共享一份登记表)"""
        with BaseScraper._orphan_lock:
            BaseScraper._orphan_workers = {t for t in BaseScraper._orphan_workers if t.is_alive()}
            return len(BaseScraper._orphan_workers)

    def __init__(self, session: AntiCrawlSession | None = None) -> None:
        self.cfg = get_config().crawl
        self.session = session or AntiCrawlSession()

    # ------------------------------------------------------------------
    # 公共入口
    # ------------------------------------------------------------------
    def search(self, keyword: str, limit: int = 30) -> CrawlResult:
        """
        搜索关键词

        Args:
            keyword: 搜索关键词
            limit: 最大返回数

        Returns:
            CrawlResult (含商品列表 / used_mock 标志 / 错误信息)
        """
        start = time.time()
        result = CrawlResult(keyword=keyword, platform=self.platform)

        try:
            # 1. 真实爬取 (带超时控制)
            products = self._do_search_with_timeout(keyword, limit)
            if products:
                # 2. 截断到 limit
                result.products = products[:limit]
                result.used_mock = False
                result.elapsed = round(time.time() - start, 2)
                logger.info(
                    "[%s] 真实采集成功: 关键词=%s 数量=%d 耗时=%.2fs",
                    self.platform,
                    keyword,
                    len(result.products),
                    result.elapsed,
                )
                return result

            # 3. 真实爬取返回空 -> 回退 Mock
            logger.warning("[%s] 真实采集返回空, 回退 Mock", self.platform)
            result.error = "real_crawl_empty"
        except TimeoutError:
            # real_crawl_timeout 触发: 平台风控导致长时间挂起, 明确标记超时
            logger.warning("[%s] 真实采集超时 (%ss), 回退 Mock", self.platform, self.cfg.real_crawl_timeout)
            result.error = "real_crawl_timeout"
        except Exception as e:
            logger.warning("[%s] 真实采集异常: %s, 回退 Mock", self.platform, e)
            result.error = f"real_crawl_exc:{type(e).__name__}"

        # 4. 回退 Mock (保留原平台标识, 便于横向对比展示)
        if self.cfg.fallback_to_mock:
            from scrapers.mock import generate_mock_for_platform

            result.products = generate_mock_for_platform(keyword, self.platform, limit)
            result.used_mock = True
            result.elapsed = round(time.time() - start, 2)
            logger.info("[%s] Mock 回退完成: 关键词=%s 数量=%d", self.platform, keyword, len(result.products))
        else:
            result.elapsed = round(time.time() - start, 2)
        return result

    # ------------------------------------------------------------------
    # 子类实现
    # ------------------------------------------------------------------
    def _do_search_with_timeout(self, keyword: str, limit: int) -> list[Product]:
        """
        在 real_crawl_timeout 限制内执行真实爬取

        真实爬虫可能因平台风控而长时间挂起 (连接超时 + 多次重试 + 指数退避),
        单个平台卡住会拖垮整次采集。此处用独立线程执行真实爬取并限时,
        超时则放弃该平台并标记 real_crawl_timeout, 避免无限等待。
        """
        timeout = self.cfg.real_crawl_timeout
        if timeout <= 0:
            # 未启用超时控制
            return self._do_search(keyword, limit)

        # 已有太多超时遗留线程时尚未停止时, 不再启动新的真实采集
        if self._prune_orphans() >= self.MAX_ORPHAN_WORKERS:
            raise TimeoutError("too_many_pending_crawls")

        holder: dict[str, Any] = {}

        def _worker() -> None:
            try:
                holder["products"] = self._do_search(keyword, limit)
            except BaseException as e:
                holder["error"] = e
            finally:
                with BaseScraper._orphan_lock:
                    BaseScraper._orphan_workers.discard(worker)

        worker = threading.Thread(target=_worker, name=f"crawl-{self.platform}", daemon=True)
        worker.start()
        worker.join(timeout)

        if worker.is_alive():
            # 超时: 登记并跟踪该线程直到它结束, 同时置位取消事件, 让它的
            # 退避/请求间隔立即中断、下一轮请求不再发出, 而非放任它继续重试。
            with BaseScraper._orphan_lock:
                BaseScraper._orphan_workers.add(worker)
            cancel = getattr(self.session, "cancel", None)
            if cancel is not None:
                cancel()
            raise TimeoutError(f"real_crawl_timeout={timeout}s")

        if "error" in holder:
            raise holder["error"]
        return holder.get("products", [])

    @abstractmethod
    def _do_search(self, keyword: str, limit: int) -> list[Product]:
        """
        子类实现真实爬取逻辑

        Args:
            keyword: 关键词
            limit: 上限

        Returns:
            商品列表 (空表示失败需回退)
        """
        ...

    def _sleep(self) -> None:
        """请求间随机延迟"""
        self.session.random_delay()


__all__ = ["BaseScraper"]
