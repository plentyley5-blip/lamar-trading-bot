import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from handlers.chart_ai import _clean_result, _validate


def candles(count=24):
    rows = []
    for index in range(count):
        price = 1.1000 + index * 0.0001
        rows.append({
            "time": "2026-12-13T10:{:02d}:00Z".format(index),
            "open": price,
            "high": price + 0.0002,
            "low": price - 0.0002,
            "close": price + 0.00005,
        })
    return rows


class ChartAiRequestValidationTests(unittest.TestCase):
    def test_valid_chart_request_accepts_supported_symbol_timeframe_and_ohlc(self):
        symbol, timeframe, rows, question, drawings = _validate({
            "symbol": "EURUSD",
            "timeframe": "15min",
            "candles": candles(),
            "question": "Analyse this chart",
            "drawings": [],
        })
        self.assertEqual(symbol, "EURUSD")
        self.assertEqual(timeframe, "15min")
        self.assertEqual(len(rows), 24)
        self.assertEqual(question, "Analyse this chart")
        self.assertEqual(drawings, [])

    def test_unsupported_timeframe_is_rejected(self):
        with self.assertRaises(ValueError):
            _validate({"symbol": "EURUSD", "timeframe": "2min", "candles": candles()})

    def test_too_few_candles_are_rejected(self):
        with self.assertRaises(ValueError):
            _validate({"symbol": "EURUSD", "timeframe": "15min", "candles": candles(10)})

    def test_inconsistent_ohlc_is_rejected(self):
        rows = candles()
        rows[3]["high"] = rows[3]["low"] - 0.01
        with self.assertRaises(ValueError):
            _validate({"symbol": "EURUSD", "timeframe": "15min", "candles": rows})

    def test_invalid_symbol_is_rejected(self):
        with self.assertRaises(ValueError):
            _validate({"symbol": "EUR/USD<script>", "timeframe": "15min", "candles": candles()})


class ChartAiResponseValidationTests(unittest.TestCase):
    def test_directional_signal_without_complete_levels_becomes_wait(self):
        cleaned = _clean_result({
            "bias": "BULLISH",
            "signal": "BUY",
            "confidence": 85,
            "levels": {"entry": 1.10, "stop_loss": None, "targets": []},
            "annotations": [],
        })
        self.assertEqual(cleaned["bias"], "BULLISH")
        self.assertEqual(cleaned["signal"], "WAIT")
        self.assertIsNone(cleaned["levels"]["stop_loss"])

    def test_valid_drawable_annotations_are_kept_and_unknown_types_removed(self):
        cleaned = _clean_result({
            "bias": "NEUTRAL",
            "signal": "WAIT",
            "confidence": 42,
            "levels": {"entry": None, "stop_loss": None, "targets": []},
            "annotations": [
                {"type": "horizontal_line", "price": 1.1050, "label": "Resistance"},
                {"type": "execute_order", "price": 1.1050},
                {"type": "trendline", "anchors": [
                    {"time": "2026-12-13T10:00:00Z", "price": 1.1000},
                    {"time": "2026-12-13T10:15:00Z", "price": 1.1060},
                ]},
            ],
        })
        self.assertEqual(len(cleaned["annotations"]), 2)
        self.assertEqual(cleaned["annotations"][0]["type"], "horizontal_line")
        self.assertEqual(cleaned["annotations"][1]["type"], "trendline")

    def test_invalid_direction_values_are_normalized(self):
        cleaned = _clean_result({
            "bias": "CERTAIN PROFIT",
            "signal": "AUTOBUY",
            "levels": {},
            "annotations": [],
        })
        self.assertEqual(cleaned["bias"], "NEUTRAL")
        self.assertEqual(cleaned["signal"], "WAIT")


if __name__ == "__main__":
    unittest.main()
