# -*- coding: utf-8 -*-
"""SFAgent MCP Server（纯标准库实现，stdio 传输，JSON-RPC 2.0 按行分隔）。

暴露 4 个智能体的能力为 MCP Tools：
  takeover_judge / judge_stats                  Agent 1 接管判定
  plan_delivery                                 Agent 2 多件装载与路径规划
  audit_and_dispatch                            Agent 3 审核 → 退回修订 → 通过下发任务队列
  dispatch_pipeline                             Agent 1→2→3 端到端流水线
  monitor_status / monitor_tick / monitor_simulate  Agent 4 任务队列实时监控

用法（由 MCP 客户端启动，或手动测试）：
    python mcp_server/sfagent_mcp_server.py
    echo '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' | python mcp_server/sfagent_mcp_server.py
"""
import json
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
import orchestrator as orch  # noqa: E402
import plan_agent as pa  # noqa: E402

SERVER_NAME = "sfagent-dispatch"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "takeover_judge",
        "description": "Agent 1：对单张订单做 L1 智能体自主 / L2 人工确认 / L3 人工接管 三层判定，"
                       "含内置 Dijkstra 路径与候选运力余量计算。",
        "inputSchema": {
            "type": "object",
            "properties": {"dispatch_id": {"type": "string", "description": "派单ID，如 SF2600001"}},
            "required": ["dispatch_id"],
        },
    },
    {
        "name": "judge_stats",
        "description": "Agent 1：批量判定订单（可按 date/wave/limit 过滤）并返回层级与规则命中统计。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "到达日期 YYYY-MM-DD，默认 2026-12-15"},
                "wave": {"type": "string", "description": "波次 W1–W6"},
                "limit": {"type": "integer", "description": "只取前 N 单"},
            },
        },
    },
    {
        "name": "plan_delivery",
        "description": "Agent 2：给定一批订单做多件装载、多趟次、路网多停靠点路径规划（紧急度优先插入）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "默认 2026-12-15"},
                "wave": {"type": "string", "description": "波次 W1–W6"},
                "batch": {"type": "string", "description": "完整批次号，如 B20261215-W1"},
                "limit": {"type": "integer", "description": "只取前 N 单"},
                "ids": {"type": "array", "items": {"type": "string"}, "description": "指定派单ID列表"},
                "at": {"type": "string", "description": "规划起始时刻 HH:MM"},
                "resources": {"type": "array", "items": {"type": "string"}, "description": "只用指定运力"},
                "revision": {"type": "object", "description": "审核退回后的修改指令（exclude_resources/boost_orders/avoid_order_resources/force_unassign）"},
                "include_plan": {"type": "boolean", "description": "是否返回完整方案（含每趟路径）"},
            },
        },
    },
    {
        "name": "route_recommend",
        "description": "Agent 2 单票路径推荐：为 Agent 1 判定的 L1/L2 订单给出推荐运力、实时起点状态（在途需先送完当前趟回网点）、"
                       "路网路径、ETA 与余量；L3 订单不应调用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dispatch_id": {"type": "string"},
                "at": {"type": "string", "description": "评估时刻 HH:MM（默认订单 eligible_at）"},
                "ts": {"type": "integer", "description": "评估时刻 Unix 时间戳（优先于 at）"},
            },
            "required": ["dispatch_id"],
        },
    },
    {
        "name": "audit_and_dispatch",
        "description": "Agent 3：对 Agent 2 的规划做独立审核（A01–A07）；不合格自动退回 Agent 2 修订（最多 max_rounds 轮），"
                       "通过则下发到 runtime/queues/ 任务队列；运力不足等不可修复问题升级人工。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "默认 2026-12-15"},
                "wave": {"type": "string", "description": "波次 W1–W6"},
                "batch": {"type": "string"},
                "limit": {"type": "integer"},
                "ids": {"type": "array", "items": {"type": "string"}},
                "at": {"type": "string", "description": "规划起始时刻 HH:MM"},
                "resources": {"type": "array", "items": {"type": "string"}},
                "max_rounds": {"type": "integer", "description": "最大修订轮次，默认读 config/audit_rules.json（3）"},
                "dispatch": {"type": "boolean", "description": "false 时只审核修订不下发，默认 true"},
                "include_plan": {"type": "boolean"},
            },
        },
    },
    {
        "name": "dispatch_day",
        "description": "全天多波次滚动调度：按 W1→W6 到港批次逐批执行 Agent 2 规划（负载均衡、基于上一批回网点时刻）→ "
                       "Agent 3 审核 → 追加进任务队列；超出运力/上限的订单升级人工。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "默认 2026-12-15"},
                "waves": {"type": "array", "items": {"type": "string"}, "description": "只跑指定波次，如 [\"W1\",\"W2\"]"},
                "limit": {"type": "integer", "description": "当日只取前 N 单"},
                "max_rounds": {"type": "integer"},
                "dispatch": {"type": "boolean", "description": "false 只审核不写队列"},
                "include_plan": {"type": "boolean"},
            },
        },
    },
    {
        "name": "dispatch_pipeline",
        "description": "端到端流水线：Agent 1 判定筛选（默认 L1+L2）→ Agent 2 规划 → Agent 3 审核修订并下发任务队列。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "date": {"type": "string", "description": "默认 2026-12-15"},
                "wave": {"type": "string"},
                "batch": {"type": "string"},
                "limit": {"type": "integer"},
                "ids": {"type": "array", "items": {"type": "string"}},
                "at": {"type": "string"},
                "resources": {"type": "array", "items": {"type": "string"}},
                "include_levels": {"type": "array", "items": {"type": "string"}, "description": "纳入规划的层级，默认 [L1, L2]"},
                "max_rounds": {"type": "integer"},
            },
        },
    },
    {
        "name": "monitor_status",
        "description": "Agent 4：查看当前任务队列快照（各运力状态/当前位置/待送停靠点、订单计数、异常、超时风险、最近告警）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "resource": {"type": "string", "description": "只看某个运力，如 C02"},
                "alert_limit": {"type": "integer", "description": "返回最近 N 条告警，默认 20"},
            },
        },
    },
    {
        "name": "monitor_tick",
        "description": "Agent 4：把任务队列推进到指定时刻，可注入运力延误与订单异常事件（改址/拒收/退货/无人接/无法进入），返回新告警与状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "at": {"type": "string", "description": "时刻 HH:MM（按队列日期换算）；省略用当前时间"},
                "now_ts": {"type": "integer", "description": "Unix 时间戳（优先于 at）"},
                "delays": {"type": "object", "description": "运力延误分钟，如 {\"C02\": 10}"},
                "events": {"type": "array", "items": {"type": "string"}, "description": "订单异常，如 [\"SF2600001:拒收\"]"},
            },
        },
    },
    {
        "name": "monitor_positions",
        "description": "Agent 4：查看实时位置快照 runtime/positions/live.json（来源 simulated=队列推演 / gps=外部上报），"
                       "含坐标 x/y、所在节点/路段进度、状态。",
        "inputSchema": {
            "type": "object",
            "properties": {"resource": {"type": "string", "description": "只看某个运力，如 C02"}},
        },
    },
    {
        "name": "report_positions",
        "description": "外部实时位置上报（GPS/车载）：写入 runtime/positions/live.json（source=gps），Agent 1/2 会优先采用；"
                       "上报超过 3 分钟未更新自动回退到队列推演位置。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "positions": {"type": "object", "description": "{\"C02\": {\"x\": 780, \"y\": 600}} 或 {\"C02\": {\"node_id\": \"MAIN\"}}"},
                "at": {"type": "string", "description": "上报时刻 HH:MM；省略用当前时间"},
                "ts": {"type": "integer", "description": "上报 Unix 时间戳（优先于 at）"},
            },
            "required": ["positions"],
        },
    },
    {
        "name": "pending_queue",
        "description": "查看到件异常生成的待处理任务队列（runtime/pending_queue.json）：pending 按 FIFO 排列、processed 为处理结果（含 Agent 1 判定与 Agent 2 路径推荐）。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "process_pending",
        "description": "按 FIFO 处理待处理任务队列：从队首取任务交 Agent 1 重新判定 L1/L2/L3，L1/L2 且非逆向再交 Agent 2 生成路径推荐；"
                       "拒收/退货走逆向；L3 人工接管。limit=1 处理下一个，0 或 'all' 处理全部。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"description": "处理条数：1（默认）/ N / 0 或 'all'"},
                "at": {"type": "string", "description": "处理时刻 HH:MM"},
                "ts": {"type": "integer"},
            },
        },
    },
    {
        "name": "report_exception",
        "description": "到件异常回退：回退原任务（rolled_back）→ 生成带 delivery_history 标记的新订单（-R1…）→ 追加到待处理任务队列尾部"
                       "（不立刻交 Agent 1，等待 process_pending 按 FIFO 处理）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dispatch_id": {"type": "string", "description": "发生异常的订单，如 SF2600162"},
                "exception_type": {"type": "string", "enum": ["改址", "拒收", "退货", "无人接", "无法进入"]},
                "new_point_id": {"type": "string", "description": "改址时的新点位ID（P01–P24），省略则取同片区最近的其他点位"},
                "at": {"type": "string", "description": "异常时刻 HH:MM（按队列日期）；省略用当前时间"},
                "ts": {"type": "integer", "description": "异常时刻 Unix 时间戳（优先于 at）"},
            },
            "required": ["dispatch_id", "exception_type"],
        },
    },
    {
        "name": "monitor_simulate",
        "description": "Agent 4：按步长从 start 到 end 模拟推进任务队列，可注入定时延误/异常，返回最终计数与告警。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "start": {"type": "string", "description": "默认 08:10"},
                "end": {"type": "string", "description": "默认 20:00"},
                "step": {"type": "integer", "description": "步长分钟，默认 10"},
                "delays": {"type": "array", "items": {"type": "string"}, "description": "如 [\"10:30:C03:15\"]"},
                "events": {"type": "array", "items": {"type": "string"}, "description": "如 [\"11:00:SF2600001:无人接\"]"},
            },
        },
    },
]


def call_tool(name, args):
    args = dict(args or {})
    if name == "takeover_judge":
        return orch.run_judge(dispatch_id=args["dispatch_id"])
    if name == "judge_stats":
        return orch.run_judge(date=args.get("date", "2026-12-15"), wave=args.get("wave"),
                              limit=args.get("limit", 0))
    if name == "plan_delivery":
        return orch.run_plan(date=args.get("date", "2026-12-15"), wave=args.get("wave"),
                             batch=args.get("batch"), limit=args.get("limit", 0), ids=args.get("ids"),
                             at=args.get("at"), resources=args.get("resources"),
                             revision=args.get("revision"), include_plan=bool(args.get("include_plan")))
    if name == "route_recommend":
        store = orch.get_store()
        order = store.order_by_id(args["dispatch_id"])
        if order is None:
            raise ValueError(f"未找到订单 {args['dispatch_id']}")
        ev = args.get("ts")
        if ev is None and args.get("at"):
            ev = pa.ts_on(order.get("arrival_date") or "2026-12-15", args["at"])
        return pa.recommend_for_order(store, order, evaluated_at=ev)
    if name == "audit_and_dispatch":
        return orch.run_audit_dispatch(date=args.get("date", "2026-12-15"), wave=args.get("wave"),
                                       batch=args.get("batch"), limit=args.get("limit", 0),
                                       ids=args.get("ids"), at=args.get("at"), resources=args.get("resources"),
                                       max_rounds=args.get("max_rounds"), dispatch=args.get("dispatch", True),
                                       include_plan=bool(args.get("include_plan")))
    if name == "dispatch_day":
        return orch.run_day_dispatch(date=args.get("date", "2026-12-15"), limit=args.get("limit", 0),
                                     waves=args.get("waves"), max_rounds=args.get("max_rounds"),
                                     dispatch=args.get("dispatch", True),
                                     include_plan=bool(args.get("include_plan")))
    if name == "dispatch_pipeline":
        return orch.run_pipeline(date=args.get("date", "2026-12-15"), wave=args.get("wave"),
                                 batch=args.get("batch"), limit=args.get("limit", 0), ids=args.get("ids"),
                                 at=args.get("at"), resources=args.get("resources"),
                                 include_levels=args.get("include_levels", ["L1", "L2"]),
                                 max_rounds=args.get("max_rounds"))
    if name == "monitor_status":
        return orch.run_monitor("status", resource=args.get("resource"),
                                alert_limit=args.get("alert_limit", 20))
    if name == "monitor_tick":
        return orch.run_monitor("tick", at=args.get("at"), now_ts=args.get("now_ts"),
                                delays=args.get("delays"), events=args.get("events"))
    if name == "monitor_positions":
        return orch.run_monitor("positions", resource=args.get("resource"))
    if name == "report_positions":
        return orch.run_monitor("report", reports=args.get("positions"), at=args.get("at"),
                                now_ts=args.get("ts"))
    if name == "pending_queue":
        return orch.pending_queue()
    if name == "process_pending":
        return orch.process_pending_queue(limit=args.get("limit", 1), at=args.get("at"),
                                          now_ts=args.get("ts"))
    if name == "report_exception":
        return orch.report_exception(dispatch_id=args["dispatch_id"], exception_type=args["exception_type"],
                                     new_point_id=args.get("new_point_id"), at=args.get("at"),
                                     now_ts=args.get("ts"))
    if name == "monitor_simulate":
        return orch.run_monitor("simulate", start=args.get("start", "08:10"),
                                end=args.get("end", "20:00"), step=args.get("step", 10),
                                delays=args.get("delays"), events=args.get("events"))
    raise ValueError(f"未知工具 {name}")


def _result(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg):
    """处理单条 JSON-RPC 消息；通知类消息返回 None。"""
    method = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}

    if method == "initialize":
        return _result(mid, {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": False, "listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if method in ("notifications/initialized", "initialized", "notifications/cancelled"):
        return None
    if method == "ping":
        return _result(mid, {})
    if method == "tools/list":
        return _result(mid, {"tools": TOOLS})
    if method == "resources/list":
        return _result(mid, {"resources": []})
    if method == "prompts/list":
        return _result(mid, {"prompts": []})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        try:
            out = call_tool(name, args)
            text = json.dumps(out, ensure_ascii=False)
            return _result(mid, {"content": [{"type": "text", "text": text}], "isError": False})
        except Exception as e:  # 返回 isError 让调用方看到错误详情
            text = json.dumps({"error": str(e), "tool": name, "trace": traceback.format_exc(limit=3)},
                              ensure_ascii=False)
            return _result(mid, {"content": [{"type": "text", "text": text}], "isError": True})
    if mid is None:
        return None
    return _error(mid, -32601, f"Method not found: {method}")


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError as e:
            sys.stdout.write(json.dumps(_error(None, -32700, f"Parse error: {e}")) + "\n")
            sys.stdout.flush()
            continue
        if isinstance(msg, list):  # 兼容 JSON-RPC batch
            responses = [r for r in (handle(m) for m in msg if isinstance(m, dict)) if r is not None]
            if responses:
                sys.stdout.write(json.dumps(responses, ensure_ascii=False) + "\n")
        else:
            resp = handle(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
