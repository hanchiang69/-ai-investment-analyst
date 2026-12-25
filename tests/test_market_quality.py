"""合成日線與暫存 SQLite，不接受私人資料。"""

import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

from analyst import (
    accept_replay,
    accept_report,
    adjustments,
    recursive,
    sessions,
)
from analyst import field_quality as fq
from analyst.__main__ import export_indicators
from analyst.model import FIELDS, Problem
from analyst.pipeline import Pipeline, target_status
from analyst.portfolio import quotes, schema
from analyst.report import quality_report
from analyst.sources import yahoo_rows
from analyst.store import Store, save_conflicts
from analyst.twelve import decode
from analyst.us import TD, YF
from analyst.verify import verify_indicators, verify_quality
from tests.test_us import DAYS, LAST, NVDA, VOO, reply
from tests.test_valuation import FOREIGN, US, item, market, quote

WHEN = "2026-12-18T06:00:00.000001+00:00"
STAMP = "20261218T060000_000001Z"


class Bars(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "runs" / STAMP
        self.folder.mkdir(parents=True)
        self.raw = self.root / "raw"
        self.raw.mkdir()
        self.db = Store(self.root / "market.sqlite3")
        self.addCleanup(self.db.close)

    def archive(self, obj):
        data = json.dumps(obj).encode()
        name = hashlib.sha256(data).hexdigest() + ".raw"
        (self.raw / name).write_bytes(data)
        return dict(原始檔=name, 資料擷取時間=WHEN)

    def batch(
        self,
        asset=NVDA,
        *,
        changes=None,
        days=DAYS,
        modern=True,
        contract=True,
        split=None,
        earlier=None,
        extra=None,
        stamp=WHEN,
        single=False,
    ):
        """兩份各自可重播的合成原文，只有 Yahoo 套用指定差異。"""
        self.asset = asset
        td = reply(asset, days)
        close = [100 + i % 7 for i in range(len(days))]
        data = dict(
            open=[100] * len(days),
            high=[110] * len(days),
            low=[95] * len(days),
            close=close,
            volume=[10000] * len(days),
        )
        for i, entry in enumerate(reversed(td["values"])):
            entry.update({k: str(v[i]) for k, v in data.items()})
        if earlier:
            earlier(td)
        for i, diff in (changes or {}).items():
            for key, val in diff.items():
                data[key][i] = val
        stamps = [int(sessions.session(d)[0].timestamp()) for d in days]
        chart = dict(
            meta=dict(
                symbol=asset.code,
                currency="USD",
                exchangeTimezoneName=asset.zone,
                exchangeName="NMS" if asset == NVDA else "PCX",
                instrumentType="EQUITY" if asset == NVDA else "ETF",
                dataGranularity="1d",
                regularMarketTime=int(sessions.session(days[-1])[1].timestamp()),
            ),
            timestamp=stamps,
            indicators={"quote": [data]},
        )
        if split is not None:
            chart["events"] = {
                "splits": {"x": dict(date=stamps[split], numerator=2, denominator=1)}
            }
        if extra:
            extra(chart)
        self.refs = [self.archive(td), self.archive({"chart": {"result": [chart], "error": None}})]
        left = sessions.observed(decode(asset, td, self.refs[0]), TD, td)
        right = sessions.observed(yahoo_rows(asset, chart, self.refs[1]), YF, chart)
        if not contract:
            for _, _, r in left + right:
                r.pop("日線請求")
                r.pop("盤別異常")
        c = Mock(directory=self.raw, audit=[], td=True)
        c.bars.side_effect = [[] if single else left, right]
        self.pipe = pipe = Pipeline(c, self.db, datetime.fromisoformat(stamp), refresh=True)
        self.report = report = pipe.report
        report.update(
            資料類型="隔離模擬含原始檔", 行情基礎版本="0.2.0-1", 行情修訂=[], 執行時間=stamp
        )
        if modern:
            report["欄位授權版本"] = fq.VERSION
        self.s = s = dict(
            代號=asset.code,
            交易所=asset.exchange,
            指定日=days[-1],
            市場時段="盤後",
            預期筆數=len(days),
        )
        report["標的"].append(s)
        selected = pipe.series(asset, days, {}, s)
        s["指定日結果"] = target_status(selected, days[-1], "盤後")
        self.rows = pipe.output["日K"]
        adjustments.collect(pipe)
        report["公司行動"] = pipe.output["公司行動"]
        self.db.save_derived(stamp, pipe.output)
        quality_report(report, pipe.output, root=self.root, db=self.db.db, defer_readiness=True)
        export_indicators(self.folder, report, self.db, self.rows)
        self.items = {x["指標"]: x for x in report["技術指標"]}

    def price(self):
        return quotes.price(
            self.root,
            self.db.db,
            self.report,
            self.rows,
            self.asset,
            LAST,
            self.pipe.output["公司行動"],
        ).approved(LAST)

    def grade(self, d=LAST):
        return "".join(self.s["欄位驗證"]["逐日"][d][k]["等級"] for k in FIELDS)

    def test_open_volume_b_only(self):
        self.batch(changes={-1: dict(open=100.01, volume=10012)})
        self.assertEqual(self.grade(), "BAAAB")
        self.assertEqual(self.price(), 104)
        self.assertEqual(self.report["嚴格驗收"], "未通過")
        self.assertEqual(self.items["成交量MA20"]["使用"], "限制")
        self.assertEqual(self.items["有效上漲波段"]["使用"], "允許")
        for name, v in self.items.items():
            if name.startswith(("MA", "RSI", "EMA", "布林")):
                self.assertEqual((v["使用"], v["欄位組"]), ("允許", "收盤價"))
        self.assertIn("收盤估值", {i["用途"] for i in self.report["授權對照"]["差異"]})
        self.assertTrue(all(e["處理狀態"] == "OPEN" for e in self.report["衝突紀錄"]))

    def test_voo_high_c_does_not_gate_close(self):
        self.batch(VOO, changes={-1: dict(high=110.08, volume=10015)})
        self.assertEqual(self.grade(), "ACAAB")
        self.assertEqual(self.price(), 104)
        self.assertEqual(self.items["有效上漲波段"]["使用"], "限制")
        self.assertEqual(self.items["斐波那契回撤50%"]["使用"], "限制")
        self.assertEqual(self.items["MA20"]["使用"], "允許")
        self.assertEqual(self.items["止跌訊號"]["使用"], "限制")

    def test_voo_open_history(self):
        i = DAYS.index("2026-10-13")
        self.batch(
            VOO,
            changes={i: dict(volume=4950800)},
            earlier=lambda td: td["values"][len(DAYS) - i - 1].update(volume="4959098"),
        )
        (event,) = self.report["衝突紀錄"]
        self.assertEqual(
            (event["等級"], event["處理狀態"], event["絕對差額"]), ("B", "OPEN", "8298")
        )
        self.assertEqual(self.items["成交量MA60"]["使用"], "限制")
        self.assertEqual(self.items["成交量MA20"]["使用"], "允許")
        self.assertEqual(self.items["MA60"]["使用"], "允許")
        self.assertEqual(self.report["嚴格驗收"], "未通過")

    def test_impossible_high(self):
        self.batch(changes={-1: dict(high=99)})
        self.assertIsNone(self.price())
        self.assertEqual(self.items["MA5"]["使用"], "暫停")

    def test_close_conflict(self):
        self.batch(changes={-1: dict(close=104.01)})
        self.assertEqual(self.grade(), "AAABA")
        self.assertIsNone(self.price())
        self.assertEqual(self.items["MA20"]["使用"], "限制")
        self.assertEqual(self.items["有效上漲波段"]["使用"], "允許")

    def test_same_cent(self):
        self.batch(changes={-1: dict(close=104.004)})
        self.assertEqual(self.price(), 104)
        self.assertIn("收盤價", self.s["美股交叉驗證"]["逐日"][LAST]["美分以下差異"])

    def test_consecutive_escalation(self):
        self.batch(changes={-2: dict(open=100.01), -1: dict(close=104.01)})
        self.assertEqual(self.grade(), "AAACA")
        self.assertIsNone(self.price())

    def test_rolling_escalation(self):
        self.batch(changes={-20: dict(open=100.01), -3: dict(high=110.01), -1: dict(open=100.01)})
        self.assertEqual(self.grade(), "CAAAA")

    def test_date_error(self):
        self.batch()
        self.s["日期異常"][LAST] = "日期異常"
        with self.assertRaises(ValueError):
            self.price()

    def test_bad_archive(self):
        self.batch()
        (self.raw / self.refs[0]["原始檔"]).write_bytes(b"{}")
        with self.assertRaises(ValueError):
            self.price()

    def test_missing_archive(self):
        self.batch()
        (self.raw / self.refs[1]["原始檔"]).unlink()
        with self.assertRaises(ValueError):
            self.price()

    def test_other_session(self):
        self.batch(extra=lambda obj: obj["meta"].update(session="post"))
        self.assertIsNone(self.price())
        self.assertEqual(self.report["嚴格驗收"], "未通過")
        self.assertEqual(self.db.load("K", "NVDA", YF, DAYS[0], LAST), {})

    def test_still_publishing(self):
        self.batch(
            extra=lambda obj: obj["meta"].update(
                regularMarketTime=int(sessions.session(LAST)[1].timestamp()) - 60
            )
        )
        self.assertIsNone(self.price())
        self.assertEqual(self.s["欄位驗證"]["美股時段"]["日線發布"], "未齊或待確認")

    def test_missing_actions(self):
        self.batch()
        self.db.db.execute("DELETE FROM adjusted_bars WHERE day=?", (DAYS[10],))
        with self.assertRaises(ValueError):
            self.price()

    def test_split_barrier(self):
        self.batch(split=-12)
        self.assertEqual(self.items["MA5"]["使用"], "允許")
        for name in ("MA20", "RSI14", "EMA12", "MACD訊號線", "成交量MA20"):
            self.assertEqual(self.items[name]["使用"], "暫停")

    def test_seed_close_conflict(self):
        self.batch(changes={1: dict(close=101.01)})
        for name in ("EMA12", "EMA26", "MACD柱狀值", "RSI14"):
            self.assertEqual(self.items[name]["使用"], "限制")
        self.assertEqual(self.items["MA200"]["使用"], "允許")

    def test_seed_high_conflict(self):
        self.batch(changes={1: dict(high=110.05)})
        self.assertEqual(self.items["EMA12"]["使用"], "允許")
        self.assertEqual(self.items["MACD訊號線"]["使用"], "允許")

    def test_replay_is_identical(self):
        self.batch(changes={-1: dict(open=100.01)})
        save_conflicts(self.root / "quality.sqlite3", self.report["衝突紀錄"])
        verify_quality(self.root, self.report, self.pipe.output, set())
        verify_indicators(self.folder, self.db.db, self.report, self.rows)
        r = accept_replay.compare(self.db.db, self.report, self.rows, self.root)
        self.assertEqual((r["一致項目"], r["容差"]), (29, 0))

    def test_legacy_keeps_old_decision(self):
        self.batch(changes={-1: dict(open=100.01)}, modern=False, contract=False)
        self.assertIsNone(self.price())
        before = deepcopy(self.report)
        compare = accept_replay.authorization_delta(
            self.db.db, self.report, self.rows, self.root, []
        )
        self.assertEqual(compare["標的"]["NVDA"]["缺請求日數"], 250)
        self.assertEqual(self.report, before)
        self.assertIsNone(self.price())

    def test_corrupted_claim_is_not_authority(self):
        self.batch(changes={-1: dict(close=104.01)})
        self.s["欄位驗證"]["逐日"][LAST]["收盤價"]["等級"] = "A"
        with self.assertRaises(ValueError):
            self.price()

    def test_missing_contract(self):
        self.batch(contract=False)
        self.assertIsNone(self.price())
        self.assertEqual(self.items["EMA26"]["使用"], "限制")

    def test_no_unknown_version(self):
        self.batch()
        self.report["欄位授權版本"] = "9"
        with self.assertRaises(Problem):
            self.price()

    def test_changed_symbol_date_rejected(self):
        self.batch()
        self.rows[-1]["交易日期"] = DAYS[0]
        with self.assertRaises(ValueError):
            self.price()

    def test_offline_report_accepts_exact_fields(self):
        self.batch()
        checks = accept_report.technical(self.report)
        self.assertEqual(checks["總計"], 29)
        self.assertEqual(
            {row["欄位組"] for row in checks["逐項"]},
            {"收盤價", "最高價、最低價", "成交量", "最高價、最低價、收盤價、成交量"},
        )
        self.assertIn("已取得雙來源正規盤日線", "".join(fq.render(self.report)))

    def test_postmarket_does_not_replace_existing(self):
        self.batch()
        previous = self.db.load("K", NVDA.code, YF, LAST, LAST)
        self.batch(
            changes={-1: dict(close=102)},
            extra=lambda obj: obj["meta"].update(session="post"),
            stamp="2026-12-18T06:30:00+00:00",
        )
        self.assertEqual(self.db.load("K", NVDA.code, YF, LAST, LAST), previous)
        self.assertIn(LAST, self.s["日期異常"])
        self.assertIsNone(self.price())

    def test_adjacent_fixed_seed(self):
        self.batch(days=DAYS[:-1], stamp="2026-12-17T06:00:00+00:00")
        self.batch(days=DAYS[1:])
        audit = self.report["遞迴驗證"][NVDA.code]
        self.assertEqual((audit["固定起算日"], audit["沿用日數"]), (DAYS[0], 1))
        self.assertEqual(self.items["MACD訊號線"]["使用"], "允許")
        self.assertEqual(self.items["EMA12"]["檢查日數"], 250)
        self.assertEqual(
            accept_replay.compare(self.db.db, self.report, self.rows, self.root)["一致項目"], 29
        )

    def test_prefix_needs_verified_raw(self):
        self.batch(days=DAYS[:-1], stamp="2026-12-17T06:00:00+00:00")
        (self.raw / self.refs[0]["原始檔"]).unlink()
        self.batch(days=DAYS[1:])
        self.assertEqual(self.items["EMA12"]["使用"], "暫停")
        self.assertEqual(self.items["MA200"]["使用"], "允許")

    def test_prefix_does_not_inherit_legacy_a(self):
        self.batch(days=DAYS[:-1], modern=False, contract=False, stamp="2026-12-17T06:00:00+00:00")
        self.batch(days=DAYS[1:])
        self.assertEqual(self.report["遞迴驗證"][NVDA.code]["固定起算日"], DAYS[0])
        self.assertEqual(self.items["MACD訊號線"]["使用"], "暫停")
        self.assertEqual(self.items["MA200"]["使用"], "允許")

    def test_prefix_keeps_conflict(self):
        self.batch(
            days=DAYS[:-1], changes={0: dict(close=100.01)}, stamp="2026-12-17T06:00:00+00:00"
        )
        self.batch(days=DAYS[1:])
        self.assertEqual(self.items["EMA26"]["使用"], "限制")
        self.assertIsNotNone(self.items["RSI14"]["結果"])

    def test_unknown_version_cannot_be_stripped(self):
        self.batch()
        self.report.pop("欄位授權版本")
        with self.assertRaises(Problem):
            self.price()

    def test_cross_source_currency(self):
        self.batch()
        self.rows[-1]["幣別"] = "TWD"
        with self.assertRaises(ValueError):
            self.price()

    def test_different_request(self):
        self.batch()
        self.s["美股交叉驗證"]["逐日"][LAST][YF]["日線請求"] = "1d/prepost=true"
        with self.assertRaises(ValueError):
            self.price()

    def test_bar_unrelated_field_d(self):
        self.batch(changes={-1: dict(high=115, volume=12000)})
        self.assertEqual(self.grade(), "ADAAD")
        self.assertEqual(self.price(), 104)
        self.assertEqual(self.items["MA5"]["使用"], "允許")
        self.assertEqual(self.items["成交量MA5"]["使用"], "暫停")
        self.assertEqual(self.items["有效上漲波段"]["使用"], "暫停")
        self.assertEqual(self.report["嚴格驗收"], "未通過")

    def test_rejected_future_recursion(self):
        self.batch()
        ctx = recursive.capture(self.s, self.rows, self.report)
        self.assertEqual(recursive.authorize((DAYS[0], ctx, None), DAYS[-2], 12)["使用"], "暫停")

    def test_tampered_comparison(self):
        self.batch()
        self.report["授權對照"]["比較項數"] += 1
        with self.assertRaises(Problem):
            verify_indicators(self.folder, self.db.db, self.report, self.rows)

    def test_legacy_original_price_is_preserved(self):
        self.batch(modern=False, contract=False)
        self.assertEqual(self.price(), 104)
        before = deepcopy(self.report)
        delta = accept_replay.authorization_delta(self.db.db, self.report, self.rows, self.root, [])
        self.assertEqual(delta["標的"]["NVDA"]["收盤"], "限制")
        self.assertEqual(self.report, before)
        self.assertEqual(self.price(), 104)

    def test_yahoo_only_false_split_not_an_error(self):
        self.batch(single=True)
        self.assertEqual(self.s["來源"], YF)
        self.assertEqual(self.s["欄位驗證"]["逐日"][LAST]["共同檢查"]["等級"], "C")
        self.assertEqual(self.items["MA20"]["等級"], "C")
        self.assertIsNone(self.price())

    def test_incomplete_company_coverage_does_not_change_publication(self):
        self.batch()
        self.db.db.execute("DELETE FROM adjusted_bars WHERE day=?", (DAYS[0],))
        fq.attach(self.root, self.db.db, self.report, self.pipe.output)
        self.assertEqual(self.s["欄位驗證"]["美股時段"]["日線發布"], "已取得雙來源正規盤日線")
        self.assertEqual(self.s["收盤授權"]["使用"], "暫停")
        self.assertIsNone(self.price())

    def test_invalid_structural_evidence_keeps_field_agreement_separate(self):
        self.batch(changes={-1: dict(low=108)})
        self.assertEqual(self.grade()[-2:], "AA")
        self.assertIsNone(self.price())
        self.assertEqual(self.s["欄位驗證"]["逐日"][LAST]["共同檢查"]["等級"], "D")

    def test_different_hash_for_same_source(self):
        self.batch()
        self.s["美股交叉驗證"]["逐日"][LAST][YF]["原始檔"] = self.refs[0]["原始檔"]
        with self.assertRaises(ValueError):
            self.price()

    def test_shadow_does_not_promote_legacy_to_a(self):
        self.batch(modern=False, contract=False, changes={-1: dict(high=110.08)})
        before = deepcopy(self.report)
        delta = accept_replay.authorization_delta(self.db.db, self.report, self.rows, self.root, [])
        self.assertEqual(delta["標的"]["NVDA"]["五欄"], "ACAAA")
        self.assertEqual(delta["標的"]["NVDA"]["共同檢查"], "C")
        self.assertEqual(self.report, before)


class SessionTests(unittest.TestCase):
    def test_spring(self):
        self.assertEqual(sessions.session("2026-03-06")[0].astimezone(sessions.TAIPEI).hour, 22)
        self.assertEqual(sessions.session("2026-03-09")[0].astimezone(sessions.TAIPEI).hour, 21)

    def test_autumn(self):
        self.assertEqual(sessions.session("2026-10-30")[0].astimezone(sessions.TAIPEI).hour, 21)
        self.assertEqual(sessions.session("2026-11-02")[0].astimezone(sessions.TAIPEI).hour, 22)

    def test_early_and_holiday(self):
        info = sessions.describe("2026-12-24", datetime.fromisoformat("2026-12-24T18:00:00+00:00"))
        self.assertTrue(info["提早收盤"])
        self.assertEqual(info["台灣收盤"], "2026-12-25T02:00:00+08:00")
        self.assertIsNone(sessions.session("2026-12-25"))

    def test_overnight_does_not_create_bar(self):
        self.assertIn(
            "夜盤", sessions.phase_at(datetime.fromisoformat("2026-12-06T21:00:00-05:00"))
        )
        self.assertIsNone(sessions.session("2026-12-06"))

    def test_phases(self):
        for hour, state in [(6, "盤前"), (10, "正規盤"), (17, "盤後"), (22, "夜盤")]:
            self.assertIn(
                state,
                sessions.phase_at(datetime.fromisoformat(f"2026-12-17T{hour:02}:00:00-05:00")),
            )

    def test_before_close(self):
        self.assertTrue(
            sessions.regular_bar(LAST, datetime.fromisoformat("2026-12-17T15:59:59-05:00"))
        )

    def test_native_without_fx(self):
        self.assertEqual(schema.VERSION, 3)
        for fx in (None, quote(30, level="C")):
            r = item([FOREIGN], code=US.code, m=replace(market(), fx=fx))
            self.assertEqual((r["原幣市值"], r["未實現損益"], r["台幣市值"]), (120, 20, None))

    def test_after_close_no_completion(self):
        captured = datetime.fromisoformat("2026-12-17T16:30:00-05:00")
        self.assertTrue(sessions.regular_bar(LAST, captured))
        start = int(sessions.session(LAST)[0].timestamp())
        self.assertTrue(sessions.regular_bar(LAST, captured, start, {}))
        self.assertTrue(
            sessions.regular_bar(LAST, datetime.fromisoformat(WHEN), start, {"isFinal": False})
        )

    def test_early_mismatch(self):
        d = "2026-12-24"
        start, end = [int(t.timestamp()) for t in sessions.session(d)]
        captured = datetime.fromisoformat("2026-12-25T06:00:00+00:00")
        period = {"regular": {"start": start, "end": end + 10800}}
        self.assertTrue(sessions.regular_bar(d, captured, start, {"currentTradingPeriod": period}))
        self.assertTrue(sessions.regular_bar(d, captured, end + 1))
        self.assertEqual(sessions.regular_bar(d, captured, start), "")
