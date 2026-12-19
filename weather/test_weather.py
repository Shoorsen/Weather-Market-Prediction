"""Run with: python3 -m unittest test_weather.py"""
import unittest
from datetime import date, datetime, timezone

import metar as M
from brackets import evaluate, taker_fee, yes_range

NOW = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc)
RISK = {"margin_f": 1, "max_contracts_per_order": 10, "min_edge_per_contract": 0.01, "max_price": 0.98}


class Parse(unittest.TestCase):
    def test_real_reports(self):
        # Real reports from aviationweather.gov, 18 Dec 2026.
        m = M.parse("METAR KMDW 182253Z 29004KT 10SM FEW040 SCT250 M01/M09 A3015 RMK AO2 SLP222 T10061094", NOW)
        self.assertEqual((m.station, m.kind, m.temp_c, m.temp_prec_c), ("KMDW", "METAR", -0.6, 0.1))
        self.assertEqual(m.obs_time, datetime(2026, 12, 18, 22, 53, tzinfo=timezone.utc))
        m = M.parse("METAR KNYC 182251Z AUTO 10SM OVC075 06/M01 A2999 RMK AO2 SLP146 T00611011", NOW)
        self.assertEqual((m.temp_c, m.max6_c, m.maintenance), (6.1, None, False))

    def test_six_hour_max_and_flags(self):
        m = M.parse("METAR KNYC 181751Z 00000KT 10SM CLR 07/M02 A3001 RMK AO2 SLP160 T00721017 10083 20011 58010 $", NOW)
        self.assertEqual((m.temp_c, m.max6_c, m.maintenance), (7.2, 8.3, True))

    def test_body_only_and_month_rollover(self):
        m = M.parse("SPECI KMDW 302353Z 10SM CLR 12/03 A3010 RMK AO2", datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc))
        self.assertEqual((m.kind, m.temp_c, m.temp_prec_c), ("SPECI", 12.0, 1.0))
        self.assertEqual(m.obs_time.month, 11)


class Bounds(unittest.TestCase):
    def test_lower_bound(self):
        self.assertEqual(M.lower_bound_f(25.6, 0.1), 78)   # 25.55 C = 77.99 F
        self.assertEqual(M.lower_bound_f(25.3, 0.1), 77)   # 25.25 C = 77.45 F
        self.assertEqual(M.lower_bound_f(25.0, 1.0), 76)   # whole degree: anywhere from 24.5 C = 76.1 F
        self.assertEqual(M.lower_bound_f(25.25, 0.0), 77)  # exactly 77.45: rounds down
        self.assertEqual(M.lower_bound_f(-0.6, 0.1), 31)   # -0.65 C = 30.83 F

    def test_climate_day_is_standard_time(self):
        s, e = M.climate_window(date(2026, 7, 4), -5)
        self.assertEqual((s.hour, e.day), (5, 5))           # 05Z to 05Z, even in summer
        self.assertEqual(M.climate_date(datetime(2026, 7, 5, 4, 30, tzinfo=timezone.utc), -5), date(2026, 7, 4))

    def test_six_hour_max_only_inside_the_day(self):
        inside = M.parse("METAR KNYC 181751Z 10SM CLR 07/M02 A3001 RMK AO2 T00721017 10083", NOW)
        srcs = [s for _, _, s in M.bounds_from(inside, -5)]
        self.assertTrue(any("6-hour max" in s for s in srcs))
        straddle = M.parse("METAR KNYC 180551Z 10SM CLR 07/M02 A3001 RMK AO2 T00721017 10083", NOW)
        self.assertFalse(any("6-hour max" in s for _, _, s in M.bounds_from(straddle, -5)))

    def test_require_tenths(self):
        m = M.parse("METAR KMDW 182253Z 10SM CLR 12/03 A3010 RMK AO2", NOW)
        self.assertEqual(M.bounds_from(m, -6, require_tenths=True), [])
        self.assertEqual(len(M.bounds_from(m, -6, require_tenths=False)), 1)


def mk(st, f, c, label, bid=None, ask=None, bsize="50.00", asize="50.00"):
    return {"ticker": f"T-{label}", "strike_type": st, "floor_strike": f, "cap_strike": c, "yes_sub_title": label,
            "yes_bid_dollars": bid, "yes_ask_dollars": ask, "yes_bid_size_fp": bsize, "yes_ask_size_fp": asize}


class Ranges(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(yes_range(mk("between", 72, 73, "72° to 73°")), (72, 73))
        self.assertEqual(yes_range(mk("less", None, 70, "69° or below")), (None, 69))
        self.assertEqual(yes_range(mk("greater", 77, None, "78° or above")), (78, None))
        self.assertIsNone(yes_range(mk("between", 72, 73, "73° to 74°")))   # disagreement: skip

    def test_fees(self):
        self.assertEqual(taker_fee(0.5, 100), 1.75)
        self.assertEqual(taker_fee(0.97, 1), 0.01)

    def test_decisions(self):
        i, _ = evaluate(mk("between", 72, 73, "72° to 73°", bid="0.0500"), 78, RISK, 20)
        self.assertEqual((i.side, i.count, i.price), ("ask", 10, 0.05))
        self.assertAlmostEqual(i.edge, 0.46)                    # 10 x 0.05 - 0.04 fee
        _, why = evaluate(mk("between", 76, 77, "76° to 77°", bid="0.2000"), 78, RISK, 20)
        self.assertEqual(why, "still possible")                 # margin keeps 77 alive at bound 78
        _, why = evaluate(mk("greater", 77, None, "78° or above", ask="0.9000"), 78, RISK, 20)
        self.assertEqual(why, "still possible")
        i, _ = evaluate(mk("greater", 77, None, "78° or above", ask="0.9000"), 79, RISK, 20)
        self.assertEqual((i.side, i.price), ("bid", 0.9))
        _, why = evaluate(mk("between", 72, 73, "72° to 73°", bid="0.0100"), 78, RISK, 20)
        self.assertIn("below minimum", why)                     # 1 cent bid doesn't cover the fee
        i, _ = evaluate(mk("between", 72, 73, "72° to 73°", bid="0.0500"), 78, RISK, 3.0)
        self.assertEqual(i.count, 3)                            # exposure cap: 3 x 0.95 <= 3.00


if __name__ == "__main__":
    unittest.main()
