"""原幣交易驗證及重播。僅使用期初和已確認輸入，不接觸行情或調整價。"""

import re
from dataclasses import dataclass, field, fields, replace
from decimal import Decimal as D
from decimal import localcontext

from .opening import as_of, basis, decimal_text, require

RULES = "0.4.0-2"
TRADES = ("買入", "賣出")
SPLITS = ("分割", "反向分割")
ACTIONS = ("現金股利", "股票股利", "現金增資", *SPLITS)
CURRENCIES = ("TWD", "USD")


@dataclass(frozen=True)
class Entry:
    ref: str
    day: str
    order: int
    kind: str
    currency: str
    code: str | None = None
    quantity: str | None = None
    price: str | None = None
    amount: str | None = None
    fee: str | None = None
    tax: str | None = None
    net: str | None = None
    fx: str | None = None
    received: str | None = None
    before: str | None = None
    after: str | None = None


# 僅接受對應類別的欄位，避免把錯誤欄位悄悄略過。
OPTIONS = {
    "期初現金": ("amount",),
    "存入": ("amount",),
    "提領": ("amount",),
    "換匯": ("amount", "received", "fee", "net"),
    "買入": ("code", "quantity", "price", "fee", "tax", "net"),
    "賣出": ("code", "quantity", "price", "fee", "tax", "net"),
    "現金股利": ("code", "amount", "tax", "fee", "net"),
    "股票股利": ("code", "quantity"),
    "分割": ("code", "before", "after"),
    "反向分割": ("code", "before", "after"),
    "現金增資": ("code", "quantity", "price", "fee", "net"),
}
NUMERIC = {f.name for f in fields(Entry)} - {"ref", "day", "order", "kind", "code", "currency"}


def normalize(x, catalog):
    require(isinstance(x, Entry) and x.kind in OPTIONS, "不支援的事件類型")
    require(
        isinstance(x.ref, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", x.ref),
        "識別碼限一至六十四位英數字、連字號或底線",
    )
    require(
        as_of(x.day) is not None and type(x.order) is int and 0 < x.order <= 999999999,
        "請提供實際日期及正整數日內順序",
    )
    require(x.currency in CURRENCIES, "請使用 TWD 或 USD")
    allowed = OPTIONS[x.kind]
    for name in (NUMERIC | {"code"}) - set(allowed) - {"fx"}:
        require(getattr(x, name) is None, "事件含不適用的欄位")
    nums = {
        n: decimal_text(
            getattr(x, n), positive=n in ("quantity", "price", "fx", "before", "after", "received")
        )
        for n in NUMERIC
    }
    item = replace(x, **nums)
    if "code" in allowed:
        require(
            item.code in catalog and item.currency == catalog[item.code].currency, "標的或幣別不符"
        )
    if "quantity" in allowed:
        require(
            item.quantity is not None and (not catalog[item.code].tw or "." not in item.quantity),
            "須提供正股數，台股限整數股",
        )
    if "price" in allowed:
        require(item.price is not None, "成交單價必填")
    if item.kind == "現金股利" and item.amount is None:
        require(item.net is not None, "現金股利至少須有毛額或實收金額")
    elif "amount" in allowed:
        require(
            item.amount is not None and (item.kind == "期初現金" or D(item.amount) > 0),
            "原幣金額必填，非期初金額須大於零",
        )
    if item.kind == "換匯":
        require(item.received is not None, "換匯須提供實際收到的另一幣別金額")
    elif item.currency == "TWD":
        require(item.fx in (None, "1"), "台幣原幣不可指定其他匯率")
    if item.kind in SPLITS:
        require(item.before is not None and item.after is not None, "請提供分割前後比例")
        a, b = D(item.before), D(item.after)
        require(b > a if item.kind == "分割" else b < a, "比例與分割方向不符")
    return item


@dataclass
class Position:
    quantity: D = D(0)
    cost: D | None = D(0)
    realized: D | None = D(0)
    partial: bool = False

    @property
    def status(self):
        if not self.quantity:
            return "已出清"
        if self.cost is None:
            return "成本不完整" if self.partial else "未知"
        return "零成本" if self.cost == 0 else "正成本"

    @property
    def average(self):
        if not self.quantity or self.cost is None:
            return None
        with localcontext() as ctx:
            ctx.prec = 80
            return self.cost / self.quantity

    def add(self, qty, amount):
        if self.quantity and (self.cost is None) != (amount is None):
            self.partial = True
        self.quantity += qty
        self.cost = None if self.cost is None or amount is None else self.cost + amount

    def sell(self, qty, proceeds):
        require(qty <= self.quantity, "賣出超過持股，整筆作業已取消")
        full = qty == self.quantity
        basis_out = self.cost
        if not full and self.cost is not None:
            basis_out = self.cost * qty / self.quantity
        profit = None if proceeds is None or basis_out is None else proceeds - basis_out
        self.realized = None if self.realized is None or profit is None else self.realized + profit
        self.quantity -= qty
        if full:
            self.cost = D(0)
            self.partial = False
        elif self.cost is not None:
            self.cost -= basis_out
        return profit


@dataclass
class State:
    positions: dict[str, Position]
    cash: dict[str, D | None] = field(default_factory=lambda: {c: None for c in CURRENCIES})
    external: dict[str, D] = field(default_factory=lambda: {c: D(0) for c in CURRENCIES})
    sales: dict[str, D | None] = field(default_factory=dict)
    warnings: set[str] = field(default_factory=set)
    dividends: dict[str, D | None] = field(default_factory=dict)


def amount(text):
    return None if text is None else D(text)


def settlement(x):
    """輸入正的實際收付淨額。不從淨額反推個別費稅。"""
    if x.kind == "現金股利":
        base = amount(x.amount)
    else:
        base = D(x.quantity) * D(x.price)
    actual = amount(x.net)
    if base is None:
        return actual
    fees = [amount(x.fee)]
    if x.kind != "現金增資":
        fees.append(amount(x.tax))
    debit = x.kind in ("買入", "現金增資")
    known = sum(v for v in fees if v is not None)
    bound = base + known if debit else base - known
    require(bound >= 0, "已知費稅超過收入，需核對實際憑證")
    if None not in fees:
        require(actual is None or actual == bound, "實收付與完整費稅明細不符")
        return bound
    if actual is not None:
        require(actual >= bound if debit else actual <= bound, "實收付與已知部分金額矛盾")
    return actual


def cash_legs(x):
    """序號、幣別、有號金額、分錄用途、是否外部資金。"""
    c = x.currency
    if x.kind in TRADES or x.kind in ("現金股利", "現金增資"):
        value = settlement(x)
        if x.kind in ("買入", "現金增資") and value is not None:
            value = -value
        return [(1, c, value, x.kind, 0)]
    if x.kind == "換匯":
        other = "TWD" if c == "USD" else "USD"
        debit = amount(x.net)
        principal = D(x.amount)
        fee = amount(x.fee)
        if debit is not None:
            require(
                debit >= principal and (fee is None or principal + fee == debit),
                "換匯實付與本金或明細不符",
            )
        if fee is None and debit is not None:
            return [(1, c, -debit, "換出含費", 0), (2, other, D(x.received), "換入", 0)]
        return [
            (1, c, -principal, "換出", 0),
            (2, c, None if fee is None else -fee, "換匯費", 0),
            (3, other, D(x.received), "換入", 0),
        ]
    if x.kind in ("期初現金", "存入", "提領"):
        return [
            (
                1,
                c,
                -D(x.amount) if x.kind == "提領" else D(x.amount),
                x.kind,
                int(x.kind != "期初現金"),
            )
        ]
    return []


def postings(x):
    """由原始事件生成不可另行修改的明細及現金分錄。"""

    def text(n):
        return None if n is None else format(n, "f")

    with localcontext() as ctx:
        ctx.prec = 80
        result = {}
        legs = cash_legs(x)
        if legs:
            result["cash_movements"] = [
                (idx, c, text(v), kind, external) for idx, c, v, kind, external in legs
            ]
        if x.kind in TRADES:
            result["trades"] = [(x.kind, x.quantity, x.price, x.fee, x.tax)]
        elif x.kind == "現金股利":
            result["dividends"] = [(x.kind, x.amount, x.tax, text(settlement(x)), None, None, None)]
        elif x.kind == "股票股利":
            result["dividends"] = [
                (x.kind, None, None, None, x.quantity, "0", "新增成本為零，原總成本不變")
            ]
        elif x.kind == "現金增資":
            result["actions"] = [
                (
                    x.kind,
                    None,
                    None,
                    x.quantity,
                    text(D(x.quantity) * D(x.price)),
                    x.fee,
                    "實繳認購成本",
                )
            ]
        elif x.kind in SPLITS:
            result["actions"] = [(x.kind, x.before, x.after, None, None, None, "原總成本不變")]
        return result


def split(position, x, asset):
    require(position.quantity > 0, "無持股可供分割")
    product = position.quantity * D(x.after)
    qty = product / D(x.before)
    exact = "分割產生無法精確分配的股數，請核對憑證，未入帳"
    require(
        qty * D(x.before) == product and (not asset.tw or qty == qty.to_integral_value()), exact
    )
    text = format(qty, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    require(len(text.partition(".")[2]) <= 12, exact)
    position.quantity = D(decimal_text(text, positive=True))


def apply_event(state, x, catalog):
    c = x.currency
    if x.code:
        p = state.positions.setdefault(x.code, Position())
        if x.kind in ("買入", "現金增資"):
            p.add(D(x.quantity), settlement(x))
        elif x.kind == "賣出":
            state.sales[x.ref] = p.sell(D(x.quantity), settlement(x))
        elif x.kind == "股票股利":
            p.add(D(x.quantity), D(0))
        elif x.kind == "現金股利":
            net = settlement(x)
            old = state.dividends.get(x.code, D(0))
            state.dividends[x.code] = None if old is None or net is None else old + net
        elif x.kind in SPLITS:
            split(p, x, catalog[x.code])
    if x.kind == "期初現金":
        state.cash[c] = D(x.amount)
        return
    if x.kind in ("買入", "現金增資") and state.cash[c] is not None:
        minimum = D(x.quantity) * D(x.price) + sum(D(f) for f in (x.fee, x.tax) if f is not None)
        require(minimum <= state.cash[c], "已知現金不足，拒絕入帳")
    for _, currency, value, _, external in cash_legs(x):
        if external:
            state.external[currency] += value
        if state.cash[currency] is None or value is None:
            state.cash[currency] = None
        else:
            state.cash[currency] += value
            require(state.cash[currency] >= 0, "已知現金不足，拒絕入帳")
    if x.kind in TRADES or x.kind in ("現金股利", "現金增資", "換匯"):
        if x.fee is None or (x.kind in (*TRADES, "現金股利") and x.tax is None):
            state.warnings.add("有未確認的費用或稅金。")


def replay(day, lots, entries, catalog, *, until=None):
    """使用最新有效版本按日期、日內順序重播，組合截止日不得早於期初。"""
    if until is not None:
        require(day and as_of(until) and until >= day, "指定日早於期初或基準日未知")
    positions = {
        code: Position(
            b.quantity,
            None if b.known_quantity != b.quantity else b.known_cost,
            partial=b.status == "成本不完整",
        )
        for code, b in basis(lots).items()
    }
    state = State(positions)
    if entries:
        require(day, "期初基準日未知，請先確認並修正")
    orders = set()
    actions = set()
    with localcontext() as ctx:
        ctx.prec = 80
        for x in sorted(entries, key=lambda v: (v.day, v.order)):
            if until and x.day > until:
                continue
            require(
                x.day == day if x.kind == "期初現金" else x.day > day,
                "期初現金限基準日，其他交易限基準日之後",
            )
            order = x.day, x.order
            require(order not in orders, "同日順序重複，請按實際順序編號")
            orders.add(order)
            if x.kind in ACTIONS or x.kind == "期初現金":
                key = (x.day, x.code or x.currency, "分割" if x.kind in SPLITS else x.kind)
                require(
                    key not in actions, "相同日期、標的或幣別的股利、公司行動或期初現金疑似重複"
                )
                actions.add(key)
            apply_event(state, x, catalog)
    for currency, balance in state.cash.items():
        if balance is None:
            state.warnings.add(currency + " 餘額無法確認，不能判定資金充足。")
    if any(p.cost is None for p in positions.values()):
        state.warnings.add("持股成本不完整，不推算平均成本。")
    return state
