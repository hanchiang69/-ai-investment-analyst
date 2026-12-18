"""從既有的完整美股獨立驗收原始回應重建分級，不連網、不載入 .env。"""

import json
import sys
from datetime import date
from pathlib import Path

from .model import ASSETS, FIELDS, Problem, calendar
from .report import quality_report
from .sources import yahoo_rows
from .store import save_conflicts
from .twelve import decode
from .us import TD, YF
from .verify import TARGET, check, raw_bytes, verify_us


def review(root):
    for path in sorted((root / "us-checks").glob("*/品質報告.json"), reverse=True):
        report = json.loads(path.read_bytes())
        if {s["指定日"] for s in report["標的"]} == {TARGET}:
            break
    else:
        raise Problem("找不到指定日的美股獨立驗收報告")
    check(report["資料類型"] == "實際來源查詢" and len(report["標的"]) == 2, "僅接受實際美股報告")
    return rebuild(root, report)


def rebuild(root, report):
    verify_us(report, set())
    days = sorted(calendar(False, date.fromisoformat(TARGET)))[-250:]
    assets = {a.code: a for a in ASSETS if not a.tw}
    for s in report["標的"]:
        asset = assets[s["代號"]]
        check(s["交易所"] == asset.exchange and s["來源"] == TD, "市場或選用來源不符")
        daily = s["美股交叉驗證"]["逐日"]
        for source in (TD, YF):
            q = s["來源查詢"][source]
            check(
                not any(q[k] for k in ("錯誤", "重複日期", "越界日期", "缺漏或異常日期")),
                "離線建檔僅接受兩來源各有完整 250 日的獨立報告",
            )
            name = daily[days[0]][source]["原始檔"]
            obj = json.loads(raw_bytes(root, name))
            rows = (
                decode(asset, obj, {})
                if source == TD
                else yahoo_rows(asset, obj["chart"]["result"][0], {})
            )
            check(sorted(d for d, _, _ in rows) == days, "原始回應日期不符")
            for d, values, flags in rows:
                item = daily[d][source]
                check(
                    item["原始檔"] == name
                    and all(item[k] == values[k] for k in FIELDS)
                    and item.get("當日分割", False) == flags.get("當日分割", False),
                    "逐日數值與原始回應不符",
                )
        s["預期交易日"] = days
    lines, _ = quality_report(report, {"日K": [], "法人": []})
    save_conflicts(root / "quality.sqlite3", report["衝突紀錄"])
    print("\n".join(lines))
    print("離線重播完成，原報告及行情庫均未更動。")
    return 0 if report["嚴格驗收"] == "通過" else 2


if __name__ == "__main__":
    try:
        sys.exit(review(Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data")))
    except Exception:
        sys.exit("無法重播，請確認有完整美股獨立報告、原始檔雜湊及正確的資料目錄。")
