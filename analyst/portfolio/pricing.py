"""估值命令與本機衍生快照。交易帳本及行情資料均只讀。"""

import json
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from . import database as db
from . import journal
from .commands import display
from .engine import CURRENCIES, amount
from .opening import Invalid, as_of, decimal_text, require
from .quotes import ERRORS, load_market
from .valuation import VERSION, period, value


def calculate(ledger, markets, *, reserves=None):
    return calculate_with_records(ledger, markets, reserves=reserves)[0]


def calculate_with_records(ledger, markets, *, reserves=None):
    """交易明細和估值共用同一份唯讀帳本，不另查可能已修正的版本。"""
    require(markets, "缺少估值批次")
    with ledger.open() as conn:
        n = db.latest(conn)
        require(n, "請先確認期初版本")
        start = conn.execute("SELECT as_of FROM opening_sets WHERE revision=?", (n,)).fetchone()[0]
        lots = db.read_lots(conn, n)
        records = journal.read(conn, ledger.catalog)
        active = journal.active(records)
        entries = [r.entry for r in active]
        current = [r for r in active if r.entry.day <= markets[-1].day]
        uid = conn.execute("SELECT uuid FROM book").fetchone()[0]
    results = [
        value(
            start, lots, entries, ledger.catalog, m, reserves=reserves if m is markets[-1] else None
        )
        for m in markets
    ]
    result = results[-1]
    result.update(
        期初版本=n,
        帳本識別=uid,
        帳本模式=ledger.mode,
        期初基準日=start,
        有效交易版本=[r.id for r in current],
    )
    if len(results) > 1:
        result["期間績效"] = period(results, entries)
        result["績效批次"] = [m.batch for m in markets]
    return result, current


def encode(n):
    if isinstance(n, Decimal):
        return format(n, "f")
    raise TypeError("衍生數值格式錯誤")


def save(ledger, result):
    """另庫保存，避免把可重建的衍生結果寫回帳本。從不以快照代替重播。"""
    path = ledger.private("valuations.sqlite3")
    with ledger.open() as conn:
        uid = conn.execute("SELECT uuid FROM book").fetchone()[0]
        require((uid, ledger.mode) == (result["帳本識別"], result["帳本模式"]), "快照帳本不符")
    payload = json.dumps(
        result, default=encode, sort_keys=True, ensure_ascii=False, allow_nan=False
    )
    if path.exists():
        db.check_file(path)
    new = not path.exists()
    manager = db.fresh(path) if new else closing(db.connect(path, write=True))
    with manager as cache, db.transaction(cache, write=True):
        if new:
            cache.execute("PRAGMA application_id=1095325267")
            cache.execute("""CREATE TABLE daily_snapshots(
                book TEXT,day TEXT,revision INTEGER,batch TEXT,formula TEXT,
                recorded_at TEXT,details TEXT,PRIMARY KEY(book,day,revision))""")
        require(
            cache.execute("PRAGMA application_id").fetchone() == (1095325267,)
            and cache.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            "估值快照庫異常",
        )
        day = result["日期"]
        prior = cache.execute(
            """SELECT revision,details FROM daily_snapshots
             WHERE book=? AND day=? ORDER BY revision DESC LIMIT 1""",
            (uid, day),
        ).fetchone()
        if prior and prior[1] == payload:
            return prior[0]
        revision = prior[0] + 1 if prior else 1
        cache.execute(
            "INSERT INTO daily_snapshots VALUES(?,?,?,?,?,?,?)",
            (uid, day, revision, result["行情批次"], VERSION, db.now(), payload),
        )
    return revision


def show(result):
    print("本機私人估值，請勿分享。金額以各標的原幣計，台幣欄位另標。")
    print("估值日", result["日期"], "行情批次", result["行情批次"])

    def render(k, v):
        if v is None:
            return "未核准或資料不足"
        if isinstance(v, Decimal):
            return display(v) + ("%" if "報酬率" in k else "")
        return str(v)

    def fields(data):
        print(
            "　".join(
                k + " " + render(k, v)
                for k, v in data.items()
                if k not in ("原始檔", "限制原因") and not isinstance(v, dict)
            )
        )

    fields({k: result[k] for k in ("匯率日", "匯率來源", "匯率等級", "匯率說明", "每美元新台幣")})
    for code, row in result["持股"].items():
        print(code)
        fields(
            row
            | {
                "剩餘成本報酬率": "不適用"
                if row["成本報酬狀態"] == "不適用"
                else row["剩餘成本報酬率"]
            }
        )
        if row["限制原因"]:
            print("限制", "、".join(row["限制原因"]))

    def weights(items):
        print("　".join(k + " " + render("報酬率", v) for k, v in items.items()))

    for c, group in result["原幣彙總"].items():
        print(c)
        fields(group)
        print("幣別內配置")
        weights(group["原幣內比例"])
    print("持股台幣歸因，未含現金部位匯差")
    fields(result["持股台幣歸因"])
    fields(
        {
            k: result[k]
            for k in (
                "台幣損益完整性",
                "持股台幣含息損益",
                "估值完整性",
                "台幣資產總額",
                "台幣已知項目小計",
                "原幣損益完整性",
            )
        }
    )
    if result["估值缺口"]:
        print("估值缺口", "、".join(result["估值缺口"]))
    for name, items in result["資產配置百分比"].items():
        print(name + "配置（全組合）")
        weights(items)
    if "期間績效" in result:
        fields(result["期間績效"])
        if result["期間績效"]["限制原因"]:
            print(result["期間績效"]["限制原因"])
    else:
        print("未指定期初行情批次，無期間績效。")


def inputs(project, args, *, allow_save=False):
    options = list(args)
    params = {}
    flags = set()
    earlier = []
    while options:
        k = options.pop(0)
        if (k == "--reserve" or (k == "--save" and allow_save)) and k not in flags:
            flags.add(k)
        elif k == "--start" and len(options) >= 2:
            earlier.append((options.pop(0), options.pop(0)))
        else:
            require(
                k in ("--date", "--run", "--data-dir") and options and k not in params,
                "估值參數不符",
            )
            params[k] = options.pop(0)
    require("--date" in params and "--run" in params, "須提供估值日及行情批次")
    pairs = earlier + [(params["--date"], params["--run"])]
    dates = [as_of(day) for day, _ in pairs]
    require(all(dates) and dates == sorted(set(dates)), "期間日期必須嚴格遞增")
    root = Path(params.get("--data-dir", project / "data")).resolve()
    require(not root.is_relative_to(project / "data" / "portfolio"), "行情與帳本目錄須分開")
    try:
        markets = [load_market(root, batch, day) for day, batch in pairs]
    except ERRORS:
        raise Invalid("無法核對本機行情批次、日期或品質證據") from None
    reserved = {}
    if "--reserve" in flags:
        for currency in CURRENCIES:
            reserved[currency] = amount(
                decimal_text(input(currency + " 當日預留金額，未知留空　").strip())
            )
    return markets, reserved, flags


def run(ledger, project, args):
    markets, reserved, flags = inputs(project, args, allow_save=True)
    result = calculate(ledger, markets, reserves=reserved)
    if "--save" in flags:
        print("已保存私人估值快照，版本", save(ledger, result))
    show(result)
