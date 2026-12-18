"""離線檢查既有下載，僅印出允許分享的欄位。"""

import hashlib
import json
import os
import re
from datetime import date

from .model import ASSETS, Problem, calendar
from .twelve import diagnostic


def diagnose(root, requested):
    secrets = (os.getenv("TWELVE_DATA_API_KEY", "").strip(), os.getenv("FINMIND_TOKEN", "").strip())
    for path in sorted((root / "runs").glob("*/品質報告.json"), reverse=True):
        report = json.loads(path.read_text(encoding="utf-8"))
        targets = {s["指定日"] for s in report["標的"] if s["代號"] in ("NVDA", "VOO")}
        if requested and requested.isoformat() not in targets:
            continue
        rows = []
        for record in report["查詢紀錄"]:
            found = re.fullmatch(
                r"Twelve Data (NVDA|VOO) (\d{4}-\d\d-\d\d) 至 (\d{4}-\d\d-\d\d)", record["查詢"]
            )
            if not found:
                continue
            code, start, end = found.groups()
            name = record["原始檔"]
            if not re.fullmatch(r"[a-f0-9]{64}\.raw", name):
                raise Problem("原始檔名稱異常")
            body = (root / "raw" / name).read_bytes()
            if hashlib.sha256(body).hexdigest() + ".raw" != name:
                raise Problem("原始回應雜湊不符")
            http = record.get("HTTP")
            info = {
                "標的": code,
                "查詢起日": start,
                "查詢迄日": end,
                "HTTP": http if type(http) is int and 100 <= http <= 599 else None,
            }
            if http == 200:
                asset = next(a for a in ASSETS if a.code == code)
                days = [d for d in calendar(False, date.fromisoformat(end)) if start <= d <= end]
                info.update(diagnostic(asset, json.loads(body), days, secrets))
            rows.append(info)
        if not rows:
            raise Problem("該次報告沒有 Twelve Data 回應紀錄")
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    raise Problem("找不到對應日期的完整行情報告")
