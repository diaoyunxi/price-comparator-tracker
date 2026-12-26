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
from bs4 import BeautifulSoup

from core.compare import (
    build_compare_table,
    cheapest_vs_most_expensive,
    platform_stats,
)
from core.dedup import apply_final_price
from core.models import Product, Promotion
from scrapers.promo import extract_promotion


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
        assert abs(p.coupon_rate - 1.0) < 1e-3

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
        """多个优惠命中时取 discount 最大的, 且非最大优惠也并入 detail"""
        card = self._soup("<div class='item'><span>满100减10</span><span>满200减50</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.discount == 50.0
        # 较小的券并入 detail (需要明确断言非获胜者也在 detail 中)
        assert "满100减10" in result.detail, f"满100减10 should be in detail, got: {result.detail}"
        assert "满200减50" in result.detail, f"满200减50 should be in detail, got: {result.detail}"

    def test_empty_card(self):
        result = extract_promotion(None)
        assert result is None

    def test_empty_text(self):
        card = self._soup("<div></div>")
        result = extract_promotion(card)
        assert result is None

    def test_hidden_coupon_ignored(self):
        """显式隐藏的优惠文案 (display:none / hidden class) 不参与提取"""
        card = self._soup(
            "<div class='item'><span class='price'>100</span>"
            "<span style='display:none'>优惠券50元</span>"
            "<span>优惠券10元</span></div>"
        )
        result = extract_promotion(card)
        assert result is not None
        assert result.discount == 10.0  # 可见的 10 元券胜出, 隐藏的 50 元被排除

    def test_hidden_class_coupon_ignored(self):
        card = self._soup(
            "<div class='item'><span>100</span>"
            "<span class='hidden'>红包30元</span>"
            "<span>京券5元</span></div>"
        )
        result = extract_promotion(card)
        assert result is not None
        assert result.discount == 5.0

    def test_script_and_comment_text_ignored(self):
        """script 内容与 HTML 注释中的优惠文案不渲染, 不应参与提取"""
        card = self._soup(
            "<div class='item'><span>100</span>"
            "<script>var offer = '优惠券50元';</script>"
            "<!-- 优惠券50元 -->"
            "<span>优惠券5元</span></div>"
        )
        result = extract_promotion(card)
        assert result is not None
        assert result.discount == 5.0

    def test_nested_spans_no_duplicate_text(self):
        """嵌套 span 分片拼出的文案 ('满' '300' '减' '40') 应能正常匹配, 且不重复"""
        card = self._soup("<div class='item'><span>满</span><span>300</span><span>减</span><span>40</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.type == "full_reduction"
        assert result.discount == 40.0
        assert result.min_spend == 300.0

    def test_repeat_rule_flag(self):
        """'每X减Y' / '跨店每X减Y' 带 repeat 标记, '满X减Y' 不带"""
        card = self._soup("<div class='item'><span>跨店每300减40元</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert result.repeat is True
        card2 = self._soup("<div class='item'><span>满300减40</span></div>")
        result2 = extract_promotion(card2)
        assert result2 is not None
        assert result2.repeat is False

    def test_after_coupon_hint_candidate(self):
        """'券后X' 已知到手价: 提取 final_hint 候选 (discount=0), 供下游推算"""
        card = self._soup("<div class='item'><span>百亿补贴</span><span>券后80</span></div>")
        result = extract_promotion(card)
        assert result is not None
        assert "final_hint=80" in result.detail
        assert result.discount == 0.0

    def test_subsidy_hint_combined_with_coupon_end_to_end(self):
        """评审场景: 100 元卡片 '百亿补贴 券后90 优惠券20元' → 到手价应为 80 (券结果优于 hint)"""
        card = self._soup(
            "<div class='item'><span>百亿补贴</span><span>券后90</span><span>优惠券20元</span></div>"
        )
        promo = extract_promotion(card)
        assert promo is not None
        assert promo.discount == 20.0  # 主优惠为 20 元券
        p = Product(platform="jd", title="t", price=100.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 80.0

    def test_price_element_shows_after_coupon_no_double_subtract(self):
        """评审场景 5055602623: 价格元素本身显示 '券后80.00' (已折价), 卡片另有 '优惠券20元'。
        该 20 元券已计入 80, 不应再二次减免 → final_price 应为 80 而非 60。"""
        from core.dedup import parse_price

        card = self._soup(
            "<div class='item'><span class='price'>券后80.00</span><span>优惠券20元</span></div>"
        )
        price = parse_price(card.select_one(".price").get_text())
        assert price == 80.0
        promo = extract_promotion(card)
        assert promo is not None
        assert "already_applied" in promo.detail, f"应标记已计入: {promo.detail}"
        p = Product(platform="taobao", title="t", price=price, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 80.0

    def test_genuine_listing_price_with_coupon_still_subtracts(self):
        """对照: 真挂牌价 100 + 优惠券20元 (无券后元素) → 80, 二次减免仍生效"""
        from core.dedup import parse_price

        card = self._soup(
            "<div class='item'><span class='price'>100.00</span><span>优惠券20元</span></div>"
        )
        price = parse_price(card.select_one(".price").get_text())
        assert price == 100.0
        promo = extract_promotion(card)
        assert promo is not None
        p = Product(platform="taobao", title="t", price=price, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 80.0


# ---------------------------------------------------------------------------
# apply_final_price 候选选择 (CodeRabbit/Greptile 评审场景)
# ---------------------------------------------------------------------------
class TestApplyFinalPriceCandidates:
    """门槛/重复/hint/候选选择测试"""

    def test_hint_and_coupon_take_better(self):
        """卡片 '百亿补贴 券后90 优惠券20元' (price=100): 券结果 80 优于 hint 90, 到手价应为 80"""
        promo = Promotion(
            type="coupon",
            name="优惠券20元",
            discount=20.0,
            source="page",
            detail="优惠券20元 | 另有: final_hint=90.0",
        )
        p = Product(platform="jd", title="t", price=100.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 80.0

    def test_hint_only_no_coupon(self):
        """无减免候选, 仅已知到手价 hint: 直接取 hint"""
        promo = Promotion(
            type="other",
            name="券后80",
            discount=0.0,
            source="page",
            detail="final_hint=80.0",
        )
        p = Product(platform="jd", title="t", price=100.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 80.0

    def test_threshold_not_met_falls_back_to_other_coupon(self):
        """price=150, '满100减10' 与 '满200减50': 50 元门槛不达, 用 10 元满减, 到手价 140"""
        promo = Promotion(
            type="full_reduction",
            name="满200减50",
            discount=50.0,
            source="page",
            detail="满200减50 | 另有: 满100减10",
            min_spend=200.0,
        )
        p = Product(platform="jd", title="t", price=150.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 140.0

    def test_threshold_not_met_no_fallback(self):
        """price=100, '满300减40' 且无其他候选: 门槛不达, 降级 N/A"""
        promo = Promotion(
            type="full_reduction",
            name="满300减40",
            discount=40.0,
            source="page",
            min_spend=300.0,
        )
        p = Product(platform="jd", title="t", price=100.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == -1.0

    def test_repeat_rule_multiplies(self):
        """'跨店每300减40' (price=600): 减免 = 2 * 40 = 80, 到手价 520"""
        promo = Promotion(
            type="full_reduction",
            name="跨店每300减40元",
            discount=40.0,
            source="page",
            min_spend=300.0,
            repeat=True,
        )
        p = Product(platform="jd", title="t", price=600.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 520.0

    def test_single_reduction_not_multiplied(self):
        """'满300减40' (price=600, 非重复): 只减一次, 到手价 560"""
        promo = Promotion(
            type="full_reduction",
            name="满300减40",
            discount=40.0,
            source="page",
            min_spend=300.0,
        )
        p = Product(platform="jd", title="t", price=600.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 560.0

    def test_bigger_reduction_ineligible_uses_eligible(self):
        """price=100, '满300减40' + '优惠券10元': 满减门槛不达, 用 10 元券, 到手价 90"""
        promo = Promotion(
            type="full_reduction",
            name="满300减40",
            discount=40.0,
            source="page",
            detail="满300减40 | 另有: 优惠券10元",
            min_spend=300.0,
        )
        p = Product(platform="jd", title="t", price=100.0, coupon=promo)
        apply_final_price(p)
        assert p.final_price == 90.0


# ---------------------------------------------------------------------------
# 去重: 同挂牌价不同优惠保留 (Issue 5055575195 / 5055602584)
# ---------------------------------------------------------------------------
class TestCleanDedupFinalPrice:
    """clean_products 去重测试"""

    def _p(self, platform, title, price, coupon):
        return Product(platform=platform, title=title, price=price, url="http://x", coupon=coupon)

    def test_same_price_different_coupons_kept(self):
        """同平台同标题同挂牌价, 不同优惠 → 不同到手价, 都应保留"""
        from core.dedup import clean_products

        p1 = self._p("jd", "A", 100.0, Promotion(type="coupon", name="券10", discount=10.0, source="page"))
        p2 = self._p("jd", "A", 100.0, Promotion(type="coupon", name="券30", discount=30.0, source="page"))
        out, stats = clean_products([p1, p2])
        assert stats["duplicates"] == 0
        assert len(out) == 2
        finals = sorted(x.final_price for x in out if x.final_price > 0)
        assert finals == [70.0, 90.0]

    def test_identical_offers_deduped(self):
        """完全相同的优惠 (同挂牌价+同券) 仍按原规则去重"""
        from core.dedup import clean_products

        p1 = self._p("jd", "A", 100.0, Promotion(type="coupon", name="券", discount=10.0, source="page"))
        p2 = self._p("jd", "A", 100.0, Promotion(type="coupon", name="券", discount=10.0, source="page"))
        out, stats = clean_products([p1, p2])
        assert stats["duplicates"] == 1
        assert len(out) == 1


# ---------------------------------------------------------------------------
# mock 满减一致性 (Issue 5055575205 / 5055602590 / 5055850544 / 5055850553)
# ---------------------------------------------------------------------------
class TestMockCouponConsistency:
    """模拟优惠券 name 与 discount 一致、门槛 floor、精度一致"""

    def test_full_reduction_qualifies_at_price(self):
        """mock 满减门槛为 floor(price), 在商品价格处必达门槛, 到手价可计算"""
        import random

        from scrapers.mock import _gen_coupon_mock_with_rng

        seen_full = 0
        for seed in range(50):
            rng = random.Random(seed)  # noqa: S311 - 固定种子测试, 非密码学用途
            price = 99.6
            for _ in range(20):
                promo = _gen_coupon_mock_with_rng(rng, price)
                if promo is not None and promo.type == "full_reduction":
                    seen_full += 1
                    assert promo.min_spend <= price, (
                        f"门槛 {promo.min_spend} 必须 ≤ 价格 {price} (floor), 否则到手价为 N/A"
                    )
                    # name 中的减免数字与 discount 一致 (两位小数精度)
                    assert f"减{promo.discount:.2f}" in promo.name, (
                        f"name {promo.name} 与 discount {promo.discount} 不符"
                    )
                    p = Product(platform="mock", title="t", price=price, coupon=promo)
                    apply_final_price(p)
                    assert p.final_price > 0, "floor 门槛下到手价不应降级 N/A"
        assert seen_full > 0, "50 个种子未能生成满减 mock, 断言无效"

    def test_discount_rate_matches_5_15_percent(self):
        """mock 券减免 = 5%~15% of price (不再是固定 5~15 元)"""
        import random

        from scrapers.mock import _gen_coupon_mock_with_rng

        rng = random.Random(42)  # noqa: S311 - 固定种子测试, 非密码学用途
        price = 500.0
        for _ in range(200):
            promo = _gen_coupon_mock_with_rng(rng, price)
            if promo is not None:
                rate = promo.discount / price
                assert 0.05 <= rate <= 0.15 + 1e-9, f"减免率 {rate:.4f} 超出 5%~15%: {promo.name}"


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
