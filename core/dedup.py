"""
数据清洗与去重模块

功能:
1. 字段标准化 (价格/销量/标题/店铺评分)
2. 去重 (基于平台+标题归一化+价格档位)
3. 异常值过滤 (价格为 0/负/极端异常)
4. 按价格升序排序
"""

from __future__ import annotations

import math
import re
from dataclasses import replace

from core.models import Product, Promotion


# ---------------------------------------------------------------------------
# 字段标准化
# ---------------------------------------------------------------------------
def parse_price(raw) -> float:
    """
    解析价格字符串为 float

    支持: "¥99.50" / "99元" / "99.5" / 99.5

    Args:
        raw: 原始值

    Returns:
        价格, 解析失败返回 -1
    """
    if raw is None:
        return -1.0
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if not s:
        return -1.0
    # 去除货币符号/单位
    s = re.sub(r"[¥￥$元,，\s]", "", s)
    # 取首个数字段
    m = re.search(r"\d+(?:\.\d+)?", s)
    if not m:
        return -1.0
    try:
        return float(m.group())
    except ValueError:
        return -1.0


def parse_sales(raw) -> int:
    """
    解析销量字符串为 int

    支持: "1.2万" / "1.2万+" / "12000" / "1.2k" / "已售1.2万件"

    Args:
        raw: 原始值

    Returns:
        销量整数, 解析失败返回 -1
    """
    if raw is None:
        return -1
    if isinstance(raw, (int, float)):
        return int(raw)
    s = str(raw).strip()
    if not s:
        return -1
    # 提取数字 + 单位
    m = re.search(r"(\d+(?:\.\d+)?)\s*(万|w|W|千|k|K|亿)?", s)
    if not m:
        return -1
    num = float(m.group(1))
    unit = m.group(2)
    if unit in ("万", "w", "W"):
        num *= 10_000
    elif unit in ("千", "k", "K"):
        num *= 1_000
    elif unit == "亿":
        num *= 100_000_000
    return int(num)


def parse_rating(raw) -> float:
    """
    解析店铺评分 [0, 5]

    支持: "4.8" / "4.8分" / "96%" (按 5 分制换算)

    Returns:
        评分, 解析失败返回 -1
    """
    if raw is None:
        return -1.0
    if isinstance(raw, (int, float)):
        v = float(raw)
        if v > 5:  # 可能是百分制
            v = v / 20.0
        return round(min(v, 5.0), 2)
    s = str(raw).strip()
    if not s:
        return -1.0
    if "%" in s:
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", s)
        if m:
            return round(min(float(m.group(1)) / 20.0, 5.0), 2)
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    if not m:
        return -1.0
    v = float(m.group())
    if v > 5:
        v = v / 20.0
    return round(min(v, 5.0), 2)


def clean_title(title: str) -> str:
    """清洗标题: 去除多余空白、emoji 占位、HTML 实体"""
    if not title:
        return ""
    s = title.strip()
    # HTML 实体
    s = re.sub(r"&[a-zA-Z]+;", " ", s)
    # 连续空白
    s = re.sub(r"\s+", " ", s)
    return s


# ---------------------------------------------------------------------------
# 满减候选解析 (与 scrapers/promo.py 文案模式保持一致)
# ---------------------------------------------------------------------------
# 满减: "满300减40" / "每300减40" / "跨店每300减40"
_FULL_REDUCTION = re.compile(
    r"(?:跨店每|每|满)\s*(\d+(?:\.\d+)?)\s*元?\s*(?:减|立减)\s*(\d+(?:\.\d+)?)\s*元?",
    re.IGNORECASE,
)
# 京券 / 平台券 / 红包 / 优惠券 带金额
_VOUCHER_AMOUNT = re.compile(
    r"(?:京券|平台券|红包|优惠券)\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*元?",
    re.IGNORECASE,
)
# 立减文案
_DIRECT_REDUCTION = re.compile(r"立减\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*元?", re.IGNORECASE)
# 已知到手价 hint: detail 中的 "final_hint=80"
# 同一商品可能带多个 hint (如卡片文案的 "券后X" 与价格接口的 arrivalPrice),
# 此时取其中最低的有效值 (最优到手价)。
_FINAL_HINT_RE = re.compile(r"final_hint=([\d.]+)")


def _final_hint_values(detail: str) -> list[float]:
    """提取 detail 中所有已知到手价 hint 值 (非法数值忽略)"""
    if not detail:
        return []
    out: list[float] = []
    for m in _FINAL_HINT_RE.finditer(detail):
        try:
            out.append(float(m.group(1)))
        except ValueError:
            continue
    return out


def _eligible_candidates(p: Product) -> list[Promotion]:
    """
    计算某商品所有**可用**的优惠候选 (Issue #180)

    候选来源 (合并去重, 门槛/重复规则在此统一计算):
    1. p.coupon 主优惠 (若满足 min_spend 门槛; "每X减Y" 规则按 price // min_spend
       计算总减免并写回候选 discount)
    2. 主优惠 detail 中的 "另有: ..." 附属候选 (满减/立减/券), 同样做门槛与重复计算,
       使未达门槛的大额券不会挤掉可用的小额券
    3. detail 中 "final_hint=X" 已知到手价 (如 "券后80"), 0 < X < price 时转换为
       discount = price - X 的候选

    Args:
        p: 商品对象

    Returns:
        可用候选列表; 每个候选的 discount 均为已按该商品价格核算后的减免额
    """
    if p.coupon is None or p.price <= 0:
        return []
    out: list[Promotion] = []
    seen: set[str] = set()

    def _add(c: Promotion) -> None:
        key = f"{c.type}|{c.name}|{c.min_spend}|{c.repeat}"
        if key not in seen:
            seen.add(key)
            out.append(c)

    def _qualifying_discount(c: Promotion) -> Promotion:
        """门槛未达则剔除; 重复规则 (每X减Y) 按次数放大 discount

        返回核算后的新对象, 不修改 p.coupon / 附属候选原对象, 避免把
        商品上展示的原始优惠金额改写后写入数据库或前端。
        """
        if c.discount <= 0:
            return replace(c)
        if c.min_spend > 0 and p.price < c.min_spend:
            return replace(c, discount=0.0)  # 标记不可用
        if c.repeat and c.min_spend > 0:
            # 除法 + 容差, 避免浮点 // 在小数门槛上少算一次
            repeats = math.floor(p.price / c.min_spend + 1e-9)
            return replace(c, discount=min(repeats * c.discount, p.price))
        return replace(c)

    _add(_qualifying_discount(p.coupon))
    for c in _parse_other_candidates(p):
        _add(_qualifying_discount(c))
    _add(_qualifying_discount(_hint_candidate(p)))
    return [c for c in out if c.discount > 0]


def _parse_other_candidates(p: Product) -> list[Promotion]:
    """从主优惠 detail 的 '另有: A; B' 附属文案解析候选 (仅满减/立减/券, 门槛由调用方核算)"""
    if p.coupon is None:
        return []
    m = re.search(r"另有: (.+)$", p.coupon.detail)
    if not m:
        return []
    cands: list[Promotion] = []
    for part in m.group(1).split(";"):
        part = part.strip()
        if not part:
            continue
        # 满减: "满X减Y" / "每X减Y" / "跨店每X减Y"
        fr = _FULL_REDUCTION.search(part)
        if fr:
            min_spend = float(fr.group(1))
            discount = float(fr.group(2))
            if discount > 0:
                cands.append(
                    Promotion(
                        type="full_reduction",
                        name=part,
                        discount=discount,
                        source=p.coupon.source,
                        detail=part,
                        min_spend=min_spend,
                        repeat="每" in part,
                    )
                )
            continue
        # 立减
        dr = _DIRECT_REDUCTION.search(part)
        if dr:
            cands.append(
                Promotion(
                    type="coupon",
                    name=part,
                    discount=float(dr.group(1)),
                    source=p.coupon.source,
                    detail=part,
                )
            )
            continue
        # 京券 / 平台券 / 红包 / 优惠券 带金额
        va = _VOUCHER_AMOUNT.search(part)
        if va:
            label = part
            ptype = "red_packet" if "红包" in label else "coupon"
            cands.append(
                Promotion(
                    type=ptype,
                    name=label,
                    discount=float(va.group(1)),
                    source=p.coupon.source,
                    detail=label,
                )
            )
    return cands


def _hint_candidate(p: Product) -> Promotion:
    """
    detail 中的 known final hint (如 "final_hint=80") 转折扣候选; 无效时 discount=0

    返回的 Promotion.detail 额外携带:
    - "already_applied" : 价格元素本身即到手价 (券后X), 下游不应再二次减免
    """
    hint_m = re.search(r"final_hint=([\d.]+)", p.coupon.detail) if p.coupon else None
    if not hint_m:
        return Promotion(type="other", name="final_hint", discount=0.0, source="page")
    # 多个 hint 时取最低的有效值 (最优到手价)
    hints = [v for v in _final_hint_values(p.coupon.detail) if 0 < v < p.price]
    if not hints:
        return Promotion(type="other", name="final_hint", discount=0.0, source="page")
    hint_val = min(hints)
    already = "already_applied" in p.coupon.detail
    detail = "final_hint=" + hint_m.group(1) + (" | already_applied" if already else "")
    return Promotion(
        type="other",
        name=f"已知到手价 {hint_val:g}",
        discount=p.price - hint_val,
        source="page",
        detail=detail,
    )


def apply_final_price(p: Product) -> None:
    """
    计算并设置商品到手价 (Issue #180)

    规则:
    - 收集全部可用优惠候选 (主优惠 + "另有" 附属 + 已知到手价 hint),
      门槛不达标的满减自动剔除, "每X减Y" 重复规则按次数核算;
    - 取可用候选中减免额最大者: final_price = price - discount (最低 0.01 元);
      若存在已知到手价 hint, 则 final_price = min(最优券结果, hint), 保证
      "券比 hint 更优" 时不会因 hint 而高报;
    - 无可用候选且无 hint: final_price = -1.0 (降级为挂牌价口径)

    Args:
        p: 商品对象 (会原地修改)
    """
    if p.coupon is None or p.price <= 0:
        p.final_price = -1.0
        p.coupon_rate = 0.0
        return

    cands = _eligible_candidates(p)

    # 已知到手价 hint (0 < hint < price); 与最优券结果比较取更优
    # 商品可能带多个 hint (卡片 "券后X" + 价格接口 arrivalPrice), 取最低的有效值,
    # 保证 "两者都有时用更优的那个到手价"。
    # already_applied 时 hint 即价格元素展示的到手价 (可等于 p.price), 放宽上界为 v <= price
    already_applied = "already_applied" in p.coupon.detail
    hint_val = -1.0
    for v in sorted(_final_hint_values(p.coupon.detail)):
        ok = 0 < v <= p.price if already_applied else 0 < v < p.price
        if ok:
            hint_val = v
            break

    # 价格元素本身即到手价 (券后X): 卡片上的券已计入该价, 不再二次减免,
    # 直接取 hint 作为 final_price (避免"已折价再减券"的口径污染)
    if already_applied and hint_val > 0:
        p.final_price = max(hint_val, 0.01)
        p.coupon_rate = round(min((p.price - p.final_price) / p.price, 1.0), 4)
        return

    if not cands:
        if hint_val > 0:
            p.final_price = max(hint_val, 0.01)
        else:
            p.final_price = -1.0
            p.coupon_rate = 0.0
        if p.final_price > 0:
            p.coupon_rate = round(min((p.price - p.final_price) / p.price, 1.0), 4)
        return

    # 最优候选 (可用候选已核算重复规则, discount 为实际减免额)
    best = max(cands, key=lambda c: c.discount)
    coupon_discount = min(best.discount, p.price)
    final_from_coupon = max(p.price - coupon_discount, 0.01)

    if hint_val > 0:
        p.final_price = max(min(final_from_coupon, hint_val), 0.01)
    else:
        p.final_price = final_from_coupon

    p.coupon_rate = round(min((p.price - p.final_price) / p.price, 1.0), 4)


# ---------------------------------------------------------------------------
# 主清洗函数
# ---------------------------------------------------------------------------
def clean_products(products: list[Product]) -> tuple[list[Product], dict]:
    """
    清洗、去重、排序商品列表

    流程:
    1. 字段标准化 (price/sales/shop_rating/title)
    2. 异常过滤 (price<=0 / 标题为空)
    3. 去重 (平台+标题归一化+价格档位)
    4. 按价格升序排序 (无效价格排末尾)

    Args:
        products: 原始商品列表

    Returns:
        (清洗后商品列表, 统计信息 dict)
    """
    stats = {
        "input": len(products),
        "invalid_price": 0,
        "empty_title": 0,
        "duplicates": 0,
        "output": 0,
    }

    # 1. 标准化
    cleaned: list[Product] = []
    for p in products:
        p.title = clean_title(p.title)
        p.price = parse_price(p.price)
        p.sales = parse_sales(p.sales)
        p.shop_rating = parse_rating(p.shop_rating)
        p.shop = (p.shop or "").strip()
        # 计算到手价 (兜底重算, 防止爬虫算错口径)
        apply_final_price(p)

        # 2. 异常过滤
        if not p.title:
            stats["empty_title"] += 1
            continue
        if p.price <= 0 or math.isnan(p.price):
            stats["invalid_price"] += 1
            # 不直接丢弃, 但排在末尾
        cleaned.append(p)

    # 3. 去重 (保留首次出现, 已按平台/标题归一化/价格档位)
    # 到手价口径: 同挂牌价但不同优惠的卡片保留 (不同到手价是有价值的数据)
    seen: set = set()
    deduped: list[Product] = []
    for p in cleaned:
        dedup_with_fp = (p.dedup_key, round(p.final_price, 2))
        if dedup_with_fp in seen:
            stats["duplicates"] += 1
            continue
        seen.add(dedup_with_fp)
        deduped.append(p)

    # 4. 排序: 有效价格升序, 无效价格 (<=0) 排末尾
    # 注意: 过滤条件为 price <= 0 (见上方), 此处排序键必须与之一致用 <= 0,
    # 否则价格为 0 的异常商品会排在有效商品之后、但排在 -1 解析失败商品之前,
    # 未能真正排到末尾。
    deduped.sort(key=lambda x: (x.price <= 0, x.price if x.price > 0 else float("inf")))

    stats["output"] = len(deduped)
    return deduped, stats


__all__ = [
    "apply_final_price",
    "clean_products",
    "clean_title",
    "parse_price",
    "parse_rating",
    "parse_sales",
]
