import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pandas as pd

from src import shared_market


class SharedMarketTests(unittest.TestCase):
    def setUp(self):
        shared_market._cache.clear()

    def tearDown(self):
        shared_market._cache.clear()

    def test_parallel_accounts_fetch_identical_raw_bars_once(self):
        source = pd.DataFrame([{"close": 10}])
        with patch("src.shared_market.data_provider.safe_fetch_kline", return_value=source) as fetch:
            with ThreadPoolExecutor(max_workers=8) as pool:
                frames = list(pool.map(lambda _: shared_market.safe_fetch_kline("600498", "10m"), range(16)))
            self.assertEqual(fetch.call_count, 1)
            frames[0].loc[0, "close"] = 99
            self.assertEqual(frames[1].loc[0, "close"], 10)
            self.assertEqual(source.loc[0, "close"], 10)

    def test_expired_data_and_failures_are_retried(self):
        with patch("src.shared_market.time.monotonic", return_value=100), patch(
            "src.shared_market.data_provider.safe_fetch_kline", return_value=None
        ) as fetch:
            shared_market.safe_fetch_kline("600498", "10m")
            shared_market.safe_fetch_kline("600498", "10m")
            self.assertEqual(fetch.call_count, 2)
        with patch("src.shared_market.data_provider.safe_fetch_kline", return_value=pd.DataFrame([{"close": 10}])) as fetch:
            with patch("src.shared_market.time.monotonic", return_value=100):
                shared_market.safe_fetch_kline("600498", "10m")
            with patch("src.shared_market.time.monotonic", return_value=120):
                shared_market.safe_fetch_kline("600498", "10m")
            self.assertEqual(fetch.call_count, 2)

    def test_quote_union_is_reused_by_each_account_subset(self):
        with patch("src.shared_market.is_session_date", return_value=False), patch("src.shared_market.data_provider.fetch_realtime_quotes", return_value={
            "600498": {"price": 10}, "002179": {"price": 20}
        }) as fetch:
            shared_market.fetch_realtime_quotes(["600498", "002179"])
            alice = shared_market.fetch_realtime_quotes(["600498"])
            bob = shared_market.fetch_realtime_quotes(["002179"])
            self.assertEqual(set(alice), {"600498"})
            self.assertEqual(set(bob), {"002179"})
            self.assertEqual(fetch.call_count, 1)


if __name__ == "__main__":
    unittest.main()
