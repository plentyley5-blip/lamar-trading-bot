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
            "observed_current_price": 1.0810,
            "entry_price": 1.0800,
            "stop_price": 1.0770,
            "take_profit_1_price": 1.0860,
            "take_profit_2_price": 1.0900,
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

    def test_system_prompt_contains_broad_strategy_playbook_and_evidence_rules(self):
        from analysis_common import SYSTEM_PROMPT

        required_concepts = (
            "MARKET REGIME AND CONTEXT",
            "CANDLESTICK LANGUAGE",
            "CLASSICAL CHART FORMATIONS",
            "LIQUIDITY, AUCTION AND INSTITUTIONAL-STYLE FRAMEWORKS",
            "INDICATORS AND QUANTITATIVE TOOLS",
            "FUNDAMENTAL AND INTERMARKET CONTEXT",
            "TRADE CONSTRUCTION AND RISK",
            "STRATEGY SELECTION AND EVIDENCE DISCIPLINE",
            "WHEN NOT TO TRADE",
            "Never claim any strategy is perfect or guarantees a win",
        )
        for concept in required_concepts:
            with self.subTest(concept=concept):
                self.assertIn(concept, SYSTEM_PROMPT)

    def test_schema_requires_quality_patterns_crt_horizon_and_market_prices(self):
        required = set(OUTPUT_SCHEMA["required"])
        self.assertTrue({
            "chart_quality_status",
            "chart_quality_issues",
            "chart_patterns",
            "crt_analysis",
            "trade_horizon",
            "observed_current_price",
            "entry_price",
            "stop_price",
            "take_profit_1_price",
            "take_profit_2_price",
        }.issubset(required))

    def test_uncalibrated_chart_confidence_is_capped_at_85(self):
        result = self.parse(self.make_result(confidence=99))
        self.assertEqual(result["confidence"], 85)
        self.assertTrue(any("EVIDENCE SCORE ONLY" in item for item in result["warnings"]))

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

    def test_waiting_setup_shows_exact_conditional_prices_instead_of_na(self):
        result = self.parse(self.make_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry="N/A",
            stop_loss="N/A",
            take_profit_1="N/A",
            take_profit_2="N/A",
        ))
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["entry"], "1.08")
        self.assertEqual(result["stop_loss"], "1.077")
        self.assertEqual(result["take_profit_1"], "1.086")
        self.assertEqual(result["take_profit_2"], "1.09")

    def test_verbose_price_descriptions_are_replaced_with_numeric_copyable_values(self):
        result = self.parse(self.make_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry="Looking for entry near 3710 on a small 15M pullback to confirm support.",
            stop_loss="3685, placed below the recent swing low structure.",
            take_profit_1="3747.5, aligning with the previous minor resistance structure.",
            take_profit_2="3770, targeting the start of the final bearish impulse.",
            entry_price=3710.0,
            stop_price=3685.0,
            take_profit_1_price=3747.5,
            take_profit_2_price=3770.0,
            risk_reward="N/A",
            duration="Short term intraday",
        ), focus="SCALP")

        self.assertEqual(result["entry"], "3710")
        self.assertEqual(result["stop_loss"], "3685")
        self.assertEqual(result["take_profit_1"], "3747.5")
        self.assertEqual(result["take_profit_2"], "3770")
        self.assertEqual(result["risk_reward"], "1:1.5")
        self.assertEqual(result["trade_horizon"], "SCALP")
        # Duration is the AI's setup-specific estimate; do not overwrite it
        # with a canned horizon label after parsing.
        self.assertEqual(result["duration"], "Short term intraday")

    def test_verbose_price_fields_are_blank_when_no_exact_numeric_price_exists(self):
        result = self.parse(self.make_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry="Looking for entry near support.",
            stop_loss="Placed below the recent swing low.",
            take_profit_1="Aligning with resistance.",
            take_profit_2="Targeting the next structure.",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            risk_reward="N/A",
        ), focus="SCALP")

        self.assertEqual(result["entry"], "")
        self.assertEqual(result["stop_loss"], "")
        self.assertEqual(result["take_profit_1"], "")
        self.assertEqual(result["take_profit_2"], "")
        self.assertEqual(result["risk_reward"], "")

    def test_late_entry_can_offer_a_valid_second_chance_pending_limit(self):
        result = self.parse(self.make_result(
            signal="SELL",
            setup_status="LATE ENTRY",
            order_type="LIMIT",
            observed_current_price=1.0700,
            entry_price=1.0800,
            entry="Sell limit 1.0800",
            stop_price=1.0830,
            stop_loss="1.0830",
            take_profit_1_price=1.0740,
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

    def test_pending_limit_is_rejected_after_its_entry_was_crossed(self):
        result = self.parse(self.make_result(
            signal="BUY",
            setup_status="WAITING",
            order_type="LIMIT",
            observed_current_price=1.0790,
            entry_price=1.0800,
        ))
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["setup_status"], "NO_SETUP")
        self.assertEqual(result["order_type"], "NONE")
        self.assertEqual(result["entry"], "")
        self.assertTrue(any("PENDING ENTRY ALREADY CROSSED" in item for item in result["warnings"]))

    def test_pending_order_is_withheld_when_latest_price_is_unreadable(self):
        result = self.parse(self.make_result(
            signal="BUY",
            setup_status="WAITING",
            order_type="LIMIT",
            observed_current_price=0,
        ))
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["entry"], "")
        self.assertEqual(result["stop_loss"], "")
        self.assertEqual(result["entry_price"], 0.0)
        self.assertTrue(any("PENDING ORDER WITHHELD" in item for item in result["warnings"]))

    def test_sell_limit_must_be_above_current_price(self):
        valid = self.parse(self.make_result(
            signal="SELL",
            setup_status="WAITING",
            order_type="LIMIT",
            observed_current_price=1.0700,
            entry_price=1.0800,
        ))
        crossed = self.parse(self.make_result(
            signal="SELL",
            setup_status="WAITING",
            order_type="LIMIT",
            observed_current_price=1.0810,
            entry_price=1.0800,
        ))
        self.assertEqual(valid["order_type"], "LIMIT")
        self.assertEqual(crossed["order_type"], "NONE")
        self.assertEqual(crossed["signal"], "NO TRADE")

    def test_pending_order_requires_entry_stop_and_tp1(self):
        result = self.parse(self.make_result(
            setup_status="WAITING",
            order_type="STOP",
            observed_current_price=1.0790,
            entry_price=1.0810,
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
            duration="Approximately 3–5 trading days",
            trade_idea="Buy only after the 4H retest.",
        ), focus="SWING")
        self.assertEqual(result["trade_horizon"], "SWING")
        self.assertTrue(result["trade_idea"].startswith("SWING TRADE"))
        self.assertEqual(result["duration"], "Approximately 3–5 trading days")
        self.assertIn("Trade horizon: SWING", result["data_analysis"])

    def test_complete_valid_plan_recovers_contradictory_no_setup_for_all_focuses(self):
        for focus in ("SCALP", "DAY TRADE", "SWING"):
            with self.subTest(focus=focus):
                result = self.parse(self.make_result(
                    signal="NO TRADE",
                    setup_status="NO_SETUP",
                    order_type="NONE",
                    duration="Approximately 45–90 minutes to TP1",
                ), focus=focus)
                self.assertEqual(result["signal"], "BUY")
                self.assertEqual(result["setup_status"], "WAITING")
                self.assertEqual(result["order_type"], "WAIT")
                self.assertEqual(result["entry"], "1.08")
                self.assertEqual(result["risk_reward"], "1:2")
                self.assertTrue(any(
                    "DECISION CONSISTENCY RECOVERY" in item
                    for item in result["warnings"]
                ))

    def test_directional_signal_is_retained_when_no_setup_has_no_exact_prices(self):
        result = self.parse(self.make_result(
            signal="BUY",
            setup_status="NO_SETUP",
            order_type="NONE",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            entry="",
            stop_loss="",
            take_profit_1="",
            take_profit_2="",
        ))
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["entry"], "")
        self.assertEqual(result["stop_loss"], "")
        self.assertEqual(result["take_profit_1"], "")
        self.assertEqual(result["take_profit_2"], "")
        self.assertTrue(any("DIRECTIONAL SETUP RETAINED" in item for item in result["warnings"]))

    def test_explicit_buy_trade_idea_recovers_direction_from_no_trade_label(self):
        result = self.parse(self.make_result(
            signal="NO TRADE",
            setup_status="NO_SETUP",
            order_type="NONE",
            trade_idea="Buy the confirmed 15M support retest; wait for candle close.",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
        ))
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["entry"], "")
        self.assertTrue(any("DIRECTIONAL SETUP RETAINED" in item for item in result["warnings"]))

    def test_explicit_sell_trade_idea_recovers_direction_from_no_trade_label(self):
        result = self.parse(self.make_result(
            signal="NO TRADE",
            setup_status="NO_SETUP",
            order_type="NONE",
            trade_idea="SELL: wait for a rejection at resistance.",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
        ))
        self.assertEqual(result["signal"], "SELL")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")

    def test_contradictory_no_setup_is_not_recovered_when_price_geometry_fails(self):
        result = self.parse(self.make_result(
            signal="NO TRADE",
            setup_status="NO_SETUP",
            order_type="NONE",
            stop_price=1.0830,
            stop_loss="1.0830",
        ))
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["setup_status"], "NO_SETUP")
        self.assertEqual(result["entry"], "")

    def test_contradictory_no_setup_is_not_recovered_for_unusable_chart(self):
        result = self.parse(self.make_result(
            signal="NO TRADE",
            setup_status="NO_SETUP",
            order_type="NONE",
            chart_quality_status="UNUSABLE",
        ))
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["setup_status"], "INVALID")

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
        self.assertEqual(result["entry_price"], 0.0)
        self.assertEqual(result["stop_price"], 0.0)


if __name__ == "__main__":
    unittest.main()
