"""Synthetic fixtures for a single price alert covering a buyback range."""
from datetime import datetime
import unittest
from unittest.mock import patch

from src import notifier, runner
from src.reverse_t_engine import build_reverse_t_plan, format_buyback_layer, pending_buyback_layers
from src.trade_ledger import replay_position


class BuybackRangeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 3, 11, 10, 15)
        self.rule = {
            "enabled": True,
            "max_lots_per_trade": 2,
            "buyback_watch": {
                "prices": {"a": 38.00, "b": 39.00, "c": 48.00},
                "reference_lows": {"c": 47.50},
            },
        }
        self.position = {
            "opening": {"as_of": "2026-03-02", "core_lots": 8, "cost_per_share": 30},
            "trade_history": [
                {"id": "a", "reported_at": "2026-03-04", "price": 40, "lots": 1, "side": "sell"},
                {"id": "b", "reported_at": "2026-03-05", "price": 41, "lots": 1, "side": "sell"},
                {"id": "c", "reported_at": "2026-03-10", "price": 50, "lots": 2, "side": "sell",
                 "buyback_terms": {"gap": 0.02}},
            ],
            "reverse_t": self.rule,
        }
        self.config = {
            "trade_plan": {"positions": {"009999": self.position}},
            "alert": {"channels": ["email", "pushplus"]},
            "symbols": [{"code": "009999", "name": "测试标的"}],
        }

    def test_reference_range_uses_one_upper_trigger_and_marks_gap_below(self):
        ledger = replay_position(self.position, as_of="2026-03-11")
        layer, *others = pending_buyback_layers(self.rule, ledger)
        self.assertIn("50.00 元 → 回补 47.50–48.00 元，2 手", format_buyback_layer(layer))
        self.assertEqual([r["profit_buyback"] for r in others], [39.00, 38.00])
        self.assertTrue(all("buyback_reference_low" not in r for r in others))
        for price in (49.50, 49.00, 48.01, 48.00, 47.75, 47.50, 47.49):
            with self.subTest(price=price), \
                    patch.object(runner, "load_runtime_state", return_value={"tasks": {}}), \
                    patch.object(runner, "mark_task_channel") as mark, \
                    patch.object(notifier, "send_email", return_value=True) as mail, \
                    patch.object(notifier, "send_pushplus", return_value=True) as push:
                runner._send_buyback_watch_alerts(
                    self.config, {"009999": {"price": price, "timestamp": "20260311101500"}}, self.now,
                )
                if price > 48.00:
                    mail.assert_not_called()
                    push.assert_not_called()
                    mark.assert_not_called()
                    continue
                for sender in (mail, push):
                    sender.assert_called_once()
                    content = sender.call_args.args[2]
                    self.assertIn("47.50–48.00 元，2 手", content)
                    self.assertEqual("已低于区间" in content, price < 47.50)
                self.assertEqual(mark.call_count, 2)
                self.assertTrue(all(call.args[0] == "buyback_watch:009999:c:48.00" for call in mark.call_args_list))

    def below_range_plan(self):
        return build_reverse_t_plan(
            position=self.position, ledger=replay_position(self.position, as_of="2026-03-11"),
            daily_series=[], decision_date="2026-03-11", execution_enabled=True,
            intraday_series=[{"timestamp": "2026-03-11 10:10:00", "close": 47.49,
                              "high": 48.10, "low": 47.40, "k": 50}],
        )

    def test_reference_low_is_display_only_and_expires_with_its_price(self):
        plan = self.below_range_plan()
        self.assertEqual(plan["price_plan"]["profit_buyback"], 48.00)
        self.assertEqual(plan["price_plan"]["buyback_reference_low"], 47.50)
        self.assertEqual(plan["decision"]["action"], "buyback_core")
        self.assertIn("已低于区间", plan["decision"]["summary"])
        del self.rule["buyback_watch"]["prices"]["c"]
        ledger = replay_position(self.position, as_of="2026-03-11")
        layers = pending_buyback_layers(self.rule, ledger)
        self.assertTrue(all("buyback_reference_low" not in row for row in layers))
        self.assertEqual(next(row["profit_buyback"] for row in layers if row["sell_trade_id"] == "c"), 49.00)

    def test_below_range_with_linked_order_preserves_actual_order_price(self):
        self.position["pending_orders"] = [{"id": "order", "side": "buy", "lots": 1,
                                            "limit_price": 47.75, "linked_sell_trade_id": "c"}]
        plan = self.below_range_plan()
        self.assertEqual(plan["price_plan"]["existing_order_price"], 47.75)
        self.assertEqual(plan["price_plan"]["buyback_reference_low"], 47.50)
        self.assertEqual(plan["decision"]["action"], "manage_existing_buyback")
        self.assertIn("已低于区间", plan["decision"]["summary"])
