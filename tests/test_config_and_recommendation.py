"""
本地配置自动加载 + 真实爬取超时 + 真实数据性价比评分的回归测试

背景 (2026-12-31 实测):
1. config.py 提供了 load_local_config(), 但项目里从未调用它,
   导致文档承诺的"创建 config.local.yaml 即自动生效"实际不成立。
   例如 fallback_to_mock: false 写了也没用, 真实采集失败后照样回退 Mock。
2. crawl.real_crawl_timeout 在 config 与 doc/09-配置参考.md 中都有,
   但代码里从未使用 —— 平台风控导致请求长时间挂起时, 单个平台会拖垮整次采集。
3. 真实爬虫普遍拿不到销量与店铺评分 (sales=-1 / shop_rating=-1),
   而 compute_recommendations 要求三个维度全部有效才纳入归一化,
   导致真实数据的性价比得分全部为 0.0, 推荐退化为按原始顺序排序。
   Mock 数据有销量/评分, 所以只有 Mock 场景能看出问题。

修复: config 自动加载 + 超时熔断 + 缺失维度按可用权重归一化。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from config import get_config
from core.compare import compute_recommendations
from core.models import Product
from scrapers.base import BaseScraper


# ---------------------------------------------------------------------------
# 1. config.local.yaml 自动加载
# ---------------------------------------------------------------------------
class TestLocalConfigAutoLoad:
    """config.local.yaml 应自动生效, 无需显式调用 load_local_config()"""

    def test_local_config_applied_without_explicit_load(self, tmp_path, monkeypatch):
        cfg_path = tmp_path / "config.local.yaml"
        cfg_path.write_text(
            "crawl:\n  limit_per_platform: 7\n  request_timeout: 9\n  fallback_to_mock: false\nrecommend_top_n: 3\n",
            encoding="utf-8",
        )

        import config as config_mod

        # 重置单例状态, 模拟首次启动
        monkeypatch.setattr(config_mod, "_config", config_mod.AppConfig())
        monkeypatch.setattr(config_mod, "_loaded_paths", set())
        monkeypatch.setattr(config_mod, "PROJECT_ROOT", tmp_path)

        cfg = config_mod.get_config()
        assert cfg.crawl.limit_per_platform == 7
        assert cfg.crawl.request_timeout == 9
        assert cfg.crawl.fallback_to_mock is False
        assert cfg.recommend_top_n == 3

    def test_load_local_config_is_idempotent(self, tmp_path, monkeypatch):
        """重复调用不应重复加载或递归"""
        cfg_path = tmp_path / "config.local.yaml"
        cfg_path.write_text("crawl:\n  limit_per_platform: 5\n", encoding="utf-8")

        import config as config_mod

        monkeypatch.setattr(config_mod, "_config", config_mod.AppConfig())
        monkeypatch.setattr(config_mod, "_loaded_paths", set())
        monkeypatch.setattr(config_mod, "PROJECT_ROOT", tmp_path)

        config_mod.get_config()
        first = config_mod.get_config().crawl.limit_per_platform
        second = config_mod.get_config().crawl.limit_per_platform
        assert first == second == 5

    def test_string_value_coerced_to_declared_type(self, tmp_path, monkeypatch):
        """YAML 里写成字符串的值应按默认值类型转换, 避免后续比较抛 TypeError"""
        cfg_path = tmp_path / "config.local.yaml"
        cfg_path.write_text(
            'crawl:\n  request_timeout: "12"\n  request_delay_min: "1.5"\n',
            encoding="utf-8",
        )

        import config as config_mod

        monkeypatch.setattr(config_mod, "_config", config_mod.AppConfig())
        monkeypatch.setattr(config_mod, "_loaded_paths", set())
        monkeypatch.setattr(config_mod, "PROJECT_ROOT", tmp_path)

        cfg = config_mod.get_config()
        assert isinstance(cfg.crawl.request_timeout, int)
        assert cfg.crawl.request_timeout == 12
        assert isinstance(cfg.crawl.request_delay_min, float)
        assert cfg.crawl.request_delay_min == 1.5

    def test_broken_config_does_not_crash(self, tmp_path, monkeypatch):
        """配置文件损坏时不应导致程序无法启动"""
        cfg_path = tmp_path / "config.local.yaml"
        cfg_path.write_text("crawl: [this is: not: a mapping\n", encoding="utf-8")

        import config as config_mod

        monkeypatch.setattr(config_mod, "_config", config_mod.AppConfig())
        monkeypatch.setattr(config_mod, "_loaded_paths", set())
        monkeypatch.setattr(config_mod, "PROJECT_ROOT", tmp_path)

        cfg = config_mod.get_config()
        assert cfg.crawl.limit_per_platform == config_mod.CrawlConfig().limit_per_platform


# ---------------------------------------------------------------------------
# 2. real_crawl_timeout 真实生效
# ---------------------------------------------------------------------------
class _SlowScraper(BaseScraper):
    """模拟平台风控: 真实爬取长时间挂起"""

    platform = "suning"
    platform_name = "苏宁易购"

    def _do_search(self, keyword, limit):
        time.sleep(10)
        return []


class TestRealCrawlTimeout:
    """real_crawl_timeout 应真实限制单平台爬取时长"""

    def test_timeout_marks_error_and_skips_mock(self, monkeypatch):
        cfg = get_config()
        old_timeout = cfg.crawl.real_crawl_timeout
        old_fallback = cfg.crawl.fallback_to_mock
        cfg.crawl.real_crawl_timeout = 1
        cfg.crawl.fallback_to_mock = False
        try:
            scraper = _SlowScraper()
            start = time.time()
            result = scraper.search("耳机", limit=3)
            elapsed = time.time() - start

            assert result.error == "real_crawl_timeout"
            assert result.products == []
            assert result.used_mock is False
            assert elapsed < 8, f"应在超时后立即返回, 实际耗时 {elapsed:.1f}s"
        finally:
            cfg.crawl.real_crawl_timeout = old_timeout
            cfg.crawl.fallback_to_mock = old_fallback

    def test_timeout_falls_back_to_mock_when_enabled(self, monkeypatch):
        """fallback_to_mock=true 时超时仍回退 Mock, 但必须标记超时原因"""
        cfg = get_config()
        old_timeout = cfg.crawl.real_crawl_timeout
        old_fallback = cfg.crawl.fallback_to_mock
        cfg.crawl.real_crawl_timeout = 1
        cfg.crawl.fallback_to_mock = True
        try:
            result = _SlowScraper().search("耳机", limit=3)
            assert result.error == "real_crawl_timeout"
            assert result.used_mock is True
            assert len(result.products) == 3
        finally:
            cfg.crawl.real_crawl_timeout = old_timeout
            cfg.crawl.fallback_to_mock = old_fallback


# ---------------------------------------------------------------------------
# 3. 真实数据下性价比推荐不应全为 0 分
# ---------------------------------------------------------------------------
class TestRecommendationWithMissingDimensions:
    """真实爬虫数据缺少销量/评分时, 推荐得分不应全为 0"""

    def _real_product(self, title, price, platform="suning"):
        # 真实爬虫典型形态: 有价格, 无销量, 无店铺评分
        return Product(platform=platform, title=title, price=price, sales=-1, shop_rating=-1.0, url=f"http://x/{title}")

    def test_scores_not_all_zero(self):
        products = [self._real_product(f"真实{i}", 100.0 + i * 100) for i in range(5)]
        recs = compute_recommendations(products, top_n=5)
        assert len(recs) == 5
        assert any(r.score > 0 for r in recs), "真实数据推荐得分不应全部为 0"

    def test_cheapest_ranks_first(self):
        products = [self._real_product(f"真实{i}", 100.0 + i * 100) for i in range(5)]
        recs = compute_recommendations(products, top_n=5)
        assert recs[0].product.price == 100.0
        assert recs[0].score > recs[-1].score

    def test_scores_within_0_100(self):
        products = [self._real_product(f"真实{i}", 100.0 + i * 100) for i in range(5)]
        recs = compute_recommendations(products, top_n=5)
        assert all(0 <= r.score <= 100 for r in recs)

    def test_mock_like_data_keeps_original_weighting(self):
        """销量/评分齐全且有区分度时, 得分口径与修复前的三维加权一致"""
        products = [
            Product(
                platform="jd",
                title=f"Mock{i}",
                price=100.0 + i * 100,
                sales=100 + i,
                shop_rating=4.0 + i * 0.1,
                url=f"http://m/{i}",
            )
            for i in range(5)
        ]
        recs = compute_recommendations(products, top_n=5)
        # 价格逆序 [1,0.75,0.5,0.25,0] / 销量正序 [0,0.25,0.5,0.75,1] / 评分正序同销量
        # 最便宜的 Mock0 得分最低 (价格最低但销量/评分也最低), Mock4 最高
        assert [r.score for r in recs] == [55.0, 52.5, 50.0, 47.5, 45.0]
        assert recs[0].product.title == "Mock4"

    def test_flat_dimension_is_skipped_not_zeroed(self):
        """某维度所有值相同 (无区分度) 时该维度不参与打分, 而不是把全体归一化成 0 拖低得分

        修复前: normalize([4.5]*5) 恒为 0 -> 评分维度给所有商品贡献 0 分,
                得分被整体压低 (45.0/41.25/...)。
        修复后: 该维度无区分度 -> 权重按剩余维度重新归一化, 得分不再被拖低。
        """
        products = [
            Product(
                platform="jd",
                title=f"Mock{i}",
                price=100.0 + i * 100,
                sales=100 + i,
                shop_rating=4.5,
                url=f"http://m/{i}",
            )
            for i in range(5)
        ]
        recs = compute_recommendations(products, top_n=5)
        # 评分维度无区分度被跳过 -> 只剩价格(0.6) + 销量(0.4)
        # Mock0: 价格 1.0*0.6 + 销量 0.0*0.4 = 0.6 -> 60.0
        # Mock4: 价格 0.0*0.6 + 销量 1.0*0.4 = 0.4 -> 40.0
        assert [r.score for r in recs] == [60.0, 55.0, 50.0, 45.0, 40.0]

    def test_partial_dimensions_use_available_weights(self):
        """多数商品有销量时, 销量维度参与打分; 少数缺失的商品用中性值填充而非被判最差"""
        products = [
            Product(platform="jd", title="有销量低", price=100.0, sales=10, shop_rating=-1.0, url="http://x/1"),
            Product(platform="jd", title="有销量高", price=200.0, sales=1000, shop_rating=-1.0, url="http://x/2"),
            Product(platform="jd", title="有销量中", price=300.0, sales=500, shop_rating=-1.0, url="http://x/3"),
            Product(platform="jd", title="无销量", price=400.0, sales=-1, shop_rating=-1.0, url="http://x/4"),
        ]
        recs = compute_recommendations(products, top_n=4)
        assert len(recs) == 4
        by_title = {r.product.title: r.score for r in recs}
        # 所有商品都应有非零得分 (缺失维度不应把商品压到 0 分)
        assert all(s > 0 for s in by_title.values())
        # 销量维度确实参与了区分: 有销量高的商品不应与销量低的商品同分
        assert by_title["有销量高"] != by_title["有销量低"]
        # 价格维度仍主导: 最低价商品得分应高于最高价商品
        assert by_title["有销量低"] > by_title["无销量"]

    def test_dimension_skipped_when_single_sample(self):
        """销量只有 1 个有效样本时无区分度, 该维度不参与打分 (不应把唯一有数据的商品判为最差)"""
        products = [
            Product(platform="jd", title="有销量", price=100.0, sales=1000, shop_rating=-1.0, url="http://x/1"),
            Product(platform="jd", title="无销量1", price=200.0, sales=-1, shop_rating=-1.0, url="http://x/2"),
            Product(platform="jd", title="无销量2", price=300.0, sales=-1, shop_rating=-1.0, url="http://x/3"),
        ]
        recs = compute_recommendations(products, top_n=3)
        by_title = {r.product.title: r.score for r in recs}
        # 销量维度只有 1 个样本 -> 无区分度 -> 跳过, 得分完全由价格决定
        assert by_title["有销量"] == 100.0
        assert by_title["无销量1"] == 50.0
        assert by_title["无销量2"] == 0.0

    def test_invalid_price_product_still_included_with_zero(self):
        """无效价格商品保持原有行为: 得 0 分但不被丢弃"""
        products = [
            Product(platform="jd", title="有效", price=100.0, sales=-1, shop_rating=-1.0, url="http://x/1"),
            Product(platform="jd", title="无效", price=-1.0, sales=-1, shop_rating=-1.0, url="http://x/2"),
        ]
        recs = compute_recommendations(products, top_n=5)
        assert len(recs) == 2
        by_title = {r.product.title: r.score for r in recs}
        assert by_title["有效"] > 0
        assert by_title["无效"] == 0.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
