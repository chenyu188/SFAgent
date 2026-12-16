# 接管判定三层边界规则（L1 / L2 / L3）

- 网点：`HRB-HIT-01` 顺丰哈工大网点（模拟）
- 规则配置：`config/takeover_rules.json`（机器可读版，与本文件内容一致）
- 依据：赛题 1.1 附件《模拟数据包 SF-AI-DP-2026-V1》§三/§四/§五 + 团队假设

## 1. 层级定义

| 层级 | 名称 | 含义 | 责任归属 |
|---|---|---|---|
| **L1** | 智能体自主执行 | 智能体直接生成方案并下发，不需要人工参与 | 智能体/系统（事后可回退） |
| **L2** | 人工确认 | 智能体给出候选方案和推荐，人工确认、改选或否决 | 人工确认人（最终确认责任） |
| **L3** | 人工接管 | 智能体只提供信息和建议，由人工调度员从头决策 | 人工调度员 |

## 2. 判定顺序

1. 检查 L3 硬规则（G01–G06），命中任一即判 **L3**；
2. 检查 L2 风险规则（G07–G13），命中任一即判 **L2**；
3. 若 L3、L2 均未命中且满足 G14 自主条件，判 **L1**；
4. 输出命中规则、理由、候选、推荐、回退条件与责任归属。

## 3. 阈值（团队假设）

| 参数 | 取值 | 说明 |
|---|---|---|
| 高价值件门槛 `high_value_threshold_yuan` | 5000 元 | PDF §四：≥5000 元高价值件不可自主执行 |
| 自主最小余量 `auto_min_slack_minutes` | 15 分钟 | 余量严格大于 15 分钟才可 L1 |
| 候选并列阈值 `candidate_tie_epsilon_minutes` | 0 分钟 | 最优与次优余量差 ≤ ε 视为并列 |
| 单站点服务时间 `service_minutes_per_order` | 4 分钟 | 计入 ETA |
| 人工确认超时 `confirmation_timeout_seconds` | 30 秒 | 超时转 L3 |
| 整组否决上限 `max_reject_before_takeover` | 2 次 | 连续两次否决转 L3 |
| 回退率上限 `fallback_rate_limit` | 10% | 超过则暂停新增 L1，需主管复测批准恢复 |
| 历史失败接管阈值 `history_takeover_failures` | 2 次 | `delivery_history` 失败 ≥2 次转 L3 |
| 末端接驳步行速度 `connector_walk_speed_m_per_min` | 80 米/分钟 | 点位到接入节点的接驳段耗时 |

## 4. 关键词清单

| 类别 | 关键词 |
|---|---|
| 停派级天气 `weather_stop` | 停派、封路、红色预警、暴雪、道路封闭 |
| 预警级天气 `weather_warning` | 中雪、大雪、降雪、结冰、预警、能见度较低 |
| 高风险物品特征 `high_risk_item_features` | 贵重物品、需本人签收、需冷藏、冷冻、生鲜、易腐、有保质期 |
| 争议异常类型 `history_controversy_exception_types` | 拒收、退货 |

## 5. 候选运力规则

- **包含**：收派员 + 无人车。
- **收派员条件**：`online == true`；点位 `zone_id ∈ courier.service_areas`；当前路线任务数 < `capacity_orders`。
- **无人车条件**：`online == true` 且 `status != "maintenance"`；点位 `zone_id ∈ vehicle.service_areas`；当前时间在 `operating_hours` 内；对应 `routing_mode` 的路网能到达点位 `access_node`。
- **路径规则**：沿地图 `edges` 做 Dijkstra（按 `routing.json` 的通行模式过滤道路），人工模式加 `connector_edges` 接驳；禁止点位之间直线跳跃。
- **候选输出**：`resource_id / resource_type / name / routing_mode / distance_m / connector_m / eta_minutes / eta_at / slack_minutes / valid`；被排除运力记录排除原因。

## 6. 判定规则表（G01–G14）

| 编号 | 层级 | 规则 | 可观测触发条件 | 智能体动作 |
|---|---|---|---|---|
| G01 | L3 | 数据不完整或点位无效 | `norm_x/norm_y` 匹配不到地图 24 个 `delivery_points`，或 `address` 为空，或 `deadline <= eligible_at` | 停止自动处理，生成人工工单核实数据 |
| G02 | L3 | 时效不可行 | `eligible_at >= deadline`，或所有候选路线 `slack_minutes < 0` | 列出不可行原因，交人工调整/改派/改约 |
| G03 | L3 | 无可用运力 | 候选池为空（片区无在线运力、容量已满、无人车维护且无人工替代、道路不可达） | 提示人工跨片区调人或启用备用运力 |
| G04 | L3 | 停派级天气 | `weather_forecast` 含停派级天气关键词 | 人工决定是否暂停派送 / 调整时效 |
| G05 | L3 | 历史多次失败或争议异常 | `delivery_history` 失败次数 ≥ 2，或历史 `exception_type` ∈ {拒收, 退货} | 人工联系客户并核实处理 |
| G06 | L3 | 高价值件异常 | 已派单后发生异常且（`item_price ≥ 5000` 或 `item_features` 含“贵重物品”） | 人工接管处理异常，不允许智能体自主处置 |
| G07 | L2 | 高价值件首次派单 | `item_price ≥ 5000` 或 `item_features` 含“贵重物品” | 给出候选+推荐，人工确认；签收须人工核验 |
| G08 | L2 | 客户特殊要求 / 高风险物品 | `customer_note` 非空，或 `item_features` 命中高风险物品特征关键词 | 给出候选+推荐，人工确认 |
| G09 | L2 | 天气预警 | `weather_forecast` 含预警级天气关键词（且未命中 G04） | 给出候选+推荐，人工确认是否继续/改约/延时 |
| G10 | L2 | 时效余量不足 | `0 ≤ best_slack_minutes ≤ 15` | 给出候选+推荐，人工确认 |
| G11 | L2 | 最优候选并列 | 存在第二个候选且 `gap = best_slack − second_slack ≤ 0` | 列出并列候选与推荐，人工选择 |
| G12 | L2 | 异常后重新派送 | `delivery_history` 非空且失败次数 < 2 | 给出候选+推荐，人工确认地址/联系结果 |
| G13 | L2 | 物品价格未知 | `item_price` 为空（`price_basis` 为按品类估值-低/中/高） | 给出候选+推荐，人工确认是否按高价值处理 |
| G14 | L1 | 可自主执行 | G01–G13 均未命中，且 `best_slack_minutes > 15`、最优候选唯一（`gap > ε`）、所有站点 `slack ≥ 0` | 直接下发最优候选并写入回执 |

> 说明：低风险物品特征（易碎、怕压、怕潮、液体、锂电池、不可倒置等）不单独升级，由智能体在提醒中处理；若与高价值或客户要求叠加，按对应规则升级。

## 7. 已派单后异常分流

| 异常类型 | L1 智能体处理 | L2 人工确认 | L3 人工接管 |
|---|---|---|---|
| 改址 | 新地址在同一点位/同片区，路网可重算且 `best_slack > 15`，非高价值/无特殊要求 | 跨点位/跨片区、余量 ≤15、需确认新地址可行性 | 新地址超出服务范围、无可行路线、高价值件 |
| 无人接 | 首次发生且当日仍可二次派送/改约（余量 >15） | 需跨天改约或客户联系结果需确认 | 第 2 次及以上无人接 |
| 无法进入 | 首次发生、记录原因并自动转驿站/二次派送（路线可行） | 园区/门禁原因需人工协调 | 重复无法进入或高价值件 |
| 拒收 | 非高价值、非破损争议，智能体触发退回流程并释放运力 | 破损/争议/拒收原因需核实 | 高价值件、客户投诉争议 |
| 退货 | 非高价值、非破损争议，智能体触发退货流程并释放运力 | 破损/争议/退货原因需核实 | 高价值件、客户投诉争议 |
| 天气突变 | 预警但受影响订单重算后全部可行且 `best_slack > 15` | 部分订单余量 ≤15，或中雪/结冰需人工确认是否继续 | 停派/封路/大面积不可行，需人工决定暂停 |

## 8. 回退（Fallback）机制

### L1 回退

| 项 | 内容 |
|---|---|
| 触发条件 | 下发后回执延迟或写入失败；下发前二次校验候选签名变化（路线/容量/片区变化）；执行中出现需 L2/L3 的异常；高价值件签收核验未通过 |
| 回退动作 | 原任务不生效或撤回，转入 L2/L3；回执未知时冻结重发并人工核对 |
| 责任归属 | 智能体/系统；人工接管后转人工 |

### L2 升级

| 项 | 内容 |
|---|---|
| 触发条件 | 确认等待超过 30 秒；连续整组否决达到 2 次；人工确认后路线/候选发生变化 |
| 处理动作 | 超时或两次否决 → 转 L3；路线变化 → 回退重算，仍变化 → 转 L3 |
| 责任归属 | 人工确认人 |

### L3 人工接管

| 项 | 内容 |
|---|---|
| 触发条件 | 人工决策后仍无可行方案；客户失联升级 |
| 处理动作 | 保持人工工单，不自动恢复 |
| 责任归属 | 人工调度员 |

### 全局熔断

| 项 | 内容 |
|---|---|
| 触发条件 | 已核实 L1 回退率下界（L1 撤回数 / L1 生效数）> 10% |
| 处理动作 | 自动暂停新增 L1，需主管复测批准后恢复；恢复仅对后续订单生效 |
| 责任归属 | 主管审批 |

## 9. 判定输出格式

必需字段：

`dispatch_id, level, level_label, rules, reason, evaluated_at, point, candidates, excluded, recommended, fallback_conditions, responsible`

候选字段：

`resource_id, resource_type, name, routing_mode, distance_m, connector_m, eta_minutes, eta_at, slack_minutes, valid`

示例：

```json
{
  "dispatch_id": "SF2600001",
  "level": "L2",
  "level_label": "人工确认",
  "rules": ["G07", "G09"],
  "reason": "高价值件首次派单；天气预警；需人工确认候选",
  "evaluated_at": 1797294600,
  "point": { "point_id": "P01", "name": "工大一校区·主楼", "zone_id": "A", "access_node": "MAIN" },
  "candidates": [
    {
      "resource_id": "C01", "resource_type": "courier", "name": "陈志远",
      "routing_mode": "human_ebike", "distance_m": 190.0, "connector_m": 15.8,
      "eta_minutes": 5.6, "eta_at": 1797294936, "slack_minutes": 610.4, "valid": true
    }
  ],
  "excluded": [{ "resource_id": "V03", "reason": "维护中（online=false）" }],
  "recommended": "C01",
  "fallback_conditions": ["人工确认超时 30 秒 → L3", "连续 2 次整组否决 → L3"],
  "responsible": "人工确认人"
}
```
