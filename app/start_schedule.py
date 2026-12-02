"""起跑波次排表纯算法（无 Web / 数据库依赖）。

业务规则（对应任务说明）：

- 每波最多 ``WAVE_CAP`` 人；
- 同队每波至多 1 人；
- 相邻两波不能出现同队 —— 即同队两次出发所占用的波序差至少为 2
  （“隔一波出发”，中间那波可以是别的队，也可以是空波）；
- 有必要时允许插入空波来制造间隔（例如某队报到人数很多）；
- 同队选手按报到顺序出发：第 k 个报到的同队选手，进入该队第 k 个被分配的波；
- 在全部约束下排出**最少波数**（空波也计作一波）。

历史间隔：``prefix_teams`` 是“已叫序列中最后一波”所含的队名集合。
新表第 1 波与该波在全局波序上相邻，所以新表第 1 波不得包含其中任何队。
已叫过的名单与空波都作为既成波位留存，间隔据此计算；本模块只需要最后
一波的队名集合——相邻约束是局部的，更早的波已被中间波隔开。

输入 ``players`` 必须按报到顺序排列；每个元素是映射，取 ``team_name``
（或 ``team``）作为队名，可用 ``id`` / ``card_no`` 标识。

算法：对“各队已安排人数 + 上一波仍可能影响本波的队集合”做记忆化最短波数
DP。每一步枚举当前波的合法子集（队首选手，见下），在最优波数路径上按
确定性偏好重建。n <= 12，状态空间很小。
"""
from __future__ import annotations

from functools import lru_cache
from typing import Iterable, Sequence

WAVE_CAP = 3


def team_of(player: dict) -> str:
    """取选手队名（兼容测试里的 ``team`` 键与库里的 ``team_name`` 键）。"""
    return str(player.get("team_name", player.get("team", ""))).strip()


def enumerate_choices(progress, prev_mask, team_count, members):
    """枚举当前这一波的所有合法选择。

    参数：
    - ``progress[t]``：第 t 队已安排人数；
    - ``prev_mask``：上一波所含、且现在仍有未安排选手的队的位掩码
      （已整队安排完的队不会再出现在本波，调用方已把它们从掩码中剔除）；
    - ``members[t]``：第 t 队选手在 ``players`` 中的下标列表（报到顺序）。

    返回列表，每项为 ``(chosen_indices, chosen_mask, new_progress)``：
    - ``chosen_indices``：本波放入的选手下标元组（升序），空波为 ``()``；
    - ``chosen_mask``：本波队名的位掩码，空波为 ``0``；
    - ``new_progress``：各队已放人数的新元组。

    因为同队按报到顺序出发，每个队当前只有“最靠前且未安排”的那名选手
    （队首）有资格进入本波；选队首即推进该队进度。
    """
    eligible = []  # (队下标, 选手下标)
    for t, done in enumerate(progress):
        if done < len(members[t]):
            eligible.append((t, members[t][done]))

    choices = []
    m = len(eligible)
    # mask 从 1 开始：非空选择；空波由下面的显式分支给出
    for mask in range(1, 1 << m):
        if mask.bit_count() > WAVE_CAP:
            continue
        chosen_t = []
        chosen_idx = []
        chosen_mask = 0
        ok = True
        for k, (t, pid) in enumerate(eligible):
            if mask & (1 << k):
                bit = 1 << t
                if chosen_mask & bit:  # 理论不会（每个队只有一个队首候选）
                    ok = False
                    break
                if prev_mask & bit:  # 与上一波同队 -> 相邻同队，禁止
                    ok = False
                    break
                chosen_t.append(t)
                chosen_idx.append(pid)
                chosen_mask |= bit
        if not ok:
            continue
        new_progress = list(progress)
        for t in chosen_t:
            new_progress[t] += 1
        choices.append((
            tuple(sorted(chosen_idx)),
            chosen_mask,
            tuple(new_progress),
        ))

    # 空波：上一波还有“未走完的队”时，空波是合法的间隔手段；若上一波为空、
    # 或上一波的队都已整队走完（对本波已无约束），再插空波只会增加波数，
    # 不可能出现在最优解里，故不枚举，也避免 “空波 -> 空波” 的自环。
    if prev_mask:
        choices.append(((), 0, progress))
    return choices


def lower_bound_waves(players: Sequence[dict], prefix_teams: Iterable[str] = ()) -> int:
    """最少波数的通用下界：

    - 容量：``ceil(n / 3)``；
    - 单队间隔：某队有 k 人待排且不在历史最后一波中时，k 个互不相邻波位
      至少占到第 ``2k-1`` 波；若该队在历史最后一波中（新表首波与其相邻），
      第一个可用波位是第 2 波，至少占到第 ``2k`` 波。
    """
    from collections import Counter

    counts = Counter(team_of(p) for p in players)
    prefix = {str(t).strip() for t in prefix_teams if str(t).strip()}
    lb = (len(players) + WAVE_CAP - 1) // WAVE_CAP
    for team, k in counts.items():
        lb = max(lb, 2 * k if team in prefix else 2 * k - 1)
    return lb


def _build_index(players: Sequence[dict]):
    """建立 队名->下标、队->选手下标列表（players 须按报到顺序）。"""
    team_members: dict[str, list[int]] = {}
    for i, p in enumerate(players):
        team_members.setdefault(team_of(p), []).append(i)
    teams = list(team_members.keys())
    team_index = {t: i for i, t in enumerate(teams)}
    members = [team_members[t] for t in teams]
    sizes = tuple(len(m) for m in members)
    return teams, team_index, members, sizes


def _prefix_mask(teams, team_index, prefix_teams) -> int:
    mask = 0
    for raw in prefix_teams:
        t = str(raw).strip()
        if t in team_index:  # 当前名单已没有的历史队不可能再冲突
            mask |= 1 << team_index[t]
    return mask


def _active_mask(sizes, progress: tuple[int, ...]) -> int:
    return sum(1 << t for t, done in enumerate(progress) if done < sizes[t])


def greedy_waves(players: Sequence[dict], prefix_teams: Iterable[str] = ()) -> list[list[dict]]:
    """确定性贪心构造：每一步在合法选择中取人数最多、下标字典序最小的一波。

    结果一定合法（选择都经过约束枚举），但不保证波数最少；调用方用
    ``lower_bound_waves`` 判定它是否已达下界（即最优），否则改用 DP。
    """
    players = list(players)
    n = len(players)
    if n == 0:
        return []
    teams, _team_index, members, sizes = _build_index(players)
    prefix_mask = _prefix_mask(teams, {t: i for i, t in enumerate(teams)}, prefix_teams)
    progress = tuple(0 for _ in teams)
    prev_mask = prefix_mask
    waves: list[list[dict]] = []
    safety = 0
    while sum(progress) < n:
        choices = enumerate_choices(progress, prev_mask, len(teams), members)
        choices.sort(key=lambda c: (-len(c[0]), c[0]))
        chosen_idx, chosen_mask, new_progress = choices[0]
        waves.append([players[i] for i in chosen_idx])
        progress = new_progress
        prev_mask = chosen_mask & _active_mask(sizes, progress)
        safety += 1
        if safety > 4 * n + 10:
            raise RuntimeError("贪心排表超出安全步数")
    return waves


def dp_waves(players: Sequence[dict], prefix_teams: Iterable[str] = ()) -> list[list[dict]]:
    """记忆化最短波数 DP + 确定性重建，保证波数最少。"""
    players = list(players)
    n = len(players)
    if n == 0:
        return []

    teams, _team_index, members, sizes = _build_index(players)
    team_count = len(teams)
    prefix_mask = _prefix_mask(teams, {t: i for i, t in enumerate(teams)}, prefix_teams)
    start_progress = tuple(0 for _ in teams)

    @lru_cache(maxsize=None)
    def min_rest(progress: tuple[int, ...], prev_mask: int) -> int:
        """从状态 (各队已放人数, 上一波约束掩码) 到全部放完所需的最少波数。"""
        if sum(progress) == n:
            return 0
        best = None
        for _idx, chosen_mask, new_progress in enumerate_choices(
            progress, prev_mask, team_count, members
        ):
            # 只把“本波出场且下一波仍有该队选手”的队留作相邻约束
            next_prev = chosen_mask & _active_mask(sizes, new_progress)
            cost = 1 + min_rest(new_progress, next_prev)
            if best is None or cost < best:
                best = cost
        # 总有合法选择（prev 为 0 时可选任一队首；prev 非 0 时至少可排空波）
        return best  # type: ignore[return-value]

    total = min_rest(start_progress, prefix_mask)
    if total is None:  # 理论不可达，防御
        raise RuntimeError("排表失败：找不到合法波次方案")

    # 在“每一步都达到全局最优波数”的选择中，按确定性偏好重建：
    # 优先把波填满（人数多），同人数时取报到下标字典序最小的名单。
    waves: list[list[dict]] = []
    progress = start_progress
    prev_mask = prefix_mask
    safety = 0
    while sum(progress) < n:
        candidates = []
        for chosen_idx, chosen_mask, new_progress in enumerate_choices(
            progress, prev_mask, team_count, members
        ):
            next_prev = chosen_mask & _active_mask(sizes, new_progress)
            if 1 + min_rest(new_progress, next_prev) == min_rest(progress, prev_mask):
                candidates.append((chosen_idx, chosen_mask, new_progress, next_prev))
        if not candidates:  # 防御
            raise RuntimeError("排表重建失败")
        candidates.sort(key=lambda c: (-len(c[0]), c[0]))
        chosen_idx, _chosen_mask, new_progress, next_prev = candidates[0]
        waves.append([players[i] for i in chosen_idx])
        progress = new_progress
        prev_mask = next_prev
        safety += 1
        if safety > 4 * n + 10:
            raise RuntimeError("排表重建超出安全步数")
    return waves


def schedule_waves(
    players: Sequence[dict],
    prefix_teams: Iterable[str] = (),
) -> list[list[dict]]:
    """返回最少波数的波次名单；每个波是选手映射列表（按报到顺序），空波为 ``[]``。

    先走“下界 + 确定性贪心”快速路径：贪心波数等于下界时即为最优；
    否则用精确 DP 求解。两条路径都满足全部硬约束。
    """
    players = list(players)
    if not players:
        return []
    lb = lower_bound_waves(players, prefix_teams)
    greedy = greedy_waves(players, prefix_teams)
    if len(greedy) == lb:
        return greedy
    return dp_waves(players, prefix_teams)


def validate_schedule(
    players: Sequence[dict],
    waves: Sequence[Sequence[dict]],
    prefix_teams: Iterable[str] = (),
) -> list[str]:
    """校验排表结果，返回违规说明列表（空列表表示完全合法）。供测试/自检使用。

    假设 ``waves`` 中的选手对象来自传入的 ``players``（``schedule_waves``
    的返回满足这一点），用对象 id 建立“选手 -> 波序”映射。
    """
    problems: list[str] = []

    # 每名选手恰好出现一次（按对象 id）
    wave_no_of: dict[int, int] = {}
    for wi, w in enumerate(waves, start=1):
        if len(w) > WAVE_CAP:
            problems.append(f"第 {wi} 波人数 {len(w)} 超过 {WAVE_CAP}")
        teams_in_wave = [team_of(p) for p in w]
        if len(set(teams_in_wave)) != len(teams_in_wave):
            problems.append(f"第 {wi} 波出现同队多人：{teams_in_wave}")
        for p in w:
            pid = id(p)
            if pid in wave_no_of:
                problems.append(f"选手 {p.get('id', p.get('card_no'))} 被重复安排")
            wave_no_of[pid] = wi

    if len(wave_no_of) != len(players):
        problems.append(
            f"波次名单人数 {len(wave_no_of)} 与报到名单人数 {len(players)} 不一致（有遗漏）"
        )

    # 相邻波不得同队；首波还要避开历史最后一波
    prev = frozenset(str(t).strip() for t in prefix_teams if str(t).strip())
    for wi, w in enumerate(waves, start=1):
        cur = frozenset(team_of(p) for p in w)
        overlap = cur & prev
        if overlap:
            problems.append(
                f"第 {wi} 波与相邻的上一波同队（相邻两波不能有同队）：{sorted(overlap)}"
            )
        prev = cur

    # 同队按报到顺序出发：该队第 k 个报到者所在波必须严格早于第 k+1 个
    team_member_positions: dict[str, list[int]] = {}
    for i, p in enumerate(players):
        team_member_positions.setdefault(team_of(p), []).append(i)
    for t, idxs in team_member_positions.items():
        wave_numbers = [wave_no_of.get(id(players[i])) for i in idxs]
        if any(w is None for w in wave_numbers):
            continue  # 遗漏已在上面报告
        if wave_numbers != sorted(wave_numbers) or len(set(wave_numbers)) != len(wave_numbers):
            problems.append(f"队 {t} 未按报到顺序出发，或同队进入同一波：{wave_numbers}")
    return problems
