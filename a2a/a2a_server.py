# -*- coding: utf-8 -*-
"""SFAgent A2A Server（Agent-to-Agent 协议，纯标准库 HTTP + JSON-RPC 2.0）。

启动：
    python a2a/a2a_server.py --host 127.0.0.1 --port 8765

端点：
    GET  /.well-known/agent-card.json   Agent Card（名称、能力、技能列表）
    POST /                              JSON-RPC：message/send、tasks/get、tasks/cancel

request message 选择技能的方式：
    - message.metadata.skillId
    - 或 text 以 "@skill-id {json参数}" 开头，如 "@audit-dispatch {\"wave\":\"W1\"}"
    - 或纯文本派单ID（自动走 takeover-judge），如 "SF2600001"
技能（skills）：
    takeover-judge / delivery-plan / audit-dispatch / fleet-monitor / dispatch-pipeline
任务记录持久化在 runtime/a2a_tasks.json。
"""
import argparse
import json
import re
import sys
import threading
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
import orchestrator as orch  # noqa: E402

TZ_SH = orch.jj.TZ_SH
RUNTIME_DIR = ROOT / "runtime"
TASKS_PATH = RUNTIME_DIR / "a2a_tasks.json"

SKILLS = [
    {
        "id": "takeover-judge",
        "name": "接管判定（Agent 1）",
        "description": "对单张订单做 L1 智能体自主 / L2 人工确认 / L3 人工接管 三层判定，含路网 ETA 与候选运力余量；"
                       "不传 dispatch_id 时按 date/wave/limit 批量统计。",
        "tags": ["judge", "takeover", "L1", "L2", "L3"],
        "examples": ["SF2600001", "{\"date\":\"2026-12-15\",\"wave\":\"W1\",\"limit\":100}"],
        "inputModes": ["application/json", "text/plain"],
        "outputModes": ["application/json"],
    },
    {
        "id": "delivery-plan",
        "name": "多件配送路径规划（Agent 2）",
        "description": "给定一批订单做多件装载、多趟次、路网多停靠点路径规划（Dijkstra 最短路，紧急度优先插入）。",
        "tags": ["plan", "VRP", "route", "loading"],
        "examples": ["{\"date\":\"2026-12-15\",\"wave\":\"W1\"}", "{\"ids\":[\"SF2600001\",\"SF2600002\"]}"],
        "inputModes": ["application/json"],
        "outputModes": ["application/json"],
    },
    {
        "id": "audit-dispatch",
        "name": "审核与下发任务队列（Agent 3）",
        "description": "独立复核 Agent 2 规划（A01–A07），不合格退回修订（最多 max_rounds 轮），通过则下发到 runtime/queues/ 任务队列；传 {\"day\":true} 走全天多波次滚动调度 W1→W6。",
        "tags": ["audit", "dispatch", "task-queue"],
        "examples": ["{\"date\":\"2026-12-15\",\"wave\":\"W1\"}", "{\"date\":\"2026-12-15\",\"wave\":\"W1\",\"dispatch\":false}"],
        "inputModes": ["application/json"],
        "outputModes": ["application/json"],
    },
    {
        "id": "fleet-monitor",
        "name": "任务队列实时监控（Agent 4）",
        "description": "维护并推进配送员/无人车任务队列：action=status 查看快照；action=tick 推进到某时刻并可注入延误/异常事件；"
                       "action=simulate 按步长模拟推进并汇总告警；action=positions 查看实时位置；"
                       "action=report 外部 GPS 位置上报；action=exception 异常回退并加入待处理队列；action=pending / process_pending 查看与处理待处理任务队列。",
        "tags": ["monitor", "task-queue", "alerts"],
        "examples": ["{\"action\":\"status\"}", "{\"action\":\"tick\",\"at\":\"10:00\",\"delays\":{\"C03\":10},\"events\":[\"SF2600001:拒收\"]}",
                     "{\"action\":\"simulate\",\"start\":\"08:10\",\"end\":\"20:00\",\"step\":10}"],
        "inputModes": ["application/json"],
        "outputModes": ["application/json"],
    },
    {
        "id": "dispatch-pipeline",
        "name": "端到端调度流水线（Agent 1→2→3）",
        "description": "先由 Agent 1 判定筛选（默认纳入 L1+L2，L3 留人工），再交 Agent 2 规划、Agent 3 审核修订并下发任务队列。",
        "tags": ["pipeline", "judge", "plan", "audit", "dispatch"],
        "examples": ["{\"date\":\"2026-12-15\",\"wave\":\"W1\"}"],
        "inputModes": ["application/json"],
        "outputModes": ["application/json"],
    },
]
SKILL_IDS = [s["id"] for s in SKILLS]

LOCK = threading.Lock()


def iso_now():
    return datetime.now(TZ_SH).isoformat(timespec="seconds")


def new_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def load_tasks():
    if TASKS_PATH.exists():
        try:
            with open(TASKS_PATH, encoding="utf-8") as f:
                return json.load(f)
        except ValueError:
            return {}
    return {}


def save_tasks(tasks):
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(TASKS_PATH, "w", encoding="utf-8") as f:
        json.dump(tasks, f, ensure_ascii=False, indent=1)


def build_agent_card(base_url):
    return {
        "name": "SFAgent 顺丰末端收派调度智能体",
        "description": "顺丰末端网点收派调度多智能体系统：接管判定（L1/L2/L3）、多件装载与路径规划、审核下发、任务队列实时监控。"
                       "数据为模拟数据，仅用于比赛原型演示。",
        "version": "1.0.0",
        "protocolVersion": "0.3.0",
        "url": base_url.rstrip("/") + "/",
        "preferredTransport": "JSONRPC",
        "provider": {"organization": "SFAgent 比赛原型", "url": base_url.rstrip("/")},
        "capabilities": {"streaming": False, "pushNotifications": False, "stateTransitionHistory": True},
        "defaultInputModes": ["application/json", "text/plain"],
        "defaultOutputModes": ["application/json"],
        "skills": SKILLS,
    }


# ---------------------------------------------------------------------------
# 消息解析与技能执行
# ---------------------------------------------------------------------------
def _parse_text_args(text):
    text = (text or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("JSON 参数必须是对象")
        return data
    return None  # 非 JSON 文本


def parse_message(params):
    message = params.get("message")
    if not isinstance(message, dict):
        raise ValueError("缺少 message 对象")
    meta = message.get("metadata") or {}
    skill = meta.get("skillId") or meta.get("skill") or params.get("skillId")
    parts = message.get("parts") or []
    texts = []
    data_args = None
    for p in parts:
        if not isinstance(p, dict):
            continue
        if p.get("data") is not None and isinstance(p["data"], dict) and data_args is None:
            data_args = dict(p["data"])
        if p.get("text") is not None:
            texts.append(str(p["text"]))
    text = "\n".join(texts).strip()

    if skill:
        skill = str(skill).strip()
    elif text.startswith("@"):
        first, _, rest = text.partition(" ")
        if first[1:] in SKILL_IDS:
            skill = first[1:]
            text = rest.strip()

    args = None
    if data_args is not None:
        args = data_args
    if args is None and text:
        parsed = _parse_text_args(text)
        if parsed is not None:
            args = parsed
        elif re.fullmatch(r"SF\d+", text):
            skill = skill or "takeover-judge"
            args = {"dispatch_id": text}
        else:
            if not skill:
                raise ValueError(f"无法识别技能；请在 message.metadata.skillId 指定（可选：{', '.join(SKILL_IDS)}）")
            args = {"dispatch_id": text} if skill == "takeover-judge" else None
    if args is None:
        if skill is None:
            raise ValueError(f"缺少技能选择与参数；可用：{', '.join(SKILL_IDS)}")
        args = {}
    if skill is None:
        skill = "dispatch-pipeline" if ("wave" in args or "date" in args) else None
    if skill not in SKILL_IDS:
        raise ValueError(f"未知 skillId：{skill}（可选：{', '.join(SKILL_IDS)}）")
    return skill, args


def execute_skill(skill, args):
    a = dict(args or {})
    if skill == "takeover-judge":
        if a.get("dispatch_id"):
            return orch.run_judge(dispatch_id=a["dispatch_id"])
        return orch.run_judge(date=a.get("date", "2026-12-15"), wave=a.get("wave"), limit=a.get("limit", 0))
    if skill == "delivery-plan":
        if a.get("dispatch_id"):
            store = orch.get_store()
            order = store.order_by_id(a["dispatch_id"])
            if order is None:
                raise ValueError(f"未找到订单 {a['dispatch_id']}")
            ev = a.get("ts")
            if ev is None and a.get("at"):
                ev = orch.pa.ts_on(order.get("arrival_date") or "2026-12-15", a["at"])
            return orch.pa.recommend_for_order(store, order, evaluated_at=ev)
        return orch.run_plan(date=a.get("date", "2026-12-15"), wave=a.get("wave"), batch=a.get("batch"),
                             limit=a.get("limit", 0), ids=a.get("ids"), at=a.get("at"),
                             resources=a.get("resources"), revision=a.get("revision"),
                             include_plan=bool(a.get("include_plan")))
    if skill == "audit-dispatch":
        if a.get("day") or a.get("waves"):
            return orch.run_day_dispatch(date=a.get("date", "2026-12-15"), limit=a.get("limit", 0),
                                         waves=a.get("waves"), max_rounds=a.get("max_rounds"),
                                         dispatch=a.get("dispatch", True),
                                         include_plan=bool(a.get("include_plan")))
        return orch.run_audit_dispatch(date=a.get("date", "2026-12-15"), wave=a.get("wave"), batch=a.get("batch"),
                                       limit=a.get("limit", 0), ids=a.get("ids"), at=a.get("at"),
                                       resources=a.get("resources"), max_rounds=a.get("max_rounds"),
                                       dispatch=a.get("dispatch", True),
                                       existing_plan=a.get("plan"),
                                       include_plan=bool(a.get("include_plan")))
    if skill == "fleet-monitor":
        action = str(a.get("action", "status")).lower()
        if action == "status":
            return orch.run_monitor("status", resource=a.get("resource"), alert_limit=a.get("alert_limit", 20))
        if action == "tick":
            return orch.run_monitor("tick", at=a.get("at"), now_ts=a.get("now_ts"),
                                    delays=a.get("delays"), events=a.get("events"))
        if action == "simulate":
            return orch.run_monitor("simulate", start=a.get("start", "08:10"), end=a.get("end", "20:00"),
                                    step=a.get("step", 10), delays=a.get("delays"), events=a.get("events"))
        if action == "positions":
            return orch.run_monitor("positions", resource=a.get("resource"))
        if action == "report":
            return orch.run_monitor("report", reports=a.get("positions"), at=a.get("at"), now_ts=a.get("ts"))
        if action == "exception":
            return orch.report_exception(dispatch_id=a.get("dispatch_id"), exception_type=a.get("exception_type"),
                                         new_point_id=a.get("new_point_id"), at=a.get("at"), now_ts=a.get("ts"))
        if action == "pending":
            return orch.pending_queue()
        if action == "process_pending":
            return orch.process_pending_queue(limit=a.get("limit", 1), at=a.get("at"), now_ts=a.get("ts"))
        raise ValueError(f"未知 action={action}（支持 status/tick/simulate/positions/report/exception/pending/process_pending）")
    if skill == "dispatch-pipeline":
        return orch.run_pipeline(date=a.get("date", "2026-12-15"), wave=a.get("wave"), batch=a.get("batch"),
                                 limit=a.get("limit", 0), ids=a.get("ids"), at=a.get("at"),
                                 resources=a.get("resources"),
                                 include_levels=a.get("include_levels", ["L1", "L2"]),
                                 max_rounds=a.get("max_rounds"))
    raise ValueError(f"未知 skillId：{skill}")


# ---------------------------------------------------------------------------
# JSON-RPC 方法
# ---------------------------------------------------------------------------
def rpc_message_send(params, tasks):
    context_id = params.get("contextId")
    if not context_id and isinstance(params.get("message"), dict):
        context_id = params["message"].get("contextId")
    context_id = context_id or new_id("ctx")
    task_id = params.get("taskId") or (params.get("message") or {}).get("taskId") or new_id("task")
    user_msg = params.get("message") if isinstance(params.get("message"), dict) else {}
    user_msg = dict(user_msg)
    user_msg.setdefault("role", "user")
    user_msg.setdefault("messageId", new_id("msg"))
    user_msg.setdefault("kind", "message")

    task = {
        "id": task_id,
        "contextId": context_id,
        "kind": "task",
        "status": {"state": "submitted", "timestamp": iso_now()},
        "history": [user_msg],
        "artifacts": [],
        "metadata": {"skillId": None},
    }
    with LOCK:
        tasks[task_id] = task

    skill = None
    try:
        skill, args = parse_message(params)
        task["metadata"]["skillId"] = skill
        task["status"] = {"state": "working", "timestamp": iso_now()}
        with LOCK:
            tasks[task_id] = json.loads(json.dumps(task, ensure_ascii=False))
        result = execute_skill(skill, args)
        artifact = {
            "artifactId": new_id("art"),
            "name": f"{skill}-result",
            "description": f"{skill} 执行结果（JSON）",
            "parts": [{"kind": "text", "text": json.dumps(result, ensure_ascii=False)}],
            "metadata": {"skillId": skill},
        }
        agent_msg = {
            "role": "agent",
            "messageId": new_id("msg"),
            "kind": "message",
            "contextId": context_id,
            "taskId": task_id,
            "parts": [{"kind": "text", "text": f"{skill} 执行完成，结果见 artifacts。"}],
            "metadata": {"skillId": skill, "state": "completed"},
        }
        task["history"].append(agent_msg)
        task["artifacts"].append(artifact)
        task["status"] = {"state": "completed", "timestamp": iso_now()}
    except Exception as e:
        err_text = f"{type(e).__name__}: {e}"
        task.setdefault("history", []).append({
            "role": "agent", "messageId": new_id("msg"), "kind": "message", "contextId": context_id,
            "taskId": task_id, "parts": [{"kind": "text", "text": err_text}], "metadata": {"state": "failed"},
        })
        task["status"] = {
            "state": "failed", "timestamp": iso_now(),
            "message": {"role": "agent", "messageId": new_id("msg"), "kind": "message",
                        "parts": [{"kind": "text", "text": err_text}]},
        }
    with LOCK:
        tasks[task_id] = task
        save_tasks(tasks)
    return task


def rpc_dispatch(method, params, tasks):
    if method == "message/send":
        return rpc_message_send(params, tasks)
    if method == "tasks/get":
        tid = params.get("id") or params.get("taskId")
        task = tasks.get(tid)
        if task is None:
            raise LookupError(f"Task not found: {tid}")
        return task
    if method == "tasks/cancel":
        tid = params.get("id") or params.get("taskId")
        task = tasks.get(tid)
        if task is None:
            raise LookupError(f"Task not found: {tid}")
        state = task.get("status", {}).get("state")
        if state in ("completed", "failed", "canceled"):
            raise PermissionError(f"Task cannot be canceled (state={state})")
        task["status"] = {"state": "canceled", "timestamp": iso_now()}
        with LOCK:
            tasks[tid] = task
            save_tasks(tasks)
        return task
    if method == "message/stream":
        raise NotImplementedError("Streaming is not supported; use message/send")
    raise NotImplementedError(f"Method not found: {method}")


# ---------------------------------------------------------------------------
# HTTP 层
# ---------------------------------------------------------------------------
class A2AHandler(BaseHTTPRequestHandler):
    server_version = "SFAgentA2A/1.0"
    tasks = {}
    base_url = "http://127.0.0.1:8765"

    def log_message(self, fmt, *args):  # 精简日志到 stderr
        sys.stderr.write("[a2a] " + (fmt % args) + "\n")

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
            self._send_json(200, build_agent_card(self.base_url))
        elif path in ("/", "/health"):
            self._send_json(200, {"service": "SFAgent A2A Server", "agent_card": "/.well-known/agent-card.json",
                                  "rpc": "POST /", "skills": SKILL_IDS})
        else:
            self._send_json(404, {"error": "Not found", "path": path})

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            req = json.loads(raw) if raw.strip() else None
        except ValueError as e:
            self._send_json(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {e}"}})
            return
        if not isinstance(req, dict):
            self._send_json(200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            return
        mid = req.get("id")
        method = req.get("method")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            self._send_json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "params must be object"}})
            return
        try:
            result = rpc_dispatch(method, params, self.tasks)
            self._send_json(200, {"jsonrpc": "2.0", "id": mid, "result": result})
        except LookupError as e:
            self._send_json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32001, "message": str(e)}})
        except PermissionError as e:
            self._send_json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32002, "message": str(e)}})
        except NotImplementedError as e:
            self._send_json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": str(e)}})
        except Exception as e:
            self._send_json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"}})


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="SFAgent A2A Server")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    A2AHandler.base_url = f"http://{a.host}:{a.port}"
    A2AHandler.tasks = load_tasks()
    httpd = ThreadingHTTPServer((a.host, a.port), A2AHandler)
    print(f"SFAgent A2A Server listening on {A2AHandler.base_url}  (agent card: {A2AHandler.base_url}/.well-known/agent-card.json)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
