"""私人交易介面。金額、憑證及更正原因不經命令列參數。"""

import csv
import sqlite3
from dataclasses import asdict, fields

from .database import check_file
from .engine import OPTIONS, Entry
from .journal import active
from .opening import Invalid, require
from .presentation import number

LABELS = {
    "ref": "識別碼",
    "day": "日期",
    "order": "日內順序",
    "kind": "類型",
    "currency": "幣別",
    "code": "代號",
    "quantity": "股數",
    "price": "成交單價",
    "amount": "金額",
    "fee": "手續費",
    "tax": "稅金",
    "net": "實收付",
    "fx": "歷史匯率",
    "received": "換入金額",
    "before": "分割前比例",
    "after": "分割後比例",
}
NAMES = tuple(f.name for f in fields(Entry))
HEADER = tuple(LABELS[n] for n in NAMES)


def parse(data):
    require(
        all(data.get(k) for k in ("ref", "day", "kind", "currency")), "識別碼、日期、類型及幣別必填"
    )
    order = data.get("order", "")
    require(order.isascii() and order.isdigit() and len(order) <= 9, "日內順序須為正整數")
    data["order"] = int(order)
    return Entry(**data)


def read_entries(lines):
    reader = csv.reader(lines, strict=True)
    require(tuple(next(reader, ())) == HEADER, "交易表頭不符")
    items = []
    for row in reader:
        if not row:
            continue
        require(len(row) == len(NAMES), "交易欄位數不符")
        items.append(parse({k: v.strip() for k, v in zip(NAMES, row, strict=True) if v.strip()}))
    require(items, "沒有交易可登錄")
    return items


def prompt():
    print("可用類型　" + "、".join(OPTIONS))
    kind = input("類型　").strip()
    require(kind in OPTIONS, "事件類型不符")
    print("選填金額未知請留空，確定為零請填 0。日期用 YYYY-MM-DD。")
    data = {"kind": kind}
    for n in ("ref", "day", "order", "currency", *OPTIONS[kind], "fx"):
        v = input(LABELS[n] + "　").strip()
        if v:
            data[n] = v
    return parse(data)


def print_state(state, catalog):
    print("私人交易重播，原幣計價，請勿分享。")
    print("僅列帳面試算，未核對公司行動原文。請用 value 查看經證據核對的損益與限制。")
    print("代號 幣別 股數 成本狀態 剩餘總成本 移動平均成本 累計賣出實現損益")
    for code, p in sorted(state.positions.items()):
        print(
            code,
            catalog[code].currency,
            number(p.quantity, kind="股數"),
            p.status,
            number(p.cost, catalog[code].currency),
            number(p.average, catalog[code].currency, "平均成本") if p.quantity else "N/A",
            number(p.realized, catalog[code].currency),
        )
    for c, v in state.cash.items():
        print(c, "餘額", number(v, c), "外部淨流入", number(state.external[c], c))
    for code, net in sorted(state.dividends.items()):
        print(code, catalog[code].currency, "現金股利淨收入", number(net, catalog[code].currency))
    for ref, profit in state.sales.items():
        print("賣出識別碼", ref, "原幣實現損益", number(profit, currency=None))
    for warning in sorted(state.warnings):
        print("提醒　" + warning)


def run(ledger, action, options):
    if action == "balances" and len(options) == 2 and options[0] == "--date":
        return print_state(ledger.balances(options[1]), ledger.catalog)
    require(not options or (action == "post" and options == ["--csv"]), "參數不符")
    if action == "balances":
        return print_state(ledger.balances(), ledger.catalog)
    if action == "journal":
        records = ledger.journal()
        ids = {r.id for r in active(records)}
        print("私人交易歷程，請勿分享。修正與撤銷請指定有效版本編號。")
        for r in records:
            print(
                "編號",
                r.id,
                "有效" if r.id in ids else "非有效",
                r.operation,
                "取代編號",
                r.replaces or "—",
                "版本",
                r.revision,
                r.source,
                "期初版本",
                r.opening,
                r.stamp,
                r.reason,
            )
            values = []
            for k, v in asdict(r.entry).items():
                if v is None:
                    continue
                if k in ("amount", "net", "fee", "tax"):
                    v = number(v, r.entry.currency)
                elif k == "received":
                    v = number(v, "USD" if r.entry.currency == "TWD" else "TWD")
                elif k in ("quantity", "price"):
                    v = number(v, kind="股數" if k == "quantity" else "股價")
                values.append(f"{LABELS[k]}={v}")
            print("　".join(values))
        return
    if action == "event-template":
        path = ledger.private("portfolio-events.csv")
        ledger.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerow(HEADER)
        print("已在帳本目錄建立 portfolio-events.csv，勿上傳。")
        return
    # 先驗證帳本、期初及版本，再提示輸入。
    _, day, _ = ledger.read()
    require(day, "期初基準日未知，請先確認並修正")
    if action == "post":
        if options:
            path = ledger.private("portfolio-events.csv")
            check_file(path)
            with path.open(encoding="utf-8-sig", newline="") as f:
                entries = read_entries(f)
        else:
            entries = [prompt()]
        require(input("確認整批登錄請輸入「登錄」　") == "登錄", "取消登錄")
        ledger.post_many(entries, source="CSV" if options else "手動")
    else:
        target = int(input("有效交易版本編號　"))
        item = prompt() if action == "correct" else None
        reason = input("原因　")
        op = "修正" if item else "撤銷"
        require(input(f"請輸入「{op}」確認　") == op, "取消操作")
        if item:
            ledger.correct(target, item, reason=reason)
        else:
            ledger.cancel(target, reason=reason)
    print("已保存並完成重播。請使用 journal 與 balances 在本機核對。")
    try:
        warnings = ledger.balances().warnings
    except (OSError, sqlite3.Error, Invalid):
        print("已寫入，無法再次讀取餘額，請先檢查帳本，勿重複登錄。")
        return
    for warning in sorted(warnings):
        print("提醒　" + warning)
