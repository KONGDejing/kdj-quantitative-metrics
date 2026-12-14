from copy import deepcopy
from datetime import datetime
from threading import Lock
import unittest
from unittest.mock import patch

from src import notifier, runner
from src.reverse_t_engine import build_reverse_t_plan, buyback_terms, pending_buyback_layers
from src.state import AppState, TradePreviewChanged
from src.trade_ledger import replay_position


class AdaptiveBuybackTests(unittest.TestCase):
    def setUp(self):
        self.rule = {"enabled": True, "adaptive_buyback": True, "buyback_gap_ratio": .015}
        self.position = {
            "opening": {"as_of": "2026-11-30", "core_lots": 10, "cost_per_share": 30},
            "trade_history": [], "reverse_t": self.rule, "stop_loss_exempt": True,
        }
        self.bars = [{"timestamp": f"2026-12-{day:02}", "close": 30, "low": 29.7, "high": 30.6}
                     for day in (4, 7, 8, 9, 10, 11)]
        app = self.app = AppState.__new__(AppState)
        app._lock = Lock()
        app.config = {"trade_plan": {"positions": {"002179": self.position}},
                      "alert": {"channels": ["pushplus"]}}
        app.series = {"002179": {"1d": self.bars}}
        app.quotes = {}
        for name in ("save_config", "add_correction_audit"):
            mock = patch("src.state." + name)
            mock.start()
            self.addCleanup(mock.stop)
        clock = patch("src.state.datetime")
        clock.start().now.return_value = datetime(2026, 12, 14, 10, 30)
        self.addCleanup(clock.stop)

    def sale(self, price, **options):
        return self.app.report_trade("002179", "sell", 2, price, bucket="core", **options)

    def test_thresholds_are_strict_and_opt_in(self):
        for price, gap, review in ((30.6, .015, False), (30.9, .015, False),
                                   (30.91, .02, False), (31.2, .02, False), (31.21, .02, True)):
            with self.subTest(price=price):
                terms = buyback_terms(self.rule, price, 30, self.bars)
                self.assertEqual(terms["gap"], gap)
                self.assertEqual("review" in terms, review)
        self.assertEqual(buyback_terms({"buyback_gap_ratio": .022}, 32, 30, []), {"gap": .022})

    def test_preview_partial_fill_replay_correction_and_override(self):
        self.app.quotes["002179"] = {"timestamp": "20261214103000", "previous_close": 34.24}
        pv = self.sale(35.47, preview=True)
        self.assertEqual(pv["new_buyback_layer"]["profit_buyback"], 34.76)
        self.assertFalse(self.position["trade_history"])
        result = self.sale(35.47, expected_revision=pv["revision"])
        sid = result["recorded_trade"]["id"]
        self.app.quotes.clear()
        self.app.report_trade("002179", "buy", 1, 34.67, bucket="core", buyback_sell_ids=[sid])
        self.rule = self.position["reverse_t"]
        self.rule["buyback_gap_ratio"] = .01
        ledger = replay_position(self.position, as_of="2026-12-15")
        layer, = pending_buyback_layers(self.rule, ledger)
        self.assertEqual((layer["lots"], layer["profit_buyback"]), (1, 34.76))
        plan = build_reverse_t_plan(position=self.position, ledger=ledger, daily_series=self.bars,
                                    decision_date="2026-12-15")
        self.assertEqual(plan["price_plan"]["target_gap_ratio"], .02)
        self.rule["buyback_watch"] = {"prices": {sid: 34.67}}
        self.assertEqual(pending_buyback_layers(self.rule, ledger)[0]["profit_buyback"], 34.67)
        self.app.correct_trade("002179", sid, replacement={"price": 35})
        self.assertEqual(self.position["trade_history"][0]["buyback_terms"]["gap"], .01)

    def test_backfill_excludes_same_day_and_future_bars_and_stale_quotes(self):
        self.app.quotes["002179"] = {"timestamp": "20261214103000", "previous_close": 28}
        self.bars[-1]["close"] = 40
        pv = self.sale(31, trade_date="2026-12-11", preview=True)
        self.assertEqual(pv["recorded_trade"]["buyback_terms"]["previous_close"], 30)
        self.bars.pop(-2)
        with self.assertRaises(TradePreviewChanged):
            self.sale(31, trade_date="2026-12-11", expected_revision=pv["revision"])
        row = self.sale(31, trade_date="2026-12-11", preview=True)["new_buyback_layer"]
        self.assertTrue(row["review_only"])
        self.assertIn("前收缺失", row["review_reason"])

    def test_sell_signal_and_existing_sell_order_use_same_tier(self):
        quote = {"timestamp": "2026-12-14 10:00:00", "close": 31, "high": 32, "low": 30, "k": 77}
        args = dict(position=self.position, ledger=replay_position(self.position), daily_series=self.bars,
                    intraday_series=[dict(quote, timestamp="2026-12-14 09:50:00", k=85), quote],
                    decision_date="2026-12-14", execution_enabled=True)
        for order in (False, True):
            if order:
                self.position["pending_orders"] = [{"side": "sell", "limit_price": 31, "lots": 1}]
            price = build_reverse_t_plan(**args)["price_plan"]
            self.assertEqual((price["expected_buyback"], price["target_gap_ratio"]), (30.38, .02))

    def test_review_does_not_issue_executable_alert_or_change_legacy_batches(self):
        original = deepcopy(self.position)
        original["trade_history"] = [{"side": "sell", "lots": 1, "price": 31,
                                      "reported_at": "2026-12-10", "id": "older"}]
        self.assertEqual(pending_buyback_layers(self.rule, replay_position(original, as_of="2026-12-14"))[0]["profit_buyback"], 30.53)
        sale = self.sale(31.5)
        layer = sale["new_buyback_layer"]
        self.assertTrue(layer["review_only"])
        self.assertIn("平均振幅3.00%", layer["review_reason"])
        with patch.object(runner, "load_runtime_state", return_value={"tasks": {}}), \
             patch.object(runner, "mark_task_channel"), patch.object(notifier, "send_pushplus") as push:
            runner._send_buyback_watch_alerts(self.app.config, {"002179": {
                "price": 30.87, "timestamp": "20261214103000"}}, datetime(2026, 12, 14, 10, 30))
            push.assert_called_once()
            self.assertIn("不是买入指令", push.call_args.args[2])
            self.assertIn("平均振幅3.00%", push.call_args.args[2])
