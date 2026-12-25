"""固定 EMA 起算日與逐批證據。只沿用不晚於指定日、可銜接的已核准歷史。"""

import hashlib
import json
from collections import Counter

from .field_quality import (
    CATALOG,
    CLOSE,
    authorization,
    evidence_reader,
    historical_close,
)
from .field_quality import VERSION as FIELD_VERSION
from .history import raw_object
from .model import ADJUST, FIELDS, Problem, price_defects
from .quality import PRICE, bar_pair
from .quality import VERSION as QUALITY
from .us import YF

VERSION = "0.2.0-3"
BARRIERS = {"分割", "反分割", "權", "權息"}


def digest(obj):
    body = json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(body.encode()).hexdigest()


def capture(s, rows, report):
    """只保留本批視窗。無法授權的日期也要存下，不得回退到舊 A。"""
    end, code = s["指定日"], s["代號"]
    days = [d for d in s.get("預期交易日", []) if d <= end]
    if not days or days[-1] != end or days != sorted(set(days)):
        return {}
    selected = [r for r in rows if r["股票代號"] == code and r["交易日期"] <= end]
    counts = Counter(r["交易日期"] for r in selected)
    bars = {r["交易日期"]: r for r in selected}
    actions = s.get("調整行情", {})
    events = {
        e["生效日"]: e
        for e in report.get("公司行動", [])
        if e["股票代號"] == code and e["生效日"] <= end
    }
    source = s.get("來源", "")
    result = {}
    for d in days:
        r = bars.get(d, {})
        quality = s["資料品質"]["逐日"].get(d, {}).get(PRICE, {})
        grouped = quality
        if "欄位驗證" in s:
            quality = authorization(s, [CLOSE], [d])
        event = events.get(d, {})
        typ = actions.get("生效日", {}).get(d)
        if (
            counts[d] != 1
            or r.get("資料來源") != source
            or source not in ADJUST
            or r.get("價格調整方式") != ADJUST[source]
            or r.get("交易所") != s["交易所"]
            or r.get("幣別") != ("TWD" if s["交易所"] == "TWSE" else "USD")
            or price_defects(r)
            or actions.get("狀態") != "限制"
        ):
            quality = {"等級": "D", "原因": "價格、來源口徑或公司行動證據不完整"}
        try:
            pair = bar_pair(s, d, bars)
        except KeyError:
            pair = {}
            quality = {"等級": "D", "原因": "缺少逐日交叉核對證據"}
        refs = [(v or {}).get("原始檔") for v in pair.values()]
        if s["交易所"] == "TWSE":
            refs.extend(actions.get("原始檔", []))
        if (pair.get(YF) or {}).get("當日分割"):
            typ = "分割"
        result[d] = {
            "收盤價": r.get("收盤價"),
            "來源": source,
            "價格口徑": r.get("價格調整方式"),
            "價格組": [r.get(k) for k in ("開盤價", "最高價", "最低價", "收盤價")],
            "等級": quality.get("等級", "D"),
            "原因": quality.get("原因", "缺少價格品質證據"),
            "事件": typ,
            "因子": event.get("價格因子"),
            "原始檔": refs,
            "規則": report.get("品質規則版本", QUALITY),
        }
        if "欄位驗證" in s:
            result[d].update(欄位授權版本=FIELD_VERSION, 舊價格=grouped)
            if result[d]["等級"] == "A":
                keys = (
                    *FIELDS,
                    "原始檔",
                    "資料擷取時間",
                    "價格調整方式",
                    "日線請求",
                    "盤別異常",
                    "當日分割",
                )
                result[d]["雙邊日線"] = {
                    name: {k: bar[k] for k in keys if k in bar} for name, bar in pair.items() if bar
                }
    return result


def boundary(s, current, anchor, raw):
    """250 日窗的首日仍可能是跨界日。原始公司行動表包含首日，調整日 K 不會列它。"""
    if not current or not anchor or s["交易所"] != "TWSE":
        return
    first = next(iter(current))
    if first <= anchor or current[first]["等級"] != "A":
        return
    from .adjustments import DIVIDEND, SPLIT, tw_events

    try:
        events = []
        for key in (SPLIT, DIVIDEND):
            ref = s["調整行情"]["事件查詢"][key]
            obj = raw_object(raw, ref["原始檔"])
            if obj["status"] != 200 or not isinstance(obj["data"], list):
                raise Problem("事件證據不完整")
            items = [i for i in obj["data"] if i["stock_id"] == s["代號"] and i["date"] == first]
            events += tw_events(s["代號"], [anchor, first], {key: (items, ref)})
        if len(events) > 1:
            raise Problem("首日多筆事件待核")
        if events:
            current[first].update(事件=events[0]["類型"], 因子=events[0]["價格因子"])
    except (Problem, OSError, KeyError, TypeError, ValueError, ArithmeticError):
        current[first].update(等級="D", 原因="跨視窗首日公司行動無法核實")


def prepare(db, report, rows, raw, *, replay=False, compare=False):
    """正式輸出及離線驗收走同一條重建路徑。僅讀取本批之前的歷史。"""
    audit = {}
    contexts = {}
    pending = []
    run = report["執行時間"]
    real = report.get("資料類型") not in (None, "模擬", "模擬資料", "隔離模擬")
    checked = {}

    def intact(name):
        if not isinstance(name, str) or not name:
            return False
        if name not in checked:
            try:
                raw_object(raw, name)
                checked[name] = True
            except (ValueError, TypeError, Problem, OSError):
                checked[name] = False
        return checked[name]

    for s in report["標的"]:
        code, end = s["代號"], s["指定日"]
        current = capture(s, rows, report)
        saved = db.execute(
            "SELECT start FROM ema_anchors WHERE code=? AND version=?", (code, VERSION)
        ).fetchone()
        anchor = saved[0] if saved else next(iter(current), None)
        if real:
            boundary(s, current, anchor, raw)
        cutoff = 2**63 - 1
        if replay:
            row = db.execute(
                "SELECT id,payload,checksum,day,start,audit FROM ema_windows WHERE code=? AND version=? AND run=?",
                (code, VERSION, run),
            ).fetchone()
            if not row or row[3] != end:
                raise Problem(code + " 遞迴輸入紀錄與本批資料不符")
            cutoff = row[0]
        initial = db.execute(
            "SELECT start FROM ema_windows WHERE code=? AND version=? AND start IS NOT NULL AND id<? ORDER BY id LIMIT 1",
            (code, VERSION, cutoff),
        ).fetchone()
        if replay and not initial and not current:
            anchor = None
        if initial and saved != initial:
            reason = "固定起算日遺失或不符，禁止重設"
            anchor = None
            audit[code] = {
                "固定起算日": None,
                "公式版本": VERSION,
                "修訂": [],
                "暫停原因": reason,
                "沿用日數": 0,
            }
            contexts[code] = (None, {}, reason)
        else:
            audit[code], contexts[code] = assemble(
                db, s, current, anchor, cutoff, intact, real, raw=raw
            )
        audit[code]["前置檢查"] = {
            label: authorize(contexts[code], end, n)
            for label, n in (("EMA12", 12), ("EMA26", 26), ("MACD", 34))
        }
        if (
            replay
            and not compare
            and (
                json.loads(row[1]) != current
                or row[2] != digest([current, audit[code]])
                or json.loads(row[5]) != audit[code]
                or row[4] != anchor
                or (current and not initial and not saved)
            )
        ):
            raise Problem(code + " 遞迴輸入紀錄與本批資料不符")
        pending.append((run, code, VERSION, end, anchor, current, audit[code]))
    return audit, contexts, pending


def assemble(db, s, current, anchor, cutoff, intact, real, *, raw=None):
    code, end = s["代號"], s["指定日"]
    changes = []
    info = {"公式版本": VERSION, "固定起算日": anchor, "修訂": changes, "沿用日數": 0}

    def fail(reason):
        info["暫停原因"] = reason
        return info, (anchor, {}, reason)

    def calendar_error(reason):
        info["日曆異動"] = True
        return fail(reason)

    if anchor and end < anchor:
        return fail("指定日早於固定起算日，無法計算")
    if not current or not anchor:
        return fail("缺少指定日正式日線或交易日曆異常")
    period = {d: v for d, v in current.items() if anchor <= d <= end}
    if anchor >= min(current) and anchor not in period:
        return calendar_error("固定起算日不在當前交易日曆內")
    # 由新到舊取每一日最近已知的檢查結果。舊的區段必須重疊，不能假設兩端之間沒有漏日。
    prev = {}
    first = min(period)
    edge = first
    # 每個交易日只能有一個前一交易日。倒序讀到較早重查的區段時，先記錄連結，待中段銜接。
    previous_day = dict(zip(list(period)[1:], period))
    known = set(period)
    evidence = db.execute(
        "SELECT payload,checksum,audit FROM ema_windows WHERE code=? AND version=? AND id<? AND day<=? AND day>=? ORDER BY id DESC",
        (code, VERSION, cutoff, end, anchor),
    )
    for payload, checksum, audit in evidence:
        try:
            batch = json.loads(payload)
            prior = json.loads(audit)
            if digest([batch, prior]) != checksum:
                return fail("歷史品質證據雜湊異常")
        except (TypeError, ValueError):
            return fail("歷史品質證據無法解析")
        if not batch:
            continue
        dates = sorted(d for d in batch if anchor <= d <= end)
        if not dates:
            continue
        if prior.get("日曆異動"):
            # 不接納變更的日曆，也不能略過這批直接沿用更舊的 A 級。重新覆核後才放行。
            for d in dates:
                prev.setdefault(d, batch[d] | {"等級": "D", "原因": "交易日曆異動待重新驗證"})
            continue
        # 同區間若增減交易日，不能推移種子日或跳過缺日。保留原始批次供人工複核。
        for before, after in zip(dates, dates[1:]):
            if previous_day.setdefault(after, before) != before:
                return calendar_error(after + " 歷次交易日曆不一致，須複核種子及期間")
        known.update(dates)
        for d in dates:
            prev.setdefault(d, batch[d])
        while edge in previous_day:
            edge = previous_day[edge]
        if edge == anchor and min(dates) <= first:
            break
    if edge != anchor or (first > anchor and anchor not in prev):
        return fail("固定起算日至本批間缺少可銜接的歷史品質證據")
    ordered = sorted(known)
    if any(previous_day.get(b) != a for a, b in zip(ordered, ordered[1:])):
        return calendar_error("歷次交易日曆不一致，須複核種子及期間")
    # 事件恰在本批第一日時，第一階段調整表不處理當日因子。沿用重疊日已知的事件屏障。
    if first > anchor and prev[first]["事件"] in BARRIERS and not period[first]["事件"]:
        period[first] = period[first] | {"事件": prev[first]["事件"], "因子": prev[first]["因子"]}
    current[first] = period[first]
    for d, v in period.items():
        if d in prev:
            diff = {
                k: [prev[d].get(k), x]
                for k, x in v.items()
                if k not in ("原始檔", "雙邊日線") and x != prev[d].get(k)
            }
            if diff:
                changes.append(
                    {"日期": d, "異動": diff, "原證據": prev[d]["原始檔"], "新證據": v["原始檔"]}
                )
    prefix = {d: prev[d] for d in ordered if d < first}
    # 不重設固定起算日。舊版前綴缺逐欄原證時僅能維持未授權。
    if "欄位驗證" in s:
        reader = evidence_reader(raw.parent, CATALOG[code], end) if raw is not None else None
        for d, v in prefix.items():
            if v.get("欄位授權版本") != FIELD_VERSION:
                prefix[d] = v | {"等級": "D", "原因": "固定起算前段缺少逐欄證據，待重新驗證"}
            elif v["等級"] == "A" and (
                not reader or not historical_close(reader, CATALOG[code], d, v)
            ):
                return fail(d + " 歷史雙來源收盤原文或盤別不符")
    else:
        for d, v in prefix.items():
            if "欄位授權版本" in v:
                prefix[d] = v | v["舊價格"]
    series = prefix | period
    info.update(沿用日數=len(prefix), 輸入摘要=digest(series), 檢查日數=len(series))
    for d, v in series.items():
        if v["規則"] != QUALITY or v["來源"] != s["來源"] or v["價格口徑"] != ADJUST.get(s["來源"]):
            return fail(d + " 價格來源、品質規則或調整口徑不一致")
        if real and v["等級"] == "A":
            refs = v["原始檔"]
            if len(refs) < (4 if s["交易所"] == "TWSE" else 2) or not all(map(intact, refs)):
                return fail(d + " 缺少可驗證的價格或事件原始檔")
    return info, (anchor, series, None)


def authorize(context, end, minimum):
    """遞迴使用所有起算日後價格。純數值指標沒有 B 級條件豁免。"""
    anchor, series, error = context
    gate = dict(起日=anchor, 迄日=end, 檢查日數=len(series), 欄位組=[PRICE])

    def stop(reason):
        return gate | dict(使用="暫停", 等級="D", 原因=reason)

    if error:
        return stop(error)
    if series and (
        list(series) != sorted(series)
        or next(iter(series)) != anchor
        or next(reversed(series)) != end
    ):
        return stop("固定起算日、指定日或歷史排序不符")
    if len(series) < minimum:
        return stop(f"預熱不足，固定起算後至少需 {minimum} 日")
    for d, v in series.items():
        if d > anchor and v["事件"] in BARRIERS:
            return stop(d + " 原始期間跨分割或除權，須另核對可比口徑")
    worst = max(series.values(), key=lambda v: v["等級"])
    level = worst["等級"]
    if level == "D":
        return stop(worst["原因"])
    if level != "A":
        return gate | dict(等級=level, 使用="限制", 原因=worst["原因"])
    return gate | dict(等級="A", 使用="允許", 原因="固定起算日以來各日價格均驗證一致")
