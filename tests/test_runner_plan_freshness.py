from __future__ import annotations

from datetime import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from src import runner


def daily_frame(last_day: str) -> pd.DataFrame:
    rows = []
    for index in range(12):
        day = f"2026-08-{index + 14:02d}" if index < 11 else last_day
        close = 30.0 + index / 10
        rows.append({
            "date": day,
            "open": close - 0.1,
            "high": close + 0.2,
            "low": close - 0.2,
            "close": close,
        })
    data = pd.DataFrame(rows)
    data.attrs["data_source"] = "tencent_daily"
    return data


class NextDayPlanFreshnessTests(unittest.TestCase):
    def fake_state(self) -> SimpleNamespace:
        fake = SimpleNamespace(
            config={
                "kdj": {"n": 9, "m1": 3, "m2": 3},
                "trade_plan": {"positions": {"002179": {
                    "strategy_mode": "long_term",
                    "opening": {"as_of": "2026-08-17", "core_lots": 1, "cost_per_share": 30},
                }}},
            },
            symbols=[{"code": "002179", "name": "中航光电"}],
            latest={},
            series={},
        )
        fake.update_latest = lambda code, timeframe, value: fake.latest.setdefault(code, {}).__setitem__(timeframe, value)
        fake.update_series = lambda code, timeframe, value: fake.series.setdefault(code, {}).__setitem__(timeframe, value)
        return fake

    def test_previous_session_bar_blocks_post_close_plan(self) -> None:
        fake = self.fake_state()
        with patch.object(runner, "state", fake), patch.object(
            runner, "safe_fetch_kline", return_value=daily_frame("2026-08-25")
        ):
            ready = runner._refresh_formal_daily_for_plan("2026-08-26")

        self.assertFalse(ready)
        self.assertEqual(fake.latest, {})

    def test_same_day_bar_allows_plan_and_records_source(self) -> None:
        fake = self.fake_state()
        with patch.object(runner, "state", fake), patch.object(
            runner, "safe_fetch_kline", return_value=daily_frame("2026-08-26")
        ):
            ready = runner._refresh_formal_daily_for_plan("2026-08-26")

        self.assertTrue(ready)
        latest = fake.latest["002179"]["1d"]
        self.assertEqual(latest["timestamp"], "2026-08-26")
        self.assertEqual(latest["data_source"], "tencent_daily")

    def test_held_stock_missing_from_watchlist_is_still_planned(self) -> None:
        fake = self.fake_state()
        fake.config["price_alerts"] = {"300547": {"name": "川环科技"}}
        fake.config["trade_plan"]["positions"]["300547"] = {
            "opening": {
                "as_of": "2026-08-17",
                "core_lots": 0,
                "t_lots": 0,
                "cost_per_share": 0,
            },
            "trade_history": [{
                "side": "buy",
                "bucket": "core",
                "lots": 1,
                "price": 24.58,
                "fee": 5,
                "reported_at": "2026-08-26 10:30:00",
            }],
        }

        with patch.object(runner, "state", fake):
            symbols = runner._symbols_for_next_day_plan(fake.config, "2026-08-26")

        self.assertEqual(
            symbols,
            [
                {"code": "002179", "name": "中航光电"},
                {"code": "300547", "name": "川环科技"},
            ],
        )

    def test_flat_stock_missing_from_watchlist_stays_deleted(self) -> None:
        fake = self.fake_state()
        fake.config["trade_plan"]["positions"]["300547"] = {
            "opening": {
                "as_of": "2026-08-17",
                "core_lots": 0,
                "t_lots": 0,
                "cost_per_share": 0,
            },
            "trade_history": [],
        }

        with patch.object(runner, "state", fake):
            symbols = runner._symbols_for_next_day_plan(fake.config, "2026-08-26")

        self.assertEqual(symbols, [{"code": "002179", "name": "中航光电"}])

    def add_flat_watchlist_positions(self, fake: SimpleNamespace) -> None:
        # A same-day exit, a flat position with only a pending reverse-T layer,
        # and an unfilled buy order must not trigger a next-day T+1 plan.
        for code, exit_trade in (("600498", True), ("600584", False)):
            fake.symbols.append({"code": code, "name": code})
            fake.config["trade_plan"]["positions"][code] = {
                "opening": {"as_of": "2026-08-17", "core_lots": 1, "cost_per_share": 30},
                "trade_history": [{"id": code, "side": "sell", "lots": 1, "price": 31,
                                   "position_exit": exit_trade, "reported_at": "2026-08-26"}],
            }
        fake.symbols.append({"code": "000938", "name": "未成交自选"})
        fake.config["trade_plan"]["positions"]["000938"] = {
            "opening": {"as_of": "2026-08-17", "core_lots": 0, "cost_per_share": 0},
            "pending_orders": [{"side": "buy", "lots": 1, "limit_price": 31,
                                "placed_at": "2026-08-26", "status": "open"}],
        }

    def test_empty_watchlist_positions_need_no_formal_bars(self) -> None:
        fake = self.fake_state()
        self.add_flat_watchlist_positions(fake)
        with patch.object(runner, "state", fake), patch.object(
            runner, "safe_fetch_kline", side_effect=lambda code, period: daily_frame("2026-08-26") if code == "002179" else None
        ) as fetch:
            self.assertTrue(runner._refresh_formal_daily_for_plan("2026-08-26"))
            fetch.assert_called_once_with("002179", "1d")

    def test_flat_account_sends_no_plan_or_model_review(self) -> None:
        fake = self.fake_state()
        del fake.config["trade_plan"]["positions"]["002179"]
        self.add_flat_watchlist_positions(fake)
        fake.config["use_llm_advice"] = True
        with patch.object(runner, "state", fake), patch.object(runner, "datetime") as clock, \
             patch.object(runner, "_refresh_formal_daily_for_plan") as refresh, \
             patch.object(runner, "_build_deterministic_plan") as build, \
             patch.object(runner, "_deliver_persisted") as deliver, \
             patch.object(runner, "_generate_llm_advice") as review:
            clock.now.return_value = datetime(2026, 8, 26, 15, 20)
            runner._send_next_day_plan()
            for mock in (refresh, build, deliver, review):
                mock.assert_not_called()

    def test_next_day_message_and_review_only_include_held_stock(self) -> None:
        fake = self.fake_state()
        self.add_flat_watchlist_positions(fake)
        fake.config["use_llm_advice"] = True
        fake.config["alert"] = {"channels": ["pushplus"]}
        held = fake.symbols[0]
        plan = {"signal_date": "2026-08-26", "facts": {"ledger": {"total_lots": 1}}}
        with patch.object(runner, "state", fake), patch.object(runner, "datetime") as clock, \
             patch.object(runner, "_next_day_plan_sent_date", None), \
             patch.object(runner, "daily_close_confirmed", return_value=True), \
             patch.object(runner, "_refresh_formal_daily_for_plan", return_value=True) as refresh, \
             patch.object(runner, "_build_deterministic_plan", return_value=plan) as build, \
             patch.object(runner, "format_decision_plan", return_value="中航详细计划"), \
             patch.object(runner, "format_wechat_plan", return_value="中航微信简报"), \
             patch.object(runner, "task_complete", return_value=False), \
             patch.object(runner, "_deliver_persisted", return_value=True) as deliver, \
             patch.object(runner, "LLM_AVAILABLE", True), \
             patch.object(runner, "_generate_llm_advice", return_value={"provider": "codex_cli", "text": "中航风险复核"}) as review:
            clock.now.return_value = datetime(2026, 8, 26, 15, 20)
            runner._send_next_day_plan()
            refresh.assert_called_once_with("2026-08-26", symbols=[held])
            build.assert_called_once_with(held, fake.config, "2026-08-26", for_next_session=True)
            review.assert_called_once_with(held, fake.config, "2026-08-26", plan)
            self.assertEqual(deliver.call_count, 2)
            self.assertIn("中航微信简报", deliver.call_args_list[0].kwargs["channel_content"]["pushplus"])
            self.assertIn("中航风险复核", deliver.call_args_list[1].args[3])


if __name__ == "__main__":
    unittest.main()
