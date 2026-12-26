"""固定輸出至同模式私人目錄。整批回讀核對成功後才公布，不接觸行情服務。"""

import csv
import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from contextlib import closing
from pathlib import Path

from . import database as db
from . import fee_report, valuation
from .opening import Invalid, require
from .pricing import inputs
from .statements import COLUMNS, MODES, build, columns_for, markdown

JSON = "資產報告.json"
SQL = "資產報告.sqlite3"
MD = "資產報告.md"
MANIFEST = "檔案檢查碼.json"
FILES = (JSON, SQL, MD, *(name + ".csv" for name in COLUMNS))
APP_ID = 0x41495250
BATCH = re.compile(r"[0-9]{8}T[0-9]{6}_[0-9a-f]{12}")
DECIMAL = re.compile(r"-?[0-9]+(?:[.][0-9]+)?")


def private_root(ledger):
    folder = ledger.directory
    require(
        not any(
            part.lower().startswith(("onedrive", "dropbox", "google drive", "iclouddrive"))
            for part in folder.parts
        ),
        "請使用不會同步的本機私人目錄",
    )
    if os.name == "nt":
        import ctypes

        require(
            len(folder.drive) == 2
            and ctypes.windll.kernel32.GetDriveTypeW(folder.anchor) in (2, 3),
            "請使用本機磁碟",
        )
    return ledger.private("exports")


def digest(path):
    db.check_file(path)
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def csv_value(v):
    if v is None:
        return ""
    # 數值維持可加總，可能被試算表當成公式的文字加單引號。
    if not DECIMAL.fullmatch(v) and (
        v.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
        or v.startswith(("\t", "\r", "\n"))
    ):
        return "'" + v
    return v


def lines(name, rows, columns=COLUMNS):
    yield list(columns[name])
    for row in rows:
        yield [csv_value(row[k]) for k in columns[name]]


def schema(name, columns=COLUMNS):
    # SQL 名稱只能來自固定欄位表。文字保存十進位精度及前導零。
    spec = ",".join(f'"{k}" TEXT' for k in columns[name])
    return f'CREATE TABLE "{name}" ({spec})'


def read_json(path):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "報告或檢查碼有重複欄位")
        return result

    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def write_files(folder, tables):
    spec = columns_for(tables)
    with (folder / JSON).open("x", encoding="utf-8", newline="") as f:
        json.dump(tables, f, ensure_ascii=False, indent=2, allow_nan=False)
    with (folder / MD).open("x", encoding="utf-8-sig", newline="") as f:
        f.write(markdown(tables))
    with db.fresh(folder / SQL) as conn, db.transaction(conn, write=True):
        conn.execute(f"PRAGMA application_id={APP_ID}")
        for name, columns in spec.items():
            rows = tables[name]
            with (folder / (name + ".csv")).open("x", encoding="utf-8-sig", newline="") as f:
                csv.writer(f, quoting=csv.QUOTE_ALL).writerows(lines(name, rows, spec))
            conn.execute(schema(name, spec))
            bind = ",".join("?" for _ in columns)
            conn.executemany(
                f'INSERT INTO "{name}" VALUES ({bind})', ([row[k] for k in columns] for row in rows)
            )
    with (folder / MANIFEST).open("x", encoding="utf-8") as f:
        json.dump({name: digest(folder / name) for name in FILES}, f, ensure_ascii=False, indent=2)


def verify_files(folder, mode, expected=None):
    require(
        folder.is_dir() and folder.resolve() == folder and not folder.is_symlink(), "報告目錄不符"
    )
    require({p.name for p in folder.iterdir()} == {*FILES, MANIFEST}, "報告檔案清單不符")
    db.check_file(folder / MANIFEST)
    hashes = read_json(folder / MANIFEST)
    require(hashes == {name: digest(folder / name) for name in FILES}, "報告檔案完整性檢查失敗")
    tables = read_json(folder / JSON)
    require(isinstance(tables, dict) and set(tables) == set(COLUMNS), "報表清單不符")
    spec = columns_for(tables)
    if expected is not None:
        require(expected == tables, "報告與帳本重播結果不符")
    require(
        len(tables["組合總覽"]) == 1 and tables["組合總覽"][0]["帳本模式"] == MODES[mode],
        "報告版本或帳本模式不符",
    )
    with closing(db.connect(folder / SQL)) as conn:
        require(
            conn.execute("PRAGMA application_id").fetchone() == (APP_ID,)
            and conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            "報告資料庫異常",
        )
        require(
            set(conn.execute("SELECT type,name,sql FROM sqlite_master"))
            == {("table", name, schema(name, spec)) for name in spec},
            "報告資料庫結構異常",
        )
        for name, columns in spec.items():
            rows = tables[name]
            require(
                isinstance(rows, list)
                and all(
                    isinstance(row, dict)
                    and set(row) == set(columns)
                    and all(v is None or isinstance(v, str) for v in row.values())
                    for row in rows
                ),
                "報告欄位格式不符",
            )
            cursor = conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid')
            require(
                tuple(d[0] for d in cursor.description) == columns
                and cursor.fetchall() == [tuple(row[k] for k in columns) for row in rows],
                "SQLite 與 JSON 不符",
            )
            with (folder / (name + ".csv")).open(encoding="utf-8-sig", newline="") as f:
                require(
                    list(csv.reader(f, strict=True)) == list(lines(name, rows, spec)),
                    "CSV 與 JSON 不符",
                )
    require((folder / MD).read_bytes() == markdown(tables).encode("utf-8-sig"), "資產報告摘要不符")
    if tables["組合總覽"][0]["報告格式"] == fee_report.FORMAT:
        fee_report.verify(tables)
    return tables["組合總覽"][0]["估值版本"]


def export(ledger, markets, *, reserves=None, fee_config=None):
    parent = private_root(ledger)
    tables = build(ledger, markets, reserves=reserves, fee_config=fee_config)
    parent.mkdir(mode=0o700, exist_ok=True)
    stamp = tables["組合總覽"][0]["匯出時間"]
    batch = re.sub("[-:]", "", stamp[:19]) + "_" + uuid.uuid4().hex[:12]
    require(BATCH.fullmatch(batch), "批號格式不符")
    target = parent / batch
    with tempfile.TemporaryDirectory(dir=parent, prefix=".writing-") as temp:
        staging = Path(temp) / "report"
        staging.mkdir(mode=0o700)
        write_files(staging, tables)
        verify_files(staging, ledger.mode, tables)
        require(
            not target.exists() and not target.is_symlink() and private_root(ledger) == parent,
            "匯出位置異常或已存在",
        )
        staging.rename(target)
    return batch


def verify_export(ledger, batch):
    require(BATCH.fullmatch(batch), "請指定正確的報告批號")
    return verify_files(private_root(ledger) / batch, ledger.mode)


def run(ledger, project, action, options):
    try:
        if action == "verify-export":
            require(len(options) == 1, "請提供單一匯出批號")
            version = verify_export(ledger, options[0])
            print("本機報告檢查碼、SQLite、CSV、JSON 與摘要核對通過。未重讀私人帳本或重驗行情。")
            if version != valuation.VERSION:
                print("估值版本不同，請以新版重新匯出並核對公司行動，勿沿用舊報告的損益判定。")
            return
        markets, reserved, flags = inputs(project, options)
        config = fee_report.load(project, ledger.mode) if "--fees" in flags else None
        batch = export(ledger, markets, reserves=reserved, fee_config=config)
    except Invalid:
        raise
    except (
        KeyError,
        TypeError,
        ValueError,
        IndexError,
        ArithmeticError,
        RecursionError,
        AttributeError,
        sqlite3.Error,
        csv.Error,
        OSError,
    ):
        raise Invalid("匯出或核對未完成，請檢查本機空間、權限、檔案格式與完整性") from None
    print("資產報告已匯出，逐欄核對通過。請在本機查看完整性及用途限制，勿上傳。")
    print(f"私人目錄　data/portfolio/{ledger.mode}/exports/{batch}/")
