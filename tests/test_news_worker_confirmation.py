import unittest

from handlers.news_worker import evaluate_original_setup, PRE_MINUTES


ORIGINAL = {
    "signal": "BUY",
    "confidence": 72,
    "entry": "1.10500",
    "stop_loss": "1.10300",
    "take_profit_1": "1.10800",
    "take_profit_2": "1.11000",
}


class OriginalNewsSetupTests(unittest.TestCase):
    def test_pre_news_schedule_is_five_minutes(self):
        self.assertEqual(PRE_MINUTES, 5)

    def test_post_news_confirms_original_direction_and_preserves_levels(self):
        result = evaluate_original_setup(ORIGINAL, {
            "signal": "BUY", "confidence": 68, "setup_qualified": True,
            "severe_conflict": False, "confirmed_factors": ["PRICE_STRUCTURE", "MOMENTUM"],
        })
        self.assertEqual(result["confirmation_status"], "CONFIRMED")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["entry"], ORIGINAL["entry"])
        self.assertEqual(result["stop_loss"], ORIGINAL["stop_loss"])
        self.assertEqual(result["order_type"], "NONE")

    def test_post_news_invalidates_but_never_replaces_original_signal(self):
        result = evaluate_original_setup(ORIGINAL, {
            "signal": "SELL", "confidence": 70, "setup_qualified": True,
            "severe_conflict": False, "confirmed_factors": ["PRICE_STRUCTURE", "MOMENTUM"],
        })
        self.assertEqual(result["confirmation_status"], "INVALIDATED")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["original_signal"], "BUY")

    def test_unclear_post_news_evidence_keeps_original_setup_pending(self):
        result = evaluate_original_setup(ORIGINAL, {
            "signal": "WAIT", "confidence": 30, "setup_qualified": False,
            "severe_conflict": False, "confirmed_factors": [],
        })
        self.assertEqual(result["confirmation_status"], "PENDING")
        self.assertEqual(result["signal"], "BUY")

    def test_severe_conflict_invalidates_original_setup(self):
        result = evaluate_original_setup(ORIGINAL, {
            "signal": "BUY", "confidence": 60, "setup_qualified": False,
            "severe_conflict": True, "severe_conflict_reason": "Material contradiction.",
        })
        self.assertEqual(result["confirmation_status"], "INVALIDATED")


if __name__ == "__main__":
    unittest.main()
