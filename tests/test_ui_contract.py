from __future__ import annotations

import re
import unittest
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parents[1]


class UiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = (BASE_DIR / "web" / "index.html").read_text(encoding="utf-8")
        cls.javascript = ((BASE_DIR / "web" / "app.js").read_text(encoding="utf-8")
                          + (BASE_DIR / "web" / "accounts.js").read_text(encoding="utf-8"))

    def test_every_javascript_element_id_exists_in_html(self) -> None:
        html_ids = set(re.findall(r'\bid=["\']([^"\']+)', self.html))
        javascript_ids = set(re.findall(r'getElementById\(["\']([^"\']+)', self.javascript))
        self.assertEqual(javascript_ids - html_ids, set())

    def test_every_button_has_a_listener_or_inline_handler(self) -> None:
        button_tags = re.finditer(r"<button\b[^>]*>", self.html)
        submit_forms = [
            (form.start("body"), form.end("body"))
            for form in re.finditer(r"<form\b(?P<attrs>[^>]*)>(?P<body>.*?)</form>", self.html, re.S)
            if re.search(r"\bonsubmit=", form.group("attrs"))
        ]
        direct_listeners = set(re.findall(
            r'getElementById\(["\']([^"\']+)["\']\)\.addEventListener', self.javascript
        ))
        for button in button_tags:
            tag = button.group(0)
            button_id = re.search(r'\bid=["\']([^"\']+)', tag)
            dynamic_class = "band-period-btn" in tag
            inline_handler = "onclick=" in tag
            form_handler = re.search(r'\btype=["\']submit["\']', tag) and any(
                start <= button.start() < end for start, end in submit_forms
            )
            self.assertTrue(
                inline_handler or form_handler or dynamic_class or (button_id and button_id.group(1) in direct_listeners),
                f"button has no handler: {tag}",
            )

    def test_relative_band_periods_are_not_hard_coded_dates(self) -> None:
        self.assertNotIn("全周期", self.html)
        self.assertNotIn('data-start="2010-01-01"', self.html)
        self.assertIn("initializeBandPeriods", self.javascript)
        self.assertIn("/api/band-analysis/periods", self.javascript)

    def test_write_controls_require_validated_token(self) -> None:
        for button_id in ("add-symbol", "trade-submit", "apply-correction", "delete-trade"):
            tag = re.search(rf'<button\b[^>]*\bid="{button_id}"[^>]*>', self.html)
            self.assertIsNotNone(tag)
            self.assertIn("data-write-action", tag.group(0))
            self.assertIn("disabled", tag.group(0))
        self.assertIn("initializeWriteAccess", self.javascript)
        self.assertIn("requireWriteAccess", self.javascript)
        self.assertIn("./scripts/show-write-token.sh", self.javascript)

    def test_latest_kdj_is_grouped_once_per_symbol(self) -> None:
        self.assertIn("for (const symbolInfo of data.symbols || [])", self.javascript)
        self.assertIn('timeframes["1d"]', self.javascript)
        self.assertIn('timeframes["10m"]', self.javascript)
        self.assertIn('timeframes["1d_est"]', self.javascript)
        self.assertIn('class="kdj-period-grid"', self.javascript)
        self.assertIn("liveQuoteHtml(quote)", self.javascript)
        self.assertIn("showPrice: false", self.javascript)
        self.assertIn("estimatedItem: estimatedDaily", self.javascript)
        self.assertIn("括号=盘中折算日线", self.javascript)

    def test_live_badge_uses_market_timestamp_not_browser_clock(self) -> None:
        self.assertIn("liveStatusText(data)", self.javascript)
        self.assertNotIn('实时监控中 · ${new Date()', self.javascript)
        self.assertIn("KDJ更新", self.javascript)
        self.assertIn("等待实时报价", self.javascript)


if __name__ == "__main__":
    unittest.main()
