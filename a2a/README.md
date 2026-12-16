# SFAgent A2A Server / Client

A2A（Agent-to-Agent）协议实现，纯标准库 HTTP + JSON-RPC 2.0，把 SFAgent 4 个智能体作为可被其它 Agent 发现和调用的远程 Agent 暴露。

文件：
- `a2a/a2a_server.py`　服务端（Agent Card + JSON-RPC 端点 + 任务记录）
- `a2a/a2a_client.py`　命令行客户端
- 任务持久化：`runtime/a2a_tasks.json`

## 启动

```bash
python a2a/a2a_server.py --host 127.0.0.1 --port 8765
```

端点：
- `GET /.well-known/agent-card.json`：Agent Card（`name / description / version / protocolVersion: 0.3.0 / url / capabilities{streaming:false,...} / skills[]`）
- `POST /`：JSON-RPC 2.0，支持 `message/send`、`tasks/get`、`tasks/cancel`；`message/stream` 返回“不支持流式”

## Agent Card 技能（skills）

| skillId | 对应智能体 | 参数示例 |
|---|---|---|
| `takeover-judge` | Agent 1 判定 | `"SF2600001"` 或 `{"date":"2026-12-15","wave":"W1","limit":100}` |
| `delivery-plan` | Agent 2 规划 | `{"date":"2026-12-15","wave":"W1"}` |
| `audit-dispatch` | Agent 3 审核下发 | `{"date":"2026-12-15","wave":"W1"}` / `{"day":true,"date":"2026-12-15"}`（全天多波次 W1→W6） / `{"wave":"W1","dispatch":false}` |
| `fleet-monitor` | Agent 4 实时监控 | `{"action":"status"}` / `{"action":"tick","at":"10:00","delays":{"C03":10},"events":["SF2600001:拒收"]}` / `{"action":"simulate","start":"08:10","end":"20:00","step":10}` / `{"action":"positions","resource":"C02"}` / `{"action":"report","positions":{"C02":{"x":780,"y":600}},"at":"09:30"}` |
| `dispatch-pipeline` | Agent 1→2→3 流水线 | `{"date":"2026-12-15","wave":"W1"}` |

### 如何选择技能（`message/send` 的 `params.message`）

- `message.metadata.skillId` 指定（推荐）
- 或文本以 `@skill-id {json}` 开头，如 `"@audit-dispatch {\"wave\":\"W1\"}"`
- 或纯文本派单ID（自动走 `takeover-judge`）
- 或 `parts:[{kind:"data", data:{...}}]` 数据部件 + `metadata.skillId`
- 不指定 skillId 只给含 `date/wave` 的 JSON 时默认走 `dispatch-pipeline`

### 请求 / 响应格式

请求（JSON-RPC）：

```json
{
  "jsonrpc": "2.0", "id": "req-1", "method": "message/send",
  "params": {
    "message": {
      "role": "user", "messageId": "msg-001", "kind": "message",
      "parts": [{"kind": "text", "text": "{\"date\":\"2026-12-15\",\"wave\":\"W1\"}"}],
      "metadata": {"skillId": "audit-dispatch"}
    }
  }
}
```

响应 `result` 为 A2A Task 对象：

```json
{
  "id": "task-xxxxxxxxxxxx", "contextId": "ctx-xxxxxxxxxxxx", "kind": "task",
  "status": {"state": "completed", "timestamp": "2026-12-15T23:10:00+08:00"},
  "history": [ {用户 message}, {agent message} ],
  "artifacts": [{"artifactId": "art-...", "name": "audit-dispatch-result",
                 "parts": [{"kind": "text", "text": "<结果 JSON 字符串>"}],
                 "metadata": {"skillId": "audit-dispatch"}}],
  "metadata": {"skillId": "audit-dispatch"}
}
```

失败时 `status.state="failed"`，`status.message.parts[0].text` 为错误说明（如未知 skillId、缺少派单等），任务仍保存并可用 `tasks/get` 查询。`tasks/cancel` 对已结束任务返回 JSON-RPC 错误 `-32002`；不存在的任务 `-32001`；未知方法 `-32601`。

## 客户端用法

```bash
# 查看 Agent Card
python a2a/a2a_client.py --url http://127.0.0.1:8765 --card

# 调用技能
python a2a/a2a_client.py --url http://127.0.0.1:8765 --skill takeover-judge --text SF2600001
python a2a/a2a_client.py --url http://127.0.0.1:8765 --skill audit-dispatch --args '{"date":"2026-12-15","wave":"W1"}'
python a2a/a2a_client.py --url http://127.0.0.1:8765 --skill fleet-monitor --args '{"action":"tick","at":"10:00","delays":{"C03":10},"events":["SF2600001:拒收"]}'
python a2a/a2a_client.py --url http://127.0.0.1:8765 --skill fleet-monitor --args '{"action":"simulate","start":"08:10","end":"20:00","step":20}'
python a2a/a2a_client.py --url http://127.0.0.1:8765 --task task-xxxxxxxxxxxx
# 加 --raw 输出完整原始 JSON-RPC 响应；--args 不给 --skill 时含 date/wave 默认走 dispatch-pipeline
```

## 已测试

服务端启动后：Agent Card 返回 5 个技能；`takeover-judge` 返回 L1/G14 推荐 C02 余量 338.08；`audit-dispatch` W1 返回 PASS 并下发 `PLAN-20261215-W1-005`；`fleet-monitor` tick（C03 延误 10 分钟 + SF2600001 拒收）返回 537 单计数与 exception；`fleet-monitor` simulate 返回 completed（536 送达 / 1 异常 / 7 迟到）；未知 skillId 返回 `state=failed` 及可选技能列表。
