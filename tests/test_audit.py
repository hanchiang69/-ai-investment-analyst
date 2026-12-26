"""5A 反例。只使用隔離的合成行情、獨立本機副本與虛構費率。"""

import json
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from fractions import Fraction
from pathlib import Path
from unittest.mock import patch

from analyst import sessions
from analyst.portfolio import database, exports, fee_report, pricing, quotes, statements
from analyst.portfolio.opening import Invalid
from analyst.portfolio.valuation import period
from tests import test_market_quality as mq
from tests.test_fees import sell, settings
from tests.test_journal import BASE, BUY, DAY, LATER, NEXT, SELL, stock
from tests.test_valuation import CASH, CAT, TW, evaluate, market


class Evidence(unittest.TestCase):
    def batch(self, **kw):
        b = mq.Bars()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.batch(**kw)
        return b

    def saved(self, b):
        # 重播儲存介面所要求的資料形狀，僅寫入測試專用暫存目錄。
        for table, data in (
            ("品質報告", b.report | {"資料類型": "實際來源查詢"}),
            ("日K", b.rows),
            ("公司行動", b.pipe.output["公司行動"]),
        ):
            (b.folder / (table + ".json")).write_text(json.dumps(data), encoding="utf-8")
        with patch.object(quotes, "CATALOG", {b.asset.code: b.asset}):
            return quotes.load_market(b.root, mq.STAMP, mq.LAST)

    def test_legacy_approval_not_new_valuation(self):
        b = self.batch(modern=False, contract=False)
        self.assertEqual(b.price(), 104)
        m = self.saved(b)
        self.assertIsNone(m.prices[b.asset.code].approved(mq.LAST))
        self.assertIn(b.asset.code, m.original_approved)
        self.assertEqual(b.price(), 104)

    def test_current_close_allowed_despite_other_field(self):
        b = self.batch(changes={-1: {"high": 110.08}})
        self.assertEqual(self.saved(b).prices[b.asset.code].approved(mq.LAST), 104)

    def test_negative_meta_cannot_be_overwritten_by_row(self):
        def conflict(obj):
            obj["meta"].update(session="pre", is_final=False)
            obj["values"][0].update(session="regular", is_final=True)

        b = self.batch(earlier=conflict)
        self.assertIsNone(b.price())

    def test_yahoo_premarket_stamp_insufficient_for_action_coverage(self):
        b = self.batch()
        chart = json.loads((b.raw / b.refs[1]["原始檔"]).read_bytes())
        chart["chart"]["result"][0]["timestamp"][0] -= 3600
        ref = b.archive(chart)
        for item in b.s["美股交叉驗證"]["逐日"].values():
            item[mq.YF].update(ref)
        with self.assertRaises(Invalid):
            quotes.actions(b.root, b.db.db, b.report, [], b.asset, mq.LAST)

    def test_future_venue_time_not_final(self):
        start, end = sessions.session(mq.LAST)
        self.assertTrue(
            sessions.regular_bar(
                mq.LAST, end, start.timestamp(), {"regularMarketTime": end.timestamp() + 30}
            )
        )


class Economics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.book = database.Ledger(self.root, "simulation", catalog=CAT)
        self.book.create()
        self.book.initialize([BASE], DAY)
        self.m = replace(market(), actions={TW.code: ((NEXT, "分割", D(1), D(2)),)})
        self.split = stock("分割", 3, before="1", after="2")

    def test_trade_before_split_cannot_authorize(self):
        self.book.post_many([SELL, self.split])
        r = pricing.calculate(self.book, [self.m])
        self.assertIsNone(r["持股"][TW.code]["已實現損益"])
        self.assertIsNone(r["原幣彙總"]["TWD"]["未實現損益"])
        t = statements.build(self.book, [self.m], fee_config=settings())
        self.assertIsNone(t["持股總表"][0]["預估賣出實收金額"])

    def test_correct_split_before_sale(self):
        self.book.post_many([replace(self.split, order=1), SELL])
        r = pricing.calculate(self.book, [self.m])["持股"][TW.code]
        self.assertEqual((r["股數"], r["剩餘成本"], r["已實現損益"]), (175, 875, 372))

    def test_missing_dividend_not_complete_total_return(self):
        end = replace(market(), actions={TW.code: ((NEXT, "息"),)})
        last = evaluate(entries=CASH, m=end)
        self.assertEqual(last["持股"][TW.code]["未實現損益"], 200)
        self.assertIsNone(last["持股"][TW.code]["原幣含息損益"])
        self.assertEqual(last["原幣損益完整性"], "不完整")
        self.assertIsNone(
            period([evaluate(entries=CASH, m=market(DAY)), last], CASH)["時間加權報酬率"]
        )

    def test_missing_evidence_after_exit_snapshot_and_estimate(self):
        self.book.post_many(CASH + [replace(SELL, quantity="100")])
        end = replace(market(), coverage={})
        r = pricing.calculate(self.book, [market(DAY), end])
        self.assertIsNone(r["原幣期間績效"]["TWD"]["原幣期間損益"])
        pricing.save(self.book, r)
        path = self.book.private("valuations.sqlite3")
        with closing(database.connect(path)) as conn:
            item = json.loads(conn.execute("SELECT details FROM daily_snapshots").fetchone()[0])
        self.assertIsNone(item["持股"][TW.code]["已實現損益"])
        t = statements.build(self.book, [end], fee_config=settings())
        self.assertEqual(t["持股總表"][0]["預估狀態"], "暫停")
        self.assertIsNone(t["持股總表"][0]["預估賣出損益"])
        self.assertIsNone(t["幣別彙總"][0]["已實現損益"])

    def test_reentry_does_not_reset_evidence(self):
        self.book.post_many([replace(SELL, quantity="100"), replace(BUY, day=LATER)])
        r = pricing.calculate(self.book, [replace(market(), coverage={TW.code: NEXT})])
        self.assertIsNone(r["持股"][TW.code]["原幣市值"])
        self.assertIsNone(r["持股"][TW.code]["已實現損益"])

    def test_backup_restores_revision_and_replay(self):
        key = self.book.post(SELL)
        key = self.book.correct(key, replace(SELL, quantity="30"), reason="測試更正")
        self.book.cancel(key, reason="測試取消")
        self.book.revise([replace(BASE, quantity="111")], DAY, previous=1, reason="測試期初")
        backup = self.book.backup()
        self.book.path.rename(self.root / "old.sqlite3")
        self.book.restore(backup)
        self.assertEqual(self.book.read()[0], 2)
        self.assertEqual(self.book.balances().positions[TW.code].quantity, 111)
        self.assertEqual(len(self.book.journal()), 3)

    def test_export_exception_does_not_publish(self):
        with (
            patch.object(exports, "verify_files", side_effect=Invalid("測試中斷")),
            self.assertRaises(Invalid),
        ):
            exports.export(self.book, [market()], fee_config=settings())
        self.assertEqual(list(self.book.private("exports").iterdir()), [])

    def test_unconfirmed_source_placeholder(self):
        for placeholder in ("未確認", " 未知 ", "待確認 ", "未核實"):
            c = settings()
            c["規則"][0]["交易稅"].update(來源=placeholder, 費率="0")
            with self.subTest(placeholder):
                self.assertIsNone(sell(c)["實收金額"])
                self.assertEqual(sell(c)["手續費"], D("1.20"))

    def test_independent_fraction_oracle(self):
        # 用整數分數與分為單位核算，不使用待測取位或成本分攤函式。
        def cents(v):
            return (v * 200 + 1) // 2

        for qty in (1, 49, 100, 999, 1000, 1001, 2505):
            gross = qty * Fraction(51, 4)
            chunks = divmod(qty, 1000)
            fee = tax = 0
            for n, minimum in ((chunks[0] * 1000, 500), (chunks[1], 100)):
                if n:
                    amount = n * Fraction(51, 4)
                    fee += max(cents(amount / 1000), minimum)
                    tax += cents(amount / 1000)
            net = gross - Fraction(fee + tax, 100)
            actual = sell(settings(), q=str(qty), p="12.75", total="3200", cost="23200")
            self.assertEqual(Fraction(actual["實收金額"]), net)
            self.assertEqual(Fraction(actual["損益"]), net - Fraction(23200 * qty, 3200))

    def test_fractional_fixed_and_per_share(self):
        cfg = settings()
        r = cfg["規則"][3]
        r["手續費"].update(每股="0.08", 固定="0.30", 最低="0")
        # (10.125 × 40 × .002 + 10.125 × .08) / 2 + .30，稅 .405 取 .41
        actual = sell(cfg, q="10.125", p="40", us=True)
        self.assertEqual(actual["實收金額"], D("403.48"))


class SourceAudit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_single_row_cannot_hide_batch_restriction(self):
        data = mq.reply(mq.NVDA, [mq.LAST])
        data["meta"]["is_final"] = False
        data["values"][0]["is_final"] = True
        records = mq.decode(mq.NVDA, data, {"資料擷取時間": mq.WHEN})
        self.assertTrue(sessions.observed(records, mq.TD, data)[0][2]["盤別異常"])

    def test_missing_yahoo_event_request(self):
        from analyst.model import Problem
        from analyst.sources import Client
        from tests.update_sim import NOW, Simulation, curl

        class Ticker:
            def __init__(self, symbol, session):
                self.session = session

            def history(self, start, end, **kwargs):
                self.session.request(
                    "GET",
                    "https://example.invalid/chart/NVDA",
                    params=dict(interval="1d", includePrePost=False, period1=start, period2=end),
                )
                return type("Result", (), dict(empty=False))()

        sim = Simulation(self.root)
        sim.calls = {mq.YF: 0}
        sim.rows = 0
        self.addCleanup(sim.db.close)
        with (
            patch("analyst.sources.utc", return_value=NOW.isoformat()),
            patch.object(curl.Session, "request", side_effect=sim.yahoo),
            patch("yfinance.Ticker", Ticker),
            patch("yfinance.set_tz_cache_location"),
            patch("analyst.sources.os.getenv", return_value=""),
        ):
            c = Client(self.root / "raw")
            self.addCleanup(c.session.close)
            with self.assertRaises(Problem):
                c.yahoo(mq.NVDA, mq.DAYS[-2], mq.LAST)
            self.assertEqual(len(c.audit), 1)

    def test_cache_timestamp_before_session_is_rejected(self):
        from analyst.updates import HistoryCheck

        b = mq.Bars()
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.batch()
        row = b.rows[-1]
        check = HistoryCheck(b.raw)
        self.assertTrue(check.valid("日K", mq.NVDA, mq.TD, mq.LAST, row))
        stale = row | {"資料擷取時間": sessions.session(mq.LAST)[0].isoformat()}
        self.assertFalse(check.valid("日K", mq.NVDA, mq.TD, mq.LAST, stale))

    def test_archived_fee_version_does_not_upgrade(self):
        from analyst.portfolio import fees

        book = database.Ledger(self.root, "simulation", catalog=CAT)
        book.create()
        book.initialize([BASE], DAY)
        cfg = settings()
        cfg["規則"][0]["交易稅"]["來源"] = "未確認"
        with patch.object(fees, "MODEL", "0.5.0-4.1"):
            t = statements.build(book, [market()], fee_config=cfg)
        self.assertEqual(t["持股總表"][0]["預估狀態"], "完整")
        fee_report.verify(t)
        self.assertIsNone(sell(cfg)["實收金額"])

    def test_synthetic_auth_not_in_raw_audit_or_stats(self):
        import secrets

        from analyst.sources import Client
        from tests.update_sim import response

        marker = secrets.token_hex(18)
        with patch("analyst.sources.os.getenv", return_value=marker):
            c = Client(self.root / "raw")
        self.addCleanup(c.session.close)
        with patch.object(
            c.session, "get", return_value=response(dict(status=200, data=[], message=marker))
        ):
            _, ref = c.finmind("TaiwanStockPrice")
        public = (
            json.dumps([c.audit, c.update.snapshot()]) + (c.directory / ref["原始檔"]).read_text()
        )
        self.assertNotIn(marker, public)
