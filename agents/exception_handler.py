# -*- coding: utf-8 -*-
"""到件异常回退闭环（带待处理任务队列 FIFO）：

异常发生时不立刻交 Agent 1，而是：
  1. 回退原任务：原单标记 rolled_back，记录 exception_type/exception_at/followup_order_id/outcome
  2. 生成新订单（dispatch_id 形如 SF2600198-R1，parent_dispatch_id 指原单）：
     继承物品信息，delivery_history 追加 {attempt,time,resource_id,point_id,exception_type,outcome,note}
     - 无人接/无法进入：改约二次派送（30 分钟后可派，2 小时窗口）
     - 改址：替换为新点位（未指定时取同片区最近的其他点位），5 分钟后可派，2 小时窗口
     - 拒收/退货：冻结自动处置，按 E11/B16 转人工接管；人工确认后才建立逆向任务
  3. **把新单任务追加到待处理任务队列尾部** runtime/pending_queue.json（FIFO），新单状态 pending_exception_queue
  4. 处理待处理队列（process_pending，先进先出）时才回送 Agent 1：
     judge_order(new_order, now_ts=处理时刻, incident_type=异常类型)
     - 历史 1 次异常 → L2(G12)；历史 ≥2 次或拒收/退货争议 → L3(G05)；高价值+异常 → L3(G06)
     - L1/L2 且为普通二次派送 → Agent 2 recommend_for_order 生成路径推荐
     - L3 / 高价值 / 拒收 / 退货 → 人工接管不进入 Agent 2（不再自动 return_to_sender）
  5. 处理结果写入 runtime/pending_queue.json 的 processed 与 runtime/exception_orders.jsonl
"""
import json
import re
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _sub in ("agents", "agents/takeover_judge", "agents/route_planner"):
    p = str(ROOT / _sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import judge_agent as jj  # noqa: E402
import plan_agent as pa  # noqa: E402
import positions as pos_mod  # noqa: E402

RUNTIME_DIR = ROOT / "runtime"
EXC_LOG = RUNTIME_DIR / "exception_orders.jsonl"
PENDING_PATH = RUNTIME_DIR / "pending_queue.json"
RULES_PATH = ROOT / "config" / "exception_rules.json"
TZ = pos_mod.TZ_SH


def fmt_ts(ts):
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d %H:%M:%S")


def load_rules():
    with open(RULES_PATH, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# 待处理任务队列（FIFO）
# ---------------------------------------------------------------------------
def load_pending_queue():
    if PENDING_PATH.exists():
        try:
            with open(PENDING_PATH, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                data.setdefault("pending", [])
                data.setdefault("processed", [])
                data.setdefault("next_seq", len(data["pending"]) + len(data["processed"]) + 1)
                return data
        except (OSError, ValueError):
            pass
    return {"updated_at": None, "updated_at_str": None, "next_seq": 1, "pending": [], "processed": []}


def save_pending_queue(pq):
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(PENDING_PATH, "w", encoding="utf-8") as f:
        json.dump(pq, f, ensure_ascii=False, indent=1)


def load_followups():
    """已生成的新订单（dispatch_id → 新订单 dict）：来自待处理队列与已处理记录。"""
    out = {}
    pq = load_pending_queue()
    for task in pq.get("pending", []) + pq.get("processed", []):
        no = task.get("new_order")
        if isinstance(no, dict) and no.get("dispatch_id"):
            out[no["dispatch_id"]] = no
    if EXC_LOG.exists():
        with open(EXC_LOG, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                no = rec.get("new_order")
                if isinstance(no, dict) and no.get("dispatch_id"):
                    out[no["dispatch_id"]] = no
    return out


def _parse_history(order):
    raw = order.get("delivery_history")
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            v = json.loads(raw)
            return v if isinstance(v, list) else []
        except ValueError:
            return []
    return []


def _append_alert(q, key, severity, message, resource_id=None, dispatch_id=None, at=None, atype="exception_rollback"):
    keys = q.setdefault("alert_keys", [])
    if key in keys:
        return
    keys.append(key)
    alerts = q.setdefault("alerts", [])
    alerts.append({
        "alert_id": f"AL{len(alerts) + 1:04d}", "key": key, "type": atype,
        "severity": severity, "at": int(at), "at_str": fmt_ts(at),
        "resource_id": resource_id, "dispatch_id": dispatch_id, "message": message,
    })


def _choose_new_point(store, orig_point, new_point_id):
    if new_point_id:
        if new_point_id not in store.points:
            raise ValueError(f"新点位 {new_point_id} 不存在（可用点位：P01–P24）")
        return store.points[new_point_id]
    if orig_point is None:
        return store.points[sorted(store.points.keys())[0]]
    zone = orig_point["zone_id"]
    cands = [p for pid, p in store.points.items() if p["zone_id"] == zone and pid != orig_point["point_id"]]
    if not cands:
        cands = [p for pid, p in store.points.items() if pid != orig_point["point_id"]]
    ox, oy = float(orig_point["x"]), float(orig_point["y"])
    cands.sort(key=lambda p: ((float(p["x"]) - ox) ** 2 + (float(p["y"]) - oy) ** 2, p["point_id"]))
    return cands[0]


# ---------------------------------------------------------------------------
# 1) 异常入队：回退原任务 + 生成新订单 + 追加到待处理队列尾部（不调用 Agent 1）
# ---------------------------------------------------------------------------
def enqueue_exception(store, q, dispatch_id, exception_type, at_ts, new_point_id=None):
    rules = load_rules()
    etype = str(exception_type).strip()
    if etype not in rules["exception_types"]:
        raise ValueError(f"不支持的异常类型 {etype}（仅支持 {'/'.join(rules['exception_types'])}）")
    ts = int(at_ts)
    oo = (q.get("orders") or {}).get(dispatch_id)
    if oo is None:
        raise ValueError(f"任务队列中未找到订单 {dispatch_id}")
    if oo.get("status") == "pending_exception_queue":
        raise ValueError(f"订单 {dispatch_id} 仍在待处理任务队列中，请先处理后再注入异常")
    if oo.get("status") in ("rolled_back", "return_to_sender", "manual_takeover"):
        raise ValueError(f"订单 {dispatch_id} 已回退处理过（状态 {oo.get('status')}）")

    followups = load_followups()
    src_order = followups.get(dispatch_id) or store.order_by_id(dispatch_id)
    if src_order is None:
        raise ValueError(f"未找到订单 {dispatch_id} 的原始数据")
    handling = rules["handling"][etype]
    outcome = handling["outcome"]
    hist = _parse_history(src_order)
    attempt_no = len(hist) + 1
    base_id = re.sub(r"-R\d+$", "", dispatch_id)
    suffix = attempt_no
    new_id = f"{base_id}-R{suffix}"
    while new_id in followups or new_id in (q.get("orders") or {}):
        suffix += 1
        new_id = f"{base_id}-R{suffix}"

    orig_point = store.points.get(oo.get("point_id")) if oo.get("point_id") else jj.match_point(store, src_order)
    target_point = _choose_new_point(store, orig_point, new_point_id) if outcome == "address_changed" \
        else (orig_point or _choose_new_point(store, None, None))

    price = jj.parse_price(src_order)
    feats = jj.features_of(src_order)
    high_value = (price is not None and price >= rules.get("high_value_threshold_yuan", 5000)) or ("贵重物品" in feats)

    date_str = datetime.fromtimestamp(ts, TZ).strftime("%Y-%m-%d")
    resched_sec = int(handling.get("reschedule_minutes", 0)) * 60
    period_sec = int(handling.get("period_minutes", 120)) * 60
    if outcome == "return_flow":
        eligible_at, deadline = ts, ts + 3 * 86400
    else:
        eligible_at, deadline = ts + resched_sec, ts + period_sec

    history_entry = {
        "attempt": attempt_no, "time": fmt_ts(ts), "timestamp": ts,
        "resource_id": oo.get("resource_id"), "point_id": (orig_point or {}).get("point_id"),
        "point_name": (orig_point or {}).get("name"),
        "exception_type": etype, "outcome": outcome, "note": handling.get("note", ""),
        "previous_dispatch_id": dispatch_id,
    }
    hist2 = hist + [history_entry]

    new_order = {
        "dispatch_id": new_id, "parent_dispatch_id": dispatch_id, "root_dispatch_id": base_id,
        "station_id": src_order.get("station_id", "HRB-HIT-01"),
        "arrived_at": ts,
        "address": target_point["address"], "norm_x": target_point["x"], "norm_y": target_point["y"],
        "dispatch_type": handling.get("dispatch_type", "异常重派"),
        "deadline": deadline, "eligible_at": eligible_at,
        "item_type": src_order.get("item_type"), "item_name": src_order.get("item_name", ""),
        "item_price": src_order.get("item_price", ""), "price_basis": src_order.get("price_basis", ""),
        "item_features": src_order.get("item_features", ""),
        "delivery_history": json.dumps(hist2, ensure_ascii=False),
        "weather_forecast": src_order.get("weather_forecast", ""),
        "batch_id": f"EXC-{date_str.replace('-', '')}", "arrival_date": date_str,
        "cross_day": False, "deferred_next_day": False, "sort_minutes": 0,
        "customer_note": src_order.get("customer_note", ""),
        "exception_type": etype, "attempt": attempt_no, "outcome": outcome, "is_followup": True,
    }
    new_point = {"point_id": target_point["point_id"], "name": target_point["name"],
                 "zone_id": target_point["zone_id"], "access_node": target_point["access_node"],
                 "address": target_point["address"], "x": target_point["x"], "y": target_point["y"]}

    # ---- 原点位回退 ----
    oo["status"] = "rolled_back"
    oo["exception_type"] = etype
    oo["exception_at"] = ts
    oo["rolled_back_at"] = ts
    oo["outcome"] = outcome
    oo["followup_order_id"] = new_id
    for r in (q.get("resources") or {}).values():
        for tr in r.get("trips") or []:
            for st in tr.get("stops") or []:
                for so in st.get("orders") or []:
                    if so.get("dispatch_id") == dispatch_id:
                        so["status"] = "rolled_back"
                        so["exception_type"] = etype
                        so["exception_at"] = ts
                        so["exception_reported"] = True

    # ---- 新单登记到队列 + 追加待处理任务队列尾部 ----
    q.setdefault("orders", {})[new_id] = {
        "dispatch_id": new_id, "status": "pending_exception_queue",
        "resource_id": None, "resource_type": None, "trip_no": None, "stop_seq": None,
        "point_id": new_point["point_id"], "point_name": new_point["name"],
        "deadline": deadline, "planned_service_end": None, "delivered_at": None,
        "exception_type": None, "late_risk": False,
        "parent_dispatch_id": dispatch_id, "attempt": attempt_no, "outcome": outcome,
        "enqueued_at": ts, "agent1_level": None, "agent2_recommendation": None,
    }
    pq = load_pending_queue()
    seq = int(pq.get("next_seq", 1))
    task = {
        "task_id": f"EXQ-{seq:04d}", "seq": seq,
        "parent_dispatch_id": dispatch_id, "exception_type": etype, "outcome": outcome,
        "high_value": high_value, "enqueued_at": ts, "enqueued_at_str": fmt_ts(ts),
        "new_dispatch_id": new_id, "new_point": new_point, "new_order": new_order, "history": hist2,
        "status": "pending", "processed_at": None, "processed_at_str": None,
        "agent1": None, "agent2_recommendation": None, "action": None, "new_status": None,
    }
    pq["pending"].append(task)
    pq["next_seq"] = seq + 1
    pq["updated_at"] = ts
    pq["updated_at_str"] = fmt_ts(ts)
    save_pending_queue(pq)
    position = len(pq["pending"])

    _append_alert(
        q, f"enqueue:{dispatch_id}:{new_id}", "high",
        f"订单 {dispatch_id} 送达异常【{etype}】：原任务已回退（rolled_back），生成新单 {new_id}"
        f"（history 第 {attempt_no} 次，处置={outcome}），已加入待处理任务队列第 {position} 位（{task['task_id']}），等待处理时再交 Agent 1 判定",
        resource_id=oo.get("resource_id"), dispatch_id=dispatch_id, at=ts, atype="exception_enqueued")
    q.setdefault("events", []).append({
        "at": ts, "at_str": fmt_ts(ts), "type": "exception_enqueued",
        "original_dispatch_id": dispatch_id, "exception_type": etype,
        "new_dispatch_id": new_id, "outcome": outcome, "task_id": task["task_id"], "queue_position": position,
    })
    return {
        "enqueued": True, "task_id": task["task_id"], "queue_position": position,
        "original_dispatch_id": dispatch_id, "original_status": "rolled_back",
        "exception_type": etype, "outcome": outcome, "high_value": high_value,
        "new_dispatch_id": new_id, "new_status": "pending_exception_queue",
        "new_point": new_point, "history_entries": len(hist2),
        "pending_total": len(pq["pending"]),
        "note": "已进入待处理任务队列尾部，尚未交 Agent 1；处理队列时按 FIFO 依次判定",
    }


# ---------------------------------------------------------------------------
# 2) 处理待处理任务队列（FIFO）：Agent 1 重新判定 → Agent 2 路径推荐
# ---------------------------------------------------------------------------
def _process_task(store, q, task, ts):
    new_order = task["new_order"]
    etype = task["exception_type"]
    outcome = task["outcome"]
    high_value = bool(task.get("high_value"))
    new_id = task["new_dispatch_id"]

    a1 = jj.judge_order(store, new_order, now_ts=ts, incident_type=etype)
    level = a1["level"]
    if outcome == "return_flow" or level == "L3" or high_value:
        # E11/B16：拒收、退货及任何 L3/高价值异常先交人工接管，
        # 禁止自动生成已生效的逆向动作，也不能绕过人工判断直接退回。
        action, new_status = "manual_takeover", "manual_takeover"
    elif level == "L2":
        action, new_status = "awaiting_human_confirm", "awaiting_redispatch"
    else:
        action, new_status = "awaiting_redispatch", "awaiting_redispatch"

    a2 = None
    if action in ("awaiting_redispatch", "awaiting_human_confirm"):
        try:
            a2 = pa.recommend_for_order(store, new_order, evaluated_at=ts)
        except Exception as e:
            a2 = {"error": f"{type(e).__name__}: {e}"}

    oo = (q.get("orders") or {}).get(new_id)
    if oo is not None:
        oo["status"] = new_status
        oo["agent1_level"] = level
        oo["agent1_rules"] = a1["rules"]
        oo["agent2_recommendation"] = (a2 or {}).get("recommendation")
        oo["processed_at"] = ts
        oo["action"] = action

    _append_alert(
        q, f"processed:{new_id}:{task['task_id']}", "medium",
        f"待处理任务 {task['task_id']}（新单 {new_id}，原单 {task['parent_dispatch_id']}，异常【{etype}】）处理完成："
        f"Agent 1 判定 {level}（{','.join(a1['rules'])}）→ {action}",
        dispatch_id=new_id, at=ts, atype="exception_processed")
    q.setdefault("events", []).append({
        "at": ts, "at_str": fmt_ts(ts), "type": "exception_processed",
        "task_id": task["task_id"], "new_dispatch_id": new_id, "agent1_level": level, "action": action,
    })

    result = dict(task)
    result.update({
        "status": "processed", "processed_at": ts, "processed_at_str": fmt_ts(ts),
        "agent1": {k: a1[k] for k in ("level", "level_label", "rules", "reason", "evaluated_at_str",
                                      "next_step", "fallback_conditions", "responsible")},
        "agent2_recommendation": a2,
        "action": action, "new_status": new_status,
        "human_decision": None,
        "dispatch_completed": action == "return_to_sender",
        "schedule_status": ("已逆向退回" if action == "return_to_sender" else
                            ("待人工介入" if action == "manual_takeover" else "待批准（L1）" if level == "L1" else "待批准/人工介入（L2）")),
    })
    rec = {
        "logged_at": ts, "at_str": fmt_ts(ts), "task_id": task["task_id"],
        "enqueued_at": task.get("enqueued_at"), "enqueued_at_str": task.get("enqueued_at_str"),
        "original_dispatch_id": task["parent_dispatch_id"], "exception_type": etype,
        "outcome": outcome, "action": action, "high_value": high_value,
        "new_dispatch_id": new_id, "new_status": new_status,
        "new_point": task.get("new_point"), "history": task.get("history"),
        "agent1": result["agent1"], "agent2_recommendation": a2, "new_order": new_order,
    }
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(EXC_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return result


def process_pending(store, q, limit=None, at_ts=None):
    """按 FIFO 从队首处理待处理任务：count 为条数（None/0/'all' = 全部）；at_ts 为处理时刻（默认队列当前时间或入队时刻+60s）。"""
    pq = load_pending_queue()
    if limit in (None, 0, "all", "0"):
        n = len(pq["pending"])
    else:
        n = max(1, int(limit))
    results = []
    for _ in range(min(n, len(pq["pending"]))):
        task = pq["pending"].pop(0)
        if at_ts is not None:
            ts = int(at_ts)
        else:
            ts = max(int(q.get("now", 0) or 0), int(task.get("enqueued_at", 0) or 0)) + 60
        results.append(_process_task(store, q, task, ts))
        pq["processed"].append(results[-1])
    if results:
        pq["updated_at"] = results[-1]["processed_at"]
        pq["updated_at_str"] = results[-1]["processed_at_str"]
    save_pending_queue(pq)
    return results


def pending_summary():
    pq = load_pending_queue()
    pending = pq.get("pending", [])
    processed = pq.get("processed", [])
    for i, t in enumerate(pending):
        t["queue_position"] = i + 1
        t.setdefault("agent1", None)
        t.setdefault("human_decision", None)
        t.setdefault("dispatch_completed", False)
        t.setdefault("schedule_status", "待判定")
    for t in processed:
        t.setdefault("human_decision", None)
        if "dispatch_completed" not in t:
            t["dispatch_completed"] = t.get("action") == "return_to_sender"
        t.setdefault("schedule_status", "已逆向退回" if t.get("action") == "return_to_sender" else "待处理")
        t.setdefault("queue_position", None)
    return {
        "pending_count": len(pending),
        "processed_count": len(processed),
        "updated_at": pq.get("updated_at"), "updated_at_str": pq.get("updated_at_str"),
        "pending": pending,
        "processed": list(reversed(processed)),
    }


# ---------------------------------------------------------------------------
# 3) 人工决策：L2 批准/人工介入；L3 人工介入；L1 可多选一键批准
# ---------------------------------------------------------------------------
def _find_task(pq, task_id):
    for t in pq.get("pending", []):
        if t.get("task_id") == task_id:
            return "pending", t
    for t in pq.get("processed", []):
        if t.get("task_id") == task_id:
            return "processed", t
    return None, None


def decide_task(store, q, task_id, decision, note="", operator="dispatcher", at_ts=None):
    """对已处理任务做人工决策：approve=批准；manual=人工介入。"""
    pq = load_pending_queue()
    loc, task = _find_task(pq, task_id)
    if task is None:
        raise ValueError(f"未找到任务 {task_id}")
    if loc == "pending":
        raise ValueError(f"任务 {task_id} 尚未处理判定（仍在待处理队列），请先按 FIFO 处理")
    if task.get("human_decision"):
        raise ValueError(f"任务 {task_id} 已做过决策（{task['human_decision'].get('decision_label')}）")
    action = task.get("action")
    level = ((task.get("agent1") or {}).get("level")) or ""
    if action == "return_to_sender":
        raise ValueError("拒收/退货任务走逆向退回流程，无需人工批准或介入")
    if decision not in ("approve", "manual"):
        raise ValueError("decision 仅支持 approve（批准）或 manual（人工介入）")
    if level == "L3" and decision == "approve":
        raise ValueError("L3 级任务必须人工介入，不能批准")
    if level == "L1" and decision == "manual":
        raise ValueError("L1 级任务为智能体自主执行，仅需批准（可多选一键批准）")
    ts = int(at_ts) if at_ts is not None else max(int(q.get("now", 0) or 0), int(task.get("processed_at", 0) or 0)) + 60
    label = "批准" if decision == "approve" else "人工介入"
    task["human_decision"] = {"decision": decision, "decision_label": label, "at": ts, "at_str": fmt_ts(ts),
                              "operator": operator, "note": note or ""}
    task["dispatch_completed"] = True
    task["new_status"] = "approved_redispatch" if decision == "approve" else "manual_intervened"
    task["schedule_status"] = "调度完成（已批准）" if decision == "approve" else "调度完成（人工介入）"

    new_id = task.get("new_dispatch_id")
    oo = (q.get("orders") or {}).get(new_id)
    if oo is not None:
        oo["status"] = task["new_status"]
        oo["human_decision"] = task["human_decision"]
        oo["dispatch_completed"] = True
    pq["updated_at"] = ts
    pq["updated_at_str"] = fmt_ts(ts)
    save_pending_queue(pq)
    _append_alert(q, f"decision:{task_id}:{decision}", "low",
                  f"任务 {task_id}（新单 {new_id}，{level}）人工决策：{label}（操作人 {operator}）"
                  + (f"，备注：{note}" if note else ""),
                  dispatch_id=new_id, at=ts, atype="human_decision")
    q.setdefault("events", []).append({
        "at": ts, "at_str": fmt_ts(ts), "type": "human_decision", "task_id": task_id,
        "new_dispatch_id": new_id, "level": level, "decision": decision, "action": task["new_status"],
    })
    return task


def batch_approve_l1(store, q, task_ids, operator="dispatcher", at_ts=None):
    """L1 任务多选一键批准：仅允许未决策的 L1 processed 任务。"""
    approved, errors = [], []
    pq = load_pending_queue()
    for tid in task_ids or []:
        loc, task = _find_task(pq, tid)
        if task is None:
            errors.append({"task_id": tid, "error": "任务不存在"})
            continue
        if loc == "pending":
            errors.append({"task_id": tid, "error": "尚未处理判定"})
            continue
        level = ((task.get("agent1") or {}).get("level")) or ""
        if level != "L1":
            errors.append({"task_id": tid, "error": f"仅 L1 支持多选一键批准（当前 {level or '-'}）"})
            continue
        try:
            approved.append(decide_task(store, q, tid, "approve", note="L1 多选一键批准", operator=operator, at_ts=at_ts))
        except Exception as e:
            errors.append({"task_id": tid, "error": str(e)})
    return {"approved": len(approved), "approved_task_ids": [t["task_id"] for t in approved],
            "errors": errors}
