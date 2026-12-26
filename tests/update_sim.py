"""六檔合成事件及行情。攔截 HTTP 邊界，僅在測試暫存目錄產生批次。"""

import json
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from time import perf_counter
from unittest.mock import patch

import requests
from curl_cffi import requests as curl

from analyst import field_quality
from analyst.__main__ import export
from analyst.adjustments import DIVIDEND, SPLIT
from analyst.model import ASSETS, FIELDS, calendar
from analyst.pipeline import Pipeline
from analyst.sources import CBC, FM, TWSE, Client
from analyst.store import Store
from analyst.us import TD, YF
from tests.test_us import reply

END = date(2026, 12, 18)
DAY = END.isoformat()
NOW = datetime(2026, 12, 20, tzinfo=timezone.utc)
XTAI = sorted(calendar(True, END))
NYSE = calendar(False, END)
SEC = {a.code: a for a in ASSETS}
DIM = "https://api.twelvedata.com/time_series"


def response(obj, status=200):
    r = requests.Response()
    r.status_code = status
    r._content = (obj if isinstance(obj, str) else json.dumps(obj)).encode()
    r.encoding = "utf-8"
    return r


class Simulation:
    def __init__(self, root):
        self.root = root
        self.db = Store(root / "market.sqlite3")
        self.tick = 0
        self.changed = False
        self.action = False
        self.failure = None

    def price(self, code, d):
        return 11 if self.changed and code == "0050" and d == "2026-10-06" else 10

    def fm(self, p):
        kind = p["dataset"]
        code = p.get("data_id")
        if kind == "TaiwanStockTradingDate":
            return [dict(date=d) for d in XTAI]
        if kind == SPLIT:
            return [dict(stock_id="0000")]
        if kind == DIVIDEND:
            if self.action and code == "0050":
                return [
                    dict(
                        stock_id=code,
                        date="2026-12-10",
                        before_price=10,
                        after_price=8,
                        reference_price=10,
                        stock_or_cache_dividend="權",
                    )
                ]
            return []
        days = [d for d in XTAI if p["start_date"] <= d <= p["end_date"]]
        if kind == "TaiwanStockPrice":
            return [
                dict(
                    stock_id=code,
                    date=d,
                    open=9,
                    max=13,
                    min=8,
                    close=self.price(code, d),
                    Trading_Volume=200,
                )
                for d in days
            ]
        assert kind == "TaiwanStockInstitutionalInvestorsBuySell"
        return [
            dict(stock_id=code, date=d, name=k, buy=20, sell=10)
            for d in days
            for k in ("Foreign_Investor", "Investment_Trust", "Dealer")
        ]

    def request(self, url, params=None, **_):
        if url == FM:
            self.calls["FinMind"] += 1
            data = self.fm(params)
            if self.failure == "主來源" and params["dataset"] == "TaiwanStockPrice":
                return response({}, 403)
            body = dict(status=200, data=data)
        elif url == DIM:
            self.calls[TD] += 1
            if self.failure == "額度":
                return response({}, 429)
            if self.failure == "逾時":
                raise requests.Timeout()
            body = reply(
                SEC[params["symbol"]],
                [d for d in sorted(NYSE) if params["start_date"] <= d <= params["end_date"]],
            )
            data = body["values"]
        elif url == TWSE + "fund/T86":
            self.calls["TWSE"] += 1
            data = [[a.code, 10, 10, 10, 30] for a in ASSETS if a.tw]
            body = dict(
                stat="OK",
                date=params["date"],
                hints=["單位：股"],
                data=data,
                fields=[
                    "證券代號",
                    "外陸資買賣超股數(不含外資自營商)",
                    "投信買賣超股數",
                    "自營商買賣超股數",
                    "三大法人買賣超股數",
                ],
            )
        elif url == TWSE + "afterTrading/STOCK_DAY":
            self.calls["TWSE"] += 1
            code = params["stockNo"]
            data = [
                [
                    str(int(d[:4]) - 1911) + "/" + d[5:].replace("-", "/"),
                    9,
                    13,
                    8,
                    self.price(code, d),
                    200,
                ]
                for d in XTAI
                if d.replace("-", "")[:6] == params["date"][:6] and d >= SEC[code].first
            ]
            body = dict(
                stat="OK",
                title=code,
                data=data,
                fields=["日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數"],
            )
        else:
            assert url.startswith(CBC.rsplit("-", 1)[0])
            self.calls["中央銀行"] += 1
            offset = (int(url.rsplit("-", 1)[-1].split(".")[0]) - 60) * 60
            data = list(reversed(XTAI))[offset : offset + 60]
            rows = "".join(f"<tr><td>{d.replace('-', '/')}</td><td>32</td></tr>" for d in data)
            link = CBC.replace("-60.", f"-{61 + offset // 60}.")
            body = f'<section class="lp"><table class="rwd-table"><tr><th>標題(日期)</th><th>NTD/USD</th></tr>{rows}</table></section><li class="next"><a href="{link}"></a></li>'
        self.rows += len(data)
        return response(body)

    def yahoo(self, method, url, params):
        self.calls[YF] += 1
        code = url.split("/")[-1]
        if code.endswith(".TW"):
            return response({}, 503)
        a = SEC[code]
        days = [d for d in sorted(NYSE) if params["period1"] <= d < params["period2"]]
        meta = dict(
            symbol=code,
            currency="USD",
            exchangeTimezoneName=a.zone,
            exchangeName="NMS" if code == "NVDA" else "PCX",
            instrumentType="ETF" if a.kind == "ETF" else "EQUITY",
            dataGranularity="1d",
        )
        quote = {
            k: [v] * len(days)
            for k, v in zip(("open", "high", "low", "close", "volume"), [9, 13, 8, 10, 200])
        }
        result = dict(
            meta=meta,
            indicators=dict(quote=[quote]),
            timestamp=[int(NYSE[d][0].timestamp()) for d in days],
        )
        self.rows += len(days)
        return response(dict(chart=dict(result=[result], error=None)))

    def run(self, *, end=END, refresh=False, recheck=None, repeat=False, advance=0):
        class Ticker:
            def __init__(self, symbol, session):
                self.symbol = symbol
                self.session = session

            def history(self, start, end, **kwargs):
                self.session.request(
                    "GET",
                    "https://example.invalid/chart/" + self.symbol,
                    params=dict(
                        interval="1d",
                        includePrePost=False,
                        period1=start,
                        period2=end,
                        events="div,splits,capitalGains",
                    ),
                )
                return type("Frame", (), {"empty": False})()

        self.tick += 1
        now = NOW + timedelta(seconds=self.tick, days=advance)
        self.calls = Counter()
        self.rows = 0
        self.folder = self.root / "runs" / now.strftime("%Y%m%dT%H%M%S_%fZ")
        self.folder.mkdir(parents=True)
        with (
            patch("analyst.sources.time.sleep"),
            patch("analyst.sources.utc", return_value=now.isoformat()),
            patch("requests.Session.get", side_effect=self.request),
            patch.object(curl.Session, "request", side_effect=self.yahoo),
            patch("yfinance.set_tz_cache_location"),
            patch("yfinance.Ticker", Ticker),
            patch("analyst.sources.os.getenv", return_value=""),
        ):
            c = Client(self.root / "raw")
            c.td = "synthetic-only"
            try:
                start = perf_counter()
                before = self.db.db.total_changes
                p = Pipeline(c, self.db, now, refresh, recheck)
                p.report["資料類型"] = "隔離模擬"
                r = p.run(end)
                if repeat:
                    for a in ASSETS[-2:]:
                        c.bars(TD, a, sorted(NYSE)[-2], DAY)
                self.writes = self.db.db.total_changes - before
                r["欄位授權版本"] = field_quality.VERSION
                export(self.folder, p)
                self.elapsed = perf_counter() - start
            finally:
                c.session.close()
        self.quality = r
        self.indicators = json.loads((self.folder / "技術指標.json").read_bytes())
        self.bars = [
            (b["股票代號"], b["交易日期"], *(b[k] for k in FIELDS)) for b in p.output["日K"]
        ]
        self.grades = [(s["收盤授權"], s["欄位驗證"]["逐日"]) for s in r["標的"]]
        self.result = p.output
        return r


def benchmark(root):
    """舊版與新版均以本檔執行，獨立計數不採信被測程式的統計。"""
    import hashlib

    def signature(data):
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    f = Simulation(root)
    try:
        for case, kw in [
            ("首次", dict(end=END - timedelta(days=1))),
            ("增量", {}),
            ("同日", {}),
            ("同批重複", dict(repeat=True)),
            ("指定月", dict(recheck="2026-10")),
            ("強制", dict(refresh=True)),
            ("修訂", dict(recheck="2026-10")),
            ("事件", dict(recheck="2026-12")),
            ("到期", dict(advance=30)),
            ("額度", dict(advance=30)),
            ("逾時", dict(advance=30)),
            ("主來源", dict(advance=30)),
            ("損毀", dict(advance=30)),
        ]:
            if case == "修訂":
                f.changed = True
            if case == "事件":
                f.action = True
            if case == "損毀":
                raw = f.quality["標的"][0]["證交所日K"]["2026-10-06"]["原始檔"]
                (root / "raw" / raw).write_bytes(b"bad")
            f.failure = case
            r = f.run(**kw)
            monthly = [x for s in r["標的"] for x in s.get("月表核對", [])]
            n = sum(x["方式"] == "快取" for x in monthly)
            # 同時比較主要輸出欄位及完整指標（含明細）。
            results = [{k: v for k, v in row.items() if k != "明細"} for row in f.indicators]
            info = dict(
                情境=case,
                次數=f.calls,
                合計=sum(f.calls.values()),
                下載=f.rows,
                月表命中=n,
                月表=len(monthly),
                異動=f.writes,
                秒=round(f.elapsed, 3),
                日線=len(f.bars),
                指標數=len(f.indicators),
                核准=sum(a["使用"] == "允許" for a, _ in f.grades),
                嚴格=r["嚴格驗收"],
                指標=signature(results),
                日K=signature(f.bars),
                授權=signature(f.grades),
                全指標=signature(f.indicators),
                月表異常=sum(bool(x["缺漏或異常"]) for x in monthly),
            )
            if "更新統計" in r:
                stats = r["更新統計"]["來源"]
                assert all(
                    row["請求"] == f.calls[k] and row["成功"] + row["失敗"] == row["請求"]
                    for k, row in stats.items()
                )
                assert sum(row["下載筆數"] for row in stats.values()) == f.rows
                info["統計"] = stats
            print(json.dumps(info, ensure_ascii=False), flush=True)
    finally:
        f.db.close()


if __name__ == "__main__":
    import logging
    import tempfile
    from pathlib import Path

    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as folder:
        benchmark(Path(folder))
