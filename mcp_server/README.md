# SFAgent MCP Server

文件：`mcp_server/sfagent_mcp_server.py`（**纯 Python 标准库**实现，无第三方依赖；stdio 传输，按行分隔 JSON-RPC 2.0）

把 4 个智能体（判定 / 规划 / 审核下发 / 实时监控）的 12 个能力暴露为 MCP Tools，任何 MCP 客户端（Claude Desktop、Claude Code 等）都可以直接调用。

## 启动方式

由 MCP 客户端按配置拉起（无需手动运行）：

```json
{
  "mcpServers": {
    "sfagent": {
      "command": "python",
      "args": ["C:/Users/18896/Desktop/SFAgent/mcp_server/sfagent_mcp_server.py"]
    }
  }
}
```

手动测试（逐行发送 JSON-RPC）：

```bash
echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | python mcp_server/sfagent_mcp_server.py
```

支持的方法：`initialize`、`notifications/initialized`、`ping`、`tools/list`、`tools/call`、`resources/list`、`prompts/list`；兼容批量请求。`tools/call` 返回 `content:[{type:"text", text:"<JSON>"}]`，业务异常返回 `isError:true`。

## Tools 列表

| Tool | 对应智能体 | 参数 | 说明 |
|---|---|---|---|
| `takeover_judge` | Agent 1 | `dispatch_id` | 单张订单 L1/L2/L3 判定（含路网 ETA、候选余量、回退条件） |
| `judge_stats` | Agent 1 | `date? wave? limit?` | 批量判定统计（层级计数、规则命中计数） |
| `route_recommend` | Agent 2 | `dispatch_id` `at?` `ts?` | 单票路径推荐（L1/L2 订单）：推荐运力、实时起点、路网路径、ETA、余量 |
| `plan_delivery` | Agent 2 | `date? wave? batch? limit? ids? at? resources? revision? include_plan?` | 多件装载 + 多趟次 + 路网多停靠点路径规划 |
| `audit_and_dispatch` | Agent 3 | `date? wave? batch? limit? ids? at? resources? max_rounds? dispatch? include_plan?` | 独立审核 → 退回修订（≤3 轮）→ 通过写 `runtime/queues/` |
| `dispatch_day` | Agent 2→3 多波次 | `date? waves? limit? max_rounds? dispatch? include_plan?` | 全天多波次滚动调度 W1→W6：逐批 规划→审核→追加进队列（负载均衡），超运力升级人工 |
| `dispatch_pipeline` | Agent 1→2→3 | `date? wave? batch? limit? ids? at? resources? include_levels? max_rounds?` | 先判定筛选（默认 L1+L2），再规划、审核、下发 |
| `monitor_status` | Agent 4 | `resource? alert_limit?` | 任务队列快照（运力状态/当前位置/待送点、计数、异常、超时风险、告警） |
| `monitor_tick` | Agent 4 | `at? now_ts? delays? events?` | 推进队列到某时刻，注入运力延误 `{"C03":10}` 与订单异常 `["SF2600001:拒收"]` |
| `pending_queue` | Agent 4 | — | 查看待处理任务队列（异常新单 FIFO）与处理结果 |
| `process_pending` | Agent 4 | `limit? at? ts?` | 按 FIFO 处理待处理任务：Agent 1 重新判定 → Agent 2 路径推荐 |
| `report_exception` | Agent 4 | `dispatch_id` `exception_type` `new_point_id?` `at?` `ts?` | 到件异常回退：原单 rolled_back + 生成带 history 新单 + 追加到待处理队列尾部 |
| `monitor_simulate` | Agent 4 | `start? end? step? delays? events?` | 按步长模拟推进全天，返回最终计数与告警 |
| `monitor_positions` | Agent 4 | `resource?` | 实时位置快照 `runtime/positions/live.json`（坐标/节点/路段进度/来源 simulated\|gps） |
| `report_positions` | Agent 4 | `positions` `at?` `ts?` | 外部 GPS/车载位置上报（source=gps，3 分钟内优先生效，过期回退队列推演） |

## 调用示例（tools/call）

```json
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"takeover_judge","arguments":{"dispatch_id":"SF2600001"}}}
{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"audit_and_dispatch","arguments":{"date":"2026-12-15","wave":"W1"}}}
{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"monitor_tick","arguments":{"at":"10:00","delays":{"C03":10},"events":["SF2600001:拒收"]}}}
{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"dispatch_pipeline","arguments":{"date":"2026-12-15","wave":"W1"}}}
```

## 已测试

用 stdio 管道依次调用 initialize → tools/list（返回 12 个工具，含 `dispatch_day` / `monitor_positions` / `report_positions`）→ monitor_positions(C01) 返回网点 ST 坐标 (615, 725) → takeover_judge(SF2600001) 返回 L2/G11、推荐 C01（起点来源 simulated/ST）→ audit_and_dispatch(W1) PASS 下发 `PLAN-20261215-W1-001`（537 单 / 18 趟）→ monitor_tick 注入延误与拒收并更新 live_positions，全部正常。
