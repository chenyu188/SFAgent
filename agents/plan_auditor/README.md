# 审核下发智能体（Agent 3）

> **2026-12-19 修订**：非法/不匹配 `routing_mode` 不再触发审核崩溃，而是记录 A02 并跳过该运力的路网计算（E04）；A06 等最终轮仍阻断的订单会进入 `escalated_orders`，不再只统计 A01/A07（E03）；下发日志的 `dispatched_at` 使用业务时钟并另存 `recorded_at` 系统时间（E16）。

文件：`agents/plan_auditor/audit_agent.py`　规则配置：`config/audit_rules.json`

职责：独立复核 Agent 2 的规划方案；不合格则带修改指令退回 Agent 2 重修（最多 3 轮）；合格则下发到任务队列 `runtime/queues/`；不可修复问题（运力确实不足、数据非法）直接升级人工。

## 审核规则（独立重算，不信任规划器输出的距离/时刻字段）

| 编号 | 名称 | 级别/可修复 | 检查内容 |
|---|---|---|---|
| A01 | 订单完整性 | 阻断 / 不可修复→升级 | 输入订单恰好出现一次（已排或未排）；无漏单、重单、未知单、既排又未排 |
| A02 | 运力合法性 | 阻断 / 可修复 | 运力当日可用（在线、工作日）；`routing_mode` 与配置一致；片区包含订单点位片区；`assigned_orders` 统计一致 |
| A03 | 装载约束 | 阻断 / 可修复 | 每趟 `load` 一致且 ≤ `capacity_orders`；全天 ≤ `daily_max_orders` |
| A04 | 路网合法性 | 阻断 / 可修复 | 每段路径 `from_node/to_node` 衔接正确；相邻节点必须是该通行模式允许的边；路径长度 = 路段累加 = 独立 Dijkstra 最短路（抓直线作弊、绕路、走禁行路）；返程段同样校验 |
| A05 | 时间一致性 | 阻断 / 可修复 | 用模拟器按方案重建趟次重算：出发/到达/服务开始/服务结束/返回/里程逐项比对（容差 2 秒 / 0.5 米）；末趟返回不得晚于班次/运营结束 |
| A06 | 时效 | 默认阻断 / 可修复 | 存在重算后服务完成 > `deadline` 的订单；`late_blocking=false` 时降为 warning 放行 |
| A07 | 未排入订单 | 阻断 / 不自动修复→升级 | 有效订单未排入（无片区运力、路网不可达、每日上限已满、班次不足等）交人工 |

## 退回修订闭环

- 审核结果 `verdict`：`PASS`（通过下发）/ `REJECT`（退回修订）/ `ESCALATE`（升级人工）
- `REJECT` 时生成 `revision` 指令（Agent 2 `plan_batch(..., revision=...)` 支持）：
  - A02–A05 涉事运力 → `exclude_resources`：本轮排除该运力重排
  - A06 迟到订单 → `boost_orders` 提升优先级 + `avoid_order_resources` 避开原运力
- 多轮修订时指令累积合并；若一轮退回后没有新指令、或达到 `max_revision_rounds` 仍不通过 → `ESCALATE`，输出 `escalated_orders` 与 `escalation_note`。
- `PASS` 且 `dispatch=true`：生成 `plan_id`（如 `PLAN-20261215-W1-001`），调用 `fleet_monitor.init_queue` 写入 `runtime/queues/`（订单状态 `queued`，未排订单状态 `unassigned`），并向 `runtime/dispatch_log.jsonl` 追加下发记录。
- `escalated_orders` 汇总最终轮仍为 error 的 A01–A07 关联订单：优先按 `dispatch_id`，无单号时按 `resource_id/trip_no` 反查方案订单，并合并 `unassigned`；按订单号去重。

## 全天多波次滚动调度（`--day`）

`python agents/plan_auditor/audit_agent.py --day --date 2026-12-15` 会按到港波次 **W1(08:00) → W2(10:00) → W3(13:00) → W4(16:00) → W5(18:00) → W6(19:30)** 逐批滚动：

0. **Agent 1 判定分流**：本批每单先判 L1/L2/L3；**L3 不进 Agent 2** 直接人工接管（队列中记 `unassigned`，原因注明 L3）；L1/L2 进入 Agent 2。L2 默认模拟人工确认通过并记录（`l2_mode=simulated_confirmed`），加 `--hold-l2` 则 L2 留待人工确认不下发（记 `pending_confirmation_orders`）
1. 读取当前累计任务队列 → 每个运力的 `ready_at`（上一批最后回网点时刻）与 `assigned_today`（今日已排件数）
2. Agent 2 带 `resource_state` 规划本批：新趟次不早于 `ready_at`；评分 = 迟到分钟 → **当日负载率（已排/每日上限）** → 新增耗时 → 运力编号（负载均衡，12 个运力都会干活）
3. Agent 3 独立审核本批（含 `assigned_before` 累计上限校验）；PASS 或仅 A07（部分超运力）时把本批趟次**追加**到现有队列（趟次续编号），整批不可下发时订单登记 `unassigned` 升级人工
4. 结束时写一条 `mode=day_multi_wave` 的下发日志；`plan_id` 形如 `PLAN-20261215-DAY-001`

实测（2026-12-15，3000 单）：W1 537 单 PASS（38 趟，12 个运力全部参与）→ W2 559 单 PASS → W3 415 单 PASS → W4 738 单 PARTIAL（已排 79、未排 659）→ W5 418 单、W6 333 单 ESCALATE（每日上限已满）→ 合计 1590 单已排（10 名派送员 + 2 辆无人车每日上限之和）、1410 单升级人工（受限于单网点 1590 单/日运力，非算法问题）。

## 用法

```bash
# 规划 → 审核 → 修订 → 下发（一条命令走完）
python agents/plan_auditor/audit_agent.py --date 2026-12-15 --wave W1

# 当日全部/前 N 单；只审核不下发；指定最大轮次
python agents/plan_auditor/audit_agent.py --day --limit 500
python agents/plan_auditor/audit_agent.py --wave W1 --audit-only

# 审核已有的规划 JSON 文件（不合格照样退回 Agent 2 修订）
python agents/plan_auditor/audit_agent.py --plan-file plan_w1.json --audit-only --json
```

参数：`--date --wave --batch --day --limit --ids --at HH:MM --resources --max-rounds --plan-file --audit-only --include-plan --json`。

Python 调用：

```python
import sys; sys.path.insert(0, "agents")
import orchestrator as orch
store = orch.get_store()
orders = orch.select_orders(store, date="2026-12-15", wave="W1")
wf = orch.run_audit_dispatch(orders=orders, store=store)     # 含修订轮次、issues、dispatch
```

## 输出字段

- `workflow: "audit_dispatch"`、`verdict`、`date`、`max_rounds`、`escalation_note`
- `rounds[]`：每轮 `round / revision_used / plan_summary / verdict / issue_count / issues(前 20 条)`
- `revision`：本工作流最终使用的累计修订指令
- `issues[]`：最终审核 `rule / severity / message / dispatch_id / resource_id / trip_no / stop_seq / suggested_action / fix`
- `escalated_orders`：需人工处理的订单（未排入 / A01 / 超出最大轮次的迟到单等）
- `dispatch`：通过时 `plan_id / dispatched_at_str / queue_path / assigned_orders / trips / resources`；升级人工时为 `null`
- `audit_plan()` 单独输出：`checks`（A01–A07 通过情况与错误/警告数）、`stats`（订单数、趟数、迟到数、计划声明值对比）

## 实测（seed=20261215，2026-12-15）

| 场景 | 第 1 轮 | 处理 | 结果 |
|---|---|---|---|
| W1 波次（537 单） | PASS（0 问题） | 直接下发 `PLAN-20261215-W1-xxx` | 537 单全部入队 |
| 篡改某趟 `arrive_at +600s` | REJECT（A05，1 条） | `exclude_resources: [C07]` 重排 | 第 2 轮 PASS，60/60 单排入 |
| 把某段路径改成一条直线 | REJECT（A04，1 条） | `exclude_resources: [C07]` 重排 | 第 2 轮 PASS |
| 规划起始 13:55 硬排 W1 前 200 单（137 单迟到） | REJECT（A06，137 条） | 提升优先级 + 避开原运力 | 2 轮后仍超时 → ESCALATE，交人工 |
| 运力不足（如 `--wave W4 --resources C09`，738 单） | REJECT（A06 迟到 + A07 未排） | 逐轮提升优先级/排除涉事运力 | 3 轮后仍不通过 → ESCALATE，598 单交人工 |
