"""依官方欄位轉換。所有網路存取均集中於此模組。"""

import hashlib
import json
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
from .twelve import check_status, decode
from .updates import PROVIDERS, YAHOO, Update, counters

FM = "https://api.finmindtrade.com/api/v4/data"
TWSE = "https://www.twse.com.tw/rwd/zh/"
CBC = "https://www.cbc.gov.tw/tw/lp-645-1-1-60.html"


def safe_error(ex):
    return str(ex) if isinstance(ex, Problem) else "來源連線或回傳格式異常"


def parse_response(response, html, source, metric):
    try:
        obj = (
            BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
            if html
            else response.json()
        )
    except ValueError:
        metric["筆數不明回應"] += 1
        raise Problem("無法解析來源回應") from None
    rows = None
    if html:
        table = obj.select_one("section.lp table.rwd-table")
        if table:
            rows = table.select("tr")[1:]
    elif isinstance(obj, dict):
        rows = obj.get("values" if source == "Twelve Data" else "data")
    if isinstance(rows, list):
        metric["下載筆數"] += len(rows)
    else:
        metric["筆數不明回應"] += 1
    return obj


class Client:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.session = requests.Session()
        self.fm = os.getenv("FINMIND_TOKEN", "").strip()
        self.td = os.getenv("TWELVE_DATA_API_KEY", "").strip()
        self.audit = []
        self.last = {}
        self.update = Update(directory)

    def archive(self, label, response):
        body = response.content
        for key in (self.fm, self.td):
            if key:
                body = body.replace(key.encode(), b"[REDACTED]")
        name = hashlib.sha256(body).hexdigest() + ".raw"
        path = self.directory / name
        if path.is_symlink():
            raise Problem("原始檔不得使用符號連結")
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
        source = PROVIDERS.get(host, "其他")
        if source == "其他":
            self.update.stats.setdefault(source, counters())
        # 憑證只用於區隔此客戶端的記憶體快取，絕不進入報告。
        key = (
            url,
            json.dumps(params, sort_keys=True),
            hashlib.sha256((auth or "").encode()).digest(),
            html,
        )
        return self.update.query(
            source,
            key,
            lambda: self._request(label, url, params, auth, html, host, source),
        )

    def _request(self, label, url, params, auth, html, host, source):
        headers = {"Authorization": auth} if auth else {}
        for attempt in range(3):
            wait = self.last.get(host, 0) + (3.1 if host == "www.twse.com.tw" else 0.35)
            time.sleep(max(0, wait - time.monotonic()))
            self.last[host] = time.monotonic()
            retryable = False
            try:
                with self.update.attempt(source, attempt > 0):
                    metric = self.update.stats[source]
                    r = self.session.get(
                        url,
                        params=params,
                        headers=headers,
                        timeout=(6, 22),
                        allow_redirects=False,
                    )
                    if r.status_code == 429:
                        self.update.limited.add(source)
                    if r.status_code != 200:
                        self.archive(label, r)
                        retryable = r.status_code in (408, 500, 502, 503, 504)
                        raise Problem(f"來源回應 HTTP {r.status_code}")
                    try:
                        obj = parse_response(r, html, source, metric)
                    finally:
                        # 即使解析失敗仍保留回應。即使歸檔失敗也計入已下載列。
                        ref = self.archive(label, r)
                    if isinstance(obj, dict):
                        if source == "Twelve Data" and obj.get("status") == "error":
                            if obj.get("code") == 429:
                                self.update.limited.add(source)
                            check_status(obj)
                        if source == "FinMind" and obj.get("status") != 200:
                            if obj.get("status") == 429:
                                self.update.limited.add(source)
                            raise Problem("FinMind 回應異常，請檢查權限與額度")
                    return (obj, ref), ref["原始檔"]
            except requests.RequestException:
                error = Problem("連線失敗或逾時")
            except Problem as ex:
                if not retryable:
                    raise
                error = ex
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
            previous = len(self.audit)
            obj, ref = self.get(
                f"Twelve Data {a.code} {start} 至 {end}",
                "https://api.twelvedata.com/time_series",
                args,
                "apikey " + self.td,
            )
            if (
                len(self.audit) > previous
                and isinstance(obj, dict)
                and isinstance(obj.get("values"), list)
            ):
                self.audit[-1]["回傳筆數"] = len(obj["values"])
            return observed(decode(a, obj, ref, (self.fm, self.td)), source, obj)

        def fetch():
            rows = self.yahoo(a, start, end)
            return rows, rows[0][2].get("原始檔") if rows else None

        return self.update.query(YAHOO, (a, start, end, "1d/quote/prepost=false/actions"), fetch)

    def yahoo(self, a, start, end):
        import yfinance as yf
        from curl_cffi import requests as curl

        yf.set_tz_cache_location(str(self.directory.parent / "yf-cache"))
        label = f"yfinance {a.code} {start} 至 {end}"
        responses = []
        archive = self.archive
        update = self.update
        charts = set()

        class Capture(curl.Session):
            def request(self, method, url, **kwargs):
                if YAHOO in update.limited:
                    update.stats[YAHOO]["受限略過"] += 1
                    raise Problem("本批 Yahoo 已回報 429，暫停重試")
                chart = "/chart/" in urlsplit(url).path
                params = kwargs.get("params") or {}
                key = (
                    urlsplit(url).path,
                    *(
                        params.get(k)
                        for k in (
                            "period1",
                            "period2",
                            "range",
                            "interval",
                            "includePrePost",
                            "events",
                        )
                    ),
                )
                retry = chart and key in charts
                if chart:
                    charts.add(key)
                metric = update.stats[YAHOO]
                with update.attempt(YAHOO, retry) as outcome:
                    response = super().request(method, url, **kwargs)
                    outcome["ok"] = response.status_code < 400
                    if response.status_code == 429:
                        update.limited.add(YAHOO)
                    if chart:
                        ref = archive(label, response)
                        if response.status_code == 200:
                            try:
                                count = len(response.json()["chart"]["result"][0]["timestamp"])
                                metric["下載筆數"] += count
                            except (KeyError, IndexError, TypeError, ValueError):
                                metric["筆數不明回應"] += 1
                            regular = (
                                params.get("interval") == "1d"
                                and params.get("includePrePost") is False
                            )
                            if regular and (
                                a.tw
                                or set(str(params.get("events", "")).split(","))
                                == {"div", "splits", "capitalGains"}
                            ):
                                if not a.tw:
                                    ref["公司行動請求"] = "div,splits,capitalGains"
                                responses.append((response, ref))
                    # 保留 yfinance 自身的錯誤回應處理，不保存驗證請求內容。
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
            if YAHOO in update.limited or frame.empty or not responses:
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
