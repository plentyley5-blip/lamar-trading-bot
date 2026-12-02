import json
import unittest

from analysis_common import OUTPUT_SCHEMA, parse_completed_response


class ChartAnalysisDecisionTests(unittest.TestCase):
    def make_result(self, **overrides):
        result = {
            "signal": "BUY",
            "confidence": 82,
            "instrument": "EURUSD",
            "chart_instrument_status": "MATCH",
            "detected_4h_instrument": "EURUSD",
            "detected_15m_instrument": "EURUSD",
            "detected_1d_instrument": "NONE",
            "detected_1h_instrument": "NONE",
            "detected_5m_instrument": "NONE",
            "detected_1m_instrument": "NONE",
            "chart_quality_status": "CLEAR",
            "chart_quality_issues": [],
            "chart_patterns": ["Ascending triangle — developing; breakout not confirmed"],
            "crt_analysis": "NOT USED — no clear higher-timeframe sweep and reclaim.",
            "trade_horizon": "DAY TRADE",
            "trend": "Bullish structure",
            "trade_idea": "Buy a confirmed retest of support.",
            "higher_timeframe_context": "4H structure is bullish.",
            "lower_timeframe_confirmation": "15M retest is holding.",
            "entry": "1.0800",
            "stop_loss": "1.0770",
            "take_profit_1": "1.0860",
            "take_profit_2": "1.0900",
            "risk_reward": "1:2",
            "duration": "Several hours",
            "data_analysis": "Price is holding support.",
            "explanation": "Wait for the stated confirmation.",
            "contributing_methods": ["Market structure"],
            "weak_methods": [],
            "conflicting_methods": [],
            "news_fundamental_risk": "No current news verified from the screenshots.",
            "setup_status": "READY",
            "order_type": "MARKET",
            "setup_review_action": "NEW_SETUP",
            "observed_previous_setup_event": "NONE",
            "observed_current_price": "1.0800",
            "observed_latest_15m_high": "1.0810",
            "observed_latest_15m_low": "1.0790",
            "observed_latest_15m_time": "2026-12-02T12:15:00Z",
            "warnings": [],
        }
        result.update(overrides)
        return result

    def parse(self, result, focus="DAY TRADE"):
        response = {
            "candidates": [{
                "content": {
                    "parts": [{"text": json.dumps(result)}]
                }
            }]
        }
        return parse_completed_response(
            response,
            instrument="EURUSD",
            trade_focus=focus,
        )

    def test_schema_requires_quality_patterns_crt_and_horizon(self):
        required = set(OUTPUT_SCHEMA["required"])
        self.assertTrue({
            "chart_quality_status",
            "chart_quality_issues",
            "chart_patterns",
            "crt_analysis",
            "trade_horizon",
            "setup_review_action",
            "observed_previous_setup_event",
            "observed_current_price",
            "observed_latest_15m_high",
            "observed_latest_15m_low",
            "observed_latest_15m_time",
        }.issubset(required))

    def test_unusable_screenshot_blocks_trade_and_explains_retake(self):
        result = self.parse(self.make_result(
            chart_quality_status="UNUSABLE",
            chart_quality_issues=["15M screenshot is blurred and its price scale is unreadable."],
        ))
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["setup_status"], "INVALID")
        self.assertEqual(result["order_type"], "NONE")
        self.assertEqual(result["confidence"], 0)
        self.assertEqual(result["entry"], "")
        self.assertEqual(result["stop_loss"], "")
        self.assertTrue(any("SCREENSHOT QUALITY FAILED" in item for item in result["warnings"]))
        self.assertIn("retake", result["explanation"].lower())

    def test_limited_screenshot_cannot_produce_market_order(self):
        result = self.parse(self.make_result(
            chart_quality_status="LIMITED",
            chart_quality_issues=["Optional 1H image is partly cropped."],
        ))
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertLessEqual(result["confidence"], 60)
        self.assertTrue(any("SCREENSHOT QUALITY LIMITED" in item for item in result["warnings"]))

    def test_late_entry_can_offer_a_valid_second_chance_pending_limit(self):
        result = self.parse(self.make_result(
            signal="SELL",
            setup_status="LATE ENTRY",
            order_type="LIMIT",
            entry="Sell limit 1.0800",
            stop_loss="1.0830",
            take_profit_1="1.0740",
        ))
        self.assertEqual(result["signal"], "SELL")
        self.assertEqual(result["setup_status"], "LATE ENTRY")
        self.assertEqual(result["order_type"], "LIMIT")
        self.assertTrue(any("PENDING ONLY" in item for item in result["warnings"]))
        self.assertTrue(any("PENDING ORDER" in item for item in result["warnings"]))

    def test_late_entry_without_second_chance_order_is_no_trade(self):
        result = self.parse(self.make_result(
            setup_status="LATE ENTRY",
            order_type="WAIT",
        ))
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["setup_status"], "NO_SETUP")
        self.assertEqual(result["order_type"], "NONE")
        self.assertEqual(result["entry"], "")
        self.assertTrue(any("NO SECOND-CHANCE ORDER" in item for item in result["warnings"]))

    def test_pending_order_requires_entry_stop_and_tp1(self):
        result = self.parse(self.make_result(
            setup_status="WAITING",
            order_type="STOP",
            entry="Buy stop 1.0810",
            stop_loss="",
            take_profit_1="1.0860",
        ))
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertTrue(any("PENDING ORDER WITHHELD" in item for item in result["warnings"]))

    def test_swing_focus_keeps_multi_session_horizon(self):
        result = self.parse(self.make_result(
            trade_horizon="SWING",
            duration="Two hours",
            trade_idea="Buy only after the 4H retest.",
        ), focus="SWING")
        self.assertEqual(result["trade_horizon"], "SWING")
        self.assertTrue(result["trade_idea"].startswith("SWING TRADE"))
        self.assertIn("multiple days", result["duration"])
        self.assertIn("weeks", result["duration"])
        self.assertIn("Trade horizon: SWING", result["data_analysis"])

    def test_no_trade_never_keeps_an_executable_order(self):
        result = self.parse(self.make_result(
            signal="NO TRADE",
            setup_status="WAITING",
            order_type="LIMIT",
        ))
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["setup_status"], "NO_SETUP")
        self.assertEqual(result["order_type"], "NONE")
        self.assertEqual(result["entry"], "")


if __name__ == "__main__":
    unittest.main()
