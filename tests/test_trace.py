"""隔離舊版雙來源日線。行情數值均為虛構，時間關係依實機診斷重建。"""

import hashlib
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from analyst import accept, accept_report, adjustments, sessions, sources
from analyst import accept_replay as replay
from analyst import accept_trace as trace
from analyst.__main__ import export_indicators
from analyst.model import Problem
from analyst.pipeline import Pipeline, target_status
from analyst.report import quality_report
from analyst.sources import yahoo_rows
from analyst.store import Store
from analyst.twelve import decode
from analyst.us import TD, YF
from tests.test_us import DAYS, LAST, NVDA, VOO, reply

SHORT = {"收盤估值", "成交量變化率1"}
FIB = {f"斐波那契回撤{x}%" for x in ("23.6", "38.2", "50", "61.8", "78.6", "100")}
ALL = (
    SHORT
    | FIB
    | set(
        """MA5 MA20 MA60 MA120 MA200 RSI14 成交量MA5 成交量MA20 成交量MA60 相對成交量20
成交量變化率5 成交量變化率20 有效上漲波段 止跌訊號 EMA12 EMA26 MACD快慢線差 MACD訊號線 MACD柱狀值
布林通道20上軌 布林通道20中軌 布林通道20下軌""".split()
    )
)
WHEN = "2026-12-19T14:10:36.627395+00:00"
BATCH = "20261219T141036_627395Z"
TIMES = {
    "NVDA": (
        ("2026-12-18T15:57:06.781615Z", "2026-12-18T15:57:15Z"),
        ("2026-12-19T14:10:54.420155Z", "2026-12-18T21:00:01Z"),
    ),
    "VOO": (
        ("2026-12-18T15:57:07.327716Z", "2026-12-18T15:57:12Z"),
        ("2026-12-19T14:10:54.881073Z", "2026-12-18T21:00:00Z"),
    ),
}


def epoch(s):
    return int(datetime.fromisoformat(s).timestamp())


class Replay(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.root = Path(t.name).resolve()
        self.folder = self.root / "runs" / BATCH
        self.folder.mkdir(parents=True)
        self.raw = self.root / "raw"
        self.raw.mkdir()
        self.db = Store(self.root / "market.sqlite3")
        self.addCleanup(self.db.close)
        self.log = []

    def archive(self, source, code, obj, capture):
        body = json.dumps(obj).encode()
        name = hashlib.sha256(body).hexdigest() + ".raw"
        (self.raw / name).write_bytes(body)
        ref = dict(原始檔=name, 資料擷取時間=datetime.fromisoformat(capture).isoformat())
        self.log.append(dict(**ref, HTTP=200, 查詢=f"{source} {code} 合成日線"))
        return ref

    def pair(self, asset, days, recent, mode):
        code = asset.code
        capture, market = TIMES[code][recent]
        last = epoch(market)
        if not recent and (mode in ("normal", "td") or (mode == "one" and len(days) > 1)):
            last = epoch(capture)
        if recent and mode == "all":
            last = epoch(capture) + 2
        td = reply(asset, days)
        data = dict(open=[], high=[], low=[], close=[], volume=[])
        for d, x in zip(days, reversed(td["values"]), strict=True):
            values = dict(
                open=9,
                high=17 if asset == VOO and d == DAYS[-20] else 13,
                low=6 if asset == VOO and d == DAYS[-40] else 8,
                close=10 + DAYS.index(d) % 2,
                volume=5000000,
            )
            x.update({k: str(v) for k, v in values.items()})
            if mode == "td" and not recent:
                td["meta"]["is_final"] = False
                x["is_final"] = True
            if asset == VOO and d == "2026-10-13":
                values["volume"] -= 8298
            for k, v in values.items():
                data[k].append(v)
        chart = dict(
            meta=dict(
                symbol=code,
                currency="USD",
                exchangeTimezoneName=asset.zone,
                exchangeName="NMS" if asset == NVDA else "PCX",
                instrumentType="EQUITY" if asset == NVDA else "ETF",
                dataGranularity="1d",
                regularMarketTime=last,
            ),
            timestamp=[int(sessions.session(d)[0].timestamp()) for d in days],
            indicators={"quote": [data]},
        )
        if days == DAYS:
            self.assertEqual(chart["timestamp"][-1], epoch("2026-12-17T14:30:00Z"))
        a = self.archive(TD, code, td, capture)
        b = self.archive(YF, code, {"chart": {"result": [chart], "error": None}}, capture)
        return decode(asset, td, a), yahoo_rows(asset, chart, b)

    def run_case(self, mode):
        c = Mock(directory=self.raw, audit=[], td=True)
        pipe = Pipeline(c, self.db, datetime.fromisoformat(WHEN), refresh=True)
        r = self.report = pipe.report
        r.update(資料類型="隔離模擬含原始檔", 行情基礎版本="0.2.0-1", 行情修訂=[], 執行時間=WHEN)
        for asset in (NVDA, VOO):
            s = dict(
                代號=asset.code, 交易所=asset.exchange, 指定日=LAST, 市場時段="盤後", 預期筆數=250
            )
            r["標的"].append(s)
            left, right = [], []
            for ds in [DAYS[:-3], DAYS[-3:-2]] if mode == "one" else [DAYS]:
                a, b = self.pair(asset, ds, False, mode)
                left.extend(row for row in a if row[0] <= DAYS[-3])
                right.extend(row for row in b if row[0] <= DAYS[-3])
            a, b = self.pair(asset, DAYS[-2:], True, mode)
            c.bars.side_effect = [left + a, right + b]
            selected = pipe.series(asset, DAYS, {}, s)
            s["指定日結果"] = target_status(selected, LAST, "盤後")
        rows = pipe.output["日K"]
        adjustments.collect(pipe)
        r["公司行動"] = pipe.output["公司行動"]
        self.db.save_derived(WHEN, pipe.output)
        quality_report(r, pipe.output, root=self.root, db=self.db.db, defer_readiness=True)
        export_indicators(self.folder, r, self.db, rows)

        def snapshot():
            return json.dumps(r), {p: p.read_bytes() for p in self.raw.iterdir()}

        previous = snapshot()
        delta = replay.authorization_delta(
            self.db.db, r, rows, self.root, [], queries=trace.query_index([dict(查詢紀錄=self.log)])
        )
        self.assertEqual(snapshot(), previous)
        detail = delta["證據追蹤"]
        diffs = {(x["代號"], x["用途"]): x for x in delta["差異"]}
        refs = {(x["代號"], x["用途"]): x for x in detail["用途"]}
        expected = {(c, n) for c in TIMES for n in ALL}
        self.assertEqual(len(delta["差異"]), 60)
        self.assertEqual(set(diffs), expected)
        self.assertEqual(set(refs), expected)
        trace.review(delta, dict.fromkeys(expected, ("C", "限制")))
        for key in expected:
            code, name = key
            with self.subTest(mode=mode, code=code, name=name):
                old = ("A", "允許")
                if code == "NVDA" and name in FIB | {"止跌訊號"}:
                    old = ("A", "不適用")
                if code == "VOO" and name == "成交量MA60":
                    old = ("B", "限制")
                affected = mode == "all" or (mode != "normal" and name not in SHORT)
                now = ("D", "暫停") if affected else ("C", "限制")
                x = diffs[key]
                self.assertEqual((x["舊等級"], x["舊使用"]), old)
                self.assertEqual((x["新等級"], x["新使用"]), now)
                ref = refs[key]
                self.assertEqual((ref["等級"], ref["使用"]), now)
                reasons = {trace.MISSING}
                if affected:
                    reasons.add(trace.SESSION if mode == "td" else trace.MARKET)
                self.assertEqual(set(ref["原因碼"]), reasons)
                self.assertEqual(
                    {detail["異常"][i - 1]["原因碼"] for i in ref["證據編號"]}, reasons
                )
        self.assertEqual(detail["統計"][trace.MISSING]["引用日數"], 500)
        return delta

    def test_no_clock_issue(self):
        self.assertEqual(self.run_case("normal")["缺請求轉限制"], 60)

    def test_windows_old_response(self):
        delta = self.run_case("late")
        t = delta["證據追蹤"]
        self.assertEqual((delta["缺請求轉限制"], delta["其他差異"]), (4, 56))
        self.assertEqual(t["統計"][trace.MARKET], dict(原文數=2, 引用日數=496, 用途數=56))
        events = [e for e in t["異常"] if e["原因碼"] == trace.MARKET]
        self.assertEqual([x["市場減擷取微秒"] for x in events], [8218385, 4672284])
        for e in events:
            self.assertEqual(e["引用日期"], DAYS[:-2])
        self.assertEqual(
            t["基準對照"]["統計"], dict(收緊=56, 放寬=0, 不變=4, 新增=0, 消失=0, 未解釋=0)
        )

    def test_only_third_last(self):
        self.assertEqual(
            self.run_case("one")["證據追蹤"]["統計"][trace.MARKET],
            dict(原文數=2, 引用日數=2, 用途數=56),
        )

    def test_all_responses_late(self):
        self.assertEqual(
            self.run_case("all")["證據追蹤"]["統計"][trace.MARKET],
            dict(原文數=4, 引用日數=500, 用途數=60),
        )

    def test_td_flag_conflict(self):
        t = self.run_case("td")["證據追蹤"]
        self.assertNotIn(trace.MARKET, t["統計"])
        self.assertEqual(t["統計"][trace.SESSION], dict(原文數=2, 引用日數=496, 用途數=56))
        self.assertEqual(t["基準對照"]["統計"]["未解釋"], 56)
        self.assertEqual(t["複核"], "待人工複核")

    def test_previous_detail_same_run_reconstruction(self):
        d = self.run_case("late")
        current = dict(指定日=LAST, 批次=BATCH, 輸出摘要={"品質報告.json": "b" * 64})
        previous = dict(
            **current,
            報告格式=1,
            模式="離線",
            功能驗收="通過",
            環境=dict(未提交異動=False, Commit="a" * 40),
            技術指標=accept_report.technical(self.report),
            授權對照=dict(
                版本=d["版本"],
                比較項數=60,
                差異=[dict(x, 新等級="C", 新使用="限制") for x in d["差異"]],
            ),
        )
        saved = json.dumps(previous)
        states = trace.baseline(previous, current, self.report)
        self.assertEqual(len(states), 60)
        self.assertEqual(set(states.values()), {("C", "限制")})
        self.assertEqual(saved, json.dumps(previous))
        for wrong in [dict(批次="錯誤"), dict(輸出摘要={}), dict(指定日=DAYS[0])]:
            with self.assertRaises(Problem):
                trace.baseline(previous, current | wrong, self.report)
        previous["授權對照"]["差異"] *= 2
        with self.assertRaises(Problem):
            trace.baseline(previous, current, self.report)

    def test_capture_after_archive_and_cache(self):
        with patch.dict("os.environ", {}, clear=True):
            c = sources.Client(self.raw)
        self.addCleanup(c.session.close)
        steps = []

        def fetch(*args, **kwargs):
            self.assertFalse(list(self.raw.iterdir()))
            steps.append("回應")
            return Mock(status_code=200, content=b"{}", json=lambda: {})

        def clock():
            self.assertEqual(len(list(self.raw.iterdir())), 1)
            steps.append("歸檔後讀時鐘")
            return WHEN

        with (
            patch.object(c.session, "get", side_effect=fetch),
            patch.object(sources, "utc", side_effect=clock),
        ):
            args = ("Twelve Data NVDA 測試", "https://api.twelvedata.com/fixture")
            _, ref = c.get(*args)
            ref["資料擷取時間"] = "改動副本"
            _, cached = c.get(*args)
        self.assertEqual(cached["資料擷取時間"], WHEN)
        self.assertEqual(steps, ["回應", "歸檔後讀時鐘"])

    def test_hash_before_interpretation(self):
        ref = self.archive(YF, "NVDA", {}, WHEN)
        (self.raw / ref["原始檔"]).write_bytes(b"changed")
        issues, _ = trace.inspect_ref(
            YF, "NVDA", ref, LAST, lambda s, n: trace.read_bar_evidence(self.root, s, n), None
        )
        self.assertEqual(issues, {trace.MISSING, trace.HASH})

    def test_historical_query_ref(self):
        ref = self.archive(YF, "VOO", {}, TIMES["VOO"][0][0])
        old = "20261218T150000_000001Z"

        def write(n, t):
            path = self.root / "runs" / n / "品質報告.json"
            path.parent.mkdir(exist_ok=True)
            path.write_text(
                json.dumps(dict(資料類型="實際來源查詢", 執行時間=t, 查詢紀錄=self.log)),
                encoding="utf-8",
            )

        write(old, "2026-12-18T15:00:00.000001+00:00")
        write("20261220T150000_000001Z", "2026-12-20T15:00:00.000001+00:00")
        hashes = {}
        i = trace.query_index(replay.journals(self.root, BATCH, {}, hashes))
        self.assertEqual(len(hashes), 1)
        replay.unchanged(hashes)
        self.assertEqual(i[(YF, "VOO", ref["原始檔"])], {trace.instant(ref["資料擷取時間"])})

        def issues(code, r):
            return trace.inspect_ref(YF, code, r, LAST, lambda *_: (trace.INVALID, {}, {}), i)[0]

        self.assertNotIn(trace.PAIR, issues("VOO", ref))
        self.assertIn(trace.PAIR, issues("VOO", ref | dict(資料擷取時間=WHEN)))
        self.assertIn(trace.ABSENT, issues("NVDA", ref))
        self.assertIn(trace.ABSENT, issues("VOO", ref | dict(原始檔="a" * 64 + ".raw")))


class Evidence(unittest.TestCase):
    def flags(self, market, bar, cap, **extra):
        ref = dict(資料擷取時間=cap, 原始檔="a" * 64 + ".raw")
        return trace.inspect_ref(
            YF,
            "NVDA",
            ref,
            LAST,
            lambda *_: (
                None,
                dict(symbol="NVDA", regularMarketTime=epoch(market), **extra),
                {LAST: epoch(bar)},
            ),
            None,
        )[0]

    def test_actual_future_bar(self):
        self.assertEqual(
            self.flags("2026-12-17T14:00Z", "2026-12-17T14:30Z", "2026-12-17T14:29Z"),
            {trace.BAR, trace.MISSING, "BAR_NOT_FINAL"},
        )

    def test_both_future_and_session(self):
        f = self.flags(
            "2026-12-17T15:00Z", "2026-12-17T14:30Z", "2026-12-17T14:29Z", session="post"
        )
        self.assertEqual(
            f, {trace.BAR, trace.MARKET, trace.MISSING, trace.SESSION, "BAR_NOT_FINAL"}
        )

    def test_next_day_metadata_and_timezone(self):
        f = self.flags("2026-12-18T15:57:15Z", "2026-12-17T14:30Z", "2026-12-18T23:57:15+08:00")
        self.assertEqual(f, {trace.MISSING})

    def test_one_microsecond_not_waived(self):
        f = self.flags("2026-12-18T15:57:15Z", "2026-12-17T14:30Z", "2026-12-18T15:57:14.999999Z")
        self.assertEqual(f, {trace.MARKET, trace.MISSING})

    def test_action_and_unattributed_common_failures(self):
        def collect(ok):
            s = dict(
                代號="0050",
                交易所="TWSE",
                欄位驗證=dict(公司行動核實=ok, 逐日={LAST: dict(共同檢查=dict(等級="D"))}),
            )
            return trace.evidence(None, dict(標的=[s]), {}, None)[0]["原因碼"]

        self.assertEqual(collect(False), trace.ACTION)
        self.assertEqual(collect(True), trace.INVALID)

    def test_unknown_changes_require_review(self):
        records = [
            dict(
                代號="NVDA",
                用途=n,
                原因碼=[trace.MARKET, trace.MISSING],
                時間限制可追溯=False,
                等級="D",
                使用="暫停",
            )
            for n in ("MA5", "MA20", "MA60")
        ]
        states = {
            ("NVDA", "MA5"): ("C", "限制"),
            ("NVDA", "MA20"): ("D", "暫停"),
            ("NVDA", "MA120"): ("B", "限制"),
            ("NVDA", "MA200"): ("D", "暫停"),
        }
        records.append(dict(records[0], 用途="MA200", 等級="A", 使用="允許"))
        t = dict(用途=records, 統計={}, 其他證據異常用途數=0)
        d = dict(證據追蹤=t)
        trace.review(d)
        self.assertIn("待人工複核", t["複核"])
        trace.review(d, states)
        self.assertFalse(t["自動核准發布"])
        self.assertEqual(t["複核"], "待人工複核")
        self.assertEqual(
            t["基準對照"]["統計"], dict(收緊=1, 放寬=1, 不變=1, 新增=1, 消失=1, 未解釋=4)
        )
        with self.assertRaises(Problem):
            trace.compare(states, records + records)

    def test_baseline_must_be_explicit_and_local(self):
        for args in [["--fetch"], [], ["--run", BATCH, "--baseline", "../x"]]:
            with self.assertRaises(ValueError):
                accept.options(["--baseline", BATCH] + args)
        self.assertEqual(accept.options(["--run", BATCH, "--baseline", BATCH]).baseline, BATCH)

    def test_early_hash_failure_blocks_replay(self):
        with (
            patch.object(accept, "version", return_value={}),
            patch.object(accept, "preflight"),
            patch.object(accept, "inspect", side_effect=trace.RawMismatch("f" * 64 + ".raw")),
        ):
            r = accept.execute(accept.options([]))
        self.assertEqual(
            r["證據中止"], dict(原因碼=trace.HASH, 原文SHA256="f" * 64, 自動核准發布=False)
        )
        self.assertEqual(r["結束碼"]["驗收工具"], 1)
        self.assertNotIn("授權對照", r)

    def test_session_flag_and_clock_not_mutually_exclusive(self):
        issues = self.flags(
            "2026-12-18T15:57:15Z", "2026-12-17T14:30Z", "2026-12-18T15:57:06.781615Z", prepost=True
        )
        self.assertEqual(issues, {trace.MARKET, trace.MISSING, trace.SESSION})
        t = dict(
            用途=[
                dict(
                    代號="VOO",
                    用途="MA5",
                    等級="D",
                    使用="暫停",
                    原因碼=sorted(issues),
                    時間限制可追溯=True,
                )
            ],
            統計={},
            其他證據異常用途數=1,
        )
        trace.review(dict(證據追蹤=t), {("VOO", "MA5"): ("C", "限制")})
        self.assertEqual(t["基準對照"]["統計"]["未解釋"], 1)
        self.assertEqual(t["複核"], "待人工複核")
