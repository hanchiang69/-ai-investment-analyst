"""每個來源各自儲存，提供方便查詢的 SQL 檢視表。"""

import json
import sqlite3

from .history import changes


class Store:
    def __init__(self, path):
        self.revisions = []
        self.db = sqlite3.connect(path)
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS ema_anchors(
          code TEXT,version TEXT,start TEXT NOT NULL,PRIMARY KEY(code,version));
        CREATE TABLE IF NOT EXISTS ema_windows(
          id INTEGER PRIMARY KEY,run TEXT,code TEXT,version TEXT,day TEXT,
          start TEXT,payload TEXT NOT NULL,checksum TEXT NOT NULL,audit TEXT NOT NULL,
          UNIQUE(code,version,run));
        CREATE TABLE IF NOT EXISTS indicators(
          run TEXT,code TEXT,day TEXT,name TEXT,payload TEXT NOT NULL,
          PRIMARY KEY(run,code,day,name));
        CREATE TABLE IF NOT EXISTS adjusted_bars(
          run TEXT,code TEXT,day TEXT,anchor TEXT,source TEXT,payload TEXT NOT NULL,
          PRIMARY KEY(run,code,day));
        CREATE TABLE IF NOT EXISTS corporate_actions(
          run TEXT,code TEXT,day TEXT,source TEXT,payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS twse_months(
          code TEXT, month TEXT, valid INTEGER NOT NULL, PRIMARY KEY(code,month));
        CREATE TABLE IF NOT EXISTS revisions(
          id INTEGER PRIMARY KEY, code TEXT, source TEXT, day TEXT, field TEXT, payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS observations(
          kind TEXT, code TEXT, source TEXT, day TEXT, payload TEXT NOT NULL,
          PRIMARY KEY(kind,code,source,day));
        CREATE VIEW IF NOT EXISTS bars AS
          SELECT code, source, day,
          json_extract(payload,'$.開盤價') AS open,
          json_extract(payload,'$.最高價') AS high,
          json_extract(payload,'$.最低價') AS low,
          json_extract(payload,'$.收盤價') AS close,
          json_extract(payload,'$.成交量') AS volume,
          json_extract(payload,'$.資料驗證狀態') AS status, payload
          FROM observations WHERE kind='K';
        CREATE VIEW IF NOT EXISTS institutions AS
          SELECT code, day, source, payload FROM observations WHERE kind='法人';
        CREATE VIEW IF NOT EXISTS fx AS
          SELECT code, day, source, payload FROM observations WHERE kind='匯率';
        """)

    def load(self, kind, code, source, start, end):
        rows = self.db.execute(
            "SELECT day,payload FROM observations WHERE kind=? AND code=? AND source=? AND day BETWEEN ? AND ? ORDER BY day",
            (kind, code, source, start, end),
        )
        return {d: json.loads(payload) for d, payload in rows}

    def month_valid(self, code, month):
        return self.db.execute(
            "SELECT valid FROM twse_months WHERE code=? AND month=?", (code, month)
        ).fetchone() == (1,)

    def mark_month(self, code, month, valid):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO twse_months VALUES(?,?,?)", (code, month, valid)
            )

    def save(self, kind, code, source, items):
        if not items:
            return
        with self.db:
            if kind in ("K", "核對"):
                prior = self.load(kind, code, source, min(items), max(items))
                for change in changes(code, source, prior, items):
                    cursor = self.db.execute(
                        "INSERT INTO revisions(code,source,day,field,payload) VALUES(?,?,?,?,?)",
                        (
                            code,
                            source,
                            change["交易日期"],
                            change["欄位"],
                            json.dumps(change, ensure_ascii=False),
                        ),
                    )
                    self.revisions.append({"修訂編號": cursor.lastrowid, **change})
            self.db.executemany(
                "INSERT INTO observations VALUES(?,?,?,?,?) ON CONFLICT(kind,code,source,day) DO UPDATE SET payload=excluded.payload WHERE observations.payload<>excluded.payload",
                [
                    (kind, code, source, d, json.dumps(item, ensure_ascii=False, allow_nan=False))
                    for d, item in items.items()
                ],
            )

    def save_derived(self, run, output):
        with self.db:
            self.db.executemany(
                "INSERT INTO adjusted_bars VALUES(?,?,?,?,?,?)",
                [
                    (
                        run,
                        r["股票代號"],
                        r["交易日期"],
                        r["基準日"],
                        r["基礎來源"],
                        json.dumps(r, ensure_ascii=False, allow_nan=False),
                    )
                    for r in output["調整日K"]
                ],
            )
            self.db.executemany(
                "INSERT INTO corporate_actions VALUES(?,?,?,?,?)",
                [
                    (
                        run,
                        r["股票代號"],
                        r["生效日"],
                        r["來源"],
                        json.dumps(r, ensure_ascii=False, allow_nan=False),
                    )
                    for r in output["公司行動"]
                ],
            )

    def save_indicators(self, run, rows, windows=()):
        from .recursive import digest

        with self.db:
            for batch, code, version, end, anchor, current, audit in windows:
                if anchor:
                    self.db.execute(
                        "INSERT OR IGNORE INTO ema_anchors VALUES(?,?,?)", (code, version, anchor)
                    )
                    if self.db.execute(
                        "SELECT start FROM ema_anchors WHERE code=? AND version=?", (code, version)
                    ).fetchone() != (anchor,):
                        raise sqlite3.IntegrityError("遞迴起算日與既有紀錄不符")
                self.db.execute(
                    "INSERT INTO ema_windows(run,code,version,day,start,payload,checksum,audit) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        batch,
                        code,
                        version,
                        end,
                        anchor,
                        json.dumps(current, ensure_ascii=False, allow_nan=False),
                        digest([current, audit]),
                        json.dumps(audit, ensure_ascii=False, allow_nan=False),
                    ),
                )
            self.db.executemany(
                "INSERT INTO indicators VALUES(?,?,?,?,?)",
                [
                    (
                        run,
                        r["股票代號"],
                        r["指定日"],
                        r["指標"],
                        json.dumps(r, ensure_ascii=False, allow_nan=False),
                    )
                    for r in rows
                ],
            )

    def discard(self, kind, code, source, d):
        with self.db:
            self.db.execute(
                "DELETE FROM observations WHERE kind=? AND code=? AND source=? AND day=?",
                (kind, code, source, d),
            )

    def close(self):
        self.db.close()


def save_conflicts(path, events):
    """獨立、只追加的衝突紀錄，讓美股獨立驗證不用開啟正式行情庫。"""
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS data_conflicts(
                  conflict_id TEXT, observed_at TEXT, code TEXT, day TEXT,
                  field TEXT, status TEXT, payload TEXT NOT NULL,
                  PRIMARY KEY(conflict_id, observed_at))
            """)
            for event in events:
                payload = json.dumps(event, ensure_ascii=False, sort_keys=True, allow_nan=False)
                key = event["衝突編號"], event["記錄時間"]
                existing = db.execute(
                    "SELECT payload FROM data_conflicts WHERE conflict_id=? AND observed_at=?", key
                ).fetchone()
                if existing:
                    if existing[0] != payload:
                        raise sqlite3.IntegrityError("同批衝突紀錄不一致，拒絕覆寫")
                    continue
                db.execute(
                    "INSERT INTO data_conflicts VALUES (?,?,?,?,?,?,?)",
                    (
                        *key,
                        event["代號"],
                        event["交易日期"],
                        event["欄位"],
                        event["處理狀態"],
                        payload,
                    ),
                )
    finally:
        db.close()
