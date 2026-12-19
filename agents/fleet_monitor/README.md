# 实时监控智能体（Agent 4）

> **2026-12-19 修订**：`tick` 的迟到/迟到风险告警只跟踪仍有效待履约的订单；`rolled_back / return_to_sender / manual_takeover / awaiting_redispatch / pending_exception_queue / approved_redispatch / manual_intervened` 不再产生原配送告警（E02）。`runtime/positions` 自动初始化并原子写盘；写入失败保留最后可信版本并记录失败时刻（E05）。到件异常中的拒收、退货以及任何 L3/高价值异常先转人工接管，不再自动 `return_to_sender`（E11/B16）。默认业务时刻优先取队列 `now`，不再直接使用真实运行日（E16）。

文件：`agents/fleet_monitor/monitor_agent.py`　状态文件：`runtime/queues/`

职责：维护由 Agent 3 下发的配送员/无人车任务队列，按“当前时刻”推进每个运力的执行状态，检测超时预警、已超时、延误、订单异常并产生告警；异常/超时订单可回送 Agent 1 带 `incident_type` 重新判定或交人工。实时通过模拟时钟 `now_ts` 驱动（CLI 用 `--at HH:MM` 按队列日期换算）。

## 实时位置数据（`runtime/positions/` 目录）

- 所有运力**统一从网点 ST 出发、结束回网点 ST**（不再使用 `home_node`）。
- 每次 `tick` / `simulate` 推进后，按队列里每趟的路径折线与时刻表插值，把各运力当前位置写入 `runtime/positions/live.json`：
  `x/y`（地图米制坐标）、`node_id`、`on_edge{from_node,to_node,progress}`、`on_point`、`phase(driving|walking|serving|at_station|reported)`、`status`、`delay_minutes`、`source(simulated|gps)`、`updated_at`；
  每次更新同时向 `runtime/positions/tracks.jsonl` 追加轨迹点。
- 外部实时上报：`monitor_agent.py report --positions '{"C02":{"x":780,"y":600}}' --at "09:30"`（也可只给 `node_id`，或 `--ts` Unix 时间戳）→ 写入 `source:"gps"`。
- **位置使用优先级**（Agent 1 计算候选 ETA 起点 / `positions.start_candidates`）：新鲜 GPS 上报（`updated_at` 距查询时刻 ≤ 180 秒）→ 任务队列推演位置 → 网点 ST。
- 查看：`monitor_agent.py positions [--resource C02]`；`run_monitor("positions")`；MCP `monitor_positions` / `report_positions`；A2A `fleet-monitor` 的 `action=positions/report`。

## 位置日志器（`agents/position_logger.py` → `runtime/positions/position_log.jsonl`）

按任务队列每 **5 秒** 计算一次所有配送员/无人车的当前位置并追加一行 JSONL 快照（字段：`ts / ts_str / plan_id / positions{rid: x,y,node_id,on_edge,on_point,phase,trip_no,status,source}`）：

```bash
# 模拟加速：一口气算完 08:00–20:00（5 秒粒度 8641 条，约 2 秒、约 18MB；覆盖写）
python agents/position_logger.py simulate --start 08:00 --end 20:00 --interval 5

# 实时模式：每 5 秒真实时间写一条，默认跑到全部任务回网点结束
python agents/position_logger.py run --interval 5
python agents/position_logger.py run --interval 5 --loops 3 --no-sleep   # 测试用

# 查询（Agent 1 使用同一查询函数 positions.query_log_position）
python agents/position_logger.py latest --at "09:30" --resource C05
python agents/position_logger.py query --resource C05 --at "10:00"
```

- 位置来源优先级（Agent 1 `start_candidates`）：新鲜 GPS 上报（≤180s）→ **位置日志最新一条** `ts_log ≤ 评估时刻`（相差 ≤60s）→ 任务队列推演 → 网点 ST。
- 修改延误（`delay_minutes`）或重排后重新 `simulate` 即可刷新日志；日志按 `ts` 递增，`run` 会在已有更晚记录之后继续写。
- 日志按文件 mtime 缓存索引，`judge_agent --stats` 批量判定可直接复用。

## 到件异常回退闭环（`agents/exception_handler.py` + `config/exception_rules.json`）

到件异常（改址/拒收/退货/无人接/无法进入）在送达时发生。**异常出现时不立刻交 Agent 1，而是先进入待处理任务队列（FIFO），新任务追加到队尾，处理时才按先进先出交 Agent 1**：

1. **回退原任务**：队列中原订单改为 `rolled_back`，记 `exception_type/exception_at/followup_order_id/outcome`；停靠点内原单标记异常，同站其他订单继续送达
2. **生成新订单**：`dispatch_id` 形如 `SF2600198-R1`（`parent_dispatch_id` 指向原单），继承物品信息，`delivery_history` 追加 `{attempt,time,resource_id,point_id,exception_type,outcome,note}`；按类型处置：
   - 无人接 / 无法进入 → `second_delivery`：30 分钟后可派、2 小时窗口（`改约二次派送`）
   - 改址 → `address_changed`：新点位（`--new-point P05`，省略取同片区最近的其他点位），5 分钟后可派、2 小时窗口（`改址重派`）
   - 拒收 / 退货 → `return_flow`：冻结自动处置，交人工确认后再建立逆向任务（不再自动 `return_to_sender`）
3. **加入待处理任务队列尾部**：`runtime/pending_queue.json` → `pending[]`（FIFO，任务号 `EXQ-0001…`），新单在队列中状态 `pending_exception_queue`；此时**不调用 Agent 1**，只产生 `exception_enqueued` 告警
4. **处理待处理队列（`pending --action process` / MCP `process_pending` / A2A `action=process_pending` / 前端「处理下一个/全部处理」）**：从队首取任务，回送 Agent 1 `judge_order(new_order, incident_type=异常类型)`：
   - 历史 1 次异常：若本次及历史异常均为常规二次派送类型（无人接/无法进入，`keywords.history_auto_retry_exception_types`）不再强制 L2（无其他风险时为 L1/G14）；改址等需 G12→L2；历史 ≥2 次或拒收/退货争议 → L3(G05)；高价值+异常 → L3(G06)
   - L1/L2 且非逆向 → Agent 2 `recommend_for_order` 生成新路径推荐（新单状态 `awaiting_redispatch`），随后人工决策：L1 可多选一键批准、L2 批准/人工介入、L3 人工介入（`decide_task` / `batch_approve_l1` / Web 弹窗）
   - L3 / 高价值 / 拒收 / 退货 → `manual_takeover`（不进入 Agent 2）；普通二次派送才进入 L1/L2 重派路径
   - 处理结果写入 `pending_queue.json` 的 `processed[]` 与 `runtime/exception_orders.jsonl`，产生 `exception_processed` 告警

用法：

```bash
# 异常入队（只回退+生成新单+排到队尾，不判 Agent1）
python agents/fleet_monitor/monitor_agent.py exception --dispatch-id SF2600198 --type 无人接 --at "10:30"
python agents/fleet_monitor/monitor_agent.py exception --dispatch-id SF2600091 --type 改址 --new-point P05 --at "10:32"

# 查看待处理队列 / 按 FIFO 处理（limit 1 / N / all）
python agents/fleet_monitor/monitor_agent.py pending
python agents/fleet_monitor/monitor_agent.py pending --action process --limit 1
python agents/fleet_monitor/monitor_agent.py pending --action process --limit all
# 或 tick/simulate 事件（可选第三段新点位）：--event "10:30:SF2600091:改址:P05"
```

实测（旧口径）：依次入队 `SF2600198` 无人接（`EXQ-0001`，队列第 1 位）、`SF2600091` 改址 P05（`EXQ-0002`，第 2 位）；处理 1 条后 `EXQ-0001` 得 Agent 1 L2(G08+G12) + Agent 2 推荐 V01，队尾仍有 1 条；再全部处理得 `EXQ-0002` L2(G12) + V01；高价值 `SF2600632` 无人接处理为 L3(G06) manual_takeover；拒收/退货按 B16 转人工，不再自动逆向生效。

## 队列目录（`runtime/queues/`，每运力一个队列文件）

```
runtime/queues/
├── _index.json          # 元数据 plan_id/date/now/state + 全局 orders{}、alerts[]、events[]、counters、resources 文件索引
├── C01.json … V02.json  # 每个配送员/无人车自己的任务队列：status、current_trip、current_point、delay_minutes、assigned_orders、trips[]（stops[] 含 path_nodes/arrive_at/service_end_at/orders[]）
└── archive/<日期>/<plan_id>/   # Agent 3 重新下发时自动把上一版队列归档到这里
```

- 读写统一走 `agents/queue_store.py`：`load_queue()` 读取目录并聚合（兼容旧版单文件 `runtime/task_queue.json`，仅在目录缺失时兜底）、`save_queue(q)` 写回各运力文件与 `_index.json`、`archive_current_queue()` 归档。
- 位置日志器与 Agent 1 直接按“运力队列文件”读取各自的趟次/路径/时刻表。

## 任务队列结构（聚合视图）

- 顶层：`plan_id / date / now / state(active|completed) / counters / alerts[] / alert_keys[] / events[] / orders{} / resources{}`
- `resources[rid]`：`status(waiting|delivering|done|idle)`、`current_node`、`current_trip`、`current_point`、`delay_minutes`、`trips[]`
  - `trips[]`：`trip_no / load / depart_at / return_at / status(pending|active|done) / stops[]`
    - `stops[]`：`seq / point_id / arrive_at / service_start_at / service_end_at / status(pending|en_route|serving|delivered|exception) / orders[]`
- `orders[did]`：`status(queued|in_delivery|delivered|exception|unassigned)`、`resource_id / trip_no / stop_seq / point_id / deadline / delivered_at / exception_type / late_risk / reason`
- `alerts[]`：`alert_id / key / type / severity / at_str / resource_id / dispatch_id / message`，按 `key` 去重

## 推进规则

- 每个运力有虚拟时间 `vnow = now − delay_minutes×60`（延误全局顺延该运力所有后续趟次）。
- 趟次：`vnow < depart_at` → pending；`depart_at ≤ vnow < return_at` → active；`vnow ≥ return_at` → done。
- active 趟次内的每个停靠点：`vnow < arrive_at` en_route；`arrive_at ≤ vnow < service_end_at` serving（订单 in_delivery）；`≥ service_end_at` delivered（`delivered_at = service_end_at + 延误`）。`
- 订单 `exception` / `unassigned` 状态不被推进覆盖。

## 告警类型

| type | severity | 触发条件 |
|---|---|---|
| `order_late_risk` | medium | 未送达订单预计完成时刻（含运力延误）距 `deadline` 不足 15 分钟且当前已进入该 15 分钟窗口 |
| `order_late` | high | 当前时刻已超过 `deadline` 仍未送达 |
| `resource_delayed` | medium | 运力上报延误（`--delay rid:分钟`），后续趟次顺延 |
| `order_exception` | high | 订单上报五类异常之一：改址 / 拒收 / 退货 / 无人接 / 无法进入 |
| `event_rejected` | low | 异常事件指向未知订单/未知运力/不支持的异常类型 |

## 用法

```bash
# 查看队列快照
python agents/fleet_monitor/monitor_agent.py status
python agents/fleet_monitor/monitor_agent.py status --resource C02 --json

# 推进到某时刻（可注入延误与异常）
python agents/fleet_monitor/monitor_agent.py tick --at "09:30"
python agents/fleet_monitor/monitor_agent.py tick --at "10:00" --delay C03:10 --event SF2600001:拒收

# 按 10 分钟步长模拟 08:10 → 20:00（可注入定时事件）
python agents/fleet_monitor/monitor_agent.py simulate --start 08:10 --end 20:00 --step 10 \
  --delay "10:30:C03:15" --event "11:00:SF2600001:无人接"

# 实时位置查看 / 外部位置上报
python agents/fleet_monitor/monitor_agent.py positions --resource C02
python agents/fleet_monitor/monitor_agent.py report --positions '{"C02":{"node_id":"MAIN","x":780,"y":600}}' --at "09:30"

# 由规划 JSON 初始化队列（一般由 Agent 3 自动完成）
python agents/fleet_monitor/monitor_agent.py init --plan runtime/last_plan.json
```

Python 调用（经 orchestrator）：`orch.run_monitor("status")` / `orch.run_monitor("tick", at="10:00", delays={"C03":10}, events=["SF2600001:拒收"])` / `orch.run_monitor("simulate", start="08:10", end="20:00", step=10)`。

## 实测（W1 波次 537 单，08:10–20:00 步长 10 分钟）

- 正常无注入：全部完成，`state=completed`，`delivered=537`，仅 09:50 前后出现若干同城两小时订单的 `order_late_risk`（计划完成 09:59:39 左右，距 10:00 截止不足 15 分钟），无 `order_late`。
- 注入 `10:30:C03:15` 延误 + `11:00:SF2600001:无人接`：最终 `delivered=536 / exception=1 / late=7`；告警 `order_late_risk` 26、`order_late` 7、`resource_delayed` 2、`order_exception` 1；`SF2600001` 在 exceptions 中标记为 C02/P03 无人接。

## 与其它智能体的衔接

- 入队：Agent 3 `PASS` 后 `init_queue()` 写入（`queued` / `pending`）；队列停靠点含路径折线与行驶/接驳分钟数，供位置插值。
- 实时位置：`tick` 推演写入 `runtime/positions/live.json`，供 Agent 1 候选 ETA 起点使用（每 180 秒内有 GPS 上报则优先用 GPS）。
- 异常订单：`orders[did].exception_type` 记录五类异常之一，可由上层再调用 Agent 1 `judge_order(store, order, incident_type="拒收")` → 高价值件触发 L3 G06 等。
- 当前为队列状态机 + 计划时刻比对的模拟监控，不含真实 GPS/物联网上报；时间推进由调用方 `--at` 驱动。
