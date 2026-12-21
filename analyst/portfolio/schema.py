"""獨立投資組合資料庫的版本化 DDL。每個項目用 execute 在同一交易內套用。"""

APP_ID = 0x41495046  # AIPF
V1 = (
    """CREATE TABLE book(
        id INTEGER PRIMARY KEY CHECK(id=1), uuid TEXT NOT NULL UNIQUE,
        mode TEXT NOT NULL CHECK(mode IN ('real','simulation')), created_at TEXT NOT NULL)""",
    """CREATE TABLE migrations(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)""",
    """CREATE TABLE instruments(
        code TEXT PRIMARY KEY NOT NULL, name TEXT NOT NULL, exchange TEXT NOT NULL,
        currency TEXT NOT NULL CHECK(currency IN ('TWD','USD')), kind TEXT NOT NULL,
        UNIQUE(code,currency))""",
    """CREATE TABLE opening_sets(
        revision INTEGER PRIMARY KEY CHECK(revision>0), as_of TEXT,
        input_method TEXT NOT NULL CHECK(input_method IN ('手動','CSV')), created_at TEXT NOT NULL)""",
    """CREATE TABLE opening_lots(
        revision INTEGER NOT NULL REFERENCES opening_sets, code TEXT NOT NULL,
        quantity TEXT NOT NULL CHECK(length(quantity)>0 AND quantity!='0'),
        avg_cost TEXT, currency TEXT NOT NULL, source TEXT NOT NULL, lot TEXT NOT NULL,
        fx TEXT, fee TEXT, tax TEXT, PRIMARY KEY(revision,code,lot),
        FOREIGN KEY(code,currency) REFERENCES instruments(code,currency))""",
    """CREATE TABLE audit_log(
        id INTEGER PRIMARY KEY, object_type TEXT NOT NULL, object_id TEXT NOT NULL,
        operation TEXT NOT NULL, old_version INTEGER, new_version INTEGER NOT NULL,
        reason TEXT NOT NULL CHECK(length(trim(reason))>0), recorded_at TEXT NOT NULL,
        UNIQUE(object_type,object_id,new_version))""",
    # 第二階段才開放寫入。修正鏈及來源鍵由全部事件共用。
    """CREATE TABLE events(
        id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE, day TEXT NOT NULL,
        sequence INTEGER NOT NULL, kind TEXT NOT NULL, code TEXT REFERENCES instruments,
        currency TEXT NOT NULL CHECK(currency IN ('TWD','USD')), source TEXT NOT NULL,
        acquisition TEXT, fx TEXT, replaces INTEGER UNIQUE REFERENCES events,
        operation TEXT NOT NULL CHECK(operation IN ('新增','修正','撤銷')), recorded_at TEXT NOT NULL,
        UNIQUE(day,sequence))""",
    """CREATE TABLE trades(event_id INTEGER PRIMARY KEY REFERENCES events,
        side TEXT NOT NULL CHECK(side IN ('買入','賣出')), quantity TEXT NOT NULL,
        unit_price TEXT NOT NULL, fee TEXT, tax TEXT)""",
    """CREATE TABLE dividends(event_id INTEGER PRIMARY KEY REFERENCES events,
        kind TEXT NOT NULL CHECK(kind IN ('現金股利','股票股利')),
        gross TEXT, tax TEXT, net TEXT, shares TEXT, assigned_cost TEXT, basis_rule TEXT)""",
    """CREATE TABLE actions(event_id INTEGER PRIMARY KEY REFERENCES events,
        kind TEXT NOT NULL CHECK(kind IN ('分割','反向分割','現金增資')),
        ratio_from TEXT, ratio_to TEXT, shares TEXT, paid TEXT, fee TEXT, basis_rule TEXT)""",
    """CREATE TABLE cash_movements(
        event_id INTEGER NOT NULL REFERENCES events, leg INTEGER NOT NULL,
        currency TEXT NOT NULL CHECK(currency IN ('TWD','USD')), amount TEXT,
        kind TEXT NOT NULL, external INTEGER NOT NULL CHECK(external IN (0,1)),
        PRIMARY KEY(event_id,leg))""",
    """CREATE TABLE reserves(event_id INTEGER PRIMARY KEY REFERENCES events,
        amount TEXT NOT NULL, purpose TEXT NOT NULL, released_by INTEGER REFERENCES events)""",
    """CREATE TABLE daily_snapshots(
        day TEXT NOT NULL, revision INTEGER NOT NULL, opening_revision INTEGER NOT NULL REFERENCES opening_sets,
        last_event INTEGER REFERENCES events, market_run TEXT NOT NULL, formula_version TEXT NOT NULL,
        quality TEXT NOT NULL, value_twd TEXT, details TEXT NOT NULL, created_at TEXT NOT NULL,
        PRIMARY KEY(day,revision))""",
)
V2 = (
    "CREATE INDEX opening_by_code ON opening_lots(code,revision)",
    "CREATE INDEX events_by_code ON events(code,day,sequence)",
    *(
        f"""CREATE TRIGGER lock_{table}_{op} BEFORE {op} ON {table}
        BEGIN SELECT RAISE(ABORT,'歷史資料不可覆寫'); END"""
        for table in (
            "book",
            "migrations",
            "instruments",
            "opening_sets",
            "opening_lots",
            "audit_log",
        )
        for op in ("UPDATE", "DELETE")
    ),
    """CREATE TRIGGER lock_finished_lots BEFORE INSERT ON opening_lots
       WHEN EXISTS(SELECT 1 FROM audit_log WHERE object_type='期初' AND new_version=NEW.revision)
       BEGIN SELECT RAISE(ABORT,'期初版本已封存'); END""",
)
# 既有 events.sequence 保留實體寫入順序，經濟事件順序由 event_inputs 保存。
V3 = (
    """CREATE TABLE event_inputs(
        event_id INTEGER PRIMARY KEY REFERENCES events,
        reference TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision>0),
        day_order INTEGER NOT NULL CHECK(day_order>0),
        opening_revision INTEGER NOT NULL REFERENCES opening_sets,
        rules TEXT NOT NULL, payload TEXT NOT NULL,
        UNIQUE(reference,revision))""",
    *(
        f"""CREATE TRIGGER lock_{table}_{op} BEFORE {op} ON {table}
        BEGIN SELECT RAISE(ABORT,'交易歷史不可覆寫'); END"""
        for table in (
            "events",
            "event_inputs",
            "trades",
            "dividends",
            "actions",
            "cash_movements",
            "reserves",
        )
        for op in ("UPDATE", "DELETE")
    ),
    *(
        f"""CREATE TRIGGER seal_{table} BEFORE INSERT ON {table}
        WHEN EXISTS(SELECT 1 FROM event_inputs WHERE event_id=NEW.event_id)
        BEGIN SELECT RAISE(ABORT,'交易明細已封存'); END"""
        for table in ("trades", "dividends", "actions", "cash_movements", "reserves")
    ),
)
MIGRATIONS = (V1, V2, V3)
VERSION = len(MIGRATIONS)
