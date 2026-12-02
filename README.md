# 定向赛补判台（Flask + SQLite）

定向赛指卡漏记时，裁判依据控制站保留的备份读数进行补判的 Web 页面。
读数与裁决全部落 SQLite，通过 Docker Compose 启动。
另含**起跑检录与波次叫号**模块：`/checkin` 检录页（按卡号登记队名、上限 12 人）
与 `/start` 发令叫号台（最少波数、同队隔波、交错叫号与过期退回）。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:8000
```

数据库保存在命名卷 `judging-data`（容器内 `/data/judging.db`），重建容器不丢数据。

本地开发（无 Docker 时）：

```bash
pip install -r requirements.txt
python run.py        # http://127.0.0.1:5000，SQLite 落在 ./data/judging.db
```

## 业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 录入一条路线的站号顺序，允许重过同站 | `/course` 页保存有序站号到 `course_control(position, station)`，站号可重复 |
| 按卡号分别录入指卡、站点备份读数，均带编号/站号/发令后秒数 | 每卡两类读数入 `reading` 表；编号按“卡+来源”各自递增且唯一 |
| 可跳过多余读数 | 贪心匹配只挑需要的读数，未使用的在裁决页列为“被跳过的多余读数” |
| 各次过站须用不同读数、时间严格递增 | `app/matching.py` 贪心匹配，秒数相等的读数不能连续认定；跨来源拼接显式去重 |
| 指卡凑不齐时，列出“单条即可补齐”的备份及可补站次，裁判选一项确认 | `backup_suggestions()` 对每条备份逐站次做前后缀可行性演算，页面逐行给出确认按钮 |
| 读卡员补录时裁判仍可核对确认 | 录入与裁决分离；确认时**始终重查库内最新读数**，不依赖页面旧状态 |
| 指卡已够用 / 所选备份不能补在指定站次 → 退回 | `adjudicate` 路由分别退回并写 `adjudication_log`（reject） |
| 每卡只能确认一次 | `verdict.card_no` 唯一；再次确认一律退回 |
| 确认后可查所用备份和站次 | 裁决留痕页 `/cards/<卡号>/verdict` + 首页一览 + 操作日志 |

### 裁决算法（`app/matching.py`）

1. **指卡单源匹配**：读数按（秒数, id）排序，沿路线顺序贪心取站号相同且秒数严格递增的读数。
   贪心在此可行：尽早取走当前站号的读数，不会让后续站次少掉可行选择。
2. **单备份补齐建议**：对备份读数 b 与候选站次 p，分别检验
   前缀（站次 1..p-1）能否全部用 `秒数 < b` 的指卡读数凑齐、
   后缀（站次 p+1..n）能否全部用 `秒数 > b` 的指卡读数凑齐。
   两条同时成立才建议；同一条备份能补多个站次时分行列出。
3. **确认**：按最新库内读数重算；纯指卡可行则直接确认，否则只接受建议列表内的
   （备份 id, 站次）组合，杜绝旧页面提交失效选择。

### 角色

页面右上角在 **读卡员 / 裁判** 间切换（存 session，仅用于界面与按钮门禁，非认证）：

- 读卡员：录入指卡与备份读数、查看核对信息，确认按钮禁用且后端拒绝；
- 裁判：可执行确认/退回，所有动作写裁决日志。

## 起跑检录与波次叫号（起点叫号）

起点叫号要求同队选手“隔一波出发”，避免刚进赛道就跟跑。该模块与补判台共用
同一张 `card` 指卡表与同一个 SQLite 库，导航栏新增 **🏁 起跑检录** 与
**📣 发令叫号** 两个入口。

### 页面与接口

| 入口 | 说明 |
| --- | --- |
| `GET /checkin` | 起跑检录页：按**既有卡号** + 队名登记报到；卡号用 datalist 提示已建指卡；展示 12 人名额进度、未叫号名单、留存的已叫波/空波与日志 |
| `POST /checkin/register` | 表单检录（PRG 回 `/checkin`，flash 提示） |
| `GET /start` | 发令员叫号台：当前生效表的逐波名单，只有“下一波”有叫号按钮 |
| `POST /start/schedule` | 排表 / 按最新名单重排（作废旧表未叫波，已叫波永久留存） |
| `POST /start/call` | 叫表上的下一波；表单带 `table_id` 与 `called_count` 游标 |
| `GET /api/start/state` | 全量状态快照（名额、名单、生效表、历史、日志） |
| `POST /api/checkin/register`、`POST /api/start/schedule`、`POST /api/start/call` | 与表单同语义的 JSON 接口（错误返回 `{error, message}` 与 4xx） |

### 业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 按现有卡号登记队名 | `start_checkin.card_no` 外键引用 `card`；卡号不存在一律退回并提示先建卡；同卡未叫号前唯一（部分唯一索引 + 服务层双检），叫过后可再次检录 |
| 最多 12 名已报到未叫号 | 仅 `status<>'called'` 计入名额；检录时 `waiting_count>=12` 拒绝（`cap_full`）；叫号后选手转 `called` 自动腾名额 |
| 每波最多 3 人；同队每波最多 1 人；相邻两波不能有同队 | `app/start_schedule.py` 的波次枚举硬约束；`validate_schedule()` 可独立复核 |
| 最少波数 + 各波名单 | 精确记忆化 DP（状态：各队已安排人数 + 上一波队掩码）求最短波数；另有“下界（容量 + 单队 2k/2k−1 间隔）+ 确定性贪心”快速路径，贪心达下界即最优，否则走 DP；500 组随机小例与独立 BFS 预言机交叉核对一致 |
| 有必要可排空波 | 空波作为合法波次参与计数与重建（如单队 12 人需 23 波、其中 11 个空波）；空波同样可叫号、留痕 |
| 同队按报到顺序出发 | 每队只允许“队首（最早未安排成员）”进入当前波；重建时波内按报到序排列 |
| 排表期间仍可检录 | 检录接口与页面始终可用；新检录以 `registered` 状态存在，不改动生效表 |
| 发令员只能叫表上的下一波 | 叫号服务只取生效表第一条 `planned` 波；页面后续波按钮禁用；接口没有“指定波号”参数 |
| 名单或已叫波次变了 → 退回旧表叫号、提示重排、不消耗波次 | 叫号前校验：提交的 `table_id` 非当前表（`stale_sheet`）、表后出现新检录（名单脏）、`called_count` 游标与库内不符（并发/重复提交）；任一命中只写 `call_reject` 日志并返回 409，**不更新任何波状态、不分配 call_seq**，提示重新排表 |
| 叫过的名单和空波留存，后续排表按它们算间隔 | `start_wave`/`start_wave_entry` 永久保存 `called` 波（含 `is_empty=1` 的空波）与队名/卡号快照，全局 `call_seq` 排序；重排时取最后一条已叫波的队集合作为新表首波的相邻前缀（最后一波为空则无前缀限制）；旧表未叫波置 `discarded` 留痕但不参与间隔 |

典型交错流程（`tests/test_start_app.py::test_interleaved_checkin_call_reschedule_history_spacing`
完整覆盖）：A×3+B×2 排 5 波 → 叫第 1 波与第 2 空波 → 新到 A4 → 旧表第 3 波叫号被退回
（波次不消耗）→ 重排 v2（前缀为空，因为最后已叫的是空波）→ 叫 v2 第 1 波（含 A、B）
→ 再到 A5 → 再次退回并重排 v3；v3 池为 A3/A4/A5，因历史最后一波含 A，首波必须为空，
最终 6 波 `[空, A3, 空, A4, 空, A5]`；9 条已叫波（含 4 空波）与 2 次退回、2 次重排全部留痕。

### 启动检录页

```bash
docker compose up --build
# 检录页 http://localhost:8000/checkin
# 发令叫号台 http://localhost:8000/start
```

数据库仍在命名卷 `judging-data`（容器内 `/data/judging.db`），新旧表由
`CREATE TABLE IF NOT EXISTS` 幂等升级，重建容器不丢检录与叫号记录。

## 测试

```bash
pip install pytest
python -m pytest tests/ -q
```

- `tests/test_matching.py`：算法单元测试（重站、跳读、同秒严格递增、乱序录入、
  备份补首/中/末站次、错误时间窗、同秒备份拒绝等）。
- `tests/test_app.py`：Flask 端到端测试（建路线/建卡/录入/角色门禁/确认/退回/
  补录后旧选择失效/编号唯一/日志留痕/每卡一次）。
- `tests/test_start_schedule.py`：波次算法测试（容量/同队/相邻/顺序/空波/最少波数；
  内置独立 BFS 预言机对 200 组随机实例交叉核对最优波数；12 名同队 → 23 波等边界）。
- `tests/test_start_app.py`：检录页/叫号台端到端（既有卡号校验、重复检录、12 人上限
  与叫号释放、表单契约、下一波门禁、游标过期/旧表退回不消耗波次、空波叫号留存、
  检录-叫号-重排交错与历史间隔前缀、JSON API）。

当前全套：`python -m pytest tests/ -q` → **48 passed**（原 22 + 新增 26：
排表算法 12、检录/叫号端到端 14）。

## 目录

```
app/
  __init__.py          应用工厂（注册 main 与 start 两个蓝图）
  db.py                SQLite 连接与建表（补判表 + 检录/表/波/条目/日志表）
  matching.py          匹配、备份建议、完整裁决演算（纯函数，无 Web 依赖）
  routes.py            补判路由与裁决事务
  start_schedule.py    起跑波次排表纯算法（下界+贪心快路径 / 精确 DP / 校验器）
  start_service.py     检录、排表、叫号的服务层与状态快照（含过期退回语义）
  start_routes.py      /checkin、/start 页面与 /api/start、/api/checkin JSON 接口
  templates/           补判页面 + checkin.html（检录页）+ start.html（叫号台）
tests/                 单元 + 端到端测试（含 test_start_schedule / test_start_app）
Dockerfile, docker-compose.yml, wsgi.py, run.py
```

## 待补 / 已知边界

- 角色切换只是 session 标志，没有登录认证与权限体系；正式使用需加账号登录。
  起跑检录/叫号接口当前不做角色门禁（与路线设置、建卡一致），“只能叫下一波”由
  服务端波序保证；若需要“仅发令员可叫号”，可把 `/start/call`、`/start/schedule`
  接到现有角色体系并新增 `starter` 角色。
- 本机环境没有 Docker 守护进程（无 docker 二进制 / `/var/run/docker.sock`），
  镜像未在本机实际 `docker compose up` 构建运行；已用 Compose v2.32.4
  `docker-compose config` 校验编排（RC=0，端口/构建上下文/卷正确），并用与
  Dockerfile 完全相同的 gunicorn 命令（`gunicorn --bind 0.0.0.0:8000
  --workers 1 --threads 4 wsgi:app`，gunicorn 23.0.0）本地起服务，走完
  建卡→检录→排表→叫号→过期退回→页面渲染的 HTTP 冒烟。
- 12 人上限在服务层“计数 + 插入”，依赖单 worker + SQLite 写串行；若未来多
  worker 或高并发检录，可加 `BEGIN IMMEDIATE` 或数据库触发器兜底。
- 暂未提供“撤销报到/退赛”入口（需求未要求）；误检录可直接在库内处理，
  后续可加仅对 `registered` 状态开放的撤销动作，并把名单变化纳入失效判定。
- 秒数按整数处理；若需要毫秒级精度，需把 `seconds` 改为 REAL 并同步调整校验。
- 没有分页与并发编辑保护；SQLite 单 worker + WAL 适合小规模补判台/检录台场景。
