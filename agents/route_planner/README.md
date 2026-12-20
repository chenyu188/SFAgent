# 配送规划智能体（route_planner）

> **2026-12-19 修订**：`simulate()` 已按 B3 计入每趟装载准备时间（180 秒 + 每件 12 秒），返站时间包含最后一单服务后步行回接入点；Agent 1/2/3 均要求整趟在班次/运营窗口内完成（E17）。未来可用运力（如 10:00 才开始运营的无人车）可进入等待候选（E14）。最新变更见根目录 `MODIFICATION_STATUS.md`。

文件：`agents/route_planner/plan_agent.py`

职责：给定一批待派订单，为每个派送员 / 无人车生成完整的**多件装载 + 多趟次 + 路网多停靠点**配送方案：装哪些件、按什么顺序送、每段走哪条路、几点到、剩余时效多少。复用 `agents/takeover_judge/judge_agent.py` 的数据加载与内置 Dijkstra。

## 功能

1. **运力池**：按日期筛选在线、工作日（`work_days`）、片区（`service_areas`）匹配的人工派送员和无人车；班次/运营时间从 `config/couriers.json`、`config/vehicles.json` 读取。
2. **装载容量**：单趟不超过 `capacity_orders`（电动车 40 件、步行 15 件、无人车 36 格口）；达到容量则返回网点 `ST` 补货开下一趟，全天不超过 `daily_max_orders`。
3. **路网路径**：每段行程都用 Dijkstra 沿 `data/map/hit_station_map.json` 的路网计算（按 `config/routing.json` 的通行模式过滤道路），不采用直线；到点后按 `connector_edges` 步行接驳。
4. **同点位合并**：同一地图点位的多件订单合并为一个停靠点，只算一次行驶与一次 4 分钟服务（车辆为到接入节点后人工接驳）。每趟开始前增加 180 秒准备 + 每件 12 秒的装载时长；每趟开始时间 = max(规划起始、班次开始、包裹备齐、上一趟返回) + 装载时长。
5. **时效约束**：每趟出发时刻 = max(规划时刻, 班次/运营开始, 本趟订单最晚 `eligible_at`, 运力空闲时刻)；到站服务完成时刻 ≤ `deadline` 才算不迟到；迟到会被标记 `late: true` 并计入汇总。
6. **规划算法**：订单按 `deadline` 紧急度排序，逐单尝试插入每个可用运力的已有趟次（所有位置 / 同点位合并）或新开一趟；选择标准依次为：总迟到分钟最小 → **无人车优先**（无人车段不计入人工耗时）→ 当日负载率（已排件数/每日上限）最小 → 新增结束时刻最小 → 运力编号（均衡负载）。
   - 多波次滚动：`plan_batch(..., resource_state={"ready_at": {...}, "assigned_today": {...}})`，新趟次不早于上一批回到网点时刻，且当日已排件数计入每日上限与负载率。
7. **未排入订单**：按原因分类（无片区运力、路网不可达、每日上限已满、班次/运营时间约束等）。

## 用法

```bash
# 按波次规划（W1–W6）
python agents/route_planner/plan_agent.py --date 2026-12-15 --wave W1

# 当日全部订单（可配合 --limit 取前 N 单）
python agents/route_planner/plan_agent.py --day --date 2026-12-15 --limit 500

# 指定订单
python agents/route_planner/plan_agent.py --ids SF2600001,SF2600002

# 完整方案写入文件 + 输出完整 JSON
python agents/route_planner/plan_agent.py --date 2026-12-15 --wave W4 --out plan_w4.json --json

# 可选参数
#   --at HH:MM          指定规划起始时刻（默认取本批订单最早 eligible_at）
#   --resources C07,C09,V01   只用指定运力
#   --batch B20261215-W1      按完整批次号过滤
```

### 单票路径推荐 `recommend_for_order(store, order, evaluated_at=None)`

Agent 1 只输出 L1/L2/L3；对 L1/L2 订单由本函数生成**一条路径推荐**（L3 不调用）：
- 起点规则：实时位置（GPS / 位置日志）或任务队列；**在途（车上有货）→ 先送完当前趟全部货物回网点 ST，再从 ST 出发**（`start_position.source="after_current_trip"`，含 `busy_until/busy_remaining_minutes`）
- 排序：可行优先 → 立即可执行优先 → 无人车优先 → 余量降序 → 距离升序；返回 `recommendation{resource_id, name, routing_mode, start_position, distance_m, eta_minutes, eta_at_str, slack_minutes, feasible, return_at, shift_ok, load_minutes, path_nodes, road_names}` 与 `alternatives`（备选摘要）
- CLI：`python agents/route_planner/plan_agent.py --recommend SF2600001 [--at HH:MM]`；或 MCP `route_recommend`、A2A `delivery-plan` 传 `{"dispatch_id":"..."}`、Web `POST /api/recommend`

### 审核退回修订参数（revision）

`plan_batch(store, orders, ..., revision={...})` 供 Agent 3 退回重修时使用：

- `exclude_resources`: `["C07"]` 本轮排除的运力
- `boost_orders`: `["SF2600001", ...]` 提升到最优先排序的订单
- `avoid_order_resources`: `{"SF2600001": ["C02"]}` 指定订单不排给这些运力
- `force_unassign`: `["SF..."]` 剔除不纳入自动规划（留人工）

输出中带 `revision_applied` 记录本轮实际生效的修改指令。

Python 调用：

```python
import sys; sys.path.insert(0, "agents/takeover_judge")
import judge_agent as jj
from plan_agent import plan_batch  # 需同时把 agents/route_planner 加入 sys.path

store = jj.DataStore()
orders = [o for o in store.orders() if o["batch_id"] == "B20261215-W1"]
plan = plan_batch(store, orders)
print(plan["summary"])
```

> 约定：L3 人工接管订单和未通过 L2 确认的订单不应传入；本智能体只规划传入的订单。

## 输出字段（主要）

- `plan_start / plan_start_str`：规划起始时刻；`assumptions`：模型假设
- `summary`：`total_orders`、`assigned_orders`、`unassigned_orders`、`late_orders`、`late_minutes`、`total_trips`、`total_distance_m`、`by_unassigned_reason`
- `resources[]`：每个运力的 `assigned_orders`、`trip_count`、`distance_m`、`late_orders`、`finish_at_str` 与 `trips[]`
  - `trips[]`：`trip_no`、`load`、`depart_at(_str)`、`return_at(_str)`、`distance_m`、`stops[]`、`return_leg`
    - `stops[]`：`seq`、`point_id / point_name / zone_id / access_node`、`order_count / order_ids`、`leg`（`from_node`、`to_node`、`distance_m`、`drive_minutes`、`handoff_minutes`、`path_nodes`、`edge_ids`、`road_names`）、`arrive_at`、`service_start_at`、`service_end_at`、`min_slack_minutes`、`late`、`orders[]`（每单 `dispatch_id`、`dispatch_type`、`deadline`、`slack_minutes`、`late`）
- `unassigned[]`：`dispatch_id`、`point_id`、`reason`

## 当前数据实测（seed=20261215，2026-12-15 周二，全部 10 名派送员 + V01/V02 在班）

| 场景 | 订单数 | 已排 | 未排 | 迟到 | 趟次 | 总里程 | 结束时刻 |
|---|---|---|---|---|---|---|---|
| W1 波次（08:00，统一从网点 ST 出发） | 537 | 537 | 0 | 0 | 18 | 35.4 km | 约 12:00 |
| W4 波次（旧口径，各 home_node 出发） | 738 | 738 | 0 | 0 | 34 | 37.0 km | 约 18:52 |
| 当日全部（旧口径） | 3000 | 1545 | 1455 | 35 | 84 | 132.4 km | 约 19:57 |

- 当日未排原因：`片区运力每日派送上限已满` 1164 单、`班次/运营时间约束下无可插入趟次` 291 单。现有配置全部运力日上限合计约 1590 单，单日 3000 单超出配置运力，属于运力不足而不是算法问题；W1/W4 单波次可全部按时排入。
- W4 波次中步行派送员 C04、C08 也被启用（电动车容量饱和后按耗时最小自然分流）。
- 样例 `--ids SF2600001,...`：SF2600001 排给 C02（EAST_GATE → DORM，94.3 m，08:17:55 到，08:21:55 完成，余量 338.08 分钟）。

## 当前简化与后续可扩展

- 同一停靠点多件订单只计 4 分钟服务时间（简化，可按件数加时间）。
- **所有运力统一从网点 ST 出发、每趟送完回网点 ST 补货**，不再使用 `config/couriers.json` 里的 `home_node`（该字段仅保留为历史配置）；仍为静态批次规划，未按实时位置做中途改派（Agent 1 的 ETA 已使用实时位置）。
- 未与接管判定智能体自动串联：需要调用方先取 `judge_order(...)["level"] != "L3"` 且已确认的订单传入 `plan_batch`。
- 车辆候选的送达由末端人工接驳（接入节点到点位按 80 m/min 步行），未单独安排接驳员。
