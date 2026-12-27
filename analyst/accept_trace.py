"""唯讀驗收的證據索引。只解釋既有判定，不能向行情或帳本授權。"""

import hashlib
import json
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache

from . import sessions
from .field_quality import EVIDENCE_FAILURE
from .model import Problem
from .us import TD, YF

MISSING = "MISSING_SESSION_REQUEST"
MARKET = "MARKET_TIME_AFTER_CAPTURE"
SESSION = "SESSION_METADATA_CONFLICT"
HASH = "RAW_HASH_MISMATCH"
ACTION = "ACTION_EVIDENCE_MISSING"
INVALID = "HISTORICAL_EVIDENCE_INVALID"
BAR = "BAR_TIME_AFTER_CAPTURE"
PAIR = "CAPTURE_REFERENCE_MISMATCH"
ABSENT = "CAPTURE_RECORD_MISSING"
LABELS = {
    MISSING: "缺正規盤請求紀錄",
    MARKET: "回應市場時間晚於擷取",
    BAR: "日 K 時間標籤晚於擷取",
    "BAR_NOT_FINAL": "日 K 最終性不足",
    "BAR_SESSION_INVALID": "日 K 時間不在正規盤",
    SESSION: "盤別、調整或最終性旗標異常",
    HASH: "原文雜湊不符",
    ACTION: "公司行動證據不足",
    INVALID: "歷史或共同證據異常",
    ABSENT: "缺相符來源查詢紀錄",
    PAIR: "原文與擷取時間不符",
}
NAME = re.compile(r"[a-f0-9]{64}\.raw")
LEVELS = {"A": 0, "B": 1, "C": 2, "D": 3}
USES = {"允許": 0, "警告允許": 1, "不適用": 2, "限制": 3, "暫停": 4}


class RawMismatch(Problem):
    def __init__(self, name):
        if not NAME.fullmatch(name):
            raise Problem("原始檔名稱異常")
        self.digest = name[:-4]
        super().__init__(HASH + " 原始檔雜湊異常")


def instant(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError
    return stamp.astimezone(timezone.utc)


def query_index(reports):
    """只索引美股日線，原文內容相同仍可能有不同的擷取時間。"""
    index = defaultdict(set)
    for report in reports:
        for row in report.get("查詢紀錄", []):
            if not isinstance(row, dict) or row.get("HTTP") != 200:
                continue
            label = str(row.get("查詢", ""))
            name = str(row.get("原始檔", ""))
            match = re.match(r"^(yfinance|Twelve Data) (NVDA|VOO) ", label)
            if match and NAME.fullmatch(name):
                try:
                    index[(*match.groups(), name)].add(instant(row.get("資料擷取時間")))
                except (ValueError, TypeError, OverflowError):
                    continue
    return index


def read_bar_evidence(root, source, name):
    """一份原文只解碼一次，保留交易日索引及回應 metadata，不輸出任意文字。"""
    if not NAME.fullmatch(name):
        return INVALID, {}, {}
    path = root / "raw" / name
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        return INVALID, {}, {}
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() + ".raw" != name:
        return HASH, {}, {}
    obj = json.loads(body)
    if source == YF:
        result = obj["chart"]["result"][0]
        stamps = result["timestamp"]
        days = {datetime.fromtimestamp(t, sessions.EAST).date().isoformat(): t for t in stamps}
        return None, result["meta"], days
    return None, obj["meta"], {item["datetime"]: item for item in obj["values"]}


def inspect_ref(source, code, ref, day, read, queries):
    """回應時間、日線標籤、請求證據是獨立的觀察，不能用一個失敗遮住其他失敗。"""
    issues = set()
    detail = {}
    name = str(ref.get("原始檔", ""))
    if not ref.get("日線請求"):
        issues.add(MISSING)
    try:
        captured = instant(ref["資料擷取時間"])
        detail["擷取UTC"] = captured.isoformat()
        if queries is not None:
            stamps = queries.get((source, code, name))
            if not stamps:
                issues.add(ABSENT)
            elif captured not in stamps:
                issues.add(PAIR)
        error, meta, days = read(source, name)
        if error:
            issues.add(error)
        else:
            if meta["symbol"] != code:
                issues.add(INVALID)
            if source == YF:
                last = meta.get("regularMarketTime")
                if last is not None and last > captured.timestamp():
                    issues.add(MARKET)
                    market = datetime.fromtimestamp(last, timezone.utc)
                    detail.update(
                        市場UTC=market.isoformat(),
                        市場減擷取微秒=(market - captured) // timedelta(microseconds=1),
                    )
                stamp = days[day]
                if stamp > captured.timestamp():
                    issues.add(BAR)
                times = sessions.session(day)
                if not times or not times[0].timestamp() <= stamp < times[1].timestamp():
                    issues.add("BAR_SESSION_INVALID")
                elif (
                    captured < times[1]
                    or (last is not None and last < times[1].timestamp())
                    or (
                        last is None
                        and captured.astimezone(sessions.EAST).date().isoformat() == day
                    )
                ):
                    issues.add("BAR_NOT_FINAL")
                period = meta.get("currentTradingPeriod", {}).get("regular")
                if (
                    times
                    and period
                    and datetime.fromtimestamp(period["start"], sessions.EAST).date().isoformat()
                    == day
                    and (period["start"], period["end"]) != tuple(t.timestamp() for t in times)
                ):
                    issues.add(SESSION)
                parts = [meta]
            else:
                parts = [meta, days[day]]
                if (
                    not sessions.session(day)
                    or captured.astimezone(sessions.EAST).date().isoformat() <= day
                ):
                    issues.add("BAR_NOT_FINAL")
            if any(
                sessions.metadata_issue(part)
                or (source == TD and part.get("adjust", "none") != "none")
                for part in parts
            ):
                issues.add(SESSION)
            expected = "1day/none/prepost=false" if source == TD else "1d/quote/prepost=false"
            if (
                ref.get("日線請求") not in (None, expected)
                or ref.get("行情時段", "一般交易日K") != "一般交易日K"
            ):
                issues.add(SESSION)
            if ref.get("盤別異常") and not issues - {MISSING, PAIR, ABSENT}:
                issues.add(INVALID)
    except (
        OSError,
        KeyError,
        ValueError,
        TypeError,
        ArithmeticError,
        IndexError,
        AttributeError,
        RecursionError,
    ):
        issues.add(INVALID)
    return issues, detail


def evidence(root, shadow, contexts, queries):
    """去重鍵包含代號、來源、原文與擷取。引用單位為代號加交易日。"""
    read = lru_cache(maxsize=128)(lambda source, name: read_bar_evidence(root, source, name))
    groups = defaultdict(set)

    for s in shadow["標的"]:
        code = s["代號"]
        daily = s["欄位驗證"]["逐日"]
        pairs = s.get("美股交叉驗證", {}).get("逐日", {})
        prefix = contexts.get(code, (None, {}, None))[1]
        for day in sorted(set(prefix) | set(daily)):
            bad = set()
            item = daily.get(day)
            history = prefix.get(day, {})
            safety = item["共同檢查"] if item else history
            if s["交易所"] != "TWSE":
                pair = pairs.get(day, history.get("雙邊日線", {}))
                for source in (TD, YF):
                    ref = pair.get(source)
                    if not ref:
                        continue
                    name = str(ref.get("原始檔", ""))
                    ident = name[:-4] if NAME.fullmatch(name) else None
                    issues, detail = inspect_ref(source, code, ref, day, read, queries)
                    for reason in issues:
                        groups[code, source, ident, reason, tuple(detail.items())].add(day)
                    bad.update(issues)
            if not s["欄位驗證"]["公司行動核實"]:
                groups[code, "公司行動", None, ACTION, ()].add(day)
            elif safety.get("等級") == "D" and (
                safety.get("原因") != EVIDENCE_FAILURE or not bad - {MISSING, PAIR, ABSENT}
            ):
                groups[code, "共同檢查", None, INVALID, ()].add(day)
    events = []
    for (code, source, ident, reason, detail), days in sorted(
        groups.items(), key=lambda kv: str(kv[0])
    ):
        events.append(
            dict(
                編號=len(events) + 1,
                代號=code,
                來源=source,
                原文SHA256=ident,
                原因碼=reason,
                引用日期=sorted(days),
                **dict(detail),
            )
        )
    return events


def windows(item):
    # 止跌的波段、動能、量能可能各有不同的起日。
    parts = item.get("明細", {}).get("輸入檢查") if item["指標"] == "止跌訊號" else None
    if parts:
        return [
            (name, parts[name].get("起日"), parts[name]["迄日"])
            for name in ("波段", "動能", "量能")
        ]
    return [(item["欄位組"], item.get("起日"), item["迄日"])]


def lineage(root, shadow, values, contexts, queries):
    from .accept_report import day, purpose

    events = evidence(root, shadow, contexts, queries)
    records = []

    def link(code, name, decision, ranges):
        links = []
        reasons = set()
        for i in events:
            if i["代號"] != code:
                continue
            if any(start and start <= d <= end for _, start, end in ranges for d in i["引用日期"]):
                links.append(i["編號"])
                reasons.add(i["原因碼"])
        # 共用回應與授權窗重疊，不能單憑這點將另一個 D 級原因歸咎於時間。
        reason = decision.get("原因", "")
        if decision["等級"] == "D" and ("歷史" in reason or "固定起算前段" in reason):
            reasons.add(INVALID)
        records.append(
            dict(
                代號=code,
                用途=name,
                等級=decision["等級"],
                使用=decision["使用"],
                時間限制可追溯=reason == EVIDENCE_FAILURE and MARKET in reasons,
                依賴期間=[dict(輸入=k, 起日=day(start), 迄日=day(end)) for k, start, end in ranges],
                原因碼=sorted(reasons),
                證據編號=links,
            )
        )

    for s in shadow["標的"]:
        link(s["代號"], "收盤估值", s["收盤授權"], [("收盤價", s["指定日"], s["指定日"])])
    for item in values:
        link(item["股票代號"], purpose(item["指標"]), item, windows(item))
    stats = {}
    for reason in sorted({v["原因碼"] for v in events} | {k for r in records for k in r["原因碼"]}):
        selected = [v for v in events if v["原因碼"] == reason]
        stats[reason] = dict(
            原文數=len({v["原文SHA256"] for v in selected if v["原文SHA256"]}),
            引用日數=len({(v["代號"], d) for v in selected for d in v["引用日期"]}),
            用途數=sum(reason in r["原因碼"] for r in records),
        )
    other = sum(bool(set(r["原因碼"]) - {MISSING, MARKET}) for r in records)
    return dict(
        版本=1,
        異常=events,
        統計=stats,
        其他證據異常用途數=other,
        用途=records,
        自動核准發布=False,
        複核="未指定基準，待人工複核",
    )


def compare(before, records):
    """與明確基準逐鍵比較，每項只計一次。未解釋是另一個可重疊的複核標記。"""
    after = {(x["代號"], x["用途"]): x for x in records}
    if len(after) != len(records):
        raise Problem("重複用途")
    counts = dict(收緊=0, 放寬=0, 不變=0, 新增=0, 消失=0, 未解釋=0)
    changes = []
    for key in sorted(before.keys() | after.keys()):
        old = before.get(key)
        row = after.get(key)
        new = (row["等級"], row["使用"]) if row else None
        codes = set(row["原因碼"]) if row else set()
        if old == new:
            counts["不變"] += 1
            continue
        if old is None:
            kind = "新增"
        elif new is None:
            kind = "消失"
        else:

            def rank(state):
                return USES[state[1]], LEVELS[state[0]]

            kind = "收緊" if rank(new) > rank(old) else "放寬"
        explained = (
            old == ("C", "限制")
            and new == ("D", "暫停")
            and row.get("時間限制可追溯") is True
            and codes == {MISSING, MARKET}
        )
        counts[kind] += 1
        counts["未解釋"] += not explained
        changes.append(
            dict(
                代號=key[0],
                用途=key[1],
                變化=kind,
                原判定=old,
                現判定=new,
                已解釋=explained,
                原因碼=sorted(codes),
            )
        )
    return dict(統計=counts, 變動=changes)


def baseline(previous, current, report):
    """從明確指定的同批舊驗收重建當時逐欄判定。禁止自動選取其他報告。"""
    from . import accept_report, field_quality
    from .verify import check

    check(
        previous["功能驗收"] == "通過"
        and previous["環境"]["未提交異動"] is False
        and re.fullmatch(r"[a-f0-9]{40}", previous["環境"]["Commit"])
        and previous["報告格式"] == 1
        and previous["模式"] == "離線"
        and previous["輸出摘要"] == current["輸出摘要"]
        and previous["指定日"] == current["指定日"]
        and previous["批次"] == current["批次"],
        "驗收基準版本、批次或雜湊不一致",
    )
    delta = previous["授權對照"]
    check(delta["版本"] == field_quality.VERSION, "基準無相容授權證據")
    states = {}
    for x in previous["技術指標"]["逐項"]:
        key = (
            accept_report.choice(x["代號"], accept_report.SYMBOLS),
            accept_report.purpose(x["指標"]),
        )
        check(key not in states, "基準用途重複")
        states[key] = (
            accept_report.choice(x["等級"], LEVELS),
            accept_report.choice(x["使用"], USES),
        )
    for s in report["標的"]:
        gate = field_quality.close_gate(s)
        states[s["代號"], "收盤估值"] = gate["等級"], gate["使用"]
    check(len(states) == delta["比較項數"], "基準用途數不符")
    modern = field_quality.enabled(report)
    seen = set()
    for item in delta["差異"]:
        key = item["代號"], item["用途"]
        old = item["舊等級"], item["舊使用"]
        new = (
            accept_report.choice(item["新等級"], LEVELS),
            accept_report.choice(item["新使用"], USES),
        )
        check(
            key not in seen and old != new and states.get(key) == (new if modern else old),
            "基準授權差異不符",
        )
        seen.add(key)
        states[key] = new
    return states


def review(delta, before=None):
    trace = delta["證據追蹤"]
    flags = trace["其他證據異常用途數"] or set(trace["統計"]) & {PAIR, ABSENT, HASH}
    trace["自動核准發布"] = False
    trace["複核"] = "未指定基準，待人工複核"
    trace.pop("基準對照", None)
    if before is not None:
        change = compare(before, trace["用途"])
        trace["基準對照"] = change
        trace["複核"] = (
            "待人工複核" if flags or change["統計"]["未解釋"] else "變動可追溯，仍需發布審查"
        )
