"""每個來源各自儲存，提供方便查詢的 SQL 檢視表。"""

import json
import sqlite3


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.executescript("""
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

    def save(self, kind, code, source, items):
        with self.db:
            self.db.executemany(
                "INSERT OR REPLACE INTO observations VALUES(?,?,?,?,?)",
                [
                    (kind, code, source, d, json.dumps(item, ensure_ascii=False, allow_nan=False))
                    for d, item in items.items()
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
