"""隔離的人工資料。使用實機案例的日期，數值均為合成測試值。"""

import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from analyst.__main__ import export
from analyst.model import ASSETS, Problem
from analyst.pipeline import Pipeline
from analyst.quality import FLOW, PRICE, VOLUME, assess, difference, evaluate
from analyst.review import rebuild, review
from analyst.store import Store, save_conflicts
from analyst.us import TD, YF
from analyst.verify import verify_quality
from tests.test_us import DAYS, LAST, NVDA, REF, TARGET, VOO, reply, sample

ISSUE = "2026-10-13"
INDEX = DAYS.index(ISSUE)


class Quality(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Store(":memory:")
        self.addCleanup(self.db.close)
        self.c = Mock(td=True, audit=[])
        self.p = Pipeline(self.c, self.db, datetime(2026, 12, 18, tzinfo=timezone.utc), True)
        self.p.report["資料類型"] = "模擬"
        self.left, self.right = sample(volume=10000), sample(volume=10000)
        self.right[INDEX][1]["成交量"] = 9983

    def run_check(self):
        self.c.bars.side_effect = [sample(), sample(), self.left, self.right]
        self.report = self.p.run(TARGET, us_only=True)
        self.code = export(self.root, self.p, us_only=True)
        self.nvda, self.voo = self.report["標的"]
        self.events = self.report["衝突紀錄"]
        self.q = self.voo["資料品質"]
        self.issue = self.q["逐日"][ISSUE]

    def test_b_preserves_open_raw_and_strict_failure(self):
        self.run_check()
        self.assertEqual(self.code, 2)
        self.assertEqual(self.report["嚴格驗收"], "未通過")
        self.assertIn("可繼續", self.report["日常批次"])
        self.assertEqual(self.voo["美股交叉驗證"]["一致筆數"], 249)
        self.assertEqual(self.q["全期"][VOLUME]["日數"], {"A": 249, "B": 1})
        self.assertEqual(self.q["全期"][PRICE]["等級"], "A")
        self.assertEqual(self.q["指定日"][VOLUME]["等級"], "A")
        (event,) = self.events
        self.assertEqual(
            (event["來源一"], event["數值一"], event["來源二"], event["數值二"]),
            (TD, 10000, YF, 9983),
        )
        self.assertEqual(
            (event["絕對差額"], event["差異百分比"], event["處理狀態"]),
            ("17", "0.17000000", "OPEN"),
        )
        self.assertEqual(self.p.output["日K"][250 + INDEX][VOLUME], 10000)
        text = (self.root / "品質報告.md").read_text(encoding="utf-8")
        for token in ("OPEN", ISSUE, "允許使用", "限制全期成交量", "尚未驗證結論", "全期價格"):
            self.assertIn(token, text)

    def test_regular_batch_continues_on_b(self):
        self.run_check()
        self.c.fx_page.return_value = ([(d, {"每美元新台幣": 30, **REF}) for d in DAYS], None)
        self.p.fx(LAST)
        self.assertEqual(export(self.root, self.p), 0)
        self.assertEqual(self.report["嚴格驗收"], "未通過")
        self.assertEqual(self.report["匯率"]["資料品質"]["指定日"]["匯率"]["等級"], "C")

    def test_window_specific_gate(self):
        self.run_check()
        for n, decision in ((20, "允許"), (60, "限制"), (251, "暫停"), (0, "暫停")):
            self.assertEqual(evaluate(self.voo, [VOLUME], LAST, n)["使用"], decision)
        self.assertEqual(evaluate(self.voo, [PRICE], LAST, 250)["使用"], "允許")
        self.assertEqual(evaluate(self.voo, [VOLUME], "2026-12-20", 1)["使用"], "暫停")

    def test_same_data_two_conditions_different_decisions(self):
        self.run_check()

        def decision(limit):
            return evaluate(
                self.voo,
                [PRICE, VOLUME],
                ISSUE,
                2,
                condition=lambda rows: sum(r[VOLUME] for r in rows) >= limit,
            )

        self.assertEqual(decision(19900)["使用"], "警告允許")
        self.assertEqual(decision(20001)["使用"], "警告允許")
        result = decision(19990)
        self.assertEqual(result["使用"], "限制")
        self.assertEqual(result["逐來源結論"], {TD: True, YF: False})
        self.assertEqual(self.events[0]["處理狀態"], "OPEN")
        self.assertEqual(evaluate(self.voo, [VOLUME], ISSUE, 2)["使用"], "限制")

    def test_missing_quality_day_never_shifts_window(self):
        self.run_check()
        del self.q["逐日"][ISSUE]
        self.assertEqual(evaluate(self.voo, [VOLUME], LAST, 60)["使用"], "暫停")
        self.assertEqual(evaluate(self.voo, [VOLUME], LAST, 20)["使用"], "允許")

    def test_inconclusive_condition_never_allows(self):
        self.run_check()
        for f in (
            None,
            lambda rows: 1,
            lambda rows: None,
            lambda rows: 1 / 0,
            lambda rows: rows[0]["收盤價"] > 0,
        ):
            self.assertEqual(evaluate(self.voo, [VOLUME], ISSUE, 1, condition=f)["使用"], "限制")

    def test_threshold_equality_and_symmetry(self):
        for group, x, y, level in [
            (PRICE, 100, 99.99, "B"),
            (PRICE, 100, 99.9, "C"),
            (PRICE, 100, 99.89, "D"),
            (VOLUME, 10000, 9950, "B"),
            (VOLUME, 10000, 9949, "C"),
            (VOLUME, 10000, 9800, "C"),
            (VOLUME, 10000, 9799, "D"),
        ]:
            self.assertEqual(difference(group, x, y)[0]["等級"], level)
            self.assertEqual(difference(group, x, y), difference(group, y, x))

    def test_subcent_remains_trace_only(self):
        self.right[INDEX][1].update(收盤價=10.000001, 成交量=10000)
        self.run_check()
        self.assertEqual(self.events, [])
        self.assertEqual(self.code, 0)
        self.assertEqual(self.issue[PRICE]["等級"], "A")

    def test_price_d_isolated_by_symbol_field_and_window(self):
        self.right[INDEX][1].update(收盤價=11, 成交量=10000)
        self.run_check()
        self.assertEqual(evaluate(self.voo, [PRICE], ISSUE, 1)["使用"], "暫停")
        self.assertEqual(evaluate(self.voo, [VOLUME], ISSUE, 1)["使用"], "允許")
        self.assertEqual(evaluate(self.voo, [PRICE], LAST, 20)["使用"], "允許")
        self.assertEqual(evaluate(self.nvda, [PRICE, VOLUME], LAST, 250)["使用"], "允許")
        self.assertIn("部分受限", self.report["日常批次"])

    def test_bad_volume_does_not_invalidate_price(self):
        self.left[INDEX][1]["成交量"] = None
        self.right[INDEX][1]["成交量"] = 0
        self.run_check()
        self.assertEqual(self.issue[PRICE]["等級"], "A")
        self.assertEqual(self.issue[VOLUME]["等級"], "D")
        self.assertEqual(self.code, 2)

    def test_single_source_c(self):
        self.left = Problem("無法取得")
        self.run_check()
        self.assertEqual(self.voo["來源"], YF)
        self.assertEqual(self.issue[PRICE]["等級"], "C")
        self.assertEqual(self.issue[VOLUME]["等級"], "C")
        self.assertEqual(evaluate(self.voo, [PRICE], LAST, 1)["使用"], "限制")

    def test_both_missing_d(self):
        self.left.pop(INDEX)
        self.right.pop(INDEX)
        self.run_check()
        self.assertEqual(self.issue[PRICE]["等級"], "D")
        self.assertEqual(self.issue[VOLUME]["等級"], "D")

    def test_duplicate_d(self):
        self.left += sample([ISSUE])
        self.run_check()
        self.assertEqual(self.issue[PRICE]["等級"], "D")
        self.assertEqual(self.q["指定日"][PRICE]["等級"], "A")

    def test_outside_d(self):
        self.left += sample(["2026-12-18"])
        self.run_check()
        self.assertEqual(self.issue[PRICE]["等級"], "D")
        self.assertEqual(self.nvda["資料品質"]["指定日"][PRICE]["等級"], "A")

    def test_split_not_authorized(self):
        self.right[-1][2]["當日分割"] = True
        self.run_check()
        self.assertEqual(self.issue[VOLUME]["等級"], "D")
        self.assertIn("分割", self.issue[PRICE]["原因"])

    def test_recurring_minor_differences_escalate(self):
        for n in [1, 10, 14]:
            self.right[INDEX + n][1]["成交量"] -= 1
        self.run_check()
        for n in [1, 10, 14]:
            self.assertEqual(self.q["逐日"][DAYS[INDEX + n]][VOLUME]["等級"], "C")

    def test_twse_and_institutional_conflicts(self):
        a = ASSETS[0]
        s = {"代號": a.code, "交易所": a.exchange, "指定日": LAST}
        self.c.bars.return_value = sample([LAST], volume=10000)
        bars = self.p.series(a, [LAST], {LAST: dict(self.right[INDEX][1], **REF)}, s)
        flows = {LAST: dict(外資=1, 投信=1, 自營商=1, 合計=3, **REF)}
        s["證交所法人"] = dict(外資=-1, 投信=1, 自營商=1, 合計=1, **REF)
        events = []
        q = assess(s, bars, flows, events)
        self.assertEqual(q["指定日"][PRICE]["等級"], "A")
        self.assertEqual(q["指定日"][VOLUME]["等級"], "B")
        self.assertEqual(q["指定日"][FLOW]["等級"], "C")
        self.assertEqual([e["欄位"] for e in events], [VOLUME, "外資", "合計"])
        self.assertEqual(events[1]["差異百分比"], "200.00000000")

        s["資料品質"] = q
        decision = evaluate(s, [VOLUME], LAST, 1, condition=lambda items: items[0][VOLUME] > 9990)
        self.assertEqual(decision["使用"], "限制")
        self.assertEqual(decision["逐來源結論"], {"FinMind": True, "TWSE": False})

    def test_fx_duplicate_cannot_be_hidden_by_older_date(self):
        self.run_check()
        self.c.fx_page.return_value = (
            [(d, {"每美元新台幣": 30, **REF}) for d in DAYS + [ISSUE]],
            None,
        )
        self.p.fx(LAST)
        self.assertEqual(export(self.root, self.p), 2)
        q = self.report["匯率"]["資料品質"]
        self.assertEqual(q["逐日"][ISSUE]["匯率"]["等級"], "D")
        self.assertEqual(self.nvda["資料品質"]["全期"][PRICE]["等級"], "A")

    def test_cache_does_not_inherit_verified_status(self):
        a = ASSETS[0]
        s = {"代號": a.code, "交易所": a.exchange, "指定日": LAST}
        self.c.bars.return_value = sample([LAST])
        official = {LAST: dict(sample([LAST])[0][1], **REF)}
        self.p.series(a, [LAST], official, s)
        self.c.bars.return_value = []
        rows = self.p.series(a, [LAST], official, s)
        q = assess(s, rows, {}, [])
        self.assertEqual(q["指定日"][PRICE]["等級"], "C")
        rows = self.p.series(a, [LAST], {}, s)
        self.assertNotIn("證交所原始檔", rows[LAST])
        self.assertNotEqual(rows[LAST]["資料驗證狀態"], "與證交所一致")

    def test_bad_last_volume_keeps_most_recent_price_usable(self):
        self.left[-1][1]["成交量"] = 0
        self.right[-1][1]["成交量"] = 0
        self.run_check()
        self.assertEqual(self.q["分析使用"]["指定日價格"]["使用"], "允許")
        self.assertEqual(self.q["分析使用"]["指定日成交量"]["使用"], "暫停")
        self.assertEqual(self.report["嚴格驗收"], "未通過")

    def test_append_only_idempotent_replay(self):
        self.run_check()
        db = self.root / "quality.sqlite3"
        save_conflicts(db, self.events)
        save_conflicts(db, self.events)
        with self.assertRaises(sqlite3.IntegrityError):
            save_conflicts(db, [dict(self.events[0], 處理狀態="RESOLVED")])
        save_conflicts(db, [dict(self.events[0], 記錄時間="2026-12-19")])
        save_conflicts(db, [])
        with closing(sqlite3.connect(db)) as c:
            self.assertEqual(
                c.execute(
                    "SELECT count(*),count(distinct conflict_id),min(status) FROM data_conflicts"
                ).fetchone(),
                (2, 1, "OPEN"),
            )

    def test_verify_rejects_changed_quality_or_ledger(self):
        self.run_check()
        db = self.root / "quality.sqlite3"
        save_conflicts(db, self.events)
        verify_quality(self.root, self.report, self.p.output, set())
        changed = deepcopy(self.report)
        changed["標的"][1]["資料品質"]["逐日"][ISSUE][VOLUME]["等級"] = "A"
        with self.assertRaises(Problem):
            verify_quality(self.root, changed, self.p.output, set())
        with closing(sqlite3.connect(db)) as c, c:
            c.execute("UPDATE data_conflicts SET status='RESOLVED'")
        with self.assertRaises(Problem):
            verify_quality(self.root, self.report, self.p.output, set())

    def test_offline_rebuild_checks_raw_and_rejects_simulated_import(self):
        self.right = sample(volume=10000)
        self.right[INDEX][1]["成交量"] -= 17
        self.run_check()
        raw = self.root / "raw"
        raw.mkdir()
        for asset, s in zip((NVDA, VOO), self.report["標的"]):
            daily = s["美股交叉驗證"]["逐日"]
            obj = reply(asset)
            for item in obj["values"]:
                item["volume"] = str(daily[item["datetime"]][TD][VOLUME])
            yahoo = {
                "meta": dict(
                    symbol=asset.code,
                    currency="USD",
                    exchangeTimezoneName="America/New_York",
                    exchangeName="NMS" if asset == NVDA else "PCX",
                    instrumentType="ETF" if asset.kind == "ETF" else "EQUITY",
                    dataGranularity="1d",
                ),
                "timestamp": [
                    int(datetime.fromisoformat(d + "T16:00:00+00:00").timestamp()) for d in DAYS
                ],
                "indicators": {
                    "quote": [
                        dict(
                            open=[9] * 250,
                            high=[13] * 250,
                            low=[8] * 250,
                            close=[10] * 250,
                            volume=[daily[d][YF][VOLUME] for d in DAYS],
                        )
                    ]
                },
            }
            for source, data in [(TD, obj), (YF, {"chart": {"result": [yahoo]}})]:
                body = json.dumps(data).encode()
                name = hashlib.sha256(body).hexdigest() + ".raw"
                (raw / name).write_bytes(body)
                for item in daily.values():
                    item[source]["原始檔"] = name
            del s["預期交易日"]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(rebuild(self.root, self.report), 2)
            (raw / name).write_bytes(b"{}")
            with self.assertRaisesRegex(Problem, "雜湊"):
                rebuild(self.root, self.report)
        folder = self.root / "us-checks" / "mock"
        folder.mkdir(parents=True)
        (folder / "品質報告.json").write_text(json.dumps(self.report), encoding="utf-8")
        with self.assertRaisesRegex(Problem, "實際美股報告"):
            review(self.root)
