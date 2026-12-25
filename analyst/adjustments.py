"""公司行動與指定日基準的衍生價格。新序列不覆蓋行情或交易股數。"""

from datetime import datetime
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from .history import raw_object
from .model import FIELDS, TW, US, Problem, day, number, price_defects
from .us import YF

SPLIT = "TaiwanStockSplitPrice"
DIVIDEND = "TaiwanStockDividendResult"
BASIS = "依生效日向前調整至指定日（分割參考價及權息）"


def positive(value):
    n = number(value)
    if n is None or n <= 0:
        raise Problem("公司行動必要數值無效")
    return Decimal(str(n))


def tw_events(code, dates, inputs):
    events = []
    for dataset, (items, ref) in inputs.items():
        for item in items:
            if item["stock_id"] != code:
                if dataset == SPLIT:
                    continue
                raise Problem("除權息回傳標的錯誤")
            d = day(item["date"])
            if not dates[0] < d <= dates[-1]:
                continue
            split = dataset == SPLIT
            kind = item["type" if split else "stock_or_cache_dividend"]
            if kind not in (("分割", "反分割") if split else ("權", "息", "權息")):
                raise Problem("公司行動類型尚不支援")
            before, after = (positive(item[k]) for k in ("before_price", "after_price"))
            event = {
                "股票代號": code,
                "生效日": d,
                "類型": kind,
                "來源": dataset,
                **ref,
                "前價": item["before_price"],
                "後價": item["after_price"],
                "價格因子": str(after / before),
                "因子口徑": "after_price / before_price",
            }
            if not split:
                reference = positive(item["reference_price"])
                event.update(
                    減除股利參考價=item["reference_price"],
                    權息值=item.get("stock_and_cache_dividend"),
                    開盤欄位=item.get("open_price"),
                    參考價差異=reference != after,
                )
            events.append(event)
    return events


def us_events(directory, s, dates):
    """僅取對應該日 Yahoo 日線的原始回應，避免重疊查詢重複套用。"""
    daily = s["美股交叉驗證"]["逐日"]
    events = []
    owners = {d: daily[d][YF]["原始檔"] for d in dates}
    for name in sorted(set(owners.values())):
        result = raw_object(directory, name)["chart"]["result"][0]
        if result["meta"]["symbol"] != s["代號"] or result["meta"]["exchangeTimezoneName"] != US:
            raise Problem("公司行動標的或時區不符")
        actions = result.get("events", {})
        for key, kind in (("splits", "分割"), ("dividends", "息"), ("capitalGains", "資本利得")):
            for action in actions.get(key, {}).values():
                d = datetime.fromtimestamp(action["date"], ZoneInfo(US)).date().isoformat()
                if not dates[0] < d <= dates[-1]:
                    continue
                if d not in owners:
                    raise Problem("公司行動日期非交易日")
                if owners[d] != name:
                    continue
                item = {
                    "股票代號": s["代號"],
                    "生效日": d,
                    "類型": kind,
                    "來源": YF,
                    "原始檔": name,
                    "資料擷取時間": daily[d][YF]["資料擷取時間"],
                }
                if kind == "分割":
                    factor = positive(action["denominator"]) / positive(action["numerator"])
                    item.update(
                        價格因子=str(factor),
                        因子口徑="denominator / numerator",
                        分子=action["numerator"],
                        分母=action["denominator"],
                    )
                elif kind == "息":
                    prev = daily[dates[dates.index(d) - 1]][YF]
                    before = positive(prev["收盤價"])
                    amount = positive(action["amount"])
                    if amount >= before or price_defects(prev):
                        raise Problem("股息或事件前收盤價異常")
                    item.update(
                        股息=action["amount"],
                        前價=prev["收盤價"],
                        價格因子=str((before - amount) / before),
                        因子口徑="(Yahoo 前收 - 股息) / Yahoo 前收",
                    )
                else:
                    raise Problem("資本利得分配需另核對")
                events.append(item)
    return events


def adjusted(s, bars, events):
    """從期末往回累乘，事件當日不乘當日因子。保留小數字串避免中間捨入。"""
    dates = s["預期交易日"]
    target = s["指定日"]
    if (
        not dates
        or dates[-1] != target
        or dates != sorted(set(dates))
        or any(
            d not in bars
            or bars[d]["交易日期"] != d
            or bars[d]["股票代號"] != s["代號"]
            or bars[d]["資料來源"] != s["來源"]
            or bars[d]["價格調整方式"] != bars[dates[0]]["價格調整方式"]
            or bars[d]["幣別"] != bars[dates[0]]["幣別"]
            or price_defects(bars[d])
            for d in dates
        )
    ):
        raise Problem("日線日期、來源或價格不足以產生完整調整序列")
    tw = s["交易所"] == "TWSE"
    if tw and s["來源"] == YF:
        raise Problem("台股備援可能已按分割調整，禁止重複調整")
    factors = {}
    for e in events:
        d = e["生效日"]
        if d > target:
            continue
        if d not in dates[1:] or d in factors or e["股票代號"] != s["代號"]:
            raise Problem("事件日期、標的或同日多筆事件須複核")
        if tw and Decimal(str(bars[dates[dates.index(d) - 1]]["收盤價"])) != positive(e["前價"]):
            raise Problem("公司行動前價與前一交易日不符")
        if (
            not tw
            and s["來源"] != YF
            and e["類型"] == "分割"
            and any(a["類型"] == "息" and a["生效日"] < d for a in events)
        ):
            raise Problem("跨分割股息的每股基準需複核")
        factor = Decimal(e["價格因子"])
        if not factor.is_finite() or factor <= 0:
            raise Problem("價格因子無效")
        factors[d] = Decimal(1) if s["來源"] == YF and e["類型"] == "分割" else factor
    rows = []
    with localcontext() as ctx:
        ctx.prec = 32
        scale = Decimal(1)
        for d in reversed(dates):
            r = bars[d]
            rows.append(
                {
                    "股票代號": s["代號"],
                    "交易日期": d,
                    "基準日": target,
                    "幣別": r["幣別"],
                    "基礎來源": s["來源"],
                    "基礎口徑": r["價格調整方式"],
                    "原始檔": r["原始檔"],
                    "價格調整方式": BASIS,
                    "累計因子": str(scale),
                    **{"調整" + k: format(Decimal(str(r[k])) * scale, "f") for k in FIELDS[:4]},
                }
            )
            if d in factors:
                scale *= factors[d]
    return rows[::-1]


def action_response(pipeline, dataset, **params):
    """同一台北日、完全相同查詢只取一次，不沿用過期或無法核實的回應。"""
    code = params.get("data_id", "全部")
    scope = dataset + "/" + params.get("start_date", "") + "/" + params.get("end_date", "")
    today = pipeline.now.astimezone(ZoneInfo(TW)).date().isoformat()
    db = pipeline.db
    old = db.load("公司行動索引", code, scope, today, today).get(today)
    if old and not (pipeline.refresh or pipeline.recheck):
        try:
            stamp = datetime.fromisoformat(old["資料擷取時間"])
            if (
                stamp.tzinfo is None
                or stamp.astimezone(ZoneInfo(TW)).date().isoformat() != today
                or stamp > pipeline.now
            ):
                raise Problem("公司行動快取擷取日或時區不符")
            response = raw_object(pipeline.c.directory, old["原始檔"])
            if response["status"] == 200 and isinstance(response["data"], list):
                data = response["data"]
                if (dataset == SPLIT and not data) or (
                    code != "全部" and any(row["stock_id"] != code for row in data)
                ):
                    raise Problem("公司行動快取內容不符")
                if pipeline.update:
                    pipeline.update.cache("FinMind", "公司行動", True)
                return data, old
        except (Problem, OSError, ValueError, TypeError, KeyError):
            pass
    if pipeline.update:
        pipeline.update.cache("FinMind", "公司行動", False)
    if old:
        db.discard("公司行動索引", code, scope, today)
    items, ref = pipeline.c.finmind(dataset, **params)
    if dataset == SPLIT and not items:
        raise Problem("分割表為空，無法確認")
    db.save("公司行動索引", code, scope, {today: ref})
    return items, ref


def collect(pipeline):
    """公司行動錯誤只隔離該標的衍生序列，保留所有原始核對結果。"""
    output = pipeline.output
    output["公司行動"] = []
    output["調整日K"] = []
    splits = None
    for s in pipeline.report["標的"]:
        code, dates = s["代號"], s.get("預期交易日", [])
        info = s["調整行情"] = {"狀態": "暫停", "筆數": 0, "原始檔": []}
        if not dates or dates[-1] != s["指定日"]:
            info["原因"] = "無指定日正式日線"
            continue
        bars = {r["交易日期"]: r for r in output["日K"] if r["股票代號"] == code}
        try:
            if s["交易所"] == "TWSE":
                if splits is None:
                    splits = pipeline.attempt(
                        "分割資料", lambda: action_response(pipeline, SPLIT), False
                    )
                if not splits:
                    raise Problem("無法確認分割資料")
                dividend = action_response(
                    pipeline, DIVIDEND, data_id=code, start_date=dates[0], end_date=dates[-1]
                )
                inputs = {SPLIT: splits, DIVIDEND: dividend}
                info["事件查詢"] = {key: ref for key, (_, ref) in inputs.items()}
                info["原始檔"] = [ref["原始檔"] for _, ref in inputs.values()]
                events = tw_events(code, dates, inputs)
            else:
                events = us_events(pipeline.c.directory, s, dates)
            events.sort(key=lambda row: row["生效日"])
            output["公司行動"].extend(events)
            info["生效日"] = {e["生效日"]: e["類型"] for e in events}
            rows = adjusted(s, bars, events)
            output["調整日K"].extend(rows)
            info.update(狀態="限制", 原因="公司行動為單一來源，調整序列僅供核對", 筆數=len(rows))
        except (
            KeyError,
            ValueError,
            TypeError,
            IndexError,
            AttributeError,
            OSError,
            ArithmeticError,
            Problem,
        ) as ex:
            info["原因"] = str(ex) if isinstance(ex, Problem) else "公司行動缺漏或回應格式異常"
            pipeline.warn(code + " 調整行情", Problem(info["原因"]))
