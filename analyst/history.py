"""依交易日曆核對 TWSE 月表。原始檔、資料列和月份必須相符才沿用。"""

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta
from itertools import groupby

from .model import FIELDS, Problem, defects
from .sources import twse_rows

MAX_AGE = timedelta(days=30)


def raw_object(directory, name):
    if not re.fullmatch(r"[0-9a-f]{64}\.raw", name):
        raise Problem("原始檔名稱異常")
    path = directory / name
    if path.is_symlink():
        raise Problem("原始檔不得使用符號連結")
    body = path.read_bytes()
    if hashlib.sha256(body).hexdigest() + ".raw" != name:
        raise Problem("原始檔雜湊不符")
    return json.loads(body)


def cached_month(directory, code, days, previous, now):
    if any(d not in previous or defects(previous[d]) for d in days):
        return False
    row = previous[days[0]]
    try:
        elapsed = now - datetime.fromisoformat(row["資料擷取時間"])
        name = row["原始檔"]
        if not timedelta(0) <= elapsed < MAX_AGE:
            return False
        ref = {k: row[k] for k in ("原始檔", "資料擷取時間")}
        decoded = twse_rows(code, days[-1], raw_object(directory, name), ref)
        return all(decoded.get(d) == previous[d] for d in days)
    except (OSError, ValueError, TypeError, KeyError, Problem):
        return False


def monthly(pipeline, asset, days, summary):
    stats = summary["月表核對"] = []
    db = pipeline.db
    code = asset.code
    result = {}
    for month, group in groupby(days, key=lambda d: d[:7]):
        dates = list(group)
        prior = db.load("核對", code, "TWSE", dates[0], dates[-1])
        reuse = (
            not pipeline.refresh
            and month not in (days[-1][:7], pipeline.recheck)
            and db.month_valid(code, month)
            and cached_month(pipeline.c.directory, code, dates, prior, pipeline.now)
        )
        if pipeline.update:
            pipeline.update.cache("TWSE", "月表", reuse)
        if reuse:
            rows = {d: prior[d] for d in dates}
        else:
            # 先取消沿用資格。失敗或不完整時保留舊證據，但不可當作本次核對。
            db.mark_month(code, month, False)
            fresh = pipeline.attempt(
                f"{code} 證交所 {month}", lambda: pipeline.c.twse(code, dates[-1]), {}
            )
            rows = {d: fresh[d] for d in dates if d in fresh}
            db.save("核對", code, "TWSE", rows)
        missing = [d for d in dates if d not in rows or defects(rows[d])]
        if not reuse and not missing:
            db.mark_month(code, month, True)
        if missing:
            pipeline.warn(code + " " + month, Problem(f"證交所月表缺漏或異常 {len(missing)} 日"))
        result.update(rows)
        stats.append(
            {
                "月份": month,
                "方式": "快取" if reuse else "查詢",
                "預期": len(dates),
                "有效": len(dates) - len(missing),
                "缺漏或異常": missing,
            }
        )
    logging.info(
        "%s 證交所月表 %d 個月，沿用 %d 個月",
        code,
        len(stats),
        sum(item["方式"] == "快取" for item in stats),
    )
    return result


def changes(code, source, previous, current):
    for d, row in current.items():
        if d not in previous:
            continue
        old = previous[d]
        for key in FIELDS:
            if old[key] != row[key]:
                yield {
                    "代號": code,
                    "來源": source,
                    "交易日期": d,
                    "欄位": key,
                    "原值": old[key],
                    "新值": row[key],
                    "原始檔一": old["原始檔"],
                    "原始檔二": row["原始檔"],
                    "原擷取時間": old["資料擷取時間"],
                    "新擷取時間": row["資料擷取時間"],
                }
