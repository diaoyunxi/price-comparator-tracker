"""第三轮评审 (PR #205) 修复项的回归测试。

覆盖: 429 外层重试、真实 adapter 重试、超时取消、苏宁链接白名单/城市码/
价格商家匹配/到手价精度、Mock 排除按结果隔离、历史库旧 Mock 快照与最新
采集尝试语义、推荐评分的统一分母口径。
"""

from __future__ import annotations

import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from config import DBConfig, get_config
from core.anti_crawl import CrawlCancelled
from core.compare import compute_recommendations
from core.database import Database
from core.dedup import apply_final_price
from core.models import CrawlResult, Product, Promotion
from scrapers.base import BaseScraper
from scrapers.suning import SuningScraper
from tests.test_anti_crawl import _response, _session

# ---------------------------------------------------------------------------
# 1. 请求层: 429 外层重试 / 真实 adapter / 取消
# ---------------------------------------------------------------------------


def test_429_is_retried_in_outer_loop():
    """适配器重试用尽后返回 429, 外层仍应继续尝试而不是当终止错误。"""
    session = _session(max_retries=4)
    statuses = [429, 429, 429, 200]
    seen: list[int] = []

    def fake_request(**kwargs):
        code = statuses[min(len(seen), len(statuses) - 1)]
        seen.append(code)
        return _response(code, "ok" if code == 200 else "")

    session.session.request = fake_request
    with patch("core.anti_crawl.time.sleep"):
        result = session.get("https://example.com")

    assert result.success, f"应在第 4 次请求成功, 实际 {result.error}"
    assert result.status_code == 200
    assert len(seen) == 4
    assert result.error == ""


def _serve(handler_cls):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_configured_adapter_retries_and_keeps_final_status():
    """真实走 urllib3 Retry 适配器: 重试用尽返回最终 503, 不得抛 RetryError。"""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(503)
            self.end_headers()
            self.wfile.write(b"busy")

        def log_message(self, *args):
            return

    server, thread = _serve(Handler)
    try:
        session = _session(max_retries=1)
        with patch("core.anti_crawl.time.sleep"):
            result = session.get(f"http://127.0.0.1:{server.server_address[1]}/")
        assert result.status_code == 503
        assert result.error == "http_503"
        assert not result.success
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_configured_adapter_recovers_after_503():
    """适配器确实执行重试: 先 503 后 200 时最终成功。"""

    class Handler(BaseHTTPRequestHandler):
        calls = 0

        def do_GET(self):
            Handler.calls += 1
            code = 503 if Handler.calls == 1 else 200
            self.send_response(code)
            self.end_headers()
            self.wfile.write(b"ok" if code == 200 else b"busy")

        def log_message(self, *args):
            return

    server, thread = _serve(Handler)
    try:
        session = _session(max_retries=2)
        with patch("core.anti_crawl.time.sleep"):
            result = session.get(f"http://127.0.0.1:{server.server_address[1]}/")
        assert result.success
        assert result.status_code == 200
        assert Handler.calls >= 2
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_cancel_stops_waiting_and_requests():
    """超时取消后会话立即停止等待, 不再发起请求。"""
    session = _session(max_retries=2)
    session.cancel()
    calls = []
    session.session.request = lambda **kwargs: calls.append(1) or _response(200)
    with pytest.raises(CrawlCancelled):
        session.get("https://example.com")
    assert calls == []
    with pytest.raises(CrawlCancelled):
        session.random_delay()


# ---------------------------------------------------------------------------
# 2. 爬虫基类: 超时工作有界且可取消
# ---------------------------------------------------------------------------


class _SlowScraper(BaseScraper):
    platform = "slow"

    def _do_search(self, keyword, limit):
        self.session.random_delay()
        return []


def test_timeout_cancels_and_tracks_orphan_worker():
    cfg = replace(get_config().crawl, real_crawl_timeout=1)
    scraper = _SlowScraper.__new__(_SlowScraper)
    scraper.cfg = cfg
    scraper.session = _session(max_retries=1)
    scraper.session.cfg.request_delay_min = 30.0
    scraper.session.cfg.request_delay_max = 30.0
    scraper._sleep = lambda: None

    # 清理其它测试遗留的登记
    _SlowScraper._prune_orphans()
    before = set(BaseScraper._orphan_workers)
    result = scraper.search("耳机", 5)

    assert result.used_mock or result.error == "real_crawl_timeout"
    assert scraper.session.cancel_event.is_set(), "超时后必须置位取消事件"
    spawned = set(BaseScraper._orphan_workers) - before
    assert spawned, "超时的工作线程必须被登记跟踪"
    # 取消后 worker 应在短时间内退出, 而不是继续跑完 30 秒的延迟
    for _ in range(60):
        if not any(t.is_alive() for t in spawned):
            break
        threading.Event().wait(0.05)
    assert not any(t.is_alive() for t in spawned), "被取消的采集线程仍在运行"


# ---------------------------------------------------------------------------
# 3. 苏宁爬虫
# ---------------------------------------------------------------------------


def _suning() -> SuningScraper:
    s = SuningScraper.__new__(SuningScraper)
    s.platform = "suning"
    s.platform_name = "苏宁易购"
    s._sleep = lambda: None
    return s


class _RecordingSession:
    def __init__(self, text="", success=True):
        self.urls: list[str] = []
        self.text = text
        self.success = success

    def get(self, url, **kwargs):
        self.urls.append(url)
        return SimpleNamespace(success=self.success, text=self.text, error="")


def test_suning_rejects_mixed_case_javascript_link():
    """混合大小写 javascript: 链接不得成为商品 URL。"""
    html = (
        "<html><body><div class='product-box'>"
        "<div class='title-selling-point'><a href='#t'>测试商品</a></div>"
        "<a href='JaVaScRiPt:alert(1)//product.suning.com/0000000000/12452058470.html'>链接</a>"
        "<span class='def-price' datasku='12452058470|||||0000000000||' brand_id='B' mdmGroupId='M'></span>"
        "</div></body></html>"
    )
    s = _suning()
    s.session = _RecordingSession(html)
    items = s._parse_search_page(html)
    assert len(items) == 1
    assert items[0]["product"].url == ""


def test_suning_slash_keyword_is_escaped():
    s = _suning()
    s.session = _RecordingSession()
    s._parse_search_page = lambda html: []
    assert s._do_search("A/B 耳机", 5) == []
    assert "%2F" in s.session.urls[0], "斜杠必须转义, 否则会拆成多个 URL 路径段"


def test_suning_city_code_is_configurable():
    s = _suning()
    s.cfg = SimpleNamespace(suning_city_code="010")
    s.session = _RecordingSession("cb({});")
    s._parse_price_response = lambda text: []
    batch = [
        {
            "product": Product(platform="suning", title="t"),
            "part_number": "P",
            "brand_id": "B",
            "mdm_group_id": "M",
            "vendor": "0000000000",
        }
    ]
    s._fill_price_batch(batch)
    assert "-010-" in s.session.urls[0]


def test_suning_price_rows_match_vendor_as_well_as_part():
    """同一商品编码不同商家时, 价格必须按 (编码, 商家) 精确回填。"""
    s = _suning()
    rows = [
        {"cmmdtyCode": "PART", "price": "100.00", "vendorCode": "0000000000"},
        {"cmmdtyCode": "PART", "price": "88.00", "vendorCode": "0010365351"},
    ]
    s.session = _RecordingSession("cb({});")
    s._parse_price_response = lambda text: rows
    p1 = Product(platform="suning", title="自营")
    p2 = Product(platform="suning", title="第三方")
    batch = [
        {"product": p1, "part_number": "PART", "brand_id": "B", "mdm_group_id": "M", "vendor": "0000000000"},
        {"product": p2, "part_number": "PART", "brand_id": "B", "mdm_group_id": "M", "vendor": "0010365351"},
    ]
    s._fill_price_batch(batch)
    assert p1.price == 100.0
    assert p2.price == 88.0


def test_suning_price_row_without_vendor_is_not_guessed():
    """响应缺商家编码且存在多个商家时, 不猜测归属。"""
    s = _suning()
    s.session = _RecordingSession("cb({});")
    s._parse_price_response = lambda text: [{"cmmdtyCode": "PART", "price": "77.00"}]
    p1 = Product(platform="suning", title="自营")
    p2 = Product(platform="suning", title="第三方")
    batch = [
        {"product": p1, "part_number": "PART", "brand_id": "B", "mdm_group_id": "M", "vendor": "0000000000"},
        {"product": p2, "part_number": "PART", "brand_id": "B", "mdm_group_id": "M", "vendor": "0010365351"},
    ]
    s._fill_price_batch(batch)
    assert p1.price == -1.0 and p2.price == -1.0


def test_suning_arrival_hint_keeps_cents():
    s = _suning()
    p = Product(platform="suning", title="t")
    p.coupon = Promotion(
        type="coupon", name="满99999减1", discount=1.0, source="page", detail="满99999减1", min_spend=99999.0
    )
    s._apply_price(p, {"price": "12399.00", "arrivalPrice": "12345.67"})
    assert "final_hint=12345.67" in p.coupon.detail
    apply_final_price(p)
    assert p.final_price == 12345.67


# ---------------------------------------------------------------------------
# 4. runner / database
# ---------------------------------------------------------------------------


def test_duplicate_platform_results_are_filtered_individually(monkeypatch):
    """同一平台重复请求时, 只清掉回退 Mock 的那条 raw_result。"""
    import core.runner as runner_mod

    calls = []

    def fake_crawl_one(kw, plat, limit):
        calls.append(plat)
        if len(calls) == 1:
            return CrawlResult(
                keyword=kw,
                platform=plat,
                products=[Product(platform=plat, title="假商品", price=1.0)],
                used_mock=True,
                error="real_crawl_empty",
            )
        return CrawlResult(
            keyword=kw, platform=plat, products=[Product(platform=plat, title="真商品", price=100.0)], used_mock=False
        )

    monkeypatch.setattr(runner_mod, "_crawl_one", fake_crawl_one)
    monkeypatch.setattr(runner_mod, "clean_products", lambda p: (p, {"removed": 0}))
    result = runner_mod.run_crawl(keyword="耳机", platforms=["jd", "jd"], use_mock=False, db=None, parallel=False)
    assert result.raw_results[0]["products"] == []
    assert len(result.raw_results[1]["products"]) == 1
    assert result.raw_results[1]["products"][0]["price"] == 100.0
    assert result.mock_platforms == ["jd"]


def _db(tmp_path, name="history.sqlite3") -> Database:
    return Database(DBConfig(path=str(tmp_path / name)))


def test_legacy_mock_snapshots_excluded_from_trends(tmp_path):
    """升级前写入的 Mock 快照不得继续出现在趋势/最新结果里。"""
    db = _db(tmp_path)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    p = Product(platform="jd", title="历史假商品", price=9.0, url="https://item.jd.com/old.html")
    db.save_products("耳机", [p], fetched_at=now)
    db.save_meta("耳机", "jd", True, "real_crawl_empty", 0.1, created_at=now)
    # 重新初始化触发历史 Mock 标记迁移
    db2 = _db(tmp_path)
    assert db2.get_price_trend(p.url_hash, 30) == []
    assert db2.get_trend_for_keyword("耳机", 30) == {}
    assert db2.get_latest_by_keyword("耳机") == []


def test_failed_crawl_does_not_reuse_older_offers(tmp_path):
    """最新一轮全失败 (只写 crawl_meta) 时, 不应把旧报价当成最新结果。"""
    db = _db(tmp_path)
    old = (datetime.now(UTC) - timedelta(days=2)).isoformat(timespec="seconds")
    db.save_products("耳机", [Product(platform="suning", title="旧真实商品", price=100.0)], fetched_at=old)
    db.save_meta("耳机", "suning", False, "", 0.2, created_at=old)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    # 全失败: 没有商品快照, 只有元数据
    db.save_meta("耳机", "suning", True, "real_crawl_empty", 0.2, created_at=now)
    assert db.get_latest_by_keyword("耳机") == []


def test_db_roundtrip_keeps_full_promotion(tmp_path):
    """历史库读回不能丢失门槛/重复规则/到手价 hint 等优惠明细。"""
    db = _db(tmp_path)
    p = Product(platform="jd", title="满减商品", price=300.0)
    p.coupon = Promotion(
        type="full_reduction",
        name="每满100减10",
        discount=10.0,
        source="page",
        detail="每满100减10 | final_hint=265.55",
        min_spend=100.0,
        repeat=True,
    )
    p.final_price = 265.55
    db.save_products("耳机", [p])
    restored = db.get_latest_by_keyword("耳机")[0]
    assert restored.coupon is not None
    assert restored.coupon.min_spend == 100.0
    assert restored.coupon.repeat is True
    assert "final_hint=265.55" in restored.coupon.detail
    assert restored.final_price == 265.55
    db.close()


def test_same_batch_timestamp_keeps_latest_offers(tmp_path):
    """成功采集时商品与元数据共用时间戳, 不得被误判为失败轮次。"""
    db = _db(tmp_path)
    now = datetime.now(UTC).isoformat(timespec="seconds")
    db.save_products("耳机", [Product(platform="suning", title="真实商品", price=100.0)], fetched_at=now)
    db.save_meta("耳机", "suning", False, "", 0.2, created_at=now)
    assert len(db.get_latest_by_keyword("耳机")) == 1


# ---------------------------------------------------------------------------
# 5. 推荐评分: 统一分母 + 中性值填充为有意设计
# ---------------------------------------------------------------------------


def test_mixed_dimension_scores_use_one_common_denominator():
    """缺失维度填中性值, 分母对所有商品一致 (数据更少的商品不得因分母小得高分)。"""
    products = [
        Product(platform="jd", title="A 价低销量高缺评分", price=100, sales=100, shop_rating=-1),
        Product(platform="jd", title="B 三维齐全", price=110, sales=90, shop_rating=5),
        Product(platform="jd", title="C 价高", price=200, sales=0, shop_rating=4),
    ]
    recs = compute_recommendations(products, top_n=3)
    by_title = {r.product.title[0]: r.score for r in recs}
    assert by_title == {"B": 92.5, "A": 87.5, "C": 0.0}
    assert [r.product.title[0] for r in recs] == ["B", "A", "C"]
