"""隔離合成 K 線。以手算值、等比權重展開與預設日期核對各用途。"""

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal as D
from fractions import Fraction
from pathlib import Path
from statistics import mean
from unittest.mock import Mock

from analyst import technical as calc
from analyst.__main__ import export_indicators
from analyst.indicators import calculate, snapshot
from analyst.model import ADJUST, Problem
from analyst.pipeline import Pipeline
from analyst.quality import PRICE, VOLUME, assess
from analyst.store import Store
from analyst.verify import verify_indicators
from tests.test_us import DAYS, LAST, NVDA, REF

BASE = [106] * 20 + [105, 104, 101, 103, 106, 110, 115, 119, 117, 114, 111, 109, 112, 116]


def fixture(closes, volumes=None, *, dates=None):
    n = len(closes)
    dates = DAYS[-n:] if dates is None else dates
    volumes = volumes if volumes is not None else [100] * n
    rows = [
        dict(
            股票代號="2890",
            交易日期=d,
            資料來源="FinMind",
            價格調整方式=ADJUST["FinMind"],
            幣別="TWD",
            交易所="TWSE",
            開盤價=c,
            最低價=c - 1,
            最高價=c + 1,
            收盤價=c,
            成交量=v,
        )
        for d, c, v in zip(dates, closes, volumes, strict=True)
    ]
    s = dict(
        代號="2890",
        來源="FinMind",
        交易所="TWSE",
        預期交易日=dates,
        指定日=dates[-1] if dates else LAST,
        調整行情={"狀態": "限制", "生效日": {}},
        證交所日K={d: dict(r, 資料來源="TWSE") for d, r in zip(dates, rows)},
    )
    grade(s, rows)
    return s, rows


def grade(s, rows):
    events = []
    s["資料品質"] = assess(s, {r["交易日期"]: r for r in rows}, {}, events)
    return events


def bounce(final=200):
    s, rows = fixture(BASE, [100] * (len(BASE) - 1) + [final])
    rows[-2]["最低價"] = s["證交所日K"][DAYS[-2]]["最低價"] = 109
    grade(s, rows)
    return s, rows


def results(s, rows):
    return {i["指標"]: i for i in snapshot(s, rows)}


def reference_rsi(prices):
    # 將 Wilder 遞迴展開成有理數的權重和。首 14 次變化使用同一個衰減權重。
    delta = [y - x for x, y in zip(prices, prices[1:])]
    weights = [Fraction(13, 14) ** (len(delta) - max(i, 14)) for i in range(1, len(delta) + 1)]
    gain = sum(w * max(0, x) for w, x in zip(weights, delta))
    total = sum(w * abs(x) for w, x in zip(weights, delta))
    return float(100 * gain / total)


class Numbers(unittest.TestCase):
    def test_price_and_volume_ma_all_lengths(self):
        # 等差數列的首尾平均等於均值，價格與股數倍率不同。
        r = results(*fixture(list(range(11, 71)), list(range(100, 6100, 100))))
        for n in (5, 20, 60):
            self.assertEqual(D(r[f"MA{n}"]["結果"]), D(141 - n) / 2)
            self.assertEqual(D(r[f"成交量MA{n}"]["結果"]), D(121 - n) * 50)
            self.assertEqual(r[f"MA{n}"]["起日"], DAYS[-n])

    def test_each_ma_minimum(self):
        for n in (5, 20, 60):
            for k in (n - 1, n):
                r = results(*fixture([30] * k))
                for label in ("MA", "成交量MA"):
                    self.assertEqual(r[label + str(n)]["結果"] is None, k < n)

    def test_rsi_wilder_closed_form_and_seed(self):
        series = [100 + i % 9 - (i * 3) % 7 for i in range(93)]
        for n in (15, 16, 47, 93):
            r = results(*fixture(series[:n]))["RSI14"]
            self.assertAlmostEqual(float(r["結果"]), reference_rsi(series[:n]), places=7)
            self.assertEqual(r["檢查日數"], n)
        self.assertIsNone(results(*fixture(series[:14]))["RSI14"]["結果"])

    def test_rsi_one_direction_and_neutral(self):
        for seq, expected in [(list(range(100, 115)), 100), (list(range(115, 100, -1)), 0)]:
            self.assertEqual(D(results(*fixture(seq))["RSI14"]["結果"]), expected)
        flat = results(*fixture([100] * 20))["RSI14"]
        self.assertIsNone(flat["結果"])
        self.assertIn("分母", flat["原因"])

    def test_relative_volume_does_not_include_today(self):
        r = results(*fixture([100] * 21, list(range(10, 210, 10)) + [315]))
        self.assertEqual(D(r["相對成交量20"]["結果"]), 3)
        self.assertIsNone(results(*fixture([100] * 20))["相對成交量20"]["結果"])
        self.assertIsNone(calc.relative_volume([0] * 20 + [1]))

    def test_volume_rates_signed_and_exact_lags(self):
        v = [100] * 21
        v[-2], v[-6], v[-1] = 400, 200, 300
        for lag, expected in [(1, -25), (5, 50), (20, 200)]:
            key = f"成交量變化率{lag}"
            r = results(*fixture([100] * 21, v))[key]
            self.assertEqual(D(r["結果"]), expected)
            self.assertEqual(r["檢查日數"], lag + 1)
            self.assertIsNone(results(*fixture([100] * lag))[key]["結果"])
            self.assertIsNone(calc.change_percent([0] + [10] * lag, lag))

    def test_recomputed_after_revision(self):
        s, rows = fixture(BASE)
        before = results(s, rows)
        revised = BASE.copy()
        revised[-4] += 2
        rows[-4].update(開盤價=113, 收盤價=113, 最高價=114, 最低價=112)
        after = results(s, rows)
        self.assertNotEqual(before["RSI14"], after["RSI14"])
        self.assertAlmostEqual(float(after["RSI14"]["結果"]), reference_rsi(revised), places=7)
        self.assertEqual(D(after["MA5"]["結果"]), D(str(mean(revised[-5:]))))


class Patterns(unittest.TestCase):
    def test_time_and_retracement_values(self):
        r = results(*bounce())
        wave = r["有效上漲波段"]["明細"]
        self.assertTrue(wave["有效"])
        self.assertEqual((wave["起日"], wave["迄日"]), (DAYS[-12], DAYS[-7]))
        self.assertEqual((wave["低點確認日"], wave["高點確認日"]), (DAYS[-10], DAYS[-5]))
        self.assertEqual((wave["低點"], wave["高點"]), ("100", "120"))
        for pct, price in [
            ("23.6", "115.28"),
            ("38.2", "112.36"),
            ("50", "110"),
            ("61.8", "107.64"),
            ("78.6", "104.28"),
            ("100", "100"),
        ]:
            self.assertEqual(D(r["斐波那契回撤" + pct + "%"]["結果"]), D(price))

    def test_only_confirmed_pivots(self):
        for end, expected in [(-6, False), (-5, False), (-4, True)]:
            r = results(*fixture(BASE[:end]))
            self.assertEqual(r["有效上漲波段"]["明細"]["有效"], expected)

    def test_exact_minimum_gain_and_gap(self):
        days = DAYS[-10:]
        lows = [102, 101, 100, 101, 102, 102, 102, 103, 102, 101]
        highs = [104, 103, 102, 103, 104, 104, 104, 105, 104, 103]
        self.assertTrue(calc.swing(days, lows, highs)["有效"])
        highs[7] = D("104.99")
        self.assertFalse(calc.swing(days, lows, highs)["有效"])
        highs[6] = 107
        self.assertFalse(calc.swing(days, lows, highs)["有效"])

    def test_no_forced_levels_on_flat_or_unconfirmed_series(self):
        for seq in ([50] * 30, list(range(10, 60)), [30] * 9):
            r = results(*fixture(seq))
            self.assertNotEqual(r["有效上漲波段"]["結果"], "有效")
            self.assertTrue(all(v["結果"] is None for k, v in r.items() if "回撤" in k))
            self.assertIsNone(r["止跌訊號"]["結果"])

    def test_broken_low_or_new_unconfirmed_high(self):
        for last, why in [(98, "跌破"), (122, "超越")]:
            r = results(*fixture(BASE[:-1] + [last]))
            self.assertIn(why, r["有效上漲波段"]["明細"]["理由"])
            self.assertIsNone(r["斐波那契回撤50%"]["結果"])
            self.assertEqual(r["斐波那契回撤50%"]["使用"], "不適用")

    def test_confirmation_requires_price_volume_and_momentum(self):
        result = results(*bounce())["止跌訊號"]
        self.assertEqual(result["結果"], "確認訊號")
        self.assertEqual(result["明細"]["初步日"], DAYS[-2])
        self.assertEqual(D(result["明細"]["支撐價"]), 110)
        self.assertEqual(results(*bounce(100))["止跌訊號"]["結果"], "初步止跌")
        self.assertEqual(results(*fixture(BASE[:-2]))["止跌訊號"]["結果"], "尚未止跌")
        s, rows = bounce()
        rows[-1].update(開盤價=113, 最高價=114, 最低價=112, 收盤價=113)
        self.assertEqual(results(s, rows)["止跌訊號"]["結果"], "初步止跌")
        s, rows = bounce()
        wave = results(s, rows)["有效上漲波段"]["明細"]
        state, _ = calc.stabilization(
            s["預期交易日"],
            BASE,
            [r["最低價"] for r in rows],
            [r["最高價"] for r in rows],
            wave,
            calc.retracements(wave),
            False,
            True,
        )
        self.assertEqual(state, "初步止跌")

    def test_support_cannot_move_lower_after_break(self):
        s, rows = bounce()
        # 初步日同時收復 107.64 與 110。後續收盤 109 失守 110。
        rows[-2]["最低價"] = 107
        rows[-1].update(開盤價=109, 最高價=110, 最低價=108, 收盤價=109)
        self.assertEqual(results(s, rows)["止跌訊號"]["結果"], "尚未止跌")

    def test_expired_setup(self):
        s, rows = fixture(BASE[:-1] + [113] * 6)
        rows[-7]["最低價"] = 109
        self.assertEqual(results(s, rows)["止跌訊號"]["結果"], "尚未止跌")

    def test_support_failure(self):
        s, rows = bounce()
        rows[-1].update(開盤價=107, 最高價=108, 最低價=106, 收盤價=107)
        self.assertEqual(results(s, rows)["止跌訊號"]["結果"], "尚未止跌")


class Restrictions(unittest.TestCase):
    def test_voo_window_separation(self):
        s, rows = fixture([100] * 250, [10000] * 250)
        # 同一美股交易日曆，使用兩份合成數值檢查衝突視窗。
        s.update(代號="VOO", 交易所="NYSE Arca", 來源="Twelve Data")
        daily = {}
        for r in rows:
            r.update(
                股票代號="VOO",
                交易所="NYSE Arca",
                幣別="USD",
                資料來源="Twelve Data",
                價格調整方式=ADJUST["Twelve Data"],
            )
            daily[r["交易日期"]] = {"Twelve Data": r, "yfinance": dict(r, 資料來源="yfinance")}
        daily["2026-10-13"]["yfinance"][VOLUME] = 9983
        s["美股交叉驗證"] = {"逐日": daily}
        events = grade(s, rows)
        old = deepcopy((s, rows, events))
        r = results(s, rows)
        self.assertEqual(r["成交量MA60"]["等級"], "B")
        self.assertIsNone(r["成交量MA60"]["結果"])
        self.assertEqual(D(r["成交量MA20"]["結果"]), 10000)
        self.assertEqual(D(r["MA60"]["結果"]), 100)
        self.assertEqual(events[0]["處理狀態"], "OPEN")
        self.assertEqual((s, rows, events), old)

    def test_volume_b_condition_agrees_or_flips(self):
        for left, right, status in [(10000, 9990, "警告允許"), (10001, 9999, "限制")]:
            s, rows = bounce()
            for r in rows:
                r[VOLUME] = s["證交所日K"][r["交易日期"]][VOLUME] = 10000
            rows[-1][VOLUME] = left
            s["證交所日K"][LAST][VOLUME] = right
            grade(s, rows)
            r = results(s, rows)
            self.assertEqual(r["止跌訊號"]["使用"], status)
            self.assertIsNone(r["相對成交量20"]["結果"])
            self.assertEqual(r["止跌訊號"]["結果"], "初步止跌" if status == "警告允許" else None)
            self.assertEqual(len(r["止跌訊號"]["明細"]["輸入檢查"]["量能"]["逐來源結論"]), 2)

    def test_b_price_does_not_publish_or_block_volume(self):
        s, rows = bounce()
        s["證交所日K"][LAST]["收盤價"] += 0.01
        grade(s, rows)
        r = results(s, rows)
        self.assertEqual(r["MA5"]["等級"], "B")
        self.assertIsNone(r["MA5"]["結果"])
        self.assertIsNone(r["止跌訊號"]["結果"])
        self.assertEqual(D(r["相對成交量20"]["結果"]), 2)

    def test_split_window_and_same_basis(self):
        s, rows = fixture([100] * 75)
        s["調整行情"]["生效日"] = {DAYS[-30]: "分割"}
        r = results(s, rows)
        self.assertIsNotNone(r["MA20"]["結果"])
        for key in ("MA60", "成交量MA60", "RSI14", "有效上漲波段", "止跌訊號"):
            self.assertIsNone(r[key]["結果"])
            self.assertIn("分割", r[key]["原因"])
        rows[-1]["價格調整方式"] = "混入口徑"
        self.assertEqual(results(s, rows)["MA5"]["等級"], "D")

    def test_missing_or_duplicate_no_skipping(self):
        s, rows = bounce()
        for bad in (rows[:-2] + rows[-1:], rows + [rows[-3]]):
            r = results(s, bad)
            for label in ("MA5", "RSI14", "成交量MA5", "有效上漲波段", "止跌訊號"):
                self.assertIsNone(r[label]["結果"])
                self.assertEqual(r[label]["等級"], "D")

    def test_future_excluded_and_no_in_place_changes(self):
        s, rows = bounce()
        old = deepcopy((s, rows))
        actual = results(s, rows)
        self.assertEqual((s, rows), old)
        rows.append(dict(rows[-1], 交易日期="2026-12-18", 最高價=9999))
        s["調整行情"]["生效日"] = {"2026-12-18": "權"}
        self.assertEqual(results(s, rows), actual)

    def test_isolated_bad_volume_and_missing_quality(self):
        s, rows = bounce()
        rows[-1][VOLUME] = 0
        grade(s, rows)
        r = results(s, rows)
        self.assertEqual(r["相對成交量20"]["等級"], "D")
        self.assertEqual(r["有效上漲波段"]["結果"], "有效")
        self.assertIsNone(r["止跌訊號"]["結果"])
        del s["資料品質"]["逐日"][DAYS[-10]]
        r = results(s, rows)
        self.assertIsNotNone(r["MA5"]["結果"])
        self.assertIsNone(r["MA20"]["結果"])

    def test_one_instrument_does_not_stop_another(self):
        s, rows = bounce()
        bad = dict(s, 代號="0050", 預期交易日=[])
        values = calculate({"標的": [bad, s]}, rows)
        self.assertEqual(len(values), 58)
        self.assertTrue(all(x["結果"] is None for x in values[:29]))
        self.assertEqual(values[29:], snapshot(s, rows))

    def test_recursive_only_old_price_problem(self):
        s, rows = fixture([100 + i % 5 for i in range(80)])
        s["資料品質"]["逐日"][DAYS[-80]][PRICE]["等級"] = "D"
        r = results(s, rows)
        self.assertIsNotNone(r["MA60"]["結果"])
        self.assertIsNone(r["RSI14"]["結果"])
        self.assertIsNone(r["止跌訊號"]["結果"])

    def test_incremental_sqlite_matches_fresh_sequence(self):
        s, rows = fixture([106] * 220 + BASE[-30:])
        db = Store(":memory:")
        self.addCleanup(db.close)
        provider = Mock(td=True, audit=[])

        def bars(source, asset, start, end):
            return [
                (
                    r["交易日期"],
                    {k: r[k] for k in ("開盤價", "最高價", "最低價", "收盤價", "成交量")},
                    REF.copy(),
                )
                for r in rows
                if start <= r["交易日期"] <= end
            ]

        provider.bars.side_effect = bars

        def run(days, refresh):
            pipe = Pipeline(provider, db, datetime(2026, 12, 18, tzinfo=timezone.utc), refresh)
            summary = dict(
                代號=NVDA.code, 交易所=NVDA.exchange, 指定日=days[-1], 調整行情=s["調整行情"]
            )
            pipe.series(NVDA, days, {}, summary)
            grade(summary, pipe.output["日K"])
            return snapshot(summary, pipe.output["日K"])

        run(DAYS[:-1], True)
        inc = run(DAYS, False)
        self.assertEqual(provider.bars.call_args.args[2], DAYS[-2])
        self.assertEqual(inc, run(DAYS, True))
        self.assertEqual(provider.bars.call_args.args[2], DAYS[0])
        self.assertEqual(inc[3]["等級"], "A")

    def test_single_source_suppressed(self):
        for length in (30, 180):
            s, rows = fixture([106] * length + BASE)
            s["證交所日K"] = {}
            grade(s, rows)
            for item in snapshot(s, rows):
                insufficient = length == 30 and item["指標"] in ("MA120", "MA200")
                self.assertIsNone(item["結果"])
                self.assertEqual(item["等級"], "D" if insufficient else "C")


class Outputs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name)
        self.db = Store(":memory:")
        self.addCleanup(self.db.close)
        s, self.rows = bounce()
        self.report = {"標的": [s], "執行時間": "合成批次"}
        self.lines = export_indicators(self.path, self.report, self.db, self.rows)

    def check(self):
        with redirect_stdout(io.StringIO()):
            verify_indicators(self.path, self.db.db, self.report, self.rows)

    def test_all_formats_and_tamper_detection(self):
        self.check()
        self.assertIn("確認訊號", "".join(self.lines))
        csv_file = self.path / "技術指標.csv"
        with csv_file.open(encoding="utf-8-sig", newline="") as f:
            flat = list(csv.DictReader(f))
        self.assertEqual(len(flat), 29)
        self.assertEqual(
            json.loads(next(x for x in flat if x["指標"] == "止跌訊號")["明細"])["初步日"], DAYS[-2]
        )
        csv_file.write_text(
            csv_file.read_text(encoding="utf-8-sig").replace("確認訊號", "初步止跌"),
            encoding="utf-8-sig",
        )
        with self.assertRaises(Problem):
            self.check()

    def test_db_tamper(self):
        self.db.db.execute("DELETE FROM indicators WHERE name='RSI14'")
        with self.assertRaises(Problem):
            self.check()

    def test_recheck_from_price_and_quality(self):
        self.report["標的"][0]["資料品質"]["逐日"][LAST][PRICE]["等級"] = "C"
        with self.assertRaises(Problem):
            self.check()
