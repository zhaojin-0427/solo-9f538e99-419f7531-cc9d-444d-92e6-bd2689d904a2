"""起跑检录 / 排表 / 交错叫号的 Flask 端到端测试。

驱动方式与 tests/test_app.py 一致：Flask 测试客户端 + 临时 SQLite。
既走 HTML 表单（页面契约、flash 中文提示、下一波按钮），也走 JSON API
（便于精确编排“检录 -> 排表 -> 叫波 -> 再检录 -> 退回 -> 重排”的交错流程）。
"""
import os
import tempfile
from collections import defaultdict

import pytest

from app import create_app
from app.db import get_db


@pytest.fixture()
def app_ctx():
    tmp = tempfile.mkdtemp()
    app = create_app(db_path=os.path.join(tmp, "start_test.db"))
    app.config["TESTING"] = True
    with app.app_context():
        yield app


@pytest.fixture()
def client(app_ctx):
    return app_ctx.test_client()


# ---------- 辅助 ----------

def create_card(client, card_no):
    return client.post("/cards", data={"card_no": str(card_no)}, follow_redirects=True)


def reg(client, card_no, team, use_form=False):
    if use_form:
        return client.post("/checkin/register",
                           data={"card_no": str(card_no), "team_name": team},
                           follow_redirects=True)
    return client.post("/api/checkin/register",
                       json={"card_no": str(card_no), "team_name": team})


def schedule(client):
    return client.post("/api/start/schedule", json={})


def call(client, **payload):
    return client.post("/api/start/call", json=payload or {})


def state(client):
    return client.get("/api/start/state").get_json()


def db_rows(client, sql, args=()):
    with client.session_transaction():
        db = get_db()
        return [dict(r) for r in db.execute(sql, args).fetchall()]


def verify_wave_rules(waves, players, prefix_teams=()):
    """独立复核一张表的波次：容量/同队/相邻/齐全/同队报到顺序。"""
    assert [w["position"] for w in waves] == list(range(1, len(waves) + 1))
    player_by_card = {p["card_no"]: p for p in players}
    seen_cards = set()
    prev_teams = set(prefix_teams)
    team_seq_wave = defaultdict(list)
    for w in waves:
        entries = w["entries"]
        assert len(entries) <= 3
        teams = [e["team_name"] for e in entries]
        assert len(set(teams)) == len(teams)  # 同队每波最多一人
        cur = set(teams)
        assert not (cur & prev_teams), f"第 {w['position']} 波相邻同队 {cur & prev_teams}"
        prev_teams = cur
        for e in entries:
            assert e["card_no"] not in seen_cards  # 每人恰好一波
            seen_cards.add(e["card_no"])
            p = player_by_card[e["card_no"]]
            assert e["team_name"] == p["team_name"]
            team_seq_wave[e["team_name"]].append((p["seq"], w["position"]))
    assert seen_cards == {p["card_no"] for p in players}
    for team, pairs in team_seq_wave.items():
        pairs.sort()  # 按报到序
        wave_nos = [w for _seq, w in pairs]
        assert wave_nos == sorted(wave_nos) and len(set(wave_nos)) == len(wave_nos), \
            f"队 {team} 未按报到顺序出发"


def make_roster(client, specs):
    """specs: [(card, team), ...]，按顺序建卡并检录；返回 players 描述。"""
    players = []
    for seq, (card, team) in enumerate(specs, start=1):
        create_card(client, card)
        rv = reg(client, card, team)
        assert rv.status_code in (200, 201), rv.get_data(as_text=True)
        players.append({"card_no": str(card), "team_name": team, "seq": seq})
    return players


# ---------- 页面与检录 ----------

def test_pages_render_and_nav_links(client):
    rv = client.get("/checkin")
    assert rv.status_code == 200
    body = rv.get_data(as_text=True)
    assert "起跑检录页" in body and "登记报到" in body
    assert "最多保留 <b>12</b>" in body and "每波最多" in body
    assert 'href="/start"' in body
    assert 'action="/checkin/register"' in body  # 表单走专用动作路由

    rv = client.get("/start")
    assert rv.status_code == 200
    body = rv.get_data(as_text=True)
    assert "发令员叫号台" in body
    assert 'href="/checkin"' in body
    assert "当前没有生效排表" in body  # 全新库


def test_checkin_requires_existing_card_and_shows_datalist(client):
    create_card(client, "K001")
    rv = client.get("/checkin")
    assert 'value="K001"' in rv.get_data(as_text=True)  # 既有卡号进 datalist

    rv = reg(client, "NOT-A-CARD", "红队", use_form=True)
    assert "不是已建指卡" in rv.get_data(as_text=True)
    rows = db_rows(client, "SELECT COUNT(*) c FROM start_checkin")
    assert rows[0]["c"] == 0


def test_form_register_success_and_duplicate_rejected(client):
    create_card(client, "K100")
    rv = reg(client, "K100", "红队", use_form=True)
    text = rv.get_data(as_text=True)
    assert "检录成功" in text and "K100" in text and "红队" in text
    assert "1/12" in text

    # 同卡未叫号前重复检录 -> 退回
    rv = reg(client, "K100", "蓝队", use_form=True)
    assert "不能重复检录" in rv.get_data(as_text=True)
    rows = db_rows(client, "SELECT COUNT(*) c FROM start_checkin")
    assert rows[0]["c"] == 1


def test_cap_is_12_waiting_and_calling_frees_slots(client):
    specs = [(f"C{i:02d}", f"队{i}") for i in range(12)]
    players = make_roster(client, specs)
    rv = schedule(client)
    assert rv.status_code == 201
    js = rv.get_json()
    assert js["wave_count"] == 4  # 12 个不同队 -> 每波 3 人
    verify_wave_rules(js["waves"], players)

    # 第 13 人：即使 12 人都已在表上（scheduled）也拒绝
    create_card(client, "C12")
    rv = reg(client, "C12", "队12")
    assert rv.status_code == 409
    assert rv.get_json()["error"] == "cap_full"
    assert state(client)["waiting_count"] == 12

    # 依次叫完 4 波 -> 名额释放
    for _ in range(4):
        rv = call(client)
        assert rv.status_code == 200, rv.get_data(as_text=True)
    st = state(client)
    assert st["waiting_count"] == 0
    assert len(st["history"]) == 4

    # 叫过的卡可以再次检录；新卡也可以检录
    rv = reg(client, "C00", "新队")  # C00 已在第 1 波叫过
    assert rv.status_code == 201
    create_card(client, "C13")
    rv = reg(client, "C13", "队13")
    assert rv.status_code == 201
    assert state(client)["waiting_count"] == 2


def test_empty_roster_schedule_rejected(client):
    rv = schedule(client)
    assert rv.status_code == 400
    assert rv.get_json()["error"] == "empty_roster"
    rv = client.post("/start/schedule", data={}, follow_redirects=True)
    assert "没有已报到未叫号的选手" in rv.get_data(as_text=True)


# ---------- 排表正确性（经 HTTP + 状态快照） ----------

def test_schedule_known_minimum_pattern_via_api(client):
    # A×4 + B×3 + C×1，报到顺序交错
    specs = [("A1", "A"), ("A2", "A"), ("A3", "A"), ("A4", "A"),
             ("B1", "B"), ("B2", "B"), ("B3", "B"), ("C1", "C")]
    players = make_roster(client, specs)
    rv = schedule(client)
    assert rv.status_code == 201
    js = rv.get_json()
    assert js["wave_count"] == 7          # 下界 A 队间隔要求 2*4-1=7
    assert js["empty_count"] == 3
    verify_wave_rules(js["waves"], players)

    patterns = [[e["card_no"] for e in w["entries"]] for w in js["waves"]]
    assert patterns == [
        ["A1", "B1", "C1"],   # 第 1 波按报到序取三个队首
        [],                   # 空波隔开
        ["A2", "B2"],
        [],
        ["A3", "B3"],
        [],
        ["A4"],
    ]

    # 数据库里波与名单落库
    waves = db_rows(client, "SELECT position, is_empty, status FROM start_wave "
                            "WHERE sheet_id=? ORDER BY position", (js["sheet_id"],))
    assert [(w["position"], w["is_empty"], w["status"]) for w in waves] == \
           [(i, 1 if i in (2, 4, 6) else 0, "planned") for i in range(1, 8)]


def test_html_schedule_and_call_form_contract(client):
    make_roster(client, [("H1", "红队"), ("H2", "蓝队"), ("H3", "绿队")])
    rv = client.post("/start/schedule", data={}, follow_redirects=True)
    text = rv.get_data(as_text=True)
    assert "排表完成" in text and "1 波" in text

    rv = client.get("/start")
    text = rv.get_data(as_text=True)
    assert 'name="table_id" value="1"' in text
    assert 'name="called_count" value="0"' in text
    assert "叫第 1 波" in text
    # 没有第 2 波，自然也没有“跳波”按钮

    # 表单叫号（带页面游标）-> 成功并显示名单
    rv = client.post("/start/call",
                     data={"table_id": "1", "called_count": "0"},
                     follow_redirects=True)
    text = rv.get_data(as_text=True)
    assert "已叫第 1 波" in text
    assert "H1" in text and "红队" in text

    # 检录页留存了叫过的名单
    rv = client.get("/checkin")
    text = rv.get_data(as_text=True)
    assert "留存的已叫波与空波" in text and "H1" in text and "全局叫序" in text


# ---------- 叫号门禁与失效退回 ----------

def test_stale_called_count_rejects_and_does_not_consume_wave(client):
    players = make_roster(client, [("A1", "A"), ("A2", "A"), ("A3", "A")])
    js = schedule(client).get_json()
    assert js["wave_count"] == 5  # [A],[],[A],[],[A]

    r1 = call(client, called_count=0)
    assert r1.status_code == 200 and r1.get_json()["position"] == 1

    # 旧页面游标仍为 0（库内已叫 1）-> 退回，不消耗第 2 波
    r2 = call(client, called_count=0)
    assert r2.status_code == 409 and r2.get_json()["error"] == "stale_state"
    assert "不消耗波次" in r2.get_json()["message"]
    assert "重新排表" in r2.get_json()["message"]

    waves = db_rows(client, "SELECT position, status, call_seq, is_empty FROM start_wave "
                            "ORDER BY position")
    assert [(w["position"], w["status"]) for w in waves] == [
        (1, "called"), (2, "planned"), (3, "planned"), (4, "planned"), (5, "planned")]
    assert db_rows(client, "SELECT COALESCE(MAX(call_seq),0) m FROM start_wave")[0]["m"] == 1
    rejects = db_rows(client, "SELECT action FROM start_event_log WHERE action='call_reject'")
    assert len(rejects) == 1

    # 用最新游标/不带游标叫下一波：第 2 波是空波，照常叫号并留存
    r3 = call(client, called_count=1)
    assert r3.status_code == 200
    body = r3.get_json()
    assert body["position"] == 2 and body["is_empty"] is True


def test_call_against_superseded_old_table_is_rejected(client):
    make_roster(client, [("A1", "A"), ("A2", "A")])
    v1 = schedule(client).get_json()
    v2 = schedule(client).get_json()  # 同名单重排：旧表作废
    assert v2["sheet_id"] != v1["sheet_id"]

    r = call(client, table_id=v1["sheet_id"])
    assert r.status_code == 409 and r.get_json()["error"] == "stale_sheet"
    assert "旧表" in r.get_json()["message"]

    # 新表一波未叫；旧表未叫波已 discarded，没有任何 call_seq
    st = state(client)
    assert st["active_sheet"]["id"] == v2["sheet_id"]
    assert st["active_sheet"]["called_count"] == 0
    assert db_rows(client, "SELECT COUNT(*) c FROM start_wave WHERE status='called'")[0]["c"] == 0
    old = db_rows(client, "SELECT status FROM start_wave WHERE sheet_id=? ORDER BY position",
                  (v1["sheet_id"],))
    assert all(w["status"] == "discarded" for w in old)


def test_call_when_sheet_complete_prompts_reschedule(client):
    make_roster(client, [("Z1", "Z"), ("Z2", "Z")])  # 同队 2 人 -> 3 波
    schedule(client)
    for _ in range(3):
        assert call(client).status_code == 200
    r = call(client)
    assert r.status_code == 409 and r.get_json()["error"] == "sheet_complete"


# ---------- 交错叫号 + 历史间隔（核心场景） ----------

def test_interleaved_checkin_call_reschedule_history_spacing(client):
    # 第一批：A×3 + B×2，报到序 A1 A2 A3 B1 B2
    specs = [("A1", "A"), ("A2", "A"), ("A3", "A"), ("B1", "B"), ("B2", "B")]
    players = make_roster(client, specs)
    v1 = schedule(client).get_json()
    assert v1["wave_count"] == 5
    verify_wave_rules(v1["waves"], players)
    assert [[e["card_no"] for e in w["entries"]] for w in v1["waves"]] == [
        ["A1", "B1"], [], ["A2", "B2"], [], ["A3"],
    ]

    # 叫第 1 波（含 A1、B1）与第 2 波（空波）
    assert call(client).get_json()["position"] == 1
    empty_call = call(client)
    assert empty_call.status_code == 200 and empty_call.get_json()["is_empty"] is True

    # 排表期间继续检录：A4 新到（表 #1 仍生效）
    create_card(client, "A4")
    rv = reg(client, "A4", "A")
    assert rv.status_code == 201

    # 发令员拿旧表（游标 2）叫第 3 波 -> 名单已变，退回且不消耗
    r = call(client, called_count=2)
    assert r.status_code == 409 and r.get_json()["error"] == "stale_state"
    w3 = db_rows(client, "SELECT status, call_seq FROM start_wave WHERE sheet_id=1 AND position=3")
    assert w3[0]["status"] == "planned" and w3[0]["call_seq"] is None
    assert db_rows(client, "SELECT COALESCE(MAX(call_seq),0) m FROM start_wave")[0]["m"] == 2

    # 重排 v2：旧表未叫波废弃，已叫的 W1 名单与 W2 空波留存；
    # 新池 = A2,A3,B2（旧 W3 未叫，回到池里）+ A4
    v2 = schedule(client).get_json()
    assert v2["sheet_id"] == 2
    assert v2["prefix_teams"] == []  # 最后一条已叫波是 v1 的空波
    pool2 = [p for p in players if p["card_no"] in ("A2", "A3", "B2")] + \
            [{"card_no": "A4", "team_name": "A", "seq": 6}]
    assert v2["wave_count"] == 5
    verify_wave_rules(v2["waves"], pool2)
    assert [[e["card_no"] for e in w["entries"]] for w in v2["waves"]] == [
        ["A2", "B2"], [], ["A3"], [], ["A4"],
    ]

    # 旧表留存核对：W1/W2 called，W3..W5 discarded
    old_waves = db_rows(client,
                        "SELECT position, status, is_empty FROM start_wave WHERE sheet_id=1 ORDER BY position")
    assert [(w["position"], w["status"], w["is_empty"]) for w in old_waves] == [
        (1, "called", 0), (2, "called", 1), (3, "discarded", 0),
        (4, "discarded", 1), (5, "discarded", 0),
    ]
    retained_w1 = db_rows(client,
                         "SELECT card_no, team_name FROM start_wave_entry WHERE wave_id="
                         "(SELECT id FROM start_wave WHERE sheet_id=1 AND position=1) ORDER BY slot")
    assert [(r["card_no"], r["team_name"]) for r in retained_w1] == [("A1", "A"), ("B1", "B")]

    # 叫 v2 第 1 波（A2、B2）——它成为全局最后一条已叫波，含 A、B
    c_v2_1 = call(client)
    assert c_v2_1.status_code == 200 and c_v2_1.get_json()["call_seq"] == 3

    # 再穿插一名新检录 A5，触发第二次退回 + 重排
    create_card(client, "A5")
    assert reg(client, "A5", "A").status_code == 201
    r = call(client, called_count=1)  # v2 只叫了 1 波；名单也变了
    assert r.status_code == 409 and r.get_json()["error"] == "stale_state"

    # 重排 v3：池 = A3,A4,A5（全 A）；历史最后一波是 v2-W1（含 A），
    # 所以新表第 1 波必须是空波，A 队从第 2 波起隔波出发 -> 6 波
    v3 = schedule(client).get_json()
    assert v3["sheet_id"] == 3
    assert set(v3["prefix_teams"]) == {"A", "B"}
    pool3 = [{"card_no": c, "team_name": "A", "seq": i}
             for i, c in enumerate(("A3", "A4", "A5"), start=3)]
    assert v3["wave_count"] == 6
    verify_wave_rules(v3["waves"], pool3, prefix_teams=["A", "B"])
    assert [[e["card_no"] for e in w["entries"]] for w in v3["waves"]] == [
        [], ["A3"], [], ["A4"], [], ["A5"],
    ]

    # 把 v3 全部叫完（含 3 个空波）
    for expected_pos in range(1, 7):
        r = call(client)
        assert r.status_code == 200
        assert r.get_json()["position"] == expected_pos

    st = state(client)
    assert st["waiting_count"] == 0
    # 已叫波总数：v1 两条（含 1 空）+ v2 一条 + v3 六条（含 3 空）= 9
    assert len(st["history"]) == 9
    empty_called = [h for h in st["history"] if h["is_empty"]]
    assert len(empty_called) == 4
    assert all(h["status"] == "called" for h in st["history"])
    # 全局 call_seq 连续 1..9
    seqs = sorted(h["call_seq"] for h in st["history"])
    assert seqs == list(range(1, 10))

    # 所有检录选手最终 called；退回/重排均有日志
    statuses = db_rows(client, "SELECT status, COUNT(*) c FROM start_checkin GROUP BY status")
    assert {r["status"]: r["c"] for r in statuses} == {"called": 7}
    actions = [r["action"] for r in db_rows(client,
               "SELECT action FROM start_event_log ORDER BY id")]
    assert actions.count("call_reject") == 2
    assert actions.count("reschedule") == 2
    assert actions.count("schedule") == 3
    assert actions.count("call") == 9


def test_reschedule_prefix_after_called_empty_wave_is_empty(client):
    # A×2 -> v1 [A1],[空],[A2]；叫完前两波（最后一条是空波）后新增 B，
    # 重排时前缀队集合为空，A2 与 B 可同波（相邻的是空波，不构成同队相邻）
    players = make_roster(client, [("A1", "A"), ("A2", "A")])
    v1 = schedule(client).get_json()
    assert v1["wave_count"] == 3
    assert call(client).get_json()["position"] == 1
    assert call(client).get_json()["is_empty"] is True  # 第 2 波空波

    create_card(client, "B1")
    assert reg(client, "B1", "B").status_code == 201
    # 旧表第 3 波（A2）因名单变化叫不出去
    assert call(client).status_code == 409

    v2 = schedule(client).get_json()
    assert v2["prefix_teams"] == []
    assert v2["wave_count"] == 1
    cards = sorted(e["card_no"] for e in v2["waves"][0]["entries"])
    assert cards == ["A2", "B1"]
    verify_wave_rules(v2["waves"],
                      [p for p in players if p["card_no"] == "A2"] +
                      [{"card_no": "B1", "team_name": "B", "seq": 3}])


def test_json_state_snapshot_shape(client):
    make_roster(client, [("S1", "红队")])
    st = state(client)
    assert st["cap"] == 12 and st["wave_cap"] == 3
    assert st["waiting_count"] == 1
    assert st["waiting"][0]["card_no"] == "S1"
    assert st["active_sheet"] is None
    assert st["cards"] == ["S1"]
    assert st["history"] == []  # 还没叫过波
    assert [e["action"] for e in st["events"]] == ["checkin"]  # 检录已留痕


def test_page_url_aliases_accept_post(client):
    # 直接 POST 检录页 URL 也能登记（兼容以页面路径驱动的调用方）
    create_card(client, "AL1")
    rv = client.post("/checkin", data={"card_no": "AL1", "team_name": "别名队"},
                     follow_redirects=True)
    assert rv.status_code == 200
    assert "检录成功" in rv.get_data(as_text=True)

    # POST /checkin/schedule 等价于 /start/schedule
    rv = client.post("/checkin/schedule", data={}, follow_redirects=True)
    assert rv.status_code == 200
    assert "排表完成" in rv.get_data(as_text=True)
    st = state(client)
    assert st["active_sheet"] is not None
    assert st["active_sheet"]["wave_count"] == 1
    assert st["waiting_count"] == 1

    # GET /checkin 仍是页面（POST 别名不影响 GET）
    assert client.get("/checkin").status_code == 200
    assert client.get("/start").status_code == 200
