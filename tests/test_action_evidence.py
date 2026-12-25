"""僅用暫存的虛構帳本及合成行情副本，從雜湊原文到估值與報告逐層驗證。"""

import csv
import hashlib
import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from analyst import accept
from analyst.adjustments import DIVIDEND, SPLIT, tw_events
from analyst.portfolio import __main__ as cli
from analyst.portfolio import database as db
from analyst.portfolio import exports, pricing, quotes
from analyst.store import Store
from tests.test_valuation import (
    BASE,
    BONUS,
    BUY,
    CASH,
    CAT,
    DAY,
    FOREIGN,
    LATER,
    NEXT,
    SELL,
    TW,
    US,
    market,
)

END = "2025-05-05"
BATCH = "20250506T000000_000001Z"
STAMP = "2025-05-06T00:00:00.000001+00:00"
SALE = replace(SELL, day=END, quantity="100")


class Evidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "runs" / BATCH
        self.folder.mkdir(parents=True)
        self.raw = self.root / "raw"
        self.raw.mkdir()
        self.book = db.Ledger(self.root, "simulation", catalog=CAT)
        self.book.create()
        self.book.initialize([BASE], DAY)
        self.book.post_many(CASH)

    def archive(self, obj):
        body = json.dumps(obj, ensure_ascii=False).encode() if not isinstance(obj, bytes) else obj
        name = hashlib.sha256(body).hexdigest() + ".raw"
        (self.raw / name).write_bytes(body)
        return {"原始檔": name, "資料擷取時間": STAMP}

    def write(self, name, obj):
        (self.folder / (name + ".json")).write_text(json.dumps(obj), encoding="utf-8")

    def fixture(
        self, *, rights=False, days=None, cache=False, invalid=None, empty_split=False, us=False
    ):
        # 仿照讀取介面的必要表頭。所有代號、文件與交易都在本測試建立和銷毀。
        code = TW.code
        days = days or [DAY, LATER, END]
        splits = [] if empty_split else [dict(stock_id="OTHER")]
        distributions = (
            [
                dict(
                    stock_id=code,
                    date=LATER,
                    stock_or_cache_dividend="權",
                    before_price=15,
                    after_price=12,
                    reference_price=12,
                )
            ]
            if rights
            else []
        )
        split = self.archive(dict(status=200, data=splits))
        div = self.archive(invalid if invalid is not None else dict(status=200, data=distributions))
        self.div_file = self.raw / div["原始檔"]
        self.split_file = self.raw / split["原始檔"]
        events = tw_events(code, days, {SPLIT: (splits, split), DIVIDEND: (distributions, div)})
        info = dict(
            狀態="限制",
            筆數=len(days),
            原始檔=[split["原始檔"], div["原始檔"]],
            事件查詢={SPLIT: split, DIVIDEND: div},
            生效日={e["生效日"]: e["類型"] for e in events},
        )
        bar = self.archive(
            dict(
                status=200,
                data=[
                    dict(
                        date=END, stock_id=code, open=12, max=12, min=11, close=12, Trading_Volume=7
                    )
                ],
            )
        )
        self.bar_file = self.raw / bar["原始檔"]
        peer = self.archive(
            dict(
                stat="OK",
                title="範例 " + code,
                fields=["日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數"],
                data=[["114/05/05", 12, 12, 11, 12, 7]],
            )
        )
        values = dict(開盤價=12, 最高價=12, 最低價=11, 收盤價=12, 成交量=7)
        bar.update(
            values,
            股票代號=code,
            交易日期=END,
            交易所="TWSE",
            幣別="TWD",
            市場時區=CAT[code].zone,
            行情時段="一般交易日K",
            資料來源="FinMind",
            價格調整方式=quotes.ADJUST["FinMind"],
        )
        peer.update(values)
        s = dict(
            代號=code,
            交易所="TWSE",
            指定日=END,
            預期交易日=days,
            首日=days[0],
            末日=END,
            預期筆數=len(days),
            調整行情=info,
            來源="FinMind",
            市場時段="已收盤",
            行情快取日=[],
            日期異常={},
            指定日結果=bar,
            證交所日K={END: peer},
            資料品質={
                "全期": {"價格": {}},
                "逐日": {END: {"價格": {"等級": "A", "原因": "虛構一致"}}},
            },
        )
        params = dict(data_id=code, start_date=days[0], end_date=END)
        queries = [
            split | dict(查詢=f"FinMind {SPLIT} {{}}", HTTP=200),
            div | dict(查詢=f"FinMind {DIVIDEND} {params}", HTTP=200),
        ]
        self.report = dict(
            測試用途="虛構測試",
            資料類型="實際來源查詢",
            執行時間=STAMP,
            品質規則版本=quotes.quality.VERSION,
            行情基礎版本="0.2.0-1",
            標的=[s],
            公司行動=events,
            衝突紀錄=[],
            查詢紀錄=[] if cache else queries,
        )
        if us:
            dates = [DAY, NEXT, LATER, END]
            result = dict(
                meta=dict(symbol=US.code, exchangeTimezoneName=CAT[US.code].zone),
                timestamp=[
                    int(datetime.fromisoformat(d + "T14:00:00+00:00").timestamp()) for d in dates
                ],
            )
            ref = self.archive(dict(chart=dict(error=None, result=[result])))
            self.us_file = self.raw / ref["原始檔"]
            self.report["標的"].append(
                dict(
                    代號=US.code,
                    交易所=CAT[US.code].exchange,
                    指定日=END,
                    預期交易日=dates,
                    首日=DAY,
                    末日=END,
                    預期筆數=len(dates),
                    來源=quotes.YF,
                    調整行情=dict(狀態="限制", 筆數=len(dates), 生效日={}),
                    美股交叉驗證={"逐日": {d: {quotes.YF: ref} for d in dates}},
                )
            )
        self.write("品質報告", self.report)
        self.write("公司行動", events)
        self.write("日K", [bar])
        with closing(Store(self.root / "market.sqlite3")) as store:
            store.save("K", code, "FinMind", {END: bar})
            store.save("核對", code, "TWSE", {END: peer})
            if cache:
                store.save("公司行動索引", "全部", SPLIT + "//", {"2025-05-06": split})
                store.save("公司行動索引", code, f"{DIVIDEND}/{days[0]}/{END}", {"2025-05-06": div})
            store.save_derived(
                STAMP,
                dict(
                    公司行動=events,
                    調整日K=[
                        dict(股票代號=item["代號"], 交易日期=d, 基準日=END, 基礎來源=item["來源"])
                        for item in self.report["標的"]
                        for d in item["預期交易日"]
                    ],
                ),
            )

    def load(self):
        with patch.object(quotes, "CATALOG", CAT):
            return quotes.load_market(self.root, BATCH, END)

    def check_blocked(self, m=None):
        r = pricing.calculate(self.book, [m or self.load()])
        row = r["持股"][TW.code]
        for k in (
            "原幣市值",
            "已實現損益",
            "未實現損益",
            "原幣含息損益",
            "台幣已實現價格損益",
            "台幣未實現價格損益",
            "台幣已實現匯兌損益",
            "台幣未實現匯兌損益",
            "累計含息成本報酬率",
        ):
            self.assertIsNone(row[k], k)
        self.assertEqual(row["原幣損益狀態"], "不完整")
        self.assertTrue(row["限制原因"])
        self.assertIn(TW.code, r["公司行動限制"])
        for k in ("原幣損益完整性", "台幣損益完整性", "估值完整性"):
            self.assertEqual(r[k], "不完整", k)
        self.assertIsNone(r["台幣資產總額"])
        self.assertIsNone(r["持股台幣含息損益"])
        self.assertIsNone(r["原幣彙總"]["TWD"]["已實現損益"])
        self.assertIsNone(r["原幣彙總"]["TWD"]["未實現損益"])
        self.assertIsNotNone(r["原幣彙總"]["TWD"]["現金"])
        return r

    def test_verified_empty(self):
        self.fixture()
        m = self.load()
        self.assertEqual(m.actions[TW.code], ())
        self.assertEqual(m.coverage[TW.code], DAY)
        self.assertEqual(pricing.calculate(self.book, [m])["台幣資產總額"], 1300)

    def test_cached_query(self):
        self.fixture(cache=True)
        self.assertEqual(self.load().actions[TW.code], ())

    def test_wrong_scope(self):
        self.fixture()
        self.report["查詢紀錄"][1]["查詢"] = "無關的虛構標的"
        self.write("品質報告", self.report)
        self.check_blocked()

    def test_full_receipt(self):
        self.fixture(rights=True)
        self.book.post_many([replace(BONUS, day=LATER), replace(SALE, quantity="125")])
        r = pricing.calculate(self.book, [self.load()])
        self.assertEqual(r["持股"][TW.code]["已實現損益"], 1497)
        self.assertEqual(r["台幣資產總額"], 2597)
        self.assertEqual(r["原幣損益完整性"], "完整")

    def test_missing_receipt(self):
        self.fixture(rights=True)
        self.book.post(SALE)
        r = self.check_blocked()
        self.assertIn("憑證", r["公司行動限制"][TW.code])

    def test_missing_raw_closed(self):
        self.fixture(rights=True)
        self.book.post(SALE)
        self.div_file.unlink()
        self.check_blocked()

    def test_corrupt_split_partial(self):
        self.fixture()
        self.book.post(SELL)
        self.split_file.write_bytes(b"broken")
        self.check_blocked()

    def test_changed_valid_json_multiple_sales(self):
        self.fixture(rights=True)
        self.book.post_many([SELL, replace(SALE, ref="final", quantity="75")])
        self.div_file.write_bytes(b'{"status":200,"data":[]}')
        self.check_blocked()

    def test_unreadable_even_with_valid_hash(self):
        self.fixture(invalid=b"\xff")
        self.check_blocked()

    def test_wrong_shape(self):
        self.fixture(invalid={"status": 200, "data": {}})
        self.check_blocked()

    def test_empty_global_split_list(self):
        self.fixture(empty_split=True)
        self.check_blocked()

    def test_coverage_starts_too_late(self):
        self.fixture(days=[LATER, END])
        self.book.post(SALE)
        self.assertIn("涵蓋期間不足", self.check_blocked()["公司行動限制"][TW.code])

    def test_database_coverage_gap(self):
        self.fixture()
        with closing(Store(self.root / "market.sqlite3")) as s, s.db:
            s.db.execute("DELETE FROM adjusted_bars WHERE day=?", (LATER,))
        self.check_blocked()

    def test_event_database_mismatch(self):
        self.fixture(rights=True)
        self.book.post(replace(BONUS, day=LATER))
        with closing(Store(self.root / "market.sqlite3")) as s, s.db:
            s.db.execute("DELETE FROM corporate_actions")
        self.check_blocked()

    def test_event_export_mismatch(self):
        self.fixture(rights=True)
        self.write("公司行動", [])
        self.book.post(replace(BONUS, day=LATER))
        self.check_blocked()

    def test_missing_price_only_after_sale(self):
        self.fixture()
        self.book.post(SALE)
        self.bar_file.unlink()
        m = self.load()
        self.assertIsNone(m.prices[TW.code].approved(END))
        r = pricing.calculate(self.book, [m])
        self.assertEqual(r["持股"][TW.code]["已實現損益"], 997)
        self.assertEqual(r["估值完整性"], "完整")

    def test_price_not_authorized_still_checks_rights(self):
        self.fixture(rights=True)
        self.report["標的"][0]["資料品質"]["逐日"][END]["價格"]["等級"] = "C"
        self.write("品質報告", self.report)
        self.book.post(SALE)
        m = self.load()
        self.assertEqual(m.prices[TW.code].grade, "C")
        self.assertIn("憑證", self.check_blocked(m)["公司行動限制"][TW.code])

    def test_reentry_cannot_erase_gap(self):
        self.fixture(days=[LATER, END])
        self.book.post_many([replace(SALE, day=NEXT), replace(BUY, day=LATER)])
        self.check_blocked()

    def test_flat_gap_is_unaffected(self):
        self.fixture(rights=True)
        self.book.post_many([replace(SALE, day=NEXT), replace(BUY, day=END)])
        r = pricing.calculate(self.book, [self.load()])
        self.assertEqual(r["持股"][TW.code]["已實現損益"], 997)
        self.assertEqual(r["持股"][TW.code]["未實現損益"], -203)

    def test_isolate_us_archive_failure(self):
        self.fixture(us=True)
        self.book.revise([BASE, FOREIGN], DAY, previous=1, reason="虛構雙標的")
        self.book.post(replace(SALE, currency="USD", code=US.code, quantity="5", fx="31"))
        self.assertEqual(self.load().actions[US.code], ())
        self.us_file.unlink()
        r = pricing.calculate(self.book, [self.load()])
        self.assertEqual(r["持股"][TW.code]["未實現損益"], 200)
        self.assertEqual(r["原幣彙總"]["TWD"]["原幣淨值"], 1300)
        self.assertIsNone(r["持股"][US.code]["已實現損益"])
        self.assertIsNone(r["台幣資產總額"])

    def test_us_truncated_series(self):
        self.fixture(us=True)
        obj = json.loads(self.us_file.read_bytes())
        obj["chart"]["result"][0]["timestamp"].pop()
        ref = self.archive(obj)
        for item in self.report["標的"][1]["美股交叉驗證"]["逐日"].values():
            item[quotes.YF] = ref
        self.write("品質報告", self.report)
        m = self.load()
        self.assertNotIn(US.code, m.coverage)
        self.assertIn(TW.code, m.coverage)

    def test_no_implicit_empty_evidence(self):
        self.book.post(SALE)
        self.check_blocked(replace(market(END), actions={}))
        self.check_blocked(replace(market(END), coverage={}))

    def test_middle_gap_blocks_period_only(self):
        self.book.post(SELL)
        r = pricing.calculate(
            self.book, [market(DAY), replace(market(LATER), coverage={}), market(END)]
        )
        self.assertEqual(r["估值完整性"], "完整")
        self.assertIsNone(r["期間績效"]["時間加權報酬率"])
        self.assertIsNone(r["期間績效"]["期間台幣損益"])
        self.assertIn(LATER, r["期間績效"]["限制原因"])

    def test_cli_snapshot_export_agree(self):
        self.fixture(rights=True)
        self.book.post(SALE)
        self.div_file.unlink()
        before = self.book.path.read_bytes()
        text = io.StringIO()
        with (
            patch.object(cli, "Ledger", return_value=self.book),
            patch.object(quotes, "CATALOG", CAT),
            redirect_stdout(text),
        ):
            code = cli.main(
                [
                    "value",
                    "--simulation",
                    "--date",
                    END,
                    "--run",
                    BATCH,
                    "--data-dir",
                    str(self.root),
                    "--save",
                ]
            )
        self.assertEqual(code, 0)
        self.assertIn("已實現損益 未核准或資料不足", text.getvalue())
        self.assertIn("估值完整性 不完整", text.getvalue())
        with closing(db.connect(self.book.private("valuations.sqlite3"))) as conn:
            snapshot = json.loads(conn.execute("SELECT details FROM daily_snapshots").fetchone()[0])
        self.assertIsNone(snapshot["持股"][TW.code]["已實現損益"])
        self.assertEqual(snapshot["台幣損益完整性"], "不完整")
        name = exports.export(self.book, [market(DAY), self.load()])
        exports.verify_export(self.book, name)
        d = self.book.private("exports") / name
        t = json.loads((d / exports.JSON).read_bytes())
        for k in ("估值完整性", "台幣損益完整性", "原幣損益完整性", "台幣資產總額"):
            self.assertEqual(t["組合總覽"][0][k], snapshot[k])
        self.assertIn("公司行動證據", (d / exports.MD).read_text(encoding="utf-8-sig"))
        with closing(db.connect(d / exports.SQL)) as conn:
            for table, key in (
                ("損益報告", "已實現損益"),
                ("損益報告", "未實現損益"),
                ("期間績效", "時間加權報酬率"),
                ("期間績效", "期間台幣損益"),
                ("持股總表", "原幣市值"),
                ("組合總覽", "台幣資產總額"),
            ):
                self.assertIsNone(t[table][0][key])
                self.assertIsNone(conn.execute(f'SELECT "{key}" FROM "{table}"').fetchone()[0])
                with (d / (table + ".csv")).open(encoding="utf-8-sig", newline="") as f:
                    self.assertEqual(next(csv.DictReader(f))[key], "")
        self.assertEqual(before, self.book.path.read_bytes())

    def test_prior_report_warning_and_replay_boundary(self):
        self.book.post(SALE)
        with patch("analyst.portfolio.valuation.VERSION", "0.4.0-3"):
            batch = exports.export(self.book, [market(END)])
        path = self.book.private("exports") / batch / exports.JSON
        old = path.read_bytes()
        out = io.StringIO()
        with patch.object(cli, "Ledger", return_value=self.book), redirect_stdout(out):
            self.assertEqual(cli.main(["verify-export", "--simulation", batch]), 0)
            self.assertEqual(cli.main(["balances", "--simulation"]), 0)
        self.assertIn("估值版本不同", out.getvalue())
        self.assertIn("未核對公司行動原文", out.getvalue())
        self.assertEqual(old, path.read_bytes())

    def test_missing_regression_count(self):
        stats = dict(
            通過=379,
            總數=379,
            持股資料庫通過=38,
            交易管理通過=56,
            資產估值通過=61,
            資產報告通過=32,
            失敗=0,
            錯誤=0,
            跳過=0,
            待查案例=[],
        )
        with (
            patch.object(
                accept,
                "command",
                side_effect=[Mock(returncode=0), Mock(returncode=0, stdout=json.dumps(stats))],
            ),
            self.assertRaises(accept.replay.Missing),
        ):
            accept.preflight({"結束碼": {}, "檢查": []})
