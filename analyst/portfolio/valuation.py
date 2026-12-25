"""原幣持倉、台幣估值與期間績效。缺漏由 None 表示，不使用外部行情服務。"""

from dataclasses import dataclass, field
from decimal import Decimal as D
from decimal import localcontext

from .engine import CURRENCIES, Position, amount, apply_event, replay, settlement
from .opening import as_of, require

VERSION = "0.4.0-3.1"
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


def summarize(rows, state, market, reserves, entries):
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
            已登錄費用=total(
                amount(x.fee)
                for x in charged
                if x.kind in ("買入", "賣出", "現金增資", "現金股利", "換匯")
            ),
            已登錄稅金=total(
                amount(x.tax) for x in charged if x.kind in ("買入", "賣出", "現金股利")
            ),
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
        fx = market.fx
        return dict(
            日期=market.day,
            行情批次=market.batch,
            估值版本=VERSION,
            匯率日=fx.day if fx else None,
            匯率來源=fx.source if fx else None,
            匯率等級=fx.grade if fx else "D",
            匯率說明=fx.reason if fx else "缺同日匯率",
            匯率原始檔=fx.raw if fx else None,
            每美元新台幣=fx.approved(market.day) if fx else None,
            持股=rows,
            公司行動限制=blocked,
            **summarize(rows, state, market, reserves or {}, entries),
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
        profit = diff(diff(nav[-1], nav[0]), external)
        reason = ""
        rate = None
        # 任何指定分段存在股數疑義，不能只用首尾淨值宣告完整。
        blocked = [p["日期"] + " " + code for p in points for code in p.get("公司行動限制", {})]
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
