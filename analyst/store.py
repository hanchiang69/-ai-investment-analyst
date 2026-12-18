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
