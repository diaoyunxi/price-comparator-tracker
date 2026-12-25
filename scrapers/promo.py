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

from bs4 import Tag

from core.models import Promotion

logger = logging.getLogger("scraper.promo")

# ---------------------------------------------------------------------------
# 文案模式 (按优先级排列, 先命中先处理)
# ---------------------------------------------------------------------------

# 满减文案: "满300减40" / "跨店每300减40" / "满X元减Y元"
_FULL_REDUCTION = re.compile(
    r"(?:跨店每|每|满)\s*(\d+(?:\.\d+)?)\s*元?\s*(?:减|立减)\s*(\d+(?:\.\d+)?)\s*元?",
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
    """提取元素的纯文本并去除多余空白, 排除 display:none / hidden 的元素"""
    if el is None:
        return ""
    # 收集所有后代元素, 过滤掉显式隐藏的元素
    parts: list[str] = []
    for child in el.descendants:
        if isinstance(child, str):
            # 检查该文本节点的父元素是否可见
            parent = child.parent
            if parent is None:
                continue
            style = parent.get("style", "")
            classes = parent.get("class", [])
            if "display:none" in style.replace(" ", "").lower():
                continue
            if "hidden" in classes:
                continue
            parts.append(child.strip())
        elif isinstance(child, Tag):
            style = child.get("style", "")
            classes = child.get("class", [])
            if "display:none" in style.replace(" ", "").lower():
                continue
            if "hidden" in classes:
                continue
            # 获取该子元素的文本
            child_text = child.get_text(separator=" ", strip=True)
            if child_text:
                parts.append(child_text)
    # 重新拼接并清理
    text = " ".join(parts)
    return re.sub(r"\s+", " ", text).strip()


def extract_promotion(card: Tag | None) -> Promotion | None:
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
        min_spend = float(m.group(1))
        discount = float(m.group(2))
        if discount > 0:
            candidates.append(
                Promotion(
                    type="full_reduction",
                    name=m.group(0).strip(),
                    discount=discount,
                    source="page",
                    detail=m.group(0).strip(),
                    min_spend=min_spend,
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

    # 4. 百亿补贴 / 会员价 / 券后价 (标签型)
    # 若卡片中有 "券后X" 金额, 则该金额是到手价而非减免额;
    # 标记 type="other" + detail 中记录已知到手价, 供 apply_final_price 直接使用
    subsidy_tag = _SUBSIDY_TAG.search(text)
    member_tag = _MEMBER_TAG.search(text)
    after_match = _AFTER_COUPON.search(text)
    if (subsidy_tag or member_tag) and after_match:
        final_hint = float(after_match.group(1))
        candidates.append(
            Promotion(
                type="other",
                name=after_match.group(0).strip(),
                discount=0.0,
                source="page",
                detail=f"final_hint={final_hint}",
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

