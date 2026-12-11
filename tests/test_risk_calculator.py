import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from api.risk_calculator import RequestValidationError, _build_response, _validate_input


class RiskCalculatorValidationTests(unittest.TestCase):
    def setUp(self):
        self.body = {
            "instrument": "EURUSD",
            "direction": "BUY",
            "account_equity": 1000,
            "account_currency": "USD",
            "risk_percent": 1,
            "entry": 1.1000,
            "stop_loss": 1.0900,
            "take_profit_1": 1.1200,
            "take_profit_2": 1.1300,
        }

    def test_valid_input_creates_cash_risk_budget(self):
        values = _validate_input(self.body)
        self.assertEqual(values["cash_risk_limit"], 10.0)
        self.assertEqual(values["account_currency"], "USD")

    def test_wait_is_rejected(self):
        body = dict(self.body, direction="WAIT")
        with self.assertRaises(RequestValidationError):
            _validate_input(body)

    def test_wrong_buy_stop_side_is_rejected(self):
        body = dict(self.body, stop_loss=1.1050)
        with self.assertRaises(RequestValidationError):
            _validate_input(body)

    def test_backend_calculates_lot_from_ai_loss_per_standard_lot(self):
        values = _validate_input(self.body)
        ai = {
            "can_estimate": True,
            "cash_loss_for_1_standard_lot": 250.0,
            "contract_assumption": "100,000 base units per standard lot",
            "currency_conversion_assumption": "No conversion required; USD is quote and account currency",
            "explanation": "The standard-lot loss estimate is 250 USD.",
        }
        result = _build_response(values, ai)
        self.assertTrue(result["can_estimate"])
        self.assertEqual(result["recommended_lot_size"], "0.04")
        self.assertEqual(result["estimated_cash_loss_at_stop"], 10.0)
        self.assertEqual(result["estimated_profit_at_tp1"], 20.0)
        self.assertEqual(result["estimated_profit_at_tp2"], 30.0)
        self.assertEqual(result["actual_estimated_risk_percent"], 1.0)
        self.assertTrue(result["within_risk_budget"])
        self.assertEqual(result["lot_size_type"], "risk_compliant")

    def test_ten_dollar_account_shows_minimum_lot_as_over_budget_reference(self):
        body = dict(self.body, account_equity=10, risk_percent=0.5)
        values = _validate_input(body)
        ai = {
            "can_estimate": True,
            "cash_loss_for_1_standard_lot": 1000.0,
            "contract_assumption": "100 troy ounces per XAUUSD standard lot",
            "currency_conversion_assumption": "No conversion required; USD account",
            "explanation": "Estimated standard lot loss is 1000 USD.",
        }
        result = _build_response(values, ai)
        self.assertTrue(result["can_estimate"])
        self.assertEqual(result["recommended_lot_size"], "0.01")
        self.assertEqual(result["estimated_cash_loss_at_stop"], 10.0)
        self.assertEqual(result["cash_risk_limit"], 0.05)
        self.assertFalse(result["within_risk_budget"])
        self.assertEqual(result["lot_size_type"], "minimum_volume_reference")
        self.assertEqual(result["sizing_status"], "minimum_lot_exceeds_risk")
        self.assertEqual(result["actual_estimated_risk_percent"], 100.0)
        self.assertIn("NOT within your selected risk", result["explanation"])

    def test_hundred_dollar_account_at_half_percent_still_shows_minimum_reference(self):
        body = dict(self.body, account_equity=100, risk_percent=0.5)
        values = _validate_input(body)
        ai = {
            "can_estimate": True,
            "cash_loss_for_1_standard_lot": 1000.0,
            "contract_assumption": "100,000 base units per standard lot",
            "currency_conversion_assumption": "No conversion required; USD quote and account currency",
        }
        result = _build_response(values, ai)
        self.assertTrue(result["can_estimate"])
        self.assertEqual(result["recommended_lot_size"], "0.01")
        self.assertEqual(result["cash_risk_limit"], 0.5)
        self.assertEqual(result["estimated_cash_loss_at_stop"], 10.0)
        self.assertFalse(result["within_risk_budget"])
        self.assertEqual(result["actual_estimated_risk_percent"], 10.0)

    def test_invalid_ai_loss_is_not_used(self):
        values = _validate_input(self.body)
        result = _build_response(values, {
            "can_estimate": True,
            "cash_loss_for_1_standard_lot": -100,
            "contract_assumption": "bad",
        })
        self.assertFalse(result["can_estimate"])
        self.assertIsNone(result["recommended_lot_size"])

    def test_ai_declines_unknown_contract(self):
        values = _validate_input(self.body)
        result = _build_response(values, {
            "can_estimate": False,
            "cash_loss_for_1_standard_lot": None,
            "explanation": "The contract size is not reliable enough to estimate.",
        })
        self.assertFalse(result["can_estimate"])
        self.assertIn("not reliable enough", result["explanation"])

    def test_tp2_can_be_omitted(self):
        body = dict(self.body)
        del body["take_profit_2"]
        values = _validate_input(body)
        result = _build_response(values, {
            "can_estimate": True,
            "cash_loss_for_1_standard_lot": 250,
            "contract_assumption": "standard FX",
            "currency_conversion_assumption": "USD quote",
        })
        self.assertTrue(result["can_estimate"])
        self.assertIsNone(result["risk_reward_tp2"])
        self.assertIsNone(result["estimated_profit_at_tp2"])


if __name__ == "__main__":
    unittest.main()
