"""
优惠券/红包/满减等优惠文案提取工具 (Issue #180)

设计原则:
- 仅解析商品卡片 HTML 中**已渲染可见**的优惠文案, 不绕过登录墙;
- 多个优惠命中时取减免最大的一条, 其余文案并入 detail ("另有: ..."),
  由下游 apply_final_price 结合门槛/重复规则从候选中选出最优可用项;
- 无法确定减免金额时 discount=0.0, 由下游 apply_final_price 降级处理。

各爬虫在现有解析循环中调用 extract_promotion(card_element) 填入 Product.coupon。
"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict

from bs4 import Comment, Doctype, Tag
from bs4.element import (
    CData,
    Declaration,
    NavigableString,
    PreformattedString,
    ProcessingInstruction,
)

from core.models import Promotion

logger = logging.getLogger("scraper.promo")

# ---------------------------------------------------------------------------
# 文案模式 (按优先级排列, 先命中先处理)
# ---------------------------------------------------------------------------

# 满减文案: "满300减40" / "跨店每300减40" / "满X元减Y元"
# ("每X减Y" 与 "跨店每X减Y" 为跨店重复规则, 由提取结果 repeat 标记, 下游按次数核算)
_FULL_REDUCTION = re.compile(
    r"(?:跨店每|每|满)\s*(\d+(?:\.\d+)?)\s*元?\s*(?:减|立减)\s*(\d+(?:\.\d+)?)\s*元?",
    re.IGNORECASE,
)

# "券后 ¥xx.xx" / "券后xx.xx"
_AFTER_COUPON = re.compile(r"券后\s*¥?\s*(\d+(?:\.\d+)?)")
# 价格元素中的金额文本 (用于核对父容器 "券后X" 是否属于该元素)
_AMOUNT_TEXT = re.compile(r"\d+(?:\.\d+)?")

# 价格元素选择器 (与 jd/taobao/pdd 爬虫的价格选择器一致): 命中元素的文本若含
# "券后X", 说明该价格元素展示的已是到手价 (而非挂牌价), 卡片上的减免券已计入,
# 下游不应再对该价二次减免。
_PRICE_ELEMENT_SELECTORS = (
    ".search_price",
    ".p-price",
    ".price",
    ".goods_price",
    ".item-price",
    ".r-price",
    "[class*=price]",
)

# 京券 / 平台券 / 红包 带金额: "京券10元" / "红包5" / "平台券 20.00"
_VOUCHER_AMOUNT = re.compile(
    r"(?:京券|平台券|红包|优惠券)\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*元?",
    re.IGNORECASE,
)


# 立减文案: "立减10元" / "立减 ¥15"
_DIRECT_REDUCTION = re.compile(
    r"立减\s*[¥￥]?\s*(\d+(?:\.\d+)?)\s*元?",
    re.IGNORECASE,
)

# 不渲染的字符串节点类型 (BeautifulSoup 中注释/脚本等也以 str 子类出现)
_NON_RENDERED = (
    Comment,
    CData,
    Doctype,
    Declaration,
    ProcessingInstruction,
    PreformattedString,
)

# 不展开、不参与文案匹配的标签 (内容非用户可见文案)
_SKIP_TAGS = ("script", "style", "noscript")


def _is_price_container(node: Tag) -> bool:
    """节点自身是否为价格容器 (class 中含 price), 用于限定父级标签关联范围"""
    classes = node.get("class", [])
    return any("price" in str(c).lower() for c in classes)


def _is_visible(node: Tag) -> bool:
    """判断节点是否可见 (非 display:none, 非 hidden 属性/class)"""
    if node.has_attr("hidden"):
        return False
    style = node.get("style", "")
    if "display:none" in style.replace(" ", "").lower():
        return False
    classes = node.get("class", [])
    if "hidden" in classes or "display-none" in classes:
        return False
    return True


def _collect_visible_text(node: Tag) -> str:
    """
    按文档顺序收集节点的可见文本 (一次有序文本节点遍历, 不嵌套重复)

    规则:
    - 显式隐藏的子树 (display:none / hidden class) 整体跳过;
    - script/style/noscript 标签内容跳过;
    - 注释等非渲染字符串节点跳过;
    - 父节点不可见时其全部文本跳过 (祖先隐藏即整体隐藏)。
    """
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, NavigableString):
            if isinstance(child, _NON_RENDERED):
                continue
            # 检查从父节点到根之间的所有层级: 任一层隐藏则该文本不渲染
            ancestor = child.parent
            hidden = False
            while ancestor is not None:
                if ancestor is not node and not _is_visible(ancestor):
                    hidden = True
                    break
                ancestor = ancestor.parent
            if hidden:
                continue
            text = child.strip()
            if text:
                parts.append(text)
        elif isinstance(child, Tag):
            if child.name in _SKIP_TAGS:
                continue
            if not _is_visible(child):
                continue
            child_text = _collect_visible_text(child)
            if child_text:
                parts.append(child_text)
    return " ".join(parts)


def _clean_text(el: Tag | None) -> str:
    """提取元素的可见纯文本并合并空白 (排除 display:none/hidden 与注释/脚本)"""
    if el is None or not _is_visible(el):
        return ""
    text = _collect_visible_text(el)
    return re.sub(r"\s+", " ", text).strip()


def _price_element_text(card: Tag, price_element: Tag | None = None) -> str | None:
    """
    取得卡片内价格元素的可见文本 (用于判断该元素是否直接展示 "券后X" 到手价)。

    优先使用爬虫实际用来解析 price 的那个元素, 避免本函数按自己的选择器顺序
    命中卡片上另一个价格元素, 导致 already_applied 判定与挂牌价口径不一致。
    调用方未传入时退回按选择器查找。未找到价格元素时返回 None。
    """
    if price_element is not None:
        text = _clean_text(price_element)
        if text and _AFTER_COUPON.search(text):
            return text
        # 爬虫有时取的是价格容器里的数字子元素 (<i>/<strong>), 而 "券后" 标签在
        # 父容器上。仅当父级是价格容器、其 "券后X" 的金额与子元素金额一致时,
        # 才认定标签属于这次取价, 避免把容器里另一个金额的券后文案误关联过来
        # (如 "100 券后90" 却取到 100, 该价格元素并非券后价)。
        parent = price_element.parent
        if isinstance(parent, Tag) and text and _is_price_container(parent):
            parent_text = _clean_text(parent)
            coupon_match = _AFTER_COUPON.search(parent_text)
            if coupon_match and text in parent_text:
                amounts = _AMOUNT_TEXT.findall(text)
                if any(abs(float(coupon_match.group(1)) - float(a)) < 1e-6 for a in amounts):
                    return parent_text
        return text
    for sel in _PRICE_ELEMENT_SELECTORS:
        el = card.select_one(sel)
        if el is not None:
            return _clean_text(el)
    return None


def extract_promotion(card: Tag | None, price_element: Tag | None = None) -> Promotion | None:
    """
    从商品卡片中提取主要优惠信息

    Args:
        card: BeautifulSoup 元素 (商品卡片 div/li)
        price_element: 爬虫实际用于解析 price 的价格元素 (可选)

    Returns:
        减免最大的一条 Promotion; 无任何优惠文案时返回 None

    Note:
        - 优先处理满减 (有明确减免金额), 记录门槛 min_spend 与 repeat (每X减Y 重复规则);
        - 其次处理京券/平台券/红包/立减带金额的;
        - "券后X" 已知到手价: 无条件记录 final_hint 候选 (discount=0), 由下游
          apply_final_price 从 detail 解析, 与最优券结果比较取更优;
        - 多个命中时取 discount 最大的一条为主优惠, 其余文案拼入 detail ("另有: ...")。
    """
    if card is None:
        return None

    text = _clean_text(card)
    if not text:
        return None

    # 判断价格元素本身是否已展示 "券后X" (到手价元素): 若命中, 说明挂牌价元素
    # 展示的已是扣减后价格, 卡片上的减免券已计入, 下游不应二次减免。
    price_el_text = _price_element_text(card, price_element)
    price_el_is_after_coupon = price_el_text is not None and _AFTER_COUPON.search(price_el_text) is not None

    candidates: list[Promotion] = []

    # 1. 满减: "满X减Y" / "每X减Y" / "跨店每X减Y"
    for m in _FULL_REDUCTION.finditer(text):
        min_spend = float(m.group(1))
        discount = float(m.group(2))
        if discount > 0:
            matched_text = m.group(0).strip()
            # "每X减Y" / "跨店每X减Y" 为重复规则 (每满 min_spend 减 discount)
            is_repeat = "每" in matched_text
            candidates.append(
                Promotion(
                    type="full_reduction",
                    name=matched_text,
                    discount=discount,
                    source="page",
                    detail=matched_text,
                    min_spend=min_spend,
                    repeat=is_repeat,
                )
            )

    # 2. 京券 / 平台券 / 红包 带金额
    for m in _VOUCHER_AMOUNT.finditer(text):
        discount = float(m.group(1))
        if discount > 0:
            label = m.group(0).strip()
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

    # 4. 已知到手价: "券后X" (百亿补贴/会员价/普通券)
    # 卡片同时展示挂牌价与券后价时, "券后X" 是已知到手价而非减免额;
    # 提取 discount=0 的候选并记录 final_hint, 由下游用 挂牌价- hint 推算,
    # 避免已知到手价被丢弃为 -1
    after_match = _AFTER_COUPON.search(text)
    if after_match:
        final_hint = float(after_match.group(1))
        if final_hint > 0:
            label = after_match.group(0).strip()
            detail = f"final_hint={final_hint}"
            # 若价格元素本身即 "券后X" (到手价元素), 标记已计入, 下游不再二次减免
            if price_el_is_after_coupon:
                detail += " | already_applied"
            candidates.append(
                Promotion(
                    type="other",
                    name=label,
                    discount=0.0,
                    source="page",
                    detail=detail,
                )
            )

    if not candidates:
        return None

    # 取减免最大的一条 (final_hint 候选 discount=0, 仅当无任何减免候选时胜出);
    # 其余优惠文案并入 detail ("另有: ..."), 供下游候选选择与审计
    best = max(candidates, key=lambda c: c.discount)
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
