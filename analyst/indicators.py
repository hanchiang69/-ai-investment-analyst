"""第二階段。每項指標只可使用同一標的、指定日及已核准的來源原值。"""

from collections import Counter
from decimal import ROUND_HALF_UP, Decimal, localcontext

from . import technical as calc
from .model import ADJUST
from .quality import PRICE, VOLUME, evaluate, invalid
from .readiness import preflight

VERSION = "0.2.0-2"


def display(value):
    if isinstance(value, Decimal):
        return format(value.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP), "f")
    return value


def blocked(gate, reason):
    return gate | {"等級": "D", "使用": "暫停", "原因": reason}


def undefined(gate, reason):
    return gate | {"使用": "不適用", "原因": reason}


def snapshot(s, rows):
    """輸出每個指定日的結果。缺日不壓縮，遞迴值由本批次的首個預期日重建。"""
    code, end = s["代號"], s["指定日"]
    source = s.get("來源", "")
    dates = [d for d in s.get("預期交易日", []) if d <= end]
    selected = [r for r in rows if r["股票代號"] == code and r["交易日期"] <= end]
    counts = Counter(r["交易日期"] for r in selected)
    bars = {r["交易日期"]: r for r in selected}
    results = []

    def window(group, n, extra=0, recursive=False):
        gate = preflight(s, [group], end, n, extra, recursive=recursive)
        if gate["使用"] == "暫停":
            return gate, []
        period = dates[-gate["檢查日數"] :]
        for d in period:
            r = bars.get(d)
            if (
                counts[d] != 1
                or r.get("資料來源") != source
                or source not in ADJUST
                or r.get("價格調整方式") != ADJUST[source]
                or r.get("交易所") != s["交易所"]
                or r.get("幣別") != ("TWD" if s["交易所"] == "TWSE" else "USD")
                or invalid(r, group)
            ):
                return blocked(gate, "輸入缺漏、重複、異常或來源口徑不一致"), []
        return gate, [bars[d] for d in period] if gate["使用"] == "允許" else []

    def emit(label, gate, value=None, unit="", details=None):
        results.append(
            {
                "股票代號": code,
                "指定日": end,
                "指標": label,
                "版本": VERSION,
                "來源": source,
                "價格調整方式": ADJUST.get(source, ""),
                "單位": unit,
                "結果": display(value),
                "等級": gate["等級"],
                "使用": gate["使用"],
                "原因": gate["原因"],
                "起日": gate.get("起日"),
                "迄日": end,
                "檢查日數": gate.get("檢查日數"),
                "欄位組": "、".join(gate["欄位組"]),
                "明細": details or {},
            }
        )

    price_unit = "TWD" if s["交易所"] == "TWSE" else "USD"

    def column(items, key):
        return [Decimal(str(r[key])) for r in items]

    with localcontext() as ctx:
        ctx.prec = 36
        for n in (5, 20, 60):
            gate, items = window(PRICE, n)
            emit(f"MA{n}", gate, calc.mean(column(items, "收盤價")) if items else None, price_unit)

        momentum, history = window(PRICE, 14, 1, True)
        closes = column(history, "收盤價")
        previous, rsi = calc.rsi_pair(closes)
        if history and rsi is None:
            momentum = undefined(momentum, "全期無漲跌，RSI 分母為零")
        emit("RSI14", momentum, rsi, "指數", dict(初始化起日=momentum.get("起日"), 方法="Wilder"))

        for n in (5, 20, 60):
            gate, items = window(VOLUME, n)
            emit(f"成交量MA{n}", gate, calc.mean(column(items, VOLUME)) if items else None, "股")
        vol_gate, items = window(VOLUME, 1, 20)
        volumes = column(items, VOLUME)
        emit("相對成交量20", vol_gate, calc.relative_volume(volumes), "倍")
        for lag in (1, 5, 20):
            gate, items = window(VOLUME, 1, lag)
            emit(f"成交量變化率{lag}", gate, calc.change_percent(column(items, VOLUME), lag), "%")

        span = max(calc.MIN_DAYS, min(len(dates), calc.LOOKBACK))
        wave_gate, items = window(PRICE, span)
        days = dates[-span:]
        lows, highs = column(items, "最低價"), column(items, "最高價")
        wave = calc.swing(days, lows, highs) if items else {}
        levels = calc.retracements(wave) if wave else {}
        label = ("有效" if levels else "無有效上漲波段") if wave else None
        emit("有效上漲波段", wave_gate, label, details=wave)
        for ratio in calc.RATIOS:
            gate = wave_gate
            if wave and not levels:
                gate = undefined(gate, wave["理由"] + "，無法計算回撤")
            emit("斐波那契回撤" + ratio + "%", gate, levels.get(ratio), price_unit, wave)

        # 唯一涉及量能布林條件的用途。B 級只允許這個條件分別重算後的共同結果。
        volume_check = vol_gate
        volume_up = bool(volumes and volumes[-1] > calc.mean(volumes[:-1]))
        if vol_gate["等級"] == "B" and levels and momentum["使用"] == "允許":
            volume_check = vol_gate | evaluate(
                s,
                [VOLUME],
                end,
                21,
                condition=lambda v: v[-1][VOLUME] * 20 > sum(r[VOLUME] for r in v[:-1]),
            )
            if volume_check["使用"] == "警告允許":
                volume_up = next(iter(volume_check["逐來源結論"].values()))
        gates = {"波段": wave_gate, "動能": momentum, "量能": volume_check}
        worst = max(gates.values(), key=lambda g: g["等級"])
        combined = worst | {
            "欄位組": [PRICE, VOLUME],
            "起日": momentum.get("起日"),
            "檢查日數": momentum.get("檢查日數"),
        }
        detail = {"輸入檢查": gates}
        state = None
        if combined["使用"] in ("允許", "警告允許"):
            if not levels:
                combined = undefined(combined, "沒有有效波段支撐，無法判定")
            elif previous is None or rsi is None:
                combined = undefined(combined, "缺少連續兩日有效 RSI，無法判定")
            else:
                state, tests = calc.stabilization(
                    days, closes[-span:], lows, highs, wave, levels, rsi > previous, volume_up
                )
                detail.update(tests)
                detail.update(前日RSI=display(previous), 當日RSI=display(rsi))
        emit("止跌訊號", combined, state, details=detail)
    return results


def calculate(report, rows):
    return [v for s in report["標的"] for v in snapshot(s, rows)]


def render(values):
    lines = [
        "",
        "## 指定日技術指標",
        "",
        "僅列獲准的結果。空值原因及來源見技術指標 CSV、JSON。止跌狀態僅描述當日條件。",
        "",
        "|標的|指標|結果|單位|等級|使用|判定依據|",
        "|---|---|---:|---|---|---|---|",
    ]
    for item in values:
        result = item["結果"] if item["結果"] is not None else "—"
        detail = item["明細"]
        reason = (
            detail.get("理由", item["原因"]) if item["指標"] == "有效上漲波段" else item["原因"]
        )
        if "初步日" in detail:
            reason += (
                f"，初步日 {detail['初步日']}，支撐 {detail['支撐比例']}%（{detail['支撐價']}）"
            )
        lines.append(
            f"|{item['股票代號']}|{item['指標']}|{result}|{item['單位']}|{item['等級']}|{item['使用']}|{reason}|"
        )
    return lines
