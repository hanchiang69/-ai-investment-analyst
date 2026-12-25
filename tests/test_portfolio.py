"""僅使用一次性目錄與虛構標的，不讀取專案內的投資組合。"""

import csv
import io
import json
import secrets
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from analyst import accept, accept_report
from analyst.model import Asset
from analyst.portfolio import __main__ as cli
from analyst.portfolio import database as db
from analyst.portfolio.opening import (
    HEADER,
    SOURCES,
    Invalid,
    Lot,
    as_of,
    basis,
    decimal_text,
    prepare,
    read_csv,
)
from analyst.portfolio.schema import APP_ID, VERSION

CAT = {
    "00DEMO": Asset("00DEMO", "虛構基金", "TWSE", "ETF"),
    "FICT": Asset("FICT", "虛構公司", "NASDAQ", "股票"),
}
DAY = "2025-04-30"
TW = Lot("00DEMO", "37", "0", "TWD", "股票股利")
US = Lot("FICT", "3.125", "12.345678900123", "USD", "買入")


class Fields(unittest.TestCase):
    def test_zero_cost_not_null(self):
        b = basis(prepare([TW], CAT))[TW.code]
        self.assertEqual((b.status, b.known_cost), ("零成本", Decimal(0)))

    def test_all_unknown(self):
        for v in (None, "", "NULL", "未知"):
            b = basis(prepare([replace(US, avg_cost=v)], CAT))[US.code]
            self.assertIsNone(b.known_cost)
            self.assertEqual(b.status, "未知")

    def test_partial_unknown_no_estimate(self):
        b = basis(
            prepare(
                [
                    replace(TW, lot="known"),
                    replace(TW, lot="unknown", quantity="11", avg_cost=None),
                ],
                CAT,
            )
        )[TW.code]
        self.assertEqual(
            (b.status, b.quantity, b.known_quantity, b.known_cost), ("成本不完整", 48, 37, 0)
        )

    def test_positive_exact_cost(self):
        item = basis(prepare([US], CAT))[US.code]
        self.assertEqual(item.known_cost, Decimal("38.580246562884375"))
        self.assertEqual(item.status, "正成本")

    def test_mixed_zero_and_positive_initial_lots(self):
        items = prepare(
            [
                replace(TW, lot="a"),
                replace(TW, lot="b", source="買入", quantity="13", avg_cost="20.02"),
            ],
            CAT,
        )
        item = basis(items)[TW.code]
        self.assertEqual(
            (item.quantity, item.known_cost, item.status), (50, Decimal("260.26"), "正成本")
        )

    def test_reject_imprecise_or_invalid_money(self):
        for v in [
            1.5,
            True,
            "1E5",
            "NaN",
            "inf",
            "-1",
            "0.0000000000001",
            "9" * 19,
            "1,111",
            "=3+4",
        ]:
            with self.subTest(v=v), self.assertRaises(Invalid):
                decimal_text(v)
        self.assertEqual(decimal_text(Decimal("0.000000000001")), "0.000000000001")
        self.assertEqual(decimal_text("2020.00"), "2020")

    def test_sources(self):
        for source in SOURCES:
            self.assertEqual(prepare([replace(TW, source=source)], CAT)[0].source, source)
        self.assertEqual(prepare([replace(TW, source="一般買入")], CAT)[0].source, "買入")

    def test_invalid_lots(self):
        for changes in [
            dict(quantity=""),
            dict(quantity="0"),
            dict(quantity="0.5"),
            dict(fx="0"),
            dict(fx="1.5"),
            dict(tax="-2"),
            dict(currency="USD"),
            dict(source="猜測"),
            dict(code="BAD"),
            dict(lot="../x"),
        ]:
            with self.subTest(changes=changes), self.assertRaises(Invalid):
                prepare([replace(TW, **changes)], CAT)

    def test_repeated_keys_or_ambiguous_lots(self):
        for rows in ([], [TW, TW], [TW, replace(TW, lot="b")], [replace(TW, lot="a")] * 2):
            with self.assertRaises(Invalid):
                prepare(rows, CAT)

    def test_csv_validation_and_zero_padding(self):
        header = ",".join(HEADER[:5])
        row = "00DEMO,17,未知,TWD,股票移轉"
        self.assertEqual(read_csv([header, row], catalog=CAT)[0].code, "00DEMO")
        for lines in ([header, row + ",x"], [header, row, row], ["X", row], [header], []):
            with self.assertRaises(Invalid):
                read_csv(lines, catalog=CAT)

    def test_unknown_date_and_strict_iso(self):
        self.assertIsNone(as_of("未知"))
        for day in ("2025-02-29", "20250201", "", "2025/01/04"):
            with self.assertRaises(Invalid):
                as_of(day)


class PrivateBook(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="虛構 帳本 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.ledger = db.Ledger(self.root, "simulation", catalog=CAT)
        self.real = db.Ledger(self.root, "real", catalog=CAT)

    def start(self):
        self.ledger.create()
        self.ledger.initialize([TW, US], DAY)

    def test_no_implicit_book_or_mode(self):
        with self.assertRaises(Invalid):
            self.ledger.read()
        with self.assertRaises(Invalid):
            db.Ledger(self.root, "")
        self.assertFalse(self.ledger.directory.exists())

    def test_independent_databases(self):
        self.start()
        self.real.create()
        self.assertNotEqual(self.ledger.path, self.real.path)
        with self.real.open() as con:
            self.assertEqual(db.latest(con), 0)
        self.assertFalse((self.root / "data" / "market.sqlite3").exists())
        self.assertFalse((self.root / "data" / "quality.sqlite3").exists())

    def test_no_imaginary_activity(self):
        self.start()
        with self.ledger.open() as con:
            for table in (
                "events",
                "dividends",
                "trades",
                "actions",
                "cash_movements",
                "reserves",
                "daily_snapshots",
            ):
                self.assertEqual(con.execute("SELECT count(*) FROM " + table).fetchone()[0], 0)
            self.assertEqual(
                con.execute(
                    "SELECT source,avg_cost,fx,fee,tax FROM opening_lots WHERE code=?", (TW.code,)
                ).fetchone(),
                ("股票股利", "0", None, None, None),
            )
            self.assertEqual(
                con.execute(
                    "SELECT name,exchange,currency,kind FROM instruments WHERE code=?", (TW.code,)
                ).fetchone(),
                ("虛構基金", "TWSE", "TWD", "ETF"),
            )

    def test_text_affinity_and_unknown_values(self):
        self.ledger.create()
        self.ledger.initialize(
            [replace(TW, avg_cost=None), replace(US, fee="0", fx="30.05", tax=None)],
            None,
            method="CSV",
        )
        with self.ledger.open() as con:
            self.assertEqual(
                con.execute("SELECT as_of,input_method FROM opening_sets").fetchone(), (None, "CSV")
            )
            self.assertEqual(
                con.execute(
                    "SELECT typeof(quantity),avg_cost,typeof(avg_cost),fx,fee,tax FROM opening_lots WHERE code=?",
                    (US.code,),
                ).fetchone(),
                ("text", US.avg_cost, "text", "30.05", "0", None),
            )
        self.assertIsNone(self.ledger.read()[2][0].avg_cost)

    def test_reinit_and_reimport_rejected(self):
        self.start()
        for method in ("CSV", "手動"):
            with self.assertRaises(Invalid):
                self.ledger.initialize([US], DAY, method=method)
        with self.assertRaises(Invalid):
            self.ledger.create()
        self.assertEqual(self.ledger.read(), (1, DAY, (TW, US)))

    def test_revision_keeps_original(self):
        self.start()
        updated = replace(TW, quantity="65", avg_cost=None, source="股票移轉")
        self.assertEqual(self.ledger.revise([US, updated], None, previous=1, reason="修正批次"), 2)
        self.assertEqual(self.ledger.read(), (2, None, (updated, US)))
        self.assertEqual(self.ledger.read(1), (1, DAY, (TW, US)))
        with self.ledger.open() as con:
            self.assertEqual(
                con.execute(
                    "SELECT old_version,new_version,reason FROM audit_log ORDER BY id"
                ).fetchall(),
                [(None, 1, "初始庫存"), (1, 2, "修正批次")],
            )

    def test_stale_or_noop_revision(self):
        self.start()
        for rows, prev, reason in [([TW], 1, " "), ([US, TW], 1, "調換順序"), ([US], 2, "舊版本")]:
            with self.assertRaises(Invalid):
                self.ledger.revise(rows, DAY, previous=prev, reason=reason)
        self.assertEqual(self.ledger.read()[0], 1)

    def test_cli_revision_history(self):
        self.start()
        self.assertEqual(
            self.cli(
                ["revise", "--simulation"],
                [
                    "未知",
                    "00DEMO,17,未知,TWD,股票移轉",
                    "FICT,3.125,0,USD,股票股利",
                    "",
                    "更正股數",
                    "修正",
                ],
            )[0],
            0,
        )
        self.assertIn("更正股數", self.cli(["history", "--simulation"])[1])
        self.assertEqual(len(self.ledger.history()), 2)
        self.assertEqual(self.ledger.read(1), (1, DAY, (TW, US)))
        self.assertEqual(self.ledger.read()[2][0].avg_cost, None)
        self.assertIn("N/A", self.cli(["view", "--simulation", "--revision", "1"])[1])

    def test_stale_journal_blocks_new_book(self):
        self.ledger.directory.mkdir(parents=True)
        side = self.ledger.directory / "portfolio.sqlite3-wal"
        side.write_bytes(b"test")
        with self.assertRaises(Invalid):
            self.ledger.create()
        self.assertEqual(side.read_bytes(), b"test")
        self.assertFalse(self.ledger.path.exists())

    def test_cancel_manual_no_file(self):
        code, _ = self.cli(["init", "--simulation"], [DAY, "FICT,5,0,USD,買入", "", "取消"])
        self.assertEqual(code, 1)
        self.assertFalse(self.ledger.path.exists())

    def test_missing_fx_does_not_create_twd_cost(self):
        self.ledger.create()
        self.ledger.initialize([US], DAY)
        item = self.ledger.read()[2][0]
        self.assertEqual(item.avg_cost, US.avg_cost)
        self.assertIsNone(item.fx)
        self.assertIsNone(item.tax)
        self.assertIsNone(item.fee)

    def test_failed_batch_rolls_back(self):
        self.start()
        validate = self.ledger.validate
        calls = []

        def fail_after_inserts(conn, **kwargs):
            validate(conn, **kwargs)
            calls.append(db.latest(conn))
            if len(calls) == 2:
                raise Invalid("模擬寫入中斷")

        with (
            patch.object(self.ledger, "validate", side_effect=fail_after_inserts),
            self.assertRaises(Invalid),
        ):
            self.ledger.revise([TW], DAY, previous=1, reason="測試回滾")
        self.assertEqual(calls, [1, 2])
        self.assertEqual(self.ledger.read(), (1, DAY, (TW, US)))

    def test_block_if_later_events(self):
        self.start()
        with self.ledger.open(write=True) as con:
            con.execute(
                "INSERT INTO events(event_key,day,sequence,kind,currency,source,operation,recorded_at) VALUES ('test',?,1,'測試','USD','測試','新增',?)",
                (DAY, db.now()),
            )
        with self.assertRaises(Invalid):
            self.ledger.revise([TW], DAY, previous=1, reason="拒絕")

    def test_block_if_snapshot(self):
        self.start()
        with self.ledger.open(write=True) as con:
            con.execute(
                "INSERT INTO daily_snapshots VALUES (?,1,1,NULL,'測試','測試','未知',NULL,'{}',?)",
                (DAY, db.now()),
            )
        with self.assertRaises(Invalid):
            self.ledger.revise([TW], DAY, previous=1, reason="拒絕")

    def test_immutable_and_query_only(self):
        self.start()
        with self.ledger.open() as con, self.assertRaises(sqlite3.OperationalError):
            con.execute("DELETE FROM opening_sets")
        for stmt in [
            "DELETE FROM audit_log",
            "UPDATE opening_lots SET quantity='2'",
            "UPDATE opening_sets SET as_of=NULL",
            "INSERT INTO opening_lots SELECT revision,code,quantity,avg_cost,currency,source,'extra',fx,fee,tax FROM opening_lots",
        ]:
            with self.ledger.open(write=True) as con, self.assertRaises(sqlite3.IntegrityError):
                con.execute(stmt)
        self.assertEqual(self.ledger.read()[0], 1)

    def test_foreign_or_future_database(self):
        self.ledger.directory.mkdir(parents=True)
        with closing(sqlite3.connect(self.ledger.path)) as con:
            con.execute("CREATE TABLE observations(id INTEGER)")
        before = self.ledger.path.read_bytes()
        with self.assertRaises(Invalid):
            self.ledger.migrate()
        self.assertEqual(self.ledger.path.read_bytes(), before)
        self.real.create()
        with closing(sqlite3.connect(self.real.path)) as con:
            con.execute("PRAGMA user_version=999")
        with self.assertRaises(Invalid):
            self.real.migrate()

    def test_backup_and_restore_with_history(self):
        self.start()
        self.ledger.revise([US], DAY, previous=1, reason="測試備份")
        name = self.ledger.backup()
        with self.assertRaises(Invalid):
            self.ledger.restore(name)
        self.ledger.path.rename(self.root / "old.sqlite3")
        self.ledger.restore(name)
        self.assertEqual(self.ledger.read(), (2, DAY, (US,)))
        self.assertEqual(self.ledger.read(1), (1, DAY, (TW, US)))

    def test_wrong_mode_and_invalid_backup(self):
        self.start()
        name = self.ledger.backup()
        self.real.directory.mkdir(parents=True)
        destination = self.real.directory / name
        shutil.copyfile(self.ledger.directory / name, destination)
        with self.assertRaises(Invalid):
            self.real.restore(name)
        with self.assertRaises(Invalid):
            self.real.restore("../" + name)
        destination.write_bytes(b"damaged")
        with self.assertRaises(sqlite3.DatabaseError):
            self.real.restore(name)
        self.assertFalse(self.real.path.exists())

    def test_incomplete_schema(self):
        self.start()
        with closing(sqlite3.connect(self.ledger.path)) as con:
            con.execute("DROP TABLE reserves")
        with self.assertRaises(Invalid):
            self.ledger.read()

    def make_v1(self):
        self.ledger.directory.mkdir(parents=True)
        with closing(sqlite3.connect(self.ledger.path)) as con, con:
            con.execute(f"PRAGMA application_id={APP_ID}")
            db.upgrade(con, 0, 1)
            con.execute("INSERT INTO book VALUES(1,'fixture','simulation','test')")
            con.execute("INSERT INTO instruments VALUES ('FICT','虛構公司','NASDAQ','USD','股票')")
            con.execute("INSERT INTO opening_sets VALUES (1,NULL,'CSV','test')")
            con.execute(
                "INSERT INTO opening_lots VALUES (1,'FICT','7',NULL,'USD','買入','',NULL,NULL,NULL)"
            )
            con.execute(
                "INSERT INTO audit_log VALUES(1,'期初','opening','建立',NULL,1,'測試','test')"
            )

    def test_migrate_and_pre_upgrade_backup(self):
        self.make_v1()
        with self.assertRaises(Invalid):
            self.ledger.read()
        name = self.ledger.migrate()
        with closing(db.connect(self.ledger.directory / name)) as con:
            self.assertEqual(self.ledger.validate(con, allow_old=True), 1)
        with self.ledger.open() as con:
            self.assertEqual(self.ledger.validate(con), VERSION)
        self.assertIsNone(self.ledger.read()[2][0].avg_cost)
        self.assertIsNone(self.ledger.migrate())

    def test_failed_migration_rolls_back(self):
        self.make_v1()
        with (
            patch.object(db, "MIGRATIONS", (db.MIGRATIONS[0], ("CREATE TABLE tmp(id)", "INVALID"))),
            self.assertRaises(sqlite3.DatabaseError),
        ):
            self.ledger.migrate()
        with closing(db.connect(self.ledger.path)) as con:
            self.assertEqual(self.ledger.validate(con, allow_old=True), 1)

    def cli(self, args, lines=()):
        buf = io.StringIO()
        with (
            patch.object(cli, "PROJECT", self.root),
            patch.object(cli, "Ledger", return_value=self.ledger),
            patch("builtins.input", side_effect=lines),
            redirect_stdout(buf),
        ):
            code = cli.main(args)
        return code, buf.getvalue()

    def test_multiline_manual_entry(self):
        result, output = self.cli(
            ["init", "--simulation"],
            ["未知", "- 00DEMO／37／0／TWD／股票股利", "FICT／3.125／未知／USD／買入", "", "建立"],
        )
        self.assertEqual(result, 0)
        self.assertNotIn(US.code, output)
        self.assertEqual(self.ledger.read(), (1, None, (TW, replace(US, avg_cost=None))))
        self.assertNotIn(US.code, self.cli(["check", "--simulation"])[1])
        self.assertIn("零成本", self.cli(["view", "--simulation"])[1])

    def test_csv_round_trip_and_omission_guard(self):
        self.assertEqual(self.cli(["template", "--simulation"])[0], 0)
        path = self.ledger.directory / "opening.csv"
        with path.open("a", encoding="utf-8", newline="") as f:
            csv.writer(f).writerow(["FICT", "7", "未知", "USD", "買入", "", "", "", ""])
        self.assertEqual(self.cli(["import", "--simulation"], [DAY, "建立"])[0], 0)
        self.assertEqual(self.cli(["import", "--simulation"])[0], 1)
        self.assertEqual(
            self.cli(["revise", "--simulation"], [DAY, "00DEMO,11,0,TWD,股票股利", "", "取消"])[0],
            1,
        )
        self.assertEqual(self.ledger.read()[0], 1)
        self.assertEqual(self.cli(["template", "--simulation"])[0], 1)

    def test_cli_no_sensitive_error_or_auto_creation(self):
        marker = secrets.token_hex(16)
        code, out = self.cli(["init", "--simulation"], [DAY, marker + ",12,31,USD,買入", ""])
        self.assertEqual(code, 1)
        self.assertNotIn(marker, out)
        self.assertNotIn(str(self.root), out)
        self.assertFalse(self.ledger.path.exists())
        self.assertEqual(self.cli(["init"])[0], 1)

    def test_git_exclusion(self):
        (self.root / ".gitignore").write_bytes(
            (Path(__file__).resolve().parents[1] / ".gitignore").read_bytes()
        )
        result = accept.command(["git", "init", "--quiet", "--template="], cwd=self.root)
        self.assertEqual(result.returncode, 0)
        paths = [
            "data/portfolio/real/opening.csv",
            "data/portfolio/simulation/portfolio.sqlite3",
            "data/portfolio/real/backup-private.sqlite3",
            "data/portfolio/real/export.json",
            "opening.csv",
            "portfolio-export.csv",
            "portfolio.sqlite3-wal",
        ]
        result = accept.command(["git", "check-ignore", *paths], cwd=self.root, capture=True)
        self.assertEqual(len(result.stdout.splitlines()), len(paths))

    def test_summary_only_exposes_synthetic_count(self):
        marker = secrets.token_hex(16)
        record = dict(
            結束碼={},
            環境={"Commit": None, "系統": "Windows", "Python": "3.12", "未提交異動": False},
            指定日=DAY,
            批次=None,
            模式="離線",
            工具版本="測試",
            功能驗收="通過",
            日常可用性="測試",
            嚴格資料一致性="測試",
            說明=[],
        )
        stats = dict(通過=3, 總數=3, 錯誤=0, 失敗=0, 跳過=0, 持股資料庫通過=1, 私密=marker)
        record["測試"] = stats
        text = accept_report.summary(record)
        self.assertNotIn(marker, text)
        self.assertIn("虛構資料測試通過 1", text)

    def test_missing_portfolio_evidence(self):
        stats = dict(通過=2, 總數=2, 錯誤=0, 失敗=0, 跳過=0, 待查案例=[])
        with (
            patch.object(
                accept,
                "command",
                side_effect=[
                    unittest.mock.Mock(returncode=0),
                    unittest.mock.Mock(returncode=0, stdout=json.dumps(stats)),
                ],
            ),
            self.assertRaises(accept.replay.Missing),
        ):
            accept.preflight({"結束碼": {}, "檢查": []})
