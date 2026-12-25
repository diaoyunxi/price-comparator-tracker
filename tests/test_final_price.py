"""
Issue #180: 到手价功能测试

覆盖:
- Promotion 数据类序列化/反序列化
- apply_final_price 计算与降级逻辑
- extract_promotion 文案匹配
- 双口径价差计算
- platform_stats 到手价字段
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from core.models import Product, Promotion
from core.dedup import apply_final_price
from core.compare import (
    cheapest_vs_most_expensive,
    platform_stats,
    build_compare_table,
)
from scrapers.promo import extract_promotion
from bs4 import BeautifulSoup


# ---------------------------------------------------------------------------
# Promotion 数据类
# ---------------------------------------------------------------------------
class TestPromotion:
    """Promotion 测试"""

    def test_default(self):
        p = Promotion()
        assert p.type == ""
        assert p.name == ""
        assert p.discount == 0.0
        assert p.source == ""
        assert p.detail == ""

    def test_full(self):
        p = Promotion(
            type="full_reduction",
            name="满300减40",
            discount=40.0,
            source="page",
            detail="满300减40",
        )
        assert p.discount == 40.0
        d = p.to_dict() if hasattr(p, "to_dict") else None
        # 验证 dataclass 基本行为
        assert p.type == "full_reduction"

    def test_product_with_promotion(self):
        promo = Promotion(type="coupon", name="平台券", discount=10.0, source="page")
        p = Product(platform="jd", title="test", price=100.0, coupon=promo)
        assert p.coupon is promo
        assert p.final_price == -1.0  # 未 apply_final_price 前
        assert p.coupon_rate == 0.0

    def test_product_serialization_with_coupon(self):
        promo = Promotion(type="coupon", name="平台券", discount=10.0, source="page")
        p = Product(platform="jd", title="test", price=100.0, coupon=promo, final_price=90.0, coupon_rate=0.1)
        d = p.to_dict()
        assert d["coupon"]["name"] == "平台券"
        assert d["coupon"]["discount"] == 10.0
        assert d["final_price"] == 90.0
        p2 = Product.from_dict(d)
        assert p2.coupon is not None
        assert p2.coupon.name == "平台券"
        assert p2.final_price == 90.0

    def test_product_serialization_without_coupon(self):
        p = Product(platform="jd", title="test", price=100.0)
        d = p.to_dict()
        assert d["coupon"] is None
        p2 = Product.from_dict(d)
        assert p2.coupon is None
        assert p2.final_price == -1.0

    def test_backward_compat_from_dict_missing_fields(self):
        """旧 JSON 缺 coupon/final_price 字段时应降级"""
        d = {"platform": "jd", "title": "old", "price": 50.0, "url": "http://x"}
        p = Product.from_dict(d)
        assert p.coupon is None
        assert p.final_price == -1.0
        assert p.coupon_rate == 0.0


# ---------------------------------------------------------------------------
# apply_final_price
# ---------------------------------------------------------------------------
class TestApplyFinalPrice:
    """apply_final_price 测试"""

    def test_with_coupon(self):
        promo = Promotion(type="coupon", name="券", discount=20.0)
        p = Product(platform="jd", title="t", price=100.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 80.0
        assert abs(p.coupon_rate - 0.2) < 1e-6

    def test_without_coupon(self):
        p = Product(platform="jd", title="t", price=100.0)
        apply_final_price(p)
        assert p.final_price == -1.0
        assert p.coupon_rate == 0.0

    def test_coupon_zero_discount(self):
        promo = Promotion(type="coupon", name="券", discount=0.0)
        p = Product(platform="jd", title="t", price=100.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == -1.0

    def test_price_less_than_discount(self):
        """减免金额大于挂牌价时, 到手价最低 0.01"""
        promo = Promotion(type="coupon", name="大额券", discount=200.0)
        p = Product(platform="jd", title="t", price=100.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 0.01
        assert p.coupon_rate == 1.0

    def test_invalid_price_with_coupon(self):
        promo = Promotion(type="coupon", name="券", discount=10.0)
        p = Product(platform="jd", title="t", price=-1.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == -1.0
        assert p.coupon_rate == 0.0


# ---------------------------------------------------------------------------
# extract_promotion
# ---------------------------------------------------------------------------
class TestExtractPromotion:
    """extract_promotion 测试"""

    def _soup(self, html: str):
        return BeautifulSoup(html, "html.parser")

    def test_no_promotion(self):
        card = self._soup("<div class='item'><span class='title'>商品</span><span class='price'>99.00</span></div>")
        result = extract_promotion(card)
        assert result is None

    def test_full_reduction(self):
        card = self._soup("<div class='item'><span>满300减40</span><span>99.00</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.type == "full_reduction"
        assert result.discount == 40.0
        assert "满300减40" in result.name

    def test_full_reduction_with_yuan(self):
        card = self._soup("<div class='item'><span>跨店每300减40元</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.discount == 40.0

    def test_voucher_amount(self):
        card = self._soup("<div class='item'><span>京券10元</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.discount == 10.0

    def test_red_packet(self):
        card = self._soup("<div class='item'><span>红包5元</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.type == "red_packet"
        assert result.discount == 5.0

    def test_direct_reduction(self):
        card = self._soup("<div class='item'><span>立减15元</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.discount == 15.0

    def test_multiple_takes_max(self):
        """多个优惠命中时取 discount 最大的"""
        card = self._soup("<div class='item'><span>满100减10</span><span>满200减50</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.discount == 50.0
        # 较小的券并入 detail
        assert "满100减10" in result.detail or "满200减50" in result.detail

    def test_empty_card(self):
        result = extract_promotion(None)
        assert result is None

    def test_empty_text(self):
        card = self._soup("<div></div>")
        result = extract_promotion(card)
        assert result is None


# ---------------------------------------------------------------------------
# 双口径价差
# ---------------------------------------------------------------------------
class TestDualPriceRange:
    """cheapest_vs_most_expensive 双口径测试"""

    def test_basic(self):
        p1 = Product(platform="jd", title="A", price=100.0, url="http://x/1")
        p2 = Product(platform="jd", title="B", price=300.0, url="http://x/2")
        info = cheapest_vs_most_expensive([p1, p2])
        assert info["cheapest"].price == 100.0
        assert info["most_expensive"].price == 300.0
        assert info["price_gap"] == 200.0
        # 无到手价数据
        assert info["cheapest_final"] is None
        assert info["most_expensive_final"] is None
        assert info["final_price_gap"] == 0.0

    def test_with_final_price(self):
        promo1 = Promotion(type="coupon", name="券", discount=20.0)
        promo2 = Promotion(type="coupon", name="券", discount=50.0)
        p1 = Product(platform="jd", title="A", price=100.0, url="http://x/1", coupon=promo1, final_price=80.0)
        p2 = Product(platform="jd", title="B", price=300.0, url="http://x/2", coupon=promo2, final_price=250.0)
        info = cheapest_vs_most_expensive([p1, p2])
        # 挂牌价口径
        assert info["cheapest"].price == 100.0
        assert info["most_expensive"].price == 300.0
        # 到手价口径
        assert info["cheapest_final"] is not None
        assert info["cheapest_final"].final_price == 80.0
        assert info["most_expensive_final"].final_price == 250.0
        assert abs(info["final_price_gap"] - 170.0) < 1e-6

    def test_mixed_final_price(self):
        """部分商品有到手价, 部分没有"""
        promo = Promotion(type="coupon", name="券", discount=10.0)
        p1 = Product(platform="jd", title="A", price=100.0, url="http://x/1", coupon=promo, final_price=90.0)
        p2 = Product(platform="jd", title="B", price=200.0, url="http://x/2")  # 无券
        info = cheapest_vs_most_expensive([p1, p2])
        # 到手价口径只统计有 final_price 的商品
        assert info["cheapest_final"] is not None
        assert info["cheapest_final"].final_price == 90.0
        # 只有 1 条有到手价, 最贵=最便宜=同一条
        assert info["most_expensive_final"] is not None
        assert info["most_expensive_final"].final_price == 90.0
        assert info["final_price_gap"] == 0.0

    def test_empty(self):
        info = cheapest_vs_most_expensive([])
        assert info["cheapest"] is None
        assert info["cheapest_final"] is None


# ---------------------------------------------------------------------------
# platform_stats 到手价字段
# ---------------------------------------------------------------------------
class TestPlatformStatsFinalPrice:
    """platform_stats 到手价字段测试"""

    def test_no_final_price(self):
        p1 = Product(platform="jd", title="A", price=100.0, url="http://x/1")
        stats = platform_stats([p1])
        assert stats[0].avg_final_price == -1.0
        assert stats[0].min_final_price == -1.0
        assert stats[0].max_final_price == -1.0

    def test_with_final_price(self):
        promo1 = Promotion(type="coupon", name="券", discount=10.0)
        promo2 = Promotion(type="coupon", name="券", discount=30.0)
        p1 = Product(platform="jd", title="A", price=100.0, url="http://x/1", coupon=promo1, final_price=90.0)
        p2 = Product(platform="jd", title="B", price=200.0, url="http://x/2", coupon=promo2, final_price=170.0)
        stats = platform_stats([p1, p2])
        assert stats[0].avg_final_price == round((90.0 + 170.0) / 2, 2)
        assert stats[0].min_final_price == 90.0
        assert stats[0].max_final_price == 170.0

    def test_mixed(self):
        promo = Promotion(type="coupon", name="券", discount=10.0)
        p1 = Product(platform="jd", title="A", price=100.0, url="http://x/1", coupon=promo, final_price=90.0)
        p2 = Product(platform="jd", title="B", price=200.0, url="http://x/2")  # 无券
        stats = platform_stats([p1, p2])
        # 只有 1 条有 final_price
        assert stats[0].avg_final_price == 90.0
        assert stats[0].min_final_price == 90.0
        assert stats[0].max_final_price == 90.0


# ---------------------------------------------------------------------------
# build_compare_table 新增列
# ---------------------------------------------------------------------------
class TestBuildCompareTableColumns:
    """build_compare_table 测试 (含 coupon/final_price 列)"""

    def test_with_coupon(self):
        promo = Promotion(type="coupon", name="满100减20", discount=20.0)
        p = Product(platform="jd", title="A", price=100.0, url="http://x/1", coupon=promo, final_price=80.0)
        rows = build_compare_table([p])
        assert rows[0]["coupon"] == "满100减20"
        assert rows[0]["final_price"] == 80.0

    def test_without_coupon(self):
        p = Product(platform="jd", title="A", price=100.0, url="http://x/1")
        rows = build_compare_table([p])
        assert rows[0]["coupon"] == ""
        assert rows[0]["final_price"] == -1.0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
