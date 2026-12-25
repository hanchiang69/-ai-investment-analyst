"""原幣分母、期間證據、人讀顯示與雙版本報告。只用虛構帳本與隔離行情。"""

import csv
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path

from analyst import accept_replay
from analyst.portfolio import database, exports, pricing, quotes, schema, statements
from analyst.portfolio.opening import Invalid
from analyst.portfolio.presentation import number
from analyst.portfolio.valuation import Market, native_period, value
from tests import test_market_quality as bars
from tests.test_journal import FX
from tests.test_valuation import (
    BASE,
    CASH,
    CAT,
    DAY,
    DIV,
    FOREIGN,
    LATER,
    NEXT,
    SELL,
    TW,
    US,
    cash,
    evaluate,
    event,
    market,
    quote,
)

EXTRA = replace(BASE, code="00MOCK", quantity="40", avg_cost=None)
CATALOG = CAT | {EXTRA.code: replace(CAT[TW.code], code=EXTRA.code)}
LOTS = [BASE, EXTRA, replace(FOREIGN, fx=None)]


def sample(day=LATER, grade="A", fx=None):
    m = market(day)
    return replace(
        m,
        prices=m.prices | {EXTRA.code: quote(20, day, grade)},
        actions=m.actions | {EXTRA.code: ()},
        coverage=m.coverage | {EXTRA.code: DAY},
        fx=fx,
    )


def held(m=None, entries=()):
    return value(DAY, LOTS, entries, CATALOG, m or sample())


def performance(currency, entries=CASH, start=None, end=None):
    points = [
        evaluate([BASE, FOREIGN], entries, m)
        for m in (
            start or replace(market(DAY, tw="9", us="20"), fx=None),
            end or replace(market(), fx=None),
        )
    ]
    return native_period(points, entries, currency)


class Allocation(unittest.TestCase):
    def test_unknown_cash_full_stock_weights(self):
        r = held()
        g = r["原幣彙總"]["TWD"]
        self.assertEqual(
            (g["持股市值"], g["純持股配置狀態"], g["現金狀態"]), (2000, "完整", "未知")
        )
        self.assertIsNone(g["原幣淨值"])
        self.assertEqual([r["持股"][x.code]["純持股百分點"] for x in LOTS], [60, 40, 100])
        self.assertTrue(all(x["完整配置百分點"] is None for x in r["持股"].values()))

    def test_unknown_cost(self):
        r = held(entries=CASH)
        g = r["原幣彙總"]["TWD"]
        self.assertIsNone(g["剩餘成本"])
        self.assertIsNone(g["未實現損益"])
        self.assertEqual(g["原幣淨值"], 2100)
        self.assertEqual(r["持股"][EXTRA.code]["純持股百分點"], 40)

    def test_us_c_or_no_fx(self):
        for fx in (None, quote(32, level="C")):
            r = held(sample(fx=fx), CASH)
            g = r["原幣彙總"]["USD"]
            self.assertEqual(
                (g["現金"], g["持股市值"], g["原幣淨值"], g["未實現損益"]), (0, 120, 120, 20)
            )
            self.assertIsNone(r["台幣資產總額"])
            self.assertEqual(r["持股"][US.code]["完整配置百分點"], 100)

    def test_subset_is_not_full(self):
        for grade in "BCD":
            r = held(sample(grade=grade), CASH)
            g = r["原幣彙總"]["TWD"]
            self.assertEqual((g["持股檔數"], g["納入檔數"], g["僅核准部位分母"]), (2, 1, 1200))
            self.assertEqual((g["純持股配置狀態"], g["核准部位配置狀態"]), ("不完整", "僅核准部位"))
            self.assertIsNone(g["原幣淨值"])
            self.assertIn(EXTRA.code, g["未納入原因"][0])
            self.assertIsNone(r["持股"][TW.code]["純持股百分點"])
            self.assertEqual(r["持股"][TW.code]["核准部位百分點"], 100)
            self.assertIsNone(r["持股"][EXTRA.code]["核准部位百分點"])
            self.assertEqual(r["持股"][US.code]["純持股百分點"], 100)

    def test_action_barrier(self):
        r = held(replace(sample(), coverage={TW.code: DAY, US.code: DAY}), CASH)
        x = r["持股"][EXTRA.code]
        self.assertEqual(x["估值授權"], "暫停")
        self.assertIn("公司行動", x["未納入原因"])
        self.assertIsNone(x["原幣市值"])
        self.assertEqual(r["持股"][TW.code]["核准部位百分點"], 100)

    def test_no_authorized(self):
        r = held(replace(sample(), prices={}), CASH)
        for g in r["原幣彙總"].values():
            self.assertEqual(g["核准部位配置狀態"], "無核准部位")
            self.assertIsNone(g["僅核准部位分母"])

    def test_empty_bucket(self):
        r = evaluate(entries=CASH)
        usd = r["原幣彙總"]["USD"]
        self.assertEqual((usd["持股檔數"], usd["持股市值"], usd["原幣淨值"]), (0, 0, 0))
        self.assertEqual((usd["純持股配置狀態"], usd["完整配置狀態"]), ("不適用", "不適用"))
        self.assertIsNone(usd["原幣內比例"]["現金"])

    def test_zero_cost(self):
        r = evaluate([TW])
        g = r["原幣彙總"]["TWD"]
        self.assertEqual(g["未實現損益"], 444)
        self.assertEqual(g["成本報酬狀態"], "不適用")
        self.assertEqual(r["持股"][TW.code]["純持股百分點"], 100)

    def test_zero_quote_not_authorized(self):
        r = evaluate(m=market(tw="0"))
        self.assertIsNone(r["持股"][TW.code]["純持股百分點"])
        self.assertEqual(r["持股"][TW.code]["估值授權"], "未核准")

    def test_sold_all(self):
        r = evaluate(entries=[cash("0"), replace(SELL, quantity="100")])
        g = r["原幣彙總"]["TWD"]
        self.assertEqual((g["持股檔數"], g["持股市值"], g["已實現損益"]), (0, 0, 997))
        self.assertEqual(g["原幣內比例"]["現金"], 100)
        self.assertIsNone(r["持股"][TW.code]["純持股百分點"])

    def test_partial_fees_and_no_double_count(self):
        r = evaluate(entries=[*CASH, replace(DIV, fee=None, net="25"), SELL])
        g = r["原幣彙總"]["TWD"]
        self.assertEqual((g["已知費用"], g["費用狀態"], g["已知稅金"]), (1, "部分已知", 6))
        self.assertIsNone(g["已登錄費用"])
        self.assertEqual((g["已記錄現金股利"], g["已實現損益"], g["現金"]), (25, 247, 622))

    def test_unrecorded_is_not_zero(self):
        g = evaluate()["原幣彙總"]["TWD"]
        self.assertEqual(g["股利紀錄"], "未記錄")
        self.assertIsNone(g["已記錄現金股利"])
        self.assertIsNone(g["已知費用"])
        recorded = evaluate(entries=[replace(DIV, amount="5")])["原幣彙總"]["TWD"]
        self.assertEqual((recorded["股利紀錄"], recorded["已記錄現金股利"]), ("已記錄", 0))

    def test_multiple_approved_parts_use_only_their_own_value(self):
        other = replace(BASE, code="FUND", quantity="10")
        catalog = CATALOG | {other.code: replace(CAT[TW.code], code=other.code)}
        m = sample(grade="C")
        m = replace(
            m,
            prices=m.prices | {other.code: quote(40)},
            coverage=m.coverage | {other.code: DAY},
            actions=m.actions | {other.code: ()},
        )
        r = value(DAY, [*LOTS, other], [], catalog, m)
        g = r["原幣彙總"]["TWD"]
        self.assertEqual((g["持股檔數"], g["納入檔數"], g["僅核准部位分母"]), (3, 2, 1600))
        self.assertEqual([r["持股"][k]["核准部位百分點"] for k in (TW.code, other.code)], [75, 25])
        self.assertIsNone(g["持股市值"])

    def test_closed_requires_evidence(self):
        r = evaluate(entries=[replace(SELL, quantity="100")], m=replace(market(), coverage={}))
        self.assertEqual(r["原幣彙總"]["TWD"]["純持股配置狀態"], "暫停")
        self.assertIsNone(r["原幣彙總"]["TWD"]["已實現損益"])


class Performance(unittest.TestCase):
    def test_independent_twr_without_fx(self):
        for c, profit, rate in (("TWD", 300, 30), ("USD", 20, 20)):
            p = performance(c)
            self.assertEqual((p["原幣期間損益"], p["原幣時間加權報酬率"]), (profit, rate))
            self.assertEqual(p["期間股利紀錄"], "未記錄")

    def test_deposit_in_other_currency(self):
        entries = [*CASH, event("存入", amount="40", currency="USD")]
        self.assertEqual(performance("TWD", entries)["原幣時間加權報酬率"], 30)
        p = performance("USD", entries)
        self.assertEqual((p["原幣期間損益"], p["外部原幣淨流入"]), (20, 40))
        self.assertIsNone(p["原幣時間加權報酬率"])

    def test_withdrawal_and_net_zero_still_require_segments(self):
        entries = [*CASH, event("提領", amount="50")]
        self.assertEqual(performance("TWD", entries)["原幣期間損益"], 300)
        entries.append(event("存入", 2, amount="50"))
        p = performance("TWD", entries)
        self.assertEqual(p["外部原幣淨流入"], 0)
        self.assertIsNone(p["原幣時間加權報酬率"])

    def test_missing_opening_and_close(self):
        for args in (
            dict(start=replace(market(DAY), prices={})),
            dict(end=replace(market(), prices={})),
            dict(entries=[]),
        ):
            p = performance("USD", **args)
            self.assertIsNone(p["原幣時間加權報酬率"])
            self.assertIsNone(p["原幣期間損益"])

    def test_company_issue_localized(self):
        end = replace(market(), coverage={US.code: DAY})
        self.assertEqual(performance("USD", end=end)["原幣期間損益"], 20)
        self.assertIsNone(performance("TWD", end=end)["原幣期間損益"])

    def test_unrecorded_dividend(self):
        end = replace(market(), actions={TW.code: ((NEXT, "息"),), US.code: ()})
        p = performance("TWD", end=end)
        self.assertIsNone(p["原幣時間加權報酬率"])
        self.assertIn("股利", p["原幣績效限制"])
        self.assertEqual(performance("TWD", [*CASH, DIV], end=end)["原幣期間損益"], 325)

    def test_fx_is_not_performance(self):
        for c in ("TWD", "USD"):
            p = performance(c, [cash("600"), CASH[1], FX])
            self.assertIn("換匯", p["原幣績效限制"])
            self.assertIsNone(p["原幣期間損益"])

    def test_segmented(self):
        points = [
            evaluate([FOREIGN], CASH, market(d, us=px))
            for d, px in [(DAY, "16"), (NEXT, "20"), (LATER, "24")]
        ]
        self.assertEqual(native_period(points, CASH, "USD")["原幣時間加權報酬率"], 50)
        with self.assertRaises(Invalid):
            native_period(points[::-1], CASH, "USD")

    def test_zero_starting_nav(self):
        points = [evaluate([BASE], CASH, m) for m in (market(DAY), market())]
        period = native_period(points, CASH, "USD")
        self.assertIsNone(period["原幣時間加權報酬率"])
        self.assertEqual(period["原幣期間損益"], 0)

    def test_two_ex_dates_one_record_does_not_clear_both(self):
        end = replace(market(), actions={TW.code: ((NEXT, "息"), (LATER, "息")), US.code: ()})
        p = performance("TWD", [*CASH, replace(DIV, day=LATER)], end=end)
        self.assertIsNone(p["原幣時間加權報酬率"])
        self.assertIn("股利", p["原幣績效限制"])


class Presentation(unittest.TestCase):
    def test_currency(self):
        self.assertEqual(number("10000.5"), "10,000.5")
        self.assertEqual(number("10000.5", "USD"), "10,000.50")
        self.assertEqual(number("0", "USD"), "0.00")
        self.assertEqual(number("-1000.125"), "約 -1,000.13")

    def test_prices_quantities_and_costs(self):
        self.assertEqual(number("0.00123", kind="股數"), "0.00123")
        self.assertEqual(number("103.000091", kind="股價"), "103.000091")
        self.assertEqual(number("12.345678", kind="平均成本"), "約 12.3457")
        self.assertEqual(number("0.00000001", kind="平均成本"), "0.00000001")

    def test_tiny_not_zero(self):
        with localcontext() as ctx:
            ctx.prec = 5
            for kind in ("金額", "百分比"):
                for x in ("0.0000001", "-0.0000001"):
                    self.assertIn("<", number(x, kind=kind))
                    self.assertNotEqual(number(x, kind=kind), number(0, kind=kind))
            self.assertEqual(number("28.995", kind="百分比"), "約 29.00%")


class Reports(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.book = database.Ledger(Path(t.name).resolve(), "simulation", catalog=CATALOG)
        self.book.create()
        self.book.initialize(LOTS, DAY)

    def test_cli_md_and_machine(self):
        self.book.post_many(CASH)
        markets = [sample(DAY), sample()]
        result = pricing.calculate(self.book, markets)
        buf = io.StringIO()
        with redirect_stdout(buf):
            pricing.show(result)
        folder = self.book.private("exports") / exports.export(self.book, markets)
        exports.verify_export(self.book, folder.name)
        md = (folder / exports.MD).read_text(encoding="utf-8-sig")
        for text in ("60.00%", "40.00%", "120.00", "100.00%", "57.14%", "未記錄"):
            self.assertIn(text, md)
            self.assertIn(text, buf.getvalue())
        tables = exports.read_json(folder / exports.JSON)
        self.assertEqual(tables["組合總覽"][0]["報告格式"], "0.5.0-2")
        self.assertEqual(len(tables["期間績效"]), 3)
        self.assertEqual(len(list(folder.iterdir())), 13)
        self.assertEqual(schema.VERSION, 3)
        with closing(sqlite3.connect((folder / exports.SQL).as_uri() + "?mode=ro", uri=True)) as db:
            for table in ("幣別彙總", "持股總表", "期間績效"):
                with (folder / (table + ".csv")).open(encoding="utf-8-sig", newline="") as f:
                    self.assertEqual(
                        list(csv.DictReader(f)),
                        [{k: v or "" for k, v in row.items()} for row in tables[table]],
                    )
                self.assertEqual(
                    db.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall(),
                    [tuple(row.values()) for row in tables[table]],
                )
        holding = next(x for x in tables["持股總表"] if x["代號"] == TW.code)
        self.assertEqual(D(holding["完整配置百分點"]), result["持股"][TW.code]["完整配置百分點"])
        self.assertGreater(len(holding["完整配置百分點"]), 30)

    def test_subset_summary(self):
        t = statements.build(self.book, [sample(grade="B")])
        md = statements.markdown(t)
        self.assertIn("僅核准部位", md)
        self.assertIn("未核准", md)
        self.assertIn(EXTRA.code + " 缺當日核准收盤價", md)
        self.assertIn("1,200", md)

    def test_legacy_read_only(self):
        t = statements.build(self.book, [sample(DAY), sample()])
        old = {
            k: [{col: r[col] for col in cols} for r in t[k]]
            for k, cols in statements.LEGACY_COLUMNS.items()
        }
        old["期間績效"] = old["期間績效"][:1]
        old["組合總覽"][0]["報告格式"] = statements.LEGACY
        folder = self.book.directory / "legacy"
        folder.mkdir()
        exports.write_files(folder, old)
        before = {f: exports.digest(f) for f in folder.iterdir()}
        exports.verify_files(folder, "simulation")
        self.assertEqual(before, {f: exports.digest(f) for f in folder.iterdir()})
        self.assertNotIn("原幣配置範圍", statements.markdown(old))

    def test_reject_unknown_format(self):
        t = statements.build(self.book, [sample()])
        t["組合總覽"][0]["報告格式"] = "錯誤版本"
        with self.assertRaises(Invalid):
            statements.markdown(t)

    def test_snapshot_revisions(self):
        first = pricing.calculate(self.book, [sample()])
        self.assertEqual(pricing.save(self.book, first), 1)
        second = pricing.calculate(self.book, [sample(grade="C")])
        self.assertEqual(pricing.save(self.book, second), 2)
        with closing(database.connect(self.book.private("valuations.sqlite3"))) as c:
            a, b = [
                json.loads(x[0])["持股"][TW.code]
                for x in c.execute("SELECT details FROM daily_snapshots ORDER BY revision")
            ]
        self.assertEqual(a["純持股百分點"], "60")
        self.assertIsNone(b["純持股百分點"])
        self.assertEqual(b["核准部位百分點"], "100")

    def test_allocation_tamper_rejected_even_with_new_manifest(self):
        folder = self.book.private("exports") / exports.export(self.book, [sample()])
        path = folder / "持股總表.csv"
        raw = path.read_bytes()
        self.assertIn(b'"60"', raw)
        path.write_bytes(raw.replace(b'"60"', b'"61"'))
        manifest = folder / exports.MANIFEST
        data = exports.read_json(manifest)
        data[path.name] = exports.digest(path)
        manifest.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaisesRegex(Invalid, "CSV"):
            exports.verify_export(self.book, folder.name)


class Authorizations(unittest.TestCase):
    def fixture(self, **kw):
        b = bars.Bars()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.batch(**kw)
        return b

    def test_close_drives_native(self):
        for changes, expected in (
            (dict(open=100.01, volume=10012), D("52")),
            (dict(close=104.01), None),
        ):
            b = self.fixture(changes={-1: changes})
            day = bars.LAST
            prices = quotes.price(
                b.root, b.db.db, b.report, b.rows, b.asset, day, b.pipe.output["公司行動"]
            )
            actions, start = quotes.actions(b.root, b.db.db, b.report, [], b.asset, day)
            c = b.asset.code
            m = Market(day, "虛構", {c: prices}, None, {c: actions}, {c: start})
            r = value(
                start, [replace(FOREIGN, code=c, quantity="0.5", fx=None)], [], {c: b.asset}, m
            )
            self.assertEqual(r["原幣彙總"]["USD"]["持股市值"], expected)
            self.assertEqual(r["持股"][c]["純持股百分點"], 100 if expected else None)

    def test_missing_request_all_uses_accounted(self):
        b = self.fixture(contract=False, modern=False)
        r = accept_replay.authorization_delta(b.db.db, b.report, b.rows, b.root, [])
        self.assertEqual((r["缺請求轉限制"], r["其他差異"]), (30, 0))
        self.assertEqual({x["用途"] for x in r["差異"]}, {"收盤估值", *b.items})
