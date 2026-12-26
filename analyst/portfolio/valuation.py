"""原幣持倉、台幣估值與期間績效。缺漏由 None 表示，不使用外部行情服務。"""

from dataclasses import dataclass, field
from decimal import Decimal as D
from decimal import localcontext

from .engine import CURRENCIES, Position, amount, apply_event, replay, settlement
from .opening import as_of, require

VERSION = "0.4.0-3.1"
NATIVE_VERSION = "0.5.0-2"
ZERO = D(0)


@dataclass(frozen=True)
class Quote:
    day: str
    source: str
    grade: str
    value: D | None
    reason: str
    raw: str = ""

    def approved(self, day):
        if (
            self.day == day
            and self.grade == "A"
            and self.source
            and isinstance(self.value, D)
            and self.value.is_finite()
            and self.value > 0
        ):
            return self.value
        return None


@dataclass(frozen=True)
class Market:
    day: str
    batch: str
    prices: dict[str, Quote]
    fx: Quote | None
    # 兩張表同時有該代號才表示已核對至 day。空元組代表無事件，缺鍵代表未知。
    actions: dict[str, tuple] = field(default_factory=dict)
    coverage: dict[str, str] = field(default_factory=dict)
    # 僅供核對舊批次，不攜帶舊價格，估值永遠只讀 prices。
    original_approved: frozenset[str] = frozenset()


def total(values):
    result = ZERO
    for v in values:
        if v is None:
            return None
        result += v
    return result


def convert(value, rate):
    if value is None or (rate is None and value != 0):
        return None
    return ZERO if value == 0 else value * rate


def diff(a, b):
    return None if a is None or b is None else a - b


def percent(n, d):
    return n * 100 / d if n is not None and d is not None and d > 0 else None


@dataclass
class Trace:
    base: D | None = ZERO
    invested: D | None = ZERO
    realized_price: D | None = ZERO
    realized_fx: D | None = ZERO
    dividends_twd: D | None = ZERO
    bonus: D = ZERO
    gross: D | None = ZERO
    held: list[tuple[str, str]] = field(default_factory=list)
    since: str | None = None


def account(opening, lots, entries, catalog, end):
    """原幣重用第二階段，台幣取得成本另依同一移動分攤比例追蹤。"""
    state = replay(opening, lots, [], catalog, until=end)
    traces = {code: Trace(since=opening) for code in state.positions}
    for x in lots:
        trace = traces[x.code]
        cost = None if x.avg_cost is None else D(x.avg_cost) * D(x.quantity)
        trace.invested = total([trace.invested, cost])
        trace.base = total(
            [trace.base, convert(cost, D(1) if x.currency == "TWD" else amount(x.fx))]
        )
    for x in entries:
        if x.day > end:
            continue
        if x.code:
            trace = traces.setdefault(x.code, Trace())
            rate = D(1) if x.currency == "TWD" else amount(x.fx)
            if x.kind in ("買入", "現金增資"):
                paid = settlement(x)
                trace.invested = total([trace.invested, paid])
                trace.base = total([trace.base, convert(paid, rate)])
            elif x.kind == "股票股利":
                trace.bonus += D(x.quantity)
            elif x.kind == "現金股利":
                trace.gross = total([trace.gross, amount(x.amount)])
                trace.dividends_twd = total([trace.dividends_twd, convert(settlement(x), rate)])
            elif x.kind == "賣出":
                p = state.positions.get(x.code, Position())
                qty = D(x.quantity)
                require(qty <= p.quantity, "賣出超過持股")

                def out(cost):
                    return cost if cost is None or qty == p.quantity else cost * qty / p.quantity

                native = out(p.cost)
                book = out(trace.base)
                trace.realized_fx = total([trace.realized_fx, diff(convert(native, rate), book)])
                trace.base = ZERO if qty == p.quantity else diff(trace.base, book)
        apply_event(state, x, catalog)
        if x.code:
            if state.positions[x.code].quantity and trace.since is None:
                trace.since = x.day
            elif not state.positions[x.code].quantity and trace.since:
                trace.held.append((trace.since, x.day))
                trace.since = None
        if x.kind == "賣出":
            trace.realized_price = total([trace.realized_price, convert(state.sales[x.ref], rate)])
    for trace in traces.values():
        if trace.since:
            trace.held.append((trace.since, end))
    return state, traces


def action_issue(code, trace, entries, market):
    """事件在生效日交易前發生。已出清至重新建倉之間不套用。"""
    # 事件在交易前生效，逐段核對 (建倉日, 出清日或估值日]，包含過去已出清的部位。
    held = [(start, end) for start, end in trace.held if start < end]
    if not held:
        return None
    first = market.coverage.get(code)
    events = market.actions.get(code)
    if not first or events is None:
        return "公司行動證據缺失或核對失敗，無法確認持有期間股數與損益"
    if any(start < first for start, _ in held):
        return "公司行動涵蓋期間不足，無法確認持股股數"
    own = [e for e in entries if e.code == code]
    for day, kind, *ratio in events:
        if not any(start < day <= end for start, end in held):
            continue
        allowed = {
            "分割": ("分割",),
            "反分割": ("反向分割",),
            "權": ("現金增資", "股票股利"),
            "權息": ("現金增資", "股票股利"),
        }.get(kind)
        matches = [e for e in own if e.day == day and allowed and e.kind in allowed]
        if allowed and not matches:
            return "跨分割或除權，缺同日持股憑證，暫停相關估值"
        if matches and any(
            e.day == day and e.kind in ("買入", "賣出") and e.order < matches[0].order for e in own
        ):
            return "同日交易早於生效的公司行動憑證，股數與損益待核"
        if ratio and matches:
            x = matches[0]
            before, after = ratio
            if D(x.before) * after != D(x.after) * before:
                return "分割憑證比例與行情來源不符"
    return None


def line(code, p, trace, state, market, asset, issue):
    q = market.prices.get(code)
    price = q.approved(market.day) if q and not issue else None
    rate = D(1) if asset.tw else market.fx.approved(market.day) if market.fx else None
    value = (
        None
        if issue
        else ZERO
        if p.quantity == 0
        else None
        if price is None
        else price * p.quantity
    )
    native = diff(value, p.cost)
    cash_div = state.dividends.get(code, ZERO)
    realized = None if issue else p.realized
    gain = total([realized, native, cash_div])
    reason = []
    if issue:
        reason.append(issue)
    elif p.quantity and price is None:
        reason.append("缺核准的當日收盤價" + ("，" + q.reason if q else ""))
    if p.cost is None:
        reason.append("持股成本不完整")
    if p.realized is None or cash_div is None:
        reason.append("賣出損益或現金股利淨額未確認")
    if not asset.tw and rate is None and p.quantity:
        reason.append("缺同日核准匯率，僅列原幣")
    if not asset.tw and (
        trace.base is None or trace.realized_fx is None or trace.dividends_twd is None
    ):
        reason.append("缺歷史成本、匯率或股利憑證，台幣歸因不完整")
    cost_return = percent(native, p.cost)
    return dict(
        市場=asset.exchange,
        類型=asset.kind,
        幣別=asset.currency,
        股數=p.quantity,
        成本狀態=p.status,
        平均成本=p.average,
        剩餘成本=p.cost,
        行情日=q.day if q else None,
        來源=q.source if q else None,
        價格等級=q.grade if q else "D",
        原始檔=q.raw if q else None,
        收盤價=price,
        原幣市值=value,
        原幣估值狀態="完整" if value is not None else "不完整",
        原幣損益狀態="完整" if gain is not None else "不完整",
        台幣市值=convert(value, rate),
        已實現損益=realized,
        未實現損益=native,
        現金股利毛額=trace.gross,
        現金股利淨額=cash_div,
        股票股利股數=trace.bonus,
        原幣含息損益=gain,
        剩餘成本報酬率=cost_return,
        成本報酬狀態="不適用" if p.cost == 0 else "不完整" if cost_return is None else "完整",
        累計投入成本=trace.invested,
        累計含息成本報酬率=percent(gain, trace.invested),
        剩餘台幣成本=trace.base,
        台幣已實現價格損益=None if issue else trace.realized_price,
        台幣已實現匯兌損益=None if issue else trace.realized_fx,
        台幣未實現價格損益=convert(native, rate),
        台幣未實現匯兌損益=None if issue else diff(convert(p.cost, rate), trace.base),
        台幣現金股利=trace.dividends_twd,
        限制原因=reason,
    )


def allocation(items, net):
    return {k: percent(v, net) for k, v in items.items()}


def native_details(group, own, charged, blocked):
    """同幣別獨立分母。保留股數有疑義的出清列，不能視為已確認空倉。"""
    positions = {k: r for k, r in own.items() if r["股數"] or k in blocked}
    approved = {k: r["原幣市值"] for k, r in positions.items() if r["原幣市值"] is not None}
    omitted = {
        k: blocked.get(k, "缺當日核准收盤價（" + r["價格等級"] + " 級）")
        for k, r in positions.items()
        if k not in approved
    }
    subtotal = total(approved.values()) if approved else None
    mv, nav = group["持股市值"], group["原幣淨值"]
    pure = "不完整" if omitted else "完整" if mv else "不適用"
    subset = "僅核准部位" if omitted and subtotal else "無核准部位" if omitted else "不適用"
    if any(k in blocked for k in positions):
        pure = "暫停"
    group.update(
        現金狀態="未知" if group["現金"] is None else "已知",
        原幣淨值狀態="完整" if nav is not None else "不完整",
        完整配置狀態="不完整" if nav is None else "完整" if nav else "不適用",
        純持股配置狀態=pure,
        核准部位配置狀態=subset,
        持股檔數=len(positions),
        納入檔數=len(approved),
        僅核准部位分母=subtotal if omitted else None,
        未納入原因=[f"{k} {reason}" for k, reason in omitted.items()],
        成本報酬狀態="不適用"
        if group["剩餘成本"] == 0
        else "未知"
        if group["持股成本報酬率"] is None
        else "完整",
    )
    dividend_codes = {x.code for x in charged if x.kind == "現金股利"}
    for code, row in own.items():
        dividends = code in dividend_codes
        row.update(
            股利紀錄="未記錄"
            if not dividends
            else "淨額未知"
            if row["現金股利淨額"] is None
            else "已記錄",
            已記錄現金股利=row["現金股利淨額"] if dividends else None,
            估值授權="暫停"
            if code in blocked
            else "已出清"
            if not row["股數"]
            else "已核准"
            if code in approved
            else "未核准",
            純持股百分點=percent(approved.get(code), mv),
            核准部位百分點=percent(approved.get(code), group["僅核准部位分母"]),
            完整配置百分點=group["原幣內比例"][code] if code in positions else None,
            未納入原因=omitted.get(code),
        )
    dividends = [r["已記錄現金股利"] for r in own.values() if r["股利紀錄"] != "未記錄"]
    group.update(
        已記錄現金股利=total(dividends) if dividends else None,
        股利紀錄="未記錄" if not dividends else "淨額未知" if None in dividends else "已記錄",
    )
    for name, attr, kinds in (
        ("費用", "fee", ("買入", "賣出", "現金增資", "現金股利", "換匯")),
        ("稅金", "tax", ("買入", "賣出", "現金股利")),
    ):
        amounts = [amount(getattr(x, attr)) for x in charged if x.kind in kinds]
        known = [a for a in amounts if a is not None]
        group["已登錄" + name] = total(amounts)
        group["已知" + name] = total(known) if known else None
        group[name + "狀態"] = (
            "無適用紀錄"
            if not amounts
            else "未知"
            if not known
            else "部分已知"
            if len(known) < len(amounts)
            else "完整"
        )


def summarize(rows, state, market, reserves, entries, blocked):
    rate = market.fx.approved(market.day) if market.fx else None
    buckets = {}
    for c in CURRENCIES:
        own = {k: r for k, r in rows.items() if r["幣別"] == c}
        mv = {k: r["原幣市值"] for k, r in own.items()}
        cash = state.cash[c]
        net = total([*mv.values(), cash])
        reserved = reserves.get(c)
        require(
            reserved is None
            or (
                isinstance(reserved, D)
                and reserved.is_finite()
                and reserved >= 0
                and (cash is None or reserved <= cash)
            ),
            "預留金額無效或超過餘額",
        )
        charged = [x for x in entries if x.currency == c]
        buckets[c] = dict(
            持股市值=total(mv.values()),
            現金=cash,
            預留=reserved,
            可用現金=diff(cash, reserved),
            原幣淨值=net,
            台幣淨值=convert(net, D(1) if c == "TWD" else rate),
            原幣內比例=allocation(mv | {"現金": cash}, net),
        )
        for name in ("剩餘成本", "已實現損益", "未實現損益", "現金股利淨額", "原幣含息損益"):
            buckets[c][name] = total(r[name] for r in own.values())
        buckets[c]["持股成本報酬率"] = percent(buckets[c]["未實現損益"], buckets[c]["剩餘成本"])
        native_details(buckets[c], own, charged, blocked)
    currencies = {k: v["台幣淨值"] for k, v in buckets.items()}
    net = total(currencies.values())
    cash = {"TWD": state.cash["TWD"], "USD": convert(state.cash["USD"], rate)}
    stocks = {k: r["台幣市值"] for k, r in rows.items()}
    weights = {
        "持股": allocation(stocks, net),
        "幣別": allocation(currencies, net),
        "現金": allocation(cash, net),
    }
    for group in ("市場", "類型"):
        groups = sorted({r[group] for r in rows.values()})
        amounts = {g: total(r["台幣市值"] for r in rows.values() if r[group] == g) for g in groups}
        weights[group] = allocation(amounts | {"現金": total(cash.values())}, net)
    gaps = [c + " 現金未知" for c, n in state.cash.items() if n is None]
    for code, row in rows.items():
        if row["台幣市值"] is None:
            gaps.append(code + " " + ("、".join(row["限制原因"]) or "缺可用市值"))
    if cash["USD"] is None and state.cash["USD"] is not None:
        gaps.append("美元現金缺核准匯率")
    attribution = {
        k: total(r[k] for r in rows.values())
        for k in (
            "台幣已實現價格損益",
            "台幣未實現價格損益",
            "台幣已實現匯兌損益",
            "台幣未實現匯兌損益",
            "台幣現金股利",
        )
    }
    known = [n for n in (*cash.values(), *stocks.values()) if n is not None]
    return dict(
        原幣彙總=buckets,
        持股台幣歸因=attribution,
        持股台幣含息損益=total(attribution.values()),
        台幣損益完整性="完整" if None not in attribution.values() else "不完整",
        台幣資產總額=net,
        台幣已知項目小計=total(known) if known else None,
        資產配置百分比=weights,
        估值完整性="完整" if net is not None else "不完整",
        估值缺口=gaps,
        原幣損益完整性="完整"
        if all(r["原幣含息損益"] is not None for r in rows.values())
        else "不完整",
    )


def value(opening, lots, entries, catalog, market, *, reserves=None):
    require(as_of(market.day) and opening and opening <= market.day, "缺期初基準日或估值早於期初")
    entries = sorted((e for e in entries if e.day <= market.day), key=lambda e: (e.day, e.order))
    with localcontext() as ctx:
        ctx.prec = 80
        state, traces = account(opening, lots, entries, catalog, market.day)
        rows = {}
        blocked = {}
        for code, p in sorted(state.positions.items()):
            issue = action_issue(code, traces[code], entries, market)
            if issue:
                blocked[code] = issue
            rows[code] = line(code, p, traces[code], state, market, catalog[code], issue)
        # 除息日不等於入帳日。沒有同標的現金股利紀錄時，不推估入帳金額。
        pending = {}
        for code, trace in traces.items():
            if code in blocked:
                continue
            dates = [
                d
                for d, kind, *_ in market.actions.get(code, ())
                if kind in ("息", "權息") and any(a < d <= b for a, b in trace.held)
            ]
            # 僅篩查明顯缺件。一筆入帳不可抵消多次除息，日期本身也不是收款憑證。
            recorded = [x.day for x in entries if x.code == code and x.kind == "現金股利"]
            if any(
                sum(day >= d for day in recorded) < sum(day >= d for day in dates) for d in dates
            ):
                pending[code] = dates
                # 保留已記錄淨額與價格損益，只撤回無法證實的含息結果。
                rows[code].update(原幣含息損益=None, 原幣損益狀態="不完整", 累計含息成本報酬率=None)
                rows[code]["限制原因"].append("除息及入帳紀錄待核，股利僅列已記錄金額")
        fx = market.fx
        summary = summarize(rows, state, market, reserves or {}, entries, blocked)
        if pending:
            summary.update(持股台幣含息損益=None, 台幣損益完整性="不完整")
        return dict(
            待核股利=pending,
            日期=market.day,
            行情批次=market.batch,
            估值版本=VERSION,
            原幣報告版本=NATIVE_VERSION,
            匯率日=fx.day if fx else None,
            匯率來源=fx.source if fx else None,
            匯率等級=fx.grade if fx else "D",
            匯率說明=fx.reason if fx else "缺同日匯率",
            匯率原始檔=fx.raw if fx else None,
            每美元新台幣=fx.approved(market.day) if fx else None,
            持股=rows,
            公司行動限制=blocked,
            **summary,
        )


def period(points, entries):
    """收盤至收盤。只有日期的外部流量不能充當流量前、後的淨值證據。"""
    dates = [p["日期"] for p in points]
    require(len(points) >= 2 and dates == sorted(set(dates)), "期間日期必須嚴格遞增")
    with localcontext() as ctx:
        ctx.prec = 80
        flows = []
        for x in entries:
            if dates[0] < x.day <= dates[-1] and x.kind in ("存入", "提領"):
                signed = D(x.amount) if x.kind == "存入" else -D(x.amount)
                flows.append(convert(signed, D(1) if x.currency == "TWD" else amount(x.fx)))
        external = total(flows)
        nav = [p["台幣資產總額"] for p in points]
        blocked = [p["日期"] + " " + code for p in points for code in p.get("公司行動限制", {})]
        profit, rate, reason = performance(nav, flows, external, blocked)
        if not blocked and points[-1].get("待核股利"):
            profit = rate = None
            reason = "除息後未見對應入帳，股利待核對"
        return dict(
            起日=dates[0],
            迄日=dates[-1],
            期初台幣淨值=nav[0],
            期末台幣淨值=nav[-1],
            外部淨流入台幣=external,
            期間台幣損益=profit,
            時間加權報酬率=rate,
            限制原因=reason,
        )


def performance(nav, flows, external, blocked):
    """全組合與原幣共用原有收盤至收盤公式，呼叫端已選定同一計價單位。"""
    profit = diff(diff(nav[-1], nav[0]), external)
    reason = ""
    rate = None
    # 任何指定分段存在股數疑義，不能只用首尾淨值宣告完整。
    if blocked:
        profit = None
        reason = "持有期間公司行動證據或憑證不足，暫停期間績效（" + "、".join(blocked) + "）"
    elif external is None:
        reason = "外部流量缺實際匯率"
    elif profit is None:
        reason = "期初或期末淨值不完整"
    elif flows:
        reason = "存提前後分段淨值不足，僅列扣除外部流量後的損益"
    elif any(v is None or v <= 0 for v in nav[:-1]):
        reason = "分段期初淨值缺漏或非正數"
    else:
        factor = D(1)
        for left, right in zip(nav, nav[1:]):
            factor *= right / left
        rate = (factor - 1) * 100
    return profit, rate, reason


def native_period(points, entries, currency):
    """只取本幣淨值與存提。換匯跨越兩個原幣池，不把換入款當績效。"""
    dates = [p["日期"] for p in points]
    require(
        currency in CURRENCIES and len(points) >= 2 and dates == sorted(set(dates)),
        "原幣或期間日期不符",
    )
    with localcontext() as ctx:
        ctx.prec = 80
        window = [x for x in entries if dates[0] < x.day <= dates[-1]]
        flows = [
            amount(x.amount) if x.kind == "存入" or x.amount is None else -D(x.amount)
            for x in window
            if x.kind in ("存入", "提領") and x.currency == currency
        ]
        external = total(flows)
        nav = [p["原幣彙總"][currency]["原幣淨值"] for p in points]
        blocked = [
            p["日期"] + " " + code
            for p in points
            for code in p["公司行動限制"]
            if p["持股"][code]["幣別"] == currency
        ]
        pending = {
            code for code in points[-1]["待核股利"] if points[-1]["持股"][code]["幣別"] == currency
        }
        profit, rate, reason = performance(nav, flows, external, blocked)
        if not blocked:
            if external is None:
                profit = rate = None
                reason = "本幣存提金額未知"
            elif any(x.kind == "換匯" for x in window):
                profit = rate = None
                reason = "期間含換匯，未核定原幣分段流量口徑"
            elif pending:
                profit = rate = None
                reason = "除息後未見對應入帳，股利待核對（" + "、".join(sorted(pending)) + "）"
        return dict(
            起日=dates[0],
            迄日=dates[-1],
            幣別=currency,
            期初原幣淨值=nav[0],
            期末原幣淨值=nav[-1],
            外部原幣淨流入=external,
            原幣期間損益=profit,
            原幣時間加權報酬率=rate,
            期間股利紀錄="已記錄"
            if any(x.kind == "現金股利" and x.currency == currency for x in window)
            else "未記錄",
            原幣績效限制=reason,
        )
