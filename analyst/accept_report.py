"""實機驗收的公開欄位。禁止把原始報告、任意訊息、路徑或子程序輸出直接轉存。"""

import json
import math
import re
import tempfile
from collections import Counter
from datetime import date
from pathlib import Path

from .accept_replay import SYMBOLS
from .accept_trace import LABELS
from .model import ADJUST, FIELDS, NET
from .readiness import REQUIREMENTS
from .verify import TARGET, check

USES = ("允許", "警告允許", "不適用", "暫停", "限制")
DAILY = ("可繼續", "可繼續，須遵守用途限制", "部分受限，其他項目繼續")
SOURCES = (*ADJUST, "TWSE")
# 歷史檔的任意文字都不可複製到報告。原因只顯示可辨認的類別。
REASONS = (
    "原始期間跨分割或除權",
    "公司行動資料不完整",
    "僅一個有效來源",
    "尚未驗證結論",
    "已跌破波段低點",
    "沒有有效波段支撐",
    "沒有符合轉折",
    "高點已被超越",
    "全期無漲跌",
    "缺少連續兩日有效 RSI",
    "期間或預熱日數不足",
    "預熱不足",
    "雙來源一致",
    "固定起算日以來各日價格均驗證一致",
    "來源口徑不一致",
    "兩來源重算結論一致",
    "分割前調整口徑不一致",
    "本次查詢未取得",
    "缺少品質紀錄",
    "指定日早於固定起算日",
)
FORBIDDEN = re.compile(
    r"(?i)https?://|authorization|bearer\s|api[_ -]?key|\.env\b|password|secret|github_pat_|gh[pousr]_|-----BEGIN|[a-z]:\\|/(?:home|users|workspace)/"
)


def choice(value, allowed):
    check(value in allowed, "欄位超出可輸出範圍")
    return value


def day(value):
    if value is None:
        return None
    canonical = date.fromisoformat(value).isoformat()
    check(value == canonical and value <= TARGET, "日期不符")
    return canonical


def number(v):
    if type(v) in (int, float):
        check(math.isfinite(v), "非有限值")
    else:
        check(
            isinstance(v, str) and re.fullmatch(r"-?\d{1,24}(?:\.\d{1,60})?(?:E[+-]?\d{1,3})?", v),
            "數字格式不符",
        )
    return v


def quality(s):
    summary = {}
    for field, item in s["資料品質"]["全期"].items():
        choice(field, ("價格", "成交量", "法人", "匯率"))
        summary[field] = {k: number(item["日數"].get(k, 0)) for k in "ABCD"}
    return summary


def market(report):
    stocks = {}
    for s in report["標的"]:
        code = choice(s["代號"], SYMBOLS)
        expected = s["預期交易日"]
        detail = dict(
            來源=choice(s["來源"], ADJUST),
            預期=len(expected),
            實際=number(s["筆數"]),
            缺漏=[day(d) for d in s["缺漏"]],
            日期異常=[day(d) for d in s["日期異常"]],
            異常筆數=len(s["異常"]),
            法人筆數=s.get("法人筆數"),
            品質日數=quality(s),
            調整筆數=number(s["調整行情"]["筆數"]),
            調整狀態=choice(s["調整行情"]["狀態"], ("限制", "暫停")),
        )
        if detail["法人筆數"] is not None:
            number(detail["法人筆數"])
        detail["重複交易日數"] = len(expected) - len(set(expected))
        detail["日期順序正常"] = expected == sorted(set(expected)) and all(day(d) for d in expected)
        detail["市場時段"] = choice(
            s["市場時段"],
            ("已收盤", "盤後", "盤中", "盤前", "非預期交易日", "未來日期，尚無正式收盤"),
        )
        if "美股交叉驗證" in s:
            x = s["美股交叉驗證"]
            detail["美股交叉驗證"] = {
                k: number(x[k]) for k in ("一致筆數", "衝突筆數", "未比對筆數")
            }
        stocks[code] = detail
    return dict(
        標的=stocks,
        日K=sum(x["實際"] for x in stocks.values()),
        公司行動=len(report["公司行動"]),
        調整價格=sum(x["調整筆數"] for x in stocks.values()),
        央行匯率=number(report["匯率"]["筆數"]),
        匯率品質日數=quality(report["匯率"]),
        行情修訂=len(report["行情修訂"]),
        警示數=len(report["警示"]),
    )


def conflict(e):
    return dict(
        代號=choice(e["代號"], SYMBOLS),
        交易日期=day(e["交易日期"]),
        欄位=choice(e["欄位"], [*FIELDS, *NET]),
        等級=choice(e["等級"], tuple("ABCD")),
        狀態=choice(e["處理狀態"], ("OPEN",)),
        來源一=choice(e["來源一"], SOURCES),
        來源二=choice(e["來源二"], SOURCES),
        數值一=number(e["數值一"]),
        數值二=number(e["數值二"]),
        絕對差額=number(e["絕對差額"]),
        差異百分比=number(e["差異百分比"]),
    )


def ledger(db, report):
    # 每筆觀察保有自己的記錄時間，同一交易日的多次觀察不累加為多筆衝突。
    totals = Counter()
    for key_id, stamp, code, d, field, status, body in db.execute(
        "SELECT conflict_id,observed_at,code,day,field,status,payload FROM data_conflicts WHERE day<=? AND observed_at<=?",
        (TARGET, report["執行時間"]),
    ):
        event = json.loads(body)
        check(
            (key_id, stamp, code, d, field, status)
            == tuple(
                event[k] for k in ("衝突編號", "記錄時間", "代號", "交易日期", "欄位", "處理狀態")
            ),
            "歷史觀察紀錄不符",
        )
        key = (
            choice(code, SYMBOLS),
            day(d),
            choice(field, [*FIELDS, *NET]),
            choice(status, ("OPEN",)),
        )
        totals[key] += 1
    observations = [
        dict(代號=k[0], 日期=k[1], 欄位=k[2], 狀態=k[3], 觀察數=n) for k, n in totals.items()
    ]
    events = [conflict(e) for e in report["衝突紀錄"]]
    check(
        all(totals[(e["代號"], e["交易日期"], e["欄位"], e["狀態"])] for e in events),
        "缺少觀察紀錄",
    )
    return dict(
        本批事件數=len(events),
        本批衝突=events,
        截至本批累計觀察數=sum(totals.values()),
        歷史分組=observations,
    )


def purpose(name):
    check(
        re.fullmatch(
            r"MA\d+|RSI14|成交量MA\d+|相對成交量20|成交量變化率\d+|有效上漲波段|斐波那契回撤[0-9.]+%|止跌訊號|EMA(12|26)|MACD(快慢線差|訊號線|柱狀值)|布林通道20[上中下]軌",
            name,
        ),
        "指標不符",
    )
    return name


def indicator(item):
    # 僅在既有驗收器已逐項重算、核對公式與輸出後呼叫。
    name = purpose(item["指標"])
    use = choice(item["使用"], USES)
    value = item["結果"]
    check((value is None) == (use not in ("允許", "警告允許")), "使用限制與結果不符")
    if value is not None and value not in (
        "無有效上漲波段",
        "有效",
        "尚未止跌",
        "初步止跌",
        "確認訊號",
    ):
        number(value)
    reason = next((r for r in REASONS if r in item["原因"]), "依原品質報告之用途判定")
    result = dict(
        代號=choice(item["股票代號"], SYMBOLS),
        指標=name,
        來源=choice(item["來源"], ADJUST),
        欄位組=choice(
            item["欄位組"],
            (
                "價格",
                "成交量",
                "價格、成交量",
                "收盤價",
                "最高價、最低價",
                "最高價、最低價、收盤價、成交量",
            ),
        ),
        單位=choice(item["單位"], ("TWD", "USD", "指數", "股", "倍", "%", "")),
        結果=value,
        使用=use,
        等級=choice(item["等級"], tuple("ABCD")),
        原因類別=reason,
        起日=day(item["起日"]),
        迄日=day(item["迄日"]),
        檢查日數=None if item["檢查日數"] is None else number(item["檢查日數"]),
    )
    label = next((k for k in ("MACD", "布林通道20") if name.startswith(k)), name)
    if label in REQUIREMENTS:
        _, period, warmup = REQUIREMENTS[label]
        result.update(期間=period, 預熱=warmup, 最低日數=period + warmup)
    detail = item["明細"]
    if name.startswith(("EMA", "MACD")):
        signal = name.startswith("MACD")
        n = 34 if signal else int(name[3:])
        initial = detail["訊號線初始值" if signal else "初始值"]
        result.update(
            固定起算日=day(detail["固定起算日"]),
            最低日數=n,
            初始化="首 9 個 DIF 均值" if signal else f"首 {n} 日收盤均值",
            平滑係數="2/10" if signal else f"2/{n + 1}",
            種子日=day(detail["訊號線種子日" if signal else "種子日"]),
            初始值=None if initial is None else number(initial),
        )
    if name == "RSI14":
        result.update(初始化="當批前 14 個漲跌幅，Wilder", 最低日數=15)
    return result


def technical(report):
    rows = [indicator(i) for i in report["技術指標"]]
    counts = Counter(i["使用"] for i in rows)
    return dict(總計=len(rows), 分布={u: counts[u] for u in USES}, 逐項=rows)


def summary(r):
    c = r["結束碼"]
    env = r["環境"]
    state = {None: "無法確認", True: "有未提交異動", False: "乾淨"}[env["未提交異動"]]
    if env.get("僅換行差異") and env["未提交異動"] is False:
        state = "僅 LF／CRLF 換行差異，無其他異動"
    lines = [
        "# AI Investment Analyst 實機驗收摘要",
        "",
        f"指定日 {r['指定日']}　批次 {r['批次'] or '未鎖定'}　{r['模式']}",
        f"驗收工具 {r['工具版本']}　Git {env['Commit'] or '未知'}　{env['系統']}　Python {env['Python']}",
        "",
        f"Git 工作目錄　{state}",
        f"功能驗收　{r['功能驗收']}",
        f"日常可用性　{r['日常可用性']}",
        f"嚴格資料一致性　{r['嚴格資料一致性']}",
        "",
        "結束碼　" + "　".join(f"{k} {v if v is not None else '未記錄'}" for k, v in c.items()),
    ]
    if "測試" in r:
        t = r["測試"]
        lines.append(
            f"測試　通過 {t['通過']}/{t['總數']}　失敗 {t['失敗']}　錯誤 {t['錯誤']}　跳過 {t['跳過']}"
        )
        if "持股資料庫通過" in t:
            lines.append(
                f"持股資料庫　虛構資料測試通過 {t['持股資料庫通過']} 項（已含於總數，未檢查私人帳本）"
            )
        if "交易管理通過" in t:
            lines.append(
                f"交易管理　虛構交易測試通過 {t['交易管理通過']} 項（已含於總數，未遷移私人帳本）"
            )
        if "資產估值通過" in t:
            lines.append(
                f"資產估值　虛構帳本測試通過 {t['資產估值通過']} 項（已含於總數，未讀取私人帳本）"
            )
        if "資產報告通過" in t:
            lines.append(
                f"資產報告　虛構匯出測試通過 {t['資產報告通過']} 項（已含於總數，未讀取私人報告或帳本）"
            )
        if "公司行動證據通過" in t:
            lines.append(f"公司行動證據　虛構回歸測試通過 {t['公司行動證據通過']} 項（已含於總數）")
        if "逐欄驗證通過" in t:
            lines.append(f"逐欄與時段　隔離測試通過 {t['逐欄驗證通過']} 項（已含於總數）")
        if "原幣報告通過" in t:
            lines.append(
                f"原幣配置與報告　虛構資料通過 {t['原幣報告通過']} 項（已含於總數，未使用私人帳本）"
            )
        if "費用模型通過" in t:
            lines.append(
                f"費用模型及預估賣出　虛構測試通過 {t['費用模型通過']} 項（已含於總數，非實際券商核對）"
            )
        if "整合審查通過" in t:
            lines.append(
                f"5A 整合審查　隔離測試通過 {t['整合審查通過']} 項（已含於總數，非私人實測）"
            )
        if "時間追蹤通過" in t:
            lines.append(
                f"5A 時間證據與授權追蹤　隔離測試通過 {t['時間追蹤通過']} 項（已含於總數）"
            )
        if "更新效率通過" in t:
            lines.append(
                f"行情更新效率　模擬測試通過 {t['更新效率通過']} 項（已含於總數，非網路實測）"
            )
    if "授權對照" in r:
        a = r["授權對照"]
        lines.append(
            f"逐欄版 {a['版本']}　{a['模式']}。比較 {a['比較項數']} 項，差異 {len(a['差異'])} 項。"
        )
        if "缺請求轉限制" in a:
            lines.append(
                f"代號與用途無重複。缺指定日正規盤請求證據轉 C 級限制 {a['缺請求轉限制']} 項，其他差異 {a['其他差異']} 項。"
            )
        for code, item in a["標的"].items():
            lines.append(
                f"- {code}　指定日 OHLCV {item['五欄']}，共同檢查 {item['共同檢查']}，"
                f"逐欄收盤估值 {item['收盤']}，全期缺正規盤請求證據 {item['缺請求日數']} 日"
            )
        if "證據追蹤" in a:
            trace = a["證據追蹤"]
            lines.append(
                "證據追蹤　原文依 SHA-256 去重，引用日按代號與交易日去重。原因可重疊，勿相加。"
            )
            for reason, counts in trace["統計"].items():
                lines.append(
                    f"- {LABELS[reason]}（{reason}）　原文 {counts['原文數']} 份，引用 {counts['引用日數']} 日，用途 {counts['用途數']} 項"
                )
            lines.append(f"其他共同或歷史證據異常涉及 {trace['其他證據異常用途數']} 項用途。")
            if "基準對照" in trace:
                counts = trace["基準對照"]["統計"]
                lines.append("相對指定基準　" + "、".join(f"{k} {v}" for k, v in counts.items()))
            lines.append("授權複核　" + trace["複核"] + "。不自動核准正式發布。")
    if "估值授權" in r:
        lines.append(
            f"估值用行情　當日原始收盤核准 {r['估值授權']['原始收盤核准']} 檔，央行匯率 C 級限制，未換算"
        )
        if "原批次核准" in r["估值授權"]:
            lines.append(
                f"原批次依當時規則核准 {r['估值授權']['原批次核准']} 檔，"
                "新估值另核對美股正規盤證據，不回寫舊判定"
            )
        if "公司行動核對" in r["估值授權"]:
            lines.append(
                f"公司行動原文及批次涵蓋核對 {r['估值授權']['公司行動核對']} 檔（未檢查私人交易憑證）"
            )
    if "行情" in r:
        m = r["行情"]
        lines += [
            "",
            f"日 K {m['日K']} 筆　公司行動 {m['公司行動']} 筆　調整價格 {m['調整價格']} 筆　匯率 {m['央行匯率']} 筆",
            "調整行情最高 C 級，使用限制依原品質報告。",
        ]
        for code, s in m["標的"].items():
            x = s.get("美股交叉驗證")
            cross = (
                f"　雙來源一致 {x['一致筆數']}、衝突 {x['衝突筆數']}、未比對 {x['未比對筆數']}"
                if x
                else ""
            )
            lines.append(
                f"- {code}　{s['來源']}　{s['實際']}/{s['預期']}　缺漏 {len(s['缺漏'])}　日期異常 {len(s['日期異常'])}{cross}"
            )
    if "資料庫" in r:
        db = r["資料庫"]
        lines += [
            "",
            f"兩庫完整性與輸出核對通過　原始回應 {db['原始回應']} 份　固定起算 {len(db['起算紀錄'])} 檔",
        ]
        t = r["技術指標"]
        lines.append(
            f"技術指標 {t['總計']} 項　" + "　".join(f"{k} {n}" for k, n in t["分布"].items())
        )
        for code, anchor in db["起算紀錄"].items():
            selected = [i for i in t["逐項"] if i["代號"] == code and i["使用"] in ("暫停", "限制")]
            blocked = Counter(i["使用"] for i in selected)
            note = "、".join(i["指標"] for i in selected) if 0 < len(selected) <= 3 else ""
            lines.append(
                f"- {code}　固定起算 {anchor['固定起算日']}　暫停 {blocked['暫停']}　限制 {blocked['限制']}　{note}".rstrip()
            )
        x = r["衝突追蹤"]
        lines.append(
            f"本批衝突 {x['本批事件數']} 項　截至本批累計觀察 {x['截至本批累計觀察數']} 筆"
        )
        for e in x["本批衝突"][:6]:
            lines.append(
                f"- {e['代號']} {e['交易日期']} {e['欄位']} {e['等級']} 級 {e['狀態']}，差額 {e['絕對差額']}"
            )
    if "跨批對照" in r:
        lines.append("保存批次對照　" + r["跨批對照"]["狀態"])
    if "計算一致性" in r:
        a = r["計算一致性"]
        lines.append(
            f"離線全量與增量一致 {a['一致項目']} 項（含空值 {a['空值項目']} 項）　獨立數值核算 {a['獨立核算項目']} 項"
        )
    if "來源版本" in r:
        lines.append("來源規格　" + "　".join(f"{k} {v}" for k, v in r["來源版本"].items()))
    lines += [""] + ["- " + note for note in r["說明"]]
    return "  \n".join(lines) + "\n"


def write_report(parent, run, r):
    md = summary(r)
    log = [
        f"{s['開始']} ～ {s['結束']}　{s['步驟']}　{s['狀態']}　{s['秒數']} 秒" for s in r["檢查"]
    ]
    files = {
        "驗收摘要.md": md,
        "驗收明細.json": json.dumps(r, ensure_ascii=False, allow_nan=False, indent=2) + "\n",
        "驗收紀錄.log": "\n".join(log) + "\n\n" + md,
    }
    check(not any(FORBIDDEN.search(s) for s in files.values()), "輸出保密檢查未通過")
    check(parent.resolve() == parent and not parent.is_symlink(), "報告目錄不可轉址")
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as tmp:
        folder = Path(tmp) / "result"
        folder.mkdir()
        for name, body in files.items():
            (folder / name).write_text(
                body, encoding="utf-8" if name.endswith(".json") else "utf-8-sig"
            )
        folder.rename(parent / run)
    return md
