# SFAgent 末端收派调度多智能体系统

面向网点末端收派的四智能体调度原型，包含接管判定、路径规划、审核下发、实时监控，以及 Web 调度工作台、A2A 和 MCP 接口。

## 四个智能体

| 智能体 | 代码 | 职责 |
|---|---|---|
| Agent 1 接管判定 | `agents/takeover_judge/judge_agent.py` | 单票判断 L1 智能体自主 / L2 人工确认 / L3 人工接管 |
| Agent 2 配送规划 | `agents/route_planner/plan_agent.py` | 多件装载、多趟次、路网多停靠点、单票路径推荐 |
| Agent 3 审核下发 | `agents/plan_auditor/audit_agent.py` | A01–A07 独立审核、退回修订、通过后写任务队列 |
| Agent 4 实时监控 | `agents/fleet_monitor/monitor_agent.py` | 队列状态机、延误/异常/迟到告警、GPS 与位置日志 |

配套模块：

- `agents/flow_engine.py`：前端正式调度任务队列，按到港顺序严格推进；
- `agents/queue_store.py`：任务队列目录读写；
- `agents/positions.py` / `agents/position_logger.py`：实时位置与轨迹；
- `agents/exception_handler.py`：到件异常回退与待处理 FIFO 队列；
- `agents/orchestrator.py`：四个智能体的统一 Python API；
- `agents/time_utils.py`：统一时间解析与业务时钟辅助；
- `web/`：调度指挥中心；
- `a2a/`：A2A 服务端与客户端；
- `mcp_server/`：MCP stdio 服务端。

## 目录结构

```text
SFAgent/
├── a2a/                 # A2A JSON-RPC 服务
├── agents/              # 4 个智能体、流程引擎、位置、异常、队列、编排
├── config/              # 网点、收派员、无人车、规则、路网配置
├── data/
│   ├── dispatch_orders.csv
│   ├── generate_dataset.py
│   ├── map/             # 地图 JSON / PNG
│   └── 订单数据生成逻辑说明.md
├── mcp_server/          # MCP stdio 服务
├── paper/               # 赛题及设计资料
├── runtime/             # 队列、位置、日志、流程状态（运行时生成/更新）
└── web/                 # 调度指挥中心前端和标准库 HTTP 服务
```

## 快速启动

运行环境：Python 3（项目本体只依赖标准库）。

### 1. Agent 1：判定

```bash
python3 agents/takeover_judge/judge_agent.py SF2600001
python3 agents/takeover_judge/judge_agent.py --limit 300
python3 agents/takeover_judge/judge_agent.py --stats
```

### 2. Agent 2：规划

```bash
python3 agents/route_planner/plan_agent.py --date 2026-12-15 --wave W1
python3 agents/route_planner/plan_agent.py --recommend SF2600001
```

### 3. Agent 3：审核并下发

```bash
# 规划 → 审核 → 修订 → 下发
python3 agents/plan_auditor/audit_agent.py --date 2026-12-15 --wave W1

# 只审核
python3 agents/plan_auditor/audit_agent.py --date 2026-12-15 --wave W1 --audit-only

# 全天多波次 W1 → W6
python3 agents/plan_auditor/audit_agent.py --day --date 2026-12-15
```

### 4. Agent 4：监控

```bash
python3 agents/fleet_monitor/monitor_agent.py status
python3 agents/fleet_monitor/monitor_agent.py tick --at 09:30
python3 agents/fleet_monitor/monitor_agent.py tick --at 10:00 --delay C03:10 --event SF2600001:拒收
python3 agents/fleet_monitor/monitor_agent.py simulate --start 08:10 --end 20:00 --step 10
python3 agents/fleet_monitor/monitor_agent.py positions
```

### 5. 前端调度工作台

```bash
python3 web/server.py --port 8080
# 浏览器打开 http://127.0.0.1:8080/
# 演示账号 dispatcher / 密码 sf123456
```

前端默认页为“调度任务队列”，初始化流程：

```bash
python3 agents/flow_engine.py init --date 2026-12-15
```

### 6. A2A 与 MCP

```bash
python3 a2a/a2a_server.py --host 127.0.0.1 --port 8765
python3 a2a/a2a_client.py --url http://127.0.0.1:8765 --card
```

MCP 由客户端拉起，stdio 传输：

```bash
python3 mcp_server/sfagent_mcp_server.py
```

## 数据与配置

- 订单：`data/dispatch_orders.csv`（当前为 2026-12-15 至 2026-12-17 的模拟订单）
- 生成逻辑：`data/订单数据生成逻辑说明.md`、`data/generate_dataset.py`
- 网点与路网：`config/station.json`、`config/routing.json`、`data/map/hit_station_map.json`
- 运力：`config/couriers.json`、`config/vehicles.json`
- 规则：`config/takeover_rules.json`、`config/audit_rules.json`、`config/exception_rules.json`

默认业务日：`2026-12-15`。默认分支：`master`。

## 本次修改摘要

> 详细的问题编号、规则映射和未实施架构项见 [MODIFICATION_STATUS.md](MODIFICATION_STATUS.md)；各模块行为变化见对应智能体的 README。

### 1. 缺陷修复

- **E01 A2A 启动**：修复 `a2a/a2a_server.py` 技能描述中的未转义引号；A2A 服务可启动，Agent Card 与 `message/send` 可用。
- **E02 回退单迟到告警**：`monitor_agent.tick` 只跟踪仍有效待履约订单；已回退、逆向、人工接管、待重派等状态不再产生原单迟到/迟到风险告警。
- **E03 人工清单**：Agent 3 的 `escalated_orders` 汇总最终轮所有 error 级问题关联订单；A06 超轮次迟到单不会再丢失。
- **E04 非法 routing_mode**：审核先校验通行模式是否存在且与配置一致；不合法时记录 A02 并跳过该运力路网计算，不再崩溃。
- **E05 位置目录与写入**：`runtime/positions` 自动初始化；`live.json` 改为临时文件 + `fsync` + 原子替换，写入失败保留旧快照并记录失败时间。
- **E06/E07 时间解析**：新增 `agents/time_utils.py`，统一解析 Unix 秒、数字字符串、ISO-8601；缺失/非法时间按 G01，不再整批中断或用 0 时刻生成假余量。
- **E08 历史格式**：`delivery_history` 非数组、非法 JSON、项缺必要字段按 G01；合法空数组才视为无历史。
- **E09 天气否定**：按分句识别否定、解除语义；`无预警`、`未封路`、`预警解除`不再误判，`无预警，东门封路`仍识别封路风险。
- **E10 失败次数**：按 `attempt` 去重，排除已签收/成功记录；成功+失败只算一次失败。
- **E11 拒收/退货**：拒收、退货、高价值、L3 异常统一转人工接管，不再自动生成有效逆向动作。
- **E12 初始化返回**：`init_flow()` 在首轮推进后返回最新 flow 版本、阻塞项和计数。
- **E13 严格顺序**：连续 L1 组内遇到非 L1 立即停止，不提前写入后续 L2/L3 的判定、推荐或审批状态。
- **E14 未来可用运力**：Agent 1 支持同一业务日内未来到班/到运营时间的等待候选；立即可以执行的候选仍优先。
- **E15 动态样例**：Web 样例订单按当前订单数据/业务日期动态选择，优先覆盖 L1/L2/L3。
- **E16 业务时钟**：流程、审核下发日志、异常上报、监控默认使用业务时钟；系统真实时间另存 `recorded_at`。
- **E17 班次结束校验**：Agent 1/2/3 与流程审批要求“装载 + 行驶 + 服务 + 返站”整趟在班次/运营窗口内完成；审批时按最新业务时刻重新试算。

### 2. 随同落地的小范围规则调整

- **B3 装载时间**：每趟 180 秒准备 + 每件 12 秒；`config/station.json` 可配置；演示数据未提供逐件包裹数时按一单一件假设。
- **B7 未来等待**：允许比较等待同片区未来运力；立即可执行方案优先。
- **B9 片区限制**：保留原片区约束，未引入跨片区借人。
- **B10 不加班**：通过 E17 实现。
- **A20 业务时钟**：通过 E16 实现。
- **A46 运行状态**：`current_trip_state()` 增加 `current_trip / locked_intervals / future_trips / next_free_windows / state_known`。
- **A55–A59 部分加固**：单票审核增加班次/最新时刻复核；审批时重算；流程推进不再越序处理后续非 L1。

### 3. 行为变化提醒

- 拒收/退货不再自动逆向退回，需人工接管后建立逆向任务；
- L1/L2/L3 结果与排程时刻会因未来等待、装载时间、班次结束校验发生变化；
- 审批记录的 `at` 是业务时刻，`recorded_at` 是系统真实时间；
- 前端样例按钮现在来自当前数据，不再是固定旧订单号。

### 4. 尚未实施的架构改造

统一 SQLite 状态库、审批预留/锁定、三维载量、午休/临休、应急交接、模型工具层等属于架构级改造，本次没有实施，需要单独审批后再推进。范围、风险和审批门槛见 [MODIFICATION_STATUS.md](MODIFICATION_STATUS.md)。

## 验证状态

2026-12-19 第一轮修复曾通过测试包回归：

- Agent 1 规则/边界/探针：G01–G14、班次、未来等待、容量、时间解析；
- Agent 2/3：W1/W2 规划、同点位合并、装载与班次约束、A01–A07 篡改审核、修订闭环；
- Agent 4：tick/simulate、延误、迟到、异常 FIFO、二次异常、人工决策、GPS 时效、位置日志；
- 前端流程：L1/L2/L3、批量批准、严格顺序、跳过前序拒绝；
- Web API、A2A、MCP。

历史结果：`152 PASS / 0 FAIL / 1 INFO`。

2026-12-20 根据评审意见完成 P0/P1 第二轮改造后，旧测试包中的若干断言已按旧语义编写
（例如默认 `confirm_l2=True`、流程审批不写执行队列、GPS 直接作为新单起点），
因此旧测试包需要同步更新，不能继续用上述 152 条结果代表本轮代码。

本轮已进行的定向验证包括：

- 全部 Python 模块编译通过；
- 流程审批通过后会写入 `runtime/queues/`，后续订单可看到已批准任务占用；
- 审批默认不再模拟 L2 通过（`confirm_l2=False`）；
- 未来趟次/装货段参与候选空档计算；新订单从网点装货起算；
- 拒收/退货转人工、按停靠点整组冻结自动签收。

完整回归用例更新应覆盖新的执行队列同步、占用窗口、三维容量字段与审批权限语义。

## 文档索引

- [MODIFICATION_STATUS.md](MODIFICATION_STATUS.md)：问题编号、修复内容和未实施架构清单
- [agents/takeover_judge/README.md](agents/takeover_judge/README.md)
- [agents/route_planner/README.md](agents/route_planner/README.md)
- [agents/plan_auditor/README.md](agents/plan_auditor/README.md)
- [agents/fleet_monitor/README.md](agents/fleet_monitor/README.md)
- [config/README.md](config/README.md)
- [web/README.md](web/README.md)
- [a2a/README.md](a2a/README.md)
- [mcp_server/README.md](mcp_server/README.md)
