"""期初資料的輸入、驗證與成本完整性。所有金額一律以十進位處理。"""

import csv
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext

from ..model import ASSETS

HEADER = (
    "股票代號",
    "持股數量",
    "每股平均成本",
    "幣別",
    "取得方式",
    "批號",
    "歷史匯率",
    "手續費",
    "交易稅",
)
SOURCES = ("買入", "股票股利", "現金增資", "股票移轉", "初始庫存匯入", "其他")
UNKNOWN = ("", "未知", "NULL")
CATALOG = {a.code: a for a in ASSETS}


class Invalid(ValueError):
    """只允許固定訊息，不回顯私人欄位或原始例外。"""


def require(ok, message):
    if not ok:
        raise Invalid(message)


def decimal_text(value, *, positive=False):
    if value is None or (isinstance(value, str) and value in UNKNOWN):
        return None
    require(
        isinstance(value, (str, Decimal, int)) and not isinstance(value, bool),
        "僅接受十進位文字或整數",
    )
    text = str(value)
    if isinstance(value, Decimal) and value.is_finite() and -12 <= value.as_tuple().exponent <= 0:
        text = format(value, "f")
    require(re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,12})?", text), "數字格式或精度錯誤")
    n = Decimal(text)
    require(not positive or n > 0, "股數及已知匯率須大於零")
    return format(n, "f").rstrip("0").rstrip(".") if "." in text else str(n)


def as_of(day):
    if day is None or day == "未知":
        return None
    try:
        require(date.fromisoformat(day).isoformat() == day, "基準日格式錯誤")
    except (ValueError, TypeError):
        raise Invalid("基準日請填西元年-月-日或未知") from None
    return day


@dataclass(frozen=True)
class Lot:
    code: str
    quantity: str
    avg_cost: str | None
    currency: str
    source: str
    lot: str = ""
    fx: str | None = None
    fee: str | None = None
    tax: str | None = None


def prepare(rows, catalog=CATALOG):
    result = []
    keys = set()
    counts = defaultdict(int)
    for item in rows:
        require(isinstance(item, Lot) and item.code in catalog, "代號不在支援目錄，請保留前導零")
        asset = catalog[item.code]
        require(item.currency == asset.currency, "幣別與市場不符")
        source = {"一般買入": "買入", "其他合法取得方式": "其他"}.get(item.source, item.source)
        require(source in SOURCES, "取得方式不符")
        require(re.fullmatch(r"[A-Za-z0-9_-]{0,32}", item.lot), "批號格式錯誤")
        key = item.code, item.lot
        require(key not in keys, "代號及批號重複，整批未寫入")
        keys.add(key)
        counts[item.code] += 1
        qty = decimal_text(item.quantity, positive=True)
        require(qty is not None and (not asset.tw or "." not in qty), "數量必填，台股請使用整數股")
        fx = decimal_text(item.fx, positive=True)
        require(not asset.tw or fx in (None, "1"), "台幣原幣不可指定其他匯率")
        result.append(
            Lot(
                item.code,
                qty,
                decimal_text(item.avg_cost),
                item.currency,
                source,
                item.lot,
                fx,
                decimal_text(item.fee),
                decimal_text(item.tax),
            )
        )
    require(result, "初始庫存不可空白")
    require(
        all(n == 1 or (code, "") not in keys for code, n in counts.items()),
        "同一代號有多筆時每列都須提供不同批號",
    )
    return tuple(sorted(result, key=lambda x: (x.code, x.lot)))


def read_csv(lines, *, header=True, catalog=CATALOG):
    """UTF-8 CSV 或手動貼上的五至九欄文字。"""
    reader = csv.reader(lines, strict=True)
    fields = tuple(next(reader, ())) if header else HEADER
    require(fields in (HEADER[:5], HEADER), "CSV 表頭不符，請使用範本")
    lots = []
    for row in reader:
        if not row:
            continue
        require(len(row) == len(fields) if header else 5 <= len(row) <= len(fields), "欄位數量不符")
        lots.append(Lot(*(value.strip() for value in row)))
    return prepare(lots, catalog)


@dataclass(frozen=True)
class Basis:
    quantity: Decimal
    known_quantity: Decimal
    known_cost: Decimal | None
    status: str


def basis(lots):
    """僅彙整期初批次。不得將已知小計視為全部成本。"""
    groups = defaultdict(list)
    for item in lots:
        groups[item.code].append(item)
    result = {}
    with localcontext() as ctx:
        ctx.prec = 80
        for code, entries in groups.items():
            known = [x for x in entries if x.avg_cost is not None]
            total = sum((Decimal(x.quantity) for x in entries), Decimal(0))
            qty = sum((Decimal(x.quantity) for x in known), Decimal(0))
            cost = sum(Decimal(x.quantity) * Decimal(x.avg_cost) for x in known) if known else None
            if not known:
                status = "未知"
            elif qty != total:
                status = "成本不完整"
            else:
                status = "零成本" if cost == 0 else "正成本"
            result[code] = Basis(total, qty, cost, status)
    return result
