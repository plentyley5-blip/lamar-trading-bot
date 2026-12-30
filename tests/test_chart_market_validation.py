import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from handlers.chart_market_validation import _load_live_quote, _quote_timestamp, _timeframe_context, build_chart_market_context, ensure_waiting_plan_complete, validate_chart_analysis


def _buy_pullback_candles():
    """Thirty completed bars: bullish advance, local swing low, then active pullback."""
    bars = []
    for index in range(30):
        base = 1.1000 + index * 0.00001
        bars.append({
            "time": "2026-12-02T00:00:00Z",
            "open": base,
            "high": base + 0.0002,
            "low": base - 0.0002,
            "close": base + 0.00005,
        })
    bars[-9] = {"time": "2026-12-02T00:00:00Z", "open": 1.1000, "high": 1.1002, "low": 1.0995, "close": 1.1001}
    bars[-8] = {"time": "2026-12-02T00:00:00Z", "open": 1.1001, "high": 1.1005, "low": 1.0999, "close": 1.1004}
    bars[-7] = {"time": "2026-12-02T00:00:00Z", "open": 1.1004, "high": 1.1008, "low": 1.1002, "close": 1.1007}
    bars[-6] = {"time": "2026-12-02T00:00:00Z", "open": 1.1007, "high": 1.1010, "low": 1.1005, "close": 1.1009}
    bars[-5] = {"time": "2026-12-02T00:00:00Z", "open": 1.1009, "high": 1.1011, "low": 1.1008, "close": 1.1010}
    bars[-4] = {"time": "2026-12-02T00:00:00Z", "open": 1.1010, "high": 1.1012, "low": 1.1007, "close": 1.1008}
    bars[-3] = {"time": "2026-12-02T00:00:00Z", "open": 1.1008, "high": 1.1009, "low": 1.1003, "close": 1.1004}
    bars[-2] = {"time": "2026-12-02T00:00:00Z", "open": 1.1004, "high": 1.1006, "low": 1.1000, "close": 1.1001}
    bars[-1] = {"time": "2026-12-02T00:00:00Z", "open": 1.1001, "high": 1.1003, "low": 1.0998, "close": 1.1000}
    return bars


def market_context():
    return {
        "status": "READY",
        "provider": "Twelve Data",
        "as_of": "2026-12-02T12:45:00Z",
        "reference_price": 1.1000,
        "timeframes": {
            "4H": {
                "as_of": "2026-12-02T08:00:00Z",
                "close": 1.1000,
                "atr14": 0.0040,
                "trend": "BULLISH",
                "recent_swing_high": {"price": 1.1050},
                "recent_swing_low": {"price": 1.0995},
                "candles": [],
            },
            "15M": {
                "as_of": "2026-12-02T12:45:00Z",
                "close": 1.1000,
                "atr14": 0.0010,
                "trend": "BULLISH",
                "recent_swing_high": {"price": 1.1020},
                "recent_swing_low": {"price": 1.0995},
                "candles": _buy_pullback_candles(),
            },
        },
    }


def _set_confirmed_lower_range_rejection(data):
    """Completed 15M candles place price in the lower range third with bullish rejection."""
    frame = data["timeframes"]["15M"]
    bars = frame["candles"]
    for index in range(12):
        bars[-12 + index] = {
            "time": "2026-12-02T12:{:02d}:00Z".format(index * 5),
            "open": 1.1002,
            "high": 1.1020,
            "low": 1.0990,
            "close": 1.1001,
        }
    bars[-2] = {
        "time": "2026-12-02T12:50:00Z",
        "open": 1.0992, "high": 1.0998, "low": 1.0990, "close": 1.0994,
    }
    bars[-1] = {
        "time": "2026-12-02T12:55:00Z",
        "open": 1.0994, "high": 1.1004, "low": 1.0990, "close": 1.1002,
    }
    data["reference_price"] = 1.0995
    frame["close"] = 1.0995
    frame["recent_swing_low"] = {"price": 1.0990}
    return data


def buy_result(**overrides):
    result = {
        "signal": "BUY",
        "setup_status": "READY",
        "order_type": "MARKET",
        "observed_current_price": 1.1000,
        "entry_price": 1.1000,
        "stop_price": 1.0990,
        "take_profit_1_price": 1.1015,
        "take_profit_2_price": 1.1030,
        "entry": "1.1000",
        "stop_loss": "1.0990",
        "take_profit_1": "1.1015",
        "take_profit_2": "1.1030",
        "risk_reward": "1:1.5",
        "warnings": [],
        "explanation": "Bullish retest.",
    }
    result.update(overrides)
    return result


class ChartMarketValidationTests(unittest.TestCase):
    def test_completed_4h_candle_age_is_measured_from_close_time(self):
        now = datetime(2026, 12, 3, 13, 20, tzinfo=timezone.utc)
        latest_open = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
        candles = []
        for index in range(31):
            stamp = latest_open - timedelta(hours=4 * (30 - index))
            candles.append({
                "time": stamp.isoformat(),
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
            })

        # The 12:00 bar is still forming at 13:20 and must be excluded.
        # The 08:00 bar closed at 12:00, so it is only 80 minutes old.
        with patch(
            "handlers.chart_market_validation._load_interval",
            return_value={"candles": candles},
        ):
            context = _timeframe_context("XAUUSD", "4h", now)

        self.assertEqual(context["as_of"], "2026-12-03T12:00:00Z")
        self.assertEqual(context["candle_opened_at"], "2026-12-03T08:00:00Z")
        self.assertEqual(context["age_seconds"], 80 * 60)
        self.assertEqual(context["candles"][-1]["time"], "2026-12-03T08:00:00Z")

    def test_explicit_bearish_explanation_recovers_sell_and_builds_validated_levels(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["4H"]["recent_swing_high"] = {"price": 1.1015}
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1005}
        bars = []
        for index in range(30):
            high = 1.1003
            if index == 26:
                high = 1.1005
            bars.append({"open": 1.1001, "high": high, "low": 1.0995, "close": 1.0998})
        data["timeframes"]["15M"]["candles"] = bars
        result = buy_result(
            signal="NO TRADE", setup_status="NO_SETUP", order_type="NONE",
            entry_price=0, stop_price=0, take_profit_1_price=0, take_profit_2_price=0,
            entry="", stop_loss="", take_profit_1="", take_profit_2="",
            observed_current_price=1.1000,
            explanation="Both 4H context and 15M execution structure are aligned in a bearish trend.",
            data_analysis="Bearish continuation channel breakdown on 15M with strong bearish displacement.",
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertGreater(checked["entry_price"], 0)
        self.assertGreater(checked["stop_price"], checked["entry_price"])
        self.assertLess(checked["take_profit_1_price"], checked["entry_price"])
        self.assertLess(checked["take_profit_2_price"], checked["take_profit_1_price"])
        self.assertTrue(checked["risk_reward"].startswith("1:"))

    def test_missing_market_data_preserves_direction_but_withholds_order(self):
        result = validate_chart_analysis(buy_result(confidence=78), {
            "status": "UNAVAILABLE",
            "message": "Provider did not return a fresh quote.",
        }, "SCALP")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["confidence"], 78)
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["market_validation_status"], "DIRECTIONAL_ONLY_UNAVAILABLE")
        self.assertEqual(result["entry"], "")
        self.assertEqual(result["stop_loss"], "")
        self.assertEqual(result["take_profit_1"], "")
        self.assertTrue(any("DIRECTIONAL READ ONLY" in item for item in result["warnings"]))

    def test_waiting_screenshot_plan_retains_exact_levels_when_provider_is_unavailable(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            observed_current_price=1.1000,
            entry_price=1.0995,
            stop_price=1.0985,
            take_profit_1_price=1.1011,
            take_profit_2_price=0,
            entry="N/A",
            stop_loss="N/A",
            take_profit_1="N/A",
            take_profit_2="N/A",
            risk_reward="N/A",
        )
        checked = validate_chart_analysis(result, {
            "status": "UNAVAILABLE",
            "message": "Provider did not return a fresh quote.",
        }, "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "SCREENSHOT_CONDITIONAL_ONLY")
        self.assertEqual(checked["entry"], "1.0995")
        self.assertEqual(checked["stop_loss"], "1.0985")
        self.assertEqual(checked["take_profit_1"], "1.1011")
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1015)
        self.assertEqual(checked["risk_reward"], "1:1.6")
        self.assertTrue(any("SCREENSHOT-ONLY CONDITIONAL PLAN" in item for item in checked["warnings"]))

    def test_waiting_sell_screenshot_plan_retains_exact_levels_when_provider_is_unavailable(self):
        result = buy_result(
            signal="SELL",
            setup_status="WAITING",
            order_type="WAIT",
            observed_current_price=1.1000,
            entry_price=1.1005,
            stop_price=1.1015,
            take_profit_1_price=1.0989,
            take_profit_2_price=1.0980,
            entry="N/A",
            stop_loss="N/A",
            take_profit_1="N/A",
            take_profit_2="N/A",
            risk_reward="N/A",
        )
        checked = validate_chart_analysis(result, {
            "status": "UNAVAILABLE",
            "message": "Provider did not return a fresh quote.",
        }, "SCALP")

        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "SCREENSHOT_CONDITIONAL_ONLY")
        self.assertEqual(checked["entry"], "1.1005")
        self.assertEqual(checked["stop_loss"], "1.1015")
        self.assertEqual(checked["take_profit_1"], "1.0989")
        self.assertEqual(checked["take_profit_2"], "1.0985")
        self.assertEqual(checked["risk_reward"], "1:1.6")

    def test_provider_outage_clears_incomplete_or_invalid_waiting_levels(self):
        incomplete = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=1.0995,
            stop_price=0,
            take_profit_1_price=1.1011,
            entry="N/A",
            stop_loss="N/A",
            take_profit_1="N/A",
        )
        checked_incomplete = validate_chart_analysis(incomplete, {
            "status": "UNAVAILABLE",
            "message": "Provider outage.",
        }, "SCALP")
        self.assertEqual(checked_incomplete["market_validation_status"], "DIRECTIONAL_ONLY_UNAVAILABLE")
        self.assertEqual(checked_incomplete["entry"], "")

        poor_rr = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            observed_current_price=1.1000,
            entry_price=1.0995,
            stop_price=1.0985,
            take_profit_1_price=1.1005,
        )
        checked_rr = validate_chart_analysis(poor_rr, {
            "status": "UNAVAILABLE",
            "message": "Provider outage.",
        }, "SCALP")
        self.assertEqual(checked_rr["market_validation_status"], "DIRECTIONAL_ONLY_UNAVAILABLE")
        self.assertEqual(checked_rr["entry"], "")

    def test_provider_outage_does_not_retain_waiting_entry_that_has_already_been_crossed(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            observed_current_price=1.0990,
            entry_price=1.0995,
            stop_price=1.0985,
            take_profit_1_price=1.1011,
        )
        checked = validate_chart_analysis(result, {
            "status": "UNAVAILABLE",
            "message": "Provider outage.",
        }, "SCALP")
        self.assertEqual(checked["market_validation_status"], "DIRECTIONAL_ONLY_UNAVAILABLE")
        self.assertEqual(checked["entry"], "")

    def test_unsupported_market_is_not_misrepresented_as_validated(self):
        result = validate_chart_analysis(
            buy_result(),
            {"status": "UNSUPPORTED", "message": "No verified symbol."},
            "DAY TRADE",
        )
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["market_validation_status"], "SCREENSHOT_ONLY")
        self.assertTrue(any("LIMITED MARKET VERIFICATION" in item for item in result["warnings"]))

    def test_valid_buy_passes_and_risk_reward_is_recomputed(self):
        result = validate_chart_analysis(buy_result(), market_context(), "SCALP")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["market_validation_status"], "PASSED")
        self.assertEqual(result["risk_reward"], "1:1.5")
        self.assertEqual(result["trend"], "4H BULLISH · 15M BULLISH")
        self.assertIn("4H BULLISH", result["higher_timeframe_context"])
        self.assertIn("15M BULLISH", result["lower_timeframe_confirmation"])
        self.assertAlmostEqual(result["observed_current_price"], 1.1)

    def test_independent_timeframe_labels_replace_ambiguous_model_trend_text(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BULLISH"
        data["timeframes"]["15M"]["trend"] = "RANGE"
        result = buy_result(
            trend="4H bearish; 15M transitional — possible base",
            higher_timeframe_context="AI says trend is bearish",
            lower_timeframe_confirmation="AI says potential reversal",
        )

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertEqual(checked["trend"], "4H BULLISH · 15M RANGE")
        self.assertIn("4H BULLISH", checked["higher_timeframe_context"])
        self.assertIn("15M RANGE", checked["lower_timeframe_confirmation"])

    def test_valid_sell_passes_with_sell_side_structure(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1005}
        result = {
            **buy_result(),
            "signal": "SELL",
            "entry_price": 1.1000,
            "stop_price": 1.1010,
            "take_profit_1_price": 1.0985,
            "take_profit_2_price": 1.0980,
            "entry": "1.1000",
            "stop_loss": "1.1010",
            "take_profit_1": "1.0985",
            "take_profit_2": "1.0980",
        }
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["market_validation_status"], "PASSED")

    def test_screenshot_price_must_agree_with_independent_reference(self):
        result = validate_chart_analysis(
            buy_result(observed_current_price=1.1050),
            market_context(),
            "SCALP",
        )
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "PRICE_MISMATCH")

    def test_neutral_15m_and_4h_trends_do_not_auto_reject_a_chart_setup(self):
        data = market_context()
        data["timeframes"]["15M"]["trend"] = "RANGE"
        data["timeframes"]["4H"]["trend"] = "RANGE"
        result = validate_chart_analysis(buy_result(), data, "SCALP")
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["market_validation_status"], "PASSED")
        self.assertTrue(any("neutral/ranging" in item for item in result["warnings"]))

    def test_opposing_15m_structure_rejects_buy(self):
        data = market_context()
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        result = validate_chart_analysis(buy_result(), data, "SCALP")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "TREND_CONFLICT")

    def test_opposing_4h_structure_rejects_intraday_setup(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        result = validate_chart_analysis(buy_result(), data, "DAY TRADE")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "HIGHER_TIMEFRAME_CONFLICT")

    def test_opposing_4h_does_not_veto_confirmed_15m_countertrend_scalp(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BULLISH"

        result = validate_chart_analysis(buy_result(), data, "SCALP")

        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["market_validation_status"], "PASSED")
        self.assertTrue(any("COUNTERTREND SCALP RISK" in item for item in result["warnings"]))
        self.assertTrue(any("do not convert it into a day trade" in item for item in result["warnings"]))

    def test_opposing_4h_does_not_veto_confirmed_bearish_countertrend_scalp(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BULLISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1005}
        result = {
            **buy_result(),
            "signal": "SELL",
            "entry_price": 1.1000,
            "stop_price": 1.1010,
            "take_profit_1_price": 1.0985,
            "take_profit_2_price": 1.0980,
            "entry": "1.1000",
            "stop_loss": "1.1010",
            "take_profit_1": "1.0985",
            "take_profit_2": "1.0980",
        }

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertTrue(any("COUNTERTREND SCALP RISK" in item for item in checked["warnings"]))

    def test_powerful_opposing_4h_expansion_still_blocks_countertrend_scalp(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["4H"]["candles"] = [{
            "open": 1.1040,
            "high": 1.1042,
            "low": 1.0990,
            "close": 1.0991,
        }]
        result = validate_chart_analysis(buy_result(), data, "SCALP")

        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "HIGHER_TIMEFRAME_CONFLICT")
        self.assertTrue(any("fresh 4H expansion candle" in item for item in result["warnings"]))

    def test_opposing_4h_blocks_day_trade_when_15m_is_only_ranging(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "RANGE"

        result = validate_chart_analysis(buy_result(), data, "DAY TRADE")

        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "HIGHER_TIMEFRAME_CONFLICT")

    def test_opposing_4h_countertrend_scalp_requires_confirmed_range_edge_rejection(self):
        data = _set_confirmed_lower_range_rejection(market_context())
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "RANGE"
        result = buy_result(
            observed_current_price=1.0995,
            entry_price=1.0994,
            stop_price=1.0985,
            take_profit_1_price=1.10084,
            take_profit_2_price=1.10165,
            entry="1.0994",
            stop_loss="1.0985",
            take_profit_1="1.10084",
            take_profit_2="1.10165",
        )
        data["reference_price"] = 1.0995

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertTrue(any("confirm a lower-range-edge rejection" in item.lower() for item in checked["warnings"]))

    def test_opposing_4h_countertrend_scalp_is_blocked_at_range_midpoint(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "RANGE"
        data["reference_price"] = 1.10035
        data["timeframes"]["15M"]["close"] = 1.10035
        result = validate_chart_analysis(
            buy_result(observed_current_price=1.10035), data, "SCALP"
        )

        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "COUNTERTREND_RANGE_NOT_CONFIRMED")

    def test_opposing_4h_countertrend_scalp_is_blocked_at_range_edge_without_rejection(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "RANGE"
        # Move price to the lower third, but leave the last completed candle
        # without a bullish rejection/reclaim.
        data["reference_price"] = 1.0996
        data["timeframes"]["15M"]["close"] = 1.0996
        data["timeframes"]["15M"]["recent_swing_low"] = {"price": 1.0990}
        bars = data["timeframes"]["15M"]["candles"]
        for bar in bars[-12:]:
            bar.update({"open": 1.1002, "high": 1.1020, "low": 1.0990, "close": 1.1001})
        bars[-1].update({"open": 1.0999, "high": 1.1001, "low": 1.0994, "close": 1.0996})
        result = validate_chart_analysis(buy_result(observed_current_price=1.0996), data, "SCALP")

        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "COUNTERTREND_RANGE_NOT_CONFIRMED")

    def test_exact_150_reward_to_risk_passes_despite_float_rounding(self):



        result = buy_result(
            entry_price=1.1000,
            stop_price=1.0990,
            take_profit_1_price=1.1015,
            take_profit_2_price=1.1030,
            entry="1.1000",
            stop_loss="1.0990",
            take_profit_1="1.1015",
            take_profit_2="1.1030",
        )

        checked = validate_chart_analysis(result, market_context(), "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertEqual(checked["risk_reward"], "1:1.5")

    def test_final_waiting_guard_fills_tp2_and_preserves_direction_without_exact_levels(self):
        valid = ensure_waiting_plan_complete({
            "signal": "SELL",
            "setup_status": "WAITING",
            "order_type": "WAIT",
            "trade_horizon": "SCALP",
            "entry_price": 4320.0,
            "stop_price": 4330.0,
            "take_profit_1_price": 4305.0,
            "take_profit_2_price": 0,
            "warnings": [],
        }, "SCALP")
        self.assertEqual(valid["signal"], "SELL")
        self.assertEqual(valid["order_type"], "WAIT")
        self.assertEqual(valid["entry"], "4320")
        self.assertEqual(valid["stop_loss"], "4330")
        self.assertEqual(valid["take_profit_1"], "4305")
        self.assertEqual(valid["take_profit_2"], "4300")
        self.assertEqual(valid["risk_reward"], "1:1.5")

        incomplete = ensure_waiting_plan_complete({
            "signal": "SELL",
            "setup_status": "WAITING",
            "order_type": "WAIT",
            "entry_price": 0,
            "stop_price": 0,
            "take_profit_1_price": 0,
            "take_profit_2_price": 0,
            "warnings": [],
        }, "SCALP")
        self.assertEqual(incomplete["signal"], "SELL")
        self.assertEqual(incomplete["setup_status"], "WAITING")
        self.assertEqual(incomplete["order_type"], "WAIT")
        self.assertEqual(incomplete["entry"], "")
        self.assertEqual(incomplete["stop_loss"], "")
        self.assertEqual(incomplete["take_profit_1"], "")
        self.assertEqual(incomplete["risk_reward"], "")
        self.assertTrue(any("DIRECTIONAL SETUP RETAINED" in x for x in incomplete["warnings"]))
        self.assertEqual(incomplete["market_validation_status"], "WAITING_LEVELS_UNAVAILABLE")


    def test_reward_to_risk_materially_below_150_still_fails(self):
        result = buy_result(
            entry_price=1.1000,
            stop_price=1.0990,
            take_profit_1_price=1.1014995,
            take_profit_2_price=1.1030,
            entry="1.1000",
            stop_loss="1.0990",
            take_profit_1="1.1014995",
            take_profit_2="1.1030",
        )

        checked = validate_chart_analysis(result, market_context(), "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["entry"], "")
        self.assertEqual(checked["market_validation_status"], "POOR_RISK_REWARD")

    def test_low_reward_to_risk_is_rejected(self):
        result = validate_chart_analysis(
            buy_result(take_profit_1_price=1.1005, take_profit_1="1.1005"),
            market_context(),
            "SCALP",
        )
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["market_validation_status"], "POOR_RISK_REWARD")

    def test_limit_order_must_be_on_correct_side_and_near_market(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="LIMIT",
            entry_price=1.0994,
            stop_price=1.0984,
            take_profit_1_price=1.1012,
            take_profit_2_price=1.1020,
        )
        checked = validate_chart_analysis(result, market_context(), "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["order_type"], "LIMIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")

    def test_buy_limit_is_checked_against_ask_not_midpoint(self):
        data = market_context()
        data["quote_bid"] = 1.1000
        data["quote_ask"] = 1.1002
        data["timeframes"]["15M"]["recent_swing_low"] = {"price": 1.1000}
        result = buy_result(
            setup_status="WAITING",
            order_type="LIMIT",
            entry_price=1.1001,
            stop_price=1.0990,
            take_profit_1_price=1.1020,
            take_profit_2_price=1.1030,
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["order_type"], "LIMIT")
        self.assertEqual(checked["market_entry_reference_price"], 1.1002)

    def test_buy_limit_already_above_ask_is_rejected_as_crossed(self):
        data = market_context()
        data["quote_bid"] = 1.1000
        data["quote_ask"] = 1.1002
        result = buy_result(
            setup_status="WAITING",
            order_type="LIMIT",
            entry_price=1.1003,
            stop_price=1.0990,
            take_profit_1_price=1.1023,
            take_profit_2_price=1.1033,
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "NO TRADE")
        self.assertEqual(checked["market_validation_status"], "ENTRY_ALREADY_CROSSED")

    def test_limit_order_already_crossed_is_rejected(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="LIMIT",
            entry_price=1.1002,
            stop_price=1.0990,
            take_profit_1_price=1.1021,
            take_profit_2_price=1.1030,
        )
        checked = validate_chart_analysis(result, market_context(), "SCALP")
        self.assertEqual(checked["signal"], "NO TRADE")
        self.assertEqual(checked["market_validation_status"], "ENTRY_ALREADY_CROSSED")

    def test_pending_order_far_outside_atr_is_withheld(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="LIMIT",
            entry_price=1.0980,
            stop_price=1.0965,
            take_profit_1_price=1.1005,
            take_profit_2_price=1.1020,
        )
        checked = validate_chart_analysis(result, market_context(), "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "ENTRY_TOO_FAR")
        self.assertAlmostEqual(checked["entry_price"], 1.0980)
        self.assertAlmostEqual(checked["stop_price"], 1.0965)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.1005)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1010)
        self.assertTrue(all(checked[key] for key in (
            "entry", "stop_loss", "take_profit_1", "take_profit_2", "risk_reward"
        )))

    def test_limit_is_withheld_when_price_has_not_started_pulling_back(self):
        data = market_context()
        bars = data["timeframes"]["15M"]["candles"]
        for index, bar in enumerate(bars[-3:]):
            bar["open"] = 1.1000 + index * 0.0001
            bar["close"] = bar["open"] + 0.00008
            bar["high"] = bar["close"] + 0.00005
            bar["low"] = bar["open"] - 0.00005
        result = buy_result(
            setup_status="WAITING",
            order_type="LIMIT",
            entry_price=1.0994,
            stop_price=1.0984,
            take_profit_1_price=1.1012,
            take_profit_2_price=1.1020,
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["entry_price"], 1.0994)
        self.assertEqual(checked["stop_price"], 1.0984)
        self.assertEqual(checked["take_profit_1_price"], 1.1012)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1014)
        self.assertEqual(checked["entry"], "1.0994")
        self.assertTrue(any("active pullback" in item for item in checked["warnings"]))
        self.assertTrue(any("CONDITIONAL LEVELS PRESERVED" in item for item in checked["warnings"]))

    def test_limit_is_withheld_when_not_near_a_confirmed_swing_anchor(self):
        data = market_context()
        data["timeframes"]["15M"]["recent_swing_low"] = {"price": 1.0980}
        result = buy_result(
            setup_status="WAITING",
            order_type="LIMIT",
            entry_price=1.0994,
            stop_price=1.0975,
            take_profit_1_price=1.1030,
            take_profit_2_price=1.1040,
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "ENTRY_TIMING_NOT_CONFIRMED")
        self.assertAlmostEqual(checked["entry_price"], 1.0994)
        self.assertAlmostEqual(checked["stop_price"], 1.0975)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.1030)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1032)
        self.assertEqual(checked["entry"], "1.0994")
        self.assertEqual(checked["stop_loss"], "1.0975")
        self.assertEqual(checked["take_profit_1"], "1.103")
        self.assertEqual(checked["take_profit_2"], "1.1032")
        self.assertEqual(checked["risk_reward"], "1:1.89")
        self.assertTrue(any("swing anchor" in item for item in checked["warnings"]))
        self.assertTrue(any("CONDITIONAL LEVELS PRESERVED" in item for item in checked["warnings"]))

    def test_nearby_unbroken_range_breakout_stop_is_allowed(self):


        data = market_context()
        bars = data["timeframes"]["15M"]["candles"]
        for bar in bars[-13:]:
            bar["open"] = 1.0999
            bar["high"] = 1.1003
            bar["low"] = 1.0995
            bar["close"] = 1.1000
        bars[-1]["high"] = 1.1001
        bars[-1]["close"] = 1.1000
        result = buy_result(
            setup_status="WAITING",
            order_type="STOP",
            entry_price=1.1004,
            stop_price=1.0990,
            take_profit_1_price=1.1026,
            take_profit_2_price=1.1035,
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["order_type"], "STOP")
        self.assertEqual(checked["market_validation_status"], "PASSED")

    def test_sell_limit_waiting_keeps_validated_prices_when_entry_anchor_is_not_nearby(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1020}
        result = buy_result(
            signal="SELL",
            setup_status="WAITING",
            order_type="LIMIT",
            observed_current_price=1.1000,
            entry_price=1.1005,
            stop_price=1.1032,
            take_profit_1_price=1.0960,
            take_profit_2_price=1.0940,
        )

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "ENTRY_TIMING_NOT_CONFIRMED")
        self.assertAlmostEqual(checked["entry_price"], 1.1005)
        self.assertAlmostEqual(checked["stop_price"], 1.1032)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.0960)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.0951)
        self.assertEqual(checked["entry"], "1.1005")
        self.assertEqual(checked["stop_loss"], "1.1032")
        self.assertEqual(checked["take_profit_1"], "1.096")
        self.assertEqual(checked["take_profit_2"], "1.0951")
        self.assertEqual(checked["risk_reward"], "1:1.67")
        self.assertTrue(any("CONDITIONAL LEVELS PRESERVED" in x for x in checked["warnings"]))


    def test_stop_is_withheld_if_range_boundary_has_already_broken(self):
        data = market_context()
        bars = data["timeframes"]["15M"]["candles"]
        for bar in bars[-13:]:
            bar["open"] = 1.0999
            bar["high"] = 1.1003
            bar["low"] = 1.0995
            bar["close"] = 1.1000
        bars[-1]["high"] = 1.1005
        bars[-1]["close"] = 1.1004
        data["reference_price"] = 1.1004
        result = buy_result(
            observed_current_price=1.1004,
            setup_status="WAITING",
            order_type="STOP",
            entry_price=1.1006,
            stop_price=1.0990,
            take_profit_1_price=1.1032,
            take_profit_2_price=1.1040,
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertTrue(any("already crossed" in item for item in checked["warnings"]))

    def test_xau_style_sub_atr_stop_is_rejected_even_when_rr_looks_good(self):
        data = market_context()
        data["reference_price"] = 3765.05151
        data["timeframes"]["4H"]["close"] = 3765.05151
        data["timeframes"]["4H"]["atr14"] = 38.95
        data["timeframes"]["15M"].update({
            "close": 3765.05151,
            "atr14": 17.53,
            "recent_swing_low": {"price": 3750.0},
        })
        result = buy_result(
            observed_current_price=3765.05151,
            entry_price=3755.0,
            stop_price=3745.0,
            take_profit_1_price=3770.0,
            take_profit_2_price=3780.0,
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "VOLATILITY_RISK")
        self.assertEqual(checked["entry"], "")
        self.assertEqual(checked["stop_loss"], "")

    def test_waiting_scalp_rebuilds_oversized_ai_stop_from_verified_15m_structure(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=1.1000,
            stop_price=1.0968,
            take_profit_1_price=1.1048,
            take_profit_2_price=1.1080,
            entry="1.1000",
            stop_loss="1.0968",
            take_profit_1="1.1048",
            take_profit_2="1.1080",
            risk_reward="1:1.5",
        )

        checked = validate_chart_analysis(result, market_context(), "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.0995)
        self.assertAlmostEqual(checked["stop_price"], 1.09865)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.10086)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1012)
        self.assertTrue(all(checked[key] for key in (
            "entry", "stop_loss", "take_profit_1", "take_profit_2", "risk_reward"
        )))
        self.assertTrue(any("REBUILT AFTER VOLATILITY CHECK" in item for item in checked["warnings"]))

    def test_sell_direction_survives_structural_stop_rejection_without_levels(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1010}
        result = buy_result(
            signal="SELL",
            entry_price=1.1000,
            stop_price=1.1009,
            take_profit_1_price=1.0985,
            take_profit_2_price=1.0970,
            stop_loss="1.1009",
            take_profit_1="1.0985",
            take_profit_2="1.0970",
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertTrue(checked["entry"])
        self.assertTrue(checked["stop_loss"])
        self.assertTrue(checked["take_profit_1"])
        self.assertTrue(checked["take_profit_2"])
        self.assertTrue(any("REBUILT AFTER STRUCTURAL-STOP CHECK" in item for item in checked["warnings"]))

    def test_stop_below_swing_but_inside_required_atr_buffer_is_rejected(self):
        data = market_context()
        data["timeframes"]["15M"]["recent_swing_low"] = {"price": 1.0990}
        result = validate_chart_analysis(
            buy_result(stop_price=1.0989, stop_loss="1.0989"),
            data,
            "SCALP",
        )
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["market_validation_status"], "PASSED")
        self.assertTrue(result["entry"])
        self.assertTrue(result["stop_loss"])
        self.assertTrue(result["take_profit_1"])
        self.assertTrue(result["take_profit_2"])

    def test_stop_with_sufficient_swing_clearance_but_less_than_080_atr_is_rejected(self):
        result = validate_chart_analysis(
            buy_result(stop_price=1.0993, stop_loss="1.0993"),
            market_context(),
            "SCALP",
        )
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["market_validation_status"], "VOLATILITY_RISK")

    def test_buy_stop_must_be_below_latest_confirmed_swing_low(self):
        result = validate_chart_analysis(
            buy_result(stop_price=1.0997, stop_loss="1.0997"),
            market_context(),
            "SCALP",
        )
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["setup_status"], "WAITING")
        self.assertEqual(result["order_type"], "WAIT")
        self.assertEqual(result["market_validation_status"], "PASSED")
        self.assertTrue(result["entry"])
        self.assertTrue(result["stop_loss"])
        self.assertTrue(result["take_profit_1"])
        self.assertTrue(result["take_profit_2"])
        self.assertTrue(any("REBUILT AFTER STRUCTURAL-STOP CHECK" in item for item in result["warnings"]))


    def test_waiting_scalp_rebuilds_ai_stop_that_fails_confirmed_swing_clearance(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=1.1000,
            stop_price=1.0994,
            take_profit_1_price=1.1012,
            take_profit_2_price=1.1020,
            entry="1.1000",
            stop_loss="1.0994",
            take_profit_1="1.1012",
            take_profit_2="1.1020",
            risk_reward="1:2",
        )

        checked = validate_chart_analysis(result, market_context(), "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.0995)
        self.assertAlmostEqual(checked["stop_price"], 1.09865)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.10086)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1012)
        self.assertEqual(checked["risk_reward"], "1:1.6")
        self.assertTrue(any("WAITING SCALP PLAN REBUILT" in item for item in checked["warnings"]))

    def test_waiting_scalp_rebuilds_bearish_ai_stop_that_fails_swing_clearance(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1005}
        result = {
            **buy_result(
                setup_status="WAITING",
                order_type="WAIT",
                entry_price=1.1000,
                stop_price=1.1006,
                take_profit_1_price=1.0988,
                take_profit_2_price=1.0980,
                entry="1.1000",
                stop_loss="1.1006",
                take_profit_1="1.0988",
                take_profit_2="1.0980",
                risk_reward="1:2",
            ),
            "signal": "SELL",
        }

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.1005)
        self.assertAlmostEqual(checked["stop_price"], 1.10135)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.09914)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.0988)
        self.assertEqual(checked["risk_reward"], "1:1.6")
        self.assertTrue(any("WAITING SCALP PLAN REBUILT" in item for item in checked["warnings"]))

    def test_ready_scalp_with_invalid_structural_stop_rebuilds_verified_waiting_plan(self):
        result = buy_result(
            setup_status="READY",
            order_type="MARKET",
            entry_price=1.1000,
            stop_price=1.0994,
            take_profit_1_price=1.1012,
            take_profit_2_price=1.1020,
        )

        checked = validate_chart_analysis(result, market_context(), "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.0995)
        self.assertAlmostEqual(checked["stop_price"], 1.09865)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.10086)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1012)
        self.assertTrue(all(checked[key] for key in (
            "entry", "stop_loss", "take_profit_1", "take_profit_2", "risk_reward"
        )))
        self.assertTrue(any("REBUILT AFTER STRUCTURAL-STOP CHECK" in item for item in checked["warnings"]))

    def test_waiting_buy_without_ai_levels_gets_verified_conditional_levels(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            entry="",
            stop_loss="",
            take_profit_1="",
            take_profit_2="",
            risk_reward="",
        )
        checked = validate_chart_analysis(result, market_context(), "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.0995)
        self.assertAlmostEqual(checked["stop_price"], 1.09865)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.10086)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1012)
        self.assertEqual(checked["risk_reward"], "1:1.6")
        self.assertTrue(all(checked[key] for key in (
            "entry", "stop_loss", "take_profit_1", "take_profit_2", "risk_reward"
        )))
        self.assertTrue(any("CONDITIONAL LEVELS CALCULATED" in item for item in checked["warnings"]))
        self.assertTrue(any("CONDITIONAL LEVELS ONLY" in item for item in checked["warnings"]))

    def test_waiting_buy_uses_nearby_confirmed_micro_pivot_when_broad_swing_is_too_far(self):
        data = market_context()
        # The broad swing is too far away for a small pullback entry, but the
        # most recent completed 15M candles contain a confirmed local pivot.
        data["timeframes"]["15M"]["recent_swing_low"] = {"price": 1.0970}
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            entry="",
            stop_loss="",
            take_profit_1="",
            take_profit_2="",
            risk_reward="",
        )

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.0995)
        self.assertAlmostEqual(checked["stop_price"], 1.09685)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.10374)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1048)
        self.assertEqual(checked["risk_reward"], "1:1.6")
        self.assertTrue(all(checked[key] for key in (
            "entry", "stop_loss", "take_profit_1", "take_profit_2", "risk_reward"
        )))

    def test_waiting_sell_uses_nearby_confirmed_micro_pivot_when_broad_swing_is_too_far(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        original = data["timeframes"]["15M"]["candles"]
        mirrored = []
        for bar in original:
            mirrored.append({
                "time": bar.get("time"),
                "open": 2.2 - bar["open"],
                "high": 2.2 - bar["low"],
                "low": 2.2 - bar["high"],
                "close": 2.2 - bar["close"],
            })
        data["timeframes"]["15M"]["candles"] = mirrored
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1030}
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            entry="",
            stop_loss="",
            take_profit_1="",
            take_profit_2="",
            risk_reward="",
        )
        result["signal"] = "SELL"

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.1005)
        self.assertTrue(all(checked[key] for key in (
            "entry", "stop_loss", "take_profit_1", "take_profit_2", "risk_reward"
        )))

    def test_waiting_sell_without_ai_levels_gets_verified_conditional_levels(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1005}
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            entry="",
            stop_loss="",
            take_profit_1="",
            take_profit_2="",
            risk_reward="",
        )
        result["signal"] = "SELL"
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.1005)
        self.assertAlmostEqual(checked["stop_price"], 1.10135)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.09914)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.0988)
        self.assertEqual(checked["risk_reward"], "1:1.6")

    def test_waiting_without_swing_pivot_uses_completed_range_extreme(self):
        data = market_context()
        data["timeframes"]["15M"]["recent_swing_low"] = None
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            entry="",
            stop_loss="",
            take_profit_1="",
            take_profit_2="",
            risk_reward="",
        )
        checked = validate_chart_analysis(result, data, "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["entry_price"], 1.0995)
        self.assertAlmostEqual(checked["stop_price"], 1.09865)
        self.assertAlmostEqual(checked["take_profit_1_price"], 1.10086)
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1012)
        self.assertTrue(all(checked[key] for key in (
            "entry", "stop_loss", "take_profit_1", "take_profit_2", "risk_reward"
        )))
        self.assertTrue(any("CONDITIONAL LEVELS CALCULATED" in item for item in checked["warnings"]))

    def test_scalp_tp2_is_capped_at_2r_for_a_waiting_buy_plan(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=1.1000,
            stop_price=1.0990,
            take_profit_1_price=1.1015,
            take_profit_2_price=1.1030,
            entry="1.1000",
            stop_loss="1.0990",
            take_profit_1="1.1015",
            take_profit_2="1.1030",
        )

        checked = validate_chart_analysis(result, market_context(), "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1020)
        self.assertEqual(checked["take_profit_2"], "1.102")
        self.assertTrue(any("SCALP TP2 CAPPED AT 2.00R" in item for item in checked["warnings"]))

    def test_scalp_tp2_is_capped_at_2r_for_a_waiting_sell_plan(self):
        data = market_context()
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["recent_swing_high"] = {"price": 1.1005}
        result = {
            **buy_result(
                setup_status="WAITING",
                order_type="WAIT",
                entry_price=1.1000,
                stop_price=1.1010,
                take_profit_1_price=1.0985,
                take_profit_2_price=1.0970,
                entry="1.1000",
                stop_loss="1.1010",
                take_profit_1="1.0985",
                take_profit_2="1.0970",
            ),
            "signal": "SELL",
        }

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "SELL")
        self.assertEqual(checked["market_validation_status"], "PASSED")
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.0980)
        self.assertEqual(checked["take_profit_2"], "1.098")

    def test_scalp_rejects_tp1_that_leaves_no_room_for_a_later_tp2_under_2r(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            entry_price=1.1000,
            stop_price=1.0990,
            take_profit_1_price=1.1020,
            take_profit_2_price=1.1030,
        )

        checked = validate_chart_analysis(result, market_context(), "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_validation_status"], "SCALP_TP2_WINDOW_EXCEEDED")
        self.assertEqual(checked["take_profit_2_price"], 0.0)

    def test_waiting_complete_core_levels_gets_tp2_calculated(self):
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            take_profit_2_price=0,
            take_profit_2="",
            take_profit_1_price=1.1015,
            take_profit_1="1.1015",
        )
        checked = validate_chart_analysis(result, market_context(), "SCALP")
        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertAlmostEqual(checked["take_profit_2_price"], 1.1020)
        self.assertTrue(checked["take_profit_2"])


    def test_quote_timestamp_accepts_unix_timestamp_strings(self):
        parsed = _quote_timestamp("1796814000")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_live_quote_uses_timestamped_provider_price_and_bid_ask(self):
        now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "symbol": "XAU/USD",
            "close": "4210.50",
            "bid": "4210.40",
            "ask": "4210.60",
            "last_update_at": "2026-12-09T11:59:30Z",
        }).encode()
        with patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}), patch("handlers.chart_market_validation.read_shared_cache", return_value=None), patch("handlers.chart_market_validation.claim_shared_cache_refresh", return_value=True), patch("handlers.chart_market_validation.claim_provider_credits", return_value=1), patch("handlers.chart_market_validation.write_shared_cache"), patch("handlers.chart_market_validation.release_shared_cache_refresh"), patch("handlers.chart_market_validation.urllib.request.urlopen", return_value=response):
            quote = _load_live_quote("XAUUSD", now)
        self.assertEqual(quote["price"], 4210.50)
        self.assertEqual(quote["bid"], 4210.40)
        self.assertEqual(quote["ask"], 4210.60)
        self.assertEqual(quote["age_seconds"], 30)

    def test_live_quote_waits_for_another_invocation_to_publish_first_quote(self):
        now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
        quote_payload = {
            "symbol": "XAU/USD",
            "price": "4210.50",
            "bid": "4210.40",
            "ask": "4210.60",
            "quote_at": "2026-12-09T11:59:30Z",
        }
        empty_row = {"payload": {}, "updated_at": "2026-12-09T12:00:00Z"}
        ready_row = {"payload": quote_payload, "updated_at": "2026-12-09T12:00:00Z"}
        with patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}):
            with patch("handlers.chart_market_validation.read_shared_cache", side_effect=[empty_row, ready_row]):
                with patch("handlers.chart_market_validation.claim_shared_cache_refresh", return_value=False):
                    with patch("handlers.chart_market_validation.time.sleep"):
                        quote = _load_live_quote("XAUUSD", now)
        self.assertEqual(quote["price"], 4210.50)
        self.assertEqual(quote["age_seconds"], 30)

    def test_stale_live_quote_is_rejected_instead_of_using_old_candle_close(self):
        now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "symbol": "XAU/USD",
            "close": "4210.50",
            "last_update_at": "2026-12-09T11:50:00Z",
        }).encode()
        with patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}), patch("handlers.chart_market_validation.read_shared_cache", return_value=None), patch("handlers.chart_market_validation.claim_shared_cache_refresh", return_value=True), patch("handlers.chart_market_validation.claim_provider_credits", return_value=1), patch("handlers.chart_market_validation.write_shared_cache"), patch("handlers.chart_market_validation.release_shared_cache_refresh"), patch("handlers.chart_market_validation.urllib.request.urlopen", return_value=response):
            with self.assertRaisesRegex(RuntimeError, "stale"):
                _load_live_quote("XAUUSD", now)

    def test_candle_only_validation_returns_conditional_levels_without_live_quote(self):
        data = market_context()
        data["status"] = "CANDLES_READY"
        data["reference_price"] = 3833.0847
        data["as_of"] = "2026-12-09T22:00:00Z"
        data["message"] = "The latest live quote is stale or has an invalid timestamp."
        frame = data["timeframes"]["15M"]
        frame["atr14"] = 30.58253928571425
        frame["trend"] = "BULLISH"
        frame["recent_swing_low"] = {"price": 3822.7761}

        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            observed_current_price=3833.06,
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            entry="",
            stop_loss="",
            take_profit_1="",
            take_profit_2="",
            risk_reward="",
        )
        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "BUY")
        self.assertEqual(checked["setup_status"], "WAITING")
        self.assertEqual(checked["order_type"], "WAIT")
        self.assertEqual(checked["market_data_status"], "CANDLES_READY")
        self.assertEqual(checked["market_validation_status"], "CANDLE_ONLY_CONDITIONAL")
        self.assertAlmostEqual(checked["entry_price"], 3822.7761)
        self.assertAlmostEqual(checked["stop_price"], 3796.7809416071427)
        self.assertAlmostEqual(checked["take_profit_1_price"], 3864.3683534285715)
        self.assertAlmostEqual(checked["take_profit_2_price"], 3874.7664167857147)
        self.assertTrue(all(checked[key] for key in (
            "entry", "stop_loss", "take_profit_1", "take_profit_2", "risk_reward"
        )))
        self.assertTrue(any("CANDLE-ONLY CONDITIONAL LEVELS" in item for item in checked["warnings"]))

    def test_candle_price_mismatch_rejects_waiting_scalp_when_live_quote_is_unavailable(self):
        data = market_context()
        data["status"] = "CANDLES_READY"
        data["reference_price"] = 1.1200
        data["as_of"] = "2026-12-11T08:30:00Z"
        data["message"] = "The latest live quote is stale or has an invalid timestamp."
        data["timeframes"]["4H"]["trend"] = "BEARISH"
        data["timeframes"]["15M"]["trend"] = "BEARISH"
        result = buy_result(
            setup_status="WAITING",
            order_type="WAIT",
            observed_current_price=1.1000,
            entry_price=0,
            stop_price=0,
            take_profit_1_price=0,
            take_profit_2_price=0,
            entry="",
            stop_loss="",
            take_profit_1="",
            take_profit_2="",
            risk_reward="",
        )
        result["signal"] = "SELL"

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "NO TRADE")
        self.assertEqual(checked["setup_status"], "NO_SETUP")
        self.assertEqual(checked["order_type"], "NONE")
        self.assertEqual(checked["market_data_status"], "CANDLES_READY")
        self.assertEqual(checked["market_validation_status"], "CANDLE_ONLY_PRICE_MISMATCH")
        self.assertEqual(checked["entry_price"], 0.0)
        self.assertEqual(checked["stop_price"], 0.0)
        self.assertEqual(checked["take_profit_1_price"], 0.0)
        self.assertEqual(checked["take_profit_2_price"], 0.0)

    def test_candle_price_mismatch_still_withholds_ready_trade_levels(self):
        data = market_context()
        data["status"] = "CANDLES_READY"
        data["reference_price"] = 1.1200
        data["as_of"] = "2026-12-11T08:30:00Z"
        result = buy_result(observed_current_price=1.1000)

        checked = validate_chart_analysis(result, data, "SCALP")

        self.assertEqual(checked["signal"], "NO TRADE")
        self.assertEqual(checked["setup_status"], "NO_SETUP")
        self.assertEqual(checked["order_type"], "NONE")
        self.assertEqual(checked["market_validation_status"], "CANDLE_ONLY_PRICE_MISMATCH")
        self.assertEqual(checked["entry_price"], 0.0)
        self.assertEqual(checked["stop_price"], 0.0)
        self.assertEqual(checked["take_profit_1_price"], 0.0)
        self.assertEqual(checked["take_profit_2_price"], 0.0)

    def test_chart_market_context_preserves_fresh_candles_when_quote_is_stale(self):
        now = datetime.now(timezone.utc)
        frame_4h = {
            "as_of": "2026-12-09T20:00:00Z",
            "close": 4200.0,
            "atr14": 10.0,
            "trend": "BULLISH",
            "recent_swing_high": {"price": 4210.0},
            "recent_swing_low": {"price": 4190.0},
            "candles": [],
        }
        frame_15m = {
            "as_of": "2026-12-09T21:45:00Z",
            "close": 4201.0,
            "atr14": 2.0,
            "trend": "BULLISH",
            "recent_swing_high": {"price": 4205.0},
            "recent_swing_low": {"price": 4198.0},
            "candles": [],
        }
        quote_error = RuntimeError("The latest live quote is stale or has an invalid timestamp.")
        with patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}), \
             patch("handlers.chart_market_validation._timeframe_context", side_effect=[frame_4h, frame_15m]), \
             patch("handlers.chart_market_validation._load_live_quote", side_effect=quote_error):
            context = build_chart_market_context("XAUUSD")

        self.assertEqual(context["status"], "CANDLES_READY")
        self.assertEqual(context["reference_price"], 4201.0)
        self.assertEqual(context["timeframes"]["4H"], frame_4h)
        self.assertEqual(context["timeframes"]["15M"], frame_15m)
        self.assertIn("stale", context["message"])

    def test_chart_market_context_uses_live_quote_not_completed_candle_close(self):
        now = datetime.now(timezone.utc)
        frame = {
            "as_of": "2026-12-09T11:45:00Z",
            "close": 4200.0,
            "atr14": 10.0,
            "trend": "BULLISH",
            "recent_swing_high": {"price": 4210.0},
            "recent_swing_low": {"price": 4190.0},
            "candles": [],
        }
        quote = {
            "price": 4212.5, "bid": 4212.4, "ask": 4212.6,
            "as_of": now.isoformat().replace("+00:00", "Z"),
            "age_seconds": 0, "spread": 0.2,
        }
        with patch.dict("os.environ", {"TWELVE_DATA_API_KEY": "test-key"}), patch("handlers.chart_market_validation._timeframe_context", return_value=frame), patch("handlers.chart_market_validation._load_live_quote", return_value=quote):
            context = build_chart_market_context("XAUUSD")
        self.assertEqual(context["reference_price"], 4212.5)
        self.assertEqual(context["quote_as_of"], quote["as_of"])
        self.assertEqual(context["price_basis"], "timestamped Twelve Data quote; not the user's broker bid/ask")
        self.assertEqual(context["quote_bid"], 4212.4)
        self.assertEqual(context["timeframes"]["15M"]["close"], 4200.0)


if __name__ == "__main__":
    unittest.main()
