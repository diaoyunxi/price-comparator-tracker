"""
商品横向对比与性价比推荐模块

功能:
1. 计算性价比综合分 (价格归一化 + 销量归一化 + 店铺评分)
2. 标注性价比推荐 (Top N)
3. 生成横向对比表格数据 (供 CLI / Web 共用)
4. 平台级聚合统计 (均价 / 价差 / 平台价差比)
"""

from __future__ import annotations

from dataclasses import dataclass

from core.models import Product


@dataclass
class Recommendation:
    """性价比推荐结果"""

    product: Product
    score: float  # 综合得分 [0, 100]
    rank: int  # 推荐名次
    reason: str  # 推荐理由 (人类可读)


@dataclass
class PlatformStats:
    """平台聚合统计"""

    platform: str
    count: int
    avg_price: float
    min_price: float
    max_price: float
    median_price: float
    avg_sales: int
    avg_rating: float
    # Issue #180: 到手价口径 (仅统计 final_price > 0 的商品; -1 表示无到手价数据)
    avg_final_price: float = -1.0
    min_final_price: float = -1.0
    max_final_price: float = -1.0


def _min_max(values: list[float]) -> tuple:
    """返回 (min, max); 空列表返回 (0, 1) 避免除零"""
    if not values:
        return 0.0, 1.0
    lo, hi = min(values), max(values)
    if hi == lo:
        return lo, hi + 1.0  # 避免除零
    return lo, hi


def normalize(values: list[float], invert: bool = False) -> list[float]:
    """
    Min-Max 归一化到 [0, 1]

    Args:
        values: 数值列表
        invert: 是否反转 (True: 越小越好, 如价格)

    Returns:
        归一化后的列表
    """
    if not values:
        return []
    lo, hi = _min_max(values)
    if invert:
        return [(hi - v) / (hi - lo) for v in values]
    return [(v - lo) / (hi - lo) for v in values]


# 推荐理由判定阈值 (可配置)
THRESHOLD_PRICE_LOW = 0.7  # 价格归一化 >= 此值视为 "价格处于低位"
THRESHOLD_PRICE_MID = 0.4  # 价格归一化 >= 此值视为 "价格适中"
THRESHOLD_SALES_HIGH = 0.6  # 销量归一化 >= 此值视为 "销量领先"
THRESHOLD_RATING_HIGH = 0.7  # 评分归一化 >= 此值视为 "店铺评分高"


def compute_recommendations(
    products: list[Product],
    top_n: int = 5,
    weights: dict | None = None,
) -> list[Recommendation]:
    """
    计算性价比推荐

    综合得分 = 价格归一化(越低越好) * 0.45
            + 销量归一化(越高越好) * 0.30
            + 店铺评分归一化(越高越好) * 0.25

    缺失维度 (price<=0 / sales<0 / shop_rating<0) 不参与该商品的得分,
    权重按**实际可用维度**重新归一化; 不用虚构值 (如 0 分) 填补缺失维度。

    Args:
        products: 商品列表 (需已清洗)
        top_n: 推荐前 N 名
        weights: 自定义权重 {price, sales, rating}；未提供的维度沿用默认权重

    Returns:
        推荐列表 (按得分降序)
    """
    # 自定义权重可以只覆盖部分维度，其余沿用默认值；只按三个已知维度归一化，
    # 避免未知键参与求和或缺失键在计算得分时抛 KeyError。
    default_weights = {"price": 0.45, "sales": 0.30, "rating": 0.25}
    w = {k: (weights or {}).get(k, v) for k, v in default_weights.items()}
    sw = sum(w.values()) or 1.0
    w = {k: v / sw for k, v in w.items()}

    if not products:
        return []

    # 逐维度归一化: 只用**实际存在该维度**的商品算 min/max, 避免缺失维度
    # (如 shop_rating=-1.0) 把有效商品挤出样本或把归一化值拉到 0。
    # 每个维度独立计算, 商品缺少某维度时该维度不参与得分 (不填虚构值)。
    def _dim_map(values: list[float], valid: list[bool], invert: bool) -> dict[int, float]:
        """按维度归一化, 返回 id(商品) -> 归一化值 (无有效样本则空)"""
        sample = [v for v, ok in zip(values, valid, strict=True) if ok]
        if not sample:
            return {}
        norm = normalize(sample, invert=invert)
        out: dict[int, float] = {}
        i = 0
        for p, ok in zip(products, valid, strict=True):
            if ok:
                out[id(p)] = norm[i]
                i += 1
        return out

    price_valid = [p.price > 0 for p in products]
    sales_valid = [p.sales >= 0 for p in products]
    rating_valid = [p.shop_rating >= 0 for p in products]

    price_map = _dim_map([p.price for p in products], price_valid, invert=True)
    sales_map = _dim_map([float(p.sales) for p in products], sales_valid, invert=False)
    rating_map = _dim_map([p.shop_rating for p in products], rating_valid, invert=False)

    # 实际生效的维度权重: 全部商品都缺某维度时 (如所有商品无店铺评分),
    # 该维度权重为 0, 其余维度按比例放大到 1, 避免得分整体塌成 0。
    active_dims = {
        "price": bool(price_map),
        "sales": bool(sales_map),
        "rating": bool(rating_map),
    }
    w = {k: (v if active_dims[k] else 0.0) for k, v in w.items()}
    sw = sum(w.values())
    if sw <= 0:
        # 没有任何可用维度 (所有商品价格/销量/评分均缺失): 无法评分
        return []
    w = {k: v / sw for k, v in w.items()}

    score_list: list[tuple] = []
    for idx, p in enumerate(products):
        # 商品缺少某维度时, 该维度不参与得分 (权重按可用维度重新归一化),
        # 而不是用 0.0 拉低总分 (那是虚构评分, 且会让所有商品得分相同)
        p_score = price_map.get(id(p))
        s_score = sales_map.get(id(p))
        r_score = rating_map.get(id(p))

        total = 0.0
        for score, key in ((p_score, "price"), (s_score, "sales"), (r_score, "rating")):
            if score is not None:
                total += score * w[key]
        total *= 100.0
        # 归一化后的分量用于生成推荐理由; 缺失维度传 None 供下游区分
        score_list.append((idx, total, p_score, s_score, r_score))

    score_list.sort(key=lambda x: x[1], reverse=True)

    recs: list[Recommendation] = []
    for rank, (idx, score, ps, ss, rs) in enumerate(score_list[:top_n], start=1):
        p = products[idx]
        # 生成推荐理由 (缺失维度不参与判定)
        reasons = []
        if ps is not None:
            if ps >= THRESHOLD_PRICE_LOW:
                reasons.append("价格处于低位")
            elif ps >= THRESHOLD_PRICE_MID:
                reasons.append("价格适中")
        if ss is not None and ss >= THRESHOLD_SALES_HIGH:
            reasons.append("销量领先")
        if rs is not None and rs >= THRESHOLD_RATING_HIGH:
            reasons.append("店铺评分高")
        if not reasons:
            reasons.append("综合表现均衡")
        recs.append(
            Recommendation(
                product=p,
                score=round(score, 2),
                rank=rank,
                reason=" / ".join(reasons),
            )
        )
    return recs


def platform_stats(products: list[Product], platform_names: dict | None = None) -> list[PlatformStats]:
    """
    按平台聚合统计

    新增到手价口径 (Issue #180):
    - avg_final_price / min_final_price / max_final_price 仅统计 final_price > 0 的商品
    - 平台无任何到手价数据时对应字段为 -1.0 (前端显示 N/A, 避免口径污染)

    Args:
        products: 商品列表
        platform_names: 平台标识 -> 中文名 映射

    Returns:
        各平台统计列表
    """
    platform_names = platform_names or {}
    groups: dict[str, list[Product]] = {}
    for p in products:
        groups.setdefault(p.platform, []).append(p)

    result: list[PlatformStats] = []
    for plat, items in groups.items():
        prices = [it.price for it in items if it.price > 0]
        final_prices = [it.final_price for it in items if it.final_price > 0]
        sales = [it.sales for it in items if it.sales >= 0]
        ratings = [it.shop_rating for it in items if it.shop_rating >= 0]
        if not prices:
            continue
        sorted_p = sorted(prices)
        n = len(sorted_p)
        median = sorted_p[n // 2] if n % 2 == 1 else (sorted_p[n // 2 - 1] + sorted_p[n // 2]) / 2

        # 到手价口径
        avg_final = -1.0
        min_final = -1.0
        max_final = -1.0
        if final_prices:
            avg_final = round(sum(final_prices) / len(final_prices), 2)
            min_final = min(final_prices)
            max_final = max(final_prices)

        result.append(
            PlatformStats(
                platform=platform_names.get(plat, plat),
                count=len(prices),  # 只统计有效价格商品数量
                avg_price=round(sum(prices) / len(prices), 2) if prices else 0.0,
                min_price=min(prices) if prices else 0.0,
                max_price=max(prices) if prices else 0.0,
                median_price=round(median, 2),
                avg_sales=int(sum(sales) / len(sales)) if sales and len(sales) > 0 else 0,
                avg_rating=round(sum(ratings) / len(ratings), 2) if ratings and len(ratings) > 0 else 0.0,
                avg_final_price=avg_final,
                min_final_price=min_final,
                max_final_price=max_final,
            )
        )
    return result


def build_compare_table(products: list[Product]) -> list[dict]:
    """
    生成横向对比表格行 (供 CLI 富文本表格与 Web 表格共用)

    Issue #180: 新增 coupon (优惠文案) 和 final_price (到手价) 两列;
    无优惠时 coupon="" , final_price=-1.0 (导出 CSV 时前端显示 N/A)

    Returns:
        [{'platform', 'title', 'price', 'coupon', 'final_price', 'sales', 'shop', 'shop_rating', 'url'}, ...]
    """
    rows = []
    for p in products:
        coupon_text = p.coupon.name if p.coupon else ""
        rows.append(
            {
                "platform": p.platform,
                "title": p.title,
                "price": p.price,
                "coupon": coupon_text,
                "final_price": p.final_price,
                "sales": p.sales,
                "shop": p.shop,
                "shop_rating": p.shop_rating,
                "url": p.url,
                "image_url": p.image_url,
                "url_hash": p.url_hash,
            }
        )
    return rows


def _price_range(items: list[Product], price_attr: str = "price") -> dict:
    """计算某价格口径 (price 或 final_price) 的最便宜/最贵/价差"""
    valid = [p for p in items if getattr(p, price_attr, -1.0) > 0]
    if not valid:
        return {
            "cheapest": None,
            "most_expensive": None,
            "price_gap": 0.0,
            "price_gap_ratio": 0.0,
        }
    cheapest = min(valid, key=lambda x: getattr(x, price_attr))
    expensive = max(valid, key=lambda x: getattr(x, price_attr))
    gap = getattr(expensive, price_attr) - getattr(cheapest, price_attr)
    ratio = round(gap / getattr(cheapest, price_attr) * 100, 2) if getattr(cheapest, price_attr) > 0 else 0.0
    return {
        "cheapest": cheapest,
        "most_expensive": expensive,
        "price_gap": round(gap, 2),
        "price_gap_ratio": ratio,
    }


def cheapest_vs_most_expensive(products: list[Product]) -> dict:
    """
    找出最便宜与最贵的商品 (用于在结果摘要中突出展示)

    Issue #180: 双口径
    - 挂牌价口径: cheapest / most_expensive / price_gap / price_gap_ratio
    - 到手价口径: cheapest_final / most_expensive_final / final_price_gap / final_price_gap_ratio
      (仅当 ≥1 条商品有 final_price > 0 时才有值, 否则全为 None/0)

    Returns:
        dict (含两组字段)
    """
    range_list = _price_range(products, "price")
    final_range = _price_range(products, "final_price")

    return {
        "cheapest": range_list["cheapest"],
        "most_expensive": range_list["most_expensive"],
        "price_gap": range_list["price_gap"],
        "price_gap_ratio": range_list["price_gap_ratio"],
        "cheapest_final": final_range["cheapest"],
        "most_expensive_final": final_range["most_expensive"],
        "final_price_gap": final_range["price_gap"],
        "final_price_gap_ratio": final_range["price_gap_ratio"],
    }


__all__ = [
    "PlatformStats",
    "Recommendation",
    "build_compare_table",
    "cheapest_vs_most_expensive",
    "compute_recommendations",
    "normalize",
    "platform_stats",
]
