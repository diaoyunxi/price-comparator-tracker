"""
数据模型定义

定义商品 (Product) 与采集结果 (CrawlResult) 的标准化结构。
所有平台爬虫最终都将产出 Product 列表, 保证下游清洗/对比/可视化输入一致。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime


def _norm_title(s: str) -> str:
    """标题归一化: 去除空白/特殊符号, 转小写, 用于去重"""
    if not s:
        return ""
    s = re.sub(r"[\s\-_/\\|:;,.~`'\"!?@#$%^&*()<>{}\[\]]+", "", s)
    return s.lower()


@dataclass
class Promotion:
    """一条优惠信息 (优惠券 / 红包 / 满减 / 会员价)"""

    type: str = ""  # coupon=优惠券, red_packet=红包, full_reduction=满减, member=会员价, other
    name: str = ""  # 优惠文案, 如 "满300减40" / "百亿补贴"
    discount: float = 0.0  # 减免金额 (元); 未知时为 0
    source: str = ""  # 采集来源: page=页面可见, inferred=由文案推导, mock=模拟
    detail: str = ""  # 原始文案 (用于审计与 tooltip)
    min_spend: float = 0.0  # 满减门槛 (满X减Y 中的 X), 0 表示无门槛 (非满减类型)
    repeat: bool = False  # 是否为"每X减Y"重复规则 (每满 min_spend 减 discount)


@dataclass
class Product:
    """
    单个商品标准化数据结构

    Attributes:
        platform: 平台标识 jd/taobao/pdd
        title: 商品标题
        price: 商品价格 (元), -1 表示无效
        sales: 销量 (件), 已统一为整数, -1 表示未知
        shop: 店铺名称
        shop_rating: 店铺评分 [0, 5], -1 表示未知
        url: 商品详情链接
        image_url: 主图链接 (可选)
        sku_id: 平台 SKU ID (可选, 用于趋势聚合)
    """

    platform: str
    title: str
    price: float = -1.0
    sales: int = -1
    shop: str = ""
    shop_rating: float = -1.0
    url: str = ""
    image_url: str = ""
    sku_id: str = ""

    # 优惠信息 (Issue #180: 到手价对比)
    coupon: Promotion | None = None  # 主要优惠 (取折扣最大的一条), None 表示无优惠
    final_price: float = -1.0  # 到手价 (元), -1 表示未知; 派生值 = price - coupon.discount
    coupon_rate: float = 0.0  # 优惠率 (0~1), 用于展示 "省 xx%"; coupon.discount / price

    # 运行时附加字段 (不入库)
    fetched_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
    # 评价数 (≠ 销量): 部分平台只给评价数, 不得混入 sales 参与统计与评分
    review_count: int = -1

    # ------------------------------------------------------------------
    # 派生属性
    # ------------------------------------------------------------------
    @property
    def dedup_key(self) -> str:
        """去重 key: 平台+标题归一化+价格档位

        无效价格 (<=0) 使用独立标记 'NA' 而非统一的 0，
        防止不同商品因价格解析失败而错误地去重。

        有效价格保留到分（两位小数）。原实现用 ``int(price)`` 取整，
        99.0 与 99.8 会落在同一档被判为重复；对比价工具而言，同平台
        同标题但不同店铺的不同报价正是需要保留的数据。
        """
        price_bucket = f"{self.price:.2f}" if self.price > 0 else "NA"
        return f"{self.platform}|{_norm_title(self.title)[:80]}|{price_bucket}"

    @property
    def url_hash(self) -> str:
        """URL SHA256 短哈希 (前16位), 用于趋势聚合稳定 ID, 碰撞概率极低"""
        return hashlib.sha256(self.url.encode("utf-8")).hexdigest()[:16]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> Product:
        coupon_data = d.get("coupon")
        coupon = None
        if coupon_data and isinstance(coupon_data, dict):
            coupon = Promotion(
                type=coupon_data.get("type", ""),
                name=coupon_data.get("name", ""),
                discount=float(coupon_data.get("discount", 0.0)),
                source=coupon_data.get("source", ""),
                detail=coupon_data.get("detail", ""),
                min_spend=float(coupon_data.get("min_spend", 0.0)),
                repeat=bool(coupon_data.get("repeat", False)),
            )
        return cls(
            platform=d.get("platform", ""),
            title=d.get("title", ""),
            price=float(d.get("price", -1)),
            sales=int(d.get("sales", -1)),
            shop=d.get("shop", ""),
            shop_rating=float(d.get("shop_rating", -1)),
            url=d.get("url", ""),
            image_url=d.get("image_url", ""),
            sku_id=d.get("sku_id", ""),
            coupon=coupon,
            final_price=float(d.get("final_price", -1)),
            coupon_rate=float(d.get("coupon_rate", 0.0)),
            fetched_at=d.get("fetched_at", datetime.now(UTC).isoformat(timespec="seconds")),
            review_count=int(d.get("review_count", -1)),
        )


@dataclass
class CrawlResult:
    """
    一次采集任务的结果

    Attributes:
        keyword: 搜索关键词
        platform: 平台
        products: 商品列表
        used_mock: 是否回退到 Mock 数据
        error: 错误信息 (成功时为空)
        elapsed: 耗时 (秒)
    """

    keyword: str
    platform: str
    products: list[Product] = field(default_factory=list)
    used_mock: bool = False
    error: str = ""
    elapsed: float = 0.0

    def to_dict(self) -> dict:
        return {
            "keyword": self.keyword,
            "platform": self.platform,
            "used_mock": self.used_mock,
            "error": self.error,
            "elapsed": round(self.elapsed, 2),
            "products": [p.to_dict() for p in self.products],
        }


__all__ = ["CrawlResult", "Product", "Promotion", "_norm_title"]
