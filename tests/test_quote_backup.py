from datetime import datetime
import unittest
from unittest.mock import Mock, patch

from src.data_provider import fetch_sina_realtime_quotes
from src.shared_market import _quote_route


class QuoteBackupTests(unittest.TestCase):
    now = datetime(2026, 12, 10, 10, 20)

    def test_sina_uses_requested_identity_and_source_timestamp(self):
        fields = ["模拟股票", "35.50", "35.00", "35.75", "36.00", "34.80"] + ["0"] * 24 + ["2026-12-10", "10:19:59", "00"]
        payload = f'var hq_str_sz002179="{",".join(fields)}";\nvar hq_str_sz600001="{",".join(fields)}";'
        with patch("src.data_provider.requests.Session") as session:
            session.return_value.__enter__.return_value.get.return_value = Mock(status_code=200, content=payload.encode("gb18030"))
            quote = fetch_sina_realtime_quotes(["002179"])
        self.assertEqual(set(quote), {"002179"})
        self.assertEqual(quote["002179"]["timestamp"], "20261210101959")
        self.assertEqual(quote["002179"]["source"], "sina_realtime")
        self.assertAlmostEqual(quote["002179"]["change_ratio"], 0.75/35)

    @patch("src.shared_market.data_provider.fetch_sina_realtime_quotes")
    @patch("src.shared_market.data_provider.fetch_realtime_quotes")
    def test_only_missing_or_stale_use_backup(self, primary, backup):
        fresh = {"timestamp": "20261210101950", "price": 35.20}
        stale = {"timestamp": "20261209152000", "price": 35.00}
        primary.return_value = {"002179": fresh, "600498": stale}
        backup.return_value = {"600498": {**fresh, "source": "sina_realtime"}, "000938": stale}
        rows = _quote_route(["002179", "600498", "000938"], self.now)
        backup.assert_called_once_with(["600498", "000938"])
        self.assertEqual(rows["002179"], fresh)
        self.assertEqual(rows["600498"]["fallback_from"], "tencent_realtime")
        self.assertNotIn("000938", rows)

    @patch("src.shared_market.data_provider.fetch_sina_realtime_quotes", return_value={"002179": {"timestamp": "20261210103000", "price": 34}})
    @patch("src.shared_market.data_provider.fetch_realtime_quotes", side_effect=TimeoutError)
    def test_primary_failure_future_backup_does_not_trigger(self, primary, backup):
        self.assertEqual(_quote_route(["002179"], self.now), {})
