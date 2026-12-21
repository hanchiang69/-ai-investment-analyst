"""不可覆寫的交易紀錄。輸入、分錄與稽核寫在同一筆 SQLite 交易內。"""

import json
from dataclasses import asdict, dataclass

from .engine import ACTIONS, RULES, Entry, normalize, postings, replay
from .opening import Invalid, require


@dataclass(frozen=True)
class Record:
    id: int
    revision: int
    entry: Entry
    operation: str
    replaces: int | None
    reason: str
    stamp: str
    source: str
    opening: int


def encode(item):
    return json.dumps(asdict(item), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def active(records):
    replaced = {row.replaces for row in records}
    return sorted(
        (row for row in records if row.id not in replaced and row.operation != "撤銷"),
        key=lambda row: (row.entry.day, row.entry.order),
    )


def check_reason(text):
    require(
        isinstance(text, str) and text.isprintable() and 1 <= len(text.strip()) <= 200,
        "請填寫一至兩百字的可顯示原因",
    )


def audit(row):
    return (
        "交易",
        row.entry.ref,
        row.operation,
        row.revision - 1 or None,
        row.revision,
        row.reason,
        row.stamp,
    )


def header(row):
    x = row.entry
    return (
        row.id,
        f"{x.ref}/{row.revision}",
        x.day,
        row.id,
        x.kind,
        x.code,
        x.currency,
        row.source,
        x.kind if x.kind in ("買入", *ACTIONS) else None,
        x.fx,
        row.replaces,
        row.operation,
        row.stamp,
    )


def details(row):
    return {} if row.operation == "撤銷" else postings(row.entry)


def append(
    conn, catalog, opening, entry, stamp, *, target=None, reason="", cancel=False, source="手動"
):
    require(source in ("手動", "CSV"), "登錄方式不符")
    if target is None:
        require(not cancel, "撤銷須指定原交易")
        item = normalize(entry, catalog)
        require(
            not conn.execute(
                "SELECT 1 FROM event_inputs WHERE reference=?", (item.ref,)
            ).fetchone(),
            "憑證識別碼重複，請查核歷史紀錄",
        )
        rev = 1
        op = "新增"
        reason = "首次登錄"
    else:
        check_reason(reason)
        require(type(target) is int and target > 0, "請指定有效交易版本編號")
        current = conn.execute(
            """SELECT i.reference,i.revision,i.payload
            FROM event_inputs i JOIN events e ON e.id=i.event_id
            WHERE e.id=? AND e.operation!='撤銷'
            AND NOT EXISTS(SELECT 1 FROM events WHERE replaces=e.id)""",
            (target,),
        ).fetchone()
        require(current, "非有效最新交易，請查核版本")
        ref, old, prev = current
        item = Entry(**json.loads(prev)) if cancel else normalize(entry, catalog)
        require(item.ref == ref, "修正須沿用原憑證識別碼")
        require(cancel or encode(item) != prev, "未修改交易內容")
        rev = old + 1
        op = "撤銷" if cancel else "修正"
    if item.code:
        a = catalog[item.code]
        conn.execute(
            "INSERT OR IGNORE INTO instruments VALUES (?,?,?,?,?)",
            (a.code, a.name, a.exchange, a.currency, a.kind),
        )
    row_id = conn.execute("SELECT coalesce(max(id),0)+1 FROM events").fetchone()[0]
    row = Record(row_id, rev, item, op, target, reason.strip(), stamp, source, opening)
    conn.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", header(row))
    for table, lines in details(row).items():
        for line in lines:
            placeholders = ",".join("?" for _ in range(1 + len(line)))
            conn.execute(f"INSERT INTO {table} VALUES ({placeholders})", (row.id, *line))
    conn.execute(
        "INSERT INTO event_inputs VALUES(?,?,?,?,?,?,?)",
        (row.id, item.ref, rev, item.order, opening, RULES, encode(item)),
    )
    conn.execute(
        """INSERT INTO audit_log(object_type,object_id,operation,old_version,new_version,reason,recorded_at)
                 VALUES(?,?,?,?,?,?,?)""",
        audit(row),
    )
    return row.id


def read(conn, catalog):
    """從憑證重新生成明細，與實際入庫值、版本鏈和修正理由逐項比對。"""
    headers = conn.execute("SELECT * FROM events ORDER BY id").fetchall()
    inputs = conn.execute("SELECT * FROM event_inputs ORDER BY event_id").fetchall()
    logs = conn.execute("""SELECT object_type,object_id,operation,old_version,new_version,reason,recorded_at
                     FROM audit_log WHERE object_type='交易' ORDER BY id""").fetchall()
    require(len(headers) == len(inputs) == len(logs), "交易明細或異動紀錄不完整")
    expected = {k: [] for k in ("trades", "dividends", "actions", "cash_movements", "reserves")}
    records = []
    last = {}
    for h, values, log in zip(headers, inputs, logs, strict=True):
        key, ref, revision, order, opening, rules, payload = values
        try:
            item = normalize(Entry(**json.loads(payload)), catalog)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise Invalid("交易憑證格式異常") from None
        require(
            rules == RULES and item.ref == ref and order == item.order and encode(item) == payload,
            "交易版本或憑證內容不符",
        )
        previous = last.get(ref)
        op = h[-2]
        if previous is None:
            require(op == "新增" and revision == 1, "交易起始版本異常")
        else:
            require(
                previous.operation != "撤銷"
                and op in ("修正", "撤銷")
                and revision == previous.revision + 1
                and (item == previous.entry) == (op == "撤銷"),
                "交易修正鏈不符",
            )
        check_reason(log[5])
        row = Record(
            key, revision, item, op, previous.id if previous else None, log[5], h[-1], h[7], opening
        )
        require(
            row.source in ("手動", "CSV") and h == header(row) and log == audit(row),
            "交易欄位或稽核資料不符",
        )
        for table, lines in details(row).items():
            expected[table].extend((row.id, *line) for line in lines)
        records.append(row)
        last[ref] = row
    for table, rows in expected.items():
        order = "event_id,leg" if table == "cash_movements" else "event_id"
        require(
            conn.execute(f"SELECT * FROM {table} ORDER BY {order}").fetchall() == rows,
            "交易分錄不符",
        )
    return records


def reconstruct(conn, catalog, day, lots, *, until=None):
    entries = [row.entry for row in active(read(conn, catalog))]
    return replay(day, lots, entries, catalog, until=until)
