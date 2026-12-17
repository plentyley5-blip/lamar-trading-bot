import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from handlers.mt5_trader import RequestError, _vps_risk_settings


class ManagedVpsRiskSettingsTests(unittest.TestCase):
    def test_all_six_mini_app_settings_are_forwarded(self):
        body = {
            "risk_per_trade": 0.4,
            "max_daily_loss_percent": 2.5,
            "max_open_positions": 7,
            "max_trades_per_day": 35,
            "max_lot": 0.2,
            "profit_target_usd": 40,
        }
        self.assertEqual(_vps_risk_settings(body), body)

    def test_session_profit_target_is_not_dropped(self):
        result = _vps_risk_settings({"profit_target_usd": 25})
        self.assertEqual(result, {"profit_target_usd": 25.0})

    def test_open_positions_supports_existing_mini_app_range(self):
        self.assertEqual(
            _vps_risk_settings({"max_open_positions": 10}),
            {"max_open_positions": 10},
        )

    def test_trades_per_day_supports_existing_mini_app_range(self):
        self.assertEqual(
            _vps_risk_settings({"max_trades_per_day": 50}),
            {"max_trades_per_day": 50},
        )

    def test_out_of_range_values_are_rejected(self):
        invalid = [
            {"risk_per_trade": 1.1},
            {"max_daily_loss_percent": 5.1},
            {"max_open_positions": 11},
            {"max_trades_per_day": 51},
            {"max_lot": 0.009},
            {"max_lot": 100.01},
            {"profit_target_usd": 4.99},
            {"profit_target_usd": 100.01},
        ]
        for body in invalid:
            with self.subTest(body=body):
                with self.assertRaises(RequestError):
                    _vps_risk_settings(body)

    def test_lot_ceiling_supports_scaled_gold_entries(self):
        for maximum in (0.51, 1.0, 2.5, 5.0):
            with self.subTest(max_lot=maximum):
                self.assertEqual(
                    _vps_risk_settings({"max_lot": maximum}),
                    {"max_lot": maximum},
                )

    def test_fractional_position_and_trade_caps_are_rejected(self):
        for body in ({"max_open_positions": 2.5}, {"max_trades_per_day": 8.5}):
            with self.subTest(body=body):
                with self.assertRaises(RequestError):
                    _vps_risk_settings(body)

    def test_new_basket_controls_are_forwarded(self):
        body = {
            "basket_order_count": 9,
            "basket_tp_mode": "PERCENT",
            "basket_tp_percent": 30,
            "basket_sl_percent": 40,
            "close_on_opposite_signal": True,
            "auto_lot_enabled": True,
            "auto_lot_risk_percent": 2.5,
            "spread_filter_points": 30,
            "entry_ema_period": 9,
            "entry_rsi_period": 14,
            "entry_rsi_buy": 55,
            "entry_rsi_sell": 45,
            "trading_hours_enabled": True,
            "trading_start_hour": 7,
            "trading_stop_hour": 18,
        }
        self.assertEqual(_vps_risk_settings(body), {
            **body,
            "basket_order_count": 9,
            "basket_tp_percent": 30.0,
            "basket_sl_percent": 40.0,
            "auto_lot_risk_percent": 2.5,
            "spread_filter_points": 30,
            "entry_ema_period": 9,
            "entry_rsi_period": 14,
            "entry_rsi_buy": 55.0,
            "entry_rsi_sell": 45.0,
            "trading_start_hour": 7,
            "trading_stop_hour": 18,
        })

    def test_manual_lot_steps_are_accepted_by_vps_api(self):
        steps = [
            {"balance_min_usd": 5, "lot": 0.01},
            {"balance_min_usd": 90, "lot": 0.03},
            {"balance_min_usd": 152, "lot": 0.05},
        ]
        self.assertEqual(
            _vps_risk_settings({"manual_lot_steps": steps}),
            {"manual_lot_steps": [
                {"balance_min_usd": 5.0, "lot": 0.01},
                {"balance_min_usd": 90.0, "lot": 0.03},
                {"balance_min_usd": 152.0, "lot": 0.05},
            ]},
        )

    def test_invalid_new_basket_controls_are_rejected(self):
        invalid = [
            {"basket_order_count": 4},
            {"basket_order_count": 10},
            {"basket_tp_mode": "MONEY"},
            {"basket_tp_percent": 0},
            {"basket_sl_percent": 101},
            {"auto_lot_enabled": "true"},
            {"entry_rsi_buy": 45},
            {"manual_lot_steps": [
                {"balance_min_usd": 100, "lot": 0.01},
                {"balance_min_usd": 90, "lot": 0.02},
            ]},
        ]
        for body in invalid:
            with self.subTest(body=body):
                with self.assertRaises(RequestError):
                    _vps_risk_settings(body)

    def test_empty_settings_are_rejected(self):
        with self.assertRaises(RequestError):
            _vps_risk_settings({})


if __name__ == "__main__":
    unittest.main()
