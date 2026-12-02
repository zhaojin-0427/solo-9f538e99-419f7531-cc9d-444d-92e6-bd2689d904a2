"""SQLite 连接管理与建表。

裁决规则（与 matching.py 对应）：
- 一条路线由有序的控制站站号构成，允许同一站号重复出现（重过同站）。
- 指卡/备份读数各带编号、站号、发令后秒数；多余的读数可跳过不用。
- 按路线认定的每一次过站必须引用不同的读数，且时间严格递增。
- 每卡只能确认一次（verdict 中每卡至多一条 confirmed 记录）。
"""
import os
import sqlite3

from flask import Flask, current_app, g


SCHEMA = """
CREATE TABLE IF NOT EXISTS course_control (
    position INTEGER PRIMARY KEY,   -- 站次，从 1 开始
    station  TEXT NOT NULL          -- 站号（字符串，兼容数字/字母代码）
);

CREATE TABLE IF NOT EXISTS card (
    card_no      TEXT PRIMARY KEY,
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS reading (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no     TEXT NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('card', 'backup')),
    seq_no      INTEGER NOT NULL,           -- 编号（该来源下的录入序号）
    station     TEXT NOT NULL,
    seconds     INTEGER NOT NULL,           -- 发令后的秒数
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);

-- 同一卡、同一来源内编号唯一
CREATE UNIQUE INDEX IF NOT EXISTS uq_reading_source_seq
    ON reading(card_no, source, seq_no);

CREATE TABLE IF NOT EXISTS verdict (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no          TEXT NOT NULL UNIQUE,  -- 每卡只能确认一次
    selected_backup_id INTEGER,             -- 使用的备份读数，纯指卡为 NULL
    filled_position  INTEGER,               -- 备份补在哪个站次
    assignment_json  TEXT NOT NULL,         -- 各站次 -> 读数的完整认定
    confirmed_at     TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);

CREATE TABLE IF NOT EXISTS adjudication_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no     TEXT NOT NULL,
    action      TEXT NOT NULL,              -- confirm / reject
    reason      TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ---------- 起跑检录 / 波次排表 ----------
-- 检录记录：按既有卡号登记队名；seq 为全局报到顺序（同队按此顺序出发）。
-- status: registered 已报到未上表；scheduled 已在当前表的待叫波中；
--         called    所在波已叫（记录留存，不计入 12 人上限）。
CREATE TABLE IF NOT EXISTS start_checkin (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    card_no         TEXT NOT NULL,
    team_name       TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    status          TEXT NOT NULL DEFAULT 'registered'
                    CHECK (status IN ('registered', 'scheduled', 'called')),
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    called_wave_id  INTEGER,
    FOREIGN KEY (card_no) REFERENCES card(card_no)
);

-- 同一卡号在“未叫号”期间只能有一条有效检录；叫过之后允许再次检录
CREATE UNIQUE INDEX IF NOT EXISTS uq_start_checkin_active_card
    ON start_checkin(card_no) WHERE status <> 'called';

-- 一张排表（表）；同一时刻至多一张 active，重排时旧表置 superseded，
-- 其未叫波置 discarded（留痕），已叫波永久保留为历史。
CREATE TABLE IF NOT EXISTS start_sheet (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    roster_sig    TEXT NOT NULL,            -- 排表时全体未叫号报到 id 的有序签名
    player_count  INTEGER NOT NULL DEFAULT 0,
    wave_count    INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK (status IN ('active', 'superseded')),
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    superseded_at TEXT
);

CREATE TABLE IF NOT EXISTS start_wave (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    sheet_id    INTEGER NOT NULL,
    position    INTEGER NOT NULL,           -- 表内波序，从 1 开始
    is_empty    INTEGER NOT NULL DEFAULT 0, -- 空波（间隔波）也要叫号并留存
    status      TEXT NOT NULL DEFAULT 'planned'
                CHECK (status IN ('planned', 'called', 'discarded')),
    call_seq    INTEGER,                    -- 全局叫号顺序（仅 called 有值）
    called_at   TEXT,
    FOREIGN KEY (sheet_id) REFERENCES start_sheet(id)
);

CREATE INDEX IF NOT EXISTS ix_start_wave_sheet_pos ON start_wave(sheet_id, position);
CREATE UNIQUE INDEX IF NOT EXISTS uq_start_wave_call_seq
    ON start_wave(call_seq) WHERE call_seq IS NOT NULL;

CREATE TABLE IF NOT EXISTS start_wave_entry (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    wave_id     INTEGER NOT NULL,
    checkin_id  INTEGER NOT NULL,
    slot        INTEGER NOT NULL,           -- 波内顺序（按报到顺序）
    team_name   TEXT NOT NULL,              -- 队名快照，叫过的名单据此留存
    card_no     TEXT NOT NULL,              -- 卡号快照
    FOREIGN KEY (wave_id) REFERENCES start_wave(id),
    FOREIGN KEY (checkin_id) REFERENCES start_checkin(id)
);

CREATE INDEX IF NOT EXISTS ix_start_entry_wave ON start_wave_entry(wave_id);

-- 检录/排表/叫号/退回的操作留痕
CREATE TABLE IF NOT EXISTS start_event_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    action      TEXT NOT NULL,              -- checkin / schedule / call / call_reject / reschedule
    detail      TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        path = current_app.config["DATABASE"]
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        g.db = conn
    return g.db


def close_db(exc=None) -> None:
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(app: Flask) -> None:
    app.teardown_appcontext(close_db)
    with app.app_context():
        db = get_db()
        db.executescript(SCHEMA)
        db.commit()
