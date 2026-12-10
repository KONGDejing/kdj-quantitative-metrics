from datetime import date
import json
import unittest
from unittest.mock import Mock, patch

from src.announcements import fetch_recent_announcements
from src.decision_engine import format_wechat_plan
from src import llm_advisor


class DisclosureTests(unittest.TestCase):
    day = date(2026, 12, 10)

    @patch("src.announcements.requests.Session")
    def test_only_recent_official_links_for_requested_stock(self, session):
        http = session.return_value.__enter__.return_value
        http.post.side_effect = [Mock(status_code=200, json=Mock(return_value=[
            {"code": "002179", "category": "A股", "orgId": "123456"}
        ])), Mock(status_code=200, json=Mock(return_value={"announcements": [
            {"secCode": "002179", "announcementTitle": "<em>公告</em>", "adjunctUrl": "finalpage/2026-12-08/123.PDF"},
            {"secCode": "002179", "announcementTitle": "非本域", "adjunctUrl": "https://example.com/file.pdf"},
            {"secCode": "600498", "announcementTitle": "其他股票", "adjunctUrl": "finalpage/2026-12-08/124.PDF"},
        ]}))]
        result = fetch_recent_announcements("002179", today=self.day)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["items"], [{"title": "公告", "published_date": "2026-12-08",
                                            "url": "https://static.cninfo.com.cn/finalpage/2026-12-08/123.PDF"}])

    @patch("src.announcements.requests.Session")
    def test_provider_error_not_claimed_as_empty(self, session):
        self.assertEqual(fetch_recent_announcements("000300", today=self.day)["status"], "unsupported")
        session.assert_not_called()
        session.return_value.__enter__.return_value.post.return_value.status_code = 503
        self.assertEqual(fetch_recent_announcements("002179", today=self.day)["status"], "unavailable")


class LocalReviewTests(unittest.TestCase):
    @patch("src.llm_advisor.requests.Session")
    def test_local_review_uses_schema_no_redirect_and_no_proxy(self, session):
        review = dict(consistency_check="账本一致", main_risks="波动风险", execution_discipline="等待", requires_manual_review=False)
        client = session.return_value.__enter__.return_value
        client.post.return_value = Mock(status_code=200, json=Mock(return_value={"done": True, "message": {"content": json.dumps(review)}}))
        result = llm_advisor._run_ollama("read only", {"ollama": {"model": "qwen3.5:4b"}})
        self.assertEqual(result["review"], review)
        self.assertFalse(client.trust_env)
        args, kwargs = client.post.call_args
        self.assertEqual(args[0], "http://127.0.0.1:11434/api/chat")
        self.assertEqual(kwargs["json"]["format"], llm_advisor.REVIEW_SCHEMA)
        self.assertFalse(kwargs["allow_redirects"])

    @patch("src.llm_advisor.requests.Session")
    def test_remote_or_cloud_model_not_called(self, session):
        for config in ({"base_url": "https://example.com", "model": "qwen3.5:4b"}, {"model": "foo:cloud"}):
            self.assertFalse(llm_advisor._run_ollama("read only", {"ollama": config})["ok"])
        session.assert_not_called()

    @patch("src.llm_advisor._run_ollama")
    def test_local_review_provider_never_generates_candidate_prices(self, ollama):
        result = llm_advisor.generate_candidate_price_advice("2026-12-10", [{"code": "002179"}], {"provider_order": ["ollama"]})
        self.assertIsNone(result)
        ollama.assert_not_called()


class WechatPlanTests(unittest.TestCase):
    def test_wait_card_distinguishes_locked_lots_orders_and_reference_layers(self):
        plan = {
            "symbol": {"code": "002179", "name": "模拟股票"},
            "decision": {"status": "watch", "action": "wait_buyback", "summary": "等待回补"},
            "facts": {"ledger": {"total_lots": 4, "breakeven_cost": 27.8},
                      "t1": {"sellable_lots_now": 3, "locked_lots_now": 1, "sellable_lots_next_session": 4},
                      "today_trades": [{"reported_at": "2026-12-10", "side": "buy", "lots": 1, "price": 35.55}],
                      "pending_orders": []},
            "reverse_t": {"enabled": True, "signal": {"spike_price": 36.8, "available_lots": 0},
                          "price_plan": {"buyback_layers": [
                              {"sell_reference": 36.45, "profit_buyback": 35, "lots": 1},
                              {"sell_reference": 35.56, "profit_buyback": 34, "lots": 1, "review_only": True},
                          ]}},
            "market": {"confirmed_daily": True, "close": 35.15, "k": 70.82}, "signal_date": "2026-12-10",
        }
        card = format_wechat_plan(plan)
        self.assertIn("等待，不主动挂单", card)
        self.assertIn("当日入账：2026-12-10 买入1手@35.55元", card)
        self.assertIn("当日可卖3手、锁定1手", card)
        self.assertIn("已登记有效委托：无", card)
        self.assertIn("待回补参考（不是挂单）：36.45→35.00元×1手", card)
        self.assertIn("仅到价观察，不给买入指令：34.00", card)
        self.assertNotIn("至少保留", card)
