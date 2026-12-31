"""
苏宁易购爬虫单元测试

覆盖:
- datasku 解析 (自营 / 第三方店铺两种形态)
- 价格接口 URL 片段拼装
- 搜索页商品卡片解析 (标题/链接/SKU/图片)
- 价格接口 JSONP 解析与回填
- 页面被拦截 / 结构异常时的健壮性

测试全部使用固定 HTML / JSON 片段, 不发起真实网络请求。
"""

import json
import sys
from pathlib import Path

# 将项目根目录加入 sys.path, 便于直接运行 pytest
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from scrapers.suning import SuningScraper, _price_segment, _split_datasku

# ---------------------------------------------------------------------------
# 测试用固定数据
# ---------------------------------------------------------------------------
SEARCH_HTML = """
<html><body>
<div class="product-box">
  <div class="res-img">
    <a href="//product.suning.com/0000000000/12452058470.html">
      <img src="//imgservice10.suning.com/upload/img/part/abc.jpg" alt="韶音运动蓝牙耳机"/>
    </a>
  </div>
  <div class="title-selling-point">
    <a href="//product.suning.com/0000000000/12452058470.html">韶音运动蓝牙耳机 无线入耳</a>
  </div>
  <div class="def-price-box">
    <span class="def-price" datasku="12452058470|||||0000000000||" brand_id="000060XYT" mdmGroupId="R9003417"></span>
  </div>
  <div class="info-evaluate"><a href="javascript:void(0)">2.3万评价</a></div>
</div>
<div class="product-box">
  <div class="res-img">
    <a href="//product.suning.com/0010365351/12454200083.html">
      <img src="//imgservice10.suning.com/upload/img/part/def.jpg" alt="降噪无线耳机"/>
    </a>
  </div>
  <div class="title-selling-point">
    <a href="//product.suning.com/0010365351/12454200083.html">某品牌主动降噪无线耳机</a>
  </div>
  <div class="def-price-box">
    <span class="def-price" datasku="12454200083||ssl|||0010365351||" brand_id="000060864" mdmGroupId="R9003417"></span>
  </div>
  <div class="info-evaluate"><a href="javascript:void(0)">1500评价</a></div>
</div>
</body></html>
"""

PRICE_JSONP = (
    "ds0000000003511("
    + json.dumps(
        {
            "status": 200,
            "rs": [
                {
                    "cmmdtyCode": "000000012452058470",
                    "price": "1288.00",
                    "vendorName": "苏宁自营",
                    "refPrice": "1599.00",
                },
                {
                    "cmmdtyCode": "000000012454200083",
                    "price": "299.00",
                    "vendorName": "某品牌官方旗舰店",
                    "arrivalPrice": "259.00",
                },
            ],
        },
        ensure_ascii=False,
    )
    + ");"
)


# ---------------------------------------------------------------------------
# datasku 解析
# ---------------------------------------------------------------------------
class TestSplitDatasku:
    """datasku 字段解析"""

    def test_self_operated(self):
        """自营商品: 店铺编码为 0000000000"""
        part, vendor = _split_datasku("12452058470|||||0000000000||")
        assert part == "000000012452058470"
        assert vendor == "0000000000"

    def test_third_party_shop(self):
        """第三方店铺商品: 第 2 段标记 ssl, 第 5 段为店铺编码"""
        part, vendor = _split_datasku("12454200083||ssl|||0010365351||")
        assert part == "000000012454200083"
        assert vendor == "0010365351"

    def test_short_id_left_padded(self):
        """不足 18 位的商品 ID 左补 0"""
        part, _ = _split_datasku("12345|||||0000000000||")
        assert part == "000000000000012345"
        assert len(part) == 18

    def test_empty(self):
        part, vendor = _split_datasku("")
        assert part == ""
        assert vendor == ""

    def test_missing_vendor_field(self):
        """字段不足时不应抛异常"""
        part, vendor = _split_datasku("12452058470")
        assert part == "000000012452058470"
        assert vendor == ""


# ---------------------------------------------------------------------------
# 价格接口 URL 片段
# ---------------------------------------------------------------------------
class TestPriceSegment:
    """价格接口商品片段拼装"""

    def test_self_operated_segment(self):
        seg = _price_segment("000000012452058470", "000060XYT", "R9003417", "0000000000")
        assert seg == "000000012452058470_____R9003417_000060XYT__"
        # 与浏览器实际请求片段结构一致: 商品编码 + 5 个下划线 + mdm + 品牌
        assert seg.startswith("000000012452058470_____")

    def test_third_party_segment(self):
        seg = _price_segment("000000012454200083", "000060864", "R9003417", "0010365351")
        assert seg == "000000012454200083__ssl_0010365351_1_R9003417_000060864__"

    def test_empty_vendor_treated_as_self_operated(self):
        seg = _price_segment("000000012452058470", "000060XYT", "R9003417", "")
        assert "ssl" not in seg
        assert seg.startswith("000000012452058470_____")


# ---------------------------------------------------------------------------
# 搜索页解析
# ---------------------------------------------------------------------------
class TestParseSearchPage:
    """搜索结果页解析"""

    @pytest.fixture
    def scraper(self):
        s = SuningScraper.__new__(SuningScraper)  # 绕过 __init__ 避免创建网络会话
        s.platform = "suning"
        s.platform_name = "苏宁易购"
        return s

    def test_parse_items(self, scraper):
        items = scraper._parse_search_page(SEARCH_HTML)
        assert len(items) == 2

    def test_title_parsed(self, scraper):
        items = scraper._parse_search_page(SEARCH_HTML)
        titles = [it["product"].title for it in items]
        assert "韶音运动蓝牙耳机 无线入耳" in titles

    def test_url_and_sku(self, scraper):
        items = scraper._parse_search_page(SEARCH_HTML)
        first = items[0]["product"]
        assert first.url == "https://product.suning.com/0000000000/12452058470.html"
        assert first.sku_id == "12452058470"

    def test_image_url(self, scraper):
        items = scraper._parse_search_page(SEARCH_HTML)
        assert items[0]["product"].image_url.startswith("https://imgservice10.suning.com/")

    def test_price_placeholder_is_negative_one(self, scraper):
        """价格由接口回填, 解析阶段应为 -1"""
        items = scraper._parse_search_page(SEARCH_HTML)
        assert all(it["product"].price == -1.0 for it in items)

    def test_brand_and_mdm_captured(self, scraper):
        """品牌 / 商品组参数必须拿到, 否则拼不出价格接口 URL"""
        items = scraper._parse_search_page(SEARCH_HTML)
        assert items[0]["brand_id"] == "000060XYT"
        assert items[0]["mdm_group_id"] == "R9003417"

    def test_vendor_captured(self, scraper):
        items = scraper._parse_search_page(SEARCH_HTML)
        assert items[0]["vendor"] == "0000000000"
        assert items[1]["vendor"] == "0010365351"

    def test_empty_html(self, scraper):
        assert scraper._parse_search_page("") == []

    def test_too_short_html(self, scraper):
        """过短页面通常是空结果/被拦截"""
        assert scraper._parse_search_page("<html><body>ok</body></html>") == []

    def test_no_product_box(self, scraper):
        """页面结构变化时不应抛异常, 返回空列表"""
        assert scraper._parse_search_page("<html><body><div>x</div></body></html>" * 30) == []

    def test_missing_price_span_skipped(self, scraper):
        """没有价格占位元素的商品应被跳过"""
        html = "<html><body>" + "<div class='product-box'>" * 30 + "</div></body></html>"
        assert scraper._parse_search_page(html) == []


# ---------------------------------------------------------------------------
# 价格接口解析
# ---------------------------------------------------------------------------
class TestParsePriceResponse:
    """价格接口响应解析"""

    @pytest.fixture
    def scraper(self):
        s = SuningScraper.__new__(SuningScraper)
        s.platform = "suning"
        s.platform_name = "苏宁易购"
        return s

    def test_parse_jsonp(self, scraper):
        rows = scraper._parse_price_response(PRICE_JSONP)
        assert len(rows) == 2
        assert rows[0]["price"] == "1288.00"

    def test_not_jsonp(self, scraper):
        assert scraper._parse_price_response("<html>403</html>") == []

    def test_empty(self, scraper):
        assert scraper._parse_price_response("") == []

    def test_broken_json(self, scraper):
        assert scraper._parse_price_response("cb({invalid json})") == []

    def test_business_error_status(self, scraper):
        """业务状态非 200 时返回空"""
        payload = "cb(" + json.dumps({"status": 500, "rs": [{"cmmdtyCode": "1", "price": "1"}]}) + ");"
        assert scraper._parse_price_response(payload) == []


# ---------------------------------------------------------------------------
# 价格回填
# ---------------------------------------------------------------------------
class TestApplyPrice:
    """价格字段回填"""

    @pytest.fixture
    def scraper(self):
        s = SuningScraper.__new__(SuningScraper)
        s.platform = "suning"
        s.platform_name = "苏宁易购"
        return s

    def _product(self):
        from core.models import Product

        return Product(platform="suning", title="测试商品", price=-1.0)

    def test_price_filled(self, scraper):
        p = self._product()
        scraper._apply_price(p, {"price": "1288.00", "vendorName": "苏宁自营"})
        assert p.price == 1288.0
        assert p.shop == "苏宁自营"

    def test_zero_price_ignored(self, scraper):
        """价格为 0 时不应把 -1 覆盖成 0"""
        p = self._product()
        scraper._apply_price(p, {"price": "0.00"})
        assert p.price == -1.0

    def test_vendor_name_empty_keeps_shop(self, scraper):
        p = self._product()
        p.shop = "原店铺"
        scraper._apply_price(p, {"price": "10.00"})
        assert p.shop == "原店铺"

    def test_arrival_price_becomes_coupon(self, scraper):
        """到手价应体现为优惠信息"""
        p = self._product()
        scraper._apply_price(p, {"price": "299.00", "arrivalPrice": "259.00"})
        assert p.coupon is not None
        assert p.final_price < p.price
