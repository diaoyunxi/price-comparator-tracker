"""
优惠券/红包/满减等优惠文案提取工具 (Issue #180)

设计原则:
- 仅解析商品卡片 HTML 中**已渲染可见**的优惠文案, 不绕过登录墙;
- 多个优惠命中时取折扣最大的一条, 其余文案并入 detail 便于审计;
- 无法确定减免金额时 discount=0.0, 由下游 apply_final_price 降级处理。

各爬虫在现有解析循环中调用 extract_promotion(card_element) 填入 Product.coupon。
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict
from typing import Optional

from bs4 import BeautifulSoup, Tag

from core.models import Promotion

logger = logging.getLogger("scraper.promo")

# ---------------------------------------------------------------------------
# 文案模式 (按优先级排列, 先命中先处理)
# ---------------------------------------------------------------------------

# 满减文案: "满300减40" / "跨店每300减40" / "满X元减Y元"
_FULL_REDUCTION = re.compile(
    r"(?:跨店)?(?:每)?满\s*(\d+(?:\.\d+)?)\s*元?\s*(?:减|立减)\s*(\d+(?:\.\d+)?)\s*元?",
    re.IGNORECASE,
)

# "券后 ¥xx.xx" / "券后xx.xx"
_AFTER_COUPON = re.compile(r"券后\s*¥?\s*(\d+(?:\.\d+)?)")

# 京券 / 平台券 / 红包 带金额: "京券10元" / "红包5" / "平台券 20.00"
_VOUCHER_AMOUNT = re.compile(
    r"(?:京券|平台券|红包|优惠券)\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*元?",
    re.IGNORECASE,
)

# 百亿补贴 / 限时补贴 (金额通常直接展示为到手价, 不单独解析减免金额)
_SUBSIDY_TAG = re.compile(r"百亿补贴|限时补贴|平台补贴|官方立减")

# 会员价标记
_MEMBER_TAG = re.compile(r"会员价|PLUS价|88VIP价")

# 立减文案: "立减10元" / "立减 ¥15"
_DIRECT_REDUCTION = re.compile(
    r"立减\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*元?",
    re.IGNORECASE,
)


def _clean_text(el: Tag | None) -> str:
    """提取元素的纯文本并去除多余空白"""
    if el is None:
        return ""
    text = el.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()


def extract_promotion(card: Tag | None) -> Optional[Promotion]:
    """
    从商品卡片中提取主要优惠信息

    Args:
        card: BeautifulSoup 元素 (商品卡片 div/li)

    Returns:
        折扣最大的一条 Promotion; 无任何优惠文案时返回 None

    Note:
        - 优先处理满减 (有明确减免金额)
        - 其次处理京券/平台券/红包带金额的
        - 百亿补贴/会员价等标签型优惠, 若卡片中有券后价格则用差价推算
        - 多个命中时取 discount 最大的一条, 其余文案拼入 detail
    """
    if card is None:
        return None

    text = _clean_text(card)
    if not text:
        return None

    candidates: list[Promotion] = []

    # 1. 满减: "满X减Y"
    for m in _FULL_REDUCTION.finditer(text):
        threshold = float(m.group(1))
        discount = float(m.group(2))
        if discount > 0:
            candidates.append(
                Promotion(
                    type="full_reduction",
                    name=m.group(0).strip(),
                    discount=discount,
                    source="page",
                    detail=m.group(0).strip(),
                )
            )

    # 2. 京券 / 平台券 / 红包 带金额
    for m in _VOUCHER_AMOUNT.finditer(text):
        discount = float(m.group(1))
        if discount > 0:
            label = m.group(0).strip()
            # 判断具体类型
            if "京券" in label:
                ptype = "coupon"
            elif "红包" in label:
                ptype = "red_packet"
            else:
                ptype = "coupon"
            candidates.append(
                Promotion(
                    type=ptype,
                    name=label,
                    discount=discount,
                    source="page",
                    detail=label,
                )
            )

    # 3. 立减文案
    for m in _DIRECT_REDUCTION.finditer(text):
        discount = float(m.group(1))
        if discount > 0:
            label = m.group(0).strip()
            candidates.append(
                Promotion(
                    type="coupon",
                    name=label,
                    discount=discount,
                    source="page",
                    detail=label,
                )
            )

    # 4. 百亿补贴 / 会员价 (标签型, 无独立减免金额, 靠差价推算)
    if _SUBSIDY_TAG.search(text) or _MEMBER_TAG.search(text):
        # 尝试从卡片中找券后价
        after_match = _AFTER_COUPON.search(text)
        if after_match:
            # 券后价在卡片中直接展示, 需与当前价比较; 这里简化: 标记为补贴
            # 金额暂设 0, 由调用方若有挂牌价则自行推算
            candidates.append(
                Promotion(
                    type="other",
                    name=after_match.group(0).strip(),
                    discount=0.0,
                    source="page",
                    detail=after_match.group(0).strip(),
                )
            )

    if not candidates:
        return None

    # 取折扣最大的一条; discount 相同则取第一个
    best = max(candidates, key=lambda c: c.discount)

    # 将其他优惠文案并入 detail
    if len(candidates) > 1:
        other_details = [c.detail for c in candidates if c is not best and c.detail]
        if other_details:
            best.detail = f"{best.detail} | 另有: {'; '.join(other_details)}"

    logger.debug("提取到优惠: %s", best.name)
    return best


def promotion_to_dict(promo: Promotion | None) -> dict | None:
    """Promotion 转 dict (便于 JSON 序列化); None 原样返回"""
    if promo is None:
        return None
    return asdict(promo)


__all__ = ["extract_promotion", "promotion_to_dict"]

