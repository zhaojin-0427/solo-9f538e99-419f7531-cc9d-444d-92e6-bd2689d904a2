"""起跑检录 / 波次排表的数据库服务层。

所有写操作在本模块内提交；Web 路由（HTML 与 JSON）与测试都经由这里，
保证两种入口语义一致。

状态模型
--------
``start_checkin.status``：
- ``registered``：已检录，尚未进入任何生效表（排表后会整体转 ``scheduled``）；
- ``scheduled``：在当前生效表的某条待叫波中；
- ``called``：所在波已叫，永久留存，不再计入 12 人上限。

``start_sheet`` 同一时刻至多一张 ``active``；重排把旧表置 ``superseded``、
其未叫波置 ``discarded``（留痕但不参与间隔计算）。已叫波（含空波）
``status='called'`` 永久保留，并用全局 ``call_seq`` 排序；下一次排表以
“最后一条已叫波的队集合”作为新表首波的相邻约束。

叫号的失效规则
--------------
发令员只能叫生效表上的下一条 ``planned`` 波。调用时若：
1. 表生成后报到名单变了（出现 ``registered`` 新检录），或
2. 页面带回的已叫波游标 ``called_count`` 与库内当前值不符（并发/重复提交/
   另一发令员已叫），或
3. 提交的 ``table_id`` 不是当前生效表（旧表页面），

则本次叫号一律**退回、不消费波次**（不改任何波状态），只写 ``call_reject``
日志并提示重新排表。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .start_schedule import schedule_waves, validate_schedule

WAITING_CAP = 12          # 最多保留 12 名“已报到未叫号”选手
WAVE_CAP = 3             # 每波最多三人
HISTORY_LIMIT = 30        # 页面/状态快照中返回的最近已叫波条数
EVENT_LIMIT = 20


class StartError(Exception):
    """业务规则错误；``status`` 供 JSON 接口映射 HTTP 状态码。"""

    def __init__(self, message: str, status: int = 400, code: str = "start_error"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


# ---------- 基础查询 ----------

def log_event(db: sqlite3.Connection, action: str, detail: str) -> None:
    db.execute(
        "INSERT INTO start_event_log (action, detail) VALUES (?, ?)",
        (action, detail),
    )


def existing_card_numbers(db: sqlite3.Connection) -> list[str]:
    return [r["card_no"] for r in db.execute(
        "SELECT card_no FROM card ORDER BY created_at, card_no"
    ).fetchall()]


def waiting_count(db: sqlite3.Connection) -> int:
    """已报到且未叫号的人数（registered + scheduled）。"""
    return db.execute(
        "SELECT COUNT(*) AS c FROM start_checkin WHERE status <> 'called'"
    ).fetchone()["c"]


def get_active_sheet(db: sqlite3.Connection):
    return db.execute(
        "SELECT * FROM start_sheet WHERE status = 'active' ORDER BY id DESC LIMIT 1"
    ).fetchone()


def last_called_wave(db: sqlite3.Connection):
    return db.execute(
        "SELECT * FROM start_wave WHERE status = 'called' "
        "ORDER BY call_seq DESC, id DESC LIMIT 1"
    ).fetchone()


def last_called_teams(db: sqlite3.Connection) -> list[str]:
    """全局最后一条已叫波所含队名（空波返回 []）。"""
    wave = last_called_wave(db)
    if wave is None:
        return []
    rows = db.execute(
        "SELECT DISTINCT team_name FROM start_wave_entry WHERE wave_id = ?",
        (wave["id"],),
    ).fetchall()
    return [r["team_name"] for r in rows]


def _wave_dict(db: sqlite3.Connection, wave: sqlite3.Row, next_position: int | None) -> dict:
    entries = db.execute(
        "SELECT checkin_id, slot, team_name, card_no FROM start_wave_entry "
        "WHERE wave_id = ? ORDER BY slot, id",
        (wave["id"],),
    ).fetchall()
    return {
        "id": wave["id"],
        "sheet_id": wave["sheet_id"],
        "position": wave["position"],
        "is_empty": bool(wave["is_empty"]),
        "status": wave["status"],
        "call_seq": wave["call_seq"],
        "called_at": wave["called_at"],
        "is_next": wave["status"] == "planned" and wave["position"] == next_position,
        "entries": [dict(e) for e in entries],
    }


def build_state(db: sqlite3.Connection) -> dict[str, Any]:
    """汇总检录页/叫号台/JSON API 共用的状态快照。"""
    cards = existing_card_numbers(db)
    checkins = [dict(r) for r in db.execute(
        "SELECT * FROM start_checkin ORDER BY seq, id"
    ).fetchall()]

    active = get_active_sheet(db)
    active_dict = None
    waiting_rows = [c for c in checkins if c["status"] != "called"]
    new_registered = [c for c in checkins if c["status"] == "registered"]

    wave_position_by_checkin: dict[int, int] = {}
    waves_out: list[dict] = []
    called_count = 0
    next_position: int | None = None
    if active is not None:
        wave_rows = db.execute(
            "SELECT * FROM start_wave WHERE sheet_id = ? ORDER BY position",
            (active["id"],),
        ).fetchall()
        planned_positions = [w["position"] for w in wave_rows if w["status"] == "planned"]
        next_position = min(planned_positions) if planned_positions else None
        called_count = sum(1 for w in wave_rows if w["status"] == "called")
        for w in wave_rows:
            wd = _wave_dict(db, w, next_position)
            waves_out.append(wd)
            for e in wd["entries"]:
                wave_position_by_checkin[e["checkin_id"]] = w["position"]
        active_dict = {
            "id": active["id"],
            "created_at": active["created_at"],
            "roster_sig": active["roster_sig"],
            "player_count": active["player_count"],
            "wave_count": active["wave_count"],
            "called_count": called_count,
            "next_position": next_position,
            # 表生成后又有新检录（registered）=> 名单已变，旧表叫号应退回重排
            "stale": bool(new_registered),
            "new_checkin_count": len(new_registered),
            "waves": waves_out,
        }

    waiting = []
    for c in waiting_rows:
        waiting.append({
            "id": c["id"],
            "card_no": c["card_no"],
            "team_name": c["team_name"],
            "seq": c["seq"],
            "status": c["status"],
            "wave_position": wave_position_by_checkin.get(c["id"]),
        })

    history_rows = db.execute(
        "SELECT w.*, s.status AS sheet_status "
        "FROM start_wave w JOIN start_sheet s ON s.id = w.sheet_id "
        "WHERE w.status = 'called' ORDER BY w.call_seq DESC, w.id DESC LIMIT ?",
        (HISTORY_LIMIT,),
    ).fetchall()
    history = []
    for w in history_rows:
        wd = _wave_dict(db, w, None)
        wd["sheet_status"] = w["sheet_status"]
        history.append(wd)

    events = [dict(r) for r in db.execute(
        "SELECT * FROM start_event_log ORDER BY id DESC LIMIT ?",
        (EVENT_LIMIT,),
    ).fetchall()]

    return {
        "cap": WAITING_CAP,
        "wave_cap": WAVE_CAP,
        "waiting_count": len(waiting_rows),
        "waiting": waiting,
        "registered_count": len(new_registered),
        "cards": cards,
        "active_sheet": active_dict,
        "history": history,
        "events": events,
        "last_prefix_teams": last_called_teams(db),
    }


# ---------- 检录 ----------

def register_checkin(db: sqlite3.Connection, card_no: str, team_name: str) -> dict:
    card_no = (card_no or "").strip()
    team_name = (team_name or "").strip()
    if not card_no:
        raise StartError("卡号不能为空。", 400, "empty_card")
    if not team_name:
        raise StartError("队名不能为空。", 400, "empty_team")
    if len(card_no) > 40:
        raise StartError("卡号过长（最多 40 个字符）。", 400, "bad_card")
    if len(team_name) > 30:
        raise StartError("队名过长（最多 30 个字符）。", 400, "bad_team")

    card = db.execute("SELECT card_no FROM card WHERE card_no = ?", (card_no,)).fetchone()
    if card is None:
        raise StartError(
            f"卡号 {card_no} 不是已建指卡：请先在补判台首页“新建指卡”后再检录。",
            404, "unknown_card",
        )

    dup = db.execute(
        "SELECT id, team_name FROM start_checkin "
        "WHERE card_no = ? AND status <> 'called' ORDER BY id LIMIT 1",
        (card_no,),
    ).fetchone()
    if dup is not None:
        raise StartError(
            f"卡号 {card_no} 已以队“{dup['team_name']}”报到且尚未叫号，"
            "不能重复检录；叫号之后才可再次报到。",
            409, "duplicate_checkin",
        )

    count = waiting_count(db)
    if count >= WAITING_CAP:
        raise StartError(
            f"已报到未叫号选手已满 {WAITING_CAP} 人（当前 {count} 人）；"
            "请先发令叫号腾出名额。",
            409, "cap_full",
        )

    seq = db.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM start_checkin"
    ).fetchone()["n"]
    try:
        cur = db.execute(
            "INSERT INTO start_checkin (card_no, team_name, seq, status) "
            "VALUES (?, ?, ?, 'registered')",
            (card_no, team_name, seq),
        )
    except sqlite3.IntegrityError:
        # 部分唯一索引兜底：并发下同一卡号的未叫号检录已存在
        raise StartError(
            f"卡号 {card_no} 已报到且尚未叫号，不能重复检录。",
            409, "duplicate_checkin",
        )
    checkin_id = cur.lastrowid
    log_event(
        db, "checkin",
        f"#{seq} 卡号 {card_no} 登记队“{team_name}”（checkin id={checkin_id}）",
    )
    db.commit()
    return {"id": checkin_id, "card_no": card_no, "team_name": team_name,
            "seq": seq, "waiting_count": count + 1, "cap": WAITING_CAP}


# ---------- 排表 ----------

def create_schedule(db: sqlite3.Connection) -> dict:
    """为当前全部“已报到未叫号”选手生成最少波数表；重排时作废旧表未叫波。"""
    players_rows = db.execute(
        "SELECT * FROM start_checkin WHERE status <> 'called' ORDER BY seq, id"
    ).fetchall()
    if not players_rows:
        raise StartError(
            "没有已报到未叫号的选手，无法排表；请先在起跑检录页登记。",
            400, "empty_roster",
        )
    players = [
        {"id": r["id"], "card_no": r["card_no"],
         "team_name": r["team_name"], "seq": r["seq"]}
        for r in players_rows
    ]

    old = get_active_sheet(db)
    if old is not None:
        db.execute(
            "UPDATE start_sheet SET status = 'superseded', "
            "superseded_at = datetime('now') WHERE id = ?",
            (old["id"],),
        )
        db.execute(
            "UPDATE start_wave SET status = 'discarded' "
            "WHERE sheet_id = ? AND status = 'planned'",
            (old["id"],),
        )
        log_event(
            db, "reschedule",
            f"旧表 #{old['id']} 作废：其未叫波已废弃（已叫波留存），"
            f"按最新报到名单重排",
        )

    prefix_teams = last_called_teams(db)
    waves = schedule_waves(players, prefix_teams=prefix_teams)
    problems = validate_schedule(players, waves, prefix_teams=prefix_teams)
    if problems:  # 算法/数据防御：绝不放出非法表
        db.rollback()
        raise StartError(f"排表结果自检失败：{'; '.join(problems)}", 500, "schedule_invalid")

    sig = ",".join(str(p["id"]) for p in players)
    cur = db.execute(
        "INSERT INTO start_sheet (roster_sig, player_count, wave_count, status) "
        "VALUES (?, ?, ?, 'active')",
        (sig, len(players), len(waves)),
    )
    sheet_id = cur.lastrowid

    empty_count = 0
    for position, wave_players in enumerate(waves, start=1):
        is_empty = 1 if not wave_players else 0
        empty_count += is_empty
        wcur = db.execute(
            "INSERT INTO start_wave (sheet_id, position, is_empty, status) "
            "VALUES (?, ?, ?, 'planned')",
            (sheet_id, position, is_empty),
        )
        wave_id = wcur.lastrowid
        for slot, p in enumerate(wave_players, start=1):
            db.execute(
                "INSERT INTO start_wave_entry "
                "(wave_id, checkin_id, slot, team_name, card_no) "
                "VALUES (?, ?, ?, ?, ?)",
                (wave_id, p["id"], slot, p["team_name"], p["card_no"]),
            )

    db.execute(
        "UPDATE start_checkin SET status = 'scheduled' WHERE status <> 'called'"
    )
    log_event(
        db, "schedule",
        f"新表 #{sheet_id}：{len(players)} 人 / {len(waves)} 波"
        f"（空波 {empty_count} 个）；历史间隔前缀队={prefix_teams or '无'}",
    )
    db.commit()

    state = build_state(db)
    sheet = state["active_sheet"]
    return {
        "sheet_id": sheet_id,
        "player_count": len(players),
        "wave_count": len(waves),
        "empty_count": empty_count,
        "prefix_teams": prefix_teams,
        "waves": sheet["waves"] if sheet else [],
    }


# ---------- 叫号 ----------

def call_next_wave(
    db: sqlite3.Connection,
    table_id: int | str | None = None,
    called_count: int | str | None = None,
) -> dict:
    """叫生效表上的下一波。状态过期则退回本次叫号、不消耗波次。"""
    sheet = get_active_sheet(db)
    if sheet is None:
        raise StartError("当前没有生效的排表，请先排表。", 409, "no_sheet")

    if table_id not in (None, ""):
        try:
            submitted_sheet_id = int(str(table_id).strip())
        except (TypeError, ValueError):
            raise StartError("表号参数无效。", 400, "bad_table_id")
        if submitted_sheet_id != sheet["id"]:
            detail = (
                f"旧表 #{submitted_sheet_id} 的叫号被退回（当前生效表 #{sheet['id']}），"
                "未消耗波次"
            )
            log_event(db, "call_reject", detail)
            db.commit()
            raise StartError(
                f"你提交的是旧表 #{submitted_sheet_id}，当前生效的是表 #{sheet['id']}；"
                "旧表上的叫号已退回且未消耗波次，请查看最新表并重新排表。",
                409, "stale_sheet",
            )

    nxt = db.execute(
        "SELECT * FROM start_wave WHERE sheet_id = ? AND status = 'planned' "
        "ORDER BY position LIMIT 1",
        (sheet["id"],),
    ).fetchone()
    if nxt is None:
        raise StartError(
            f"表 #{sheet['id']} 的波次已全部叫完；如有新检录选手请重新排表。",
            409, "sheet_complete",
        )

    # 失效判定 1：报到名单在本表生成后发生变化（有未上表的新检录）
    new_rows = db.execute(
        "SELECT id, card_no, team_name FROM start_checkin "
        "WHERE status = 'registered' ORDER BY seq"
    ).fetchall()
    # 失效判定 2：页面游标过期（已叫波次被别处推进 / 重复提交）
    current_called = db.execute(
        "SELECT COUNT(*) AS c FROM start_wave WHERE sheet_id = ? AND status = 'called'",
        (sheet["id"],),
    ).fetchone()["c"]
    token_stale = False
    if called_count not in (None, ""):
        try:
            token_stale = int(str(called_count).strip()) != current_called
        except (TypeError, ValueError):
            token_stale = True

    if new_rows or token_stale:
        reasons = []
        if new_rows:
            names = "、".join(f"{r['card_no']}({r['team_name']})" for r in new_rows[:5])
            reasons.append(f"表生成后新增 {len(new_rows)} 名检录：{names}")
        if token_stale:
            reasons.append(
                f"页面显示已叫 {called_count} 波，库内实际已叫 {current_called} 波"
            )
        reason = "；".join(reasons)
        detail = (
            f"表 #{sheet['id']} 第 {nxt['position']} 波叫号被退回：{reason}；"
            "未消耗波次，提示重新排表"
        )
        log_event(db, "call_reject", detail)
        db.commit()
        raise StartError(
            f"报到名单或已叫波次已变化（{reason}）。旧表上的叫号已退回，"
            f"本次叫号不消耗波次，第 {nxt['position']} 波仍为待叫；"
            "请按最新名单重新排表后再叫号。",
            409, "stale_state",
        )

    # 正式叫号：分配全局 call_seq，推进波与选手状态
    call_seq = db.execute(
        "SELECT COALESCE(MAX(call_seq), 0) + 1 AS n FROM start_wave "
        "WHERE call_seq IS NOT NULL"
    ).fetchone()["n"]
    updated = db.execute(
        "UPDATE start_wave SET status = 'called', called_at = datetime('now'), "
        "call_seq = ? WHERE id = ? AND status = 'planned'",
        (call_seq, nxt["id"]),
    )
    if updated.rowcount != 1:  # 并发竞争下被别处抢先
        db.rollback()
        raise StartError("该波刚被其他操作叫过，请刷新最新表后再试。", 409, "concurrent_call")

    entries = db.execute(
        "SELECT checkin_id, team_name, card_no FROM start_wave_entry "
        "WHERE wave_id = ? ORDER BY slot, id",
        (nxt["id"],),
    ).fetchall()
    for e in entries:
        db.execute(
            "UPDATE start_checkin SET status = 'called', called_wave_id = ? WHERE id = ?",
            (nxt["id"], e["checkin_id"]),
        )

    roster = "、".join(f"{e['card_no']}/{e['team_name']}" for e in entries) or "空波"
    log_event(
        db, "call",
        f"表 #{sheet['id']} 第 {nxt['position']} 波"
        f"{'（空波）' if nxt['is_empty'] else ''} 已叫（全局第 {call_seq} 叫）：{roster}",
    )
    db.commit()

    return {
        "sheet_id": sheet["id"],
        "wave_id": nxt["id"],
        "position": nxt["position"],
        "is_empty": bool(nxt["is_empty"]),
        "call_seq": call_seq,
        "entries": [dict(e) for e in entries],
        "called_count": current_called + 1,
    }
