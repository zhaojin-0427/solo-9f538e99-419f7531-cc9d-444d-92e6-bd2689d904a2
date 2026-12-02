"""起跑检录 / 发令叫号页面与 JSON 接口。

页面路由（PRG：POST 后重定向回 GET，flash 提示）：
- GET  /checkin          起跑检录页（按既有卡号登记队名、未叫号名单、留存历史）
- POST /checkin/register 检录登记
- GET  /start            发令员叫号台（当前表、逐波叫号、重排、历史）
- POST /start/schedule   排表 / 按最新名单重排
- POST /start/call       叫表上的下一波（过期提交退回，不消耗波次）

JSON 接口（供自测与外部编排，语义与表单完全一致）：
- GET  /api/start/state
- POST /api/checkin/register
- POST /api/start/schedule
- POST /api/start/call
"""
from __future__ import annotations

from flask import Blueprint, jsonify, render_template, request, session

from .db import get_db
from .start_service import (
    StartError,
    build_state,
    call_next_wave,
    create_schedule,
    register_checkin,
)

bp = Blueprint("start", __name__)


def _role() -> str:
    return session.get("role", "reader")


# ---------- 页面 ----------

@bp.route("/checkin")
def checkin_page():
    state = build_state(get_db())
    return render_template("checkin.html", state=state, role=_role())


@bp.route("/checkin/register", methods=["POST"])
def checkin_register():
    from flask import flash, redirect, url_for

    try:
        result = register_checkin(
            get_db(),
            request.form.get("card_no", ""),
            request.form.get("team_name", ""),
        )
    except StartError as e:
        flash(e.message, "error")
        return redirect(url_for("start.checkin_page"))
    flash(
        f"检录成功：卡号 {result['card_no']} 登记到队“{result['team_name']}”，"
        f"报到序 #{result['seq']}；已报到未叫号 "
        f"{result['waiting_count']}/{result['cap']} 人。",
        "ok",
    )
    return redirect(url_for("start.checkin_page"))


@bp.route("/checkin", methods=["POST"])
def checkin_post_alias():
    """兼容直接向检录页 URL（POST /checkin）提交登记表单。"""
    return checkin_register()


@bp.route("/start")
def start_console():
    state = build_state(get_db())
    return render_template("start.html", state=state, role=_role())


@bp.route("/start/schedule", methods=["POST"])
def start_schedule():
    from flask import flash, redirect, url_for

    try:
        result = create_schedule(get_db())
    except StartError as e:
        flash(e.message, "error")
        return redirect(url_for("start.start_console"))
    flash(
        f"排表完成：表 #{result['sheet_id']}，{result['player_count']} 人排成 "
        f"{result['wave_count']} 波（含 {result['empty_count']} 个空波），"
        "已按最少波数与同队隔波约束生成；请发令员从第 1 波依次叫号。",
        "ok",
    )
    return redirect(url_for("start.start_console"))


@bp.route("/checkin/schedule", methods=["POST"])
def checkin_schedule_alias():
    """检录页上的排表按钮也可直接 POST /checkin/schedule。"""
    return start_schedule()


@bp.route("/start/call", methods=["POST"])
def start_call():
    from flask import flash, redirect, url_for

    try:
        result = call_next_wave(
            get_db(),
            table_id=request.form.get("table_id"),
            called_count=request.form.get("called_count"),
        )
    except StartError as e:
        flash(e.message, "error")
        return redirect(url_for("start.start_console"))
    if result["is_empty"]:
        flash(
            f"已叫表 #{result['sheet_id']} 第 {result['position']} 波——"
            "这是一个空波（间隔波），已留存；继续叫下一波。",
            "ok",
        )
    else:
        roster = "、".join(f"{e['card_no']}（{e['team_name']}）" for e in result["entries"])
        flash(
            f"已叫第 {result['position']} 波（全局第 {result['call_seq']} 叫）：{roster}。",
            "ok",
        )
    return redirect(url_for("start.start_console"))


# ---------- JSON API ----------

@bp.route("/api/start/state")
def api_state():
    return jsonify(build_state(get_db()))


@bp.route("/api/checkin/register", methods=["POST"])
def api_register():
    data = request.get_json(silent=True) or request.form
    try:
        result = register_checkin(
            get_db(),
            data.get("card_no", ""),
            data.get("team_name", ""),
        )
    except StartError as e:
        return jsonify({"error": e.code, "message": e.message}), e.status
    return jsonify({"ok": True, **result}), 201


@bp.route("/api/start/schedule", methods=["POST"])
def api_schedule():
    try:
        result = create_schedule(get_db())
    except StartError as e:
        return jsonify({"error": e.code, "message": e.message}), e.status
    return jsonify({"ok": True, **result}), 201


@bp.route("/api/start/call", methods=["POST"])
def api_call():
    data = request.get_json(silent=True) or request.form
    try:
        result = call_next_wave(
            get_db(),
            table_id=data.get("table_id"),
            called_count=data.get("called_count"),
        )
    except StartError as e:
        return jsonify({"error": e.code, "message": e.message}), e.status
    return jsonify({"ok": True, **result}), 200
