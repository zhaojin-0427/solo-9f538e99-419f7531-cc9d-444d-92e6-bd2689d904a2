"""起跑波次排表算法单元测试。

除了约束/顺序/确定性断言外，还内置一个独立的 BFS 最短波数预言机
（状态 = 剩余选手位掩码 + 上一波队掩码），对大量随机小实例交叉核对
``schedule_waves`` / ``dp_waves`` 的波数确实最少。
"""
import os
import random
import sys
from collections import deque

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.start_schedule import (  # noqa: E402
    WAVE_CAP,
    dp_waves,
    greedy_waves,
    lower_bound_waves,
    schedule_waves,
    validate_schedule,
)


def P(i, team):
    """构造一名选手（输入顺序即报到顺序）。"""
    return {"id": i, "team": team, "card_no": f"K{i}"}


def team_sequence(waves):
    return [[p["team"] for p in w] for w in waves]


# ---------- 独立预言机：BFS 求最少波数 ----------

def oracle_min_waves(players, prefix=()):
    """与被测 DP 相互独立的精确最小波数搜索（掩码状态 BFS）。"""
    n = len(players)
    tid = {}
    for p in players:
        tid.setdefault(p["team"], len(tid))
    for t in prefix:  # 历史前缀可能含当前名单已没有的队
        tid.setdefault(t, len(tid))
    pt = [tid[p["team"]] for p in players]
    prefix_mask = sum(1 << tid[t] for t in prefix if t in tid)
    full = (1 << n) - 1

    def heads(mask):
        head = {}
        for i in range(n):
            if mask & (1 << i):
                t = pt[i]
                if t not in head or i < head[t]:
                    head[t] = i
        return list(head.values())

    start = (full, prefix_mask)
    dist = {start: 0}
    q = deque([start])
    while q:
        mask, prev = q.popleft()
        d = dist[(mask, prev)]
        if mask == 0:
            return d
        cand = heads(mask)
        m = len(cand)
        for sub in range(1, 1 << m):
            if sub.bit_count() > WAVE_CAP:
                continue
            chosen = [cand[k] for k in range(m) if sub & (1 << k)]
            cteams = {pt[i] for i in chosen}
            if len(cteams) != len(chosen):
                continue
            cmask = 0
            blocked = False
            for t in cteams:
                bit = 1 << t
                if prev & bit:
                    blocked = True
                    break
                cmask |= bit
            if blocked:
                continue
            nmask = mask
            for i in chosen:
                nmask &= ~(1 << i)
            state = (nmask, cmask)
            if state not in dist:
                dist[state] = d + 1
                q.append(state)
        if prev:  # 空波间隔
            state = (mask, 0)
            if state not in dist:
                dist[state] = d + 1
                q.append(state)
    raise AssertionError("oracle 找不到方案")


# ---------- 固定场景 ----------

def test_empty_roster_returns_no_waves():
    assert schedule_waves([]) == []
    assert dp_waves([]) == []
    assert lower_bound_waves([]) == 0


def test_all_distinct_teams_packs_three_per_wave():
    players = [P(i, f"T{i}") for i in range(6)]
    waves = schedule_waves(players)
    assert len(waves) == 2  # 下界 ceil(6/3)=2，贪心即达下界
    assert validate_schedule(players, waves) == []
    assert [len(w) for w in waves] == [3, 3]


def test_single_team_four_needs_three_empty_gaps():
    players = [P(i, "A") for i in range(4)]
    waves = schedule_waves(players)
    assert len(waves) == 7  # A 在 1,3,5,7 波，中间三波为空
    assert team_sequence(waves) == [["A"], [], ["A"], [], ["A"], [], ["A"]]
    assert validate_schedule(players, waves) == []
    # 同队按报到顺序
    assert [w[0]["id"] for w in waves if w] == [0, 1, 2, 3]


def test_single_team_twelve_hits_cap_worst_case():
    players = [P(i, "A") for i in range(12)]
    waves = schedule_waves(players)
    assert len(waves) == 23  # 12 名同队 -> 2*12-1
    populated = [wi for wi, w in enumerate(waves, 1) if w]
    assert populated == list(range(1, 24, 2))
    assert sum(1 for w in waves if not w) == 11
    assert validate_schedule(players, waves) == []


def test_mixed_teams_known_optimal_pattern():
    # 报到顺序：A A A A B B B C（交错）
    players = [
        P(0, "A"), P(1, "A"), P(2, "A"), P(3, "A"),
        P(4, "B"), P(5, "B"), P(6, "B"), P(7, "C"),
    ]
    waves = schedule_waves(players)
    assert len(waves) == 7  # 下界 max(ceil(8/3)=3, A:7, B:5)
    assert team_sequence(waves) == [
        ["A", "B", "C"], [], ["A", "B"], [], ["A", "B"], [], ["A"],
    ]
    assert validate_schedule(players, waves) == []
    # 波内名单按报到顺序（下标升序）
    assert [p["id"] for p in waves[0]] == [0, 4, 7]
    assert [p["id"] for p in waves[2]] == [1, 5]


def test_prefix_last_called_wave_forces_boundary_gap():
    # 历史最后一波含 A；当前池只有两名 A -> 新表首波必须为空
    players = [P(1, "A"), P(2, "A")]
    waves = schedule_waves(players, prefix_teams=["A"])
    assert len(waves) == 4
    assert team_sequence(waves) == [[], ["A"], [], ["A"]]
    assert validate_schedule(players, waves, prefix_teams=["A"]) == []


def test_prefix_with_team_absent_from_pool_is_ignored():
    players = [P(0, "A"), P(1, "A")]
    waves = schedule_waves(players, prefix_teams=["GHOST"])
    assert len(waves) == 3
    assert team_sequence(waves) == [["A"], [], ["A"]]


def test_prefix_empty_wave_imposes_no_restriction():
    players = [P(0, "A"), P(1, "A")]
    assert schedule_waves(players, prefix_teams=[]) == schedule_waves(players)


def test_every_output_respects_cap_and_adjacency():
    rng = random.Random(7)
    for _ in range(100):
        n = rng.randint(1, 12)
        nteams = rng.randint(1, 5)
        players = [P(i, f"T{rng.randrange(nteams)}") for i in range(n)]
        prefix = [f"T{rng.randrange(nteams)}"] if rng.random() < 0.5 else ()
        waves = schedule_waves(players, prefix)
        assert validate_schedule(players, waves, prefix) == []
        for w in waves:
            assert len(w) <= WAVE_CAP


def test_validate_detects_adjacent_same_team():
    players = [P(0, "A"), P(1, "A")]
    bad = [[players[0]], [players[1]]]  # 相邻两波同队
    problems = validate_schedule(players, bad)
    assert any("相邻" in p and "A" in p for p in problems)


def test_greedy_and_dp_both_valid_and_oracle_optimal_random():
    rng = random.Random(2024)
    for trial in range(200):
        n = rng.randint(1, 8)
        nteams = rng.randint(1, min(4, n))
        players = [P(i, f"T{rng.randrange(nteams)}") for i in range(n)]
        prefix = [f"T{rng.randrange(nteams)}"] if rng.random() < 0.5 else []
        expected = oracle_min_waves(players, prefix)

        for fn in (schedule_waves, dp_waves, greedy_waves):
            waves = fn(players, prefix)
            assert validate_schedule(players, waves, prefix) == []
            if fn is not greedy_waves:
                # 公开入口与精确 DP 都必须达到预言机最优波数
                assert len(waves) == expected, (trial, fn.__name__, len(waves), expected)
        # 贪心可能非最优，但绝不超过 DP（DP 是最优）
        assert len(greedy_waves(players, prefix)) >= expected


def test_lower_bound_never_exceeds_optimum():
    rng = random.Random(99)
    for _ in range(100):
        n = rng.randint(1, 12)
        nteams = rng.randint(1, 6)
        players = [P(i, f"T{rng.randrange(nteams)}") for i in range(n)]
        prefix = [f"T{rng.randrange(nteams)}"] if rng.random() < 0.5 else []
        lb = lower_bound_waves(players, prefix)
        assert lb <= len(schedule_waves(players, prefix))
