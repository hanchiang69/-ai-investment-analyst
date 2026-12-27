"""美股一般盤日曆與延長盤觀察。延長時段只分類，不據此生成交易日。"""

from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .model import TW, US, calendar

EAST = ZoneInfo(US)
TAIPEI = ZoneInfo(TW)
NOTICE = date(2026, 12, 6)


@lru_cache(maxsize=16)
def schedule(end):
    return calendar(False, date.fromisoformat(end))


def session(d):
    """只取美東交易日當日的開收盤，不將夜盤併入翌日。"""
    day = date.fromisoformat(d)
    return schedule(date(day.year, 12, 31).isoformat()).get(d)


def phase_at(stamp):
    if stamp.tzinfo is None:
        raise ValueError("須使用有時區的時間")
    local = stamp.astimezone(EAST)
    today = local.date()
    wall = local.time()
    times = session(today.isoformat())
    tomorrow = session((today + timedelta(days=1)).isoformat())
    if times and times[0] <= stamp < times[1]:
        return "正規盤"
    if today >= NOTICE and ((wall >= time(21) and tomorrow) or (wall < time(4) and times)):
        return "夜盤候選（待確認）"
    if not times:
        return "休市"
    if stamp < times[0]:
        return "盤前候選" if wall >= time(4) else "非正規盤"
    if times[1].astimezone(EAST).hour != 16:
        return "提前收盤後（延長時段待確認）"
    return "盤後候選" if wall < time(20) else "非正規盤"


def describe(d, stamp):
    result = dict(
        美東交易日=d,
        觀察時段=phase_at(stamp),
        延長盤制度="供應商時段公告，交易所實施與日線成交範圍待確認",
        日曆="XNYS 一般盤代理",
        時區=US,
    )
    times = session(d)
    if not times:
        return result | dict(正規盤狀態="休市")
    start, end = times
    return result | dict(
        美東開盤=start.astimezone(EAST).isoformat(),
        美東收盤=end.astimezone(EAST).isoformat(),
        台灣開盤=start.astimezone(TAIPEI).isoformat(),
        台灣收盤=end.astimezone(TAIPEI).isoformat(),
        提早收盤=end.astimezone(EAST).hour < 16,
        正規盤狀態="未開盤" if stamp < start else "盤中" if stamp < end else "已結束",
    )


def metadata_issue(meta):
    if any(meta.get(k) not in (None, False, "false") for k in ("prepost", "includePrePost")):
        return "延長盤資料"
    if meta.get("session") not in (None, "regular", "REGULAR"):
        return "盤別不一致"
    if any(k in meta and meta[k] is not True for k in ("is_final", "isFinal")):
        return "供應商尚未完成日線"
    return ""


def regular_bar(d, captured, stamp=None, metadata=None):
    """日期標籤與發布分開。Yahoo 的日線時間戳須落在正規盤內。"""
    times = session(d)
    if not times or captured.tzinfo is None:
        return "日期或擷取時區不符"
    start, end = times
    if captured < end:
        return "正規盤尚未結束"
    meta = metadata or {}
    issue = metadata_issue(meta)
    if issue:
        return issue
    same_day = captured.astimezone(EAST).date().isoformat() == d
    if stamp is None and same_day:
        # Twelve Data 日線沒有可核實的同日最終發布時間，不能直接以收盤鐘點替代。
        return "同日正式日線發布尚待確認"
    if stamp is not None:
        if not start.timestamp() <= stamp < end.timestamp():
            return "時間戳不在正規盤"
        last = meta.get("regularMarketTime")
        if last is not None and last > captured.timestamp():
            return "正規盤成交時間晚於擷取時間"
        if (same_day and last is None) or (last is not None and last < end.timestamp()):
            return "供應商正規盤尚未完成"
        period = meta.get("currentTradingPeriod", {}).get("regular")
        if period and datetime.fromtimestamp(period["start"], EAST).date().isoformat() == d:
            if (period["start"], period["end"]) != (start.timestamp(), end.timestamp()):
                return "來源與交易日曆不符"
    return ""


def observed(rows, source, obj):
    """檢查個別原文。只保存固定的非敏感請求口徑，不存入網址。"""
    from .us import TD

    captured = []
    for i, (d, values, ref) in enumerate(rows):
        meta = obj["meta"]
        stamp = None
        if source == TD:
            entry = obj["values"][i]
            if any(part.get("adjust", "none") != "none" for part in (meta, entry)):
                raise ValueError("日線調整口徑不符")
        else:
            stamp = obj["timestamp"][i]
        issue = regular_bar(d, datetime.fromisoformat(ref["資料擷取時間"]), stamp, meta)
        if source == TD and not issue:
            # 全域及逐列明示的限制皆有效，後者不得抹去前者。
            issue = regular_bar(d, datetime.fromisoformat(ref["資料擷取時間"]), metadata=entry)
        contract = "1day/none/prepost=false" if source == TD else "1d/quote/prepost=false"
        captured.append((d, values, ref | {"日線請求": contract, "盤別異常": issue}))
    return captured
