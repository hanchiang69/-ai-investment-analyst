"""交易重播只使用虛構標的及獨立暫存帳本。"""

import csv
import io
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import astuple, replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

from analyst.portfolio import __main__ as cli
from analyst.portfolio import database as db
from analyst.portfolio.commands import HEADER, read_entries
from analyst.portfolio.engine import Entry
from analyst.portfolio.journal import active
from analyst.portfolio.opening import Invalid
from tests.test_portfolio import CAT, DAY, TW, US

BASE = replace(TW, quantity="100", avg_cost="10", source="買入")
NEXT = "2025-05-01"
LATER = "2025-05-02"


def event(kind, order=1, *, day=NEXT, currency="TWD", ref=None, **kw):
    return Entry(ref or f"e{order}", day, order, kind, currency, **kw)


def stock(kind, order=1, **kw):
    return event(kind, order, code=TW.code, **kw)


def cash(n):
    return event("期初現金", 99, day=DAY, amount=n)


BUY = stock("買入", quantity="50", price="16", fee="2", tax="1")
SELL = stock("賣出", 2, quantity="25", price="20", fee="1", tax="2")
BONUS = stock("股票股利", quantity="25")
RIGHT = stock("現金增資", quantity="17", price="11", fee="3")
DIV = stock("現金股利", amount="30", tax="4", fee="1")
FX = event("換匯", amount="300", received="9.5", fee="4")


class Book(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.l = db.Ledger(self.root, "simulation", catalog=CAT)
        self.l.create()
        self.l.initialize([BASE], DAY)

    def change(self, *lots, day=DAY):
        return self.l.revise(lots, day, previous=1, reason="模擬核對")

    def pos(self):
        return self.l.balances().positions[TW.code]

    def query(self, sql):
        with self.l.open() as conn:
            return conn.execute(sql).fetchall()

    def reject(self, *entries):
        before = self.l.journal()
        with self.assertRaises(Invalid):
            self.l.post_many(entries)
        self.assertEqual(self.l.journal(), before)


class Cost(Book):
    def test_weighted_buys(self):
        self.l.post_many([BUY, stock("買入", 2, quantity="15", price="12", fee="1", tax="0")])
        self.assertEqual(self.pos().cost, 1984)
        self.assertEqual(self.pos().quantity, 165)
        self.assertEqual(round(self.pos().average, 8), D("12.02424242"))

    def test_partial_sale(self):
        self.l.post_many([cash("3000"), BUY, SELL])
        p = self.pos()
        self.assertEqual(
            (p.quantity, p.cost, p.average, p.realized),
            (125, D("1502.50"), D("12.02"), D("196.50")),
        )
        self.assertEqual(self.l.balances().cash["TWD"], 2694)

    def test_close(self):
        self.l.post_many(
            [
                cash("3000"),
                BUY,
                SELL,
                stock("賣出", 3, quantity="125", price="12", fee="0", tax="0"),
            ]
        )
        p = self.pos()
        self.assertEqual((p.quantity, p.cost, p.average, p.realized), (0, 0, None, 194))
        self.assertEqual(self.l.balances().cash["TWD"], 4194)

    def test_full_sale_absorbs_rounding(self):
        self.change(replace(BASE, quantity="1", avg_cost="1"))
        self.l.post_many(
            [
                replace(BONUS, quantity="2"),
                replace(SELL, quantity="1", price="5"),
                stock("賣出", 3, quantity="2", price="5", fee="0", tax="0"),
            ]
        )
        self.assertEqual((self.pos().cost, self.pos().realized), (0, 11))

    def test_zero_and_purchase(self):
        self.change(TW)
        self.l.post(BUY)
        self.assertEqual((self.pos().quantity, self.pos().cost), (87, 803))

    def test_sell_zero_basis(self):
        self.change(TW)
        self.l.post(SELL)
        self.assertEqual((self.pos().realized, self.pos().status), (497, "零成本"))

    def test_oversell_atomic(self):
        self.reject(BUY, replace(SELL, quantity="151"))
        self.assertEqual(self.query("SELECT * FROM trades"), [])

    def test_partial_cost_unknown(self):
        self.change(replace(TW, lot="one"), replace(TW, avg_cost=None, lot="two"))
        self.l.post_many([BUY, SELL])
        self.assertEqual(self.pos().status, "成本不完整")
        self.assertIsNone(self.pos().cost)
        self.assertIsNone(self.pos().realized)

    def test_close_unknown_then_reopen(self):
        self.change(replace(TW, avg_cost=None))
        self.l.post_many([replace(SELL, quantity=TW.quantity), replace(BUY, order=3)])
        self.assertEqual(self.pos().cost, 803)
        self.assertIsNone(self.pos().realized)

    def test_net_unconfirmed_fees(self):
        self.l.post_many([cash("900"), replace(BUY, fee=None, tax=None, net="809")])
        self.assertEqual(self.pos().cost, 1809)
        self.assertEqual(self.l.balances().cash["TWD"], 91)
        self.assertEqual(self.query("SELECT fee,tax FROM trades"), [(None, None)])
        self.assertIsNone(self.l.journal()[1].entry.fx)

    def test_no_net_incomplete_fees(self):
        self.l.post_many([cash("900"), replace(BUY, fee=None)])
        self.assertIsNone(self.pos().average)
        self.assertIsNone(self.l.balances().cash["TWD"])
        self.assertEqual(
            self.query("SELECT amount FROM cash_movements WHERE kind='買入'"), [(None,)]
        )

    def test_sell_unknown_proceeds(self):
        self.l.post(replace(SELL, tax=None))
        self.assertIsNone(self.pos().realized)
        self.assertEqual(self.pos().cost, 750)

    def test_conflicting_receipt(self):
        for x in (
            replace(BUY, net="804"),
            replace(SELL, net="500"),
            replace(RIGHT, net="188"),
            replace(DIV, net="26"),
            replace(FX, net="303"),
        ):
            self.reject(x)

    def test_impossible_partial_receipt(self):
        for x in (
            replace(BUY, fee=None, net="800"),
            replace(SELL, tax=None, net="500"),
            replace(DIV, tax=None, net="31"),
        ):
            self.reject(x)

    def test_us_fractional_decimal(self):
        self.l.post(
            event(
                "買入",
                currency="USD",
                code=US.code,
                quantity="0.125",
                price="1.04",
                fee="0.01",
                tax="0",
                fx="31.5",
            )
        )
        s = self.l.balances()
        self.assertEqual(s.positions[US.code].cost, D("0.14"))
        self.assertEqual(s.positions[US.code].average, D("1.12"))
        self.assertEqual(self.query("SELECT fx FROM events"), [("31.5",)])

    def test_invalid_fields(self):
        for x in (
            replace(BUY, quantity="1.1"),
            replace(BUY, price=1.2),
            replace(BUY, tax="-1"),
            replace(BUY, currency="USD"),
            replace(BUY, fx="7"),
            replace(BUY, price=None),
            replace(BUY, order=True),
            replace(BUY, ref="x?"),
            replace(BUY, amount="5"),
        ):
            self.reject(x)


class Actions(Book):
    def test_stock_dividend(self):
        self.l.post(BONUS)
        self.assertEqual((self.pos().quantity, self.pos().average, self.pos().cost), (125, 8, 1000))
        self.assertEqual(self.query("SELECT assigned_cost FROM dividends"), [("0",)])
        self.assertEqual(self.query("SELECT * FROM cash_movements"), [])
        self.assertEqual(self.l.balances().dividends, {})

    def test_stock_dividend_unknown(self):
        self.change(replace(TW, avg_cost=None))
        self.l.post(BONUS)
        self.assertIsNone(self.pos().cost)
        self.assertIsNone(self.pos().average)

    def test_rights(self):
        self.l.post_many([cash("250"), RIGHT])
        self.assertEqual((self.pos().quantity, self.pos().cost), (117, 1190))
        self.assertEqual(self.l.balances().cash["TWD"], 60)
        self.assertEqual(
            self.query("SELECT acquisition,day FROM events WHERE code IS NOT NULL"),
            [("現金增資", NEXT)],
        )
        self.assertEqual(self.query("SELECT paid,fee FROM actions"), [("187", "3")])

    def test_cash_dividend(self):
        self.l.post_many([cash("0"), DIV])
        s = self.l.balances()
        self.assertEqual((s.cash["TWD"], s.dividends[TW.code], self.pos().cost), (25, 25, 1000))
        self.assertEqual(self.query("SELECT gross,tax,net FROM dividends"), [("30", "4", "25")])

    def test_net_only_dividend(self):
        self.l.post(stock("現金股利", net="17"))
        self.assertEqual(self.l.balances().dividends[TW.code], 17)
        self.assertEqual(self.query("SELECT gross,tax,net FROM dividends"), [(None, None, "17")])

    def test_unknown_dividend_tax(self):
        self.l.post_many([cash("80"), replace(DIV, tax=None)])
        self.assertIsNone(self.l.balances().dividends[TW.code])
        self.assertIsNone(self.l.balances().cash["TWD"])

    def test_split_and_reverse(self):
        self.l.post(stock("分割", before="1", after="4"))
        self.assertEqual((self.pos().quantity, self.pos().average), (400, D("2.5")))
        self.l.post(stock("反向分割", 2, day=LATER, before="8", after="1"))
        self.assertEqual((self.pos().quantity, self.pos().cost, self.pos().average), (50, 1000, 20))

    def test_refuse_special_actions(self):
        self.reject(stock("反向分割", before="3", after="1"))
        self.reject(stock("分割", before="2", after="1"))
        self.reject(stock("減資", quantity="7"))
        self.reject(replace(BONUS, quantity="0.5"))

    def test_us_exact_and_repeating(self):
        self.change(US)
        x = event("反向分割", currency="USD", code=US.code, before="3", after="1")
        self.reject(x)
        self.l.post(replace(x, before="2"))
        self.assertEqual(self.l.balances().positions[US.code].quantity, D("1.5625"))

    def test_duplicate_distributions_despite_new_ref(self):
        for x in (BONUS, DIV, RIGHT, stock("分割", before="1", after="2")):
            self.reject(x, replace(x, ref="copy", order=2))

    def test_correct_then_cancel_dividend(self):
        key = self.l.post(DIV)
        new = self.l.correct(key, replace(DIV, amount="40"), reason="更正毛額")
        self.assertEqual(self.l.balances().dividends[TW.code], 35)
        self.l.cancel(new, reason="重複申報")
        self.assertEqual(self.l.balances().dividends, {})
        self.assertEqual(
            self.query("SELECT gross FROM dividends ORDER BY event_id"), [("30",), ("40",)]
        )


class Cash(Book):
    def test_known_shortfall(self):
        self.reject(cash("802"), BUY)
        self.reject(cash("802"), replace(BUY, fee=None, tax=None, net="804"))
        self.reject(cash("799"), replace(BUY, fee=None, tax=None))
        self.reject(cash("0"), event("提領", amount="1"))
        self.reject(cash("302"), FX)

    def test_unknown_with_warning(self):
        self.l.post(event("存入", amount="700"))
        self.l.post(SELL)
        state = self.l.balances()
        self.assertIsNone(state.cash["TWD"])
        self.assertTrue(any("TWD 餘額無法確認" in msg for msg in state.warnings))
        self.assertEqual(state.external["TWD"], 700)

    def test_external_flow(self):
        self.l.post_many(
            [
                cash("200"),
                event("存入", amount="80"),
                event("提領", 2, amount="50"),
                replace(SELL, order=3, ref="sale"),
            ]
        )
        s = self.l.balances()
        self.assertEqual((s.external["TWD"], s.cash["TWD"]), (30, 727))

    def test_internal_transfer(self):
        self.l.post_many(
            [cash("800"), event("期初現金", 98, day=DAY, currency="USD", amount="0"), FX]
        )
        s = self.l.balances()
        self.assertEqual(s.cash, {"TWD": 496, "USD": D("9.5")})
        self.assertEqual(s.external, {"TWD": 0, "USD": 0})
        self.assertEqual(
            self.query("SELECT amount FROM cash_movements WHERE event_id=3 ORDER BY leg"),
            [("-300",), ("-4",), ("9.5",)],
        )

    def test_fx_unknown_fee(self):
        self.l.post_many([cash("800"), replace(FX, fee=None)])
        self.assertIsNone(self.l.balances().cash["TWD"])
        self.l.correct(2, replace(FX, fee=None, net="303"), reason="核對實付")
        self.assertEqual(self.l.balances().cash["TWD"], 497)
        self.assertIsNone(self.l.journal()[-1].entry.fee)

    def test_opening_cash_unique(self):
        self.reject(cash("0"), replace(cash("5"), order=98, ref="another"))
        self.reject(replace(cash("4"), day=NEXT))

    def test_backdated_shortfall(self):
        self.l.post_many([BUY, cash("810")])
        self.reject(event("提領", 2, day=LATER, amount="8"))
        with self.assertRaises(Invalid):
            self.l.correct(2, cash("700"), reason="修改期初")
        self.assertEqual(self.l.balances().cash["TWD"], 7)


class Replay(Book):
    def test_day_sequence_not_insert_order(self):
        self.l.post_many([SELL, BUY])
        self.assertEqual(self.pos().average, D("12.02"))
        self.assertEqual([r.id for r in active(self.l.journal())], [2, 1])

    def test_until(self):
        self.l.post_many([BUY, replace(SELL, day=LATER)])
        self.assertEqual(self.l.balances(NEXT).positions[TW.code].quantity, 150)
        self.assertEqual(self.l.balances(DAY).positions[TW.code].quantity, 100)
        self.assertFalse(self.l.balances(NEXT).sales)
        with self.assertRaises(Invalid):
            self.l.balances("2025-04-29")

    def test_unknown_opening_date(self):
        self.change(BASE, day=None)
        self.reject(BUY)

    def test_invalid_dates(self):
        for day in (DAY, "2025-04-29", "2025-04-31", None):
            self.reject(replace(BUY, day=day))

    def test_duplicate_order_and_reference(self):
        self.reject(BUY, replace(SELL, order=1))
        self.reject(BUY, replace(SELL, ref=BUY.ref))
        self.l.post(BUY)
        self.reject(BUY)

    def test_correction_chain(self):
        first = self.l.post(BUY)
        self.l.post(SELL)
        corrected = replace(BUY, price="13")
        second = self.l.correct(first, corrected, reason="核對成交價")
        self.assertEqual(self.pos().realized, D("221.5"))
        self.l.cancel(second, reason="不屬本帳本")
        self.assertEqual(self.pos().realized, 247)
        records = self.l.journal()
        self.assertEqual([r.replaces for r in records], [None, None, first, second])
        self.assertEqual([r.entry for r in records], [BUY, SELL, corrected, corrected])
        self.assertEqual([r.revision for r in records], [1, 1, 2, 3])
        self.assertEqual(
            self.query("SELECT count(*) FROM audit_log WHERE object_type='交易'"), [(4,)]
        )
        self.reject(BUY)

    def test_stale_target_and_reason(self):
        old = self.l.post(BUY)
        for x, reason in ((BUY, "未變"), (SELL, "不同識別碼"), (replace(BUY, price="6"), " ")):
            with self.assertRaises(Invalid):
                self.l.correct(old, x, reason=reason)
        self.l.cancel(old, reason="測試撤銷")
        for target in (old, 2, None):
            with self.assertRaises(Invalid):
                self.l.cancel(target, reason="無效")

    def test_rollback_oversell_after_cancel_or_edit(self):
        self.l.post_many([BUY, replace(SELL, quantity="150")])
        with self.assertRaises(Invalid):
            self.l.cancel(1, reason="取消買入")
        with self.assertRaises(Invalid):
            self.l.correct(1, replace(BUY, quantity="49"), reason="修正買入")
        self.assertEqual(len(self.l.journal()), 2)
        self.assertEqual(self.pos().quantity, 0)

    def test_opening_change_replays(self):
        self.l.post(SELL)
        self.change(replace(BASE, avg_cost="7"))
        self.assertEqual(self.pos().realized, 322)
        self.assertEqual(self.l.read(1)[2], (BASE,))
        self.assertEqual(self.l.journal()[0].opening, 1)
        self.l.post(replace(BUY, day=LATER))
        self.assertEqual(self.l.journal()[-1].opening, 2)

    def test_opening_invalid_changes_rollback(self):
        self.l.post(SELL)
        with self.assertRaises(Invalid):
            self.change(replace(BASE, quantity="24"))
        with self.assertRaises(Invalid):
            self.change(BASE, day=NEXT)
        self.assertEqual(self.l.read()[0], 1)

    def test_protected_history(self):
        self.l.post(BUY)
        with self.l.open(write=True) as conn:
            for sql in (
                "DELETE FROM trades",
                "UPDATE event_inputs SET revision=2",
                "INSERT INTO cash_movements VALUES(1,4,'TWD','1','買入',0)",
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(sql)

    def test_incomplete_entries_fail_closed(self):
        self.l.post(BUY)
        with self.l.open(write=True) as conn:
            conn.execute(
                "INSERT INTO events SELECT 2,'copy',day,2,kind,code,currency,source,acquisition,fx,NULL,operation,recorded_at FROM events WHERE id=1"
            )
        with self.assertRaises(Invalid):
            self.l.balances()

    def test_migrate_existing_v2_and_backup(self):
        old = db.Ledger(self.root / "prior", "simulation", catalog=CAT)
        with patch.object(db, "VERSION", 2):
            old.create()
            old.initialize([TW, US], DAY)
            expected = old.read()
        with self.assertRaises(Invalid):
            old.post(BUY)
        backup = old.migrate()
        with closing(sqlite3.connect(old.private(backup))) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone(), (2,))
        self.assertEqual(old.read(), expected)
        self.assertIsNone(old.migrate())
        old.post(BUY)
        self.assertEqual(len(old.journal()), 1)

    def test_restore_replays(self):
        self.l.post_many([BUY, SELL])
        self.l.correct(1, replace(BUY, price="12"), reason="修正")
        backup = self.l.backup()
        expected = self.l.balances()
        self.l.path.rename(self.l.private("saved.sqlite3"))
        self.l.restore(backup)
        self.assertEqual(expected, self.l.balances())
        self.assertEqual(len(self.l.journal()), 3)


class Interface(Book):
    def invoke(self, action, answers=(), options=(), expected=0):
        out = io.StringIO()
        with (
            patch.object(cli, "Ledger", return_value=self.l),
            patch("builtins.input", side_effect=answers),
            redirect_stdout(out),
        ):
            self.assertEqual(cli.main([action, "--simulation", *options]), expected)
        return out.getvalue()

    def test_csv(self):
        self.invoke("event-template")
        path = self.l.private("portfolio-events.csv")
        with path.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows([astuple(BUY), astuple(SELL)])
        self.invoke("post", ["登錄"], ["--csv"])
        self.assertEqual(self.l.journal()[0].source, "CSV")
        self.invoke("post", ["登錄"], ["--csv"], 1)
        self.assertEqual(len(self.l.journal()), 2)

    def test_bad_csv(self):
        for values in (
            ["壞表頭"],
            [",".join(HEADER)],
            [",".join(HEADER), "bad"],
            [",".join(HEADER), "," * 15],
        ):
            with self.assertRaises(Invalid):
                read_entries(values)

    def test_interactive_warning_correction_and_cancel(self):
        answers = ["存入", "dep", NEXT, "1", "TWD", "25", ""]
        self.assertIn("TWD 餘額無法確認", self.invoke("post", answers + ["登錄"]))
        self.invoke("correct", ["1", *answers[:5], "45", "", "憑證", "修正"])
        self.assertIn("外部淨流入 45", self.invoke("balances"))
        self.assertIn("外部淨流入 0", self.invoke("balances", options=["--date", DAY]))
        self.invoke("cancel", ["2", "註銷", "撤銷"])
        self.assertIn("撤銷", self.invoke("journal"))
        self.assertFalse(active(self.l.journal()))

    def test_abort_without_echo(self):
        answers = ["提領", "private-ref", NEXT, "1", "TWD", "1", "", "取消"]
        self.assertNotIn("private-ref", self.invoke("post", answers, expected=1))
        self.assertFalse(self.l.journal())


class Evidence(Book):
    def test_missing_trade_evidence(self):
        import json
        from unittest.mock import Mock

        from analyst import accept

        stats = dict(通過=230, 總數=230, 持股資料庫通過=38, 失敗=0, 錯誤=0, 跳過=0, 待查案例=[])
        with (
            patch.object(
                accept,
                "command",
                side_effect=[Mock(returncode=0), Mock(returncode=0, stdout=json.dumps(stats))],
            ),
            self.assertRaises(accept.replay.Missing),
        ):
            accept.preflight({"結束碼": {}, "檢查": []})

    def test_independent_fraction_reference(self):
        from decimal import localcontext
        from fractions import Fraction

        q = 100
        cost = Fraction(1000)
        realized = Fraction(0)
        events = []
        for i in range(1, 81):
            n = i % 7 + 1
            price = 9 + i % 11
            if i % 2:
                cost += n * price + 1
                q += n
                kind = "買入"
            else:
                out = cost * n / q
                realized += n * price - 1 - out
                cost -= out
                q -= n
                kind = "賣出"
            events.append(stock(kind, i, quantity=str(n), price=str(price), fee="1", tax="0"))
        self.l.post_many(events)
        p = self.pos()
        self.assertEqual(p.quantity, q)
        with localcontext() as ctx:
            ctx.prec = 70
            for actual, expected in ((p.cost, cost), (p.realized, realized), (p.average, cost / q)):
                self.assertLess(
                    abs(actual - D(expected.numerator) / D(expected.denominator)), D("1e-65")
                )

    def test_backfill_cash_rechecks_later_trade(self):
        self.l.post(BUY)
        self.reject(cash("100"))
        self.assertIsNone(self.l.balances().cash["TWD"])
        self.l.post(cash("850"))
        self.assertEqual(self.l.balances().cash["TWD"], 47)

    def test_split_change_invalidates_sale(self):
        self.l.post_many([stock("分割", before="1", after="2"), replace(SELL, quantity="175")])
        with self.assertRaises(Invalid):
            self.l.cancel(1, reason="測試不可撤銷")
        self.assertEqual(self.pos().quantity, 25)
