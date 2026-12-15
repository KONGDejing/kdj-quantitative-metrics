from __future__ import annotations

import unittest
from datetime import datetime
from threading import Event
from unittest.mock import Mock, patch

import pandas as pd
import requests

from src import data_provider as provider
from src.runner import _minute_bar_complete


def bar(stamp, opening=10, close=11, high=12, low=9, volume=30):
    return [stamp, opening, close, high, low, volume, "unused"]


class TencentMinuteTests(unittest.TestCase):
    def fetch(self, rows, at="2026-03-11 15:02", period="10"):
        with patch.object(provider.requests, "get") as get:
            get.return_value.json.return_value = {"code": 0, "data": {"sz009999": {"m5": rows}}}
            result = provider._fetch_tencent_minute("009999", period, now=datetime.fromisoformat(at))
            self.assertEqual(get.call_args.kwargs["params"]["param"], "sz009999,m5,,480")
            return result

    def test_orders_deduplicates_and_combines_ohlcv_in_each_session(self):
        rows = [bar("20260311" + t) for t in ("0935", "0940", "1125", "1130", "1305", "1310", "1455")]
        rows += [bar("202603111500", 11, 13, 14, 8, 20)]
        result = self.fetch([*reversed(rows), rows[0]])
        self.assertEqual(result.attrs["data_source"], "tencent_5m_to_10m")
        self.assertEqual(result["datetime"].str[-8:].tolist(), ["09:40:00", "11:30:00", "13:10:00", "15:00:00"])
        self.assertEqual(result.iloc[-1].tolist()[1:], [10, 13, 14, 8, 50])

    def test_missing_halves_never_bridge_gaps_lunch_or_overnight(self):
        rows = [bar(t) for t in (
            "202603101455", "202603110940", "202603110945", "202603111000",
            "202603111125", "202603111310", "202603111455", "202603111500",
        )]
        self.assertEqual(self.fetch(rows)["datetime"].tolist(), ["2026-03-11 15:00:00"])

    def test_forming_bar_stays_unconfirmed_until_its_real_end(self):
        now = "2026-03-11 09:33"
        data = self.fetch([bar("202603110935")], now)
        end = data.iloc[-1]["datetime"]
        self.assertEqual(end, "2026-03-11 09:40:00")
        self.assertFalse(_minute_bar_complete(end, datetime.fromisoformat(now)))
        with self.assertRaises(ValueError):
            self.fetch([bar("202603110935")], "2026-03-11 09:41")

    def test_unusable_rows_and_future_values_are_discarded(self):
        rows = [None, [], bar("bad"), bar("202603111200"), bar("202603111407"),
                bar("202603111430", volume=-1), bar("202603111435", high=8),
                bar("202603111440", close="nan"), bar("202603111445", low="inf"),
                bar("202603120935"), bar("202603111500")]
        data = self.fetch(rows, period="5")
        self.assertEqual(data.attrs["data_source"], "tencent_5m")
        self.assertEqual(data["datetime"].tolist(), ["2026-03-11 15:00:00"])

    def test_stale_data_is_not_a_completed_candle(self):
        morning = [bar("202603111125"), bar("202603111130")]
        self.assertEqual(len(self.fetch(morning, "2026-03-11 12:45")), 1)
        with self.assertRaises(ValueError):
            self.fetch(morning, "2026-03-11 13:11")
        with self.assertRaises(ValueError):
            self.fetch([bar("202603101455"), bar("202603101500")])

    def test_refuses_wrong_symbol_error_response_and_unsupported_period(self):
        with patch.object(provider.requests, "get") as get:
            for payload in ({"code": -1}, {"data": {"sh609999": {"m5": [bar("202603111500")]}}}, {}):
                get.return_value.json.return_value = payload
                with self.assertRaises(ValueError):
                    provider._fetch_tencent_minute("009999", "5")
            get.reset_mock()
            with self.assertRaises(ValueError):
                provider._fetch_tencent_minute("009999", "30")
            get.assert_not_called()


class LiveFallbackTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(provider, "_retry_after", {}))
        self.now = datetime(2026, 3, 11, 15, 2)

    def test_prefers_primary_then_sina_then_tencent(self):
        ak = Mock()
        primary = ak.index_zh_a_hist_min_em
        frame = pd.DataFrame([{"close": 10}])
        frame.attrs["data_source"] = "tencent_5m_to_10m"
        with patch.object(provider, "_fetch_sina_minute", return_value=frame) as sina, \
                patch.object(provider, "_fetch_tencent_minute", return_value=frame) as tencent:
            primary.return_value = frame
            provider._fetch_minute(ak, "009999", "10", self.now, self.now)
            sina.assert_not_called()
            primary.return_value = pd.DataFrame()
            provider._fetch_minute(ak, "009999", "10", self.now, self.now)
            sina.assert_called_once_with("009999", "10")
            tencent.assert_not_called()
            sina.side_effect = requests.ReadTimeout()
            provider._fetch_minute(ak, "009999", "10", self.now, self.now)
            tencent.assert_called_once_with("009999", "10")

    def test_slow_provider_cools_down_then_recovers(self):
        release = Event()
        ready = pd.DataFrame([{"close": 10}])
        try:
            with patch.object(provider, "_LIVE_WAIT_SECONDS", 0.02):
                self.assertIsNone(provider._try_live_source("eastmoney", lambda: release.wait(5)))
        finally:
            release.set()
        healthy = Mock(return_value=ready)
        self.assertIsNone(provider._try_live_source("eastmoney", healthy))
        healthy.assert_not_called()
        self.assertIs(provider._try_live_source("sina", healthy), ready)
        provider._retry_after["eastmoney"] = 0
        self.assertIs(provider._try_live_source("eastmoney", healthy), ready)

    def test_connection_failure_does_not_retry_the_same_host(self):
        ak = Mock()
        ak.index_zh_a_hist.side_effect = requests.ConnectionError()
        self.assertIsNone(provider._try_live_source("eastmoney", lambda: provider._fetch_daily(ak, "000300")))
        ak.stock_zh_a_hist.assert_not_called()
