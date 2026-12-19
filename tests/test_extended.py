"""第三階段隔離測試。用有理數權重展開、手算值及人工交易日序列驗證。"""

import csv
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from decimal import Decimal as D
from decimal import localcontext
from fractions import Fraction as F
from pathlib import Path
from statistics import mean, pvariance

from analyst import technical
from analyst.__main__ import export_indicators
from analyst.indicators import LEGACY, VERSION, snapshot
from analyst.model import ADJUST, Problem
from analyst.quality import PRICE, VOLUME
from analyst.store import Store
from analyst.verify import verify_indicators
from tests.test_foundation import archive
from tests.test_indicators import fixture, grade, results
from tests.test_us import DAYS

CURVE = [100 + (i * i % 23) - i % 7 for i in range(250)]
EMA = ("EMA12", "EMA26")
MACD = ("MACD快慢線差", "MACD訊號線", "MACD柱狀值")
BANDS = ("布林通道20上軌", "布林通道20中軌", "布林通道20下軌")
BOUND = D("0.000000005")


def expanded(values, n):
    """獨立參考。首 n 筆均值乘剩餘權重，另加其後各日等比加權項。"""
    q = F(n - 1, n + 1)
    return sum(values[:n], F()) / n * q ** (len(values) - n) + (1 - q) * sum(
        v * q**j for j, v in enumerate(reversed(values[n:]))
    )


def expected_macd(xs):
    spread = [expanded(xs[:k], 12) - expanded(xs[:k], 26) for k in range(26, len(xs) + 1)]
    signal = expanded(spread, 9)
    return spread[-1], signal, spread[-1] - signal


def dec(f):
    return D(f.numerator) / D(f.denominator)


class Numeric(unittest.TestCase):
    def test_long_ma_windows(self):
        for n in (120, 200):
            for size in (n - 1, n, 250):
                r = results(*fixture(CURVE[-size:]))[f"MA{n}"]
                if size < n:
                    self.assertIsNone(r["結果"])
                    self.assertEqual(r["等級"], "D")
                else:
                    self.assertLessEqual(abs(D(r["結果"]) - D(str(mean(CURVE[-n:])))), BOUND)
                    self.assertEqual(r["起日"], DAYS[-n])

    def test_ema_thresholds_and_independent_weighting(self):
        for n in (12, 26):
            for size in (n - 1, n, n + 1, 250):
                x = CURVE[-size:]
                r = results(*fixture(x))[f"EMA{n}"]
                if size < n:
                    self.assertIsNone(r["結果"])
                    self.assertIsNone(r["明細"]["初始值"])
                    continue
                self.assertEqual(r["明細"]["種子日"], DAYS[-size + n - 1])
                self.assertLessEqual(abs(D(r["結果"]) - dec(expanded(x, n))), BOUND)
                self.assertLess(abs(D(r["明細"]["初始值"]) - dec(expanded(x[:n], n))), D("1e-24"))

    def test_macd_alignment_and_signal_weights(self):
        for n in (26, 33, 34, 35, 65, 250):
            x = CURVE[-n:]
            r = results(*fixture(x))
            if n < 34:
                self.assertTrue(all(r[k]["結果"] is None for k in MACD))
            else:
                for key, ref in zip(MACD, expected_macd(x), strict=True):
                    self.assertLessEqual(abs(D(r[key]["結果"]) - dec(ref)), BOUND)
                self.assertEqual(r[MACD[1]]["明細"]["訊號線種子日"], DAYS[-n + 33])
                self.assertLess(
                    abs(D(r[MACD[1]]["明細"]["訊號線初始值"]) - dec(expected_macd(x[:34])[1])),
                    D("1e-24"),
                )

    def test_macd_linear_vector(self):
        r = results(*fixture(list(range(10, 50))))
        self.assertEqual([D(r[k]["結果"]) for k in EMA + MACD], [D("43.5"), D("36.5"), 7, 7, 0])

    def test_population_bands(self):
        for n in (19, 20, 250):
            x = CURVE[-n:]
            r = results(*fixture(x))
            if n < 20:
                self.assertTrue(all(r[k]["結果"] is None for k in BANDS))
                continue
            with localcontext() as ctx:
                ctx.prec = 60
                values = list(map(D, x[-20:]))
                center = mean(values)
                width = 2 * pvariance(values).sqrt()
                for key, ref in zip(BANDS, (center + width, center, center - width), strict=True):
                    self.assertLessEqual(abs(D(r[key]["結果"]) - ref), BOUND)
            self.assertEqual(r[BANDS[1]]["結果"], r["MA20"]["結果"])

    def test_flat_and_bad_input(self):
        r = results(*fixture([90] * 250))
        self.assertTrue(all(D(r[k]["結果"]) == 90 for k in BANDS + EMA))
        self.assertTrue(all(D(r[k]["結果"]) == 0 for k in MACD))
        with self.assertRaises(ValueError):
            technical.bollinger([D(2)] * 19)
        with self.assertRaises(ValueError):
            technical.ema_series([1], 0)

    def test_volume_conflict_unrelated(self):
        s, rows = fixture(CURVE)
        before = snapshot(s, rows)
        s["資料品質"]["逐日"]["2026-10-13"][VOLUME]["等級"] = "B"
        after = snapshot(s, rows)
        self.assertEqual(after[19:], before[19:])
        self.assertEqual(results(s, rows)["成交量MA60"]["等級"], "B")

    def test_scoped_quality_and_boundaries(self):
        s, rows = fixture(CURVE)
        s["資料品質"]["逐日"][DAYS[-150]][PRICE]["等級"] = "C"
        r = results(s, rows)
        for k in ("MA200",) + EMA + MACD:
            self.assertEqual(r[k]["使用"], "限制")
            self.assertIsNone(r[k]["結果"])
        for k in ("MA120",) + BANDS:
            self.assertEqual(r[k]["使用"], "允許")
        del s["資料品質"]["逐日"][DAYS[-20]]
        r = results(s, rows)
        for k in BANDS + EMA + MACD:
            self.assertEqual(r[k]["使用"], "暫停")

    def test_incompatible_actions(self):
        for kind in ("權", "權息", "分割", "反分割"):
            s, rows = fixture(CURVE)
            s["調整行情"]["生效日"] = {DAYS[-120]: kind}
            r = results(s, rows)
            self.assertEqual(r["MA120"]["等級"], "A")
            for k in ("MA200",) + EMA + MACD:
                self.assertEqual(r[k]["使用"], "暫停")
                self.assertIsNone(r[k]["結果"])
            self.assertTrue(all(r[k]["使用"] == "允許" for k in BANDS))

    def test_future_actions_and_prices(self):
        s, rows = fixture(CURVE)
        want = snapshot(s, rows)
        s["調整行情"]["生效日"] = {"2026-12-18": "權"}
        rows.append(dict(rows[-1], 交易日期="2026-12-18", 收盤價=99999))
        self.assertEqual(snapshot(s, rows), want)

    def test_rsi_and_other_legacy_outputs_unchanged(self):
        s, rows = fixture(CURVE)
        old = snapshot(s, rows, version=LEGACY)
        new = snapshot(s, rows)
        self.assertEqual(len(old), 19)
        self.assertEqual([x | {"版本": LEGACY} for x in new[:19]], old)
        self.assertTrue(all(x["版本"] == VERSION for x in new))


class Persistence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.raw = self.root / "raw"
        self.raw.mkdir()
        self.path = self.root / "market.sqlite3"
        self.open_db()
        self.n = 0

    def open_db(self):
        self.db = Store(self.path)
        self.addCleanup(self.db.close)

    def batch(self, start, end, modify=None, real=False, verify=True, values=CURVE, dates=DAYS):
        self.n += 1
        days = dates[start:end]
        s, rows = fixture(values[start:end], dates=days)
        s.update(預期交易日=days, 指定日=days[-1])
        if real:
            for r in rows:
                r.update(archive(self.raw, {"test": r["交易日期"]}))
        s["證交所日K"] = {r["交易日期"]: dict(r, 資料來源="TWSE") for r in rows}
        if real:
            events = {
                "TaiwanStockDividendResult": archive(self.raw, dict(status=200, data=[])),
                "TaiwanStockSplitPrice": archive(
                    self.raw, dict(status=200, data=[dict(stock_id="0000")])
                ),
            }
            s["調整行情"].update(事件查詢=events, 原始檔=[x["原始檔"] for x in events.values()])
        grade(s, rows)
        if modify:
            modify(s, rows)
        self.report = {
            "標的": [s],
            "執行時間": str(self.n),
            "資料類型": "隔離模擬含原始檔" if real else "隔離模擬",
        }
        self.folder = self.root / "runs" / str(self.n)
        self.folder.mkdir(parents=True)
        self.rows = rows
        export_indicators(self.folder, self.report, self.db, rows)
        if verify:
            self.check()
        self.audit = self.report["遞迴驗證"]["2890"]
        return {i["指標"]: i for i in self.report["技術指標"]}

    def check(self):
        with redirect_stdout(io.StringIO()):
            verify_indicators(self.folder, self.db.db, self.report, self.rows)

    def test_250_day_roll_and_restart(self):
        dates = ["2025-12-18"] + DAYS
        vals = [120] + CURVE
        first = self.batch(0, 250, values=vals, dates=dates)
        self.db.close()
        self.open_db()
        inc = self.batch(1, 251, values=vals, dates=dates)
        self.assertEqual(self.audit["沿用日數"], 1)
        self.assertEqual(inc["EMA12"]["明細"], first["EMA12"]["明細"])
        self.assertEqual(inc["EMA26"]["檢查日數"], 251)
        self.assertEqual(inc["RSI14"]["檢查日數"], 250)
        self.assertEqual(inc["MA200"]["檢查日數"], 200)
        fresh = self.batch(0, 251, values=vals, dates=dates)
        for k in EMA + MACD:
            self.assertEqual(inc[k], fresh[k])

    def test_multiple_rollovers_and_full_rebuild(self):
        self.batch(0, 45)
        self.batch(10, 55)
        self.batch(24, 69)
        inc = self.batch(32, 77)
        self.assertEqual(self.audit["沿用日數"], 32)
        fresh = self.batch(0, 77)
        for k in EMA + MACD:
            self.assertEqual(inc[k], fresh[k])

    def test_earlier_day_and_warmup(self):
        self.batch(100, 160)
        for start, end in [(0, 90), (50, 108)]:
            r = self.batch(start, end)
            for k in EMA + MACD:
                self.assertIsNone(r[k]["結果"])
                self.assertIn("早於" if end < 100 else "預熱不足", r[k]["原因"])
            self.assertEqual(r["MA20"]["使用"], "允許")

    def test_ignore_later_snapshot(self):
        self.batch(0, 40)
        self.batch(0, 150, lambda s, r: s["調整行情"].update(生效日={DAYS[10]: "權"}))
        got = self.batch(15, 55)
        fresh = self.batch(0, 55)
        for k in EMA + MACD:
            self.assertEqual(got[k], fresh[k])

    def test_unbridged_window_blocks_only_recursive(self):
        self.batch(0, 50)
        r = self.batch(70, 130)
        self.assertIsNotNone(r["MA20"]["結果"])
        self.assertIsNone(r["EMA12"]["結果"])
        self.assertIn("銜接", r["EMA12"]["原因"])

    def test_revisions_and_quality_changes_are_retained(self):
        first = self.batch(0, 50)
        revised = CURVE.copy()
        revised[5] += 30
        updated = self.batch(0, 50, values=revised)
        self.assertNotEqual(first["EMA12"]["明細"]["初始值"], updated["EMA12"]["明細"]["初始值"])
        self.assertEqual(self.audit["修訂"][0]["異動"]["收盤價"], [CURVE[5], revised[5]])
        new = self.batch(
            5,
            55,
            lambda s, r: s["資料品質"]["逐日"][DAYS[6]][PRICE].update(等級="D"),
            values=revised,
        )
        self.assertEqual(new["EMA12"]["等級"], "D")
        self.assertIn("等級", self.audit["修訂"][0]["異動"])
        held = self.batch(10, 60, values=revised)
        self.assertIsNone(held["EMA26"]["結果"])
        restored = self.batch(0, 60, values=revised)
        self.assertEqual(restored["EMA12"]["使用"], "允許")
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM ema_windows").fetchone()[0], 5)

    def test_boundary_event_never_disappears(self):
        self.batch(0, 50)

        def action(s, rows):
            s["調整行情"]["生效日"] = {DAYS[5]: "權"}

        revised = self.batch(0, 50, action)
        self.assertIn("事件", self.audit["修訂"][0]["異動"])
        self.assertIsNone(revised["EMA12"]["結果"])
        for index in (5, 5, 6):
            r = self.batch(index, 50 + index)
            self.assertIsNone(r["EMA12"]["結果"])
            self.assertIsNotNone(r["MA20"]["結果"])

    def test_changed_source_blocks_stitching(self):
        def other_source(s, rows):
            s["來源"] = "yfinance"
            s["調整行情"]["狀態"] = "暫停"
            for r in rows:
                r.update(資料來源="yfinance", 價格調整方式=ADJUST["yfinance"])
            grade(s, rows)

        self.batch(0, 60, other_source)
        r = self.batch(1, 61)
        self.assertIn("來源", r["EMA12"]["原因"])
        self.assertIsNone(r["EMA12"]["結果"])
        self.assertEqual(r["MA20"]["等級"], "A")
        self.assertEqual(self.batch(0, 61)["EMA12"]["等級"], "A")

    def test_no_seed_from_restricted_price(self):
        def restricted(s, rows):
            s["資料品質"]["逐日"][DAYS[0]][PRICE].update(等級="B", 原因="價差待核")

        self.batch(0, 50, restricted)
        r = self.batch(1, 51)
        for label in EMA + MACD:
            self.assertEqual(r[label]["起日"], DAYS[0])
            self.assertEqual(r[label]["使用"], "限制")
            self.assertIsNone(r[label]["結果"])
        self.assertIsNone(r["EMA12"]["明細"]["初始值"])
        self.assertIsNone(r["MACD訊號線"]["明細"]["訊號線初始值"])
        self.assertEqual(r["布林通道20下軌"]["等級"], "A")
        self.assertEqual(self.batch(0, 51)["MACD訊號線"]["使用"], "允許")

    def test_audit_tamper(self):
        self.batch(0, 60)
        self.db.db.execute("UPDATE ema_windows SET audit='{}'")
        with self.assertRaises(Problem):
            self.check()

    def test_missing_proof(self):
        self.batch(0, 60)
        self.db.db.execute("UPDATE ema_windows SET payload='{}'")
        r = self.batch(1, 61)
        self.assertEqual(r["EMA12"]["等級"], "D")
        self.assertIn("雜湊", r["EMA12"]["原因"])

    def test_raw_prefix_missing(self):
        self.batch(0, 60, real=True)
        (self.raw / self.rows[0]["原始檔"]).unlink()
        got = self.batch(1, 61, real=True)
        self.assertIn("原始檔", got["EMA26"]["原因"])
        self.assertEqual(got["MA20"]["使用"], "允許")

    def test_ignore_pre_anchor_defect(self):
        self.batch(40, 90)
        r = self.batch(
            0, 100, lambda s, rows: s["資料品質"]["逐日"][DAYS[12]][PRICE].update(等級="D")
        )
        self.assertEqual(r["EMA26"]["起日"], DAYS[40])
        self.assertEqual(r["EMA26"]["使用"], "允許")
        self.assertEqual(r["MACD訊號線"]["明細"]["訊號線種子日"], DAYS[73])

    def test_shifted_session_in_overlap(self):
        self.batch(0, 60)

        def shift(s, rows):
            s["預期交易日"].remove(DAYS[9])

        r = self.batch(1, 61, shift)
        self.assertIn("交易日曆", r["EMA12"]["原因"])
        self.assertIsNone(r["EMA12"]["結果"])
        self.assertEqual(r["MA20"]["使用"], "允許")

    def test_changed_calendar_cannot_reseed_on_retry(self):
        first = self.batch(0, 60)
        for _ in range(2):
            r = self.batch(0, 61, lambda s, rows: s["預期交易日"].remove(DAYS[9]))
            self.assertIsNone(r["EMA12"]["結果"])
            self.assertTrue(self.audit["日曆異動"])
        restored = self.batch(0, 61)
        self.assertEqual(restored["EMA12"]["明細"], first["EMA12"]["明細"])

    def test_old_revision_then_rebuild_across_bridge(self):
        self.batch(0, 45)
        self.batch(30, 75)
        self.batch(60, 105)
        revised = CURVE.copy()
        revised[2] += 6
        self.batch(0, 45, values=revised)
        self.assertEqual(self.audit["修訂"][0]["日期"], DAYS[2])
        r = self.batch(90, 135)
        self.assertEqual(self.audit["沿用日數"], 90)
        fresh = self.batch(0, 135, values=revised)
        for key in EMA + MACD:
            self.assertEqual(r[key], fresh[key])

    def test_new_event_at_rollover_edge(self):
        self.batch(0, 60, real=True)

        def event(s, rows):
            item = dict(
                stock_id="2890",
                date=DAYS[1],
                stock_or_cache_dividend="權",
                before_price=CURVE[0],
                after_price=90,
                reference_price=95,
            )
            meta = s["調整行情"]
            ref = archive(self.raw, dict(status=200, data=[item]))
            meta["事件查詢"]["TaiwanStockDividendResult"] = ref
            meta["原始檔"][0] = ref["原始檔"]

        got = self.batch(1, 61, event, real=True)
        self.assertIn("除權", got["EMA12"]["原因"])
        self.assertIn("事件", self.audit["修訂"][0]["異動"])
        self.assertEqual(got["MA20"]["等級"], "A")

    def test_saved_anchor_and_output_tamper(self):
        self.batch(0, 60)
        self.db.db.execute("UPDATE ema_anchors SET start=?", (DAYS[2],))
        with self.assertRaises(Problem):
            self.check()
        got = self.batch(1, 61)
        self.assertEqual(got["EMA26"]["使用"], "暫停")
        self.assertIn("起算日", got["EMA26"]["原因"])

    def test_legacy_offline_readback(self):
        s, rows = fixture(CURVE)
        saved = snapshot(s, rows, version=LEGACY)
        report = {"技術指標版本": LEGACY, "技術指標": saved, "標的": [s], "執行時間": "legacy"}
        self.db.save_indicators("legacy", saved)
        (self.root / "技術指標.json").write_text(json.dumps(saved), encoding="utf-8")
        with (self.root / "技術指標.csv").open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(saved[0]))
            writer.writeheader()
            for item in saved:
                writer.writerow(item | {"明細": json.dumps(item["明細"])})
        with redirect_stdout(io.StringIO()):
            verify_indicators(self.root, self.db.db, report, rows)
