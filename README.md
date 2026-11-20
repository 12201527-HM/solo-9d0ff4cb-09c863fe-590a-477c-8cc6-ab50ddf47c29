# 链路代价分批调整离线预检 / 机房端口台账

服务包含两部分：

1. **链路代价分批调整离线预检**：提交连通路由拓扑、每条双向链路的新旧两版
   正整数代价、目标路由器和覆盖全部路由器的分批计划，逐批判断错峰切换过程中
   是否可能出现转发环路。
2. **机房端口台账**：登记各设备端口与初始连线，巡检后按台账版次提交核实结果，
   相互牵连的端口成组校验、整组生效，支持当前接线、历史版次与供路由预检使用的
   设备链路端点查询。

# 一、端口台账

## 版次与成组规则

- `POST /ledger/init` 登记设备、端口与初始连线，生成**版次 1**；未出现在初始
  连线中的端口按空口登记。台账只允许初始化一次，重复登记返回 409。
- 每次巡检提交（`POST /ledger/inspections`）必须携带**所依据的台账版次**
  `base_revision`，对每个查过的端口上报对端（`peer`）或空口（`peer: null`）。
- **相互牵连的端口成组**：取依据版次的旧连线与本次上报连线的并集，按无向
  连通分量分组。上报端口在旧版次上的对端、上报连线的对端都会并入同一组；
  未被本次巡检波及的端口不产生组，现行接线保持不变。
- 一个组**整组生效**当且仅当同时满足：
  1. 组内每个端口都已上报，且上报为空口，或与对端**互报**（双方都指向对方；
     一端报空口时另一端不得仍指向它）；
  2. 组内每个端口自依据版次起**从未改接**（`last_changed_revision` 不大于
     依据版次）；
  3. 互报的目标端口未被组外的更新版次接线占用。
- 未通过的组**保留现行接线**，响应中列出待补查端口（`pending`：未查、对端
  未回报、双方不一致或对端已被组外占用）与已改接端口（`rewired`）；其余
  合格组照常生效。
- 仅当至少一个合格组带来实际接线变化时才生成**新版次**，逐版保留接线快照；
- 仅核对现状、无变化的合格组记为 `confirmed`，不产生新版次。
- 并发提交在存储层串行化处理，规则完全相同；所有查询只能读到整组生效后的
  已提交接线。SQLite 文件落盘，**重启后仍可按任意旧版次提交**。

## 接口一览（均在 `/docs` 可交互操作）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/ledger/init` | 登记设备端口与初始连线，生成版次 1 |
| GET | `/ledger/revisions` | 版次列表与当前最新版次 |
| GET | `/ledger/revisions/{revision}` | 指定版次的接线快照与空口端口 |
| GET | `/ledger/wiring` | 当前生效接线（仅整组生效后的接线） |
| GET | `/ledger/topology` | 供路由预检使用的设备链路端点 |
| POST | `/ledger/inspections` | 按依据版次提交巡检结果，成组校验 |
| GET | `/ledger/inspections` | 历次巡检提交记录 |
| GET | `/ledger/inspections/{id}` | 单次提交的上报明细与分组结论 |

`GET /ledger/topology` 返回当前版次、全部设备、当前生效的链路端点（含端口），
并标注同一对设备间存在多条并行链路的设备对（`duplicate_device_pairs`），供
路由预检在构造拓扑时注意。

### 提交示例

```json
{
  "base_revision": 1,
  "observations": [
    {"device": "SW1", "port": "p1", "peer": null},
    {"device": "SW2", "port": "p1", "peer": null},
    {"device": "SW1", "port": "p3", "peer": {"device": "SW2", "port": "p3"}},
    {"device": "SW2", "port": "p3", "peer": {"device": "SW1", "port": "p3"}}
  ]
}
```

响应（节选）给出每个组的 `status`（`applied` 生效 / `confirmed` 核对无变化 /
`rejected` 保留现行接线）、组内端口、`pending` 与 `rewired` 清单，以及
`new_revision`（无变化时为 `null`）。

## 持久化与并发

- SQLite 单文件，路径由环境变量 `LEDGER_DB_PATH` 覆盖，默认 `./data/ledger.db`；
  Docker Compose 中挂载命名卷 `ledger-data` 到 `/srv/data`。
- 写操作在同一把进程内锁 + 单事务中完成，WAL 模式。单进程部署下并发提交
  严格串行；多 worker 部署时请改用单 worker 或外接数据库（当前未内置）。

# 二、链路代价分批调整离线预检

## 判环模型

对每一批 `k`，切换期间各路由器的可用出边为：

| 路由器所属 | 切换期间可用出边 |
| --- | --- |
| 早于第 `k` 批 | 仅新版下一跳（前一批已全部生效） |
| 晚于第 `k` 批 | 仅旧版下一跳 |
| 第 `k` 批（本批） | **旧版 ∪ 新版**下一跳（设备可按任意顺序切换） |

在该并集转发图中：

- **存在有向环** ⇒ 存在一种错峰切换顺序与下一跳选择使流量兜圈，本批危险；
  环上仅新版可达的出边对应的本批设备，即为构造该环所需的“已切换设备”。
- **不存在有向环** ⇒ 本批切换的任意中间状态（任意已切换子集、任意等价
  下一跳选择）都不可能成环。

该等价关系由随机小拓扑暴力枚举（枚举全部切换子集 × 全部下一跳组合）
回归测试守护，见 `tests/test_api.py::test_union_lemma_against_bruteforce`。

下一跳由 Dijkstra 最短距离推导：无向边 `(u, v, w)` 上，`v` 是 `u` 的下一跳
当且仅当 `dist(u) == w + dist(v)`，等号成立的邻居全部纳入等价下一跳集合。

## 目录结构

```
app/
  main.py      FastAPI 入口（/、/health、/precheck、/docs、台账路由挂载）
  core.py      Dijkstra、下一跳集合、并集图与三色 DFS 找环
  models.py    预检请求/响应模型与输入校验
  ledger/      端口台账子包
    models.py  台账请求/响应模型与输入校验
    store.py   SQLite 持久化、成组判定与事务化提交
    routes.py  /ledger/* HTTP 路由
tests/         pytest 自测（预检 + 台账，含并发与重启持久化）
examples/      可直接提交的示例请求
Dockerfile
docker-compose.yml
requirements.txt
```

## 启动（Docker Compose）

```bash
docker compose up --build
```

- 交互式文档：<http://localhost:8000/docs>
- 健康检查：`GET http://localhost:8000/health`
- 台账数据保存在 Docker 命名卷 `ledger-data` 中，`docker compose down` 后
  重新 `up` 版次与提交记录仍在。

无 Docker 时本地运行：

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 预检请求格式

```json
{
  "target": "T",
  "links": [
    {"a": "T", "b": "A", "old_cost": 10, "new_cost": 30},
    {"a": "T", "b": "B", "old_cost": 20, "new_cost": 20},
    {"a": "A", "b": "B", "old_cost": 1, "new_cost": 1}
  ],
  "batches": [["A", "B", "T"]]
}
```

约束（违反返回 HTTP 422）：

- 代价为正整数；不允许自环、重复链路；拓扑必须连通。
- 分批计划覆盖所有路由器且不重不漏；单批最多 **50** 台；不允许空批次。
- 批次顺序即切换顺序，前一批全部生效后才进入下一批。

## 自测

```bash
pip install -r requirements.txt pytest httpx
python -m pytest -q
```

预检部分覆盖：同批错峰成环、等价路径并集成环、安全多批次、第二批才成环、
单批 50 台上限等输入校验、断链拒绝、单路由器拓扑、结果确定性，以及 40 组
随机拓扑的并集判环 vs 全状态暴力枚举对照。

台账部分覆盖：初始化与重复登记、并集连通分量分组、互报/空口/单边上报/
冲突上报判定、合格组与不合格组混合提交、已改接端口拒绝、旧版次提交、
版次快照不可变、预检端点隔离未通过组、并发同组竞争与并发不牵连双组、
重启持久化后按旧版次提交等。

## 复杂度

预检：每批构造并集图 `O(V+E)` 后做一次 `O(V+E)` 的确定性找环，共 `B` 批；
两次 Dijkstra 为 `O((V+E) log V)`。整体约 `O((V+E) log V + B(V+E))`。

台账：一次提交的分组与逐端口校验为 `O(P)`（P 为涉及端口数），写库在单
事务内完成；查询均为版次快照上的线性扫描。
