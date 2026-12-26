"""只在原幣估值完成後附加全數賣出試算。離線核對僅使用該份報告。"""

import json
from decimal import Decimal as D
from decimal import localcontext

from . import database, fees
from .opening import require
from .presentation import formatted

FORMAT = "0.5.0-4"
ASSUMPTION = "估值日核准收盤價，全數一般賣出。台股整股與零股分單，美股一單，每單一次成交。事後退佣不預認。不入帳、不計績效。"
AMOUNTS = "預估賣出總額 預估賣出手續費 預估賣出交易稅 預估其他費用 預估賣出總費用 預估賣出實收金額 預估賣出損益"
RATE = "預估賣出報酬率"
EXTRA = {
    "組合總覽": "費用模型 費率方案 費率設定 計算假設",
    "持股總表": f"{AMOUNTS} {RATE} 預估狀態 預估限制 適用規則 委託明細",
    "幣別彙總": f"{AMOUNTS} {RATE} 預估狀態 預估完成檔數 已完成預估損益小計 未完成預估原因",
}
MISSING = "未提供本機費率"
INVALID = "費率設定格式或位置不符"


def text(value):
    return format(value, "f") if isinstance(value, D) else str(value) if value is not None else None


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=text)


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "費率欄位重複")
    return obj


def load(project, mode):
    require(mode in ("simulation", "real"), "帳本模式不符")
    path = project / "data" / f"fees-{mode}.local.json"
    try:
        if not path.exists() and not path.is_symlink():
            return MISSING
        database.check_file(path)
        require(path.stat().st_size <= fees.LIMIT, "設定過大")
        return fees.validate(
            json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)
        )
    except (ValueError, TypeError, RecursionError, RuntimeError, OSError):
        return INVALID


def snapshot(config, rows):
    if config in (MISSING, INVALID):
        return config
    fees.validate(config)
    codes = {p["代號"] for p in rows}
    products = {k: v for k, v in config["商品"].items() if k in codes}
    rules = [
        r
        for r in config["規則"]
        if r.get("方向") == "賣出"
        and r.get("性質") == "一般"
        and any(
            all(r.get(k) == p.get(k) for k in ("市場", "幣別", "分類")) for p in products.values()
        )
    ]
    result = config | dict(商品=products, 規則=rules)
    require(len(encode(result)) <= fees.LIMIT, "費率設定過大")
    return result


def holding(config, day, row, model):
    out = dict.fromkeys(EXTRA["持股總表"].split())
    if row["估值授權"] == "已出清" and D(row["股數"]) == 0:
        return out | dict(預估狀態="不適用", 預估限制="已出清")
    if not (
        row["估值授權"] == "已核准"
        and row["行情日"] == day
        and row["價格等級"] == "A"
        and row["來源"]
        and row["原幣估值狀態"] == "完整"
        and row["收盤價"] is not None
        and row["原幣市值"] is not None
    ):
        return out | dict(預估狀態="暫停", 預估限制=row["未納入原因"] or "缺當日核准估值證據")
    q, price = D(row["股數"]), D(row["收盤價"])
    basis = None if row["剩餘成本"] is None else D(row["剩餘成本"])
    require(q > 0 and price > 0 and q * price == D(row["原幣市值"]), "股數、收盤與市值不符")
    if isinstance(config, str):
        return out | dict(
            預估賣出總額=text(q * price),
            預估狀態="不完整",
            預估限制=config + ("、剩餘成本不完整" if basis is None else ""),
        )
    r = fees.sale(
        config,
        code=row["代號"],
        exchange=row["市場"],
        currency=row["幣別"],
        kind=row["類型"],
        day=day,
        _model=model,
        holding=q,
        cost=basis,
        quantity=q,
        price=price,
    )
    for column, key in zip(
        AMOUNTS.split() + [RATE],
        ["總額", *fees.CATEGORIES, "總費用", "實收金額", "損益", "報酬率"],
        strict=True,
    ):
        out[column] = text(r[key])
    applied = []
    for detail in r["拆分"]:
        if "起日" in detail:
            applied.append(
                f"{detail['分類']} {detail['單位']} {detail['股數']:f} 股 {detail['起日']} 至 {detail['迄日']} "
                f"手續費率 {detail.get('手續費率', '未知')} 折扣 {detail.get('折扣', '未知')} "
                f"{detail.get('收取', '')} 稅率 {detail.get('交易稅率', '未知')}"
            )
    return out | dict(
        預估狀態="完整" if r["損益"] is not None else "不完整",
        預估限制="、".join(r["限制"]) or None,
        適用規則="、".join(applied) or None,
        委託明細=encode(r["拆分"]),
    )


def summary(rows):
    active = [r for r in rows if r["預估狀態"] != "不適用"]
    done = [r for r in active if r["預估狀態"] == "完整"]
    omitted = [r["代號"] + " " + r["預估限制"] for r in active if r["預估狀態"] != "完整"]
    totals = {
        k: text(fees.complete(None if r[k] is None else D(r[k]) for r in active))
        for k in AMOUNTS.split()
    }
    cost = sum(D(r["剩餘成本"]) for r in done)
    gain = fees.complete(D(r["預估賣出損益"]) for r in done)
    totals[RATE] = text(gain * 100 / cost) if not omitted and cost else None
    return totals | dict(
        預估狀態="不適用" if not active else "不完整" if omitted else "完整",
        預估完成檔數=str(len(done)),
        已完成預估損益小計=text(gain),
        未完成預估原因="、".join(omitted) or None,
    )


def attach(tables, config, *, check=False):
    def put(row, extra):
        if check:
            require(all(row[k] == v for k, v in extra.items()), "預估費用與設定重算不符")
        else:
            row.update(extra)

    top = tables["組合總覽"][0]
    model = top["費用模型"] if check else fees.MODEL
    require(model in (fees.MODEL, fees.LEGACY_MODEL), "預估費用模型版本不符")
    rows = tables["持股總表"]
    config = snapshot(config, rows)
    put(
        top,
        dict(
            報告格式=FORMAT,
            費用模型=model,
            費率方案=config if isinstance(config, str) else config["方案"],
            費率設定=encode(config),
            計算假設=ASSUMPTION,
        ),
    )
    with localcontext() as ctx:
        ctx.prec = 80
        groups = tables["幣別彙總"]
        require(
            sorted(g["幣別"] for g in groups) == ["TWD", "USD"]
            and all(p["幣別"] in ("TWD", "USD") for p in rows)
            and len({p["代號"] for p in rows}) == len(rows),
            "部位或幣別不符",
        )
        for p in rows:
            put(p, holding(config, top["估值日"], p, model))
        for g in groups:
            put(g, summary([p for p in rows if p["幣別"] == g["幣別"]]))


def verify(tables):
    config = json.loads(tables["組合總覽"][0]["費率設定"], object_pairs_hook=unique)
    attach(tables, config, check=True)


def display(key, row):
    if row[key] is None:
        if row["預估狀態"] in ("不適用", "暫停"):
            return row["預估狀態"]
        if key == RATE and row.get("剩餘成本") is not None and D(row["剩餘成本"]) == 0:
            return "不適用"
        return "未知"
    return formatted(key, row)


def show(result, config):
    top = dict(估值日=result["日期"])
    rows = [row | dict(代號=code) for code, row in result["持股"].items()]
    groups = [dict(幣別=c, 剩餘成本=g["剩餘成本"]) for c, g in result["原幣彙總"].items()]
    attach({"組合總覽": [top], "持股總表": rows, "幣別彙總": groups}, config)
    print("預估賣出", fees.MODEL, top["費率方案"], top["估值日"], ASSUMPTION)
    for row in rows + groups:
        print(row.get("代號", "原幣彙總"), row["幣別"], row["預估狀態"], row.get("適用規則") or "")
        print("　".join(k + " " + display(k, row) for k in AMOUNTS.split() + [RATE]))
        if "預估完成檔數" in row:
            print(
                "預估完成檔數",
                row["預估完成檔數"],
                "已完成預估損益小計",
                display("已完成預估損益小計", row),
            )
        reason = row.get("預估限制") or row.get("未完成預估原因")
        if reason:
            print("預估限制", reason)
