import tempfile
import unittest
from datetime import datetime
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src import notifier, runner, runtime_state
from src.state import AppState
from src.trade_ledger import replay_position
from src.reverse_t_engine import build_reverse_t_plan
from threading import Lock


class BuybackWatchTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 19, 10, 15)
        self.position = {
            "opening": {"as_of": "2026-10-01", "core_lots": 6, "cost_per_share": 31},
            "trade_history": [
                {"id": key, "reported_at": day, "price": price, "lots": 1, "side": "sell"}
                for key, day, price in [("a", "2026-10-29", 33.99), ("b", "2026-11-02", 34),
                                        ("c", "2026-11-17", 33.99)]
            ],
            "reverse_t": {"enabled": True, "max_lots_per_trade": 2, "buyback_watch": {
                "target_position_lots": 6, "prices": {"a": 33.28, "b": 33.29, "c": 33.28},
            }},
        }
        self.config = {"trade_plan": {"positions": {"002179": self.position}},
                       "alert": {"channels": ["email", "pushplus"]},
                       "symbols": [{"code": "002179", "name": "中航光电"}]}

    def observe(self, price, stamp="20261119101500"):
        runner._send_buyback_watch_alerts(
            self.config, {"002179": {"price": price, "timestamp": stamp}}, self.now,
        )

    def test_quote_thresholds_group_ties_retry_failed_channel_and_ignore_stale_goal(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            with patch.object(runner, "load_runtime_state", partial(runtime_state.load_runtime_state, path=path)), \
                 patch.object(runner, "mark_task_channel", partial(runtime_state.mark_task_channel, path=path)), \
                 patch.object(notifier, "send_email", return_value=True) as mail, \
                 patch.object(notifier, "send_pushplus", side_effect=[False, True, True, True]) as push:
                self.observe(33.30)
                self.observe(33.28, "20261119100000")
                mail.assert_not_called()
                self.observe(33.29)
                self.assertIn("11-02 卖出 34.00 元 → 回补 33.29 元", mail.call_args.args[2])
                self.observe(33.30)
                self.assertIn("此前已到价", push.call_args.args[2])
                self.assertEqual((mail.call_count, push.call_count), (1, 2))
                self.observe(33.28)
                self.assertEqual(mail.call_args.args[2].count("回补 33.28 元"), 2)
                self.assertNotIn("11-02", mail.call_args.args[2])
                self.observe(33.20)
                self.assertEqual((mail.call_count, push.call_count), (2, 3))
                self.position["reverse_t"]["buyback_watch"]["target_position_lots"] = 3
                self.now = datetime(2026, 11, 20, 10, 15)
                self.observe(33.20, "20261120101500")
                self.assertEqual((mail.call_count, push.call_count), (3, 4))
                self.assertIn("当前持仓 3 手，回补后恢复 6 手，待回补 3 手", push.call_args.args[2])
                self.assertNotIn("持仓已达阶段目标", push.call_args.args[2])

    def test_formula_layers_without_price_overrides_reach_wechat(self):
        del self.position["reverse_t"]["buyback_watch"]
        self.config["alert"]["channels"] = ["pushplus"]
        with patch.object(runner, "load_runtime_state", return_value={"tasks": {}}), \
             patch.object(runner, "mark_task_channel"), patch.object(notifier, "send_pushplus", return_value=True) as push:
            self.observe(33.50)
            push.assert_not_called()
            self.observe(33.49)
            self.assertIn("11-02 卖出 34.00 元 → 回补 33.49 元", push.call_args.args[2])

    def test_review_layer_is_wechat_only_and_once_across_days(self):
        watch = self.position["reverse_t"]["buyback_watch"]
        watch["review_only"] = {"b": "2026-11-19"}
        self.position["pending_orders"] = [{"id": "old", "side": "buy", "lots": 1,
            "limit_price": 33.40, "status": "open", "placed_at": "2026-11-19",
            "linked_sell_trade_id": "b"}]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            with patch.object(runner, "load_runtime_state", partial(runtime_state.load_runtime_state, path=path)), \
                 patch.object(runner, "mark_task_channel", partial(runtime_state.mark_task_channel, path=path)), \
                 patch.object(notifier, "send_email") as mail, \
                 patch.object(notifier, "send_pushplus", side_effect=[False, True]) as push:
                self.observe(33.30)  # Neither at target nor a live buy order for this layer.
                self.observe(33.29, "20261119100000")  # Stale quotes never trigger.
                push.assert_not_called()
                self.observe(33.29)
                self.assertIn("不是买入指令", push.call_args.args[2])
                self.observe(33.30)
                self.assertIn("此前已到价，当前已回升", push.call_args.args[2])
                self.now = datetime(2026, 11, 20, 10, 15)
                self.observe(33.29, "20261120101500")
                self.assertEqual(push.call_count, 2)
                mail.assert_not_called()

    def test_review_layer_cannot_generate_a_buyback_plan(self):
        self.position["reverse_t"]["buyback_watch"]["review_only"] = {"a": "2026-11-19", "b": "2026-11-19", "c": "2026-11-19"}
        plan = build_reverse_t_plan(
            position=self.position,
            ledger=replay_position(self.position, as_of="2026-11-19", strict=True),
            daily_series=[{"date": "2026-11-18", "close": 34, "high": 35, "low": 33}],
            intraday_series=[{"timestamp": "2026-11-19 10:10:00", "close": 33.20,
                              "high": 33.3, "low": 33.20, "k": 30}],
            decision_date="2026-11-19", execution_enabled=True,
        )
        self.assertEqual(plan["decision"]["action"], "review_core_buyback")
        self.assertEqual(plan["decision"]["max_lots"], 0)
        self.assertEqual(len(plan["price_plan"]["buyback_layers"]), 3)

    def test_recorded_fill_removes_its_sale_from_combined_pnl(self):
        state = AppState.__new__(AppState)
        state._lock = Lock()
        state.config = self.config
        with patch("src.state.save_config"), patch("src.state.datetime") as clock:
            clock.now.return_value = self.now
            state.report_trade("002179", "buy", 1, price=33.29, bucket="core")
        ledger = replay_position(self.position, as_of="2026-11-19")
        self.assertEqual([b["sell_trade_id"] for b in ledger["pending_core_buyback_batches"]], ["c", "a"])
        fake = SimpleNamespace(symbols=self.config["symbols"], series={"002179": {"1d": [
            {"date": "2026-11-18", "close": 34}, {"date": "2026-11-19", "close": 33.3},
        ]}})
        with patch.object(runner, "state", fake):
            text = runner._format_daily_portfolio_pnl(runner._build_daily_portfolio_pnl(self.config, "2026-11-19"))
        self.assertLess(text.index("今日合计"), text.index("待回补清单"))
        self.assertIn("持仓 4 手，回补后恢复 6 手，待回补 2 手", text)
        self.assertIn("2026-10-29 卖出 33.99 元 → 回补 33.28 元", text)
        self.assertIn("2026-11-17 卖出 33.99 元 → 回补 33.28 元", text)
        self.assertNotIn("33.29 元", text)

    def test_stale_watch_goal_cannot_block_outstanding_buybacks(self):
        self.position["reverse_t"]["buyback_watch"]["target_position_lots"] = 3
        for existing_order in (False, True):
            with self.subTest(existing_order=existing_order):
                if existing_order:
                    self.position["pending_orders"] = [{
                        "id": "buy-b", "side": "buy", "status": "open", "lots": 1,
                        "limit_price": 33.29, "linked_sell_trade_id": "b",
                    }]
                plan = build_reverse_t_plan(
                    position=self.position,
                    ledger=replay_position(self.position, as_of="2026-11-19", strict=True),
                    daily_series=[{"date": "2026-11-18", "close": 34, "high": 35, "low": 33}],
                    intraday_series=[{"timestamp": "2026-11-19 10:10:00", "close": 33.29,
                                      "high": 33.5, "low": 33.29, "k": 30}],
                    decision_date="2026-11-19", execution_enabled=True,
                )
                self.assertEqual(plan["buyback_restore_lots"], 6)
                self.assertEqual(plan["decision"]["status"], "executable")
                self.assertEqual(plan["decision"]["action"],
                                 "manage_existing_buyback" if existing_order else "buyback_core")
                self.assertEqual(plan["decision"]["max_lots"], 1)


class CompleteBuybackListTests(unittest.TestCase):
    def setUp(self):
        self.position = {
            "opening": {"as_of": "2026-10-01", "core_lots": 13, "cost_per_share": 31},
            "trade_history": [
                {"id": key, "reported_at": day, "price": price, "lots": 1, "side": "sell"}
                for key, day, price in [
                    ("a", "2026-10-29", 33.46), ("b", "2026-10-29", 33.70),
                    ("c", "2026-10-29", 33.99), ("d", "2026-11-02", 33.91),
                    ("e", "2026-11-27", 34.43), ("f", "2026-11-27", 34.30),
                    ("g", "2026-11-27", 33.47), ("h", "2026-11-30", 35.56),
                ]
            ],
            "reverse_t": {"enabled": True, "buyback_gap_ratio": 0.015, "buyback_watch": {
                "target_position_lots": 10,
                "prices": {"a": 32.76, "b": 32.99, "c": 33.28, "d": 33.20},
            }},
        }
        self.config = {"trade_plan": {"positions": {"002179": self.position}},
                       "symbols": [{"code": "002179", "name": "中航光电"}]}

    def report(self):
        fake = SimpleNamespace(symbols=self.config["symbols"], series={"002179": {"1d": [
            {"date": "2026-11-27", "close": 34.66}, {"date": "2026-11-30", "close": 36},
        ]}})
        with patch.object(runner, "state", fake):
            return runner._build_daily_portfolio_pnl(self.config, "2026-11-30")

    def fill(self, side, lots, price):
        state = AppState.__new__(AppState)
        state._lock = Lock()
        state.config = self.config
        with patch("src.state.save_config"), patch("src.state.datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 30, 14, 30)
            state.report_trade("002179", side, lots, price=price, bucket="core")

    def test_all_eight_layers_and_restore_goal_come_from_ledger(self):
        report = self.report()
        row = report["rows"][0]
        self.assertEqual((row["lots"], row["buyback_goal"]), (5, 13))
        self.assertEqual(sum(layer["lots"] for layer in row["buyback_watch"]), 8)
        self.assertEqual([layer["profit_buyback"] for layer in row["buyback_watch"]],
                         [35.02, 33.91, 33.78, 33.28, 33.20, 32.99, 32.96, 32.76])
        text = runner._format_daily_portfolio_pnl(report)
        self.assertIn("持仓 5 手，回补后恢复 13 手，待回补 8 手", text)
        self.assertEqual(text.count(" → 回补 "), 8)
        self.assertNotIn("阶段目标 10", text)

    def test_no_custom_watch_still_lists_every_formula_layer(self):
        del self.position["reverse_t"]["buyback_watch"]
        row = self.report()["rows"][0]
        self.assertEqual(row["buyback_goal"], 13)
        self.assertEqual(len(row["buyback_watch"]), 8)
        self.assertEqual(row["buyback_watch"][0]["profit_buyback"], 35.02)

    def test_new_sale_automatically_appears_without_price_override(self):
        self.fill("sell", 1, 36.60)
        row = self.report()["rows"][0]
        self.assertEqual((row["lots"], row["buyback_goal"]), (4, 13))
        self.assertEqual(sum(layer["lots"] for layer in row["buyback_watch"]), 9)
        self.assertEqual(row["buyback_watch"][0]["profit_buyback"], 36.05)

    def test_formula_fill_closes_matching_sale_not_newest_sale(self):
        self.fill("buy", 1, 33.91)
        self.assertEqual(self.position["trade_history"][-1]["buyback_sell_ids"], ["e"])
        row = self.report()["rows"][0]
        self.assertEqual((row["lots"], row["buyback_goal"]), (6, 13))
        self.assertEqual(sum(layer["lots"] for layer in row["buyback_watch"]), 7)
        remaining_ids = [layer["sell_trade_id"] for layer in row["buyback_watch"]]
        self.assertNotIn("e", remaining_ids)
        self.assertIn("h", remaining_ids)

    def test_partial_fill_reduces_lots_then_full_buyback_empties_list(self):
        self.position["opening"]["core_lots"] = 14
        self.position["trade_history"][4]["lots"] = 2
        self.fill("buy", 1, 33.91)
        row = self.report()["rows"][0]
        self.assertEqual((row["lots"], row["buyback_goal"]), (6, 14))
        self.assertEqual(sum(layer["lots"] for layer in row["buyback_watch"]), 8)
        self.assertEqual(next(layer["lots"] for layer in row["buyback_watch"]
                              if layer["sell_trade_id"] == "e"), 1)
        self.fill("buy", 8, 31)
        report = self.report()
        row = report["rows"][0]
        self.assertEqual((row["lots"], row["buyback_goal"]), (14, 14))
        self.assertEqual(row["buyback_watch"], [])
        self.assertIn("本轮清单已全部回补", runner._format_daily_portfolio_pnl(report))
