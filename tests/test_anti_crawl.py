"""反爬重试循环回归测试。

覆盖 403/412 被 `_looks_like_captcha` 拦截后是否正确更换 UA，
以及重试次数用尽时不再执行无效退避。
"""

from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from config import CrawlConfig
from core.anti_crawl import AntiCrawlSession


def _session(max_retries: int = 3) -> AntiCrawlSession:
    cfg = CrawlConfig()
    cfg.max_retries = max_retries
    cfg.backoff_base = 0
    cfg.enable_playwright_fallback = False
    cfg.enable_proxy_pool = False
    cfg.enable_cookie_pool = False
    return AntiCrawlSession(cfg)


def _response(status_code: int, text: str = "") -> Mock:
    resp = Mock()
    resp.status_code = status_code
    resp.text = text
    resp.content = text.encode("utf-8")
    return resp


class AntiCrawlRetryTest(unittest.TestCase):
    def test_403_retries_rotate_user_agent(self):
        """403 会先命中验证码分支，重试必须换 UA 才能真的换指纹。"""
        session = _session()
        seen: list[str] = []

        def fake_request(**kwargs):
            seen.append(kwargs["headers"].get("User-Agent", ""))
            return _response(403 if len(seen) < 3 else 200)

        session.session.request = fake_request
        with patch("core.anti_crawl.time.sleep"):
            result = session.get("https://example.com", platform="jd")

        self.assertTrue(result.success)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(seen), 3)
        self.assertEqual(len(set(seen)), 3, "每次重试应换一个 User-Agent")

    def test_captcha_page_rotates_user_agent(self):
        """200 响应含验证码关键词时同样属于反爬拦截，重试需换 UA。"""
        session = _session()
        seen: list[str] = []
        texts = ["请完成滑动验证", "ok"]

        def fake_request(**kwargs):
            seen.append(kwargs["headers"].get("User-Agent", ""))
            return _response(200, texts[min(len(seen) - 1, 1)])

        session.session.request = fake_request
        with patch("core.anti_crawl.time.sleep"):
            result = session.get("https://example.com")

        self.assertTrue(result.success)
        self.assertNotEqual(seen[0], seen[1])

    def test_no_backoff_after_last_attempt(self):
        """全部重试失败时不应再为最后一次尝试做无意义的退避。"""
        session = _session(max_retries=3)
        session.session.request = lambda **kwargs: _response(403)
        with patch("core.anti_crawl._cancel_wait") as wait:
            result = session.get("https://example.com")

        self.assertFalse(result.success)
        self.assertEqual(result.error, "captcha_triggered")
        self.assertEqual(wait.call_count, 2, "最后一次尝试之后不应再退避")


class AntiCrawlCaptchaOutcomeTest(unittest.TestCase):
    def test_unsolved_captcha_2xx_is_not_success(self):
        """最后一次仍返回未解决的验证码页时，2xx 也不能算抓取成功。"""
        session = _session(max_retries=2)
        session.session.request = lambda **kwargs: _response(200, "请完成滑动验证")
        with patch("core.anti_crawl.time.sleep"):
            result = session.get("https://example.com")
        self.assertFalse(result.success)
        self.assertEqual(result.error, "captcha_triggered")

    def test_solved_captcha_but_403_reports_http_error(self):
        """solver 返回 True 但响应仍是 403 时，error 不能为空。"""
        session = _session(max_retries=2)
        session.captcha_solver = lambda content: True
        session.session.request = lambda **kwargs: _response(403)
        with patch("core.anti_crawl.time.sleep"):
            result = session.get("https://example.com")
        self.assertFalse(result.success)
        self.assertEqual(result.error, "http_403")

    def test_retry_user_agents_are_all_distinct(self):
        """多次重试不会重复已用过的 UA 指纹。"""
        session = _session(max_retries=6)
        seen: list[str] = []

        def fake_request(**kwargs):
            seen.append(kwargs["headers"].get("User-Agent", ""))
            return _response(403 if len(seen) < 6 else 200)

        session.session.request = fake_request
        with patch("core.anti_crawl.time.sleep"):
            session.get("https://example.com", platform="jd")
        self.assertEqual(len(seen), 6)
        self.assertEqual(len(set(seen)), 6, "重试不得复用已用过的 User-Agent")


class AntiCrawlZeroRetriesTest(unittest.TestCase):
    """max_retries=0 表示"不重试", 而不是"一次都不尝试"。"""

    def test_zero_retries_still_makes_one_request(self):
        """max_retries=0 时仍应发出一次请求, 不能静默跳过。"""
        session = _session(max_retries=0)
        calls = []

        def fake_request(**kwargs):
            calls.append(1)
            return _response(200, "ok")

        session.session.request = fake_request
        result = session.get("https://example.com")

        self.assertEqual(len(calls), 1, "max_retries=0 也必须发出一次请求")
        self.assertTrue(result.success)

    def test_zero_retries_reports_error_on_failure(self):
        """请求失败时 error 不能是空字符串, 否则难以定位。"""
        session = _session(max_retries=0)
        session.session.request = lambda **kwargs: _response(403)
        with patch("core.anti_crawl.time.sleep"):
            result = session.get("https://example.com")

        self.assertFalse(result.success)
        self.assertTrue(result.error, "失败时 error 不应为空")
        self.assertEqual(result.error, "captcha_triggered")


class AntiCrawlRetryStatusTest(unittest.TestCase):
    """重试次数用尽时必须保留最终 HTTP 状态码。"""

    def test_zero_retries_keeps_final_http_status(self):
        """max_retries=0 时 503 应记为 http_503, 而不是 status_code=0 / RetryError。"""
        session = _session(max_retries=0)
        session.session.request = lambda **kwargs: _response(503)
        with patch("core.anti_crawl.time.sleep"):
            result = session.get("https://example.com")

        self.assertFalse(result.success)
        self.assertEqual(result.status_code, 503, "应保留最终 HTTP 状态码")
        self.assertEqual(result.error, "http_503")
        self.assertNotIn("RetryError", result.error)

    def test_retry_exhausted_keeps_final_http_status(self):
        """重试用尽后同样应保留最终状态码。"""
        session = _session(max_retries=2)
        session.session.request = lambda **kwargs: _response(503)
        with patch("core.anti_crawl.time.sleep"):
            result = session.get("https://example.com")

        self.assertFalse(result.success)
        self.assertEqual(result.status_code, 503)
        self.assertEqual(result.error, "http_503")


if __name__ == "__main__":
    unittest.main()
