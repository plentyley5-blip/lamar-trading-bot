import unittest

from handlers.news_signal import normalize_key_zones
from handlers.market_candles import INTERVALS


class NewsChartZoneTests(unittest.TestCase):
    def setUp(self):
        # A deterministic OHLC window with a bounded price range and positive ATR.
        self.rows = []
        for index in range(60):
            base = 100.0 + (0.25 if index % 2 else -0.25)
            self.rows.append({
                "open": base,
                "high": base + 0.5,
                "low": base - 0.5,
                "close": base + (0.1 if index % 2 else -0.1),
            })

    def test_keeps_only_observed_and_distinct_zones(self):
        zones = normalize_key_zones([
            {"kind": "SUPPORT", "lower": 99.3, "upper": 99.7,
             "label": "Intraday support", "reason": "Repeated lows"},
            {"kind": "DEMAND", "lower": 99.35, "upper": 99.65,
             "label": "Duplicate demand", "reason": "Same reaction area"},
            {"kind": "RESISTANCE", "lower": 100.2, "upper": 100.6,
             "label": "Intraday resistance", "reason": "Repeated highs"},
            {"kind": "SUPPLY", "lower": 80.0, "upper": 80.2,
             "label": "Unobserved", "reason": "Outside supplied candles"},
        ], self.rows)

        self.assertEqual(len(zones), 2)
        self.assertEqual(zones[0]["kind"], "SUPPORT")
        self.assertEqual(zones[1]["kind"], "RESISTANCE")

    def test_rejects_non_finite_invalid_and_overwide_zones(self):
        zones = normalize_key_zones([
            {"kind": "SUPPORT", "lower": float("nan"), "upper": 99.5},
            {"kind": "SUPPORT", "lower": 99.5, "upper": 99.4},
            {"kind": "RESISTANCE", "lower": 99.0, "upper": 102.0},
            {"kind": "UNKNOWN", "lower": 100.0, "upper": 100.2},
        ], self.rows)
        self.assertEqual(zones, [])

    def test_keeps_all_distinct_valid_zones_up_to_twelve(self):
        raw = [
            {"kind": kind, "lower": lower, "upper": upper,
             "label": kind + str(index), "reason": "Observed reaction"}
            for index, (kind, lower, upper) in enumerate([
                ("SUPPORT", 99.0, 99.04),
                ("RESISTANCE", 99.08, 99.12),
                ("DEMAND", 99.16, 99.20),
                ("SUPPLY", 99.24, 99.28),
                ("SUPPORT", 99.32, 99.36),
                ("RESISTANCE", 99.40, 99.44),
                ("DEMAND", 99.48, 99.52),
                ("SUPPLY", 99.56, 99.60),
                ("SUPPORT", 99.64, 99.68),
                ("RESISTANCE", 99.72, 99.76),
                ("DEMAND", 99.80, 99.84),
                ("SUPPLY", 99.88, 99.92),
                ("SUPPORT", 99.96, 100.00),
            ])
        ]
        zones = normalize_key_zones(raw, self.rows)
        self.assertEqual(len(zones), 12)
        self.assertEqual(zones[-1]["label"], "SUPPLY11")

    def test_terminal_timeframes_include_m30_and_daily(self):
        self.assertEqual(INTERVALS.get("30min"), "30min")
        self.assertEqual(INTERVALS.get("1day"), "1day")


if __name__ == "__main__":
    unittest.main()
