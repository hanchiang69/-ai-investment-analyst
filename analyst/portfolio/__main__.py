"""繁體中文本機介面。不經命令列參數傳遞持股、帳號、成本或原因。"""

import csv
import sqlite3
import sys
from pathlib import Path

from .database import Ledger, check_file, latest
from .opening import HEADER, Invalid, as_of, basis, read_csv, require
from .presentation import number
from .schema import VERSION

PROJECT = Path(__file__).resolve().parents[2]
HELP = """本機期初及交易管理（不連網）
python -m analyst.portfolio 操作 --real 或 --simulation
  create      建立空白獨立帳本
  template    建立私人 opening.csv 空白範本
  init        手動輸入完整初始庫存，可一次貼上多行
  import      由私人 opening.csv 匯入完整初始庫存
  revise      以完整新版本修正，另加 --csv 可由私人範本讀取
  check       檢查資料庫及版本，不列私人明細
  view        在本機顯示私人期初明細，可另加 --revision 版號
  history     在本機顯示私人版本歷程與修正原因
  post        登錄事件，另加 --csv 可批次匯入
  event-template 建立私人交易 CSV 空白範本
  journal     在本機查看私人交易編號及版本歷程
  correct     依有效編號修正，輸入整筆替代事件
  cancel      依有效編號撤銷
  balances    私人原幣重播，可另加 --date YYYY-MM-DD
  value       私人估值 --date 日期 --run 批次 [--data-dir 行情目錄]
              可加 --start 起日 起始批次、--reserve 輸入預留、--save 存衍生快照
              加 --fees 顯示原幣預估賣出費用與損益，不入帳
  export      匯出私人資產報告，參數同 value，不能加 --save
  verify-export  核對同模式的報告，後接匯出批號，不讀帳本
  backup      建立本機備份
  restore     由同模式備份還原至不存在的帳本
  migrate     升級舊版持股帳本，升級前自動備份
請勿分享私人輸入畫面、帳本、範本、備份或 view 輸出。"""


def manual():
    print("請逐行填入或貼上「代號／股數／每股平均成本／幣別／取得方式」，空行結束。")
    print("可另加批號、歷史匯率、手續費、交易稅。成本可填未知，確認為零請填 0。")
    while True:
        line = input().strip()
        if not line:
            break
        yield line.removeprefix("- ").removesuffix("。").replace("／", ",").replace("，", ",")


def load(ledger, action, from_csv):
    previous = 0
    if action == "revise":
        previous, _, prior = ledger.read()
        print("修正將以完整清單建立新版，請包含所有仍須保留的期初批次。")
    elif ledger.path.exists():
        with ledger.open() as db:
            require(not latest(db), "已建立初始庫存，請改用修正")
    day = as_of(input("期初基準日（YYYY-MM-DD 或未知）　").strip())
    if from_csv:
        path = ledger.private("opening.csv")
        check_file(path)
        with path.open(encoding="utf-8-sig", newline="") as f:
            items = read_csv(f, catalog=ledger.catalog)
    else:
        items = read_csv(list(manual()), header=False, catalog=ledger.catalog)
    method = "CSV" if from_csv else "手動"
    if previous:
        removed = {(x.code, x.lot) for x in prior} - {(x.code, x.lot) for x in items}
        if removed:
            require(
                input("新版缺少舊版部分代號或批號，確定移除請輸入「確認移除」　") == "確認移除",
                "取消修正",
            )
        reason = input("修正原因（只存於本機）　")
        require(input("確認完整清單請輸入「修正」　") == "修正", "取消修正")
        ledger.revise(items, day, previous=previous, reason=reason, method=method)
    else:
        require(input("確認建立請輸入「建立」　") == "建立", "取消建立")
        if not ledger.path.exists():
            ledger.create()
        ledger.initialize(items, day, method=method)
    print("期初版本已保存，可使用 view 在私人環境核對。")


def view(ledger, revision):
    n, day, items = ledger.read(revision)
    print("私人期初明細，請勿分享。版本", n, "基準日", day or "未知")
    totals = basis(items)
    print("零成本的成本報酬率為 N/A。成本未知或不完整時不推算整檔成本。")
    print("代號 名稱 市場 股數 平均成本 幣別 取得方式 批號 歷史匯率 手續費 交易稅 整檔成本狀態")
    for x in items:
        asset = ledger.catalog[x.code]
        print(
            x.code,
            asset.name,
            asset.exchange,
            number(x.quantity, x.currency, "股數"),
            number(x.avg_cost, x.currency, "平均成本"),
            x.currency,
            x.source,
            x.lot or "—",
            x.fx or "未知",
            number(x.fee, x.currency),
            number(x.tax, x.currency),
            totals[x.code].status,
        )


def dispatch(args):
    require(
        len(args) >= 2 and args[1] in ("--real", "--simulation"),
        "須明確選擇 --real 真實或 --simulation 模擬",
    )
    action, mode, *options = args
    ledger = Ledger(PROJECT, mode[2:])
    print("真實帳本" if mode == "--real" else "模擬帳本")
    if action in ("export", "verify-export"):
        from .exports import run as export

        return export(ledger, PROJECT, action, options)
    if action == "value":
        from .pricing import run as pricing

        return pricing(ledger, PROJECT, options)
    if action in ("post", "event-template", "correct", "cancel", "journal", "balances"):
        from .commands import run

        return run(ledger, action, options)
    if action == "view" and len(options) == 2 and options[0] == "--revision":
        return view(ledger, int(options[1]))
    require(not options or (action == "revise" and options == ["--csv"]), "參數不符")
    if action == "create":
        ledger.create()
        print("空白帳本已建立，尚未設定期初資料。")
    elif action == "template":
        path = ledger.private("opening.csv")
        ledger.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8-sig", newline="") as f:
            csv.writer(f).writerow(HEADER)
        print("已在帳本目錄建立 opening.csv，請用純文字編輯器填寫。")
    elif action in ("init", "import", "revise"):
        load(ledger, action, action == "import" or bool(options))
    elif action == "check":
        with ledger.open() as db:
            print("完整性及版本檢查通過，資料庫版本", VERSION, "期初版本", latest(db))
    elif action == "view":
        view(ledger, None)
    elif action == "history":
        print("私人期初紀錄，請勿分享。版本 基準日 建檔方式 操作 原因 紀錄時間（UTC）")
        for n, day, method, operation, reason, stamp in ledger.history():
            print(n, day or "未知", method, operation, reason, stamp)
    elif action == "backup":
        print("已備份至同一目錄", ledger.backup())
    elif action == "restore":
        ledger.restore(input("請輸入同目錄的備份檔名　").strip())
        print("還原完成，請執行 check。舊版帳本請先執行 migrate。")
    elif action == "migrate":
        backup = ledger.migrate()
        print("遷移完成，升級前備份 " + backup if backup else "已是最新資料庫版本。")
    else:
        raise Invalid("未知操作，請使用 --help")


def main(args):
    if args in ([], ["--help"], ["-h"]):
        print(HELP)
        return 0
    try:
        dispatch(args)
        return 0
    except Invalid as exc:
        print("操作未完成，" + str(exc) + "。")
    except FileExistsError:
        print("檔案已存在，不可覆蓋。")
    except (EOFError, KeyboardInterrupt):
        print("輸入中斷，請先核對帳本。")
    except (ValueError, OSError, sqlite3.Error, csv.Error, TypeError, OverflowError):
        print("操作未完成，請檢查私人目錄、UTF-8 格式、資料庫版本及完整性。")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
