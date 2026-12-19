# 接管判定智能体（Takeover Judge Agent）

> **2026-12-19 修订**：本文件下方部分历史“实测”数字基于旧口径。本次已加入：未来班次/运营窗口候选、装载准备时间（每趟 180 秒 + 每件 12 秒）、整趟返站须在班次/运营窗口内完成（E17）、历史失败事件去重与成功记录过滤、天气否定词处理、时间解析容错（E06/E07/E08/E09/E10）。最新实现说明见仓库根目录 `MODIFICATION_STATUS.md`。

对单张订单判断应走 **L1 智能体自主执行 / L2 人工确认 / L3 人工接管** 中的哪一级。**Agent 1 只做三方判定、不输出派送方案**：内部会看当前时间、运力状态与任务队列（在途需先送完当前趟回网点）以及订单余量，但输出只有层级、命中规则、理由与下一步流转；具体派送路径由 Agent 2（`plan_agent.recommend_for_order` / `plan_batch`）生成。

流转约定：`L1 → Agent 2 路径推荐 → 直接 Agent 3 审核`；`L2 → Agent 2 路径推荐 → 人工确认 → Agent 3 审核`；`L3 → 不进 Agent 2，直接人工接管`。

## 文件

| 文件 | 说明 |
|---|---|
| `agents/takeover_judge/judge_agent.py` | 智能体实现（内置 Dijkstra + 三层规则 + CLI） |
| `config/takeover_rules.json` | 规则与阈值配置（机器可读） |
| `config/takeover_rules.md` | 规则中文说明 |
| `config/routing.json` | 通行模式与道路准入/速度 |
| `config/couriers.json` / `config/vehicles.json` / `config/station.json` | 固定运力与网点配置 |
| `data/map/hit_station_map.json` | 路网 nodes / edges / connector_edges / delivery_points |
| `data/dispatch_orders.csv` | 待判定订单 |

## 功能

1. 读取订单（按 `dispatch_id` 或订单字典）；
2. 用 `norm_x / norm_y` 匹配地图 24 个派送点位，取 `zone_id / access_node`；
3. 筛选候选运力：收派员（在线、片区、工作日、容量）+ 无人车（在线/非维护、片区、容量、对应模式路网可达）。同一业务日内尚未到班/未到运营时间的运力会作为“等待后可执行”候选（`start_position.source="waiting_shift"`、`wait_minutes`、`available_from`）；已过班次/运营时间则排除。立即可执行的候选优先于等待候选；
4. 内置 **Dijkstra** 沿 `edges` 搜索到点位 `access_node` 的最短路（按 `routing.json` 模式过滤道路，步行小径仅人工可走）。**起点取该运力在评估时刻的实时状态**（`runtime/positions/live.json` 的 GPS 上报、`position_log.jsonl` 位置日志、任务队列所在路段/点位，无则回退网点 ST），不再使用静态 `home_node`；若该运力**正在执行某趟（车上有货）**，则不能立刻回站：`start_position.source="after_current_trip"`，ETA = 先送完当前趟全部货物回到网点 ST 的等待时间（`current_trip_state` 用该趟 `return_at`）+ 从网点到新点位的时间；空闲/在网点待命的运力则按路段中两端节点加剩余里程取较优者直接出发。计算：
   - `distance_m` 路网距离（含到起点的剩余里程）、`connector_m` 末端接驳距离；
   - `eta_minutes = 装载分钟数（180 秒准备 + 每单/每件 12 秒，演示数据默认一单一件） + 路网距离/模式速度 + 接驳距离/80 + 4 分钟服务`;
   - `eta_at = 评估时刻 + eta_minutes`，`slack_minutes = (deadline − eta_at)/60`；
   - `return_at = eta_at + 接驳步行回接入点 + 接入点返站行驶`；整趟 `return_at` 必须不晚于班次/运营结束，否则候选 `shift_ok=false`（E17）；
5. 按 `takeover_rules.json` 的 G01–G14 输出层级、命中规则、理由、最简证据（候选数/可行数/最优余量）、下一步流转 `next_step`、回退条件与责任归属；内部仍会计算候选路径与余量用于判定，但不在结果里返回派送方案；
6. 候选排序：**可行优先 → 立即可执行优先 → 无人车优先**（PDF §一：纯人工派送 3–6 分钟/件，无人车接驳+人工上门人工段仅 2–4 分钟/件、无人车段不计入人工耗时）→ `slack` 降序 → `distance` 升序 → 编号；G11 候选并列只在同一运力类别内比较；评估时刻默认取订单 `eligible_at`，也可传 `now_ts`；
7. 每个候选带 `start_position`：`source(simulated|gps|station|waiting_shift|after_current_trip) / node / offset_m / x / y / updated_at / available_from / wait_minutes`；候选另带 `load_minutes / return_at / shift_end / shift_ok / immediate`；
8. `delivery_history` 必须为合法 JSON 数组且每项含 `attempt` 与 `status`/`exception_type`/`outcome` 之一；格式错误按 G01，失败次数按 `attempt` 去重且排除“已签收/成功”记录（E08/E10）。

## 用法

```bash
# 单笔订单输出完整判定 JSON
python agents/takeover_judge/judge_agent.py SF2600001

# 评估前 N 条并输出层级/规则统计
python agents/takeover_judge/judge_agent.py --limit 300

# 评估全部订单统计
python agents/takeover_judge/judge_agent.py --stats
```

Python 调用：

```python
from judge_agent import DataStore, judge_order

store = DataStore()
order = store.order_by_id("SF2600001")
result = judge_order(store, order)
print(result["level"], result["rules"], result["next_step"]["go_to"])
# 路径推荐交给 Agent 2：
# import plan_agent as pa; rec = pa.recommend_for_order(store, order, evaluated_at=result["evaluated_at"])
```

可传参数：`judge_order(store, order, now_ts=None, current_routes=None, incident_type="")`
- `current_routes`：预留的已有路线字典 `{resource_id: [任务,...]}`，当前仅用于容量判断；
- `incident_type`：传入异常类型（如“无人接”）时，高价值件将触发 G06 → L3。

## 输出字段（判定契约）

`agent, dispatch_id, level, level_label, rules, reason, evaluated_at, evaluated_at_str, timezone, point, evidence{candidates_available, candidates_feasible, best_slack_minutes}, next_step{go_to, pass_to_agent2, need_human, desc}, fallback_conditions, responsible, note`

- 不包含 `candidates / excluded / recommended / path_nodes` 等详细方案字段（这些由 Agent 2 `recommend_for_order` 返回）。
- CLI 单票 `python agents/takeover_judge/judge_agent.py SF2600001` 输出上述 JSON；`--stats` 仍输出层级/规则计数。

## 当前数据实测（9000 单，统一从网点 ST 出发、使用实时位置）

| 层级 | 数量 | 占比 |
|---|---|---|
| L1 智能体自主执行 | 284 | 3.2% |
| L2 人工确认 | 8716 | 96.8% |
| L3 人工接管 | 0 | 0%（当前数据无停派/无效点位等硬条件；可用构造样例触发） |

规则命中（可叠加，一单可命中多个 L2 规则）：G14 284、G08 2049、G11 8607、G09 557、G13 320、G12 273、G07 25。

> 说明：改为“所有运力统一从网点 ST 出发”后，批量统计默认在订单 `eligible_at` 时各运力都还在网点附近同一位置，多个候选 ETA/余量完全并列 → 触发 G11“候选并列，须人工确认”，因此 L2 占绝大多数。真实运行中有任务队列实时位置（在途/在店不同）或外部 GPS 上报后，候选会自然分开；这类“并列时该派谁”的权衡也是后续 LLM 层要参与的环节之一。

无人车优先示例（同日 10:30，V01 进入运营时段后）：`SF2600001` → **L1/G14，推荐 V01 无人配送车-01**（起点位置日志 JIAO_1 路段，余量 203.08 分钟）；此时 C01 余量 204.02 分钟虽略高，但按策略无人车优先（无人车段不计人工耗时）。09:30 时 V01/V02 尚未到 10:00 运营时间被排除，仍由人工候选判定。

典型样例：
- `SF2600001` → L2，G11（C01/C02/C09 同起点并列，均余量 336.02 分钟），推荐 C01；
- `SF2600632` → L2，G07+G08，高价值件；V01 正在 XDZ_4 路段（剩余 163.6 m）起点更近，推荐 V01，余量 206.38 分钟；
- 构造样例：天气文本改为“暴雪红色预警，道路封闭，停派”→ L3/G04；无效坐标 → L3/G01；历史失败 2 次 → L3/G05；高价值件 + `incident_type` → L3/G06。
