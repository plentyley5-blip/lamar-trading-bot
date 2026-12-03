import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from handlers.chart_market_validation import _timeframe_context, validate_chart_analysis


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
                "candles": [],
            },
        },
    }


def buy_result(**overrides):
    result = {
        "signal": "BUY",
        "setup_status": "READY",
        "order_type": "MARKET",
        "observed_current_price": 1.1000,
        "entry_price": 1.1000,
        "stop_price": 1.0990,
        "take_profit_1_price": 1.1020,
        "take_profit_2_price": 1.1030,
        "entry": "1.1000",
        "stop_loss": "1.0990",
        "take_profit_1": "1.1020",
        "take_profit_2": "1.1030",
        "risk_reward": "1:2",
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

    def test_missing_market_data_blocks_executable_trade(self):
        result = validate_chart_analysis(buy_result(), {
            "status": "UNAVAILABLE",
            "message": "Provider did not return a fresh candle.",
        }, "SCALP")
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["order_type"], "NONE")
        self.assertEqual(result["market_validation_status"], "UNAVAILABLE")
        self.assertEqual(result["entry"], "")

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
        self.assertEqual(result["risk_reward"], "1:2.0")
        self.assertAlmostEqual(result["observed_current_price"], 1.1)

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
            "take_profit_1_price": 1.0980,
            "take_profit_2_price": 1.0970,
            "entry": "1.1000",
            "stop_loss": "1.1010",
            "take_profit_1": "1.0980",
            "take_profit_2": "1.0970",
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

    def test_low_reward_to_risk_is_rejected(self):
        result = validate_chart_analysis(
            buy_result(take_profit_1_price=1.1005, take_profit_1="1.1005"),
            market_context(),
            "SCALP",
        )
        self.assertEqual(result["signal"], "NO TRADE")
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
        self.assertEqual(checked["signal"], "NO TRADE")
        self.assertEqual(checked["market_validation_status"], "VOLATILITY_RISK")
        self.assertEqual(checked["entry"], "")
        self.assertEqual(checked["stop_loss"], "")

    def test_stop_below_swing_but_inside_required_atr_buffer_is_rejected(self):
        data = market_context()
        data["timeframes"]["15M"]["recent_swing_low"] = {"price": 1.0990}
        result = validate_chart_analysis(
            buy_result(stop_price=1.0989, stop_loss="1.0989"),
            data,
            "SCALP",
        )
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "STRUCTURAL_STOP")

    def test_stop_with_sufficient_swing_clearance_but_less_than_080_atr_is_rejected(self):
        result = validate_chart_analysis(
            buy_result(stop_price=1.0993, stop_loss="1.0993"),
            market_context(),
            "SCALP",
        )
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "VOLATILITY_RISK")

    def test_buy_stop_must_be_below_latest_confirmed_swing_low(self):
        result = validate_chart_analysis(
            buy_result(stop_price=1.0997, stop_loss="1.0997"),
            market_context(),
            "SCALP",
        )
        self.assertEqual(result["signal"], "NO TRADE")
        self.assertEqual(result["market_validation_status"], "STRUCTURAL_STOP")


if __name__ == "__main__":
    unittest.main()
