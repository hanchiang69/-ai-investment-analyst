"""只在暫存目錄使用虛構帳本，包含災難復原、資料授權與匯出核對。"""

import csv
import io
import json
import sqlite3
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
from analyst.portfolio import exports as ex
from analyst.portfolio import pricing, statements
from analyst.portfolio.opening import Invalid
from tests.test_journal import FX
from tests.test_valuation import (
    BASE,
    BONUS,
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
    event,
    market,
    quote,
)


class Reports(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.book = db.Ledger(self.root, "simulation", catalog=CAT)
        self.book.create()
        self.book.initialize([BASE], DAY)
        self.parent = self.book.private("exports")

    def build(self, *markets, **options):
        return statements.build(self.book, list(markets) or [market()], **options)

    def write(self):
        return self.parent / ex.export(self.book, [market()])

    def revise(self, *lots):
        self.book.revise(lots, DAY, previous=1, reason="虛構版本")

    def cli(self, *args):
        out = io.StringIO()
        with redirect_stdout(out), patch.object(cli, "Ledger", return_value=self.book):
            code = cli.main(list(args))
        return code, out.getvalue()

    def test_bundle(self):
        self.book.post_many([*CASH, SELL])
        before = self.book.path.read_bytes()
        folder = self.write()
        ex.verify_export(self.book, folder.name)
        self.assertEqual(len(list(folder.iterdir())), 13)
        self.assertEqual(self.book.path.read_bytes(), before)
        self.assertFalse(self.book.private("valuations.sqlite3").exists())
        tables = json.loads((folder / ex.JSON).read_bytes())
        with closing(sqlite3.connect((folder / ex.SQL).as_uri() + "?mode=ro", uri=True)) as conn:
            for name, cols in statements.COLUMNS.items():
                rows = [tuple(r[k] for k in cols) for r in tables[name]]
                self.assertEqual(
                    conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid').fetchall(), rows
                )
                with (folder / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
                    reader = csv.reader(f)
                    self.assertEqual(next(reader), list(cols))
                    self.assertEqual(list(reader), [[v or "" for v in row] for row in rows])

    def test_empty_headers(self):
        folder = self.write()
        for name in ("交易明細", "現金分錄", "期間績效"):
            content = (folder / (name + ".csv")).read_bytes()
            self.assertTrue(content.startswith(b"\xef\xbb\xbf"))
            self.assertEqual(len(content.splitlines()), 1)

    def test_precision(self):
        self.revise(US)
        folder = self.write()
        row = json.loads((folder / ex.JSON).read_bytes())["持股總表"][0]
        self.assertEqual(row["平均成本"], US.avg_cost)
        self.assertEqual(row["股數"], US.quantity)
        self.assertIn(US.avg_cost, (folder / "持股總表.csv").read_text(encoding="utf-8-sig"))

    def test_zero_source(self):
        self.revise(TW)
        t = self.build()
        self.assertEqual(t["持股總表"][0]["剩餘成本"], "0")
        self.assertEqual(t["交易明細"], [])
        row = t["損益報告"][0]
        self.assertEqual((row["未實現損益"], row["股票股利股數"]), ("444", "0"))
        self.assertIsNone(row["剩餘成本報酬率"])
        self.assertIn("|不適用|", statements.markdown(t))

    def test_unknown_cost(self):
        self.revise(replace(BASE, avg_cost=None))
        t = self.build()
        self.assertIsNone(t["持股總表"][0]["平均成本"])
        self.assertIsNone(t["損益報告"][0]["未實現損益"])
        self.assertEqual(t["持股總表"][0]["原幣市值"], "1200")

    def test_dividends(self):
        self.book.post_many([*CASH, BONUS, replace(DIV, ref="dist", order=2)])
        t = self.build()
        row = t["損益報告"][0]
        self.assertEqual(
            [row[k] for k in ("股票股利股數", "現金股利毛額", "現金股利淨額", "原幣含息損益")],
            ["25", "30", "25", "525"],
        )
        self.assertEqual(t["組合總覽"][0]["台幣資產總額"], "1625")

    def test_current_revisions_only(self):
        entry = replace(DIV, ref="synthetic-reference")
        key = self.book.post(entry)
        new = self.book.correct(key, replace(entry, amount="40"), reason="虛構更正原因")
        self.book.cancel(self.book.post(SELL), reason="虛構撤銷原因")
        t = self.build()
        self.assertEqual(len(t["交易明細"]), 1)
        row = t["交易明細"][0]
        self.assertEqual(
            [row[k] for k in ("交易編號", "取代編號", "版次", "金額")],
            [str(new), str(key), "2", "40"],
        )
        self.assertEqual(t["現金分錄"][0]["交易編號"], str(new))
        data = json.dumps(t, ensure_ascii=False)
        for marker in (
            entry.ref,
            "虛構更正原因",
            "虛構撤銷原因",
            pricing.calculate(self.book, [market()])["帳本識別"],
        ):
            self.assertNotIn(marker, data)

    def test_future_records(self):
        self.book.post(replace(SELL, day=LATER))
        t = self.build(market(NEXT))
        self.assertEqual(t["交易明細"], [])
        self.assertEqual(t["現金分錄"], [])
        self.assertEqual(t["持股總表"][0]["股數"], "100")

    def test_fx_legs(self):
        self.book.post_many([cash("800"), CASH[1], FX])
        legs = self.build()["現金分錄"][-3:]
        self.assertEqual([r["現金增減"] for r in legs], ["-300", "-4", "9.5"])
        self.assertEqual([r["幣別"] for r in legs], ["TWD", "TWD", "USD"])
        self.assertTrue(all(r["外部流量"] == "否" for r in legs))

    def test_missing_cash(self):
        t = self.build()
        summary = t["組合總覽"][0]
        self.assertIsNone(summary["台幣資產總額"])
        self.assertEqual(summary["台幣已知項目小計"], "1200")
        self.assertTrue(all(r["比例百分點"] is None for r in t["資產配置"]))
        self.assertIn("無法確認", statements.markdown(t))

    def test_allocations(self):
        self.revise(BASE, FOREIGN)
        self.book.post_many(CASH)
        t = self.build(reserves={"TWD": D(30)})
        self.assertEqual(next(r["可用現金"] for r in t["幣別彙總"] if r["幣別"] == "TWD"), "70")
        for group in ({"持股", "現金"}, {"幣別"}, {"市場"}, {"類型"}):
            rows = [r for r in t["資產配置"] if r["分類"] in group]
            self.assertEqual(sum(D(r["金額"]) for r in rows), 5140)
            self.assertEqual({r["分母淨值"] for r in rows}, {"5140"})
            self.assertLess(abs(sum(D(r["比例百分點"]) for r in rows) - 100), D("1e-20"))

    def test_c_fx(self):
        self.revise(FOREIGN)
        self.book.post_many(CASH)
        t = self.build(replace(market(), fx=quote("31", level="C")))
        self.assertEqual(t["持股總表"][0]["原幣市值"], "120")
        self.assertIsNone(t["持股總表"][0]["台幣市值"])
        self.assertIsNone(t["組合總覽"][0]["台幣資產總額"])
        self.assertIsNone(t["組合總覽"][0]["每美元新台幣"])
        self.assertIn("未換算", statements.markdown(t))

    def test_block_price(self):
        for grade in ("B", "C", "D"):
            t = self.build(replace(market(), prices={TW.code: quote("15", level=grade)}))
            self.assertIsNone(t["持股總表"][0]["原幣市值"])
            self.assertTrue(t["持股總表"][0]["限制原因"])

    def test_period(self):
        self.book.post_many(CASH)
        t = self.build(market(DAY, tw="9"), market())
        self.assertEqual(t["期間績效"][0]["期間台幣損益"], "300")
        self.assertEqual(D(t["期間績效"][0]["時間加權報酬率"]), 30)
        self.assertEqual([r["日期"] for r in t["行情批次"]], [DAY, LATER])

    def test_no_twr(self):
        self.book.post_many([*CASH, event("存入", amount="80")])
        t = self.build(market(DAY), market())
        self.assertIsNone(t["期間績效"][0]["時間加權報酬率"])
        self.assertEqual(t["期間績效"][0]["期間台幣損益"], "0")
        self.assertTrue(t["期間績效"][0]["限制原因"])

    def test_restore_reproduces(self):
        self.book.post_many([*CASH, SELL])
        backup = self.book.backup()
        first = self.write()
        self.book.path.rename(self.book.private("isolated.sqlite3"))
        ex.verify_export(self.book, first.name)
        self.book.restore(backup)
        second = self.write()
        self.assertNotEqual(first, second)
        a, b = [json.loads((d / ex.JSON).read_bytes()) for d in (first, second)]
        for t in (a, b):
            del t["組合總覽"][0]["匯出時間"]
        self.assertEqual(a, b)

    def test_collision_does_not_replace(self):
        with (
            patch.object(ex.uuid, "uuid4", return_value=Mock(hex="0" * 32)),
            patch.object(db, "now", return_value="2025-05-04T00:00:00+00:00"),
        ):
            original = self.write()
            self.book.post(SELL)
            with self.assertRaises(Invalid):
                self.write()
        ex.verify_export(self.book, original.name)
        self.assertEqual(json.loads((original / ex.JSON).read_bytes())["交易明細"], [])
        self.assertEqual(list(self.parent.iterdir()), [original])

    def test_failure_cleanup(self):
        with (
            patch.object(ex, "verify_files", side_effect=Invalid("模擬失敗")),
            self.assertRaises(Invalid),
        ):
            self.write()
        self.assertFalse(list(self.parent.iterdir()))

    def test_extra_file(self):
        folder = self.write()
        (folder / "unexpected").touch()
        with self.assertRaises(Invalid):
            ex.verify_export(self.book, folder.name)

    def test_digest(self):
        folder = self.write()
        (folder / ex.JSON).write_bytes(b"{}")
        with self.assertRaisesRegex(Invalid, "完整性"):
            ex.verify_export(self.book, folder.name)

    def tamper(self, name, change):
        folder = self.write()
        path = folder / name
        change(path)
        index = folder / ex.MANIFEST
        values = json.loads(index.read_bytes())
        values[name] = ex.digest(path)
        index.write_text(json.dumps(values), encoding="utf-8")
        with self.assertRaises(Invalid):
            ex.verify_export(self.book, folder.name)

    def test_schema_tamper(self):
        def change(p):
            with closing(sqlite3.connect(p)) as c, c:
                c.execute("CREATE INDEX other ON 持股總表(股數)")

        self.tamper(ex.SQL, change)

    def test_json_duplicate(self):
        def repeat(p):
            data = p.read_text(encoding="utf-8")
            p.write_text(data.replace("{", '{"持股總表":[],', 1), encoding="utf-8")

        self.tamper(ex.JSON, repeat)

    def test_csv_mismatch(self):
        self.tamper(
            "持股總表.csv", lambda p: p.write_bytes(p.read_bytes().replace(b"00DEMO", b"OTHER"))
        )

    def test_md_mismatch(self):
        self.tamper(ex.MD, lambda p: p.write_bytes(b"other"))

    def test_db_mismatch(self):
        def change(p):
            with closing(sqlite3.connect(p)) as c, c:
                c.execute("UPDATE 持股總表 SET 股數='25'")

        self.tamper(ex.SQL, change)

    def test_wrong_mode(self):
        self.tamper(
            ex.JSON,
            lambda p: p.write_bytes(p.read_bytes().replace("模擬".encode(), "真實".encode())),
        )

    def test_no_outbound_paths(self):
        for cmd in (
            ["verify-export", "--simulation", "../private-file"],
            ["export", "--simulation", "--save"],
            ["export", "--simulation", "--output", "private-file"],
        ):
            code, msg = self.cli(*cmd)
            self.assertEqual(code, 1)
            self.assertNotIn("private-file", msg)
        self.assertFalse(self.parent.exists())

    def test_cloud_folder_rejected(self):
        book = db.Ledger(self.root / "OneDrive - Example", "simulation", catalog=CAT)
        with self.assertRaisesRegex(Invalid, "同步"):
            ex.private_root(book)

    def test_cli(self):
        with patch.object(pricing, "load_market", side_effect=[market(DAY), market()]):
            code, msg = self.cli(
                "export",
                "--simulation",
                "--date",
                LATER,
                "--run",
                "chosen",
                "--start",
                DAY,
                "first",
            )
        self.assertEqual(code, 0)
        (folder,) = self.parent.iterdir()
        self.assertIn(folder.name, msg)
        self.assertNotIn(TW.code, msg)
        self.assertNotIn("1200", msg.split("私人目錄")[0])
        self.assertEqual(self.cli("verify-export", "--simulation", folder.name)[0], 0)

    def test_formula_and_negative(self):
        for v in (" =1+2", "+2", "-cmd", "@x", "\t2", "\n3", "＝x"):
            self.assertEqual(ex.csv_value(v), "'" + v)
        self.assertEqual(ex.csv_value("-12.035"), "-12.035")
        self.assertEqual(ex.csv_value("00001"), "00001")
        self.assertEqual(ex.csv_value(None), "")

    def test_git_exclusion(self):
        (self.root / ".gitignore").write_bytes(
            (Path(__file__).resolve().parents[1] / ".gitignore").read_bytes()
        )
        self.assertEqual(
            accept.command(["git", "init", "--quiet", "--template="], cwd=self.root).returncode, 0
        )
        for name in (*ex.FILES, ex.MANIFEST):
            self.assertEqual(
                accept.command(["git", "check-ignore", "-q", name], cwd=self.root).returncode, 0
            )

    def test_missing_evidence(self):
        stats = dict(
            通過=347,
            總數=347,
            持股資料庫通過=38,
            交易管理通過=56,
            資產估值通過=61,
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
