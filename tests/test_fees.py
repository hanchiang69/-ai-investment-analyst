"""完全虛構的驗算資料，所有設定與報告僅在測試暫存區。"""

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
from unittest.mock import patch

from analyst.portfolio import __main__ as cli
from analyst.portfolio import (
    database,
    exports,
    fee_report,
    fees,
    pricing,
    schema,
    statements,
)
from analyst.portfolio.opening import Invalid
from tests.test_native import CATALOG, EXTRA, LOTS, sample
from tests.test_valuation import BUY, CASH, DAY, LATER, SELL, TW, US


def component(rate="0", **kw):
    return (
        dict(
            來源="模擬文件",
            確認=True,
            費率=rate,
            每股="0",
            固定="0",
            最低="0",
            取位="四捨五入",
            位數=2,
            計收="委託",
        )
        | kw
    )


def schedule(unit="零股", kind="股票型ETF"):
    us = unit in ("整數股", "小數股")
    return dict(
        市場="NASDAQ" if us else "TWSE",
        幣別="USD" if us else "TWD",
        分類=kind,
        方向="賣出",
        性質="一般",
        單位=unit,
        起日=DAY,
        迄日=LATER,
        手續費=component(
            "0.002", 最低="1" if unit == "零股" else "5", 折扣="0.5", 順序="折後取位", 收取="直接"
        ),
        交易稅=component("0.001"),
        其他費用=[component(名目="附加費")],
    )


def settings():
    tw = dict(市場="TWSE", 幣別="TWD", 分類="股票型ETF", 每張股數="1000", 來源="模擬", 確認=True)
    us = dict(市場="NASDAQ", 幣別="USD", 分類="股票", 來源="模擬", 確認=True)
    return dict(
        格式="1",
        方案="測試甲",
        商品={TW.code: tw, US.code: us},
        規則=[schedule(), schedule("整股"), schedule("整數股", "股票"), schedule("小數股", "股票")],
    )


def sell(config, q="100", p="12", cost="1000", total=None, us=False, **kw):
    item = CATALOG[US.code if us else TW.code]
    params = dict(
        code=item.code,
        exchange=item.exchange,
        currency=item.currency,
        kind=item.kind,
        day=LATER,
        quantity=D(q),
        price=D(p),
        cost=D(cost) if cost else None,
        holding=D(total or q),
    )
    return fees.sale(config, **(params | kw))


class Calculator(unittest.TestCase):
    def setUp(self):
        self.c = settings()
        self.r = self.c["規則"][0]
        self.f = self.r["手續費"]

    def test_discount_and_amount(self):
        self.assertEqual(sell(self.c)["手續費"], D("1.20"))

    def test_minimum(self):
        self.assertEqual(sell(self.c, q="1")["手續費"], 1)
        self.assertEqual(sell(self.c, q="1000", p="2")["手續費"], 5)

    def test_separate_orders(self):
        r = sell(self.c, q="1050", p="2")
        self.assertEqual([x["股數"] for x in r["拆分"]], [1000, 50])
        self.assertEqual((r["手續費"], r["交易稅"], r["實收金額"]), (6, D("2.10"), D("2091.90")))

    def test_unit_missing(self):
        self.c["規則"].pop(0)
        r = sell(self.c, q="1050")
        self.assertIsNone(r["手續費"])
        self.assertEqual(r["拆分"][0]["手續費"], 12)
        self.assertIn("零股", r["限制"][0])

    def test_rounding_boundary(self):
        self.f.update(最低="0")
        with localcontext() as ctx:
            ctx.prec = 3
            for mode, want in (
                ("無條件捨去", "1.22"),
                ("無條件進位", "1.23"),
                ("四捨五入", "1.23"),
                ("五成雙", "1.22"),
            ):
                self.f["取位"] = mode
                self.assertEqual(sell(self.c, p="12.25")["手續費"], D(want))

    def test_round_before_discount(self):
        self.assertEqual(sell(self.c, p="12.24")["手續費"], D("1.22"))
        self.f["順序"] = "折前取位"
        self.assertEqual(sell(self.c, p="12.24")["手續費"], D("1.23"))

    def test_minimum_before_discount(self):
        self.f.update(順序="最低後折扣")
        self.assertEqual(sell(self.c, p="2")["手續費"], D("0.50"))

    def test_deferred(self):
        self.f.update(收取="事後退佣")
        self.assertEqual(sell(self.c)["手續費"], D("2.40"))

    def test_fills(self):
        f = {"零股": [D(30), D(70)]}
        self.assertEqual(sell(self.c, fills=f)["手續費"], D("1.20"))
        self.f["計收"] = "成交"
        self.assertEqual(sell(self.c, fills=f)["手續費"], 2)

    def test_bad_fills(self):
        for parts in ([D(1)], [D("99.9"), D("0.1")], []):
            self.assertIsNone(sell(self.c, fills={"零股": parts})["實收金額"])

    def test_product_tax(self):
        for kind, asset, rate, tax in (
            ("股票", "股票", "0.004", "4.8"),
            ("股票型ETF", "ETF", "0.001", "1.2"),
            ("債券型ETF", "ETF", "0", "0"),
            ("其他ETF", "ETF", "0.002", "2.4"),
        ):
            self.c["商品"][TW.code]["分類"] = self.r["分類"] = kind
            self.r["交易稅"]["費率"] = rate
            self.assertEqual(sell(self.c, kind=asset)["交易稅"], D(tax))

    def test_trade_nature(self):
        self.r["性質"] = "優惠試算"
        self.assertIsNone(sell(self.c)["實收金額"])
        self.assertEqual(sell(self.c, nature="優惠試算")["交易稅"], D("1.20"))

    def test_buy_distinct(self):
        params = dict(
            code=TW.code,
            exchange="TWSE",
            currency="TWD",
            kind="ETF",
            day=DAY,
            quantity=D(100),
            price=D(12),
            side="買入",
        )
        self.assertIsNone(fees.quote(self.c, **params)["手續費"])
        self.r["方向"] = "買入"
        self.assertEqual(fees.quote(self.c, **params)["手續費"], D("1.20"))
        self.assertIsNone(sell(self.c)["手續費"])

    def test_dates(self):
        for day in (DAY, LATER):
            self.assertIsNotNone(sell(self.c, day=day)["損益"])
        for day in ("2025-04-29", "2025-05-03"):
            self.assertIsNone(sell(self.c, day=day)["損益"])
        self.r["起日"] = "2025-02-29"
        self.assertIsNone(sell(self.c)["總費用"])

    def test_ambiguous(self):
        self.c["規則"].append(schedule())
        self.assertIsNone(sell(self.c)["損益"])

    def test_unknown_kind_or_market(self):
        for key, val in (
            ("分類", "未知"),
            ("分類", "股票"),
            ("市場", "NASDAQ"),
            ("幣別", "USD"),
            ("確認", False),
        ):
            c = settings()
            c["商品"][TW.code][key] = val
            self.assertIsNone(sell(c)["總費用"])

    def test_missing_commission_evidence(self):
        for key in self.f:
            c = settings()
            del c["規則"][0]["手續費"][key]
            r = sell(c)
            self.assertIsNone(r["手續費"], key)
            self.assertEqual(r["交易稅"], D("1.20"))
            self.assertIsNone(r["實收金額"])

    def test_unknown_tax_not_zero(self):
        for bad in (None, "未知", 0, 0.1, True, "NaN", "-1", "2"):
            self.r["交易稅"]["費率"] = bad
            self.assertIsNone(sell(self.c)["損益"])

    def test_explicit_zero(self):
        self.f.update(最低="0", 費率="0")
        self.r["交易稅"] = component()
        self.assertEqual(sell(self.c)["總費用"], 0)
        self.r["其他費用"] = []
        self.assertIsNone(sell(self.c)["總費用"])

    def test_us_mixed(self):
        r = self.c["規則"][2]
        r["手續費"].update(最低="0", 固定="1")
        r["其他費用"] = [component(名目="附費甲", 每股="0.03"), component("0.001", 名目="附費乙")]
        sale = sell(self.c, us=True)
        self.assertEqual((sale["手續費"], sale["其他費用"]), (D("2.20"), D("4.20")))
        r["其他費用"][1]["確認"] = False
        sale = sell(self.c, us=True)
        self.assertIsNone(sale["總費用"])
        self.assertEqual(sale["拆分"][0]["其他明細"]["附費甲"], 3)

    def test_fractional(self):
        self.c["規則"][3]["其他費用"] = [component(名目="附加", 每股="0.08")]
        r = sell(self.c, q="0.125", p="120", us=True)
        self.assertEqual((r["手續費"], r["其他費用"], r["總額"]), (5, D("0.01"), 15))
        self.assertIsNone(sell(self.c, q="0.125")["總費用"])

    def test_sale(self):
        r = sell(self.c)
        self.assertEqual(
            (r["實收金額"], r["損益"], r["報酬率"]), (D("1197.60"), D("197.60"), D("19.76"))
        )
        self.assertEqual(r["價格性質"], "假設價格")

    def test_zero_cost(self):
        r = sell(self.c, cost="0")
        self.assertEqual(r["損益"], r["實收金額"])
        self.assertIsNone(r["報酬率"])

    def test_unknown_cost(self):
        r = sell(self.c, cost=None)
        self.assertEqual(r["實收金額"], D("1197.60"))
        self.assertIsNone(r["損益"])
        self.assertIsNone(r["報酬率"])

    def test_partial_sale(self):
        r = sell(self.c, q="25", total="100")
        self.assertEqual((r["分攤成本"], r["損益"]), (250, D("48.70")))
        with self.assertRaises(Invalid):
            sell(self.c, q="101", total="100")

    def test_no_float_input(self):
        for price in (0.1, D("-5"), D(0), D("NaN")):
            with self.assertRaises(Invalid):
                sell(self.c, price=price)


class Reports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.book = database.Ledger(self.root, "simulation", catalog=CATALOG)
        self.book.create()
        self.book.initialize(LOTS, DAY)
        self.c = settings()
        self.path = self.root / "data" / "fees-simulation.local.json"

    def tables(self, m=None):
        return statements.build(self.book, [m or sample()], fee_config=self.c)

    def row(self, t, code=TW.code):
        return next(r for r in t["持股總表"] if r["代號"] == code)

    def test_authorization(self):
        m = sample()
        q = m.prices[TW.code]
        for quote in (replace(q, grade="B"), replace(q, day=DAY), replace(q, source="")):
            row = self.row(self.tables(replace(m, prices=m.prices | {TW.code: quote})))
            self.assertIsNone(row["預估賣出總額"])
            self.assertEqual(row["預估狀態"], "暫停")

    def test_actions_missing(self):
        m = sample()
        t = self.tables(replace(m, coverage={US.code: DAY}))
        self.assertEqual(self.row(t)["預估狀態"], "暫停")
        self.assertIsNone(self.row(t)["預估賣出損益"])
        self.assertEqual(self.row(t, US.code)["預估狀態"], "完整")

    def test_book_unchanged_and_no_double_buy_fee(self):
        self.book.post_many([BUY])
        before = self.book.path.read_bytes()
        t = self.tables()
        r = self.row(t)
        self.assertEqual(D(r["剩餘成本"]), 1803)
        self.assertEqual(D(r["預估賣出損益"]), D("-6.60"))
        self.assertEqual(self.book.path.read_bytes(), before)
        self.assertEqual(schema.VERSION, 3)

    def test_realized_and_performance(self):
        self.book.post_many(CASH + [SELL])
        markets = [sample(DAY), sample()]
        plain = statements.build(self.book, markets)
        new = statements.build(self.book, markets, fee_config=self.c)
        for table in ("交易明細", "現金分錄", "損益報告", "期間績效", "資產配置"):
            self.assertEqual(plain[table], new[table])
        self.assertEqual(self.row(new)["原幣市值"], "900")
        self.assertEqual(len(new["期間績效"]), 3)

    def test_partial_by_currency(self):
        t = self.tables()
        g = {r["幣別"]: r for r in t["幣別彙總"]}
        self.assertIsNone(g["TWD"]["預估賣出損益"])
        self.assertEqual(g["TWD"]["預估完成檔數"], "1")
        self.assertIn(EXTRA.code, g["TWD"]["未完成預估原因"])
        self.assertEqual(D(g["TWD"]["已完成預估損益小計"]), D("197.60"))
        self.assertEqual(D(g["USD"]["預估賣出損益"]), D("14.88"))
        self.assertEqual(D(g["USD"]["預估賣出報酬率"]), D("14.88"))

    def test_missing_us_rule(self):
        self.c["規則"][2].pop("手續費")
        t = self.tables()
        us = self.row(t, US.code)
        self.assertEqual(us["原幣市值"], "120")
        self.assertIsNone(us["預估賣出實收金額"])
        self.assertEqual(next(x for x in t["損益報告"] if x["代號"] == US.code)["未實現損益"], "20")
        self.assertEqual(self.row(t)["預估狀態"], "完整")

    def test_unknown_cost_complete_receipt_only(self):
        self.c["商品"][EXTRA.code] = self.c["商品"][TW.code]
        r = self.row(self.tables(), EXTRA.code)
        self.assertIsNotNone(r["預估賣出實收金額"])
        self.assertIsNone(r["預估賣出損益"])
        self.assertIn("成本", r["預估限制"])

    def test_config_change(self):
        self.path.write_text(json.dumps(self.c), encoding="utf-8-sig")
        batch = exports.export(
            self.book, [sample()], fee_config=fee_report.load(self.root, "simulation")
        )
        self.path.write_text("{}", encoding="utf-8")
        with (
            patch.object(fee_report, "load", side_effect=AssertionError),
            patch.object(self.book, "open", side_effect=AssertionError),
        ):
            exports.verify_export(self.book, batch)

    def test_invalid_local_setting(self):
        self.assertEqual(fee_report.load(self.root, "simulation"), fee_report.MISSING)
        for raw in ('{"x":1,"x":2}', json.dumps(self.c | {"多餘欄位": "不保留"}), "{"):
            self.path.write_text(raw, encoding="utf-8")
            self.assertEqual(fee_report.load(self.root, "simulation"), fee_report.INVALID)

    def test_recomputed_even_if_all_files_agree(self):
        t = self.tables()
        self.row(t)["預估賣出損益"] = "9999"
        folder = self.root / "reports"
        folder.mkdir()
        exports.write_files(folder, t)
        with self.assertRaisesRegex(Invalid, "重算"):
            exports.verify_files(folder, "simulation")

    def test_invalid_model(self):
        t = self.tables()
        t["組合總覽"][0]["費用模型"] = "其他"
        with self.assertRaises(Invalid):
            fee_report.verify(t)

    def test_machine_precision_and_checksums(self):
        batch = exports.export(self.book, [sample()], fee_config=self.c)
        folder = self.book.private("exports") / batch
        t = exports.read_json(folder / exports.JSON)
        self.assertEqual(t["組合總覽"][0]["報告格式"], fee_report.FORMAT)
        self.assertEqual(len(list(folder.iterdir())), 13)
        with closing(
            sqlite3.connect((folder / exports.SQL).as_uri() + "?mode=ro", uri=True)
        ) as conn:
            for table in fee_report.EXTRA:
                with (folder / (table + ".csv")).open(encoding="utf-8-sig", newline="") as f:
                    self.assertEqual(
                        list(csv.DictReader(f)),
                        [{k: v or "" for k, v in row.items()} for row in t[table]],
                    )
                self.assertEqual(
                    conn.execute(f'SELECT * FROM "{table}"').fetchall(),
                    [tuple(r.values()) for r in t[table]],
                )
        (folder / exports.MD).write_bytes(b"changed")
        with self.assertRaises(Invalid):
            exports.verify_export(self.book, batch)

    def test_old_format(self):
        batch = exports.export(self.book, [sample()])
        folder = self.book.private("exports") / batch
        self.assertEqual(
            exports.read_json(folder / exports.JSON)["組合總覽"][0]["報告格式"], "0.5.0-2"
        )
        exports.verify_export(self.book, batch)

    def test_cli(self):
        buf = io.StringIO()
        self.path.write_text(json.dumps(self.c), encoding="utf-8")
        with (
            patch.object(cli, "PROJECT", self.root),
            patch.object(cli, "Ledger", return_value=self.book),
            patch.object(pricing, "load_market", return_value=sample()),
            redirect_stdout(buf),
        ):
            for cmd in ("value", "export"):
                cli.dispatch([cmd, "--simulation", "--date", LATER, "--run", "demo", "--fees"])
        folder = next(self.book.private("exports").iterdir())
        md = (folder / exports.MD).read_text(encoding="utf-8-sig")
        for s in ("197.6", "19.76%", "14.88%", "測試甲", "剩餘成本", "預估賣出"):
            self.assertIn(s, buf.getvalue())
            self.assertIn(s, md)

    def test_unconfigured(self):
        self.c = fee_report.MISSING
        t = self.tables()
        self.assertEqual(self.row(t)["原幣市值"], "1200")
        self.assertIsNone(self.row(t)["預估賣出損益"])
        fee_report.verify(t)

    def test_zero_basis_display_and_no_double_income(self):
        book = database.Ledger(self.root / "demo", "simulation", catalog=CATALOG)
        book.create()
        book.initialize([TW], DAY)
        t = statements.build(book, [sample()], fee_config=settings())
        row = self.row(t)
        self.assertEqual(D(row["預估賣出損益"]), D("442.56"))
        self.assertEqual(fee_report.display(fee_report.RATE, row), "不適用")
        self.assertIsNone(row["預估賣出報酬率"])
        self.assertEqual(next(g for g in t["幣別彙總"] if g["幣別"] == "USD")["預估狀態"], "不適用")

    def test_template_is_inactive(self):
        template = Path(__file__).resolve().parents[1] / "docs" / "fees.example.json"
        self.path.write_bytes(template.read_bytes())
        self.c = fee_report.load(self.root, "simulation")
        self.assertIsInstance(self.c, dict)
        self.assertTrue(all(r["預估賣出損益"] is None for r in self.tables()["持股總表"]))

    def test_isolation_and_scope(self):
        unrelated = "不相關規則"
        self.c["規則"].append(schedule() | {"方向": "買入", "性質": unrelated})
        self.path.write_text(json.dumps(self.c), encoding="utf-8")
        self.assertEqual(fee_report.load(self.root, "real"), fee_report.MISSING)
        self.assertNotIn(unrelated, self.tables()["組合總覽"][0]["費率設定"])

    def test_expired_does_not_change_book(self):
        self.c["規則"][0]["迄日"] = DAY
        row = self.row(self.tables())
        self.assertIn("過期", row["預估限制"])
        self.assertIsNone(row["預估賣出損益"])
        self.assertEqual(D(row["原幣市值"]), 1200)
