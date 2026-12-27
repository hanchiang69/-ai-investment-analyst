"""單一指令實機驗收。離線讀取現有批次，只有 --fetch 會啟動行情程序。"""

import argparse
import hashlib
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path

from . import accept_replay as replay
from . import accept_report as output
from . import accept_trace as trace
from .model import Problem
from .verify import TARGET, check, verify

VERSION = "0.5.0-dev.6"
PROJECT = Path(__file__).resolve().parents[1]
HELP = """單一指令實機驗收（預設離線）
python -m analyst.accept --data-dir data/v02-accept --date 2026-12-17
  --run 批次目錄名稱    指定舊批次，預設最新，絕不自動退回上一批
  --baseline 驗收批號  比對同一行情批次的既有離線驗收，須指定 --run
  --fetch              明確連網執行一般增量行情，會更新行情庫，不能和 --run 並用
  --data-dir 目錄       既有行情目錄，預設 data
  --date 指定日         嚴格驗收目前只支援 2026-12-17
結果寫入專案 data/acceptance-reports，0 通過，2 未通過或證據不足，1 執行或核對錯誤。"""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("參數錯誤")


def options(args):
    p = Parser(add_help=False, allow_abbrev=False)
    p.add_argument("--data-dir", type=Path, default=Path("data"))
    p.add_argument("--date", default=TARGET)
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--fetch", action="store_true")
    mode.add_argument("--run")
    p.add_argument("--baseline")
    opts = p.parse_args(args)
    if date.fromisoformat(opts.date).isoformat() != opts.date or (
        opts.run is not None and not replay.RUN.fullmatch(opts.run)
    ):
        raise ValueError("日期或批次格式錯誤")
    if opts.baseline is not None and (not opts.run or not replay.RUN.fullmatch(opts.baseline)):
        raise ValueError("基準批號不符")
    return opts


def offline_guard(event, args):
    """只掛載於離線命令列及隔離測試程序。"""
    if event in ("socket.connect", "socket.getaddrinfo", "socket.sendto"):
        raise PermissionError("離線驗收禁止連線")
    if event == "open" and args and isinstance(args[0], (str, bytes)):
        if Path(os.fsdecode(args[0])).name.lower().startswith(".env"):
            raise PermissionError("離線驗收禁止開啟設定檔")


def environment():
    allowed = (
        "PATH",
        "SystemRoot",
        "WINDIR",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "USERPROFILE",
        "HOME",
        "LOCALAPPDATA",
        "APPDATA",
        "PATHEXT",
        "SYSTEMDRIVE",
        "PROGRAMDATA",
        "LANG",
        "LC_ALL",
    )
    return {k: os.environ[k] for k in allowed if k in os.environ} | {
        "PIP_NO_INDEX": "1",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }


def command(args, *, timeout=120, cwd=PROJECT, capture=False, online=False):
    return subprocess.run(
        args,
        timeout=timeout,
        cwd=cwd,
        env=None if online else environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def git_state(git):
    """只排除 Git 能正規化、且整份文字檔由 LF 轉為 CRLF 的未暫存差異。"""
    status = ("status", "--porcelain=v1", "-z", "--untracked-files=normal")
    raw = git(*status)
    if raw is None:
        return None, False
    if not raw:
        return False, False
    # 保留狀態碼前導空格。暫存、未追蹤、刪除、重新命名或衝突一律算異動。
    records = raw.removesuffix(b"\0").split(b"\0")
    if not raw.endswith(b"\0") or not all(r.startswith(b" M ") for r in records):
        return True, False
    # 檔案長度改變時，status 可能僅依索引判為修改。要求 Git 實際比較內容，
    # 保留縮排、行末空白、最後一個換行及檔案模式，不刷新使用者的索引。
    normalized = git(
        "-c",
        "core.autocrlf=true",
        "-c",
        "diff.autoRefreshIndex=false",
        "diff",
        "--stat",
        "--no-ext-diff",
        "--no-textconv",
        "--no-color",
        "--",
    )
    if normalized is None:
        return None, False
    if normalized:
        return True, False
    # Git 的自動轉換也可能接受混合換行。再檢查每個候選檔的索引與工作樹格式。
    names = {r[3:] for r in records}
    eol = git("--literal-pathspecs", "ls-files", "--eol", "-z", "--", *map(os.fsdecode, names))
    if eol is None:
        return None, False
    matched = set()
    for row in eol.removesuffix(b"\0").split(b"\0"):
        fields, _, path = row.partition(b"\t")
        if fields.split()[:2] == [b"i/lf", b"w/crlf"]:
            matched.add(path)
    if matched != names:
        return True, False
    return False, True


def version():
    info = {
        "系統": {"win32": "Windows", "linux": "Linux", "darwin": "macOS"}.get(sys.platform, "其他"),
        "Python": ".".join(map(str, sys.version_info[:3])),
        "Commit": None,
        "未提交異動": None,
        "僅換行差異": False,
    }
    if sys.platform == "win32":
        info["系統"] = "Windows 11" if sys.getwindowsversion().build >= 22000 else "Windows"
    try:

        def git(*args):
            result = command(
                ["git", "-c", "core.fsmonitor=false", *args], cwd=PROJECT, capture=True, timeout=10
            )
            return result.stdout.rstrip(b"\r\n") if result.returncode == 0 else None

        if git("rev-parse", "--show-prefix") == b"":
            sha = git("rev-parse", "HEAD")
            if sha and re.fullmatch(rb"[a-f0-9]{40,64}", sha):
                info["Commit"] = sha.decode()
                info["未提交異動"], info["僅換行差異"] = git_state(git)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return info


class AcceptanceResult(unittest.TestResult):
    """報告只接收隔離案例的通過數，不讀取本機帳本。"""

    portfolio_passed = 0
    journal_passed = 0
    valuation_passed = 0
    exports_passed = 0
    evidence_passed = 0
    field_passed = 0
    native_passed = 0
    updates_passed = 0
    fees_passed = 0
    audit_passed = 0
    trace_passed = 0

    def addSuccess(self, test):
        super().addSuccess(test)
        if test.id().startswith("tests.test_trace."):
            self.trace_passed += 1
        elif test.id().startswith("tests.test_audit."):
            self.audit_passed += 1
        elif test.id().startswith("tests.test_fees."):
            self.fees_passed += 1
        elif test.id().startswith("tests.test_updates."):
            self.updates_passed += 1
        elif test.id().startswith("tests.test_native."):
            self.native_passed += 1
        elif test.id().startswith("tests.test_market_quality."):
            self.field_passed += 1
        elif test.id().startswith("tests.test_action_evidence."):
            self.evidence_passed += 1
        elif test.id().startswith("tests.test_exports."):
            self.exports_passed += 1
        elif test.id().startswith("tests.test_valuation."):
            self.valuation_passed += 1
        elif test.id().startswith("tests.test_journal."):
            self.journal_passed += 1
        elif test.id().startswith("tests.test_portfolio."):
            self.portfolio_passed += 1


def test_worker():
    """由隔離子程序回傳固定欄位，避免測試警示或 traceback 進入報告。"""
    sys.addaudithook(offline_guard)
    logging.disable(logging.CRITICAL)
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        suite = unittest.defaultTestLoader.discover(
            str(PROJECT / "tests"), top_level_dir=str(PROJECT)
        )
        result = AcceptanceResult()
        suite.run(result)
    failed = len(result.failures) + len(result.unexpectedSuccesses)
    errors = len(result.errors)
    skipped = len(result.skipped) + len(result.expectedFailures)
    cases = []
    for case, _ in result.failures + result.errors + result.skipped + result.expectedFailures:
        name = case.id()
        cases.append(
            name if re.fullmatch(r"tests\.test_\w+\.\w+\.test_\w+", name) else "無法辨識的測試"
        )
    data = dict(
        總數=result.testsRun,
        持股資料庫通過=result.portfolio_passed,
        交易管理通過=result.journal_passed,
        資產估值通過=result.valuation_passed,
        資產報告通過=result.exports_passed,
        公司行動證據通過=result.evidence_passed,
        逐欄驗證通過=result.field_passed,
        原幣報告通過=result.native_passed,
        更新效率通過=result.updates_passed,
        費用模型通過=result.fees_passed,
        整合審查通過=result.audit_passed,
        時間追蹤通過=result.trace_passed,
        失敗=failed,
        錯誤=errors,
        跳過=skipped,
        通過=max(0, result.testsRun - failed - errors - skipped),
        待查案例=cases,
    )
    print(json.dumps(data, ensure_ascii=True))
    return 0 if result.wasSuccessful() and result.testsRun else 1


def preflight(r):
    codes = r["結束碼"]
    python = [sys.executable, "-I", "-B", "-X", "utf8"]
    with step(r, "套件相依性"):
        result = command(
            python
            + ["-m", "pip", "--isolated", "--disable-pip-version-check", "--no-cache-dir", "check"]
        )
        codes["相依性"] = result.returncode
        check(result.returncode == 0, "相依性異常")
    with step(r, "隔離測試"):
        worker = "import sys;sys.path.insert(0,sys.argv[1]);from analyst.accept import test_worker;sys.exit(test_worker())"
        result = command(python + ["-c", worker, str(PROJECT)], capture=True, timeout=600)
        codes["測試"] = result.returncode
        stats = json.loads(result.stdout)
        counts = ("通過", "失敗", "錯誤", "跳過")
        check(
            all(type(stats[k]) is int and stats[k] >= 0 for k in (*counts, "總數"))
            and all(
                isinstance(t, str)
                and (t == "無法辨識的測試" or re.fullmatch(r"tests\.test_\w+\.\w+\.test_\w+", t))
                for t in stats["待查案例"]
            ),
            "測試摘要異常",
        )
        r["測試"] = {k: stats[k] for k in (*counts, "總數", "待查案例")}
        check(
            result.returncode == 0
            and stats["總數"] > 0
            and sum(stats[k] for k in counts) == stats["總數"]
            and not stats["失敗"]
            and not stats["錯誤"],
            "測試失敗",
        )
        if stats["跳過"]:
            raise replay.Missing("測試未全部執行")
        count = stats.get("持股資料庫通過")
        if type(count) is not int or not 38 <= count <= stats["通過"]:
            raise replay.Missing("缺少持股資料庫隔離測試證據")
        trades = stats.get("交易管理通過")
        if type(trades) is not int or trades < 56 or stats["通過"] - count - trades < 192:
            raise replay.Missing("交易管理或既有回歸測試證據不足")
        r["測試"]["持股資料庫通過"] = count
        r["測試"]["交易管理通過"] = trades
        pricing = stats.get("資產估值通過")
        if (
            type(pricing) is not int
            or pricing < 61
            or stats["通過"] - count - trades - pricing < 192
        ):
            raise replay.Missing("資產估值或既有回歸測試證據不足")
        r["測試"]["資產估值通過"] = pricing
        reports = stats.get("資產報告通過")
        if (
            type(reports) is not int
            or reports < 32
            or stats["通過"] - count - trades - pricing - reports < 192
        ):
            raise replay.Missing("資產報告或既有回歸測試證據不足")
        r["測試"]["資產報告通過"] = reports
        evidence = stats.get("公司行動證據通過")
        if (
            type(evidence) is not int
            or evidence < 26
            or stats["通過"] - count - trades - pricing - reports - evidence < 192
        ):
            raise replay.Missing("公司行動證據或既有回歸測試不足")
        r["測試"]["公司行動證據通過"] = evidence
        field = stats.get("逐欄驗證通過")
        if (
            type(field) is not int
            or field < 50
            or stats["通過"] - count - trades - pricing - reports - evidence - field < 192
        ):
            raise replay.Missing("缺少逐欄與時段測試或舊版回歸證據")
        r["測試"]["逐欄驗證通過"] = field
        native = stats.get("原幣報告通過")
        original = stats["通過"] - count - trades - pricing - reports - evidence - field
        if type(native) is not int or native < 35 or original - native < 192:
            raise replay.Missing("缺少原幣報告或既有回歸測試證據")
        r["測試"]["原幣報告通過"] = native
        efficiency = stats.get("更新效率通過")
        if type(efficiency) is not int or efficiency < 30 or original - native - efficiency < 192:
            raise replay.Missing("缺少行情更新或既有回歸證據")
        r["測試"]["更新效率通過"] = efficiency
        fees = stats.get("費用模型通過")
        if (
            type(fees) is not int
            or fees < 45
            or original - native - efficiency - fees < 192
            or stats["通過"] - fees < 520
        ):
            raise replay.Missing("缺少費用模型或既有回歸證據")
        r["測試"]["費用模型通過"] = fees
        audit = stats.get("整合審查通過")
        if (
            type(audit) is not int
            or audit < 20
            or stats["通過"] - audit < 565
            or original - native - efficiency - fees - audit < 192
        ):
            raise replay.Missing("缺少整合審查或既有回歸證據")
        r["測試"]["整合審查通過"] = audit
        tracing = stats.get("時間追蹤通過")
        if (
            type(tracing) is not int
            or tracing < 18
            or stats["通過"] - tracing < 585
            or original - native - efficiency - fees - audit - tracing < 192
        ):
            raise replay.Missing("缺少時間證據追蹤或既有回歸證據")
        r["測試"]["時間追蹤通過"] = tracing


def now():
    return datetime.now(timezone.utc)


@contextmanager
def step(r, label):
    started = time.monotonic()
    item = dict(步驟=label, 開始=now().isoformat(), 狀態="未通過")
    r["檢查"].append(item)
    try:
        yield item
    except replay.Missing:
        item["狀態"] = "證據不足"
        raise
    else:
        if item["狀態"] == "未通過":
            item["狀態"] = "通過"
    finally:
        item.update(結束=now().isoformat(), 秒數=round(time.monotonic() - started, 3))


def choose(opts, r, root):
    if opts.date != TARGET:
        raise replay.Missing("指定日期尚未支援嚴格驗收")
    before = replay.runs(root)
    if opts.fetch:
        with step(r, "連網增量行情") as status:
            result = command(
                [
                    sys.executable,
                    "-B",
                    "-X",
                    "utf8",
                    "-m",
                    "analyst",
                    "--date",
                    TARGET,
                    "--data-dir",
                    str(root),
                ],
                online=True,
                timeout=3600,
            )
            r["結束碼"]["一般模式"] = result.returncode
            check(result.returncode in (0, 2), "行情執行失敗")
            created = set(replay.runs(root)) - set(before)
            check(len(created) == 1, "無法確認新批次")
            if result.returncode == 2:
                status["狀態"] = "行情有待處理項目"
            r["行情產生Commit"] = r["環境"]["Commit"]
            return created.pop()
    if not before or (opts.run and opts.run not in before):
        raise replay.Missing("找不到要驗收的批次，未呼叫行情來源")
    return opts.run or before[-1]


def audit_database(db, report, proof):
    run = report["執行時間"]
    selected = db.execute(
        """SELECT a.code,a.start,w.start FROM ema_anchors a
        JOIN ema_windows w USING(code,version) WHERE w.run=? AND w.version=? ORDER BY a.code""",
        (run, report["技術指標版本"]),
    ).fetchall()
    check({x[0] for x in selected} == replay.SYMBOLS.keys(), "起算紀錄不完整")
    anchors = {}
    for code, start, recorded in selected:
        audit = report["遞迴驗證"][code]
        check(start == recorded == audit["固定起算日"], "起算日不符")
        anchors[code] = dict(
            固定起算日=output.day(start),
            沿用日數=output.number(audit["沿用日數"]),
            修訂日數=len(audit["修訂"]),
            修訂日=[output.day(v["日期"]) for v in audit["修訂"]],
        )
    return dict(行情庫完整性="通過", 品質庫完整性="通過", 起算紀錄=anchors, **proof)


def inspect(opts, r, temp):
    root = opts.data_dir.resolve()
    with step(r, "批次選擇"):
        batch = choose(opts, r, root)
        r["批次"] = batch
    folder = temp / "runs" / batch
    with step(r, "鎖定批次及兩庫唯讀快照"):
        report, hashes = replay.snapshot(root, batch, temp)
        r["來源版本"] = {k: report[k] for k in ("品質規則版本", "技術指標版本", "行情基礎版本")}
        r["輸出摘要"] = {p.name: h for p, h in hashes.items() if p.name in replay.FILES}
        r["行情"] = output.market(report)
    with step(r, "嚴格行情與原始證據核對") as status:
        proof = {}
        try:
            with redirect_stdout(io.StringIO()):
                strict = verify(temp, evidence=proof)
        except Problem as exc:
            if (
                opts.run
                and batch != replay.runs(root)[-1]
                and ("與資料庫不一致" in str(exc) or "月表與 SQLite 不符" in str(exc))
            ):
                raise replay.Missing("舊批次無法與現存快照核對，未改驗其他批次") from None
            raise
        r["結束碼"]["嚴格驗收"] = strict
        if not proof:
            r["嚴格資料一致性"] = "未通過"
            raise replay.Missing("行情完整性不足，嚴格驗收提前結束")
        status["狀態"] = "嚴格未通過" if strict else "通過"
    with step(r, "逐欄輸出、固定起點與衝突帳本"):
        check(
            all(
                s["日期順序正常"] and s["市場時段"] in ("已收盤", "盤後")
                for s in r["行情"]["標的"].values()
            ),
            "交易日或時段異常",
        )
        rows = replay.read_rows(folder, "日K")
        flows = replay.read_rows(folder, "法人")
        fx = replay.read_rows(folder, "匯率")
        check(len(rows) == r["行情"]["日K"] and len(fx) == r["行情"]["央行匯率"], "資料總數不符")
        check(
            len(flows) == sum(s["法人筆數"] or 0 for s in r["行情"]["標的"].values()),
            "法人筆數不符",
        )
        check(
            all(
                r["行情"]["標的"][s["代號"]]["實際"] == len(s["預期交易日"]) == s["預期筆數"]
                for s in report["標的"]
            ),
            "日數不符",
        )
        with closing(replay.read_db(temp / "quality.sqlite3")) as db:
            conflicts = output.ledger(db, report)
        with closing(replay.read_db(temp / "market.sqlite3")) as db:
            evidence = audit_database(db, report, proof)
        technical = output.technical(report)
        check(
            "\n".join(replay.indicators.render(report["技術指標"])).strip()
            in (folder / "品質報告.md").read_text(encoding="utf-8-sig"),
            "摘要指標不符",
        )
        r.update(資料庫=evidence, 技術指標=technical, 衝突追蹤=conflicts)
    with step(r, "全量、分段重播及延伸指標獨立核算"):
        with closing(replay.read_db(temp / "market.sqlite3")) as db:
            r["跨批對照"] = replay.previous(db, root, report, rows, temp)
            r["計算一致性"] = replay.compare(db, report, rows, temp)
    with step(r, "新舊授權隔離對照"):
        with closing(replay.read_db(temp / "market.sqlite3")) as db:
            r["授權對照"] = replay.authorization_delta(
                db,
                report,
                rows,
                temp,
                replay.read_rows(folder, "公司行動"),
                queries=trace.query_index(replay.journals(root, batch, report, hashes)),
            )
        delta = r["授權對照"]
        trace.review(delta)
        if opts.baseline:
            delta["證據追蹤"]["複核"] = "基準未核實，待人工複核"
            path = PROJECT / "data" / "acceptance-reports" / opts.baseline / "驗收明細.json"
            replay.regular(path)
            check(path.stat().st_nlink == 1, "驗收基準非獨立檔案")
            content = path.read_bytes()
            hashes[path] = hashlib.sha256(content).hexdigest()
            previous = json.loads(content)
            before = trace.baseline(previous, r, report)
            detail = delta["證據追蹤"]
            detail.update(
                基準批號=opts.baseline, 基準提交=previous["環境"]["Commit"], 基準SHA256=hashes[path]
            )
            trace.review(delta, before)
    with step(r, "估值用行情授權核對"):
        from .portfolio.quotes import load_market
        from .readiness import preflight

        market = load_market(temp, batch, TARGET)
        for s in report["標的"]:
            rule = preflight(s, ["價格"], TARGET, 1, 0)
            code = s["代號"]
            q = market.prices[code]
            check(
                market.coverage.get(code) == s["預期交易日"][0] and code in market.actions,
                "公司行動原文或批次涵蓋證據不足",
            )
            check(
                (code in market.original_approved)
                == (rule["使用"] == "允許" and s["來源"] != "yfinance"),
                "估值用價格與授權不符",
            )
            check(
                (q.approved(TARGET) is not None)
                == (
                    code in market.original_approved
                    and (s["交易所"] == "TWSE" or r["授權對照"]["標的"][code]["收盤"] == "允許")
                ),
                "現行估值與批次原判定、逐欄隔離核對不符",
            )
        check(market.fx.grade == "C" and market.fx.approved(TARGET) is None, "央行匯率限制異常")
        r["估值授權"] = dict(
            公司行動核對=len(market.coverage),
            原批次核准=len(market.original_approved),
            原始收盤核准=sum(q.approved(TARGET) is not None for q in market.prices.values()),
            央行匯率="C 級限制，未換算",
        )
    with step(r, "原始資料未變更"):
        replay.unchanged(hashes)
        if not opts.run:
            check(replay.runs(root)[-1] == batch, "驗收中出現其他批次")
    r["日常可用性"] = output.choice(report["日常批次"], output.DAILY)
    r["嚴格資料一致性"] = "通過" if strict == 0 else "未通過"
    if not opts.fetch:
        r["說明"].append("離線批次的一般模式結束碼及產生時的 Git 版本未記錄，未從日常狀態推算。")
    if not r["環境"]["Commit"] or r["環境"]["未提交異動"] is None:
        raise replay.Missing("無法確認驗收工具的 Git 版本或工作目錄狀態")
    if not r["計算一致性"]["獨立核算項目"]:
        raise replay.Missing("沒有獲准的延伸指標可供獨立數值核算")
    if r["環境"]["未提交異動"]:
        r["說明"].append("驗收時工作目錄有未提交異動。")
    if strict:
        r["說明"].append("嚴格一致性未通過，請依來源、衝突和各項指標使用限制判讀。")


def execute(opts):
    r = {
        "工具版本": VERSION,
        "報告格式": 1,
        "模式": "連網增量" if opts.fetch else "離線",
        "指定日": opts.date,
        "批次": None,
        "開始": now().isoformat(),
        "環境": version(),
        "行情產生Commit": None,
        "功能驗收": "證據不足",
        "日常可用性": "證據不足",
        "嚴格資料一致性": "證據不足",
        "結束碼": dict(相依性=None, 測試=None, 一般模式=None, 嚴格驗收=None),
        "說明": [],
        "檢查": [],
    }
    try:
        preflight(r)
        with tempfile.TemporaryDirectory() as tmp:
            inspect(opts, r, Path(tmp).resolve())
        r["功能驗收"] = "通過"
        code = r["結束碼"]["嚴格驗收"]
    except replay.Missing as error:
        r["說明"].append(str(error))
        code = 2
    except Exception as error:
        failure = next((s for s in reversed(r["檢查"]) if s["狀態"] == "未通過"), None)
        stage = failure["步驟"] if failure else "報告建立"
        if stage == "嚴格行情與原始證據核對":
            r["結束碼"]["嚴格驗收"] = 1
        if isinstance(error, trace.RawMismatch):
            r["證據中止"] = dict(原因碼=trace.HASH, 原文SHA256=error.digest, 自動核准發布=False)
            r["說明"].append("原文雜湊不符，已停止重播，影響範圍待人工複核。")
        safe_codes = (
            "RAW_HASH_MISMATCH",
            "基準",
            "CSV",
            "SQLite",
            "交易日",
            "原始檔",
            "雜湊",
            "批次時間",
            "模擬來源",
            "指定日",
            "衝突",
            "種子",
            "起算",
            "前後段",
            "獨立數值",
            "增量",
            "指標",
            "版本",
            "資料庫",
            "實際行情",
        )
        category = (
            next((c for c in safe_codes if c in str(error)), None)
            if isinstance(error, Problem)
            else None
        )
        if isinstance(error, FileNotFoundError):
            category = "缺少必要檔案"
        if isinstance(error, subprocess.TimeoutExpired):
            category = "執行逾時"
        r["說明"].append(stage + "失敗，請檢查" + (category or "相依性、檔案及批次是否完整") + "。")
        r["功能驗收"] = "未通過"
        code = 1
    r["結束"] = now().isoformat()
    r["結束碼"]["驗收工具"] = code
    return r


def main(args):
    if args in (["-h"], ["--help"]):
        print(HELP)
        return 0
    try:
        opts = options(args)
    except ValueError:
        print("參數錯誤，請執行 python -m analyst.accept --help")
        return 1
    try:
        run = now().strftime(replay.RUN_FMT)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            r = execute(opts)
            md = output.write_report(PROJECT / "data" / "acceptance-reports", run, r)
        print(md)
        print("驗收報告目錄　data/acceptance-reports/" + run)
        return r["結束碼"]["驗收工具"]
    except Exception:
        print("未能安全建立報告，請檢查輸出目錄權限及資料格式。")
        return 1


if __name__ == "__main__":
    sys.addaudithook(offline_guard)
    sys.exit(main(sys.argv[1:]))
