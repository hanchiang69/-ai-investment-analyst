"""純原幣費用計算。沒有行情、帳本、報表或檔案存取能力。"""

import re
from decimal import (
    ROUND_CEILING,
    ROUND_FLOOR,
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    localcontext,
)
from decimal import Decimal as D

from .opening import Invalid, as_of, decimal_text, require

LEGACY_MODEL = "0.5.0-4.1"
MODEL = "0.5.0-4.2"
SETTINGS = "1"
ROUNDING = {
    "無條件捨去": ROUND_FLOOR,
    "無條件進位": ROUND_CEILING,
    "四捨五入": ROUND_HALF_UP,
    "五成雙": ROUND_HALF_EVEN,
}
PRODUCTS = {
    "股票": ("股票", "特殊股票"),
    "ETF": ("股票型ETF", "債券型ETF", "其他ETF"),
    "其他": ("其他",),
}
CATEGORIES = ("手續費", "交易稅", "其他費用")
LIMIT = 100_000


def label(value):
    return isinstance(value, str) and re.fullmatch(r"[\w. -]{1,48}", value) and value.strip()


def shape(item, keys):
    require(isinstance(item, dict) and set(item) <= set(keys.split()), "設定欄位錯誤")
    for x in item.values():
        require(
            x is None or type(x) in (int, bool) or isinstance(x, str) and label(x), "設定內容不符"
        )


def validate(config):
    """限制可進入私人報告的結構。缺項在適用的部位及費別逐項說明。"""
    require(
        isinstance(config, dict)
        and set(config) == {"格式", "方案", "商品", "規則"}
        and config["格式"] == SETTINGS
        and label(config["方案"])
        and isinstance(config["商品"], dict)
        and isinstance(config["規則"], list),
        "費率格式不符",
    )
    for code, product in config["商品"].items():
        require(label(code), "代號不符")
        shape(product, "市場 幣別 分類 每張股數 來源 確認")
    for rule in config["規則"]:
        require(isinstance(rule, dict), "規則格式不符")
        shape(
            {k: v for k, v in rule.items() if k not in CATEGORIES},
            "市場 幣別 分類 方向 性質 單位 起日 迄日",
        )
        for category in CATEGORIES:
            component = rule.get(category)
            if component is None:
                continue
            parts = component if category == "其他費用" else [component]
            require(isinstance(parts, list), "費用清單格式不符")
            for part in parts:
                keys = "來源 確認 費率 每股 固定 最低 取位 位數 計收"
                if category == "手續費":
                    keys += " 折扣 順序 收取"
                if category == "其他費用":
                    keys += " 名目"
                shape(part, keys)
    return config


def decimal(v, key):
    try:
        require(isinstance(v, str), "數字須為文字")
        x = decimal_text(v)
        require(x is not None, "缺數字")
        return D(x)
    except Invalid:
        raise Invalid(f"{key}缺漏或不符") from None


def numeric(value, *, positive=False):
    require(
        isinstance(value, D)
        and value.is_finite()
        and (value > 0 if positive else value >= 0)
        and len(value.as_tuple().digits) <= 100
        and -120 <= value.as_tuple().exponent <= 60,
        "股數、單價或成本不符",
    )
    return value


def source_ok(part, model):
    name = part.get("來源")
    if part.get("確認") is not True or not label(name):
        return False
    if model == LEGACY_MODEL:  # 僅重播封存設定
        return name not in ("未知", "待確認")
    return name.strip().casefold() not in {
        "未知",
        "待確認",
        "未確認",
        "未核實",
        "未提供",
        "不明",
        "無",
        "無來源",
        "unknown",
        "none",
        "null",
        "tbd",
        "pending",
        "未核對",
        "待核對",
        "-",
    }


def charge(part, category, fills, price, model):
    require(
        part and source_ok(part, model),
        "缺來源或未確認",
    )
    rate, per, fixed, minimum = [decimal(part.get(k), k) for k in ("費率", "每股", "固定", "最低")]
    require(rate <= 1, "費率須用小數比率")
    digits = part.get("位數")
    require(
        type(digits) is int and 0 <= digits <= 12 and part.get("取位") in ROUNDING,
        "取位規則缺漏或不符",
    )
    step = D(1).scaleb(-digits)

    def rounded(x):
        return x.quantize(step, rounding=ROUNDING[part["取位"]])

    require(minimum == rounded(minimum), "最低費與取位不符")
    require(part.get("計收") in ("委託", "成交"), "缺計收方式")
    discount = D(1)
    order = "折後取位"
    if category == "手續費":
        discount = decimal(part.get("折扣"), "折扣")
        order = part.get("順序")
        require(discount <= 1 and order in ("折後取位", "折前取位", "最低後折扣"), "折扣或順序不符")
        require(part.get("收取") in ("直接", "事後退佣"), "缺折扣收取方式")
        if part["收取"] == "事後退佣":
            discount = D(1)  # 僅計成交當下扣款，不預認未入帳的退佣。
    amounts = []
    for q in fills if part["計收"] == "成交" else [sum(fills)]:
        variable = q * (price * rate + per)
        if order == "折前取位":
            variable = rounded(variable)
        if order == "最低後折扣":
            amounts.append(rounded(max(variable, minimum) * discount + fixed))
        else:
            amounts.append(max(rounded(variable * discount + fixed), minimum))
    return sum(amounts)


def choose(config, product, day, side, nature, unit):
    matches = []
    for r in config["規則"]:
        if (r.get("方向"), r.get("性質"), r.get("單位")) != (side, nature, unit) or any(
            r.get(k) != product[k] for k in ("市場", "幣別", "分類")
        ):
            continue
        start, end = as_of(r.get("起日")), as_of(r.get("迄日"))
        require(start and end and start <= end, "規則日期不完整")
        if start <= day <= end:
            matches.append(r)
    require(matches, "缺適用規則或已過期")
    require(len(matches) == 1, "生效規則重疊")
    return matches[0]


def orders(config, code, exchange, currency, kind, qty, model):
    product = config["商品"].get(code)
    require(
        product and source_ok(product, model),
        "商品來源或確認不足",
    )
    require(
        exchange in ("TWSE", "NASDAQ", "NYSE Arca")
        and currency == ("TWD" if exchange == "TWSE" else "USD")
        and product.get("市場") == exchange
        and product.get("幣別") == currency
        and product.get("分類") in PRODUCTS.get(kind, ()),
        "商品分類、市場或幣別不符",
    )
    if currency == "TWD":
        size = decimal(product.get("每張股數"), "每張股數")
        require(size > 0 and size == int(size) and qty == int(qty), "台股股數或交易單位不符")
        odd = qty % size
        return product, {k: v for k, v in (("整股", qty - odd), ("零股", odd)) if v}
    return product, {"整數股" if qty == int(qty) else "小數股": qty}


def _order(rule, fills, price, unit, issues, model):
    detail = dict(
        分類=rule["分類"],
        單位=unit,
        股數=sum(fills),
        成交分筆=fills,
        起日=rule["起日"],
        迄日=rule["迄日"],
    )
    for key in CATEGORIES:
        part = rule.get(key)
        try:
            if key == "其他費用":
                require(part, "缺明列的其他費用")
                known = {}
                detail["其他明細"] = known
                names = [x.get("名目") for x in part]
                require(
                    all(label(n) for n in names) and len(set(names)) == len(names), "名目缺漏或重複"
                )
                for name, item in zip(names, part):
                    try:
                        known[name] = charge(item, key, fills, price, model)
                    except Invalid as exc:
                        issues.append(unit + key + name + str(exc))
                        known[name] = None
                detail[key] = complete(known.values())
            else:
                detail[key] = charge(part, key, fills, price, model)
                if key == "手續費":
                    detail["收取"] = part["收取"]
                    detail["手續費率"] = part["費率"]
                    detail["折扣"] = part["折扣"]
                else:
                    detail["交易稅率"] = part["費率"]
        except Invalid as exc:
            issues.append(unit + key + str(exc))
            detail[key] = None
    return detail


def complete(items):
    rows = list(items)
    return sum(rows) if rows and None not in rows else None


def quote(
    config,
    *,
    code,
    exchange,
    currency,
    kind,
    day,
    quantity,
    price,
    side="賣出",
    nature="一般",
    fills=None,
    _model=MODEL,
):
    """指定價格的費用試算。每種交易單位各一張委託，可提供同價逐筆成交股數。"""
    with localcontext() as ctx:
        # 股數及單價各最多 100 位有效數，費率與折扣各至 12 位小數。
        # 金額先精確相乘，在各收費項指定的步驟才取位。
        ctx.prec = 420
        require(_model in (MODEL, LEGACY_MODEL), "費用模型版本不符")
        require(as_of(day) and side in ("買入", "賣出") and label(nature), "交易條件不符")
        numeric(quantity, positive=True)
        numeric(price, positive=True)
        issues = []
        details = []
        result = dict(
            模型=_model,
            價格性質="假設價格",
            方向=side,
            性質=nature,
            股數=quantity,
            單價=price,
            總額=price * quantity,
            拆分=details,
            限制=issues,
        )
        try:
            product, units = orders(
                validate(config), code, exchange, currency, kind, quantity, _model
            )
            require(
                fills is None or isinstance(fills, dict) and set(fills) == set(units),
                "成交拆分單位不符",
            )
            for unit, q in units.items():
                parts = fills[unit] if fills is not None else [q]
                require(
                    isinstance(parts, list)
                    and parts
                    and sum(numeric(x, positive=True) for x in parts) == q,
                    "成交拆分股數不符",
                )
                if unit != "小數股":
                    step = D(product["每張股數"]) if unit == "整股" else D(1)
                    require(all(x % step == 0 for x in parts), "成交股數不符交易單位")
                try:
                    rule = choose(config, product, day, side, nature, unit)
                    details.append(_order(rule, parts, price, unit, issues, _model))
                except Invalid as exc:
                    issues.append(unit + str(exc))
                    details.append(dict(單位=unit, 股數=q))
        except Invalid as exc:
            issues.append(str(exc))
            details.clear()
        for key in CATEGORIES:
            result[key] = complete(x.get(key) for x in details)
        result["總費用"] = complete(result[k] for k in CATEGORIES)
        return result


def sale(config, *, holding, cost, **params):
    """假設賣出，不是估值授權入口，也不產生交易。成本只按現有餘額分攤。"""
    r = quote(config, side="賣出", **params)
    q = r["股數"]
    require(q <= numeric(holding, positive=True), "試算超過持股")
    with localcontext() as ctx:
        ctx.prec = 80
        basis = (
            None if cost is None else numeric(cost) if q == holding else numeric(cost) * q / holding
        )
        if basis is None:
            r["限制"].append("剩餘成本不完整")
        net = None if r["總費用"] is None else r["總額"] - r["總費用"]
        gain = None if basis is None or net is None else net - basis
        r.update(
            分攤成本=basis,
            實收金額=net,
            損益=gain,
            報酬率=gain * 100 / basis if gain is not None and basis else None,
        )
    return r
