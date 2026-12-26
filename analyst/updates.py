"""單批行情請求管理。只匯出固定統計，不保存網址、憑證或參數。"""

import hashlib
import re
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime
from time import perf_counter

from .model import Problem

PROVIDERS = {
    "api.finmindtrade.com": "FinMind",
    "api.twelvedata.com": "Twelve Data",
    "www.twse.com.tw": "TWSE",
    "www.cbc.gov.tw": "中央銀行",
}
YAHOO = "yfinance"


def intact(directory, name):
    if not isinstance(name, str) or not re.fullmatch(r"[a-f0-9]{64}\.raw", name):
        return False
    try:
        path = directory / name
        return (
            path.is_file()
            and not path.is_symlink()
            and hashlib.sha256(path.read_bytes()).hexdigest() == name[:-4]
        )
    except OSError:
        return False


def counters():
    return dict(
        請求=0,
        成功=0,
        失敗=0,
        重試=0,
        命中=0,
        未命中=0,
        避免重複=0,
        受限略過=0,
        下載筆數=0,
        筆數不明回應=0,
        耗時秒=0.0,
        實扣額度=None,
        快取分類={},
    )


class Update:
    def __init__(self, directory):
        self.directory = directory
        self.start = perf_counter()
        self.stats = {name: counters() for name in (*PROVIDERS.values(), YAHOO)}
        self.memo = {}
        self.limited = set()

    def cache(self, source, kind, hit, n=1):
        row = self.stats[source]
        key = "命中" if hit else "未命中"
        row[key] += n
        row["快取分類"].setdefault(kind, dict(命中=0, 未命中=0))[key] += n

    @contextmanager
    def timed(self, source):
        begin = perf_counter()
        try:
            yield
        finally:
            self.stats[source]["耗時秒"] += perf_counter() - begin

    @contextmanager
    def attempt(self, source, retry=False):
        row = self.stats[source]
        row["請求"] += 1
        row["重試"] += int(retry)
        try:
            outcome = {"ok": True}
            yield outcome
        except Exception:
            row["失敗"] += 1
            raise
        else:
            row["成功" if outcome["ok"] else "失敗"] += 1

    def query(self, source, key, fetch):
        # 僅在本批內去重，回傳深拷貝，不沿用已判定的品質及授權。
        full = source, key
        if full in self.memo:
            value, name = self.memo[full]
            if intact(self.directory, name):
                self.cache(source, "同批請求", True)
                self.stats[source]["避免重複"] += 1
                return deepcopy(value)
            del self.memo[full]
        if source in self.limited:
            self.stats[source]["受限略過"] += 1
            raise Problem("本批來源已回報 429，暫停後續請求，更新未完成")
        self.cache(source, "同批請求", False)
        with self.timed(source):
            value, name = fetch()
        if name:
            self.memo[full] = deepcopy(value), name
        return value

    def snapshot(self):
        sources = deepcopy(self.stats)
        for row in sources.values():
            row["耗時秒"] = round(row["耗時秒"], 6)
        return dict(
            版本="0.5.0-3",
            來源=sources,
            請求合計=sum(r["請求"] for r in sources.values()),
            更新耗時秒=round(perf_counter() - self.start, 6),
        )


def render(stats):
    lines = [
        "",
        "## 本批行情更新統計",
        "",
        "|來源|請求|成功|失敗|重試|命中|未命中|避免重複|受限略過|已知下載筆數|筆數不明回應|秒|實扣額度|",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    columns = (
        "請求 成功 失敗 重試 命中 未命中 避免重複 受限略過 下載筆數 筆數不明回應 耗時秒".split()
    )
    for source, row in stats["來源"].items():
        lines.append("|" + source + "|" + "|".join(str(row[k]) for k in columns) + "|未知|")
    lines.extend(
        [
            "",
            f"合計 {stats['請求合計']} 次，更新至指標計算完成 {stats['更新耗時秒']} 秒。",
            "請求含重試。來源秒數含節流及退避。快取依請求、月表、事件分類，詳見 JSON。"
            "下載筆數包含重疊、尚未核准及範圍外列。請求成功不代表授權通過。",
        ]
    )
    return lines


class HistoryCheck:
    """完整更新流程在決定查詢起日之前，先排除無法核實的舊資料。"""

    def __init__(self, directory, now=None):
        self.directory = directory
        self.now = now
        self.checked = {}

    def valid(self, kind, asset, source, day, row):
        from .model import ADJUST, taiwan_session
        from .sessions import session

        try:
            captured = datetime.fromisoformat(row["資料擷取時間"])
            if captured.tzinfo is None or (self.now and captured > self.now):
                return False
            if kind == "日K":
                times = taiwan_session(day) if asset.tw else session(day)
                if not times or captured < times[1]:
                    return False
                if (
                    not asset.tw
                    and source == YAHOO
                    and row.get("公司行動請求") != "div,splits,capitalGains"
                ):
                    return False
        except (KeyError, TypeError, ValueError, OverflowError):
            return False

        name = row.get("原始檔")
        if not isinstance(name, str):
            return False
        if name not in self.checked:
            self.checked[name] = intact(self.directory, name)
        if not self.checked[name] or row.get("交易日期") != day or row.get("資料來源") != source:
            return False
        if kind == "匯率":
            return row.get("貨幣對") == "USD/TWD" and row.get("資料驗證狀態") == "央行銀行間收盤"
        if row.get("股票代號") != asset.code:
            return False
        if kind == "法人":
            return row.get("單位") == "股"
        contract = (
            "1day/none/prepost=false" if source == "Twelve Data" else "1d/quote/prepost=false"
        )
        return (
            row.get("資料驗證狀態") != "本次未取得，僅有歷史快取"
            and row.get("交易所") == asset.exchange
            and row.get("市場時區") == asset.zone
            and row.get("幣別") == asset.currency
            and row.get("行情時段") == "一般交易日K"
            and row.get("價格調整方式") == ADJUST[source]
            and not row.get("盤別異常")
            and (asset.tw or row.get("日線請求") == contract)
        )
