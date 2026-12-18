"""全部資料均為人造案例，不連網，不讀寫實際行情庫。"""

import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from analyst.__main__ import export, parse_args
from analyst.model import (
    ASSETS,
    Problem,
    calendar,
    defects,
    institution,
    number,
    phase,
    prices,
)
from analyst.pipeline import Pipeline, target_status, window
from analyst.sources import Client
from analyst.store import Store

DAYS = ["2026-12-15", "2026-12-16", "2026-12-17"]
LAST = DAYS[-1]
REF = {"原始檔": "測試.raw", "資料擷取時間": "2026-12-18T01:00:00+00:00"}


def fake(d=LAST, close=10):
    return d, prices([9, 12, 8, close, 1500]), REF


class Validation(unittest.TestCase):
    def test_six(self):
        self.assertEqual(
            [x.code for x in ASSETS], ["0050", "009816", "2885", "2890", "NVDA", "VOO"]
        )
        self.assertEqual([x.code for x in ASSETS if x.kind == "ETF"], ["0050", "009816", "VOO"])

    def test_missing_price(self):
        self.assertTrue(defects(fake(close=None)[1]))

    def test_range(self):
        for p in ([11, 10, 9, 10, 1], [8, 10, 9, 10, 1], [10, 10, 8, 11, 1], [9, 10, 8, 7, 1]):
            self.assertTrue(defects(prices(p)))

    def test_volume(self):
        for v in [-1, 0, None, 1.2, "NaN", "3,4", 10**12]:
            self.assertTrue(defects(prices([9, 10, 7, 8, v])))
        self.assertEqual(number("100,000", True), 100000)

    def test_day_missing(self):
        self.assertIsNone(target_status({DAYS[0]: fake()[1]}, LAST, "已收盤")["收盤價"])

    def test_bad_date(self):
        for d in ["2026-02-30", "2026/12/17", "123"]:
            with self.assertRaises(Problem):
                parse_args(["--date", d])

    def test_phase(self):
        cal = calendar(False, date(2026, 12, 17))
        for h, status in [(12, "盤前"), (16, "盤中"), (22, "盤後")]:
            self.assertEqual(
                phase(LAST, cal, datetime(2026, 12, 17, h, tzinfo=timezone.utc), False), status
            )
        self.assertEqual(cal["2026-11-27"][1].hour, 18)
        self.assertEqual(cal["2026-07-01"][1].hour, 20)

    def test_future(self):
        self.assertIn("未來", phase(LAST, {}, datetime(2026, 12, 15, tzinfo=timezone.utc), True))

    def test_flows(self):
        sample = [
            dict(name=k, buy=5, sell=3)
            for k in [
                "Foreign_Investor",
                "Investment_Trust",
                "Dealer_self",
                "Dealer_Hedging",
                "Foreign_Dealer_Self",
            ]
        ]
        self.assertEqual(institution(sample), {"外資": 2, "投信": 2, "自營商": 4, "合計": 8})
        self.assertIsNone(institution(sample[:3])["合計"])
        with self.assertRaises(Problem):
            institution(sample + sample)

    def test_increment(self):
        self.assertEqual(window(DAYS, dict.fromkeys(DAYS, {}), False), tuple(DAYS[-2:]))
        self.assertEqual(window(DAYS, {LAST: {}}, False)[0], DAYS[0])
        self.assertEqual(window(DAYS, dict.fromkeys(DAYS, {}), True)[0], DAYS[0])


class Simulation(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = Store(":memory:")
        self.addCleanup(self.db.close)
        self.c = Client(self.root / "模擬")
        self.c.session = Mock()
        self.c.fm = self.c.td = ""
        self.p = Pipeline(self.c, self.db, datetime(2026, 12, 18, 1, tzinfo=timezone.utc))
        self.p.report["資料類型"] = "模擬資料"
        self.s = {}

    def bars(self, first, second, ref=None):
        self.c.bars = Mock(side_effect=[first, second])
        return self.p.series(ASSETS[0], DAYS, ref or {}, self.s)

    def test_switch_whole(self):
        rows = self.bars([fake(DAYS[0])], [fake(d, 11) for d in DAYS])
        self.assertEqual({r["資料來源"] for r in rows.values()}, {"yfinance"})
        self.assertEqual(len(self.db.load("K", "0050", "FinMind", DAYS[0], LAST)), 1)

    def test_both_incomplete(self):
        rows = self.bars([fake(DAYS[0]), fake(LAST)], [fake(DAYS[1])])
        self.assertNotIn(DAYS[1], rows)
        self.assertEqual(self.s["缺漏"], [DAYS[1]])

    def test_conflict(self):
        official = {LAST: {**fake(close=12)[1], **REF}}
        rows = self.bars([fake(d) for d in DAYS], [], official)
        self.assertEqual(rows[LAST]["收盤價"], 10)
        self.assertEqual(self.s["衝突"][LAST], "收盤價")
        self.c.bars.assert_called_once()

    def test_duplicates(self):
        rows = self.bars([fake(), fake(), fake(DAYS[0]), fake("2026-12-19")], [])
        self.assertNotIn(LAST, rows)
        self.assertTrue(any("重複" in w for w in self.p.report["警示"]))

    def test_unavailable(self):
        self.assertEqual(self.bars(Problem("斷線"), Problem("逾時")), {})
        self.assertEqual(self.s["缺漏"], DAYS)

    def test_fallback(self):
        rows = self.bars(Problem("請求失敗"), [fake(d) for d in DAYS])
        self.assertEqual(rows[LAST]["資料來源"], "yfinance")

    @patch("analyst.sources.time.sleep")
    def test_retry(self, _):
        self.c.session.get.side_effect = requests.Timeout()
        with self.assertRaises(Problem):
            self.c.get("模擬", "https://example.invalid")
        self.assertEqual(self.c.session.get.call_count, 3)

    @patch("analyst.sources.time.sleep")
    def test_no_retry_and_no_leak(self, _):
        self.c.td = "測試憑證"
        self.c.session.get.return_value = Mock(status_code=401, content=self.c.td.encode())
        with self.assertRaises(Problem):
            self.c.get("模擬", "https://example.invalid")
        self.assertEqual(self.c.session.get.call_count, 1)
        self.assertNotIn(self.c.td.encode(), next(self.c.directory.iterdir()).read_bytes())

    def test_twelve(self):
        self.c.td = "假資料"
        meta = dict(
            symbol="NVDA",
            currency="USD",
            mic_code="XNAS",
            exchange_timezone="America/New_York",
            interval="1day",
        )
        row = dict(datetime=LAST, open="10", high="10", low="8", close="9", volume="10")
        self.c.get = Mock(return_value=(dict(status="ok", meta=meta, values=[row]), REF))
        args = ("Twelve Data", ASSETS[4], DAYS[0], LAST)
        self.assertEqual(self.c.bars(*args)[0][1]["收盤價"], 9)
        self.assertEqual(self.c.get.call_args.args[2]["adjust"], "none")
        meta["exchange_timezone"] = "Asia/Taipei"
        with self.assertRaises(Problem):
            self.c.bars(*args)

    def test_chips_conflict(self):
        self.c.chips = Mock(return_value={LAST: dict(外資=1, 投信=0, 自營商=0, 合計=1)})
        ref = {"0050": dict(外資=0, 投信=0, 自營商=0, 合計=0, **REF)}
        self.p.chips(ASSETS[0], DAYS, LAST, ref, self.s)
        self.assertIn("衝突", self.s["指定日法人"]["資料驗證狀態"])

    def test_export_missing(self):
        self.c.fx_page = Mock(return_value=([(DAYS[0], {"每美元新台幣": 20, **REF})], None))
        self.p.fx(LAST)
        self.assertEqual(export(self.root, self.p), 2)
        report = json.loads((self.root / "品質報告.json").read_text(encoding="utf-8"))
        self.assertNotIn("每美元新台幣", report["匯率"]["指定日結果"])

    def test_first_session_and_future(self):
        self.c.bars = Mock(return_value=[])
        self.c.chips = Mock(return_value={})
        self.c.fx_page = Mock(return_value=([], None))
        self.c.finmind = Mock(side_effect=Problem("模擬斷線"))
        report = self.p.run(date(2027, 1, 1))
        self.assertEqual(self.c.bars.call_args_list[2].args[2], "2026-02-03")
        self.assertTrue(all(s["指定日結果"]["收盤價"] is None for s in report["標的"]))
