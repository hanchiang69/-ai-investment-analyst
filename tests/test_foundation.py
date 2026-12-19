"""v0.2 行情基礎。全部以合成資料在暫存目錄測試，不讀取 .env 或連網。"""

import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

from analyst.__main__ import parse_args
from analyst.adjustments import (
    DIVIDEND,
    SPLIT,
    action_response,
    adjusted,
    collect,
    tw_events,
    us_events,
)
from analyst.history import monthly
from analyst.model import ASSETS, Problem, prices
from analyst.pipeline import Pipeline
from analyst.quality import PRICE, VOLUME
from analyst.readiness import attach, preflight
from analyst.sources import Client, twse_rows
from analyst.store import Store
from analyst.us import TD, YF
from tests.test_us import DAYS, LAST

DATES = ["2026-10-06", "2026-10-07", "2026-11-02"]
NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
CODE = "2890"
ASSET = next(x for x in ASSETS if x.code == CODE)


def archive(root, obj):
    body = json.dumps(obj).encode()
    name = hashlib.sha256(body).hexdigest() + ".raw"
    (root / name).write_bytes(body)
    return {"原始檔": name, "資料擷取時間": NOW.isoformat()}


class History(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.c = Mock(directory=self.root, audit=[])
        self.c.twse.side_effect = self.twse
        self.db = Store(self.root / "market.sqlite3")
        self.addCleanup(self.db.close)
        self.p = Pipeline(self.c, self.db, NOW)
        self.close = 100
        self.skip = set()

    def twse(self, code, end):
        data = []
        for d in DATES + ["2026-11-03"]:
            if d[:7] == end[:7] and d not in self.skip:
                data.append(["115/" + d[5:].replace("-", "/"), 100, 105, 95, self.close, 8000])
        obj = dict(
            stat="OK",
            title="測試 " + code + " 日成交表",
            fields=["日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數"],
            data=data,
        )
        return twse_rows(code, end, obj, archive(self.root, obj))

    def load(self):
        self.summary = {}
        return monthly(self.p, ASSET, DATES, self.summary)

    def test_cached_closed_month_identical_output(self):
        cold = self.load()
        self.assertEqual(list(cold), DATES)
        self.assertEqual(self.c.twse.call_count, 2)
        self.assertEqual(self.load(), cold)
        self.assertEqual(self.c.twse.call_count, 3)
        self.assertEqual([m["方式"] for m in self.summary["月表核對"]], ["快取", "查詢"])

    def test_archive_keeps_corrupt_evidence_and_rejects_response(self):
        ref = archive(self.root, {"status": 200})
        path = self.root / ref["原始檔"]
        response = Mock(content=path.read_bytes(), status_code=200)
        path.write_bytes(b"broken")
        client = Mock(directory=self.root, fm="", td="", audit=[])
        with self.assertRaises(Problem):
            Client.archive(client, "測試", response)
        self.assertEqual(path.read_bytes(), b"broken")
        self.assertFalse(client.audit)

    def test_full_incremental_and_targeted_replay(self):
        def bars(source, asset, start, end):
            ref = archive(self.root, {"start": start, "end": end})
            return [(d, prices([100, 105, 95, 100, 8000]), ref) for d in DATES if start <= d <= end]

        def finmind(dataset, **params):
            items = (
                [{"stock_id": "0000"}]
                if dataset == SPLIT
                else [
                    dict(
                        stock_id=CODE,
                        date=DATES[1],
                        before_price=100,
                        after_price=96,
                        reference_price=100,
                        stock_or_cache_dividend="權",
                    )
                ]
            )
            return items, archive(self.root, {"status": 200, "data": items})

        self.c.bars.side_effect = bars
        self.c.finmind.side_effect = finmind
        results = []
        for refresh, recheck in [(True, None), (False, None), (False, "2026-10")]:
            p = Pipeline(self.c, self.db, NOW, refresh, recheck)
            summary = {"指定日": DATES[-1], "代號": CODE, "交易所": "TWSE"}
            p.report["標的"].append(summary)
            official = monthly(p, ASSET, DATES, summary)
            rows = p.series(ASSET, DATES, official, summary)
            collect(p)
            self.assertFalse(p.report["警示"])
            self.assertEqual([r["資料驗證狀態"] for r in rows.values()], ["與證交所一致"] * 3)
            results.append([Decimal(r["調整收盤價"]) for r in p.output["調整日K"]])
        self.assertEqual(results, [[96, 100, 100]] * 3)
        self.assertEqual(self.c.twse.call_count, 5)
        self.assertEqual(
            [call.args[2] for call in self.c.bars.call_args_list], [DATES[0], DATES[1], DATES[0]]
        )
        self.assertFalse(self.db.revisions)

    def test_raw_corruption_refetches(self):
        raw = self.load()[DATES[0]]["原始檔"]
        (self.root / raw).write_bytes(b"broken")
        self.load()
        self.assertEqual(self.c.twse.call_count, 4)

    def test_expired_refetches(self):
        self.load()
        self.p.now += timedelta(days=30)
        self.load()
        self.assertEqual(self.c.twse.call_count, 4)

    def test_manual_recheck_records_revision_once(self):
        old = self.load()
        self.close = 101
        self.p.recheck = "2026-10"
        new = self.load()
        self.assertEqual(new[DATES[0]]["收盤價"], 101)
        self.assertEqual(len(self.db.revisions), 3)
        change = self.db.revisions[0]
        self.assertEqual((change["原值"], change["新值"]), (100, 101))
        self.assertEqual(change["原始檔一"], old[DATES[0]]["原始檔"])
        self.assertTrue((self.root / change["原始檔一"]).exists())
        self.assertNotEqual(change["原始檔一"], change["原始檔二"])
        self.load()
        self.assertEqual(len(self.db.revisions), 3)

    def test_recheck_failure_cannot_pass_using_old_month(self):
        self.load()
        self.p.refresh = True
        self.skip = {DATES[0]}
        self.assertNotIn(DATES[0], self.load())
        self.assertFalse(self.db.month_valid(CODE, "2026-10"))
        self.p.refresh = False
        self.skip.clear()
        self.assertIn(DATES[0], self.load())
        self.assertEqual(self.c.twse.call_count, 6)

    def test_missing_month_isolated(self):
        self.c.twse.side_effect = [Problem("斷線"), self.twse(CODE, DATES[-1])]
        self.assertEqual(list(self.load()), DATES[-1:])
        self.assertEqual(self.summary["月表核對"][0]["缺漏或異常"], DATES[:2])

    def test_duplicate_or_wrong_month_rejected(self):
        obj = dict(
            stat="OK",
            title=CODE,
            fields=["日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數"],
        )
        r = ["115/10/06", 1, 1, 1, 1, 10]
        for data, end in [([r, r], DATES[0]), ([r], DATES[-1])]:
            with self.assertRaises(Problem):
                twse_rows(CODE, end, dict(obj, data=data), {})

    def test_source_revision_keeps_ohlcv_and_conflicts_separate(self):
        old = {**prices([9, 11, 8, 10, 100]), **archive(self.root, {"v": 1})}
        self.db.save("K", CODE, "FinMind", {DATES[0]: old})
        new = dict(old, 成交量=111, **archive(self.root, {"v": 2}))
        self.db.save("K", CODE, "FinMind", {DATES[0]: new})
        self.db.save("K", CODE, YF, {DATES[0]: old})
        self.assertEqual([x["欄位"] for x in self.db.revisions], ["成交量"])
        self.assertEqual(self.db.revisions[0]["來源"], "FinMind")

    def test_recheck_args(self):
        for args in [["--check-us"], ["--refresh"], ["--date", "2026-09-30"]]:
            with self.assertRaises(Problem):
                parse_args(args + ["--recheck-month", "2026-10"])
        with self.assertRaises(Problem):
            parse_args(["--recheck-month", "2026-13"])
        self.assertEqual(parse_args(["--recheck-month", "2026-10"]).recheck_month, "2026-10")

    def test_action_cache_same_day_and_force(self):
        ref = archive(self.root, {"status": 200, "data": []})
        self.c.finmind.return_value = ([], ref)
        for _ in range(2):
            self.assertEqual(action_response(self.p, DIVIDEND, data_id=CODE), ([], ref))
        self.assertEqual(self.c.finmind.call_count, 1)
        self.p.refresh = True
        action_response(self.p, DIVIDEND, data_id=CODE)
        self.assertEqual(self.c.finmind.call_count, 2)

    def test_us_events_use_owned_day_no_future(self):
        stamp = lambda d: int(datetime.fromisoformat(d + "T14:00:00+00:00").timestamp())
        dividends = {d: dict(date=stamp(d), amount=1) for d in [DATES[1], "2026-11-03"]}
        obj = {
            "chart": {
                "result": [
                    {
                        "meta": {"symbol": "VOO", "exchangeTimezoneName": "America/New_York"},
                        "events": {"dividends": dividends},
                    }
                ]
            }
        }
        ref = archive(self.root, obj)
        daily = {d: {YF: {**ref, **prices([100, 101, 98, 100, 400])}} for d in DATES}
        daily[DATES[-1]][YF].update(archive(self.root, dict(obj, extra=1)))
        s = {"代號": "VOO", "美股交叉驗證": {"逐日": daily}}
        events = us_events(self.root, s, DATES)
        self.assertEqual(len(events), 1)
        self.assertEqual(Decimal(events[0]["價格因子"]), Decimal("0.99"))


class Actions(unittest.TestCase):
    def setUp(self):
        self.s = {
            "預期交易日": DATES,
            "指定日": DATES[-1],
            "代號": CODE,
            "交易所": "TWSE",
            "來源": "FinMind",
        }
        self.bars = {
            d: {
                "股票代號": CODE,
                "交易日期": d,
                "幣別": "TWD",
                "資料來源": "FinMind",
                "價格調整方式": "原值",
                "原始檔": "測試.raw",
                **prices([100, 110, 90, 100, 200]),
            }
            for d in DATES
        }
        self.action = dict(
            date=DATES[1],
            stock_id=CODE,
            stock_or_cache_dividend="權",
            before_price=100,
            after_price=96,
            reference_price=100,
            open_price=100,
            stock_and_cache_dividend=3.99,
        )

    def events(self):
        return tw_events(CODE, DATES, {DIVIDEND: ([self.action], {})})

    def test_rights_reference_is_not_post_price(self):
        e = self.events()[0]
        self.assertEqual(e["減除股利參考價"], 100)
        self.assertTrue(e["參考價差異"])
        self.assertEqual(Decimal(e["價格因子"]), Decimal("0.96"))
        old = deepcopy(self.bars)
        rows = adjusted(self.s, self.bars, [e])
        self.assertEqual([Decimal(r["調整收盤價"]) for r in rows], [96, 100, 100])
        self.assertEqual(self.bars, old)
        self.assertNotIn("成交量", rows[0])

    def test_split_and_distribution_cumulative(self):
        split = dict(stock_id=CODE, date=DATES[-1], type="分割", before_price=100, after_price=25)
        self.action["stock_or_cache_dividend"] = "權息"
        events = self.events() + tw_events(CODE, DATES, {SPLIT: ([split], {})})
        rows = adjusted(self.s, self.bars, events)
        self.assertEqual([Decimal(r["調整收盤價"]) for r in rows], [24, 25, 100])
        self.assertEqual(Decimal(rows[0]["調整最高價"]), Decimal("26.4"))

    def test_future_action_does_not_change_prices(self):
        self.action["date"] = "2026-11-03"
        self.assertEqual(self.events(), [])
        rows = adjusted(self.s, self.bars, [{"生效日": "2026-11-03"}])
        self.assertTrue(all(r["累計因子"] == "1" for r in rows))

    def test_invalid_factor_or_unknown_type_rejected(self):
        for field, value in [
            ("before_price", 0),
            ("after_price", None),
            ("stock_or_cache_dividend", "未知"),
        ]:
            with self.assertRaises(Problem):
                tw_events(CODE, DATES, {DIVIDEND: ([{**self.action, field: value}], {})})

    def test_duplicate_event_prior_price_mismatch_or_missing_date(self):
        with self.assertRaises(Problem):
            adjusted(self.s, self.bars, self.events() * 2)
        self.action["before_price"] = 101
        with self.assertRaises(Problem):
            adjusted(self.s, self.bars, self.events())
        del self.bars[DATES[1]]
        with self.assertRaises(Problem):
            adjusted(self.s, self.bars, [])

    def test_mixed_basis_rejected(self):
        self.bars[DATES[-1]]["價格調整方式"] = "還原"
        with self.assertRaises(Problem):
            adjusted(self.s, self.bars, [])

    def test_no_double_split_for_yahoo(self):
        self.s["交易所"] = "NASDAQ"
        event = {"股票代號": CODE, "生效日": DATES[1], "類型": "分割", "價格因子": "0.25"}
        for src, expected in [(TD, 25), (YF, 100)]:
            self.s["來源"] = src
            for r in self.bars.values():
                r["資料來源"] = src
            self.assertEqual(
                Decimal(adjusted(self.s, self.bars, [event])[0]["調整收盤價"]), expected
            )


class Windows(unittest.TestCase):
    def setUp(self):
        q = {
            "全期": {PRICE: {}, VOLUME: {}},
            "逐日": {d: {g: {"等級": "A", "原因": "一致"} for g in (PRICE, VOLUME)} for d in DAYS},
        }
        self.s = {"預期交易日": DAYS, "指定日": LAST, "資料品質": q}

    def test_rsi_warmup_and_recursive_start(self):
        self.assertEqual(preflight(self.s, [PRICE], DAYS[13], 14, 1)["使用"], "暫停")
        self.assertEqual(preflight(self.s, [PRICE], DAYS[14], 14, 1)["使用"], "允許")
        attach(self.s)
        checks = self.s["指標前置檢查"]
        self.assertEqual(checks["MACD"]["最低日數"], 34)
        self.assertEqual(checks["RSI14"]["檢查日數"], 250)
        self.assertEqual(checks["相對成交量20"]["最低日數"], 21)

    def test_b_volume_only_in_long_window(self):
        self.s["資料品質"]["逐日"]["2026-10-13"][VOLUME]["等級"] = "B"
        attach(self.s)
        q = self.s["指標前置檢查"]
        self.assertEqual(q["成交量MA60"]["使用"], "限制")
        self.assertEqual(q["成交量MA20"]["使用"], "允許")
        self.assertEqual(q["MA60"]["使用"], "允許")

    def test_future_and_missing_quality_rejected(self):
        self.assertEqual(preflight(self.s, [PRICE], "2026-12-18", 1)["使用"], "暫停")
        del self.s["資料品質"]["逐日"][DAYS[-2]]
        self.assertEqual(preflight(self.s, [PRICE], LAST, 5)["使用"], "暫停")
        self.assertEqual(preflight(self.s, [PRICE], DAYS[-3], 5)["使用"], "允許")

    def test_action_boundary_and_anchor(self):
        self.s["調整行情"] = {"生效日": {DAYS[-2]: "權"}, "筆數": 250}
        self.assertEqual(preflight(self.s, [PRICE], LAST, 5)["使用"], "暫停")
        self.assertEqual(preflight(self.s, [PRICE], LAST, 5, adjusted=True)["使用"], "限制")
        self.assertEqual(preflight(self.s, [PRICE], DAYS[-3], 5, adjusted=True)["使用"], "暫停")

    def test_partial_adjusted_cannot_pass_preflight(self):
        self.s["調整行情"] = {"生效日": {}, "筆數": 249}
        self.assertEqual(preflight(self.s, [PRICE], LAST, 5, adjusted=True)["等級"], "D")
        self.assertEqual(preflight(self.s, [PRICE], LAST, 5)["等級"], "A")

    def test_invalid_window_rejected(self):
        for n, w in [(0, 0), (True, 0), (1, -1)]:
            with self.assertRaises(ValueError):
                preflight(self.s, [PRICE], LAST, n, w)
