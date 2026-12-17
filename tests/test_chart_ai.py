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
        symbol, timeframe, rows, question, drawings, image, context = _validate({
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
        self.assertIsNone(image)
        self.assertEqual(context, "")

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

    def test_reference_jpeg_is_accepted_and_conversation_context_is_returned(self):
        import base64
        image_bytes = b"\\xff\\xd8\\xff" + b"chart-reference"
        data_url = "data:image/jpeg;base64," + base64.b64encode(image_bytes).decode("ascii")
        result = _validate({
            "symbol": "EURUSD", "timeframe": "15min", "candles": candles(),
            "image_data_url": data_url, "conversation_context": "Earlier: mark the sweep."
        })
        self.assertEqual(result[5]["mime_type"], "image/jpeg")
        self.assertEqual(base64.b64decode(result[5]["data"]), image_bytes)
        self.assertEqual(result[6], "Earlier: mark the sweep.")

    def test_invalid_reference_image_format_is_rejected(self):
        import base64
        data_url = "data:image/jpeg;base64," + base64.b64encode(b"not-a-jpeg").decode("ascii")
        with self.assertRaises(ValueError):
            _validate({
                "symbol": "EURUSD", "timeframe": "15min", "candles": candles(),
                "image_data_url": data_url
            })

    def test_oversized_reference_image_is_rejected(self):
        import base64
        data_url = "data:image/jpeg;base64," + base64.b64encode(b"\\xff\\xd8\\xff" + b"x" * 1500000).decode("ascii")
        with self.assertRaises(ValueError):
            _validate({
                "symbol": "EURUSD", "timeframe": "15min", "candles": candles(),
                "image_data_url": data_url
            })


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

    def test_ai_indicator_metadata_and_overlay_colors_are_cleaned(self):
        rows = candles()
        allowed = {row["time"] for row in rows}
        cleaned = _clean_result({
            "bias": "BULLISH",
            "signal": "WAIT",
            "confidence": 77,
            "levels": {},
            "indicator": {
                "name": "ICT Silver Bullet",
                "description": "Marks the requested session and gaps.",
                "rules": ["Mark the 10-11 AM New York window."]
            },
            "annotations": [{
                "type": "rectangle",
                "label": "Bullish FVG",
                "color_hex": "#36A3FF",
                "anchors": [
                    {"time": rows[4]["time"], "price": rows[4]["low"]},
                    {"time": rows[6]["time"], "price": rows[6]["high"]}
                ]
            }, {
                "type": "rectangle",
                "label": "Invented time",
                "anchors": [
                    {"time": "2099-01-01T00:00:00Z", "price": 1.1},
                    {"time": rows[6]["time"], "price": 1.2}
                ]
            }]
        }, allowed)
        self.assertEqual(cleaned["indicator"]["name"], "ICT Silver Bullet")
        self.assertEqual(len(cleaned["annotations"]), 1)
        self.assertEqual(cleaned["annotations"][0]["color_hex"], "#36A3FF")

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
