"""v0.3 僅用合成案例和隔離資料庫，不連網、不開啟本機金鑰。"""

import io
import json
import os
import secrets
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from analyst import accept
from analyst import accept_replay as replay
from analyst import accept_report as reports
from analyst.indicators import snapshot
from analyst.model import Problem
from analyst.store import save_conflicts
from tests import test_extended
from tests.test_indicators import fixture

EARLY = "20261218T110000_000000Z"
LATEST = "20261218T120000_000000Z"
ENV = {"Commit": "a" * 40, "未提交異動": False, "系統": "Windows 11", "Python": "3.12.10"}


@unittest.skipUnless(shutil.which("git"), "需本機 Git")
class GitWorktree(unittest.TestCase):
    """建立獨立 Git 索引，不接觸使用者設定、遠端或實際專案檔案。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="換行 測試 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.git("init", "-q", "--template=")
        self.git("config", "core.autocrlf", "false")
        self.file = self.root / "行情 [1].py"
        self.other = self.root / "other.py"
        self.lf = b"def answer():\n    return 42\n"
        self.crlf = self.lf.replace(b"\n", b"\r\n")
        for f in (self.file, self.other):
            f.write_bytes(self.lf)
        self.git("add", "--all")
        self.git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "base")
        self.file.write_bytes(self.crlf)

    def git(self, *args):
        result = accept.command(["git", *args], cwd=self.root, capture=True)
        self.assertEqual(result.returncode, 0)
        return result.stdout

    def check_state(self, dirty, only_eol=False):
        with patch.object(accept, "PROJECT", self.root):
            env = accept.version()
        self.assertIsNotNone(env["Commit"])
        self.assertIs(env["未提交異動"], dirty)
        self.assertIs(env["僅換行差異"], only_eol)

    def test_lf_clean(self):
        self.file.write_bytes(self.lf)
        self.check_state(False)

    def test_crlf_text_only_and_no_git_writes(self):
        self.other.write_bytes(self.crlf)
        self.assertTrue(self.git("status", "--porcelain"))
        paths = [self.root / ".git" / name for name in ("index", "config")]
        before = [f.read_bytes() for f in paths]
        self.check_state(False, True)
        self.assertEqual([f.read_bytes() for f in paths], before)
        self.assertEqual(self.file.read_bytes(), self.crlf)

    def test_code_change_in_crlf(self):
        self.file.write_bytes(self.crlf.replace(b"42", b"43"))
        self.check_state(True)

    def test_whitespace_or_no_final_newline(self):
        for data in (
            self.crlf.replace(b"    ", b"\t"),
            self.crlf.replace(b"42", b"42 "),
            self.crlf.rstrip(),
            self.crlf + b"\r\n",
        ):
            self.file.write_bytes(data)
            self.check_state(True)

    def test_mixed_newlines(self):
        self.file.write_bytes(self.lf.replace(b"\n", b"\r\n", 1))
        self.check_state(True)

    def test_staged_change_even_if_worktree_restored(self):
        self.other.write_bytes(b"changed\n")
        self.git("add", "other.py")
        self.other.write_bytes(self.lf)
        self.check_state(True)

    def test_untracked_file(self):
        (self.root / "new.py").write_bytes(self.lf)
        self.check_state(True)

    def test_deleted_file(self):
        self.other.unlink()
        self.check_state(True)

    def test_binary_change(self):
        self.other.write_bytes(b"\x00A\n")
        self.git("add", "other.py")
        self.git(
            "-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "binary"
        )
        self.other.write_bytes(b"\x00A\r\n")
        self.check_state(True)


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="隔離 案例 ")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.opts = accept.options(["--data-dir", str(self.root)])
        self.r = {"結束碼": {}, "檢查": [], "環境": ENV.copy()}

    def test_default_offline_no_api(self):
        (self.root / "runs" / EARLY).mkdir(parents=True)
        with patch.object(accept, "command", side_effect=AssertionError):
            self.assertEqual(accept.choose(self.opts, self.r, self.root), EARLY)
            self.assertFalse(self.opts.fetch)

    def test_no_fallback_to_older_batch(self):
        for name in (EARLY, LATEST):
            (self.root / "runs" / name).mkdir(parents=True)
        (self.root / "runs" / EARLY / "品質報告.json").write_text("{}")
        self.assertEqual(accept.choose(self.opts, self.r, self.root), LATEST)
        self.opts.run = EARLY
        self.assertEqual(accept.choose(self.opts, self.r, self.root), EARLY)
        self.opts.run = "20261217T110000_000000Z"
        with self.assertRaises(replay.Missing):
            accept.choose(self.opts, self.r, self.root)

    def test_invalid_arguments_and_mutually_exclusive_modes(self):
        for args in (
            ["--date", "2026-02-29"],
            ["--run", "../raw"],
            ["--run", EARLY, "--fetch"],
            ["--fet"],
        ):
            with self.assertRaises(ValueError):
                accept.options(args)

    def test_failed_live_never_selects_old(self):
        (self.root / "runs" / EARLY).mkdir(parents=True)
        self.opts.fetch = True
        for code in (0, 1, 2):
            with (
                patch.object(accept, "command", return_value=Mock(returncode=code)),
                self.assertRaises(Problem),
            ):
                accept.choose(self.opts, self.r, self.root)
            self.assertEqual(self.r["結束碼"]["一般模式"], code)

    def test_new_batch_return_code(self):
        self.opts.fetch = True

        def fake(args, **kwargs):
            self.assertTrue(kwargs["online"])
            self.assertNotIn("--refresh", args)
            (self.root / "runs" / LATEST).mkdir(parents=True)
            return Mock(returncode=2)

        with patch.object(accept, "command", side_effect=fake):
            self.assertEqual(accept.choose(self.opts, self.r, self.root), LATEST)
            self.assertEqual(self.r["行情產生Commit"], ENV["Commit"])
            self.assertEqual(self.r["結束碼"]["一般模式"], 2)

    def test_unsupported_day_does_not_fetch(self):
        self.opts.date = "2026-12-16"
        self.opts.fetch = True
        with (
            patch.object(accept, "command", side_effect=AssertionError),
            self.assertRaises(replay.Missing),
        ):
            accept.choose(self.opts, self.r, self.root)

    def test_incomplete_run_reports_insufficient(self):
        with patch.object(accept, "version", return_value=ENV), patch.object(accept, "preflight"):
            r = accept.execute(self.opts)
        self.assertEqual(r["功能驗收"], "證據不足")
        self.assertEqual(r["結束碼"]["驗收工具"], 2)
        self.assertIsNone(r["結束碼"]["一般模式"])

    def test_early_strict_two_insufficient(self):
        with (
            patch.object(accept, "version", return_value=ENV),
            patch.object(accept, "preflight"),
            patch.object(accept, "choose", return_value=LATEST),
            patch.object(
                replay,
                "snapshot",
                return_value=({"品質規則版本": "1", "技術指標版本": "2", "行情基礎版本": "3"}, {}),
            ),
            patch.object(reports, "market", return_value={}),
            patch.object(accept, "verify", return_value=2),
        ):
            r = accept.execute(self.opts)
        self.assertEqual(r["嚴格資料一致性"], "未通過")
        self.assertEqual(r["功能驗收"], "證據不足")

    def test_distinct_verdicts(self):
        for strict in (0, 2):

            def completed(opts, r, temp):
                r["日常可用性"] = "可繼續，須遵守用途限制"
                r["嚴格資料一致性"] = "通過" if strict == 0 else "未通過"
                r["結束碼"]["嚴格驗收"] = strict

            with (
                patch.object(accept, "version", return_value=ENV),
                patch.object(accept, "preflight"),
                patch.object(accept, "inspect", side_effect=completed),
            ):
                r = accept.execute(self.opts)
            self.assertEqual(r["功能驗收"], "通過")
            self.assertEqual(r["結束碼"]["驗收工具"], strict)
            self.assertIsNone(r["結束碼"]["一般模式"])

    def test_empty_and_skipped_suites(self):
        for skip in [0, 1]:
            counts = dict(通過=0, 失敗=0, 錯誤=0, 跳過=skip, 總數=skip, 待查案例=[])
            with (
                patch.object(
                    accept,
                    "command",
                    side_effect=[Mock(returncode=0), Mock(returncode=0, stdout=json.dumps(counts))],
                ),
                self.assertRaises(Problem if not skip else replay.Missing),
            ):
                accept.preflight(self.r)

    def test_git_status_failure_never_clean(self):
        for responses in ([None], [b" M a\0", None], [b" M a\0", b"", None]):
            self.assertEqual(accept.git_state(Mock(side_effect=responses)), (None, False))

    def test_git_summary(self):
        with (
            patch.object(accept, "version", return_value=ENV.copy()),
            patch.object(accept, "preflight"),
        ):
            r = accept.execute(self.opts)
        for dirty, eol, label in (
            (False, False, "乾淨"),
            (False, True, "僅 LF／CRLF 換行差異"),
            (True, False, "有未提交異動"),
            (None, False, "無法確認"),
        ):
            r["環境"].update(未提交異動=dirty, 僅換行差異=eol)
            self.assertIn("Git 工作目錄　" + label, reports.summary(r))

    def test_no_git(self):
        with patch.object(accept, "command", side_effect=FileNotFoundError):
            self.assertIsNone(accept.version()["Commit"])

    def test_pip_failure_stops_before_fetch(self):
        self.opts.fetch = True
        with (
            patch.object(accept, "version", return_value=ENV),
            patch.object(accept, "command", return_value=Mock(returncode=1)) as call,
        ):
            r = accept.execute(self.opts)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(r["結束碼"]["驗收工具"], 1)
        self.assertEqual(r["功能驗收"], "未通過")

    def test_guard_and_child_environment(self):
        fake = secrets.token_hex(20)
        with patch.dict(
            os.environ, {"TWELVE_DATA_API_KEY": fake, "FINMIND_TOKEN": fake, "GITHUB_TOKEN": fake}
        ):
            self.assertNotIn(fake, repr(accept.environment()))
        for event, args in (
            ("socket.connect", ()),
            ("socket.getaddrinfo", ()),
            ("open", (".env",)),
            ("open", ("dir/.ENV.test",)),
        ):
            with self.assertRaises(PermissionError):
                accept.offline_guard(event, args)

    def test_three_files_and_terminal_hide_exception(self):
        fake = secrets.token_hex(16)
        stream = io.StringIO()
        with (
            patch.object(accept, "PROJECT", self.root),
            patch.object(accept, "version", return_value=ENV),
            patch.object(accept, "preflight", side_effect=ValueError(fake)),
            redirect_stdout(stream),
        ):
            self.assertEqual(accept.main([]), 1)
            self.assertEqual(accept.main(["--bad", fake]), 1)
        files = list((self.root / "data" / "acceptance-reports").glob("*/*"))
        self.assertEqual({p.name for p in files}, {"驗收摘要.md", "驗收明細.json", "驗收紀錄.log"})
        for text in [stream.getvalue()] + [p.read_text(encoding="utf-8-sig") for p in files]:
            self.assertNotIn(fake, text)
            self.assertNotIn(str(self.root), text)

    def test_secret_scan_precedes_any_write(self):
        with patch.object(accept, "version", return_value=ENV), patch.object(accept, "preflight"):
            r = accept.execute(self.opts)
        for marker in ("Authorization: Bearer ", "https://", "api_key=", ".env "):
            r["說明"] = [marker + secrets.token_hex(16)]
            with self.assertRaises(Problem):
                reports.write_report(self.root, LATEST, r)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_readonly_and_external_mutation(self):
        f = self.root / "庫.sqlite3"
        with closing(sqlite3.connect(f)) as db:
            db.execute("CREATE TABLE t(x)")
        h = {f: replay.file_hash(f)}
        with closing(replay.read_db(f)) as db, self.assertRaises(sqlite3.OperationalError):
            db.execute("INSERT INTO t VALUES(1)")
        replay.unchanged(h)
        f.write_bytes(b"broken")
        with self.assertRaises(Problem):
            replay.unchanged(h)

    def test_csv_fields_and_duplicates(self):
        (self.root / "日K.json").write_text(json.dumps([{"收盤價": 10}]), encoding="utf-8")
        f = self.root / "日K.csv"
        f.write_text("收盤價\n10\n", encoding="utf-8-sig")
        self.assertEqual(replay.read_rows(self.root, "日K")[0]["收盤價"], 10)
        for body in ("收盤價\n11\n", "收盤價,收盤價\n10,10\n", "收盤價\n"):
            f.write_text(body, encoding="utf-8-sig")
            with self.assertRaises((Problem, ValueError)):
                replay.read_rows(self.root, "日K")

    def test_reject_simulated_data(self):
        folder = self.root / "runs" / LATEST
        folder.mkdir(parents=True)
        for name in replay.FILES:
            (folder / name).write_text("{}", encoding="utf8")
        (folder / "品質報告.json").write_text(
            json.dumps(dict(執行時間="2026-12-18T12:00:00+00:00", 資料類型="隔離模擬")),
            encoding="utf8",
        )
        with self.assertRaisesRegex(Problem, "模擬"):
            replay.snapshot(self.root, LATEST, self.root / "副本")

    def test_history_is_distinct_from_batch(self):
        event = dict(
            代號="VOO",
            交易日期="2026-10-13",
            欄位="成交量",
            處理狀態="OPEN",
            數值一=100,
            數值二=99,
            等級="B",
            來源一="Twelve Data",
            來源二="yfinance",
            絕對差額="1",
            差異百分比="1.0",
            衝突編號="test",
        )
        events = [dict(event, 記錄時間=d) for d in ("1", "2", "3")]
        dbpath = self.root / "quality.sqlite3"
        save_conflicts(dbpath, events)
        report = dict(執行時間="2", 衝突紀錄=[events[1]])
        with closing(replay.read_db(dbpath)) as db:
            result = reports.ledger(db, report)
        self.assertEqual((result["本批事件數"], result["截至本批累計觀察數"]), (1, 2))
        with closing(sqlite3.connect(dbpath)) as db:
            db.execute("UPDATE data_conflicts SET status='CLOSED' WHERE observed_at='1'")
            with self.assertRaises(Problem):
                reports.ledger(db, report)


class Numbers(unittest.TestCase):
    def test_independent_error_and_limits(self):
        self.assertEqual(replay.reference([3] * 200, {}, {}), [])
        self.assertEqual(len(replay.reference([3] * 200, {}, {"MA120": "3.000000005"})), 1)
        with self.assertRaises(Problem):
            replay.reference([3] * 200, {}, {"MA120": "3.000000006"})

    def test_constant_signal_and_flat_bands(self):
        history = {d: {"收盤價": 5} for d in range(80)}
        expected = {k: "5.00000000" for k in test_extended.EMA + test_extended.BANDS}
        expected.update({k: "0.00000000" for k in test_extended.MACD})
        self.assertEqual(len(replay.reference([5] * 80, history, expected)), 8)

    def test_whitelist_trigger_and_no_open_ended_text(self):
        item = snapshot(*fixture(test_extended.CURVE))[0]
        hidden = secrets.token_hex(16)
        item.update(原因=hidden, 明細={"備註": hidden})
        self.assertNotIn(hidden, str(reports.indicator(item)))
        item["使用"] = "限制"
        with self.assertRaises(Problem):
            reports.indicator(item)
        item["結果"] = None
        item["指標"] = hidden
        with self.assertRaises(Problem):
            reports.indicator(item)

    def test_seed_and_replay_restrictions(self):
        case = test_extended.Persistence(methodName="test_250_day_roll_and_restart")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.batch(0, 65, real=True)
        case.batch(4, 69, real=True)
        report = case.report
        result = replay.compare(case.db.db, report, case.rows, case.root)
        self.assertEqual(result["一致項目"], len(report["技術指標"]))
        self.assertEqual(result["獨立核算項目"], 8)
        stats = reports.technical(report)
        ema = next(i for i in stats["逐項"] if i["指標"] == "EMA12")
        self.assertEqual(ema["固定起算日"], test_extended.DAYS[0])
        self.assertEqual(ema["種子日"], test_extended.DAYS[11])

    def test_replay_rejects_changed_result(self):
        case = test_extended.Persistence(methodName="test_250_day_roll_and_restart")
        case.setUp()
        self.addCleanup(case.doCleanups)
        case.batch(0, 80, real=True)
        case.report["技術指標"][0]["結果"] = "0"
        with self.assertRaises(Problem):
            replay.compare(case.db.db, case.report, case.rows, case.root)


class Evidence(unittest.TestCase):
    def test_no_previous_does_not_compare_current_to_itself(self):
        with closing(replay.Store(":memory:")) as store:
            result = replay.previous(store.db, None, {"執行時間": "2026-12-19"}, [], None)
            self.assertEqual(result["狀態"], "無同日同版前批")

    def test_earlier_missing_is_not_match(self):
        with tempfile.TemporaryDirectory() as tmp, closing(replay.Store(":memory:")) as store:
            root = Path(tmp).resolve()
            store.save_indicators(
                "2026-12-18T11:00:00+00:00",
                [],
                [
                    (
                        "2026-12-18T11:00:00+00:00",
                        "0050",
                        replay.indicators.VERSION,
                        replay.TARGET,
                        None,
                        {},
                        {},
                    )
                ],
            )
            result = replay.previous(store.db, root, {"執行時間": "2026-12-19"}, [], root)
            self.assertIn("證據不足", result["狀態"])

    def test_comparison_ignores_only_capture_metadata(self):
        s, rows = fixture(test_extended.CURVE)
        report = {"標的": [s], "公司行動": []}
        before = replay.comparison_inputs(report, rows, {})
        rows[0].update(資料擷取時間="稍後重查", 原始檔="不同檔名")
        self.assertEqual(before, replay.comparison_inputs(report, rows, {}))
        rows[0]["成交量"] += 1
        self.assertNotEqual(before, replay.comparison_inputs(report, rows, {}))
        rows[0]["成交量"] -= 1
        s["調整行情"]["狀態"] = "暫停"
        self.assertNotEqual(before, replay.comparison_inputs(report, rows, {}))

    def test_warmup_and_permission(self):
        s, rows = fixture(test_extended.CURVE)
        report = {"技術指標": snapshot(s, rows)}
        items = reports.technical(report)["逐項"]
        one = next(i for i in items if i["指標"] == "MACD訊號線")
        self.assertEqual((one["期間"], one["預熱"], one["最低日數"]), (26, 8, 34))
        self.assertEqual(one["欄位組"], "價格")
        self.assertEqual(len(items), 29)

    def test_untrusted_summary_and_future_timestamp(self):
        with self.assertRaises(Problem):
            reports.day("2026-12-18")
        with self.assertRaises(Problem):
            reports.number("credential" + secrets.token_hex(10))
        with self.assertRaises(Problem):
            reports.number(float("nan"))

    def test_block_injected_child_stats(self):
        body = dict(
            總數=1, 失敗=0, 錯誤=0, 通過=1, 跳過=0, 待查案例=["https://" + secrets.token_hex(18)]
        )
        record = {"結束碼": {}, "檢查": []}
        with (
            patch.object(
                accept,
                "command",
                side_effect=[Mock(returncode=0), Mock(returncode=0, stdout=json.dumps(body))],
            ),
            self.assertRaises(Problem),
        ):
            accept.preflight(record)
        self.assertNotIn("測試", record)
