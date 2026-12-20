"""Run with: python3 -m unittest test_tempbot.py -v"""
import unittest
from datetime import datetime, timedelta, timezone

import model as M
import strategy as S
from wx import parse_metar

NOW = datetime(2026, 12, 19, 23, 0, tzinfo=timezone.utc)        # 6 PM in New York (EST)
START, END = datetime(2026, 12, 19, 5, tzinfo=timezone.utc), datetime(2026, 12, 20, 5, tzinfo=timezone.utc)
CFG = {"edge": 0.04, "take_edge": 0.12, "quote_size": 3, "max_position": 15, "inventory_skew": 0.03}


def metar(hhmm, tgroup, extra=""):
    return parse_metar(f"METAR KNYC 19{hhmm}Z AUTO 10SM CLR 05/M02 A3001 RMK AO2 {tgroup} {extra}".strip(), NOW)


def hourly(start, temps):
    return [(start + timedelta(hours=i), float(t)) for i, t in enumerate(temps)]


class Parse(unittest.TestCase):
    def test_groups(self):
        m = parse_metar("METAR KNYC 192351Z AUTO 10SM CLR 06/M01 A2999 RMK AO2 SLP146 T00611011 10083 21006 400831006", NOW)
        self.assertEqual((m.temp_c, m.max6_c, m.min6_c, m.max24_c, m.min24_c), (6.1, 8.3, -0.6, 8.3, -0.6))


class Model(unittest.TestCase):
    def test_late_day_high_is_pinned_by_observations(self):
        reps = [metar("1451", "T02560122"), metar("1751", "T02170122"), metar("2251", "T01500122")]
        fc = hourly(NOW, [57, 55, 54, 53, 52, 51])              # evening, well below the 78F seen
        e = M.estimate("high", reps, fc, START, END, NOW, seed=1)
        self.assertEqual(e.prob_range(None, 77), 0.0)          # can't come in below the reading
        self.assertGreater(e.prob_range(78, 79), 0.93)
        self.assertGreater(e.prob_range(78, 80), 0.995)
        self.assertAlmostEqual(e.so_far, 78.08, places=1)

    def test_max_group_removes_the_allowance(self):
        # 41.0F hourly readings, and the 6-hour max group says 5.0C = 41.0F was the top
        reps = [metar("1751", "T00500000", "10050"), metar("2351", "T00390000", "10050")]
        fc = hourly(NOW, [38, 37, 36, 35, 34, 33])
        e = M.estimate("high", reps, fc, START, END, NOW, seed=1)
        self.assertGreater(e.prob_range(41, 41), 0.95)        # not ~50% for 42 any more

    def test_maintenance_flag_keeps_readings(self):
        reps = [metar("1951", "T01500122", "$"), metar("2251", "T01440122", "$")]
        e = M.estimate("high", reps, hourly(NOW, [55, 54, 53]), START, END, NOW, seed=1)
        self.assertIsNotNone(e.so_far)

    def test_whole_degree_reports_without_remarks(self):
        # KMCO style: no RMK section, so 17C only (62.6F, really 61.7 to 63.5F)
        reps = [parse_metar("METAR KMCO 192153Z 31007KT 10SM BKN250 17/03 A2997", NOW),
                parse_metar("METAR KMCO 192253Z 32007KT 10SM BKN250 14/03 A2999", NOW)]
        e = M.estimate("high", reps, hourly(NOW, [56, 55, 54]), START, END, NOW, seed=1)
        self.assertAlmostEqual(e.so_far, 62.6, places=1)
        self.assertGreater(e.prob_range(62, 64), 0.95)

    def test_morning_follows_the_forecast(self):
        now = START + timedelta(hours=2)
        fc = hourly(now, [38, 40, 43, 46, 48, 50, 49, 47, 44, 42])
        e = M.estimate("high", [], fc, START, END, now, seed=2)
        self.assertTrue(49.5 < e.mean < 52.5, e.mean)
        self.assertTrue(1.0 < e.sd < 3.0, e.sd)

    def test_forecast_miss_shifts_the_estimate(self):
        now = START + timedelta(hours=5)
        fc = hourly(now - timedelta(minutes=9), [40, 43, 46, 48, 50, 49, 47])
        cold = M.estimate("high", [], fc, START, END, now, seed=3)
        warm = M.estimate("high", [parse_metar("METAR KNYC 190951Z AUTO 10SM CLR 07/M02 A3001 RMK AO2 T00720022", NOW)],
                          fc, START, END, now, seed=3)                     # 45F observed vs 40F forecast
        self.assertGreater(warm.bias, 4)
        self.assertGreater(warm.mean, cold.mean + 2)

    def test_low_mirrors_high(self):
        reps = [metar("1051", "T10061094"), metar("1451", "T00300094")]  # -0.6C = 30.9F early morning
        fc = hourly(NOW, [36, 35, 35, 34, 34, 34])
        e = M.estimate("low", reps, fc, START, END, NOW, seed=4)
        self.assertEqual(e.prob_range(32, None), 0.0)
        self.assertGreater(e.prob_range(29, 31), 0.99)


def mk(st, f, c, label, bid=None, ask=None, bs="50.00", az="50.00"):
    return {"ticker": "T", "strike_type": st, "floor_strike": f, "cap_strike": c, "yes_sub_title": label,
            "yes_bid_dollars": bid, "yes_ask_dollars": ask, "yes_bid_size_fp": bs, "yes_ask_size_fp": az}


class Strategy(unittest.TestCase):
    def test_take_profit_and_stop_loss(self):
        cfg = {"take_profit": 0.10, "stop_loss": 0.15}
        m = mk("between", 33, 34, "33 to 34", bid="0.55", ask="0.60")
        self.assertEqual(S.exit_check(m, 3, 0.36, cfg)[:3], ("ask", 0.55, 3))     # YES bought 36c, bid 55c
        self.assertIsNone(S.exit_check(m, 3, 0.50, cfg))                          # only +3c after fee
        self.assertEqual(S.exit_check(m, -3, 0.60, cfg)[:3], ("bid", 0.60, 3))    # NO cost 60c, now worth 40c
        self.assertIsNone(S.exit_check(m, 3, 0.36, {"take_profit": 0, "stop_loss": 0}))

    def test_exit_ignores_our_own_quotes(self):
        cfg = {"take_profit": 0.10, "stop_loss": 0.10}
        m = mk("between", 35, 36, "35 to 36", bid="0.45", ask="0.55")
        self.assertIsNone(S.exit_check(m, 1, 0.30, cfg, own_price=0.45))          # best bid is ours
        self.assertEqual(S.exit_check(m, 1, 0.30, cfg, own_price=0.44)[:3], ("ask", 0.45, 1))
        self.assertIsNone(S.exit_check(m, 1, 0.80, cfg, own_price=0.45))          # stop loss: same rule
        self.assertIsNone(S.exit_check(m, -1, 0.30, cfg, own_price=0.55))         # best ask is ours
        self.assertEqual(S.exit_check(m, -1, 0.30, cfg, own_price=0.56)[:3], ("bid", 0.55, 1))

    def test_ranges_match_kalshi_labels(self):
        self.assertEqual(S.yes_range(mk("greater", 66, None, "67° or above")), (67, None))
        self.assertEqual(S.yes_range(mk("between", 75, 76, "75° to 76°")), (75, 76))
        self.assertEqual(S.yes_range(mk("less", None, 69, "68° or below")), (None, 68))
        self.assertIsNone(S.yes_range(mk("between", 75, 76, "77° to 78°")))

    def test_quotes_around_fair(self):
        pl = S.plan(mk("between", 75, 76, "", "0.4000", "0.6000"), 0.5, 0, CFG)
        self.assertEqual((pl.bid, pl.ask, pl.take), ((0.45, 3), (0.55, 3), None))

    def test_takes_clear_mispricing(self):
        pl = S.plan(mk("between", 75, 76, "", "0.2000", "0.3000"), 0.5, 0, CFG)
        self.assertEqual(pl.take, ("bid", 0.30, 3))
        pl = S.plan(mk("between", 75, 76, "", "0.7000", "0.8000"), 0.5, 0, CFG)
        self.assertEqual(pl.take, ("ask", 0.70, 3))

    def test_never_crosses_and_respects_limits(self):
        pl = S.plan(mk("between", 75, 76, "", "0.4000", "0.4500"), 0.5, 0, CFG)
        self.assertEqual(pl.bid[0], 0.44)                       # one tick under the offer
        full = S.plan(mk("between", 75, 76, "", "0.4000", "0.6000"), 0.5, 15, CFG)
        self.assertIsNone(full.bid)                             # at max position: no more buying
        self.assertLess(full.ask[0], 0.55)                      # and leans to sell it down
        ro = S.plan(mk("between", 75, 76, "", "0.4000", "0.6000"), 0.5, 0, CFG, reduce_only=True)
        self.assertEqual((ro.bid, ro.ask), (None, None))        # flat + reduce-only: nothing

    def test_sells_overpriced_longshots(self):
        pl = S.plan(mk("greater", 80, None, "81° or above", None, "0.0900"), 0.003, 0, CFG)
        self.assertIsNone(pl.bid)
        self.assertEqual(pl.ask, (0.05, 3))


if __name__ == "__main__":
    unittest.main()
