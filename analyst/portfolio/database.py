"""單一模式的本機 SQLite 帳本，無行情寫入權限或網路操作。"""

import re
import sqlite3
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import cache
from pathlib import Path

from . import journal
from .opening import CATALOG, Invalid, Lot, as_of, prepare, require
from .schema import APP_ID, MIGRATIONS, VERSION


def now():
    return datetime.now(timezone.utc).isoformat()


def connect(path, *, write=False):
    mode = "rw" if write else "ro"
    db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, isolation_level=None)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA recursive_triggers=ON")
    if not write:
        db.execute("PRAGMA query_only=ON")
    return db


@contextmanager
def transaction(db, *, write=False):
    db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise


def upgrade(db, old, target):
    for n in range(old + 1, target + 1):
        for sql in MIGRATIONS[n - 1]:
            db.execute(sql)
        db.execute("INSERT INTO migrations VALUES (?,?)", (n, now()))
        db.execute(f"PRAGMA user_version={n}")


def structure(db):
    return db.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()


@cache
def expected(version):
    with closing(sqlite3.connect(":memory:")) as db:
        upgrade(db, 0, version)
        return structure(db)


def read_lots(db, revision):
    return tuple(
        Lot(*r)
        for r in db.execute(
            """SELECT code,quantity,avg_cost,currency,source,lot,fx,fee,tax
        FROM opening_lots WHERE revision=? ORDER BY code,lot""",
            (revision,),
        )
    )


def latest(db):
    return db.execute("SELECT coalesce(max(revision),0) FROM opening_sets").fetchone()[0]


def check_file(path):
    require(path.resolve() == path and not path.is_symlink(), "不接受轉址檔案")
    require(path.is_file() and path.stat().st_nlink == 1, "找不到獨立的帳本或備份檔")


@contextmanager
def fresh(path):
    require(path.resolve() == path and not path.is_symlink(), "不接受轉址檔案")
    # 主檔不存在時，不能把舊帳本的日誌接到新檔或還原副本。
    for suffix in ("-wal", "-shm", "-journal"):
        side = path.with_name(path.name + suffix)
        require(
            not side.exists() and not side.is_symlink(), "偵測到舊資料庫附屬檔，請先保留現場並檢查"
        )
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        raise Invalid("檔案已存在，不可覆蓋") from None
    try:
        with closing(connect(path, write=True)) as db:
            yield db
    except BaseException:
        path.unlink(missing_ok=True)
        raise


class Ledger:
    def __init__(self, project, mode, *, catalog=CATALOG):
        require(mode in ("real", "simulation"), "請明確指定帳本模式")
        self.mode = mode
        self.catalog = catalog
        self.directory = Path(project).resolve() / "data" / "portfolio" / mode
        self.path = self.directory / "portfolio.sqlite3"

    def private(self, name):
        require(Path(name).name == name and name not in ("", ".", ".."), "檔名不符")
        path = self.directory / name
        require(path.resolve() == path and not path.is_symlink(), "私人目錄或檔案不可轉址")
        return path

    def create(self):
        path = self.private(self.path.name)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with fresh(path) as db, transaction(db, write=True):
            db.execute(f"PRAGMA application_id={APP_ID}")
            upgrade(db, 0, VERSION)
            db.execute("INSERT INTO book VALUES (1,?,?,?)", (uuid.uuid4().hex, self.mode, now()))
            self.validate(db)

    def validate(self, db, *, allow_old=False):
        app = db.execute("PRAGMA application_id").fetchone()[0]
        version = db.execute("PRAGMA user_version").fetchone()[0]
        require(app == APP_ID, "非持股帳本，拒絕開啟或遷移")
        require(1 <= version <= VERSION, "不支援的資料庫版本")
        require(allow_old or version == VERSION, "請先備份並執行遷移")
        require(structure(db) == expected(version), "帳本結構不符")
        require(
            db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            and not db.execute("PRAGMA foreign_key_check").fetchone(),
            "帳本完整性異常",
        )
        require(db.execute("SELECT mode FROM book").fetchall() == [(self.mode,)], "帳本模式不符")
        require(
            db.execute("SELECT version FROM migrations ORDER BY version").fetchall()
            == [(n,) for n in range(1, version + 1)],
            "遷移紀錄不完整",
        )
        for code, name, exchange, currency, kind in db.execute("SELECT * FROM instruments"):
            a = self.catalog.get(code)
            require(
                a and (name, exchange, currency, kind) == (a.name, a.exchange, a.currency, a.kind),
                "標的屬性不符",
            )
        logs = db.execute("""SELECT old_version,new_version,operation,recorded_at FROM audit_log
                          WHERE object_type='期初' AND object_id='opening' ORDER BY id""").fetchall()
        revisions = db.execute(
            "SELECT revision,as_of,created_at FROM opening_sets ORDER BY revision"
        ).fetchall()
        require(len(logs) == len(revisions), "期初稽核筆數不符")
        for i, (n, day, stamp) in enumerate(revisions, 1):
            require(
                n == i
                and day == as_of(day)
                and logs[i - 1] == (n - 1 or None, n, "修正" if n > 1 else "建立", stamp),
                "期初版本或稽核紀錄不符",
            )
            lots = read_lots(db, n)
            require(prepare(lots, self.catalog) == lots, "期初資料格式不符")
        if version >= 3:
            if revisions:
                journal.reconstruct(db, self.catalog, day, lots)
            else:
                require(not journal.read(db, self.catalog), "交易缺少期初版本")
        return version

    @contextmanager
    def open(self, *, write=False, allow_old=False):
        check_file(self.path)
        with closing(connect(self.path, write=write)) as db, transaction(db, write=write):
            self.validate(db, allow_old=allow_old)
            yield db

    def read(self, revision=None):
        with self.open() as db:
            n = latest(db) if revision is None else revision
            row = db.execute("SELECT as_of FROM opening_sets WHERE revision=?", (n,)).fetchone()
            require(row is not None, "無此期初版本")
            return n, row[0], read_lots(db, n)

    def history(self):
        with self.open() as db:
            return db.execute(
                """SELECT s.revision,s.as_of,s.input_method,a.operation,a.reason,a.recorded_at
                   FROM opening_sets s JOIN audit_log a ON a.new_version=s.revision
                   WHERE a.object_type='期初' AND a.object_id='opening' ORDER BY s.revision"""
            ).fetchall()

    def initialize(self, rows, day, *, method="手動"):
        return self._save(rows, day, 0, "初始庫存", method)

    def revise(self, rows, day, *, previous, reason, method="手動"):
        require(type(previous) is int and previous > 0, "請提供原版本號")
        require(
            isinstance(reason, str) and reason.isprintable() and 1 <= len(reason.strip()) <= 200,
            "須填寫一至兩百字可顯示的修正原因",
        )
        return self._save(rows, day, previous, reason.strip(), method)

    def _save(self, rows, day, previous, reason, method):
        items = prepare(rows, self.catalog)
        day = as_of(day)
        require(method in ("手動", "CSV"), "建檔方式錯誤")
        with self.open(write=True) as db:
            require(latest(db) == previous, "已初始化或版本已變動，請先查核目前版本")
            require(
                not db.execute("SELECT 1 FROM daily_snapshots LIMIT 1").fetchone(),
                "已有快照，尚未支援快照重建，拒絕變更",
            )
            if previous:
                prior_day = db.execute(
                    "SELECT as_of FROM opening_sets WHERE revision=?", (previous,)
                ).fetchone()[0]
                require(
                    (prior_day, read_lots(db, previous)) != (day, items), "內容未變，不重複建立版本"
                )
            n = previous + 1
            stamp = now()
            db.execute("INSERT INTO opening_sets VALUES (?,?,?,?)", (n, day, method, stamp))
            for x in items:
                a = self.catalog[x.code]
                db.execute(
                    "INSERT OR IGNORE INTO instruments VALUES (?,?,?,?,?)",
                    (a.code, a.name, a.exchange, a.currency, a.kind),
                )
                db.execute(
                    "INSERT INTO opening_lots VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        n,
                        x.code,
                        x.quantity,
                        x.avg_cost,
                        x.currency,
                        x.source,
                        x.lot,
                        x.fx,
                        x.fee,
                        x.tax,
                    ),
                )
            db.execute(
                """INSERT INTO audit_log(object_type,object_id,operation,old_version,new_version,reason,recorded_at)
                        VALUES ('期初','opening',?,?,?,?,?)""",
                ("修正" if previous else "建立", previous or None, n, reason, stamp),
            )
            self.validate(db)
            return n

    def journal(self):
        with self.open() as db:
            return journal.read(db, self.catalog)

    def balances(self, until=None):
        with self.open() as db:
            n = latest(db)
            require(n, "請先建立期初版本")
            day = db.execute("SELECT as_of FROM opening_sets WHERE revision=?", (n,)).fetchone()[0]
            return journal.reconstruct(db, self.catalog, day, read_lots(db, n), until=until)

    def post(self, entry):
        return self.post_many([entry])[0]

    def post_many(self, entries, *, source="手動"):
        return self._change(entries, source=source)

    def correct(self, target, entry, *, reason):
        require(type(target) is int, "請指定交易版本編號")
        return self._change([entry], target=target, reason=reason)[0]

    def cancel(self, target, *, reason):
        return self._change([None], target=target, reason=reason, cancel=True)[0]

    def _change(self, entries, **options):
        with self.open(write=True) as db:
            revision = latest(db)
            require(revision, "請先建立期初版本")
            require(
                not db.execute("SELECT 1 FROM daily_snapshots LIMIT 1").fetchone(),
                "已有快照，不可變更交易",
            )
            keys = [
                journal.append(db, self.catalog, revision, entry, now(), **options)
                for entry in entries
            ]
            require(keys, "沒有交易可登錄")
            # 證據、分錄與剩餘有效事件完整重播。任何錯誤皆回滾整批。
            self.validate(db)
            return keys

    def backup(self):
        name = "backup-" + uuid.uuid4().hex + ".sqlite3"
        check_file(self.path)
        with closing(connect(self.path)) as src, fresh(self.private(name)) as dst:
            self.validate(src, allow_old=True)
            src.backup(dst)
            self.validate(dst, allow_old=True)
        return name

    def restore(self, name):
        require(re.fullmatch(r"backup-[0-9a-f]{32}\.sqlite3", name), "備份檔名不符")
        path = self.private(name)
        check_file(path)
        with closing(connect(path)) as src:
            self.validate(src, allow_old=True)
            with fresh(self.private(self.path.name)) as dst:
                src.backup(dst)
                self.validate(dst, allow_old=True)

    def migrate(self):
        with self.open(write=True, allow_old=True) as db:
            old = db.execute("PRAGMA user_version").fetchone()[0]
            if old == VERSION:
                return None
            require(
                not db.execute("SELECT 1 FROM events LIMIT 1").fetchone()
                and not db.execute("SELECT 1 FROM daily_snapshots LIMIT 1").fetchone(),
                "舊版預留表已有非預期資料，拒絕升級",
            )
            backup = self.backup()
            upgrade(db, old, VERSION)
            self.validate(db)
            return backup
