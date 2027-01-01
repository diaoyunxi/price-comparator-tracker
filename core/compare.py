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

# 维度缺失时的中性填充值 (未知 ≠ 最差, 也不应优于真实数据)
NEUTRAL_SCORE = 0.5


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

    缺失维度 (price<=0 / sales<0 / shop_rating<0) 的处理:
    - 不再用虚构的 0 分填补缺失维度 —— 0 分等于“该维度最差”, 会把缺数据的
      商品排在后面, 同时把有数据的商品也压低。
    - 每个维度独立归一化: 只用**实际存在该维度**的商品算 min/max,
      避免缺失维度 (如 shop_rating=-1.0) 把有效商品挤出样本。
    - 参与打分的维度中, 缺少该维度的商品用中性值 NEUTRAL_SCORE 填充
      (未知 ≠ 最差, 也不应优于真实数据)。
    - 该维度所有有效样本值相同 (含只有 1 个样本) 时无区分度: 辅助维度
      (销量/评分) 整体不参与打分, 权重按剩余维度重新归一化; 价格维度统一记
      中性分。否则 min-max 会把全体填成 0.0, 等于宣称“该维度所有人都是最差”,
      既压低全部得分, 又会误伤唯一有数据的商品。
    - 分母为所有参与打分的维度权重之和, 对全部商品一致, 避免数据更少的商品
      反而因分母更小而得高分。
    - 无有效价格的商品 (price<=0) 不参与打分, 记 0 分并排在最后 (保持原有行为)。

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

    # 价格是唯一必需维度: 无有效价格 (price<=0) 的商品不参与打分, 记 0 分
    priced = [p for p in products if p.price > 0]
    if not priced:
        # 全部商品价格均无效: 无法比较优劣, 但仍保持原有行为 (返回 0 分条目),
        # 而不是静默丢弃商品。
        return [
            Recommendation(
                product=p,
                score=0.0,
                rank=rank,
                reason="综合表现均衡",
            )
            for rank, p in enumerate(products[:top_n], start=1)
        ]

    # 逐维度独立归一化:
    # - 无区分度的维度 (所有有效值相同, 含只有 1 个样本) 无优劣信息:
    #   销量/评分这类辅助维度整体不参与打分, 权重按剩余维度重新归一化;
    #   价格是必需维度, 统一记中性分 (无法区分优劣, 但不应把得分归零)。
    #   若不这样处理, min-max 会把全体填成 0.0, 等于宣称“该维度所有人都是最差”,
    #   既压低全部得分, 又会误伤唯一有数据的商品。
    # - 参与打分的维度中, 缺少该维度的商品用中性值 NEUTRAL_SCORE 填充
    #   (未知 ≠ 最差, 也不应优于真实数据)。
    price_scores = _dimension_scores(priced, lambda p: p.price, invert=True, flat="neutral")
    sales_scores = _dimension_scores(priced, lambda p: float(p.sales) if p.sales >= 0 else None)
    rating_scores = _dimension_scores(priced, lambda p: p.shop_rating if p.shop_rating >= 0 else None)

    # 参与打分的维度 (无有效样本或无区分度的辅助维度直接不参与)
    dims = [
        ("price", price_scores, w["price"]),
        ("sales", sales_scores, w["sales"]),
        ("rating", rating_scores, w["rating"]),
    ]
    used = [(name, scores, weight) for name, scores, weight in dims if scores is not None and weight > 0]
    if not used:
        # 没有任何可用的打分维度: 无法评分
        return []

    # 分母对所有商品一致: 参与打分的维度权重之和 (避免数据更少的商品
    # 因分母更小反而得高分)
    total_weight = sum(weight for _, _, weight in used)

    score_list: list[tuple] = []
    for idx, p in enumerate(products):
        if p.price <= 0:
            # 无有效价格的商品保持原有行为: 得 0 分并排在最后
            score_list.append((idx, 0.0, 0.0, 0.0, 0.0))
            continue

        total = 0.0
        p_score = s_score = r_score = 0.0
        for name, scores, weight in used:
            # 参与打分但该商品缺该维度数据时, _dimension_scores 已填中性值
            value = scores.get(id(p), NEUTRAL_SCORE)
            total += value * weight
            if name == "price":
                p_score = value
            elif name == "sales":
                s_score = value
            else:
                r_score = value

        score = (total / total_weight) * 100.0
        score_list.append((idx, score, p_score, s_score, r_score))

    score_list.sort(key=lambda x: x[1], reverse=True)

    recs: list[Recommendation] = []
    for rank, (idx, score, ps, ss, rs) in enumerate(score_list[:top_n], start=1):
        p = products[idx]
        # 生成推荐理由 (缺失维度不参与判定)
        reasons = []
        if ps >= THRESHOLD_PRICE_LOW:
            reasons.append("价格处于低位")
        elif ps >= THRESHOLD_PRICE_MID:
            reasons.append("价格适中")
        if ss >= THRESHOLD_SALES_HIGH:
            reasons.append("销量领先")
        if rs >= THRESHOLD_RATING_HIGH:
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


def _dimension_scores(
    products: list[Product],
    getter,
    invert: bool = False,
    flat: str = "skip",
) -> dict[int, float] | None:
    """
    按单一维度计算归一化得分, 返回 {id(product): 得分}

    Args:
        products: 商品列表 (均需有有效价格)
        getter: 提取维度值的函数, 返回 None 表示该商品在此维度上无数据
        invert: 是否反转 (True: 越小越好, 如价格)
        flat: 所有有效值相同时 (无区分度) 的处理:
            "skip"    -> 返回 None, 该维度不参与打分
            "neutral" -> 全体记中性分 NEUTRAL_SCORE, 该维度仍参与打分

    Returns:
        id(product) -> 归一化得分 [0, 1];
        该维度无任何有效样本时返回 None (表示该维度不参与打分)。
        参与打分时, 缺少该维度的商品用中性值 NEUTRAL_SCORE 填充。
    """
    values = [(p, getter(p)) for p in products]
    usable = [(p, v) for p, v in values if v is not None]
    if not usable:
        return None

    nums = [v for _, v in usable]
    lo, hi = min(nums), max(nums)
    # 该维度所有有效样本值相同 (含只有 1 个样本) 时没有区分度:
    # min-max 归一化会全体得 0.0, 等于把“唯一有数据的商品”判定为该维度最差。
    if hi == lo:
        if flat == "neutral":
            return {id(p): NEUTRAL_SCORE for p, _ in values}
        return None

    normalized = normalize(nums, invert=invert)
    scores = {id(p): nv for (p, _), nv in zip(usable, normalized, strict=True)}
    # 缺少该维度的商品用中性值填充 (未知 ≠ 最差, 也不应优于真实数据)
    for p, _ in values:
        scores.setdefault(id(p), NEUTRAL_SCORE)
    return scores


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
