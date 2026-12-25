"""依官方欄位轉換。所有網路存取均集中於此模組。"""

import hashlib
import logging
import os
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from .model import NET, Problem, day, institution, number, prices, utc
from .sessions import observed
from .twelve import decode

FM = "https://api.finmindtrade.com/api/v4/data"
TWSE = "https://www.twse.com.tw/rwd/zh/"
CBC = "https://www.cbc.gov.tw/tw/lp-645-1-1-60.html"


def safe_error(ex):
    return str(ex) if isinstance(ex, Problem) else "來源連線或回傳格式異常"


class Client:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.session = requests.Session()
        self.fm = os.getenv("FINMIND_TOKEN", "").strip()
        self.td = os.getenv("TWELVE_DATA_API_KEY", "").strip()
        self.audit = []
        self.last = {}

    def archive(self, label, response):
        body = response.content
        for key in (self.fm, self.td):
            if key:
                body = body.replace(key.encode(), b"[REDACTED]")
        name = hashlib.sha256(body).hexdigest() + ".raw"
        path = self.directory / name
        if path.exists():
            if path.read_bytes() != body:
                raise Problem("同名原始檔已損毀，保留舊檔並停止使用該回應")
        else:
            path.write_bytes(body)
        ref = {"資料擷取時間": utc(), "原始檔": name}
        self.audit.append(dict(ref, 查詢=label, HTTP=response.status_code))
        return ref

    def get(self, label, url, params=None, auth=None, html=False):
        host = urlsplit(url).hostname
        headers = {"Authorization": auth} if auth else {}
        for attempt in range(3):
            wait = self.last.get(host, 0) + (3.1 if host == "www.twse.com.tw" else 0.35)
            time.sleep(max(0, wait - time.monotonic()))
            self.last[host] = time.monotonic()
            try:
                r = self.session.get(
                    url, params=params, headers=headers, timeout=(6, 22), allow_redirects=False
                )
                ref = self.archive(label, r)
                if r.status_code == 200:
                    try:
                        return (
                            BeautifulSoup(r.content, "html.parser", from_encoding="utf-8")
                            if html
                            else r.json()
                        ), ref
                    except ValueError:
                        raise Problem("無法解析來源回應") from None
                error = Problem(f"來源回應 HTTP {r.status_code}")
                if r.status_code not in (408, 500, 502, 503, 504):
                    raise error
            except requests.RequestException:
                error = Problem("連線失敗或逾時")
            if attempt < 2:
                logging.warning("%s %s，準備第 %d 次重試", label, error, attempt + 1)
                time.sleep(2**attempt)
        raise error

    def finmind(self, dataset, **params):
        obj, ref = self.get(
            f"FinMind {dataset} {params}",
            FM,
            dict(dataset=dataset, **params),
            "Bearer " + self.fm if self.fm else None,
        )
        if obj.get("status") != 200 or not isinstance(obj.get("data"), list):
            raise Problem("FinMind 回應異常，請檢查權限與額度")
        if any(i.get("stock_id") != params["data_id"] for i in obj["data"] if "data_id" in params):
            raise Problem("FinMind 回傳標的錯誤")
        return obj["data"], ref

    def bars(self, source, a, start, end):
        if source == "FinMind":
            items, ref = self.finmind(
                "TaiwanStockPrice", data_id=a.code, start_date=start, end_date=end
            )
            fields = ("open", "max", "min", "close", "Trading_Volume")
            return [(day(i["date"]), prices([i.get(k) for k in fields]), ref) for i in items]
        if source == "Twelve Data":
            if not self.td:
                raise Problem("未設定 Twelve Data 金鑰")
            args = dict(
                symbol=a.code,
                interval="1day",
                start_date=start,
                end_date=end + "T23:59:59",
                outputsize=5000,
                adjust="none",
                prepost="false",
            )
            obj, ref = self.get(
                f"Twelve Data {a.code} {start} 至 {end}",
                "https://api.twelvedata.com/time_series",
                args,
                "apikey " + self.td,
            )
            if self.audit and isinstance(obj, dict) and isinstance(obj.get("values"), list):
                self.audit[-1]["回傳筆數"] = len(obj["values"])
            return observed(decode(a, obj, ref, (self.fm, self.td)), source, obj)
        return self.yahoo(a, start, end)

    def yahoo(self, a, start, end):
        import yfinance as yf
        from curl_cffi import requests as curl

        yf.set_tz_cache_location(str(self.directory.parent / "yf-cache"))
        label = f"yfinance {a.code} {start} 至 {end}"
        responses = []
        archive = self.archive

        class Capture(curl.Session):
            def request(self, method, url, **kwargs):
                response = super().request(method, url, **kwargs)
                # 僅保存行情回應，不保存 cookie、驗證字串或請求網址。
                if "/chart/" in urlsplit(url).path:
                    ref = archive(label, response)
                    params = kwargs.get("params") or {}
                    if a.tw or (
                        params.get("interval") == "1d" and params.get("includePrePost") is False
                    ):
                        responses.append((response, ref))
                return response

        symbol = a.code + (".TW" if a.tw else "")
        tomorrow = date.fromisoformat(end) + timedelta(days=1)
        with Capture(impersonate="chrome") as session:
            ticker = yf.Ticker(symbol, session=session)
            frame = ticker.history(
                start=start,
                end=tomorrow.isoformat(),
                interval="1d",
                auto_adjust=False,
                back_adjust=False,
                repair=False,
                keepna=True,
                prepost=False,
                actions=True,
                timeout=15,
            )
            if frame.empty or not responses:
                raise Problem("yfinance 無資料或未取得可追溯原始回應")
            response, ref = responses[-1]
            result = response.json()["chart"]["result"][0]
            rows = yahoo_rows(a, result, ref)
            return rows if a.tw else observed(rows, "yfinance", result)

    def chips(self, code, start, end):
        items, ref = self.finmind(
            "TaiwanStockInstitutionalInvestorsBuySell", data_id=code, start_date=start, end_date=end
        )
        by_day = defaultdict(list)
        for i in items:
            by_day[day(i["date"])].append(i)
        result = {}
        for d, group in by_day.items():
            if start <= d <= end:
                try:
                    result[d] = {**institution(group), **ref}
                except Problem as ex:
                    result[d] = {**dict.fromkeys(NET), **ref, "異常": str(ex)}
        return result

    def twse(self, code, target):
        params = dict(date=target.replace("-", ""), stockNo=code, response="json")
        obj, ref = self.get(f"TWSE {code} {target}", TWSE + "afterTrading/STOCK_DAY", params)
        return twse_rows(code, target, obj, ref)

    def t86(self, target):
        params = dict(date=target.replace("-", ""), selectType="ALLBUT0999", response="json")
        obj, ref = self.get("TWSE 法人 " + target, TWSE + "fund/T86", params)
        if obj["stat"] != "OK" or obj["date"] != params["date"] or "單位：股" not in obj["hints"]:
            raise Problem("證交所法人日期或單位無法確認")
        out = {}
        for values in obj["data"]:
            r = dict(zip(obj["fields"], values, strict=True))
            keys = [
                "外陸資買賣超股數(不含外資自營商)",
                "投信買賣超股數",
                "自營商買賣超股數",
                "三大法人買賣超股數",
            ]
            code = r["證券代號"].strip()
            if code in out:
                raise Problem("證交所法人代號重複")
            out[code] = {**dict(zip(NET, [number(r[k], True) for k in keys])), **ref}
        return out

    def fx_page(self, url):
        if not url.startswith("https://www.cbc.gov.tw/tw/lp-645-"):
            raise Problem("央行分頁連結異常")
        page, ref = self.get("央行 " + url, url, html=True)
        table = page.select_one("section.lp table.rwd-table")
        if not table or [th.get_text(strip=True) for th in table.select("th")] != [
            "標題(日期)",
            "NTD/USD",
        ]:
            raise Problem("央行匯率欄位異動")
        rows = []
        for row in table.select("tr")[1:]:
            ds, rate = [c.get_text(strip=True) for c in row.select("td")]
            d = datetime.strptime(ds, "%Y/%m/%d").date().isoformat()
            rows.append((d, {"每美元新台幣": number(rate), **ref}))
        link = page.select_one("li.next a[href]")
        return rows, urljoin(url, link["href"]) if link else None


def yahoo_rows(a, result, ref):
    """線上及離線重播共用相同市場、時區及欄位檢查。"""
    symbol = a.code + (".TW" if a.tw else "")
    m = result["meta"]
    exchange = "TAI" if a.tw else {"NVDA": "NMS", "VOO": "PCX"}[a.code]
    kind = "ETF" if a.kind == "ETF" else "EQUITY"
    if (
        m["symbol"],
        m["currency"],
        m["exchangeTimezoneName"],
        m["exchangeName"],
        m["instrumentType"],
        m["dataGranularity"],
    ) != (symbol, a.currency, a.zone, exchange, kind, "1d"):
        raise Problem("yfinance 證券、交易所、幣別、週期或時區不符")
    # 以原始欄位為準，避免套件將空白成交量改為零或合併重複日。
    q = result["indicators"]["quote"][0]
    keys = ("open", "high", "low", "close", "volume")
    splits = result.get("events", {}).get("splits", {})
    split_days = {
        datetime.fromtimestamp(event["date"], ZoneInfo(a.zone)).date().isoformat()
        for event in splits.values()
    }
    rows = []
    for n, stamp in enumerate(result["timestamp"]):
        d = datetime.fromtimestamp(stamp, ZoneInfo(a.zone)).date().isoformat()
        p = prices([q[k][n] for k in keys])
        rows.append((d, p, {**ref, "當日分割": d in split_days} if not a.tw else ref))
    return rows


def twse_rows(code, target, obj, ref):
    if obj["stat"] != "OK" or code not in obj["title"].split():
        raise Problem("證交所無該月份或標的資料")
    out = {}
    for values in obj["data"]:
        r = dict(zip(obj["fields"], values, strict=True))
        y, mo, d = map(int, r["日期"].split("/"))
        ds = date(y + 1911, mo, d).isoformat()
        if ds in out or ds[:7] != target[:7]:
            raise Problem("證交所日期重複或月份錯誤")
        if ds > target:
            continue
        out[ds] = {
            **prices([r[k] for k in ("開盤價", "最高價", "最低價", "收盤價", "成交股數")]),
            **ref,
        }
    return out
