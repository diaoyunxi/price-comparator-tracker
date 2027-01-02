"""
苏宁易购爬虫

实现策略:
1. 抓取 PC 端搜索结果页 (search.suning.com), 解析商品卡片拿到
   标题 / 链接 / SKU / 品牌 / 商品组 (mdmGroupId) 等参数;
2. 价格不在静态 HTML 中 (由前端 JS 异步填充), 因此走独立的批量价格接口
   (ds.suning.com/ds/generalForTile/...), 按搜索页给出的参数拼装请求,
   一次性取回该批商品的实时价格 / 店铺名 / 原价 / 折扣;
3. 接口无价格时降级为挂牌价缺失 (-1), 由下游清洗/对比逻辑处理。

选型说明: 京东 / 淘宝 / 拼多多在未登录态下对非浏览器请求普遍返回
人机验证或空壳页面 (已在 2026-12-31 实测), 苏宁易购的搜索页与价格接口
对普通 HTTP 请求稳定可用, 因此本爬虫作为默认的真实数据来源。

本爬虫只做轻量尝试, 不绕过登录态, 不伪造任何数据。
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import quote, urlparse

from bs4 import BeautifulSoup

from core.dedup import parse_price, parse_sales
from core.models import Product
from scrapers.base import BaseScraper
from scrapers.promo import extract_promotion

logger = logging.getLogger("scraper.suning")

# 搜索结果页
SEARCH_URL = "https://search.suning.com/{keyword}/"

# 批量价格接口 (JSONP)
PRICE_API = (
    "https://ds.suning.com/ds/generalForTile/{payload}-{city}-2-0000000000-1--{callback}.jsonp?callback={callback}"
)

# 一次批量取价的最大商品数 (接口对 URL 长度有限制)
PRICE_BATCH_SIZE = 20

# 价格接口回调名 (只要前后一致即可)
PRICE_CALLBACK = "snPrice"

# datasku 字段分隔符, 形如 "12452058470|||||0000000000||"
_DATASKU_SEP = "|"

# 商品卡片中的价格占位元素 (含拼装价格接口所需的全部参数)
# 注意: BeautifulSoup 解析 HTML 时会把属性名统一转小写, 取属性需用小写名。

# 商品链接中的 SKU ID
_SKU_RE = re.compile(r"/(\d{6,})\.html")

# 商品详情链接只允许苏宁自有域名 (大小写不敏感), 防止页面里被注入的
# javascript:/data: 等混合大小写 scheme 直接进入前端 href。
_ALLOWED_PRODUCT_HOSTS = frozenset({"suning.com", "product.suning.com", "www.suning.com"})


def _normalize_product_url(href: str) -> str:
    """只接受苏宁域名的绝对 HTTPS 商品链接, 其余返回空串"""
    raw = (href or "").strip()
    if not raw:
        return ""
    candidate = f"https:{raw}" if raw.startswith("//") else raw
    parsed = urlparse(candidate)
    if parsed.scheme.lower() != "https":
        return ""
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_PRODUCT_HOSTS and not host.endswith(".suning.com"):
        return ""
    return candidate


class SuningScraper(BaseScraper):
    """苏宁易购爬虫"""

    platform = "suning"
    platform_name = "苏宁易购"

    def _do_search(self, keyword: str, limit: int) -> list[Product]:
        """
        苏宁搜索: 搜索页拿商品元信息, 再批量接口拿实时价格

        Args:
            keyword: 关键词
            limit: 上限

        Returns:
            Product 列表 (空表示失败)
        """
        # safe="" 一并转义 "/" : 否则含斜杠的关键词会被拆成多个 URL 路径段
        url = SEARCH_URL.format(keyword=quote(keyword, safe=""))
        result = self.session.get(url, platform="suning", referer="https://www.suning.com/")
        self._sleep()
        if not result.success:
            logger.debug("[%s] 搜索页请求失败: %s", self.platform, result.error)
            return []

        items = self._parse_search_page(result.text)
        if not items:
            logger.debug("[%s] 搜索页未解析到商品", self.platform)
            return []

        items = items[:limit]
        self._fill_prices(items)
        products = [it["product"] for it in items]
        # 全部价格缺失 (搜索页成功但取价接口全失败) 时视为失败: 否则
        # BaseScraper 会把它当成功, runner 也不会把苏宁列入未取得真实报价的平台,
        # 用户看到的是一堆 "N/A" 而没有任何提示。
        if not any(p.price > 0 for p in products):
            logger.warning("[%s] 搜索页成功但未取到任何有效价格, 视为采集失败", self.platform)
            return []
        return products

    # ------------------------------------------------------------------
    # 搜索页解析
    # ------------------------------------------------------------------
    def _parse_search_page(self, html: str) -> list[dict]:
        """
        解析搜索结果页, 产出商品元信息 (标题/链接/SKU/价格接口参数)

        返回的 dict 结构:
            {
                "product": Product,          # 价格待填
                "part_number": str,          # 18 位商品编码
                "brand_id": str,
                "mdm_group_id": str,
                "vendor": str,               # 店铺编码, 自营为 0000000000
            }
        """
        if not html or len(html.strip()) < 200:
            logger.debug("[%s] 页面内容过短 (%d bytes)，可能为空结果或被反爬拦截", self.platform, len(html or ""))
            return []

        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            soup = BeautifulSoup(html, "html.parser")

        boxes = soup.select("div.product-box")
        if not boxes:
            logger.debug("[%s] 未找到 product-box 容器", self.platform)
            return []

        items: list[dict] = []
        for box in boxes:
            try:
                item = self._item_from_box(box)
            except Exception as e:
                logger.debug("[%s] 解析单条商品失败: %s", self.platform, e)
                continue
            if item is not None:
                items.append(item)
        return items

    def _item_from_box(self, box) -> dict | None:
        """从单个商品卡片容器构造元信息"""
        # 价格占位元素携带拼装价格接口所需的参数
        span = box.select_one("span.def-price")
        if span is None:
            return None
        datasku = span.get("datasku", "")
        brand_id = span.get("brand_id", "")
        mdm_group_id = span.get("mdmgroupid", "")
        if not datasku or not brand_id or not mdm_group_id:
            return None

        # 标题: 优先取标题链接文本, 回退到主图 alt
        title = ""
        title_el = box.select_one(".title-selling-point a")
        if title_el is not None:
            title = title_el.get_text(strip=True)
        if not title:
            img = box.select_one(".res-img img[alt]")
            if img is not None:
                title = (img.get("alt") or "").strip()
        if not title:
            return None

        # 链接与 SKU: 只接受苏宁域名的绝对 HTTPS 链接 (大小写不敏感校验)
        url = ""
        link = box.select_one("a[href*='product.suning.com']")
        if link is not None:
            url = _normalize_product_url(link.get("href") or "")
        sku_id = ""
        m = _SKU_RE.search(url)
        if m:
            sku_id = m.group(1)

        # 主图
        image_url = ""
        img = box.select_one(".res-img img[src]")
        if img is not None:
            src = (img.get("src") or "").strip()
            image_url = f"https:{src}" if src.startswith("//") else src

        # 店铺: 卡片上标注自营/第三方店名
        shop = ""
        shop_el = box.select_one(".store-stock a")
        if shop_el is not None:
            shop = shop_el.get_text(strip=True)

        # 评价数 ≠ 销量: 苏宁不直接给销量, 评价数单独存 review_count,
        # 不写进 Product.sales (否则平台统计与推荐评分会把评价当成已售件数)。
        # 传整段文案给 parse_sales 解析 "2.3万" / "1500" 等单位, 不能只取首段整数。
        review_count = -1
        comment_el = box.select_one(".info-evaluate a")
        if comment_el is not None:
            text = comment_el.get_text(strip=True)
            if text:
                review_count = parse_sales(text)

        part_number, vendor = _split_datasku(datasku)

        product = Product(
            platform=self.platform,
            title=title,
            price=-1.0,
            sales=-1,
            review_count=review_count,
            shop=shop,
            shop_rating=-1.0,
            url=url,
            image_url=image_url,
            sku_id=sku_id,
            coupon=extract_promotion(box, span),
        )
        return {
            "product": product,
            "part_number": part_number,
            "brand_id": brand_id,
            "mdm_group_id": mdm_group_id,
            "vendor": vendor,
        }

    # ------------------------------------------------------------------
    # 价格填充
    # ------------------------------------------------------------------
    def _fill_prices(self, items: list[dict]) -> None:
        """批量拉取价格并回填到 item["product"]"""
        batches = [items[i : i + PRICE_BATCH_SIZE] for i in range(0, len(items), PRICE_BATCH_SIZE)]
        for batch in batches:
            self._fill_price_batch(batch)

    def _fill_price_batch(self, batch: list[dict]) -> None:
        """单批取价: 拼装 URL -> 请求 -> 解析 -> 回填"""
        payload = ",".join(
            _price_segment(it["part_number"], it["brand_id"], it["mdm_group_id"], it["vendor"]) for it in batch
        )
        # 城市码影响报价与可售性, 允许按目标地区配置 (默认 025 = 南京)
        city = getattr(getattr(self, "cfg", None), "suning_city_code", "025") or "025"
        url = PRICE_API.format(payload=payload, city=city, callback=PRICE_CALLBACK)
        result = self.session.get(url, platform="suning", referer="https://search.suning.com/")
        self._sleep()
        if not result.success:
            logger.warning("[%s] 价格接口请求失败: %s", self.platform, result.error)
            return

        prices = self._parse_price_response(result.text)
        if not prices:
            logger.warning("[%s] 价格接口未返回可解析数据", self.platform)
            return

        # 同一商品编码可能对应多个商家 (自营 + 第三方), 键必须带上商家编码,
        # 否则先出现的 listing 会独占价格、其余拿不到或被套上别家的价格。
        by_key: dict[tuple[str, str], list[dict]] = {}
        for it in batch:
            by_key.setdefault((it["part_number"], it["vendor"]), []).append(it)
        for row in prices:
            part = str(row.get("cmmdtyCode", "")).strip()
            row_vendor = str(row.get("vendorCode") or row.get("vendor") or "").strip()
            if row_vendor:
                matches = by_key.get((part, row_vendor), [])
            else:
                candidates = [its for (p, _), its in by_key.items() if p == part]
                # 响应没有商家编码时, 只有唯一候选组才能安全回填
                matches = candidates[0] if len(candidates) == 1 else []
                if len(candidates) > 1:
                    logger.debug("[%s] 价格行缺少商家编码且存在多个商家, 跳过: %s", self.platform, part)
            for item in matches:
                self._apply_price(item["product"], row)

    def _parse_price_response(self, text: str) -> list[dict]:
        """解析 JSONP 响应为价格条目列表"""
        if not text:
            return []
        m = re.search(r"\((?P<body>\{.*\})\s*\)\s*;?\s*$", text.strip(), re.DOTALL)
        if not m:
            logger.debug("[%s] 价格接口返回非 JSONP 格式", self.platform)
            return []
        try:
            data = json.loads(m.group("body"))
        except json.JSONDecodeError as e:
            logger.debug("[%s] 价格接口 JSON 解析失败: %s", self.platform, e)
            return []
        if data.get("status") not in (200, "200"):
            logger.debug("[%s] 价格接口业务状态异常: %s", self.platform, data.get("status"))
            return []
        rows = data.get("rs") or []
        return [r for r in rows if isinstance(r, dict)]

    def _apply_price(self, product: Product, row: dict) -> None:
        """把价格接口返回的字段回填到 Product"""
        price = parse_price(row.get("price"))
        if price > 0:
            product.price = price

        vendor_name = str(row.get("vendorName") or "").strip()
        if vendor_name:
            product.shop = vendor_name

        # 到手价提示: 价格接口的 arrivalPrice 为该商品的可到手价 (若有活动)
        # 该提示必须与卡片上已有的优惠并存: 两者不叠加, 而是取更优的那个到手价。
        # 丢弃它会让"卡片有 20 元券 + 接口 arrivalPrice 更低"的商品显示偏高价格。
        arrival = parse_price(row.get("arrivalPrice"))
        if arrival > 0:
            from core.models import Promotion

            hint = Promotion(
                type="other",
                name=f"到手价 ¥{arrival:.2f}",
                discount=0.0,
                source="price_api",
                detail=f"final_hint={arrival}",
            )
            if product.coupon is None:
                product.coupon = hint
            else:
                # 卡片已有优惠: 把接口到手价作为附加 hint 并入 detail,
                # 交给 apply_final_price 与卡片优惠比较取更优 (min)。
                # 不走 "另有:" 通道, 避免被当成可叠加的减免额重复计入。
                # 用 str(float) 而非 :g —— :g 只留 6 位有效数字, 会把
                # 12345.67 写成 12345.7, 下游无法恢复分位。
                product.coupon.detail = f"{product.coupon.detail} | {hint.detail}"


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------
def _split_datasku(datasku: str) -> tuple[str, str]:
    """
    解析 datasku, 返回 (18 位商品编码, 店铺编码)

    datasku 形如 "12452058470|||||0000000000||" 或
    "12454200083||ssl|||0010365351||":
      - 第 0 段: 商品 ID (不足 18 位左补 0)
      - 第 2 段: 标记位, "ssl" 表示第三方店铺商品
      - 第 5 段: 店铺编码 (自营为 0000000000)
    """
    fields = datasku.split(_DATASKU_SEP)
    raw_id = fields[0].strip() if fields else ""
    part_number = raw_id.zfill(18) if raw_id else ""
    vendor = ""
    if len(fields) > 5:
        vendor = fields[5].strip()
    return part_number, vendor


def _price_segment(part_number: str, brand_id: str, mdm_group_id: str, vendor: str) -> str:
    """
    拼装价格接口的单个商品片段

    自营 (vendor == 0000000000): {part}______{mdm}_{brand}__
    第三方 (ssl 店铺):        {part}__ssl_{vendor}_1_{mdm}_{brand}__

    注: 接口对中间下划线数量宽容 (4/5/6 个均可), 此处与浏览器实际请求保持一致。
    """
    if vendor and vendor != "0000000000":
        return f"{part_number}__ssl_{vendor}_1_{mdm_group_id}_{brand_id}__"
    return f"{part_number}_____{mdm_group_id}_{brand_id}__"


__all__ = ["SuningScraper"]
