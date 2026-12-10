from copy import deepcopy
from datetime import datetime
from threading import Lock
import unittest
from unittest.mock import patch

from src.state import AppState, DuplicateTradeError, TradePreviewChanged


class TradeBackfillTests(unittest.TestCase):
    def setUp(self):
        self.app = AppState.__new__(AppState)
        self.app._lock = Lock()
        self.position = {
            "opening": {"as_of": "2026-12-01", "core_lots": 4, "cost_per_share": 30},
            "trade_history": [
                {"id": "old", "side": "sell", "lots": 1, "price": 35, "reported_at": "2026-12-02"},
                {"id": "today", "side": "sell", "lots": 1, "price": 36, "reported_at": "2026-12-10 10:00:00"},
            ],
            "reverse_t": {"enabled": True},
            "stop_loss_exempt": True,
        }
        self.app.config = {"trade_plan": {"positions": {"002179": self.position}}}
        clock = patch("src.state.datetime").start()
        clock.now.return_value = datetime(2026, 12, 10, 11, 50)
        self.save = patch("src.state.save_config").start()
        self.addCleanup(patch.stopall)

    def test_preview_and_backfill_validate_full_timeline_and_dates(self):
        prior = deepcopy(self.app.config)
        fields = dict(price=34.5, bucket="core", trade_date="2026-12-08", buyback_sell_ids=["old"])
        result = self.app.report_trade("002179", "buy", 1, preview=True, **fields)
        self.save.assert_not_called()
        self.assertEqual(self.app.config, prior)
        self.assertEqual(result["recorded_trade"]["reported_at"], "2026-12-08")
        self.assertEqual(result["recorded_trade"]["recorded_at"], "2026-12-10 11:50:00")
        self.assertEqual(result["matched_buybacks"][0]["sell_trade_id"], "old")
        self.assertEqual(result["last_report"]["id"], "today")
        self.assertEqual(result["ledger"]["total_lots"], 3)
        self.assertEqual(result["ledger"]["sellable_lots_today"], 3)
        self.assertEqual(result["ledger"]["locked_t1_lots"], 0)
        self.app.report_trade("002179", "buy", 1, expected_revision=result["revision"], **fields)
        self.save.assert_called_once()
        self.assertEqual([x["reported_at"][:10] for x in self.position["trade_history"]], ["2026-12-02", "2026-12-08", "2026-12-10"])
        self.assertEqual(self.app.trade_ledgers("002179", as_of="2026-12-08")["002179"]["locked_t1_lots"], 1)
        with self.assertRaises(DuplicateTradeError):
            self.app.report_trade("002179", "buy", 1, **fields)

    def test_racing_change_invalidates_preview(self):
        fields = dict(price=34.5, bucket="core", trade_date="2026-12-08")
        preview = self.app.report_trade("002179", "buy", 1, preview=True, **fields)
        self.app.report_trade("002179", "buy", 1, price=34, bucket="core")
        with self.assertRaises(TradePreviewChanged):
            self.app.report_trade("002179", "buy", 1, expected_revision=preview["revision"], **fields)
        self.assertEqual(self.save.call_count, 1)

    def test_rejects_dates_and_future_or_exhausted_links(self):
        for day in ("2026-12-11", "2026-12-06", "2026-11-30", "bad"):
            with self.subTest(day=day), self.assertRaises(ValueError):
                self.app.report_trade("002179", "buy", 1, price=34.5, bucket="core", trade_date=day)
        with self.assertRaises(ValueError):
            self.app.report_trade("002179", "buy", 1, price=34.5, bucket="core",
                                  trade_date="2026-12-08", buyback_sell_ids=["today"])
        self.save.assert_not_called()

    def test_backfill_must_not_invalidate_a_later_sell(self):
        with self.assertRaisesRegex(ValueError, "T\\+1"):
            self.app.report_trade("002179", "sell", 3, price=35, bucket="core", trade_date="2026-12-08", preview=True)
        self.save.assert_not_called()
