"""全栈审查回归测试: 优惠候选核算、价格元素口径、文案容错与可见性。

覆盖以下已复现并修复的问题:
- 附属候选 ("另有: ...") 未做门槛/重复核算, 且主优惠对象被原地改写;
- 价格元素判定与爬虫实际取价元素不一致, 导致 already_applied 误判;
- 货币符号与金额间带空格时优惠文案匹配失败;
- 原生 hidden 属性 / 隐藏卡片根节点仍参与优惠提取;
- 小数门槛下重复规则次数被浮点 // 少算;
- 示例数据生成器与 Web API 的双口径字段契约不一致。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from bs4 import BeautifulSoup

from core.dedup import _eligible_candidates, apply_final_price, parse_price
from core.models import Product, Promotion
from scrapers.jd import JDScraper
from scrapers.promo import extract_promotion
from scrapers.taobao import TaobaoScraper
from tools.gen_sample import generate


def _soup(html: str):
    return BeautifulSoup(html, "html.parser")


# ---------------------------------------------------------------------------
# 候选核算
# ---------------------------------------------------------------------------
def test_secondary_candidates_must_pass_threshold():
    """150 元商品的 '满300减50' + '满200减40' 均不达门槛, 应降级为 N/A。"""
    p = Product(
        platform="jd",
        title="t",
        price=150.0,
        coupon=Promotion(
            type="full_reduction",
            name="满300减50",
            discount=50.0,
            source="page",
            detail="满300减50 | 另有: 满200减40",
            min_spend=300.0,
        ),
    )
    assert _eligible_candidates(p) == []
    apply_final_price(p)
    assert p.final_price == -1.0
    assert p.coupon.discount == 50.0  # 核算不得改写商品上展示的原始优惠


def test_secondary_repeat_rule_is_multiplied():
    """附属的 '每100减5' 在 250 元商品上应核算为 2 次减免 (10 元)。"""
    p = Product(
        platform="jd",
        title="t",
        price=250.0,
        coupon=Promotion(
            type="full_reduction",
            name="满300减50",
            discount=50.0,
            source="page",
            detail="满300减50 | 另有: 每100减5",
            min_spend=300.0,
        ),
    )
    apply_final_price(p)
    assert p.final_price == 240.0
    assert p.coupon.discount == 50.0


def test_decimal_min_spend_repeat_count():
    """浮点 // 会把 1.0/0.1 算成 9 次, 应用除法 + 容差得到 10 次。"""
    p = Product(
        platform="jd",
        title="t",
        price=1.0,
        coupon=Promotion(
            type="full_reduction",
            name="每0.1减0.05",
            discount=0.05,
            source="page",
            detail="每0.1减0.05",
            min_spend=0.1,
            repeat=True,
        ),
    )
    apply_final_price(p)
    assert round(p.final_price, 4) == 0.5

    # 评审评论中的具体金额: 299.7 / 99.9 应算 3 次, 而非浮点 // 得到的 2 次
    q = Product(
        platform="jd",
        title="t",
        price=299.7,
        coupon=Promotion(
            type="full_reduction",
            name="每99.9减1",
            discount=1.0,
            source="page",
            detail="每99.9减1",
            min_spend=99.9,
            repeat=True,
        ),
    )
    apply_final_price(q)
    assert round(q.final_price, 4) == 296.7


# ---------------------------------------------------------------------------
# 价格元素口径
# ---------------------------------------------------------------------------
def test_actual_price_element_prevents_wrong_already_applied():
    """.price=100 与 .p-price=券后90 同时存在时, 爬虫取 100; 20 元券应算出 80。"""
    card = _soup(
        "<div class='item'><span class='price'>100</span>"
        "<span class='p-price'>券后90</span><span>优惠券20元</span></div>"
    )
    price_el = card.select_one(".price, .item-price, .p-price, [class*=price]")
    assert parse_price(price_el.get_text(strip=True)) == 100.0
    promo = extract_promotion(card, price_el)
    assert promo is not None
    assert "already_applied" not in promo.detail
    p = Product(platform="taobao", title="t", price=100.0, coupon=promo)
    apply_final_price(p)
    assert p.final_price == 80.0


def test_taobao_parser_passes_its_price_element():
    """淘宝爬虫 HTML 解析链路端到端: 挂牌 100 + 20 元券 → 到手价 80。"""
    html = (
        "<html><body><div class='item'>"
        "<span class='title'>测试蓝牙耳机</span>"
        "<span class='price'>100</span><span class='p-price'>券后90</span>"
        "<span>优惠券20元</span><a href='//item.taobao.com/item.htm?id=123'>链接</a>"
        "</div></body></html>"
    )
    products = TaobaoScraper()._parse_mobile_h5(html, "蓝牙耳机", 10)
    assert len(products) == 1
    p = products[0]
    assert p.price == 100.0
    assert p.coupon is not None and p.coupon.discount == 20.0
    apply_final_price(p)
    assert p.final_price == 80.0


def test_jd_pc_parent_coupon_label_belongs_to_another_amount():
    """父容器里 "券后90" 属于另一个金额, 取价 100 时不应判为 already_applied。"""
    html = (
        "<html><head><meta charset='utf-8'><title>京东 PC 搜索</title></head><body>"
        "<li class='gl-item'>"
        "<div class='p-name'><em>测试商品标题很长很长</em></div>"
        "<div class='p-price'>100 券后90 <i>100</i></div><span>优惠券20元</span>"
        "</li>" + "<div class='placeholder'>" + "x" * 240 + "</div>" + "</body></html>"
    )
    products = JDScraper()._parse_pc(html, "蓝牙耳机", 10)
    assert len(products) == 1
    p = products[0]
    assert p.price == 100.0
    assert "already_applied" not in (p.coupon.detail if p.coupon else "")
    apply_final_price(p)
    assert p.final_price == 80.0  # 20 元券优于券后提示 90


def test_jd_price_element_after_coupon_no_double_subtract():
    """京东价格元素本身是 '券后80' 时, 20 元券不应二次减免。"""
    html = (
        "<html><head><meta charset='utf-8'><title>京东搜索</title></head><body>"
        "<li class='search_item'>"
        "<div class='search_p_title'><a href='//item.m.jd.com/product/456.html'>测试商品标题</a></div>"
        "<em class='search_price'>券后80.00</em><span>优惠券20元</span>"
        "</li>" + "<div class='placeholder'>" + "x" * 240 + "</div>" + "</body></html>"
    )
    products = JDScraper()._parse_mobile_h5(html, "蓝牙耳机", 10)
    assert len(products) == 1
    p = products[0]
    apply_final_price(p)
    assert p.final_price == 80.0


# ---------------------------------------------------------------------------
# 文案容错
# ---------------------------------------------------------------------------
def test_voucher_amount_with_spaces_after_currency_symbol():
    card = _soup("<div class='item'><span>优惠券 ￥ 10元</span></div>")
    promo = extract_promotion(card)
    assert promo is not None
    assert promo.discount == 10.0


def test_secondary_voucher_amount_with_spaced_currency_symbol():
    """清洗层解析 '另有' 附属文案时同样要容忍符号后的空格。"""
    p = Product(
        platform="jd",
        title="t",
        price=100.0,
        coupon=Promotion(
            type="full_reduction",
            name="满300减90",
            discount=90.0,
            source="page",
            detail="满300减90 | 另有: 优惠券 ￥ 10元",
            min_spend=300.0,
        ),
    )
    apply_final_price(p)
    assert p.final_price == 90.0


def test_native_hidden_attribute_is_ignored():
    card = _soup("<div class='item'><span>100</span><span hidden>优惠券50元</span><span>优惠券5元</span></div>")
    promo = extract_promotion(card)
    assert promo is not None
    assert promo.discount == 5.0


def test_hidden_card_root_returns_no_promotion():
    """直接把隐藏卡片作为根节点传入, 才能覆盖 _clean_text 的根可见性检查。"""
    card = _soup("<div class='item' hidden>优惠券50元</div>").select_one("div.item")
    assert card is not None and card.has_attr("hidden")
    assert extract_promotion(card) is None


def test_jd_pc_parser_keeps_after_coupon_label_on_parent():
    """京东 PC 卡片: 价格数字在 <i>, '券后' 标签在 .p-price 容器上, 不应二次减券。"""
    html = (
        "<html><head><meta charset='utf-8'><title>京东 PC 搜索</title></head><body>"
        "<li class='gl-item'>"
        "<div class='p-name'><em>测试商品标题很长很长</em></div>"
        "<div class='p-price'>券后 <i>80</i></div><span>优惠券20元</span>"
        "</li>" + "<div class='placeholder'>" + "x" * 240 + "</div>" + "</body></html>"
    )
    products = JDScraper()._parse_pc(html, "蓝牙耳机", 10)
    assert len(products) == 1
    p = products[0]
    assert p.price == 80.0
    assert p.coupon is not None and p.coupon.discount == 20.0
    apply_final_price(p)
    assert p.final_price == 80.0


# ---------------------------------------------------------------------------
# 示例数据契约
# ---------------------------------------------------------------------------
def test_sample_result_exposes_dual_price_fields():
    result = generate()
    assert "cheapest_final" in result
    assert "most_expensive_final" in result
    assert "final_price_gap" in result
    assert "final_price_gap_ratio" in result
    assert all("avg_final_price" in s for s in result["platform_stats"])
    assert all("coupon" in p and "final_price" in p for p in result["products"])


def test_api_sample_serves_dual_price_fields():
    """/api/sample 直接读 checked-in sample_result.json, 需确认它已被刷新。"""
    import asyncio

    from main import api_sample

    served = asyncio.run(api_sample())
    assert isinstance(served, dict) and "error" not in served
    result = served["result"]
    assert "cheapest_final" in result
    assert "final_price_gap" in result
    assert all("avg_final_price" in s for s in result["platform_stats"])
    assert all("coupon" in p and "final_price" in p for p in result["products"])
