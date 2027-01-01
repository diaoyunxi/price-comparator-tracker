"""
Mock 数据污染真实结果的回归测试

背景 (2026-12-31 实测):
京东 / 淘宝 / 拼多多在未登录态下真实抓取全部失败, BaseScraper 会回退到
Mock 数据。回退前, Mock 商品与真实报价一起进入清洗 / 去重 / 最低价 /
性价比推荐, 导致用户看到的"最低价""性价比推荐"可能是随机生成的假价格,
且这些假数据还会被写入历史库。

修复: 默认把回退产生的 Mock 商品排除在统计之外, 并在 mock_platforms 中
标记该平台本次未取得真实报价; 用户显式 use_mock=True 时不受影响。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from core.models import CrawlResult, Product
from core.runner import run_crawl
from scrapers.mock import generate_mock_for_platform


def _mock_result(platform: str = "jd") -> CrawlResult:
    """构造一个"真实采集失败后回退 Mock"的平台结果"""
    return CrawlResult(
        keyword="耳机",
        platform=platform,
        products=generate_mock_for_platform("耳机", platform, 3),
        used_mock=True,
        error="real_crawl_empty",
        elapsed=0.1,
    )


def _real_result(platform: str = "suning", price: float = 100.0) -> CrawlResult:
    """构造一个"真实采集成功"的平台结果"""
    return CrawlResult(
        keyword="耳机",
        platform=platform,
        products=[
            Product(
                platform=platform,
                title=f"{platform} 真实商品",
                price=price,
                url=f"https://example.com/{platform}/1",
                sku_id=f"{platform}-1",
            )
        ],
        used_mock=False,
        elapsed=0.2,
    )


class TestMockNotInResults:
    """Mock 数据不得污染真实结果"""

    @pytest.fixture
    def patched_runner(self, monkeypatch):
        """让 runner 拿到可控的 raw_results"""
        import core.runner as runner_mod

        def fake_crawl_one(kw, plat, limit):
            return _mock_result(plat)

        monkeypatch.setattr(runner_mod, "_crawl_one", fake_crawl_one)
        monkeypatch.setattr(runner_mod, "clean_products", lambda p: (p, {"removed": 0}))
        return runner_mod

    def test_mock_products_excluded_by_default(self, patched_runner):
        """默认: 真实采集失败的平台, 其 Mock 商品不进入结果"""
        result = patched_runner.run_crawl(
            keyword="耳机",
            platforms=["jd", "taobao"],
            limit_per_platform=3,
            use_mock=False,
            db=None,
            parallel=False,
        )
        assert result.products == []
        assert result.total == 0

    def test_mock_platforms_reported(self, patched_runner):
        """未取得真实数据的平台应被显式标记"""
        result = patched_runner.run_crawl(
            keyword="耳机",
            platforms=["jd", "taobao"],
            limit_per_platform=3,
            use_mock=False,
            db=None,
            parallel=False,
        )
        assert set(result.mock_platforms) == {"jd", "taobao"}

    def test_raw_results_still_mark_used_mock(self, patched_runner):
        """raw_results 仍需保留 used_mock 供前端提示"""
        result = patched_runner.run_crawl(
            keyword="耳机",
            platforms=["jd"],
            limit_per_platform=3,
            use_mock=False,
            db=None,
            parallel=False,
        )
        assert result.raw_results[0]["used_mock"] is True
        assert result.raw_results[0]["error"] == "real_crawl_empty"

    def test_raw_results_products_are_cleared(self, patched_runner):
        """被排除的 Mock 商品不得经 raw_results 重新流入 JSON 导出 / API 响应"""
        result = patched_runner.run_crawl(
            keyword="耳机",
            platforms=["jd"],
            limit_per_platform=3,
            use_mock=False,
            db=None,
            parallel=False,
        )
        assert result.raw_results[0]["products"] == []

    def test_explicit_mock_keeps_products_in_raw_results(self):
        """显式 use_mock=True 时 raw_results 仍保留 Mock 商品 (旧行为不变)"""
        result = run_crawl(
            keyword="耳机",
            platforms=["jd"],
            limit_per_platform=3,
            use_mock=True,
            db=None,
            parallel=False,
        )
        assert len(result.raw_results[0]["products"]) > 0

    def test_real_platform_products_kept_in_raw_results(self, monkeypatch):
        """真实平台的 raw_results 不受影响"""
        import core.runner as runner_mod

        monkeypatch.setattr(runner_mod, "_crawl_one", lambda kw, plat, limit: _real_result(plat))
        monkeypatch.setattr(runner_mod, "clean_products", lambda p: (p, {"removed": 0}))

        result = runner_mod.run_crawl(
            keyword="耳机",
            platforms=["suning"],
            limit_per_platform=3,
            use_mock=False,
            db=None,
            parallel=False,
        )
        assert len(result.raw_results[0]["products"]) == 1
        assert result.raw_results[0]["products"][0]["price"] == 100.0


class TestRealDataPreserved:
    """真实数据应正常进入结果"""

    def test_real_products_kept(self, monkeypatch):
        import core.runner as runner_mod

        monkeypatch.setattr(runner_mod, "_crawl_one", lambda kw, plat, limit: _real_result(plat))
        monkeypatch.setattr(runner_mod, "clean_products", lambda p: (p, {"removed": 0}))

        result = runner_mod.run_crawl(
            keyword="耳机",
            platforms=["suning"],
            limit_per_platform=3,
            use_mock=False,
            db=None,
            parallel=False,
        )
        assert len(result.products) == 1
        assert result.products[0].price == 100.0
        assert result.mock_platforms == []

    def test_mixed_real_and_mock(self, monkeypatch):
        """真实平台与失败平台混合时, 只保留真实的"""
        import core.runner as runner_mod

        def fake_crawl_one(kw, plat, limit):
            if plat == "suning":
                return _real_result(plat)
            return _mock_result(plat)

        monkeypatch.setattr(runner_mod, "_crawl_one", fake_crawl_one)
        monkeypatch.setattr(runner_mod, "clean_products", lambda p: (p, {"removed": 0}))

        result = runner_mod.run_crawl(
            keyword="耳机",
            platforms=["suning", "jd"],
            limit_per_platform=3,
            use_mock=False,
            db=None,
            parallel=False,
        )
        assert len(result.products) == 1
        assert result.products[0].platform == "suning"
        assert result.mock_platforms == ["jd"]


class TestExplicitMockStillWorks:
    """用户显式要求模拟数据时, Mock 结果应完整保留"""

    def test_use_mock_true_keeps_products(self):
        result = run_crawl(
            keyword="耳机",
            platforms=["jd", "taobao"],
            limit_per_platform=3,
            use_mock=True,
            db=None,
            parallel=False,
        )
        assert len(result.products) > 0
        assert result.mock_platforms == []

    def test_include_mock_in_results_opt_in(self, monkeypatch):
        """显式打开 include_mock_in_results 可恢复旧行为"""
        import core.runner as runner_mod
        from config import get_config

        cfg = get_config()
        old = cfg.crawl.include_mock_in_results
        cfg.crawl.include_mock_in_results = True
        try:
            monkeypatch.setattr(runner_mod, "_crawl_one", lambda kw, plat, limit: _mock_result(plat))
            monkeypatch.setattr(runner_mod, "clean_products", lambda p: (p, {"removed": 0}))

            result = runner_mod.run_crawl(
                keyword="耳机",
                platforms=["jd"],
                limit_per_platform=3,
                use_mock=False,
                db=None,
                parallel=False,
            )
            assert len(result.products) > 0
            assert result.mock_platforms == []
        finally:
            cfg.crawl.include_mock_in_results = old
