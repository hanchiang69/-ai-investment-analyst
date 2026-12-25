"""行情更新回歸。所有回應、交易與檔案均在隔離環境中合成。"""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from analyst import __main__ as app
from analyst import accept
from analyst.model import Problem
from analyst.pipeline import Pipeline
from analyst.portfolio import __main__ as cli
from analyst.portfolio import database, pricing
from analyst.sources import FM, Client
from analyst.store import Store
from analyst.updates import HistoryCheck
from analyst.us import TD, YF
from tests.test_us import NVDA, VOO, reply
from tests.test_valuation import BASE, CAT, LATER, market
from tests.test_valuation import DAY as OPENING
from tests.update_sim import DAY, DIM, END, NOW, NYSE, Simulation, response


class Requests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        with patch("analyst.sources.os.getenv", return_value=""):
            self.c = Client(self.root / "raw")
        self.c.session.close()
        self.c.session = Mock()
        self.c.td = "synthetic-only"
        self.db = Store(":memory:")
        self.addCleanup(self.db.close)
        self.days = sorted(NYSE)[-2:]
        self.obj = reply(NVDA, self.days)
        self.c.session.get.return_value = response(self.obj)
        for mock in [
            patch("analyst.sources.time.sleep"),
            patch("analyst.sources.utc", return_value=NOW.isoformat()),
        ]:
            mock.start()
            self.addCleanup(mock.stop)

    def fetch(self):
        return self.c.bars(TD, NVDA, *self.days)

    @property
    def stats(self):
        return self.c.update.stats[TD]

    def test_same_request_in_batch(self):
        a = self.fetch()
        a[0][1]["收盤價"] = 0
        self.assertEqual(self.fetch()[0][1]["收盤價"], 10)
        self.assertEqual(
            (len(self.c.audit), self.stats["請求"], self.stats["避免重複"], self.stats["下載筆數"]),
            (1, 1, 1, 2),
        )

    def test_parameter_identity(self):
        opts = dict(symbol="NVDA", start_date="2026-10-06", adjust="none", prepost="false")
        get = lambda params: self.c.get("人工", DIM, params)
        get(opts)
        get(dict(reversed(list(opts.items()))))
        for change in (
            dict(symbol="VOO"),
            dict(start_date=DAY),
            dict(adjust="all"),
            dict(interval="5min"),
        ):
            get(opts | change)
        self.assertEqual((self.stats["請求"], self.stats["命中"]), (5, 1))

    def test_session_isolation(self):
        for m in ("false", "true", "false"):
            self.c.get("人工", DIM, dict(prepost=m))
        self.assertEqual(self.stats["請求"], 2)

    def test_provider_scope(self):
        self.c.get("人工", DIM)
        self.c.session.get.return_value = response(dict(status=200, data=[]))
        self.c.get("人工", FM)
        self.assertEqual(self.c.session.get.call_count, 2)

    def test_scope_ends_with_batch(self):
        for _ in range(2):
            Pipeline(self.c, self.db, NOW, True)
            self.fetch()
        self.assertEqual(self.c.session.get.call_count, 2)

    def test_missing_raw_requires_new_download(self):
        path = self.c.directory / self.fetch()[0][2]["原始檔"]
        path.unlink()
        self.fetch()
        self.assertEqual(self.stats["請求"], 2)
        self.assertTrue(path.exists())

    def test_corruption_is_not_overwritten(self):
        path = self.c.directory / self.fetch()[0][2]["原始檔"]
        path.write_bytes(b"corrupt")
        with self.assertRaises(Problem):
            self.fetch()
        self.assertEqual(self.stats["失敗"], 1)
        self.assertEqual(path.read_bytes(), b"corrupt")

    def test_limit_http(self):
        self.c.session.get.return_value = response({}, 429)
        for a in [NVDA, VOO]:
            with self.assertRaisesRegex(Problem, "429"):
                self.c.bars(TD, a, *self.days)
        self.assertEqual(
            (self.stats["請求"], self.stats["失敗"], self.stats["受限略過"]), (1, 1, 1)
        )

    def test_limit_body(self):
        self.c.session.get.return_value = response(dict(status="error", code=429))
        with self.assertRaisesRegex(Problem, "額度"):
            self.fetch()
        with self.assertRaisesRegex(Problem, "429"):
            self.fetch()
        self.assertEqual(self.stats["重試"], 0)
        self.assertEqual(self.stats["成功"], 0)
        self.assertIsNone(self.stats["實扣額度"])

    def test_transient_errors(self):
        self.c.session.get.side_effect = [requests.Timeout(), response({}, 503), response(self.obj)]
        self.fetch()
        self.fetch()
        self.assertEqual(
            [self.stats[k] for k in ("請求", "成功", "失敗", "重試", "命中")], [3, 1, 2, 2, 1]
        )
        self.assertEqual([r["HTTP"] for r in self.c.audit], [503, 200])

    def test_timeout_not_cached(self):
        self.c.session.get.side_effect = requests.Timeout()
        with self.assertRaises(Problem):
            self.fetch()
        self.assertEqual((self.stats["重試"], self.stats["失敗"]), (2, 3))
        self.assertFalse(self.c.update.memo)

    def test_stale_issuer_still_checked(self):
        self.obj["meta"]["symbol"] = "VOO"
        self.c.session.get.return_value = response(self.obj)
        for _ in range(2):
            with self.assertRaisesRegex(Problem, "標的"):
                self.fetch()
        self.assertEqual(self.stats["成功"], 1)
        self.assertEqual(self.stats["避免重複"], 1)

    def test_identity_not_in_report(self):
        self.fetch()
        text = json.dumps(self.c.update.snapshot())
        self.assertNotIn(self.c.td, text)
        self.assertNotIn("apikey", text)
        self.assertNotIn("https://", text)

    def test_missing_or_nonregular_contract(self):
        p = Pipeline(self.c, self.db, NOW)
        self.c.yahoo = Mock(side_effect=Problem("測試"))
        p.series(NVDA, self.days, {}, {"指定日": DAY})
        row = self.db.load("K", NVDA.code, TD, DAY, DAY)[DAY]
        check = HistoryCheck(self.c.directory)
        self.assertTrue(check.valid("日K", NVDA, TD, DAY, row))
        for k, v in [
            ("日線請求", None),
            ("價格調整方式", "調整"),
            ("行情時段", "盤後"),
            ("原始檔", "../fake.raw"),
            ("股票代號", "VOO"),
            ("資料來源", YF),
            ("交易日期", self.days[0]),
        ]:
            self.assertFalse(check.valid("日K", NVDA, TD, DAY, row | {k: v}))

    def test_action_index_wrong_day(self):
        from analyst.adjustments import DIVIDEND, action_response

        self.c.session.get.return_value = response(dict(status=200, data=[]))
        p = Pipeline(self.c, self.db, NOW)
        _, ref = action_response(p, DIVIDEND, data_id="0050")
        old = ref | {"資料擷取時間": (NOW - timedelta(days=1)).isoformat()}
        self.db.save("公司行動索引", "0050", DIVIDEND + "//", {"2026-12-20": old})
        p = Pipeline(self.c, self.db, NOW)
        self.assertEqual(action_response(p, DIVIDEND, data_id="0050")[1], ref)
        self.assertEqual(self.c.session.get.call_count, 2)

    def test_cannot_repeat_across_runs(self):
        p = Pipeline(self.c, self.db, NOW)
        p.history = HistoryCheck(self.c.directory)
        with self.assertRaises(Problem):
            p.run(END)
        self.c.session.get.assert_not_called()

    def test_invalid_response_is_counted_but_not_cached(self):
        self.c.session.get.return_value = response("not JSON")
        with self.assertRaises(Problem):
            self.fetch()
        self.assertEqual((self.stats["筆數不明回應"], self.stats["失敗"]), (1, 1))
        self.assertFalse(self.c.update.memo)
        self.assertEqual(len(self.c.audit), 1)

    def test_missing_fx_no_fallback_to_old_target(self):
        p = Pipeline(self.c, self.db, NOW)
        self.db.save("匯率", "USD/TWD", "中央銀行", {DAY: {"每美元新台幣": 30}})
        self.c.fx_page = Mock(side_effect=Problem("失敗"))
        p.fx(DAY)
        self.assertNotIn("每美元新台幣", p.report["匯率"]["指定日結果"])
        self.assertEqual(len(self.db.load("匯率", "USD/TWD", "中央銀行", DAY, DAY)), 1)

    def test_cyclic_pages(self):
        from analyst.sources import CBC

        p = Pipeline(self.c, self.db, NOW)
        self.c.fx_page = Mock(return_value=([], CBC))
        p.fx(DAY)
        self.assertEqual(self.c.fx_page.call_count, 1)
        self.assertIn("分頁重複", p.report["警示"][0])

    def test_same_sqlite_payload_not_replaced(self):
        data = {DAY: {"模擬": True}}
        self.db.save("法人", "虛構", "FinMind", data)
        before = self.db.db.total_changes
        self.db.save("法人", "虛構", "FinMind", data)
        self.assertEqual(self.db.db.total_changes, before)


class Batch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        sim = Simulation(Path(tmp.name))
        cls.addClassCleanup(sim.db.close)

        def run(**kwargs):
            r = sim.run(**kwargs)
            return r, sim.bars, sim.grades, sim.indicators, sim.writes

        cls.first = run(end=END - timedelta(days=1))
        cls.inc = run()
        cls.same = run(repeat=True)
        cls.month = run(recheck="2026-10")
        cls.full = run(refresh=True)
        sim.changed = True
        cls.revised = run(recheck="2026-10")
        sim.action = True
        cls.event = run(recheck="2026-12")
        cls.expired = run(advance=30)
        sim.failure = "額度"
        cls.limited = run(advance=30)
        sim.failure = "主來源"
        cls.stale = run(advance=30)
        cls.old = sim.db.load("K", "0050", "FinMind", DAY, DAY)
        cls.md = (sim.folder / "品質報告.md").read_text(encoding="utf-8")

    def test_full_matches_incremental(self):
        for batch in (self.inc, self.same, self.month):
            self.assertEqual(batch[1:3], self.full[1:3])
            self.assertEqual(
                [(x["結果"], x["使用"], x["等級"]) for x in batch[3]],
                [(x["結果"], x["使用"], x["等級"]) for x in self.full[3]],
            )
        self.assertEqual(len(self.inc[3]), 174)

    def test_no_anchor_shift(self):
        for batch in (self.inc, self.full, self.event):
            for k, v in self.first[0]["遞迴驗證"].items():
                self.assertTrue(v["固定起算日"])
                self.assertEqual(batch[0]["遞迴驗證"][k]["固定起算日"], v["固定起算日"])

    def test_recent_days_even_on_repeat(self):
        for batch in (self.inc, self.same):
            for source in (TD, YF):
                s = batch[0]["更新統計"]["來源"][source]
                self.assertEqual((s["請求"], s["下載筆數"], s["重用日K"]), (2, 4, 496))
        self.assertEqual(self.same[0]["更新統計"]["來源"][TD]["避免重複"], 2)

    def test_month_and_force(self):
        for batch, hit in (
            (self.first, 0),
            (self.inc, 46),
            (self.month, 42),
            (self.full, 0),
            (self.expired, 0),
        ):
            counts = batch[0]["更新統計"]["來源"]["TWSE"]["快取分類"]["月表"]
            self.assertEqual(counts, dict(命中=hit, 未命中=50 - hit))
        self.assertLess(self.inc[4], self.full[4])

    def test_action_scope(self):
        for batch, n in (
            (self.inc, 1),
            (self.same, 5),
            (self.month, 0),
            (self.full, 0),
            (self.expired, 0),
        ):
            self.assertEqual(
                batch[0]["更新統計"]["來源"]["FinMind"]["快取分類"]["公司行動"]["命中"], n
            )

    def test_revision_recalculated(self):
        items = self.revised[0]["行情修訂"]
        self.assertEqual(
            {(x["來源"], x["原值"], x["新值"]) for x in items},
            {("TWSE", 10, 11), ("FinMind", 10, 11)},
        )
        self.assertNotEqual(self.revised[3], self.full[3])
        self.assertEqual(self.event[0]["行情修訂"], [])

    def test_action_changed(self):
        def ma20(batch):
            return next(r for r in batch[3] if r["股票代號"] == "0050" and r["指標"] == "MA20")

        self.assertEqual(ma20(self.revised)["使用"], "允許")
        self.assertEqual(ma20(self.event)["使用"], "暫停")
        self.assertEqual(self.event[0]["公司行動"][0]["類型"], "權")

    def test_no_upgrade_on_429(self):
        r = self.limited[0]
        self.assertEqual(r["嚴格驗收"], "未通過")
        for s in r["標的"][-2:]:
            self.assertNotEqual(s["收盤授權"]["使用"], "允許")
            self.assertEqual(s["來源"], YF)
            self.assertEqual(s["美股交叉驗證"]["未比對筆數"], 2)
            self.assertNotIn(TD, s["美股交叉驗證"]["逐日"][DAY])
        self.assertEqual(r["更新統計"]["來源"][TD]["請求"], 1)

    def test_stale_tw_not_new(self):
        for s in self.stale[0]["標的"][:4]:
            self.assertIn(DAY, s["行情快取日"])
            self.assertIn("僅有歷史快取", s["指定日結果"]["狀態"])
            self.assertNotEqual(s["收盤授權"]["使用"], "允許")
        self.assertIn(DAY, self.old)
        self.assertIn("本批行情更新統計", self.md)
        self.assertIn("實扣額度", self.md)


class Offline(unittest.TestCase):
    def test_no_market_client(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Client, "__init__", side_effect=AssertionError) as network,
            patch("requests.Session.request", side_effect=AssertionError) as send,
            redirect_stdout(io.StringIO()),
        ):
            book = database.Ledger(Path(tmp), "simulation", catalog=CAT)
            book.create()
            book.initialize([BASE], OPENING)
            opts = ["--date", LATER, "--run", "chosen"]
            with patch.object(cli, "Ledger", return_value=book):
                for command in ["view", "journal", "balances", "check"]:
                    self.assertEqual(cli.main([command, "--simulation"]), 0)
                with patch.object(pricing, "load_market", return_value=market()):
                    for cmd in ("value", "export"):
                        self.assertEqual(cli.main([cmd, "--simulation", *opts]), 0)
                (path,) = book.private("exports").iterdir()
                self.assertEqual(cli.main(["verify-export", "--simulation", path.name]), 0)
                self.assertEqual(cli.main(["value", "--simulation", *opts, "--data-dir", tmp]), 1)
            self.assertFalse(accept.options([]).fetch)
            with (
                patch.object(app, "load_dotenv", side_effect=AssertionError),
                patch.object(app, "diagnose", return_value=0),
            ):
                self.assertEqual(app.main(["--diagnose-us"]), 0)
            network.assert_not_called()
            send.assert_not_called()
