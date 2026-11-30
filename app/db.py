"""SQLite 存档层：建表、连接与初始化。"""
from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path


def _db_path() -> Path:
    return Path(os.environ.get("APP_DB_PATH", "/data/agri.db"))


def _utcnow() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


SCHEMA = """
PRAGMA foreign_keys = ON;

-- 每次 CSV 上传批次
CREATE TABLE IF NOT EXISTS uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('accepted', 'rejected')),
    row_count INTEGER NOT NULL DEFAULT 0,
    message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

-- 地块 + 季 的修订记录（每次更正保留一行历史）
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plot_id TEXT NOT NULL,
    season INTEGER NOT NULL CHECK (season >= 1),
    revision INTEGER NOT NULL CHECK (revision >= 1),
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    crop_family TEXT NOT NULL,
    upload_id INTEGER NOT NULL REFERENCES uploads(id),
    created_at TEXT NOT NULL,
    UNIQUE (plot_id, season, revision)
);
CREATE INDEX IF NOT EXISTS idx_records_plot_season ON records(plot_id, season);

-- 作物族规则（仅保留现行版）
CREATE TABLE IF NOT EXISTS rules (
    crop_family TEXT PRIMARY KEY,
    max_consecutive INTEGER NOT NULL CHECK (max_consecutive >= 1),
    max_fallow INTEGER NOT NULL CHECK (max_fallow >= 1),
    updated_at TEXT NOT NULL
);

-- 规则变更流水（旧规则可查）
CREATE TABLE IF NOT EXISTS rule_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    crop_family TEXT NOT NULL,
    old_max_consecutive INTEGER,
    old_max_fallow INTEGER,
    new_max_consecutive INTEGER NOT NULL,
    new_max_fallow INTEGER NOT NULL,
    changed_at TEXT NOT NULL
);

-- 每块地每轮分析的结论版本（旧结论永久保留）
CREATE TABLE IF NOT EXISTS conclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    plot_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'has_issues')),
    findings_json TEXT NOT NULL,
    record_hash TEXT NOT NULL,
    rule_hash TEXT NOT NULL,
    is_current INTEGER NOT NULL DEFAULT 1,
    confirmed INTEGER NOT NULL DEFAULT 0,
    confirmed_at TEXT,
    confirm_attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    UNIQUE (plot_id, version)
);
CREATE INDEX IF NOT EXISTS idx_conclusions_plot ON conclusions(plot_id, is_current);

-- 规则快照：按规则指纹去重，同一套规则全库只留一份，供历史结论对照复用
CREATE TABLE IF NOT EXISTS rule_snapshots (
    rule_hash TEXT PRIMARY KEY,
    rules_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- 结论依据存档：结论生成时所用的规则快照与季报修订（引用 records 主键，
-- 复用已有季报修订行，不复制数据）。早期只有指纹、没有本行的结论仍可查原判定，
-- 但对照重判时提示“缺依据”。
CREATE TABLE IF NOT EXISTS conclusion_basis (
    conclusion_id INTEGER PRIMARY KEY REFERENCES conclusions(id),
    rule_hash TEXT NOT NULL,
    record_snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def get_connection() -> sqlite3.Connection:
    db_path = _db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def transaction():
    conn = get_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with transaction() as conn:
        conn.executescript(SCHEMA)


def utcnow() -> str:
    return _utcnow()
