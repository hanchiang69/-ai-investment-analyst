"""僅使用人工日線與模擬回應。日期沿用 Windows 驗收區間。"""

import hashlib
import io
import json
import os
import secrets
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from analyst.__main__ import export, parse_args
from analyst.diagnose import diagnose
from analyst.model import ASSETS, Problem, calendar, prices
from analyst.pipeline import Pipeline
from analyst.sources import Client
from analyst.store import Store
from analyst.twelve import MetadataError, decode
from analyst.us import CONFLICT, MATCH, SINGLE, SPLIT, TD, YF
from analyst.verify import verify_us

NVDA, VOO = ASSETS[-2:]
TARGET = date(2026, 12, 17)
DAYS = sorted(calendar(False, TARGET))[-250:]
LAST = DAYS[-1]
REF = {"原始檔": "測試.raw", "資料擷取時間": "2026-12-18T00:00:00+00:00"}


def reply(asset, days=DAYS):
    return {
        "status": "ok",
        "meta": {
            "symbol": asset.code,
            "currency": "USD",
            "interval": "1day",
            "exchange_timezone": "America/New_York",
            "exchange": "NASDAQ" if asset == NVDA else "NYSE",
            "mic_code": "XNGS" if asset == NVDA else "ARCX",
        },
        "values": [
            dict(datetime=d, open="9", high="13", low="8", close="10", volume="200")
            for d in reversed(days)
        ],
    }


def sample(ds=DAYS, close=10, volume=200):
    return [(d, prices([9, 13, 8, close, volume]), REF.copy()) for d in ds]


class UsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.c = Client(self.root / "raw")
        self.c.session.close()
        self.c.session = Mock()
        self.c.td = "測試金鑰"
        self.c.fm = ""
        self.db = Store(":memory:")
        self.addCleanup(self.db.close)
        self.p = Pipeline(
            self.c, self.db, datetime(2026, 12, 18, tzinfo=timezone.utc), refresh=True
        )
        self.p.report["資料類型"] = "模擬"
        self.s = {"指定日": LAST}

    def run_pair(self, left, right, asset=NVDA):
        self.c.bars = Mock(side_effect=[left, right])
        return self.p.series(asset, DAYS, {}, self.s)

    def test_boundary_and_catalog(self):
        for asset in (NVDA, VOO):
            self.c.get = Mock(return_value=(reply(asset), REF))
            bars = self.c.bars(TD, asset, DAYS[0], LAST)
            args = self.c.get.call_args.args[2]
            self.assertEqual(args["start_date"], "2025-12-19")
            self.assertEqual(args["end_date"], "2026-12-17T23:59:59")
            self.assertEqual(args["adjust"], "none")
            self.assertEqual(sorted(d for d, _, _ in bars), DAYS)

    def test_all_mismatches_are_individually_reported(self):
        obj = reply(NVDA)
        obj["meta"].update(
            symbol="VOO",
            mic_code="ARCX",
            currency="EUR",
            interval="1min",
            exchange_timezone="Asia/Taipei",
            exchange="NYSE",
        )
        self.c.get = Mock(return_value=(obj, REF))
        self.c.yahoo = Mock(return_value=sample())
        self.p.series(NVDA, DAYS, {}, self.s)
        errors = self.s["來源查詢"][TD]["錯誤"]
        self.assertEqual(len(errors), 6)
        for key, value in obj["meta"].items():
            self.assertTrue(
                any(
                    "meta." + key + " " in msg and "預期" in msg and "實際 " + value in msg
                    for msg in self.p.report["警示"]
                )
            )
        self.assertEqual(self.s["來源"], YF)

    def test_missing_and_wrong_market(self):
        obj = reply(VOO)
        del obj["meta"]["mic_code"]
        with self.assertRaisesRegex(MetadataError, "mic_code.*缺漏"):
            decode(VOO, obj, REF)
        for bad in ("XNAS", "XNYS", "IEXG"):
            obj["meta"]["mic_code"] = bad
            with self.assertRaises(MetadataError):
                decode(VOO, obj, REF)
        obj = reply(NVDA)
        obj["meta"]["exchange"] = "NYSE"
        with self.assertRaisesRegex(MetadataError, "交易所名稱"):
            decode(NVDA, obj, REF)

    def test_metadata_redaction(self):
        obj = reply(NVDA)
        secret = secrets.token_hex(10)
        obj["meta"].update(currency=secret, interval="token\nAuthorization")
        with self.assertRaises(MetadataError) as error:
            decode(NVDA, obj, REF, (secret,))
        self.assertNotIn(secret, str(error.exception))
        self.assertNotIn("Authorization", str(error.exception))

    def test_production_error_no_message_leak(self):
        with self.assertRaisesRegex(Problem, "401") as error:
            decode(VOO, {"status": "error", "code": 401, "message": "private"}, REF)
        self.assertNotIn("private", str(error.exception))

    def test_complete_still_queries_both(self):
        rows = self.run_pair(sample(), sample())
        self.assertEqual([x.args[0] for x in self.c.bars.call_args_list], [TD, YF])
        self.assertEqual({r["資料來源"] for r in rows.values()}, {TD})
        self.assertEqual(rows[LAST]["資料驗證狀態"], MATCH)
        self.assertTrue(self.s["美股交叉驗證"]["通過"])
        for name in (TD, YF):
            self.assertEqual(len(self.db.load("K", "NVDA", name, DAYS[0], LAST)), 250)

    def test_windows_249_date_missing_despite_existing_cache(self):
        self.assertEqual(DAYS[-2], "2026-12-16")
        for asset in (NVDA, VOO):
            self.run_pair(sample(), sample(), asset)
            rows = self.run_pair(sample(DAYS[:-1]), sample(), asset)
            self.assertEqual(self.s["來源查詢"][TD]["缺漏或異常日期"], [LAST])
            self.assertEqual(self.s["來源查詢"][TD]["回傳筆數"], 249)
            self.assertEqual(self.s["來源"], YF)
            self.assertEqual(rows[LAST]["資料驗證狀態"], SINGLE)
            self.assertEqual(self.s["美股交叉驗證"]["一致筆數"], 249)
            self.assertFalse(self.s["美股交叉驗證"]["通過"])

    def test_no_substitution_if_target_absent_both(self):
        self.assertNotIn(LAST, self.run_pair(sample(DAYS[:-1]), sample(DAYS[:-1])))
        self.assertEqual(self.s["缺漏"], [LAST])
        self.assertFalse(self.s["美股交叉驗證"]["通過"])

    def test_internal_gap_no_splice(self):
        left = sample(DAYS[1:])
        right = sample(DAYS[:-1])
        rows = self.run_pair(left, right)
        self.assertNotIn(DAYS[0], rows)
        self.assertEqual({r["資料來源"] for r in rows.values()}, {TD})
        self.assertEqual(self.s["美股交叉驗證"]["未比對筆數"], 2)

    def test_duplicate_and_outside_cannot_pass(self):
        self.run_pair(sample() + sample([LAST, "2026-12-18"]), sample())
        self.assertEqual(self.s["來源查詢"][TD]["重複日期"], [LAST])
        self.assertEqual(self.s["來源查詢"][TD]["越界日期"], ["2026-12-18"])
        self.assertFalse(self.s["美股交叉驗證"]["通過"])

    def test_conflict_keeps_both_quotes(self):
        rows = self.run_pair(sample(), sample(close=11, volume=201))
        self.assertEqual(rows[LAST]["收盤價"], 10)
        self.assertEqual(rows[LAST]["資料驗證狀態"], CONFLICT)
        detail = self.s["美股交叉驗證"]["逐日"][LAST]
        self.assertEqual(detail[YF]["收盤價"], 11)
        self.assertEqual(detail["衝突欄位"], ["收盤價", "成交量"])
        self.assertEqual(self.s["美股交叉驗證"]["衝突筆數"], 250)

    def test_subcent_is_traced(self):
        self.run_pair(sample(), sample(close=10.000001))
        self.assertEqual(self.s["美股交叉驗證"]["逐日"][LAST]["美分以下差異"], ["收盤價"])

    def test_split_not_conflated(self):
        right = sample()
        right[-1][2]["當日分割"] = True
        rows = self.run_pair(sample(), right)
        self.assertEqual(rows[DAYS[0]]["資料驗證狀態"], SPLIT)
        self.assertEqual(rows[LAST]["資料驗證狀態"], MATCH)
        self.assertFalse(self.s["美股交叉驗證"]["通過"])

    def test_yahoo_failed_primary_not_lost(self):
        rows = self.run_pair(sample(), Problem("逾時"))
        self.assertEqual(len(rows), 250)
        self.assertEqual(self.s["來源"], TD)
        self.assertFalse(self.s["美股交叉驗證"]["通過"])

    def test_us_only_succeeds_then_detects_one_bad_row(self):
        for bad in (False, True):
            right = sample()
            if bad:
                right[0][1]["成交量"] = None
            self.c.bars = Mock(side_effect=[sample(), right, sample(), sample()])
            report = self.p.run(TARGET, us_only=True)
            self.assertEqual(self.c.bars.call_count, 4)
            self.assertEqual(export(self.root, self.p, us_only=True), 2 if bad else 0)
            self.assertEqual(report["美股交叉驗證結果"], "未通過" if bad else "通過")
            self.assertFalse((self.root / "法人.csv").exists())
            self.p = Pipeline(self.c, self.db, self.p.now, True)
            self.p.report["資料類型"] = "模擬"

    def test_offline_windows_diagnostic(self):
        obj = reply(VOO, DAYS[:-1])
        marker = secrets.token_hex(10)
        obj["message"] = marker
        obj["meta"]["apikey"] = marker
        body = json.dumps(obj).encode()
        name = hashlib.sha256(body).hexdigest() + ".raw"
        (self.root / "raw" / name).write_bytes(body)
        folder = self.root / "runs" / "mock"
        folder.mkdir(parents=True)
        report = {
            "標的": [{"代號": "VOO", "指定日": LAST}],
            "查詢紀錄": [
                {"查詢": "Twelve Data VOO 2025-12-19 至 2026-12-17", "原始檔": name, "HTTP": 200}
            ],
        }
        (folder / "品質報告.json").write_text(json.dumps(report), encoding="utf-8")
        credential = secrets.token_hex(12)
        out = io.StringIO()
        with redirect_stdout(out), patch.dict(os.environ, {"TWELVE_DATA_API_KEY": credential}):
            self.assertEqual(diagnose(self.root, TARGET), 0)
        self.assertNotIn(marker, out.getvalue())
        self.assertNotIn(credential, out.getvalue())
        info = json.loads(out.getvalue())[0]
        self.assertEqual(info["區間缺漏"], [LAST])
        self.assertEqual(info["回傳筆數"], 249)
        (self.root / "raw" / name).write_bytes(b"bad")
        with self.assertRaisesRegex(Problem, "雜湊"):
            diagnose(self.root, TARGET)

    def test_replay_rejects_falsified_summary(self):
        self.c.bars = Mock(side_effect=[sample(), sample(), sample(), sample()])
        report = self.p.run(TARGET, us_only=True)
        export(self.root, self.p, us_only=True)
        refs = set()
        with redirect_stdout(io.StringIO()):
            verify_us(report, refs)
        self.assertIn(REF["原始檔"], refs)
        report["標的"][0]["美股交叉驗證"]["逐日"][LAST][TD]["成交量"] += 1
        with self.assertRaises(Problem):
            verify_us(report, set())

    def test_increment_rechecks_last_two_days_for_both_sources(self):
        self.run_pair(sample(), sample())
        self.p.refresh = False
        self.run_pair(sample(DAYS[-2:]), sample(DAYS[-2:]))
        self.assertTrue(self.s["美股交叉驗證"]["通過"])
        self.assertEqual(
            [call.args[2:] for call in self.c.bars.call_args_list], [(DAYS[-2], LAST)] * 2
        )

    def test_wrong_mic_keeps_count_and_raw_reference(self):
        obj = reply(NVDA, DAYS[:-1])
        obj["meta"]["mic_code"] = "IEXG"
        response = Mock(status_code=200, content=json.dumps(obj).encode())
        response.json.return_value = obj
        self.c.session.get.return_value = response
        self.c.yahoo = Mock(return_value=sample())
        self.p.series(NVDA, DAYS, {}, self.s)
        self.assertEqual(self.s["來源查詢"][TD]["回傳筆數"], 249)
        self.assertEqual(self.s["來源查詢"][TD]["區間有效筆數"], 0)
        self.assertTrue((self.root / "raw" / self.c.audit[0]["原始檔"]).exists())

    def test_modes_mutually_exclusive(self):
        with self.assertRaises(Problem):
            parse_args(["--check-us", "--diagnose-us"])
