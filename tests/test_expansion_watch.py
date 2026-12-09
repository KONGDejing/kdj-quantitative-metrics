from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src import expansion_watch, notifier, runner, runtime_state
from src.account_context import account_scope, current_account_id
from src.decision_engine import build_decision_plan, format_decision_plan
from src.expansion_watch import expansion_settings
from src.live_quotes import poll_quotes_once


def position():
    return {
        "strategy_mode": "expand_base", "stop_loss_exempt": True,
        "strategy_budget": 200000, "next_stage_base_lots": 15,
        "fundamental_gate": {"status": "pass"},
        "opening": {"as_of": "2026-10-01", "core_lots": 13, "cost_per_share": 32},
        "trade_history": [],
        "expansion_watch": {"enabled": True, "lower": 31, "upper": 32.5, "target_lots": 20},
    }


class ExpansionLimitTests(unittest.TestCase):
    def setUp(self):
        self.position = position()
        self.bars = [
            {"timestamp": day, "close": close, "open": close, "high": close + .3,
             "low": low, "k": k, "d": d, "j": k}
            for day, close, low, k, d in [("2026-11-30", 32.5, 32.1, 20, 25),
                                         ("2026-12-01", 31.8, 31.3, 12, 20),
                                         ("2026-12-02", 32.0, 31.5, 16, 15)]
        ]

    def plan(self, **kwargs):
        return build_decision_plan(symbol_code="002179", symbol_name="测试股票",
                                   latest_daily=self.bars[-1], daily_series=self.bars,
                                   position=self.position, decision_date="2026-12-03", **kwargs)

    def test_disabled_watch_leaves_old_strategy_unchanged(self):
        del self.position["expansion_watch"]
        self.assertIsNone(expansion_settings(self.position))
        self.assertEqual(self.plan()["decision"]["action"], "buy_core")

    def test_valid_signal_is_clipped_to_range_without_raising_position_stage(self):
        self.position["expansion_watch"]["upper"] = 32.03
        result = self.plan()
        self.assertEqual(result["decision"]["action"], "buy_core")
        self.assertEqual(result["decision"]["max_lots"], 2)
        self.assertEqual(result["price_plan"]["upper"], 32.03)
        self.assertEqual(result["after_action"]["core_lots"], 15)
        self.assertEqual(self.position["next_stage_base_lots"], 15)
        self.assertIn("新增扩仓：仅31.00—32.03元", format_decision_plan(result))

    def test_total_target_caps_tranche_and_cash_recalculation(self):
        self.position["expansion_watch"]["target_lots"] = 14
        result = self.plan()
        self.assertEqual(result["decision"]["max_lots"], 1)
        self.assertEqual(result["after_action"]["core_lots"], 14)
        self.assertIn("新增1手", result["decision"]["summary"])
        self.assertGreater(result["after_action"]["estimated_cash"], 150000)
        self.position["expansion_watch"]["target_lots"] = 13
        self.assertEqual(self.plan()["decision"]["max_lots"], 0)

    def test_both_outside_bounds_block_live_expansion_and_stale_quotes_do_too(self):
        for price in (30.99, 32.51, float("nan")):
            with self.subTest(price=price), patch.object(expansion_watch, "quote_fresh", return_value=True):
                result = self.plan(live_quote={"price": price, "timestamp": "20261203100000"})
                self.assertEqual(result["decision"]["max_lots"], 0)
                self.assertIsNone(result["price_plan"])
        with patch.object(expansion_watch, "quote_fresh", return_value=False):
            self.assertEqual(self.plan(live_quote={"price": 32})["decision"]["max_lots"], 0)

    def test_invalid_settings_fail_closed(self):
        for key, value in (("lower", 33), ("upper", float("nan")), ("target_lots", 20.5), ("target_lots", 0)):
            with self.subTest(key=key, value=value):
                self.position = position()
                self.position["expansion_watch"][key] = value
                result = self.plan()
                self.assertEqual(result["decision"]["max_lots"], 0)
                self.assertIn("EXPANSION_LIMITS", result["decision"]["reason_codes"])

    def test_final_exit_is_not_blocked_by_expansion_range(self):
        self.position["final_exit_target"] = 40
        self.bars[-1]["close"] = 40.1
        self.assertEqual(self.plan()["decision"]["action"], "sell_all_core")

    def test_formal_price_and_manual_new_order_outside_range_cannot_authorize_add(self):
        self.position["expansion_watch"]["upper"] = 31.9
        result = self.plan()
        self.assertEqual(result["decision"]["max_lots"], 0)
        self.position["pending_orders"] = [{"id": "new-buy", "side": "buy", "lots": 1,
                                           "limit_price": 32, "status": "open", "placed_at": "2026-12-03"}]
        result = self.plan()
        self.assertEqual(result["decision"]["action"], "review_limit_buy")
        self.assertEqual(self.position["pending_orders"][0]["status"], "open")

    def test_watch_does_not_bypass_signal_or_market_checks(self):
        for bar in self.bars:
            bar["k"] = 50
        self.assertEqual(self.plan()["decision"]["max_lots"], 0)
        self.bars[-2]["k"] = 12
        self.bars[-1]["k"] = 16
        self.assertEqual(self.plan(market_risk={"block_new_buys": True, "reasons": ["市场急跌"]})["decision"]["max_lots"], 0)

    def test_existing_buyback_above_expansion_range_is_not_blocked(self):
        self.position["trade_history"] = [{"id": "sale", "side": "sell", "lots": 1,
                                           "price": 36.45, "reported_at": "2026-12-02"}]
        self.position["reverse_t"] = {"enabled": True, "buyback_watch": {"prices": {"sale": 35.55}}}
        self.position["pending_orders"] = [{"id": "buyback", "side": "buy", "lots": 1,
                                           "limit_price": 35.55, "placed_at": "2026-12-03", "status": "open"}]
        result = self.plan()
        self.assertEqual(result["reverse_t"]["price_plan"]["profit_buyback"], 35.55)
        self.assertEqual(result["reverse_t"]["price_plan"]["existing_order_price"], 35.55)
        self.assertNotIn("EXPANSION_LIMITS", result["decision"].get("reason_codes", []))
        self.assertEqual(self.position["pending_orders"][0]["status"], "open")


class ExpansionNotificationTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 3, 10, 15)
        self.position = position()
        self.position["trade_history"] = [{"id": "sale", "side": "sell", "lots": 9,
                                           "price": 35, "reported_at": "2026-12-02"}]
        self.config = {"symbols": [{"code": "002179", "name": "测试股票"}],
                       "trade_plan": {"positions": {"002179": self.position}},
                       "alert": {"channels": ["email", "pushplus"]}}
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        def path():
            return Path(self.temp.name) / current_account_id() / "runtime.json"
        def load():
            return runtime_state.load_runtime_state(path=path())
        def mark(*args, **kwargs):
            return runtime_state.mark_task_channel(*args, **kwargs, path=path())
        self.patches = [patch.object(runner, "load_runtime_state", side_effect=load),
                        patch.object(runner, "mark_task_channel", side_effect=mark)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.mail = patch.object(notifier, "send_email", return_value=True).start()
        self.push = patch.object(notifier, "send_pushplus", return_value=True).start()
        self.plan = patch.object(runner, "_build_deterministic_plan", return_value={
            "decision": {"action": "hold", "summary": "止跌条件未满足"},
            "gates": [{"passed": False, "detail": "尚未止跌"}],
            "market": {"k": 40}, "signal_date": "2026-12-02",
        }).start()
        self.addCleanup(patch.stopall)

    def observe(self, price=32, stamp=None, config=None):
        runner._send_expansion_watch_alerts(config or self.config, {"002179": {
            "price": price, "timestamp": stamp or self.now.strftime("%Y%m%d%H%M%S")}}, self.now)

    def test_boundaries_daily_dedup_restart_and_next_day(self):
        initial = deepcopy(self.config)
        self.observe(32.51)
        self.observe(30.99)
        self.push.assert_not_called()
        self.observe(32.5)
        self.assertIn("真实持仓4手，原卖出待补9手", self.push.call_args.args[2])
        self.assertIn("新增扩仓余量7手", self.push.call_args.args[2])
        self.assertIn("尚未止跌", self.push.call_args.args[2])
        self.observe(31)
        self.assertEqual(self.push.call_count, 1)  # disk receipts, not module globals
        self.now += timedelta(days=1)
        self.observe(31)
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.config, initial)

    def test_channels_retry_independently_after_rebound_without_false_buy_claim(self):
        self.push.side_effect = [False, True]
        self.observe(32)
        self.observe(32.7)
        self.assertEqual((self.mail.call_count, self.push.call_count), (1, 2))
        self.assertIn("此前已进入", self.push.call_args.args[2])
        self.assertIn("当前已离开区间，暂不新增扩仓", self.push.call_args.args[2])
        self.observe(32)
        self.assertEqual(self.push.call_count, 2)

    def test_sender_exception_is_recorded_and_retried(self):
        self.push.side_effect = [RuntimeError("offline"), True]
        self.observe()
        self.observe()
        self.assertEqual(self.push.call_count, 2)
        self.assertEqual(self.mail.call_count, 1)

    def test_missing_formal_data_does_not_swallow_price_event(self):
        self.plan.side_effect = RuntimeError("formal data unavailable")
        self.observe()
        self.assertIn("暂不能确定可买手数", self.push.call_args.args[2])

    def test_bad_quotes_closed_session_disabled_removed_or_complete_target_do_not_notify(self):
        for stamp in ("20261202101500", "20261203100000", "20261203103000", "bad"):
            self.observe(stamp=stamp)
        for price in (0, float("nan"), float("inf")):
            self.observe(price)
        for hour in (8, 12, 16):
            self.now = self.now.replace(hour=hour)
            self.observe()
        self.now = datetime(2026, 12, 5, 10, 15)  # weekend
        self.observe()
        self.now = datetime(2026, 12, 3, 10, 15)
        self.position["expansion_watch"]["enabled"] = False
        self.observe()
        self.position["expansion_watch"]["enabled"] = True
        self.config["symbols"] = []
        self.observe()
        self.config["symbols"] = [{"code": "002179"}]
        self.position["expansion_watch"]["target_lots"] = 13  # pending is not new room
        self.observe()
        self.push.assert_not_called()

    def test_accounts_have_independent_receipts_and_only_configured_accounts_notify(self):
        for account in ("alice", "bob"):
            with account_scope(account):
                self.observe()
        self.assertEqual(self.push.call_count, 2)
        with account_scope("alice"):
            self.observe()
        self.assertEqual(self.push.call_count, 2)
        other = deepcopy(self.config)
        del other["trade_plan"]["positions"]["002179"]["expansion_watch"]
        with account_scope("brother"):
            self.observe(config=other)
        self.assertEqual(self.push.call_count, 2)

    def test_independent_quote_loop_is_wired_without_model_or_candle_fetch(self):
        fake = SimpleNamespace(config=self.config, symbols=self.config["symbols"], update_quotes=lambda *a, **k: None)
        quotes = {"002179": {"price": 32, "timestamp": self.now.strftime("%Y%m%d%H%M%S")}}
        with patch("src.state.state", fake), patch("src.live_quotes.datetime") as clock, \
             patch("src.market_risk.refresh_market_risk"), \
             patch.object(runner, "_maybe_send_observation_exit_alerts"), \
             patch.object(runner, "_send_buyback_watch_alerts"), \
             patch.object(runner, "_send_expansion_watch_alerts") as alert:
            clock.now.return_value = self.now
            poll_quotes_once(shared_quotes=quotes)
            alert.assert_called_once_with(self.config, quotes, self.now)


if __name__ == "__main__":
    unittest.main()
