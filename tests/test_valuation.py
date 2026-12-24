"""以虛構標的和隔離帳本驗證估值，沒有使用者輸入或連網。"""

import io
import json
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock, patch

from analyst import accept
from analyst.portfolio import __main__ as cli
from analyst.portfolio import database as db
from analyst.portfolio import pricing, quotes
from analyst.portfolio.engine import normalize
from analyst.portfolio.opening import Invalid, prepare
from analyst.portfolio.valuation import Market, Quote, period, value
from tests.test_journal import (
    BASE,
    BONUS,
    BUY,
    DAY,
    DIV,
    LATER,
    NEXT,
    RIGHT,
    SELL,
    cash,
    event,
    stock,
)
from tests.test_portfolio import CAT, TW, US

FOREIGN = replace(US, quantity="5", avg_cost="20", fx="30")
CASH = [cash("100"), event("期初現金", 98, currency="USD", amount="0", day=DAY)]


def quote(n, day=LATER, level="A"):
    return Quote(day, "虛構雙來源", level, D(n), "虛構分級")


def market(day=LATER, tw="12", us="24", rate="32"):
    return Market(
        day,
        "虛構批次",
        {TW.code: quote(tw, day), US.code: quote(us, day)},
        quote(rate, day),
        # 虛構行情已確認涵蓋期初至估值日且沒有事件。缺證據另設反例。
        actions={code: () for code in CAT},
        coverage={code: DAY for code in CAT},
    )


def evaluate(lots=(BASE,), entries=(), m=None, **kw):
    return value(
        DAY, prepare(lots, CAT), [normalize(e, CAT) for e in entries], CAT, m or market(), **kw
    )


def item(*args, code=TW.code, **kwargs):
    return evaluate(*args, **kwargs)["持股"][code]


class Positions(unittest.TestCase):
    def test_basic(self):
        r = item()
        self.assertEqual(
            (r["原幣市值"], r["剩餘成本"], r["未實現損益"], r["剩餘成本報酬率"]),
            (1200, 1000, 200, 20),
        )

    def test_loss(self):
        r = item(m=market(tw="7.5"))
        self.assertEqual((r["未實現損益"], r["剩餘成本報酬率"]), (-250, -25))

    def test_zero(self):
        r = item([TW])
        self.assertEqual(r["未實現損益"], 444)
        self.assertEqual(r["成本報酬狀態"], "不適用")
        self.assertIsNone(r["剩餘成本報酬率"])
        self.assertIsNone(r["累計含息成本報酬率"])

    def test_unknown(self):
        r = evaluate([replace(BASE, avg_cost=None)], CASH)
        self.assertEqual(r["台幣資產總額"], 1300)
        self.assertEqual(r["原幣損益完整性"], "不完整")
        for field in ("剩餘成本", "未實現損益", "剩餘成本報酬率", "原幣含息損益"):
            self.assertIsNone(r["持股"][TW.code][field])

    def test_partial_cost(self):
        r = item([replace(BASE, lot="a"), replace(BASE, lot="b", avg_cost=None)])
        self.assertEqual(r["原幣市值"], 2400)
        self.assertEqual(r["成本狀態"], "成本不完整")
        self.assertIsNone(r["未實現損益"])

    def test_sale_and_dividend(self):
        r = item(entries=[BUY, SELL, replace(DIV, ref="dist", order=3)])
        self.assertEqual(
            (r["剩餘成本"], r["已實現損益"], r["未實現損益"]), (D("1502.5"), D("196.5"), D("-2.5"))
        )
        self.assertEqual(r["原幣含息損益"], 219)
        self.assertEqual(r["累計投入成本"], 1803)

    def test_dividends_only_once(self):
        r = evaluate(entries=[*CASH, BONUS, replace(DIV, ref="dist", order=2)])
        row = r["持股"][TW.code]
        self.assertEqual(
            (row["股票股利股數"], row["現金股利毛額"], row["現金股利淨額"]), (25, 30, 25)
        )
        self.assertEqual((row["剩餘成本"], row["原幣含息損益"]), (1000, 525))
        self.assertEqual(r["台幣資產總額"], 1625)
        self.assertEqual(r["原幣彙總"]["TWD"]["已登錄稅金"], 4)

    def test_opening_source_is_not_income(self):
        r = item([TW])
        self.assertEqual((r["股票股利股數"], r["現金股利淨額"]), (0, 0))

    def test_net_only(self):
        r = evaluate(entries=[stock("現金股利", net="31")])
        self.assertIsNone(r["持股"][TW.code]["現金股利毛額"])
        self.assertIsNone(r["原幣彙總"]["TWD"]["已登錄稅金"])
        self.assertEqual(r["持股"][TW.code]["原幣含息損益"], 231)

    def test_closed_no_quote(self):
        r = item(entries=[replace(SELL, quantity="100")], m=replace(market(), prices={}))
        self.assertEqual((r["原幣市值"], r["已實現損益"], r["未實現損益"]), (0, 997, 0))
        self.assertEqual(r["累計含息成本報酬率"], D("99.7"))

    def test_rights(self):
        r = item(entries=[RIGHT])
        self.assertEqual((r["剩餘成本"], r["未實現損益"]), (1190, 214))

    def test_unknown_sale_excluded(self):
        r = item(entries=[replace(SELL, tax=None)])
        self.assertEqual(r["未實現損益"], 150)
        self.assertIsNone(r["原幣含息損益"])

    def test_original_currency_and_fx(self):
        r = item([FOREIGN], code=US.code)
        self.assertEqual((r["原幣市值"], r["台幣市值"], r["剩餘台幣成本"]), (120, 3840, 3000))
        self.assertEqual((r["台幣未實現價格損益"], r["台幣未實現匯兌損益"]), (640, 200))

    def test_partial_foreign_sale(self):
        sale = event(
            "賣出",
            currency="USD",
            code=US.code,
            quantity="2",
            price="26",
            fee="1",
            tax="0",
            fx="31",
        )
        r = evaluate([FOREIGN], [sale])
        v = r["持股"][US.code]
        self.assertEqual((v["台幣已實現價格損益"], v["台幣已實現匯兌損益"]), (341, 40))
        self.assertEqual((v["剩餘台幣成本"], v["台幣未實現匯兌損益"]), (1800, 120))
        self.assertEqual(r["持股台幣含息損益"], 51 * 31 + 72 * 32 - 3000)

    def test_unknown_historical_fx(self):
        r = item([replace(FOREIGN, fx=None)], code=US.code)
        self.assertEqual((r["未實現損益"], r["台幣市值"]), (20, 3840))
        self.assertIsNone(r["台幣未實現匯兌損益"])
        self.assertIsNone(r["剩餘台幣成本"])

    def test_foreign_dividend_uses_receipt(self):
        dividend = event("現金股利", currency="USD", code=US.code, net="7", fx="29")
        r = item([FOREIGN], [dividend], code=US.code)
        self.assertEqual(r["台幣現金股利"], 203)
        self.assertEqual(r["原幣含息損益"], 27)

    def test_foreign_multiple_costs(self):
        trade = event(
            "買入", currency="USD", code=US.code, quantity="5", price="25", net="126", fx="34"
        )
        r = item([FOREIGN], [trade], code=US.code)
        self.assertEqual((r["剩餘台幣成本"], r["台幣未實現匯兌損益"]), (7284, -52))


class Limits(unittest.TestCase):
    def test_central_bank_not_authorized(self):
        m = replace(market(), fx=quote("30", level="C"))
        r = evaluate([BASE, FOREIGN], CASH, m)
        self.assertEqual(r["原幣彙總"]["USD"]["原幣淨值"], 120)
        self.assertIsNone(r["台幣資產總額"])
        self.assertIsNone(r["每美元新台幣"])
        self.assertEqual(r["台幣已知項目小計"], 1300)

    def test_missing_or_mismatched_rate(self):
        for fx in (None, quote("32", NEXT), quote("0"), quote("NaN"), quote("11", level="B")):
            r = item([FOREIGN], code=US.code, m=replace(market(), fx=fx))
            self.assertIsNone(r["台幣市值"])
            self.assertIsNone(r["台幣未實現匯兌損益"])
            self.assertEqual(r["未實現損益"], 20)

    def test_no_foreign_balance_no_rate_needed(self):
        r = evaluate(entries=CASH, m=replace(market(), fx=None))
        self.assertEqual(r["台幣資產總額"], 1300)

    def test_bad_quote_isolated(self):
        for level in ("B", "C", "D"):
            m = replace(market(), prices={TW.code: quote("12", level=level), US.code: quote("24")})
            r = evaluate([BASE, FOREIGN], CASH, m)
            self.assertIsNone(r["台幣資產總額"])
            self.assertIsNone(r["持股"][TW.code]["原幣市值"])
            self.assertEqual(r["持股"][US.code]["原幣市值"], 120)

    def test_future_or_stale_close(self):
        for day in (NEXT, "2025-05-05"):
            r = item(m=replace(market(), prices={TW.code: quote("55", day)}))
            self.assertIsNone(r["原幣市值"])

    def test_missing_price_partial_total(self):
        r = evaluate(entries=CASH, m=replace(market(), prices={}))
        self.assertEqual(r["台幣已知項目小計"], 100)
        self.assertIsNone(r["台幣資產總額"])
        self.assertTrue(r["估值缺口"])

    def test_nothing_known(self):
        r = evaluate(m=replace(market(), prices={}))
        self.assertIsNone(r["台幣已知項目小計"])
        self.assertIsNone(r["台幣資產總額"])

    def test_unknown_cash(self):
        r = evaluate()
        self.assertIsNone(r["台幣資產總額"])
        self.assertIsNone(r["資產配置百分比"]["持股"][TW.code])
        self.assertIsNone(r["原幣彙總"]["TWD"]["現金"])

    def test_no_future_actions(self):
        m = replace(market(NEXT), actions={TW.code: ((LATER, "權"),)})
        r = item(entries=[replace(BONUS, day=LATER)], m=m)
        self.assertEqual(r["股數"], 100)
        self.assertEqual(r["原幣市值"], 1200)

    def test_past_split_requires_confirmation(self):
        m = replace(market(), actions={TW.code: ((NEXT, "分割"),)})
        self.assertIsNone(item(m=m)["原幣市值"])
        split = stock("分割", before="1", after="2")
        r = item(entries=[split], m=m)
        self.assertEqual((r["原幣市值"], r["剩餘成本"]), (2400, 1000))

    def test_rights_no_auto_booking(self):
        m = replace(market(), actions={TW.code: ((NEXT, "權息"),)})
        r = item(m=m)
        self.assertEqual(r["股數"], 100)
        self.assertIsNone(r["原幣市值"])

    def test_split_ratio_disagreement(self):
        m = replace(market(), actions={TW.code: ((NEXT, "分割", D(1), D(3)),)})
        r = item(entries=[stock("分割", before="1", after="2")], m=m)
        self.assertIsNone(r["原幣市值"])
        self.assertIsNone(r["台幣未實現匯兌損益"])

    def test_flat_at_action(self):
        m = replace(market(), actions={TW.code: ((LATER, "分割"),)})
        r = item(entries=[replace(SELL, quantity="100")], m=m)
        self.assertEqual(r["已實現損益"], 997)

    def test_sale_after_unconfirmed_action(self):
        m = replace(market(), actions={TW.code: ((NEXT, "反分割"),)})
        r = item(entries=[replace(SELL, quantity="100", day=LATER)], m=m)
        self.assertIsNone(r["已實現損益"])
        self.assertIsNone(r["原幣含息損益"])

    def test_coverage(self):
        self.assertIsNone(item(m=replace(market(), coverage={TW.code: NEXT}))["原幣市值"])

    def test_date_before_opening(self):
        with self.assertRaises(Invalid):
            evaluate(m=market("2025-04-01"))


class Portfolio(unittest.TestCase):
    def test_weights(self):
        r = evaluate([BASE, FOREIGN], [cash("200"), CASH[1]], market(us="10"))
        self.assertEqual(r["台幣資產總額"], 3000)
        w = r["資產配置百分比"]
        self.assertEqual(w["持股"][TW.code], 40)
        self.assertEqual(w["類型"]["ETF"], 40)
        self.assertEqual(w["市場"]["TWSE"], 40)
        self.assertEqual(round(w["幣別"]["USD"], 5), D("53.33333"))
        self.assertEqual(round(w["現金"]["TWD"], 5), D("6.66667"))

    def test_reserved(self):
        r = evaluate(entries=CASH, reserves={"TWD": D(25)})
        self.assertEqual(r["原幣彙總"]["TWD"]["可用現金"], 75)
        self.assertEqual(r["台幣資產總額"], 1300)
        self.assertIsNone(r["原幣彙總"]["USD"]["可用現金"])

    def test_reserve_validation(self):
        for n in (D(-1), D("NaN"), D(101)):
            with self.assertRaises(Invalid):
                evaluate(entries=CASH, reserves={"TWD": n})

    def test_linked_twr(self):
        points = [
            evaluate(entries=CASH, m=market(d, tw=n))
            for d, n in ((DAY, "9"), (NEXT, "11"), (LATER, "10"))
        ]
        r = period(points, CASH)
        self.assertEqual(r["期間台幣損益"], 100)
        self.assertEqual(round(r["時間加權報酬率"], 12), 10)

    def test_flows_excluded_not_replaced_by_return(self):
        entries = [*CASH, event("存入", amount="650"), event("提領", 2, amount="35")]
        points = [evaluate(entries=entries, m=market(DAY, tw="10")), evaluate(entries=entries)]
        r = period(points, entries)
        self.assertEqual(r["期間台幣損益"], 200)
        self.assertEqual(r["外部淨流入台幣"], 615)
        self.assertIsNone(r["時間加權報酬率"])

    def test_offset_flows_are_still_flows(self):
        entries = [*CASH, event("存入", amount="50"), event("提領", 2, amount="50")]
        r = period([evaluate(entries=CASH, m=market(DAY)), evaluate(entries=entries)], entries)
        self.assertIsNone(r["時間加權報酬率"])

    def test_fx_flow(self):
        e = event("存入", currency="USD", amount="10", fx="31")
        points = [evaluate(entries=CASH, m=market(DAY)), evaluate(entries=[*CASH, e])]
        self.assertEqual(period(points, [e])["期間台幣損益"], 10)
        self.assertIsNone(period(points, [replace(e, fx=None)])["期間台幣損益"])

    def test_transfer_is_internal(self):
        entries = [cash("500"), CASH[1], event("換匯", amount="320", received="10", fee="5")]
        r = period([evaluate(entries=entries, m=market(DAY)), evaluate(entries=entries)], entries)
        self.assertEqual((r["外部淨流入台幣"], r["期間台幣損益"]), (0, -5))

    def test_missing_nav(self):
        r = period([evaluate(m=market(DAY)), evaluate(entries=CASH)], [])
        self.assertIsNone(r["期間台幣損益"])
        self.assertIsNone(r["時間加權報酬率"])

    def test_zero_start(self):
        r = period([dict(日期=DAY, 台幣資產總額=D(0)), dict(日期=LATER, 台幣資產總額=D(1))], [])
        self.assertIsNone(r["時間加權報酬率"])

    def test_invalid_period(self):
        with self.assertRaises(Invalid):
            period([evaluate(), evaluate()], [])


class Offline(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.project = Path(t.name).resolve()
        self.l = db.Ledger(self.project, "simulation", catalog=CAT)
        self.l.create()
        self.l.initialize([BASE], DAY)
        self.l.post_many(CASH)

    def test_snapshots_append_without_journal_changes(self):
        before = self.l.path.read_bytes()
        r = pricing.calculate(self.l, [market()])
        self.assertEqual(pricing.save(self.l, r), 1)
        self.assertEqual(pricing.save(self.l, r), 1)
        self.assertEqual(before, self.l.path.read_bytes())
        self.l.post(BONUS)
        updated = pricing.calculate(self.l, [market()])
        self.assertEqual(pricing.save(self.l, updated), 2)
        with closing(db.connect(self.l.private("valuations.sqlite3"))) as cache:
            rows = cache.execute("SELECT details FROM daily_snapshots ORDER BY revision").fetchall()
        self.assertEqual([json.loads(t[0])["台幣資產總額"] for t in rows], ["1300", "1600"])

    def test_correction_rebuild(self):
        key = self.l.post(SELL)
        old = pricing.calculate(self.l, [market()])
        self.l.cancel(key, reason="虛構修正")
        updated = pricing.calculate(self.l, [market()])
        self.assertNotEqual(old["有效交易版本"], updated["有效交易版本"])
        self.assertEqual(updated["台幣資產總額"], 1300)

    def test_modes_separate(self):
        result = pricing.calculate(self.l, [market()])
        with self.assertRaises(Invalid):
            pricing.save(self.l, result | {"帳本模式": "real"})

    def test_cli_valuation(self):
        text = io.StringIO()
        with (
            patch.object(cli, "Ledger", return_value=self.l),
            patch.object(pricing, "load_market", side_effect=[market(DAY), market()]),
            redirect_stdout(text),
        ):
            code = cli.main(
                ["value", "--simulation", "--date", LATER, "--run", "test", "--start", DAY, "prior"]
            )
        self.assertEqual(code, 0)
        self.assertIn("時間加權報酬率", text.getvalue())
        self.assertIn("台幣資產總額 1300", text.getvalue())
        self.assertFalse(self.l.private("valuations.sqlite3").exists())

    def test_no_private_data_in_failure(self):
        text = io.StringIO()
        with patch.object(cli, "Ledger", return_value=self.l), redirect_stdout(text):
            code = cli.main(["value", "--simulation", "--date", LATER, "--run", "private-string"])
        self.assertEqual(code, 1)
        self.assertNotIn("private-string", text.getvalue())

    def test_duplicate_dates(self):
        with self.assertRaises(Invalid):
            pricing.run(self.l, self.project, ["--date", DAY, "--run", "x", "--start", DAY, "y"])

    def test_valuation_evidence_required(self):
        stats = dict(
            通過=286,
            總數=286,
            持股資料庫通過=38,
            交易管理通過=56,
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


class Input(unittest.TestCase):
    def setUp(self):
        self.asset = CAT[TW.code]
        self.bar = {
            "股票代號": TW.code,
            "交易日期": LATER,
            "交易所": "TWSE",
            "幣別": "TWD",
            "市場時區": "Asia/Taipei",
            "行情時段": "一般交易日K",
            "資料來源": "FinMind",
            "價格調整方式": quotes.ADJUST["FinMind"],
            "原始檔": "fiction",
            "開盤價": 12,
            "收盤價": 12,
            "最高價": 12,
            "最低價": 11,
            "成交量": 7,
        }
        self.info = {
            "代號": TW.code,
            "指定日": LATER,
            "市場時段": "已收盤",
            "交易所": "TWSE",
            "來源": "FinMind",
            "指定日結果": {"收盤價": 12},
            "預期交易日": [NEXT, LATER],
            "行情快取日": [],
            "日期異常": {},
            "資料品質": {
                "全期": {"價格": {}},
                "逐日": {LATER: {"價格": {"等級": "A", "原因": "一致"}}},
            },
            "調整行情": {"狀態": "限制", "生效日": {}},
            "證交所日K": {LATER: self.bar | {"成交量": 8}},
        }
        self.report = {
            "標的": [self.info],
            "衝突紀錄": [
                {"代號": TW.code, "交易日期": LATER, "類別": "成交量", "處理狀態": "OPEN"}
            ],
        }

    def price(self):
        with (
            patch.object(quotes, "saved"),
            patch.object(quotes, "match"),
        ):
            return quotes.price(None, None, self.report, [self.bar], self.asset, LATER)

    def test_volume_only_not_price(self):
        self.assertEqual(self.price().approved(LATER), 12)
        self.assertEqual(self.report["衝突紀錄"][0]["處理狀態"], "OPEN")

    def test_price_conflict(self):
        self.report["衝突紀錄"][0]["類別"] = "價格"
        with self.assertRaises(Invalid):
            self.price()

    def test_mismatched_peer(self):
        self.info["證交所日K"][LATER]["收盤價"] = 11
        with self.assertRaises(Invalid):
            self.price()

    def test_adjusted_not_substituted(self):
        self.bar["價格調整方式"] = "分割與股息調整"
        with self.assertRaises(Invalid):
            self.price()

    def test_before_close(self):
        self.info["市場時段"] = "盤中"
        with self.assertRaises(Invalid):
            self.price()

    def test_reused_cache(self):
        self.info["行情快取日"] = [LATER]
        with self.assertRaises(Invalid):
            self.price()

    def test_missing_action_evidence(self):
        self.info["調整行情"]["狀態"] = "暫停"
        self.assertIsNone(self.price().approved(LATER))

    def test_forged_fx_grade(self):
        row = {
            "交易日期": LATER,
            "資料來源": "中央銀行",
            "貨幣對": "USD/TWD",
            "每美元新台幣": 31,
            "原始檔": "a" * 64 + ".raw",
        }
        s = {"指定日": LATER, "指定日結果": row}
        s["資料品質"] = quotes.quality.assess_fx(s, [row])
        with (
            patch.object(quotes, "saved"),
            patch.object(quotes, "check_file"),
            patch.object(quotes, "raw_bytes"),
        ):
            fx = quotes.exchange(Path("."), None, {"匯率": s}, [row], LATER)
            self.assertEqual(fx.grade, "C")
            self.assertIsNone(fx.approved(LATER))
            s["資料品質"]["逐日"][LATER]["匯率"]["等級"] = "A"
            with self.assertRaises(Invalid):
                quotes.exchange(Path("."), None, {"匯率": s}, [row], LATER)

    def test_reject_batch_traversal(self):
        with self.assertRaises(Invalid):
            quotes.load_market(Path("."), "../private", LATER)

    def test_us_same_day_original_and_volume_difference(self):
        asset = CAT[US.code]
        self.bar.update(
            股票代號=asset.code,
            交易所=asset.exchange,
            幣別=asset.currency,
            市場時區=asset.zone,
            資料來源=quotes.TD,
            價格調整方式=quotes.ADJUST[quotes.TD],
        )
        left = self.bar
        right = self.bar | {"資料來源": quotes.YF, "成交量": 9, "原始檔": "fiction-2"}
        self.info.update(
            代號=asset.code,
            交易所=asset.exchange,
            來源=quotes.TD,
            美股交叉驗證={"逐日": {LATER: {quotes.TD: left, quotes.YF: right}}},
        )
        self.report["衝突紀錄"][0]["代號"] = asset.code
        db_mock = Mock()
        db_mock.execute.return_value.fetchone.return_value = (json.dumps(right),)
        with (
            patch.object(quotes, "saved"),
            patch.object(quotes, "match"),
        ):
            q = quotes.price(None, db_mock, self.report, [left], asset, LATER)
            self.assertEqual(q.approved(LATER), 12)
            db_mock.execute.return_value.fetchone.return_value = None
            with self.assertRaises(Invalid):
                quotes.price(None, db_mock, self.report, [left], asset, LATER)
