# SFAgent 调度指挥中心前端（web/）

> **2026-12-19 修订**：`/api/overview` 的样例派单改为按当前订单数据/业务日期动态选择并优先覆盖 L1/L2/L3（E15）；流程页展示统一业务时刻；`/api/flow/*` 支持传 `ts`/`at`，审批不再隐式使用真实运行日（E16）。`/api/task/decide` 对拒收/退货/高价值等人工接管任务按异常待处理队列状态处理（E11）。

纯静态 HTML/CSS/JS（无构建、无第三方依赖）+ 一个标准库 HTTP 服务 `server.py`。

## 启动

```bash
python web/server.py --port 8080
# 浏览器打开 http://127.0.0.1:8080/
```

数据来源（只读）：
- `runtime/queues/`：每个配送员/无人车一个任务队列文件 + `_index.json`
- `runtime/positions/`：`position_log.jsonl`（5 秒位置日志）、`live.json`、`tracks.jsonl`
- Agent 1 判定实时调用 `judge_agent.judge_order(store, order, now_ts=当前模拟时刻)`（起点取位置日志/GPS 的实时位置）

## 登录与导航

- 打开先进入**登录页**（演示账号 `dispatcher` / 密码 `sf123456`，调用 `POST /api/login` 校验）
- 登录后左侧为**选项栏**：
  1. **调度任务队列（正式流程）**（默认首页）：按**到港顺序**生成任务号 T0001→Tn（2026-12-15 共 3000 条，`runtime/flow_queue.json`），**单表格虚拟滚动窗口**（仅渲染可见行，表头吸顶，整页不设右侧栏），简化为 7 列：勾选 / 任务·订单（含到港时间·类型）/ 点位 / 物品 / **级别（L1/L2/L3）** / **是否已完成调度** / 操作；顶部仅保留统计行、「刷新」与「一键批准」按钮，详细信息收进点击后的弹窗
     - **严格顺序、不跳过**：从队头开始自动处理（Agent 1 判定 → L1/L2 由 Agent 2 出分配/路径方案 → Agent 3 审核）；连续 L1 自动处理最多 10 条即停在队头等待批准；遇到 L2 方案或 L3 立即暂停，前面未完成时不会处理后面的任务
     - **L1**：行首勾选可多选（表头/右侧「全选本批 L1」）→ 顶部或右侧「一键批准（已选 N 条 L1）」；批准部分后剩余 L1 仍阻塞后续，全部批准才继续下一批
     - **L2**：右侧「审核方案」或行内按钮 → 弹窗显示基本信息、Agent 1 判定、Agent 2 方案（运力/实时起点/ETA/余量/路径/备选）、Agent 3 审核（PASS/REJECT）；底部可**修改指派运力**并填写备注，点「批准方案（如已修改则按修改后执行）」（修改后由 Agent 2 重算、Agent 3 重审）；也可点「人工介入处理」
     - **L3**：不自动派单；右侧「人工介入处理」或行内按钮 → 弹窗内选择处理方式（指定运力派送/改约二次派送/逆向退回/人工上门完成/其他）+ 处理说明 → 确认人工介入处理；完成后自动继续后续任务
     - 完成后「是否已完成调度」显示“是 · 已批准下发 / 是 · 人工介入完成”，决策与处理记录写入 `runtime/flow_decisions.jsonl`
  2. **动态地图**：实时态势大屏（见下）
- 底部显示当前登录用户与退出登录；侧栏实时显示待处理/已处理数量

## 界面组成（动态地图视图）

- **顶栏**：网点名称地址、当前下发方案 `plan_id` 与状态、模拟时钟
- **时间轴**：拖动滑块 / 播放（速度 30s、60s、5min 每帧）回放 08:00–20:00 的位置日志，地图与 KPI 随时刻变化
- **KPI**：订单总数、已送达（进度条）、在途/服务中、待送、异常、迟到（按当前时刻由队列时刻表推算）
- **实时态势地图（SVG）**：路网（主干道/次干道/校园道路/步行小径）、地标区域、24 个派送点位（按片区着色）、网点 ST 脉冲标记；
  12 个运力（圆点=配送员，方框=无人车）按位置日志实时移动，颜色表示状态（蓝=配送中、灰=待命、绿=已完成、深灰=空闲）；
  选中运力显示其当前趟次路径与任务队列详情（趟次/停靠点/到达时刻/订单数/状态）
- **运力队列**：12 个运力卡片（状态、当前趟次、载单数、趟次进度条），点击选中
- **Agent 1 接管判定 + Agent 2 路径推荐**：输入或点击样例派单ID → Agent 1 只输出 L1/L2/L3（徽章、规则、理由、下一步流转）；若 L1/L2 则下方显示 Agent 2 生成的单条路径推荐（推荐运力、实时起点状态、ETA、余量、途经道路、备选）；L3 不进 Agent 2 直接转人工。随模拟时钟移动自动重算
- **告警流**：Agent 4 注入的延误/异常/超时告警
- **底部流程**：Agent 1 → Agent 2 → Agent 3 → Agent 4 工作流条


## API（`server.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/overview` | 网点、方案、日志范围、样例派单 |
| GET | `/api/map` | 地图数据（道路折线、节点、点位、地标、网点） |
| GET | `/api/snapshot?ts=<unix>` 或 `?at=HH:MM:SS` | 指定时刻的位置快照 + 运力状态 + KPI 计数 + 告警 |
| GET | `/api/queue/<rid>?ts=<unix>` | 某运力的任务队列（趟次/停靠点/订单/该时刻状态） |
| GET | `/api/flow` | 调度任务队列表（3000 条摘要 + 统计 + 当前阻塞窗口 + 可勾选 L1 列表） |
| GET | `/api/flow/task/<task_id>` | 任务详情（订单/Agent1/Agent2 方案与备选/Agent3 审核/决策记录/可修改运力与人工处理方式） |
| POST | `/api/flow/advance` | 继续自动处理（严格顺序，遇 L1 批上限/L2/L3 停止） |
| POST | `/api/flow/approve_l1` `{"task_ids":[...],"note?"}` | L1 多选一键批准（只允许队头当前批） |
| POST | `/api/flow/approve_l2` `{"task_id","resource_id?","note?"}` | 批准 L2 方案；传不同 resource_id 表示修改指派运力后批准 |
| POST | `/api/flow/manual` `{"task_id","mode","resource_id?","note?"}` | L3/L2 人工介入处理（assign_resource/reschedule/reverse_return/manual_complete/other） |
| POST | `/api/login` `{"username","password"}` | 调度员登录（演示账号 dispatcher / sf123456） |
| GET | `/api/pending` | 待处理任务队列与处理结果（pending FIFO + processed 倒序） |
| POST | `/api/pending/process` `{"limit":1\|N\|"all","at?","ts?"}` | 按 FIFO 处理待处理任务：Agent 1 重新判定 → Agent 2 路径推荐 |
| POST | `/api/task/decide` `{"task_id","decision":"approve"\|"manual","note?"}` | 人工决策：L2 批准/人工介入；L3 仅人工介入；L1 仅批准 |
| POST | `/api/task/batch_approve` `{"task_ids":[...]}` | L1 多选一键批准 |
| POST | `/api/judge` `{"dispatch_id","ts"}` | Agent 1 判定（L1/L2/L3）+ L1/L2 的 Agent 2 路径推荐 |
| POST | `/api/recommend` `{"dispatch_id","ts"}` | 仅 Agent 2 单票路径推荐 |
