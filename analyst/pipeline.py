"""單一來源的增量更新與收盤核對。"""

import logging
from collections import Counter
from functools import partial
from zoneinfo import ZoneInfo

from . import adjustments, us
from .history import monthly
from .model import (
    ADJUST,
    ASSETS,
    NET,
    TW,
    US,
    Problem,
    calendar,
    compare,
    day,
    defects,
    phase,
    taiwan_session,
)
from .sources import CBC, Client, safe_error
from .twelve import MetadataError
from .updates import HistoryCheck, Update


def window(days, cached, refresh):
    # 僅補缺段，例行更新重查最後兩日以檢查修訂。
    needed = [d for d in days if d not in cached or cached[d].get("異常")]
    if refresh:
        return days[0], days[-1]
    return min(needed + days[-2:]), days[-1]


def target_status(rows, target, state):
    if state not in ("已收盤", "盤後"):
        return {"狀態": state, "收盤價": None}
    if target not in rows:
        return {"狀態": "指定日無正式收盤資料", "收盤價": None}
    r = rows[target]
    return {"狀態": r["資料驗證狀態"], "收盤價": None if r.get("異常") else r["收盤價"]}


class Pipeline:
    def __init__(self, client, store, now, refresh=False, recheck=None):
        self.update = Update(client.directory) if isinstance(client, Client) else None
        if self.update:
            client.update = self.update
            client.audit = []
        self.history = None
        self.recheck = recheck
        self.revision_start = len(store.revisions)
        self.c, self.db, self.now, self.refresh = client, store, now, refresh
        self.report = {
            "執行時間": now.isoformat(),
            "資料類型": "實際來源查詢",
            "日曆": {},
            "標的": [],
            "警示": [],
        }
        self.output = {"日K": [], "法人": [], "匯率": []}

    def warn(self, label, error):
        msg = label + "　" + safe_error(error)
        logging.warning(msg)
        self.report["警示"].append(msg)

    def attempt(self, label, func, default):
        try:
            return func()
        except (
            OSError,
            Problem,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
        ) as ex:
            self.warn(label, ex)
            return default

    def sessions(self, tw, end):
        base = calendar(tw, end)
        if not tw:
            self.report["日曆"]["美股"] = "XNYS（兩檔共用美股一般交易時段）"
            return base

        def from_provider():
            dates, _ = self.c.finmind("TaiwanStockTradingDate")
            all_dates = {day(x["date"]) for x in dates}
            selected = sorted(d for d in all_dates if min(base) <= d <= end.isoformat())
            if (
                len(selected) < 250
                or max(all_dates) < max(base)
                or len(set(base) ^ set(selected)) > 15
            ):
                raise Problem("FinMind 交易日涵蓋範圍不足或與日曆差異過大")
            self.report["日曆"]["台股"] = "FinMind TaiwanStockTradingDate"
            self.report["日曆"]["與 XTAI 差異"] = sorted(set(base) ^ set(selected))
            return {d: taiwan_session(d) for d in selected}

        self.report["日曆"]["台股"] = "XTAI 備援，臨時休市待核"
        return self.attempt("台股交易日", from_provider, base)

    def reusable(self, kind, asset, source, rows):
        if not self.history:
            return rows
        keep = {d: r for d, r in rows.items() if self.history.valid(kind, asset, source, d, r)}
        if len(rows) != len(keep):
            self.report.setdefault("歷史證據失效", []).append(
                {
                    "代號": asset.code if asset else "USD/TWD",
                    "來源": source,
                    "類別": kind,
                    "重新核對日": sorted(rows.keys() - keep.keys()),
                }
            )
        return keep

    def series(self, a, days, official, summary):
        preferred = "FinMind" if a.tw else "Twelve Data"
        choices = []
        stale = {}
        summary["預期交易日"] = days
        summary["日期異常"] = {}
        if a.tw:
            summary["證交所日K"] = {d: r for d, r in official.items() if d in days}
        for source in (preferred, "yfinance"):
            cached = self.db.load("K", a.code, source, days[0], days[-1])
            cached = {d: r for d, r in cached.items() if d in days}
            cached = self.reusable("日K", a, source, cached)
            start, end = window(days, cached, self.refresh)
            if a.tw:
                # 舊月重新核對時同步檢查主來源修訂，不把舊主來源與新官網資料誤判為永久衝突。
                reloaded = {
                    m["月份"]
                    for m in summary.get("月表核對", [])
                    if m["方式"] == "查詢" and m["月份"] != days[-1][:7]
                }
                start = min(
                    [start] + [d for d in days if d[:7] in reloaded or d[:7] == self.recheck]
                )
            audit_start = len(self.c.audit)
            errors = []
            if source == "Twelve Data" and not self.c.td:
                errors.append("未設定 Twelve Data 金鑰，略過主來源")
                self.warn(a.code, Problem(errors[0]))
                raw = []
            else:
                try:
                    raw = self.c.bars(source, a, start, end)
                    if (
                        source == "yfinance"
                        and start != days[0]
                        and any(
                            not ref.get("盤別異常")
                            and d in cached
                            and cached[d]["收盤價"] != p["收盤價"]
                            for d, p, ref in raw
                        )
                    ):
                        self.warn(
                            a.code, Problem("備援重疊日期價格有變，重查全段以避免分割口徑不一")
                        )
                        start = days[0]
                        raw = self.c.bars(source, a, start, end)
                        cached = {}
                    if not raw:
                        raise Problem("查詢區間無資料")
                except Exception as ex:
                    errors = ex.errors if isinstance(ex, MetadataError) else [safe_error(ex)]
                    for message in errors:
                        self.warn(a.code + " " + source, Problem(message))
                    raw = []
            # 在任何寫入、去重及修訂前隔離不合時段的回應，保留原始檔。
            if not a.tw:
                rejected_sessions = {d: ref["盤別異常"] for d, _, ref in raw if ref.get("盤別異常")}
                if rejected_sessions:
                    summary["日期異常"].update(rejected_sessions)
                    errors.append("盤別或正式日線未確認")
                    raw = [item for item in raw if item[0] not in rejected_sessions]
            counts = Counter(d for d, _, _ in raw)
            duplicates = sorted(d for d in counts if counts[d] > 1)
            rejected = sorted(d for d in counts if d not in days or not start <= d <= end)
            for d in duplicates:
                if d in days:
                    summary["日期異常"][d] = source + " 日期重複"
            if rejected or any("交易日期格式異常" in error for error in errors):
                for d in days:
                    if start <= d <= end:
                        summary["日期異常"][d] = source + " 回應日期越界或格式錯誤，該查詢區間待核"
            if duplicates or rejected:
                self.warn(
                    a.code + " " + source,
                    Problem(f"重複日期 {duplicates}，非交易日或越界日期 {rejected}"),
                )
            # 美股只有本次回應能進入重查區間。台股保留歷史證據、按舊規則標 C，
            # 保留原來源排序與證據，不可當作指定日成功更新。
            records = dict(cached) if a.tw else {d: r for d, r in cached.items() if d < start}
            missing = sorted(d for d in cached if d >= start and d not in counts)
            if missing:
                summary.setdefault("重查未取得", {})[source] = missing
                self.warn(
                    a.code + " " + source,
                    Problem(f"更新未完成，{len(missing)} 日未回傳，不授權舊值"),
                )
            if self.update:
                self.update.stats[source].setdefault("重用日K", 0)
                self.update.stats[source]["重用日K"] += sum(d < start for d in records)
            stale[source] = missing if a.tw else []
            for r in records.values():
                # 比對狀態只屬於當次執行，不沿用舊的官方核對結果。
                r.pop("衝突欄位", None)
                r.pop("證交所原始檔", None)
                if not r["異常"]:
                    r["資料驗證狀態"] = us.SINGLE
            if a.tw and days[-1] in cached and days[-1] not in counts:
                self.warn(a.code + " " + source, Problem("本次未回傳最後交易日，僅有同日歷史快取"))
            for d, p, ref in raw:
                if d in rejected:
                    continue
                if d in duplicates:
                    self.db.discard("K", a.code, source, d)
                    records.pop(d, None)
                    continue
                issues = defects(p)
                status = "異常，無法驗證" if issues else "單一來源，欄位檢查通過"
                records[d] = {
                    "股票代號": a.code,
                    "名稱": a.name,
                    "類型": a.kind,
                    "交易所": a.exchange,
                    "交易日期": d,
                    "市場時區": a.zone,
                    **p,
                    "成交量單位": "股",
                    "幣別": a.currency,
                    "資料來源": source,
                    **ref,
                    "價格調整方式": ADJUST[source],
                    "行情時段": "一般交易日K",
                    "資料驗證狀態": status,
                    "異常": "、".join(issues),
                }
            for d, r in records.items():
                if d not in official or r["異常"]:
                    continue
                ref = official[d]
                if defects(ref):
                    self.warn(a.code + " " + d, Problem("證交所欄位異常"))
                    continue
                diff = compare(r, ref)
                r["證交所原始檔"] = ref["原始檔"]
                r["資料驗證狀態"] = "與證交所一致" if not diff else "與證交所衝突，待查"
                r["衝突欄位"] = "、".join(diff)
                if diff:
                    self.warn(a.code + " " + d, Problem("與證交所衝突：" + "、".join(diff)))
            if a.tw:
                for d in stale[source]:
                    records[d]["資料驗證狀態"] = "本次未取得，僅有歷史快取"
                self.db.save("K", a.code, source, records)
            good = {d for d in records if not records[d]["異常"]}
            score = (days[-1] in good, len(good))
            choices.append((score, source, records))
            if not a.tw:
                requests = self.c.audit[audit_start:]
                count = requests[-1].get("回傳筆數", len(raw)) if requests else len(raw)
                us.record_query(
                    summary,
                    a.code,
                    source,
                    days,
                    start,
                    end,
                    count,
                    good,
                    duplicates,
                    rejected,
                    errors,
                )
            elif len(good) == len(days):
                break
        _, source, rows = max(choices, key=lambda c: c[0])
        if not a.tw:
            us.finalize(summary, a.code, days, choices, source)
            for _, name, records in choices:
                self.db.save("K", a.code, name, records)
            check = summary["美股交叉驗證"]
            if not check["通過"]:
                self.warn(
                    a.code,
                    Problem(
                        f"美股雙來源驗證未通過，衝突 {check['衝突筆數']} 日，未比對 {check['未比對筆數']} 日，指定日{check['指定日']}"
                    ),
                )
        summary.update(
            來源=source,
            行情快取日=stale[source],
            筆數=len(rows),
            預期筆數=len(days),
            缺漏=sorted(set(days) - rows.keys()),
            異常={d: r["異常"] for d, r in rows.items() if r["異常"]},
            衝突={d: r["衝突欄位"] for d, r in rows.items() if r.get("衝突欄位")},
            首日=min(rows, default=None),
            末日=max(rows, default=None),
        )
        self.output["日K"].extend(rows[d] for d in sorted(rows))
        return rows

    def chips(self, a, days, target, t86, summary):
        rows = self.db.load("法人", a.code, "FinMind", days[0], days[-1])
        rows = {d: r for d, r in rows.items() if d in days}
        rows = self.reusable("法人", a, "FinMind", rows)
        start, end = window(days, rows, self.refresh)
        fresh = self.attempt(a.code + " 法人", lambda: self.c.chips(a.code, start, end), {})
        summary["法人快取日"] = [d for d in rows if d >= start and d not in fresh]
        rows = {d: r for d, r in rows.items() if d < start}
        summary["證交所法人"] = t86.get(a.code)
        for r in rows.values():
            r.pop("證交所原始檔", None)
            r["資料驗證狀態"] = r.get("異常") or "單一來源，未交叉核對"
        if target in days and target not in fresh:
            self.warn(a.code, Problem("本次未取得指定日法人資料"))
        for d, r in fresh.items():
            if d not in days:
                self.warn(a.code + " " + d, Problem("法人日期不在交易日範圍"))
                continue
            if any(r[k] is None for k in NET):
                r.setdefault("異常", "法人欄位不完整")
            rows[d] = {
                "股票代號": a.code,
                "交易日期": d,
                "單位": "股",
                "資料來源": "FinMind",
                **r,
                "資料驗證狀態": r.get("異常", "單一來源，未交叉核對"),
            }
        if target in rows and a.code in t86 and not rows[target].get("異常"):
            r = rows[target]
            official = t86[a.code]
            ok = all(r[k] == official[k] for k in NET)
            r["證交所原始檔"] = official["原始檔"]
            r["資料驗證狀態"] = "與證交所一致" if ok else "與證交所衝突，待查"
            if not ok:
                self.warn(a.code, Problem("法人買賣超與證交所衝突"))
        self.db.save("法人", a.code, "FinMind", rows)
        self.output["法人"].extend(rows[d] for d in sorted(rows))
        summary.update(
            法人筆數=len(rows),
            法人缺漏=sorted(set(days) - rows.keys()),
            法人異常=[d for d in rows if rows[d].get("異常")],
            指定日法人=rows.get(target, {"資料驗證狀態": "指定日無法人資料"}),
        )

    def fx(self, target):
        code, src = "USD/TWD", "中央銀行"
        rows = self.db.load("匯率", code, src, "1900-01-01", target)
        # 僅核對當下需要的 250 列。缺證據時不可用更早日期湊數。
        rows = dict(sorted(rows.items())[-250:])
        rows = self.reusable("匯率", None, src, rows)
        cached = set(rows)
        url, seen, duplicates = CBC, set(), set()
        visited = set()
        for _ in range(60):
            if not url:
                break
            if url in visited:
                self.warn("央行", Problem("本次未完成，分頁重複"))
                break
            visited.add(url)
            values, url = self.attempt("央行", partial(self.c.fx_page, url), ([], None))
            for d, value in values:
                if d > target or d > self.now.astimezone(ZoneInfo(TW)).date().isoformat():
                    continue
                if d in seen:
                    duplicates.add(d)
                    self.warn("央行 " + d, Problem("重複匯率日期"))
                    self.db.discard("匯率", code, src, d)
                    rows.pop(d, None)
                    continue
                seen.add(d)
                ok = value["每美元新台幣"] is not None and value["每美元新台幣"] > 0
                rows[d] = {
                    "貨幣對": code,
                    "交易日期": d,
                    **value,
                    "資料來源": src,
                    "資料驗證狀態": "央行銀行間收盤" if ok else "匯率異常",
                }
            if len(seen) >= 250 or (
                not self.refresh and len(cached) >= 250 and any(d in cached for d in seen)
            ):
                break
        if target not in seen and target in rows:
            self.warn(code, Problem("本次未回傳指定日匯率，僅有同日歷史快取"))
        if self.refresh or not seen or len(cached) < 250 or not (cached & seen):
            rows = {d: r for d, r in rows.items() if d in seen}
        else:
            oldest = min(seen)
            rows = {d: r for d, r in rows.items() if d in seen or d < oldest}
        self.db.save("匯率", code, src, rows)
        dates = sorted(rows)[-250:]
        self.output["匯率"] = [rows[d] for d in dates]
        self.report["匯率"] = {
            "指定日": target,
            "筆數": len(dates),
            "重複日期": sorted(duplicates),
            "異常": [d for d in dates if rows[d]["資料驗證狀態"] == "匯率異常"],
            "指定日結果": rows.get(target, {"資料驗證狀態": "指定日無匯率資料"}),
        }

    def run(self, requested=None, *, us_only=False):
        if self.update:
            if self.history is not None or self.update is not self.c.update:
                raise Problem("每批更新須建立獨立流程")
            self.history = HistoryCheck(self.c.directory, self.now)
        for tw, zone in ((True, TW), (False, US)):
            if tw and us_only:
                continue
            today = self.now.astimezone(ZoneInfo(zone)).date()
            end = min(requested or today, today)
            sched = self.sessions(tw, end)
            closed = sorted(d for d, (_, close) in sched.items() if close <= self.now)
            if tw and self.recheck and self.recheck not in {d[:7] for d in closed[-250:]}:
                raise Problem("重核月份不在最近 250 個台股交易日內")
            target = requested.isoformat() if requested else closed[-1]
            state = phase(target, sched, self.now, tw)
            t86 = (
                self.attempt("證交所法人", partial(self.c.t86, target), {})
                if tw and target in closed
                else {}
            )
            for a in ASSETS:
                if a.tw != tw:
                    continue
                logging.info("查詢 %s 指定日 %s", a.code, target)
                days = [d for d in closed if d >= a.first][-250:]
                summary = {
                    "代號": a.code,
                    "名稱": a.name,
                    "交易所": a.exchange,
                    "類型": a.kind,
                    "指定日": target,
                    "市場時段": state,
                }
                self.report["標的"].append(summary)
                if not days:
                    summary.update(
                        筆數=0, 預期筆數=0, 指定日結果={"狀態": "尚未上市", "收盤價": None}
                    )
                    continue
                official = monthly(self, a, days, summary) if tw and target in days else {}
                rows = self.series(a, days, official, summary)
                summary["指定日結果"] = target_status(rows, target, state)
                if tw and target in days and target not in official:
                    self.warn(a.code, Problem("本次未取得指定日證交所日成交資訊"))
                if tw:
                    self.chips(a, days, target, t86, summary)
                logging.info(
                    "%s %s %d/%d 筆，%s",
                    a.code,
                    summary["來源"],
                    len(rows),
                    len(days),
                    summary["指定日結果"]["狀態"],
                )
            if tw:
                self.fx(target)
        if not us_only:
            self.report["行情基礎版本"] = "0.2.0-1"
            adjustments.collect(self)
            self.report["公司行動"] = self.output["公司行動"]
        self.report["行情修訂"] = self.db.revisions[self.revision_start :]
        self.report["查詢紀錄"] = self.c.audit
        if self.update:
            self.report["更新統計"] = self.update.snapshot()
        return self.report
