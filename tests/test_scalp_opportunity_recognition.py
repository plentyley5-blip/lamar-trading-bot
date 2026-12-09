import unittest

from analysis_common import SYSTEM_PROMPT


class ScalpOpportunityRecognitionPromptTests(unittest.TestCase):
    def test_scalp_must_scan_multiple_setup_families(self):
        prompt = SYSTEM_PROMPT
        self.assertIn("MANDATORY SCALP OPPORTUNITY SCAN", prompt)
        self.assertIn("Trend continuation", prompt)
        self.assertIn("Support/resistance flip", prompt)
        self.assertIn("Breakout continuation", prompt)
        self.assertIn("Liquidity sweep reversal", prompt)
        self.assertIn("Range-edge scalp", prompt)
        self.assertIn("Momentum pullback", prompt)

    def test_directional_but_unconfirmed_setup_is_waiting_not_no_trade(self):
        prompt = SYSTEM_PROMPT
        self.assertIn("directional structure/setup is valid but entry confirmation is still", prompt)
        self.assertIn("return BUY or SELL with setup_status WAITING", prompt)
        self.assertIn("NO TRADE / NO_SETUP only when no coherent directional scalp setup", prompt)

    def test_risk_failure_does_not_erase_valid_directional_read(self):
        prompt = SYSTEM_PROMPT
        self.assertIn("A risk-rule failure is not the same thing as absence of market structure.", prompt)
        self.assertIn("Preserve the directional read as BUY/SELL with", prompt)
        self.assertIn("independent validator remains", prompt)


if __name__ == "__main__":
    unittest.main()
