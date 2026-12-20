# -*- coding: utf-8 -*-
"""正式调度任务队列流程引擎（到港顺序、严格顺序推进、不跳过）。

任务队列：按订单到港顺序（arrived_at 升序、dispatch_id）生成 T0001…Tn（本数据集 3000 条/日）。

严格顺序推进规则（一步不跳）：
  - 只有队头任务链上的任务可以被处理/批准；前面有未完成（待批准 L1 / 待批准方案 L2 / 待人工介入 L3）时，
    不会自动处理后面的任务。
  - 自动处理阶段（advance）：从队头开始逐个任务：Agent 1 判定 L1/L2/L3，L1/L2 由 Agent 2 给出思路（指派运力/路径/ETA），
    输出统一交人工审核（此时不调 Agent 3）：
      · L3 → 停止，状态 awaiting_manual（待人工介入）
      · L1 → 状态 awaiting_batch_approval（待人工审核）；**连续 L1 最多自动处理 l1_batch_limit（默认10）条即暂停**
      · L2 → 状态 awaiting_plan_approval（待人工审核），立即暂停
  - 人工审核：L1 可多选一键批准；L2 可批准/修改运力后批准/人工介入；L3 人工介入填写处理方式
  - **审核通过后 Agent 3 再复核一遍**：通过则下发任务（dispatched）；不通过时 Agent 3 自动微调（尝试其他可行运力重算并复核），
    微调通过则下发并记录微调前后运力；仍无法通过则转 awaiting_manual 待人工介入
  - 人工介入完成后（resolved_by_manual）自动继续队列，严格顺序不跳过
  - 连续 L1 组内只处理 L1；遇到后续 L2/L3 立即停止且不提前写入其判定/推荐（E13）。
  - 统一业务时钟（E16）：init/advance/approve/manual 均使用队列 `now` 或显式传入的
    `ts`/`--at`；真实系统记录时间另存为 `recorded_at`。init_flow 返回推进后的最新版本（E12）。
"""
import json
import sys
import time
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
import monitor_agent as ma  # noqa: E402
import queue_store as qs  # noqa: E402
from time_utils import parse_order_timestamp, parse_timestamp  # noqa: E402

RUNTIME_DIR = ROOT / "runtime"
FLOW_PATH = RUNTIME_DIR / "flow_queue.json"
DECISION_LOG = RUNTIME_DIR / "flow_decisions.jsonl"
DEFAULT_BATCH_LIMIT = 10
TZ = pos_mod.TZ_SH

COMPLETED = ("dispatched", "resolved_by_manual")
WAITING = ("awaiting_batch_approval", "awaiting_plan_approval", "awaiting_manual")
STATUS_LABEL = {
    "pending": "待自动处理",
    "awaiting_batch_approval": "自动处理完成 · 待批准（L1）",
    "awaiting_plan_approval": "方案已就绪 · 待批准（L2）",
    "awaiting_manual": "待人工介入（L3）",
    "dispatched": "已批准 · 已下发派送",
    "resolved_by_manual": "人工介入完成",
}
MANUAL_MODES = {
    "assign_resource": "指定运力派送",
    "reschedule": "改约二次派送",
    "reverse_return": "逆向退回",
    "manual_complete": "人工上门 / 线下处理完成",
    "other": "其他人工处理",
}
ORDER_FIELDS = ("dispatch_id", "station_id", "arrived_at", "address", "norm_x", "norm_y",
                "dispatch_type", "deadline", "item_type", "item_name", "item_price", "price_basis",
                "item_features", "delivery_history", "weather_forecast", "batch_id", "arrival_date",
                "cross_day", "deferred_next_day", "eligible_at", "sort_minutes", "customer_note",
                "parcel_count", "parcel_weight_kg", "parcel_volume_m3")


def fmt_ts(ts):
    return datetime.fromtimestamp(int(ts), TZ).strftime("%Y-%m-%d %H:%M:%S")


def hm(ts):
    return datetime.fromtimestamp(int(ts), TZ).strftime("%H:%M")


def load_flow():
    if FLOW_PATH.exists():
        with open(FLOW_PATH, encoding="utf-8") as f:
            return json.load(f)
    return None


def save_flow(fq):
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(FLOW_PATH, "w", encoding="utf-8") as f:
        json.dump(fq, f, ensure_ascii=False)


def _log_decision(rec):
    rec.setdefault("recorded_at", int(time.time()))
    rec.setdefault("recorded_at_str", fmt_ts(rec["recorded_at"]))
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    with open(DECISION_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _business_now(fq, ts=None):
    """业务时刻：显式 ts > 队列当前业务时刻 > 本批最大可调度时间 > 当日 08:00。"""
    parsed = parse_timestamp(ts) if ts is not None else None
    current = parse_timestamp(fq.get("now")) if isinstance(fq, dict) else None
    if parsed is not None:
        return max(parsed, current) if current is not None else parsed
    if current is not None:
        return current
    candidates = []
    for t in (fq or {}).get("tasks", []):
        value = parse_timestamp(t.get("eligible_at"))
        if value is not None and value > 0:
            candidates.append(value)
    if candidates:
        return max(candidates)
    try:
        return pa.ts_on(fq.get("date") or "2026-12-15", "08:00")
    except Exception:
        return int(time.time())


def _dispatch_to_execution_queue(store, task, ts):
    """把流程审批通过的订单真正追加到 Agent 4 的执行队列。

    返回 (ok, receipt_or_error)。只有执行队列写入成功才允许流程把任务标记为
    dispatched；同一业务日继承已有在途/已批准任务，不重新初始化。
    """
    order = dict(task["order"])
    rec = ((task.get("agent2") or {}).get("recommendation")) or {}
    rid = rec.get("resource_id")
    if not rid:
        return False, {"error": "Agent 2 未给出可执行运力"}
    date_str = order.get("arrival_date") or (rec.get("evaluated_at_str", "")[:10]) or "2026-12-15"
    q = qs.load_queue()
    if q and q.get("date") != date_str:
        # 换业务日：旧日队列整体归档，新日从空队列开始
        qs.archive_current_queue()
        q = None
    resource_state = None
    if q:
        ready_at = {}
        assigned_today = {}
        for r_id, r in (q.get("resources") or {}).items():
            assigned_today[r_id] = int(r.get("assigned_orders", 0) or 0)
            trips = r.get("trips") or []
            ready_at[r_id] = max(int(t["return_at"]) for t in trips) if trips else 0
        resource_state = {"ready_at": ready_at, "assigned_today": assigned_today}
    plan = pa.plan_batch(store, [order], date_str=date_str, plan_start_ts=int(ts),
                         resource_ids=[rid], resource_state=resource_state)
    if not plan.get("summary", {}).get("assigned_orders"):
        reasons = plan.get("unassigned") or []
        return False, {"error": "无法写入执行队列",
                       "reason": reasons[0].get("reason") if reasons else "资源不足"}
    if q is None:
        plan_id = f"FLOW-{date_str.replace('-', '')}-001"
        plan = dict(plan, plan_id=plan_id)
        q = ma.init_queue(plan, now_ts=int(ts), write=True)
    else:
        q = ma.append_plan(q, plan, write=True)
    oo = (q.get("orders") or {}).get(order.get("dispatch_id"))
    if not oo or oo.get("resource_id") != rid:
        return False, {"error": "执行队列回执核对失败", "dispatch_id": order.get("dispatch_id")}
    receipt = {
        "ok": True, "queue_order_status": oo.get("status"), "resource_id": oo.get("resource_id"),
        "trip_no": oo.get("trip_no"), "stop_seq": oo.get("stop_seq"),
        "plan_id": q.get("plan_id"), "queue_path": "runtime/queues/_index.json",
    }
    try:
        pos_mod.update_live_positions(store, q, int(ts), write=True, tracks=False)
    except Exception:
        pass
    return True, receipt


def _current_routes_from_queue():
    """把执行队列中尚未完成/尚未释放的订单映射为 build_candidates 的 current_routes。"""
    q = qs.load_queue()
    if not q:
        return {}
    out = {}
    for rid, r in (q.get("resources") or {}).items():
        outstanding = []
        for tr in r.get("trips") or []:
            for st in tr.get("stops") or []:
                for so in st.get("orders") or []:
                    if so.get("status") not in ("delivered", "rolled_back"):
                        outstanding.append(so.get("dispatch_id"))
        out[rid] = outstanding
    return out


# ---------------------------------------------------------------------------
# 初始化队列：按到港顺序生成 T0001...
# ---------------------------------------------------------------------------
def init_flow(store, date_str="2026-12-15", batch_limit=DEFAULT_BATCH_LIMIT, orders=None,
              auto_advance=True, now_ts=None):
    if orders is None:
        orders = [o for o in store.orders() if o.get("arrival_date") == date_str]
    orders = sorted(orders, key=lambda o: (parse_timestamp(o.get("arrived_at")) or 0, o.get("dispatch_id", "")))
    tasks = []
    for i, o in enumerate(orders, 1):
        pt = jj.match_point(store, o)
        arrived = parse_timestamp(o.get("arrived_at"))
        eligible = parse_order_timestamp(o.get("eligible_at"))
        deadline = parse_order_timestamp(o.get("deadline"))
        tasks.append({
            "task_id": f"T{i:04d}", "seq": i, "dispatch_id": o["dispatch_id"],
            "batch_id": o.get("batch_id", ""),
            "arrived_at": arrived if arrived is not None else 0,
            "eligible_at": eligible if eligible is not None else 0,
            "deadline": deadline if deadline is not None else 0,
            "time_valid": bool(arrived is not None and eligible is not None and deadline is not None),
            "dispatch_type": o.get("dispatch_type", ""),
            "point": {k: pt[k] for k in ("point_id", "name", "zone_id", "access_node")} if pt else None,
            "order": {k: o.get(k, "") for k in ORDER_FIELDS},
            "status": "pending", "level": None, "agent1": None, "agent2": None, "agent3": None,
            "human_decision": None, "manual_resolution": None,
            "schedule_status": "待自动处理", "dispatched_at": None, "updated_at": None,
            "note": "",
        })
    real_now = int(time.time())
    valid_eligible = [t["eligible_at"] for t in tasks if t.get("time_valid") and t["eligible_at"] > 0]
    business_now = parse_timestamp(now_ts) if now_ts is not None else None
    if business_now is None:
        business_now = min(valid_eligible) if valid_eligible else pa.ts_on(date_str, "08:00")
    fq = {"flow_version": 2, "date": date_str,
          "created_at": real_now, "created_at_str": fmt_ts(real_now),
          "now": business_now, "now_str": fmt_ts(business_now),
          "updated_at": real_now, "updated_at_str": fmt_ts(real_now),
          "l1_batch_limit": int(batch_limit), "total": len(tasks), "tasks": tasks}
    save_flow(fq)
    adv = advance(store) if auto_advance else None
    fresh = load_flow()
    return {"flow": fresh or fq, "advance": adv, "counts": _counts(fresh or fq)}


# ---------------------------------------------------------------------------
# Agent 3 单任务抽查审核
# ---------------------------------------------------------------------------
def micro_audit(store, order, rec, ts):
    issues = []
    if not rec:
        return {"verdict": "REJECT", "issues": ["Agent 2 未给出可用方案（无可行运力/路径）"],
                "summary": "REJECT：无方案", "checked_at": int(ts), "rules": ["A02", "A04"]}
    pt = jj.match_point(store, order)
    if pt is None:
        issues.append("A01 点位无法匹配地图")
    else:
        mode = rec.get("routing_mode")
        pnodes = rec.get("path_nodes") or []
        if not pnodes:
            issues.append("A04 路径节点为空")
        else:
            adj = {}
            for u, lst in store._adj.get(mode, {}).items():
                for v, _w, _eid, _rname in lst:
                    adj.setdefault(u, set()).add(v)
            for a, b in zip(pnodes, pnodes[1:]):
                if b not in adj.get(a, set()):
                    issues.append(f"A04 路径含模式 {mode} 不允许/不连通路段 {a}->{b}")
                    break
            if pnodes[-1] != pt["access_node"]:
                issues.append(f"A04 路径终点 {pnodes[-1]} 不是点位接入节点 {pt['access_node']}")
        rid = rec.get("resource_id")
        rtype = rec.get("resource_type")
        resource = next((c for c in store.couriers if c.get("courier_id") == rid), None) if rtype == "courier" \
            else next((v for v in store.vehicles if v.get("vehicle_id") == rid), None)
        deadline = jj.parse_order_timestamp(order.get("deadline"))
        if resource is None or deadline is None:
            issues.append("A02 推荐运力不存在或订单截止时间非法")
        else:
            point2 = dict(pt)
            point2["_deadline"] = deadline
            window, _ = jj.resource_window(resource, rtype, ts)
            if window is None:
                issues.append("A05 推荐运力当前已不在班次/运营窗口")
            else:
                # 独立重算：不复用 Agent 2 推荐里的 feasible/return_at/shift_ok 结论
                cand = jj.evaluate_candidate(store, resource, rtype, point2, ts,
                                             rec.get("routing_mode") or resource.get("routing_mode"),
                                             store.rules["thresholds"], window=window,
                                             parcel_count=jj.parcel_count_of(order))
                if cand is None:
                    issues.append("A04 推荐运力按当前状态重算后路网不可达")
                else:
                    cand["capacity"] = jj.capacity_totals(resource, [order])
                    if cand["capacity"]["exceeded"]:
                        issues.append("A03 容量超限：" + json.dumps(cand["capacity"]["exceeded"], ensure_ascii=False))
                    if cand["slack_minutes"] < 0:
                        issues.append(f"A06 时效不可行（独立重算余量 {cand['slack_minutes']} 分钟）")
                    if not cand.get("shift_ok"):
                        issues.append(f"A05 班次/运营结束前无法完成整趟（独立重算回站 {cand.get('return_at_str')}，"
                                      f"窗口结束 {cand.get('shift_end_str')}）")
    ok = not issues
    return {"verdict": "PASS" if ok else "REJECT", "issues": issues,
            "summary": ("A04 路径沿路网合规可达、A05 班次内可完成、A06 时效可行，审核通过" if ok else "；".join(issues)),
            "checked_at": int(ts), "rules": ["A04", "A05", "A06"]}


# ---------------------------------------------------------------------------
# 自动处理推进（严格顺序，不跳过）
# ---------------------------------------------------------------------------
def advance(store, ts=None, batch_limit=None):
    fq = load_flow()
    if not fq:
        raise ValueError("调度任务队列尚未初始化（请先 init_flow）")
    limit = int(batch_limit or fq.get("l1_batch_limit") or DEFAULT_BATCH_LIMIT)
    business_now = _business_now(fq, ts)
    clock = business_now
    run_l1 = 0
    processed = []
    blocked_by = None
    for t in fq["tasks"]:
        st = t["status"]
        if st in COMPLETED:
            continue
        if st in WAITING:
            blocked_by = {"task_id": t["task_id"], "status": st, "dispatch_id": t["dispatch_id"],
                          "level": t.get("level"), "reason": STATUS_LABEL.get(st, st)}
            break
        # pending → 自动处理
        order = dict(t["order"])
        eligible = parse_order_timestamp(t.get("eligible_at")) or clock
        ts_eval = max(clock, eligible)
        a1 = jj.judge_order(store, order, now_ts=ts_eval)
        level = a1["level"]
        if run_l1 > 0 and level != "L1":
            # E13：本轮已产生待批准的连续 L1；遇到非同组任务立即停止，
            # 不提前保存后续 L2/L3 的推荐、审批状态或预留。
            blocked_by = {"task_id": t["task_id"], "status": "pending",
                          "dispatch_id": t["dispatch_id"], "level": level,
                          "reason": "前序连续 L1 待批准，暂不处理后续非 L1 任务"}
            break
        t["agent1"] = {k: a1[k] for k in ("level", "level_label", "rules", "reason", "evaluated_at",
                                          "evaluated_at_str", "point", "evidence", "next_step",
                                          "fallback_conditions", "responsible")}
        t["level"] = level
        t["updated_at"] = ts_eval
        clock = max(clock, ts_eval)
        if level == "L3":
            t["status"] = "awaiting_manual"
            t["schedule_status"] = "待人工介入（L3 判定）"
            processed.append({"task_id": t["task_id"], "dispatch_id": t["dispatch_id"], "level": level,
                              "status": t["status"], "rules": a1["rules"]})
            blocked_by = {"task_id": t["task_id"], "status": t["status"], "dispatch_id": t["dispatch_id"],
                          "level": level, "reason": "L3 需人工介入"}
            break
        # L1 / L2 → Agent 2 方案
        rec_res = pa.recommend_for_order(store, order, evaluated_at=ts_eval, top=8,
                                     current_routes=_current_routes_from_queue())
        rec = rec_res.get("recommendation")
        t["agent2"] = {"recommendation": rec, "alternatives": rec_res.get("alternatives", []),
                       "feasible": rec_res.get("feasible"), "evaluated_at": ts_eval,
                       "evaluated_at_str": fmt_ts(ts_eval),
                       "excluded_summary": rec_res.get("excluded_summary", []),
                       "note": rec_res.get("note", "")}
        t["agent3"] = None          # Agent 3 在人工审核通过后再复核/微调并下发
        if level == "L1":
            t["status"] = "awaiting_batch_approval"
            t["schedule_status"] = "待人工审核（L1 · Agent1 已判定 + Agent2 已出思路）"
            run_l1 += 1
            processed.append({"task_id": t["task_id"], "dispatch_id": t["dispatch_id"], "level": level,
                              "status": t["status"],
                              "plan": {k: (rec or {}).get(k) for k in ("resource_id", "eta_minutes", "slack_minutes")}})
            if run_l1 >= limit:
                blocked_by = {"task_id": t["task_id"], "status": "l1_batch_limit",
                              "dispatch_id": t["dispatch_id"], "level": level,
                              "reason": f"连续 {run_l1} 个 L1 已由 Agent1/Agent2 处理完成，等待人工审核批准后继续"}
                break
            continue
        # L2 → 方案待人工审核，立即停止
        t["status"] = "awaiting_plan_approval"
        t["schedule_status"] = "待人工审核（L2 · Agent1 已判定 + Agent2 已出思路）"
        processed.append({"task_id": t["task_id"], "dispatch_id": t["dispatch_id"], "level": level,
                          "status": t["status"],
                          "plan": {k: (rec or {}).get(k) for k in ("resource_id", "eta_minutes", "slack_minutes")}})
        blocked_by = {"task_id": t["task_id"], "status": t["status"], "dispatch_id": t["dispatch_id"],
                      "level": level, "reason": "L2 待人工审核（可批准/修改/人工介入）"}
        break
    if processed or ts is not None:
        previous = parse_timestamp(fq.get("now")) or clock
        fq["now"] = max(previous, clock)
        fq["now_str"] = fmt_ts(fq["now"])
        fq["updated_at"] = int(time.time())
        fq["updated_at_str"] = fmt_ts(fq["updated_at"])
        save_flow(fq)
    return {"processed_now": [p["task_id"] for p in processed], "processed_detail": processed,
            "blocked_by": blocked_by, "counts": _counts(fq)}


def _counts(fq):
    c = {}
    for t in fq["tasks"]:
        c[t["status"]] = c.get(t["status"], 0) + 1
    return c


# ---------------------------------------------------------------------------
# 人工决策（仅允许队头当前可操作任务；不得跳过）
# ---------------------------------------------------------------------------
def _find(fq, task_id):
    for t in fq["tasks"]:
        if t["task_id"] == task_id:
            return t
    return None


def _leading_l1_ids(fq):
    ids = []
    for t in fq["tasks"]:
        if t["status"] in COMPLETED:
            continue
        if t["status"] == "awaiting_batch_approval":
            ids.append(t["task_id"])
            continue
        break
    return ids


def _earlier_unfinished(fq, seq):
    return [t for t in fq["tasks"] if t["seq"] < seq and t["status"] not in COMPLETED]


def _agent3_review_and_dispatch(store, t, ts, allow_tune=True):
    """人工审核通过后：Agent 3 复核方案；不通过且允许时微调指派运力重算并复核；通过则下发。

    返回 (ok: bool, info: dict)。ok=False 时不修改最终状态，由调用方决定提示/转人工介入。
    """
    order = dict(t["order"])
    # E16/E17：审批时按当前业务时刻重新取时刻并复核整趟班次约束
    ts_eval = int(ts)
    rec = ((t.get("agent2") or {}).get("recommendation")) or None
    fresh_res = None
    refresh_issue = None
    old_res = (rec or {}).get("resource_id")
    if rec:
        try:
            fresh_res = pa.recommend_for_order(store, order, evaluated_at=ts_eval, top=8,
                                               preferred_resource=old_res,
                                               current_routes=_current_routes_from_queue())
            fresh_rec = fresh_res.get("recommendation")
            if fresh_rec and fresh_rec.get("resource_id") == old_res:
                rec = fresh_rec
                t["agent2"] = {"recommendation": fresh_rec,
                               "alternatives": fresh_res.get("alternatives", []),
                               "feasible": fresh_res.get("feasible"), "evaluated_at": ts_eval,
                               "evaluated_at_str": fmt_ts(ts_eval),
                               "excluded_summary": fresh_res.get("excluded_summary", []),
                               "note": fresh_res.get("note", ""),
                               "revalidated_at": ts_eval, "revalidated_at_str": fmt_ts(ts_eval)}
            else:
                refresh_issue = f"原指派运力 {old_res} 在最新业务时刻不可用，旧方案失效"
        except Exception as exc:
            refresh_issue = f"按最新业务时刻重算失败：{type(exc).__name__}: {exc}"
    audit = micro_audit(store, order, rec, ts_eval)
    if refresh_issue and audit["verdict"] == "PASS":
        audit = dict(audit, verdict="REJECT",
                     issues=list(audit.get("issues") or []) + [refresh_issue],
                     summary=(audit.get("summary") or "") + "；" + refresh_issue)
    if audit["verdict"] == "PASS":
        audit = dict(audit, tuned=False, summary="复核通过：" + audit["summary"], checked_at=ts)
        t["agent3"] = audit
        return True, {"agent3": audit, "tuned": False, "resource_id": (rec or {}).get("resource_id")}
    if not allow_tune:
        return False, {"agent3": audit, "reason": audit["summary"]}
    # 微调：按 Agent 2 候选顺序尝试其他可行运力，重算方案并复核
    tried = set()
    old_res = (rec or {}).get("resource_id")
    if old_res:
        tried.add(old_res)
    candidates = []
    for a in (t.get("agent2") or {}).get("alternatives", []):
        if a.get("resource_id") and a["resource_id"] not in tried:
            tried.add(a["resource_id"]); candidates.append(a["resource_id"])
    for a in (fresh_res or {}).get("alternatives", []):
        if a.get("resource_id") and a["resource_id"] not in tried:
            tried.add(a["resource_id"]); candidates.append(a["resource_id"])
    # 若备选不够，重算一次完整候选
    try:
        fresh = pa.recommend_for_order(store, order, evaluated_at=ts_eval, top=8, preferred_resource=old_res,
                               current_routes=_current_routes_from_queue())
        for a in fresh.get("alternatives", []):
            if a.get("resource_id") and a["resource_id"] not in tried:
                tried.add(a["resource_id"]); candidates.append(a["resource_id"])
    except Exception:
        pass
    last_issue = audit["summary"]
    for rid in candidates:
        res = pa.recommend_for_order(store, order, evaluated_at=ts_eval, top=8, preferred_resource=rid,
                               current_routes=_current_routes_from_queue())
        nrec = res.get("recommendation")
        if not nrec or nrec.get("resource_id") != rid:
            continue
        naudit = micro_audit(store, order, nrec, ts_eval)
        if naudit["verdict"] != "PASS":
            last_issue = naudit["summary"]
            continue
        old_label = old_res or "-"
        t["agent2"] = {"recommendation": nrec, "alternatives": res.get("alternatives", []),
                       "feasible": res.get("feasible"), "evaluated_at": ts_eval,
                       "evaluated_at_str": fmt_ts(ts_eval),
                       "excluded_summary": res.get("excluded_summary", []),
                       "note": res.get("note", ""), "tuned_by_agent3": True}
        audit3 = dict(naudit, tuned=True, tuned_from=old_res, tuned_to=rid, checked_at=ts,
                      summary=f"复核原方案未通过（{last_issue}），已微调指派运力 {old_label}→{rid} 并复核通过")
        t["agent3"] = audit3
        return True, {"agent3": audit3, "tuned": True, "tuned_from": old_res, "tuned_to": rid}
    return False, {"agent3": audit, "reason": f"复核未通过且无可用微调方案：{last_issue}"}


def approve_l1(store, task_ids, note="", operator="dispatcher", now_ts=None):
    fq = load_flow()
    if not fq:
        raise ValueError("调度任务队列尚未初始化")
    leading_order = _leading_l1_ids(fq)
    leading = set(leading_order)
    requested = [str(tid).strip() for tid in (task_ids or []) if str(tid).strip()]
    if requested and requested != leading_order[:len(requested)]:
        return {"approved": [], "errors": [
            {"task_id": tid, "error": "L1 批量批准必须从队头按顺序连续批准，不能跳过组内前序任务"}
            for tid in requested], "advance": None, "counts": _counts(fq)}
    ts = _business_now(fq, now_ts)
    real_now = int(time.time())
    approved, errors = [], []
    for tid in task_ids or []:
        t = _find(fq, tid)
        if t is None:
            errors.append({"task_id": tid, "error": "任务不存在"}); continue
        if t["status"] != "awaiting_batch_approval":
            errors.append({"task_id": tid, "error": f"当前状态为 {STATUS_LABEL.get(t['status'], t['status'])}，不可按 L1 批准"}); continue
        if tid not in leading:
            errors.append({"task_id": tid, "error": "请按队列顺序批准队头待审核的 L1 任务，不能跳过前序任务"}); continue
        ok, info = _agent3_review_and_dispatch(store, t, ts, allow_tune=False)
        if not ok:
            t["status"] = "awaiting_manual"
            t["schedule_status"] = "待人工介入（人工已批准但 Agent 3 复核/微调未通过）"
            t["updated_at"] = ts
            t["agent3"] = dict(info.get("agent3") or {}, tuned=False)
            errors.append({"task_id": tid, "error": "Agent 3 复核未通过，已转人工介入：" + info.get("reason", "")})
            break
        exec_ok, receipt = _dispatch_to_execution_queue(store, t, ts)
        if not exec_ok:
            t["status"] = "awaiting_manual"
            t["schedule_status"] = "Agent 3 复核通过但执行队列写入失败，待人工核实"
            t["updated_at"] = ts
            t["execution_error"] = receipt
            errors.append({"task_id": tid, "error": "执行队列写入失败：" + receipt.get("reason", "")})
            break
        t["execution_receipt"] = receipt
        rec = ((t.get("agent2") or {}).get("recommendation")) or {}
        t["status"] = "dispatched"
        tuned = bool(info.get("tuned"))
        t["schedule_status"] = ("已批准 · Agent 3 微调后下发（L1）" if tuned else "已批准 · Agent 3 复核通过并下发（L1）")
        t["dispatched_at"] = ts
        t["updated_at"] = ts
        t["human_decision"] = {"decision": "approve", "decision_label": "批准（L1）", "note": note,
                               "operator": operator, "at": ts, "at_str": fmt_ts(ts),
                               "recorded_at": real_now, "recorded_at_str": fmt_ts(real_now)}
        approved.append(tid)
        _log_decision({"at": ts, "at_str": fmt_ts(ts), "action": "approve_l1", "task_id": tid,
                       "dispatch_id": t["dispatch_id"], "level": "L1", "note": note, "operator": operator,
                       "plan": rec, "agent3": t.get("agent3"), "execution_receipt": receipt})
    adv = None
    if approved or errors:
        fq["updated_at"] = real_now
        fq["updated_at_str"] = fmt_ts(real_now)
        fq["now"] = max(parse_timestamp(fq.get("now")) or ts, ts)
        fq["now_str"] = fmt_ts(fq["now"])
        save_flow(fq)
        adv = advance(store)
    return {"approved": approved, "errors": errors, "advance": adv, "counts": _counts(fq)}


def approve_l2(store, task_id, resource_id=None, note="", operator="dispatcher", now_ts=None):
    fq = load_flow()
    if not fq:
        raise ValueError("调度任务队列尚未初始化")
    t = _find(fq, task_id)
    if t is None:
        raise ValueError(f"任务 {task_id} 不存在")
    if t["status"] != "awaiting_plan_approval":
        raise ValueError(f"任务 {task_id} 当前状态为 {STATUS_LABEL.get(t['status'], t['status'])}，不可按 L2 方案批准")
    earlier = _earlier_unfinished(fq, t["seq"])
    if earlier:
        raise ValueError(f"请按队列顺序先处理前序任务（如 {earlier[0]['task_id']}），不能跳过")
    ts = _business_now(fq, now_ts)
    real_now = int(time.time())
    cur = (t.get("agent2") or {}).get("recommendation")
    modified = False
    if resource_id and cur and resource_id != cur.get("resource_id"):
        ts_eval = ts
        res = pa.recommend_for_order(store, dict(t["order"]), evaluated_at=ts_eval,
                                     top=8, preferred_resource=resource_id,
                                     current_routes=_current_routes_from_queue())
        new_rec = res.get("recommendation")
        if not new_rec or new_rec.get("resource_id") != resource_id:
            raise ValueError(f"指定运力 {resource_id} 不可用：{(res.get('preferred_note') or '不在候选范围')}")
        t["agent2"] = {"recommendation": new_rec, "alternatives": res.get("alternatives", []),
                       "feasible": res.get("feasible"), "evaluated_at": ts_eval,
                       "evaluated_at_str": fmt_ts(ts_eval),
                       "excluded_summary": res.get("excluded_summary", []),
                       "note": res.get("note", ""), "preferred_resource": resource_id}
        modified = True
    # 人工审核通过 → Agent 3 复核；人工确认过的运力不得静默更换
    ok, info = _agent3_review_and_dispatch(store, t, ts, allow_tune=False)
    if not ok:
        if modified:
            # 人工改的运力方案 Agent3 未通过：保留任务待审核状态，提示原因
            save_flow(fq)
            raise ValueError("修改后的方案未通过 Agent 3 复核：" + info.get("reason", "") + "（请更换运力或转人工介入）")
        t["status"] = "awaiting_manual"
        t["schedule_status"] = "待人工介入（人工已批准但 Agent 3 复核/微调未通过）"
        t["agent3"] = dict(info.get("agent3") or {}, tuned=False)
        t["updated_at"] = ts
        fq["updated_at"] = real_now; fq["updated_at_str"] = fmt_ts(real_now)
        fq["now"] = max(parse_timestamp(fq.get("now")) or ts, ts)
        fq["now_str"] = fmt_ts(fq["now"])
        save_flow(fq)
        adv = advance(store)
        return {"approved_task_id": None, "modified": modified, "advance": adv,
                "error": info.get("reason", ""), "counts": _counts(fq)}
    exec_ok, receipt = _dispatch_to_execution_queue(store, t, ts)
    if not exec_ok:
        if modified:
            save_flow(fq)
            raise ValueError("执行队列写入失败：" + receipt.get("reason", "") + "（请更换运力或转人工介入）")
        t["status"] = "awaiting_manual"
        t["schedule_status"] = "Agent 3 复核通过但执行队列写入失败，待人工核实"
        t["execution_error"] = receipt
        t["updated_at"] = ts
        fq["updated_at"] = real_now; fq["updated_at_str"] = fmt_ts(real_now)
        fq["now"] = max(parse_timestamp(fq.get("now")) or ts, ts)
        fq["now_str"] = fmt_ts(fq["now"])
        save_flow(fq)
        adv = advance(store)
        return {"approved_task_id": None, "modified": modified, "advance": adv,
                "error": "执行队列写入失败：" + receipt.get("reason", ""), "counts": _counts(fq)}
    t["execution_receipt"] = receipt
    rec = (t.get("agent2") or {}).get("recommendation")
    tuned = bool(info.get("tuned"))
    if tuned:
        modified = True
        t["agent2"]["tuned_by_agent3"] = True
    t["status"] = "dispatched"
    t["schedule_status"] = ("已批准 · Agent 3 微调后下发（L2）" if tuned else "已批准 · Agent 3 复核通过并下发（L2）")
    t["dispatched_at"] = ts
    t["updated_at"] = ts
    t["human_decision"] = {"decision": "modify_approve" if modified else "approve",
                           "decision_label": "修改后批准" if modified else "批准",
                           "resource_id": (rec or {}).get("resource_id"), "modified": modified,
                           "note": note, "operator": operator, "at": ts, "at_str": fmt_ts(ts),
                           "recorded_at": real_now, "recorded_at_str": fmt_ts(real_now)}
    fq["updated_at"] = real_now
    fq["updated_at_str"] = fmt_ts(real_now)
    fq["now"] = max(parse_timestamp(fq.get("now")) or ts, ts)
    fq["now_str"] = fmt_ts(fq["now"])
    save_flow(fq)
    _log_decision({"at": ts, "at_str": fmt_ts(ts), "action": "approve_l2", "task_id": task_id,
                   "dispatch_id": t["dispatch_id"], "level": "L2", "modified": modified,
                   "resource_id": (rec or {}).get("resource_id"), "note": note, "operator": operator,
                   "plan": rec, "agent3": t.get("agent3"), "execution_receipt": receipt})
    adv = advance(store)
    return {"approved_task_id": task_id, "modified": modified, "advance": adv, "counts": _counts(fq)}


def manual_resolve(store, task_id, mode, resource_id=None, note="", operator="dispatcher", now_ts=None):
    fq = load_flow()
    if not fq:
        raise ValueError("调度任务队列尚未初始化")
    t = _find(fq, task_id)
    if t is None:
        raise ValueError(f"任务 {task_id} 不存在")
    if t["status"] not in ("awaiting_manual", "awaiting_plan_approval"):
        raise ValueError(f"任务 {task_id} 当前状态为 {STATUS_LABEL.get(t['status'], t['status'])}，无需人工介入")
    earlier = _earlier_unfinished(fq, t["seq"])
    if earlier:
        raise ValueError(f"请按队列顺序先处理前序任务（如 {earlier[0]['task_id']}），不能跳过")
    if mode not in MANUAL_MODES:
        raise ValueError(f"不支持的处理方式 {mode}（支持：{'/'.join(MANUAL_MODES)}）")
    if mode == "assign_resource" and not resource_id:
        raise ValueError("处理方式为“指定运力派送”时必须选择运力")
    ts = _business_now(fq, now_ts)
    real_now = int(time.time())
    ts_eval = ts
    plan_note = None
    execution_receipt = None
    if mode == "assign_resource":
        res = pa.recommend_for_order(store, dict(t["order"]), evaluated_at=ts_eval,
                                     top=8, preferred_resource=resource_id,
                                     current_routes=_current_routes_from_queue())
        new_rec = res.get("recommendation")
        if not new_rec or new_rec.get("resource_id") != resource_id:
            raise ValueError(f"指定运力 {resource_id} 不可用：{(res.get('preferred_note') or '不在候选范围')}")
        audit = micro_audit(store, dict(t["order"]), new_rec, ts_eval)
        if audit["verdict"] != "PASS":
            raise ValueError("指定运力方案未通过 Agent 3 复核：" + audit["summary"] + "，请更换运力或选择其他处理方式")
        t["agent2"] = {"recommendation": new_rec, "alternatives": res.get("alternatives", []),
                       "feasible": res.get("feasible"), "evaluated_at": ts_eval,
                       "evaluated_at_str": fmt_ts(ts_eval), "note": res.get("note", ""),
                       "preferred_resource": resource_id}
        t["agent3"] = dict(audit, tuned=False, checked_at=ts, summary="人工指定运力方案复核通过：" + audit["summary"])
        plan_note = f"指派 {resource_id}，Agent 3 复核：{audit['verdict']}"
        exec_ok, receipt = _dispatch_to_execution_queue(store, t, ts)
        if not exec_ok:
            raise ValueError("执行队列写入失败：" + receipt.get("reason", ""))
        execution_receipt = receipt
        t["execution_receipt"] = receipt
    mode_label = MANUAL_MODES[mode]
    t["status"] = "resolved_by_manual"
    t["schedule_status"] = f"人工介入完成（{mode_label}{'：' + resource_id if mode == 'assign_resource' else ''}）"
    t["updated_at"] = ts
    t["manual_resolution"] = {"mode": mode, "mode_label": mode_label, "resource_id": resource_id,
                              "note": note, "operator": operator, "at": ts, "at_str": fmt_ts(ts),
                              "recorded_at": real_now, "recorded_at_str": fmt_ts(real_now),
                              "plan_note": plan_note}
    t["human_decision"] = {"decision": "manual_intervene", "decision_label": "人工介入",
                           "note": note, "operator": operator, "at": ts, "at_str": fmt_ts(ts),
                           "recorded_at": real_now, "recorded_at_str": fmt_ts(real_now)}
    if mode == "assign_resource":
        t["dispatched_at"] = ts
    fq["updated_at"] = real_now
    fq["updated_at_str"] = fmt_ts(real_now)
    fq["now"] = max(parse_timestamp(fq.get("now")) or ts, ts)
    fq["now_str"] = fmt_ts(fq["now"])
    save_flow(fq)
    _log_decision({"at": ts, "at_str": fmt_ts(ts), "action": "manual_resolve", "task_id": task_id,
                   "dispatch_id": t["dispatch_id"], "level": t.get("level"), "mode": mode,
                   "mode_label": mode_label, "resource_id": resource_id, "note": note, "operator": operator,
                   "execution_receipt": execution_receipt})
    adv = advance(store)
    return {"resolved_task_id": task_id, "mode": mode, "mode_label": mode_label,
            "resource_id": resource_id, "advance": adv, "counts": _counts(fq)}


# ---------------------------------------------------------------------------
# 查询接口数据
# ---------------------------------------------------------------------------
def _flags(fq):
    leading_l1 = set(_leading_l1_ids(fq))
    first_unfinished = None
    for t in fq["tasks"]:
        if t["status"] not in COMPLETED:
            first_unfinished = t
            break
    actionable = set()
    if first_unfinished is not None and first_unfinished["status"] in ("awaiting_plan_approval", "awaiting_manual"):
        actionable.add(first_unfinished["task_id"])
    return leading_l1, actionable, first_unfinished


def flow_payload():
    fq = load_flow()
    if not fq:
        return {"error": "调度任务队列尚未初始化"}
    leading, actionable, first = _flags(fq)
    rows = []
    for t in fq["tasks"]:
        rec = ((t.get("agent2") or {}).get("recommendation")) or {}
        a1 = t.get("agent1") or {}
        pt = t.get("point") or {}
        no = t.get("order") or {}
        rows.append({
            "task_id": t["task_id"], "seq": t["seq"], "dispatch_id": t["dispatch_id"],
            "batch_id": t.get("batch_id", ""),
            "arrived_at": t["arrived_at"], "arrived_hm": hm(t["arrived_at"]),
            "dispatch_type": t.get("dispatch_type", ""),
            "deadline_hm": hm(t["deadline"]), "deadline_str": fmt_ts(t["deadline"]),
            "point_id": pt.get("point_id"), "point_name": pt.get("name"), "zone_id": pt.get("zone_id"),
            "item_type": no.get("item_type"), "item_name": no.get("item_name") or "",
            "item_price": no.get("item_price") or "", "item_features": no.get("item_features") or "",
            "customer_note": no.get("customer_note") or "",
            "level": t.get("level"), "level_label": a1.get("level_label"),
            "rules": a1.get("rules") or [], "reason": a1.get("reason") or "",
            "status": t["status"], "status_label": STATUS_LABEL.get(t["status"], t["status"]),
            "schedule_status": t.get("schedule_status", ""),
            "completed": t["status"] in COMPLETED,
            "plan_resource": rec.get("resource_id"), "plan_resource_name": rec.get("name"),
            "plan_eta": rec.get("eta_minutes"), "plan_slack": rec.get("slack_minutes"),
            "plan_feasible": rec.get("feasible"),
            "audit_verdict": (t.get("agent3") or {}).get("verdict"),
            "selectable": t["task_id"] in leading,
            "actionable": t["task_id"] in actionable,
            "human_decision": t.get("human_decision"),
            "manual_resolution": t.get("manual_resolution"),
        })
    total = len(rows)
    completed = sum(1 for r in rows if r["completed"])
    waiting = sum(1 for t in fq["tasks"] if t["status"] in WAITING)
    pending = sum(1 for t in fq["tasks"] if t["status"] == "pending")
    block_msg = ""
    if first is not None:
        block_msg = f"队头等待处理：{first['task_id']}（{STATUS_LABEL.get(first['status'], first['status'])}）"
        if first["status"] == "awaiting_batch_approval":
            block_msg = f"队头有 {len(leading)} 个 L1 自动处理完成，待一键批准后继续处理后续任务"
    return {
        "date": fq.get("date"), "l1_batch_limit": fq.get("l1_batch_limit", DEFAULT_BATCH_LIMIT),
        "business_now": fq.get("now"), "business_now_str": fmt_ts(fq["now"]) if fq.get("now") else None,
        "total": total, "completed": completed, "waiting": waiting, "pending": pending,
        "counts": _counts(fq),
        "updated_at": fq.get("updated_at"), "updated_at_str": fq.get("updated_at_str"),
        "blocking": ({"task_id": first["task_id"], "dispatch_id": first["dispatch_id"],
                      "status": first["status"], "level": first.get("level"),
                      "status_label": STATUS_LABEL.get(first["status"], first["status"])}
                     if first is not None else None),
        "blocking_message": block_msg,
        "leading_l1": sorted(leading),
        "tasks": rows,
    }


def task_detail(store, task_id):
    fq = load_flow()
    if not fq:
        return {"error": "调度任务队列尚未初始化"}
    t = _find(fq, task_id)
    if t is None:
        return {"error": f"任务 {task_id} 不存在"}
    leading, actionable, _ = _flags(fq)
    rec_res_alt = []
    rec = ((t.get("agent2") or {}).get("recommendation")) or None
    options = []
    if rec:
        options.append({"resource_id": rec["resource_id"], "name": rec.get("name"), "resource_type": rec.get("resource_type"),
                        "eta_minutes": rec.get("eta_minutes"), "slack_minutes": rec.get("slack_minutes"),
                        "feasible": rec.get("feasible"), "start_source": (rec.get("start_position") or {}).get("source")})
        for a in (t.get("agent2") or {}).get("alternatives", []):
            options.append({"resource_id": a["resource_id"], "name": a.get("name"), "resource_type": a.get("resource_type"),
                            "eta_minutes": a.get("eta_minutes"), "slack_minutes": a.get("slack_minutes"), "feasible": True})
    elif t.get("level") == "L3" or t["status"] in ("awaiting_manual", "pending"):
        # L3/待人工：按当前时刻实时算一份候选供人工指定运力参考（不保存为自动方案）
        try:
            preview = pa.recommend_for_order(store, dict(t["order"]),
                                             evaluated_at=_business_now(fq), top=8,
                                             current_routes=_current_routes_from_queue())
            rec_res_alt = preview
            pr = preview.get("recommendation")
            if pr:
                options.append({"resource_id": pr["resource_id"], "name": pr.get("name"), "resource_type": pr.get("resource_type"),
                                "eta_minutes": pr.get("eta_minutes"), "slack_minutes": pr.get("slack_minutes"),
                                "feasible": pr.get("feasible"), "start_source": (pr.get("start_position") or {}).get("source")})
            for a in preview.get("alternatives", []):
                options.append({"resource_id": a["resource_id"], "name": a.get("name"), "resource_type": a.get("resource_type"),
                                "eta_minutes": a.get("eta_minutes"), "slack_minutes": a.get("slack_minutes"), "feasible": True})
        except Exception:
            pass
    return {
        "task_id": t["task_id"], "seq": t["seq"], "dispatch_id": t["dispatch_id"],
        "batch_id": t.get("batch_id"), "status": t["status"],
        "status_label": STATUS_LABEL.get(t["status"], t["status"]),
        "schedule_status": t.get("schedule_status", ""),
        "completed": t["status"] in COMPLETED,
        "selectable": t["task_id"] in leading, "actionable": t["task_id"] in actionable,
        "level": t.get("level"),
        "point": t.get("point"), "order": t.get("order"),
        "arrived_at_str": fmt_ts(t["arrived_at"]), "eligible_at_str": fmt_ts(t["eligible_at"]),
        "deadline_str": fmt_ts(t["deadline"]),
        "agent1": t.get("agent1"), "agent2": t.get("agent2"), "agent3": t.get("agent3"),
        "human_decision": t.get("human_decision"), "manual_resolution": t.get("manual_resolution"),
        "plan_options": options,
        "manual_modes": [{"mode": k, "label": v} for k, v in MANUAL_MODES.items()],
        "l1_batch_limit": fq.get("l1_batch_limit"),
        "business_now": fq.get("now"),
        "business_now_str": fmt_ts(fq["now"]) if fq.get("now") else None,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main():
    import argparse
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="正式调度任务队列流程引擎（到港顺序 · 严格顺序推进）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init")
    p_init.add_argument("--date", default="2026-12-15")
    p_init.add_argument("--batch-limit", type=int, default=DEFAULT_BATCH_LIMIT)
    p_init.add_argument("--no-auto", action="store_true")
    p_init.add_argument("--at", help="业务时刻 HH:MM（按 --date 换算；默认取本批最大 eligible_at）")
    p_init.add_argument("--ts", type=int, help="业务时刻 Unix 秒，优先于 --at")
    p_status = sub.add_parser("status")
    p_adv = sub.add_parser("advance")
    p_adv.add_argument("--at", help="业务时刻 HH:MM（按队列日期换算）")
    p_adv.add_argument("--ts", type=int, help="业务时刻 Unix 秒，优先于 --at")
    p_l1 = sub.add_parser("approve-l1")
    p_l1.add_argument("--ids", required=True, help="逗号分隔 task_id，如 T0001,T0002")
    p_l1.add_argument("--note", default="")
    p_l1.add_argument("--at", help="审批业务时刻 HH:MM")
    p_l1.add_argument("--ts", type=int, help="审批业务时刻 Unix 秒")
    p_l2 = sub.add_parser("approve-l2")
    p_l2.add_argument("--task", required=True)
    p_l2.add_argument("--resource", default=None, help="修改指派运力")
    p_l2.add_argument("--note", default="")
    p_l2.add_argument("--at", help="审批业务时刻 HH:MM")
    p_l2.add_argument("--ts", type=int, help="审批业务时刻 Unix 秒")
    p_man = sub.add_parser("manual")
    p_man.add_argument("--task", required=True)
    p_man.add_argument("--mode", required=True, choices=list(MANUAL_MODES.keys()))
    p_man.add_argument("--resource", default=None)
    p_man.add_argument("--note", default="")
    p_man.add_argument("--at", help="处理业务时刻 HH:MM")
    p_man.add_argument("--ts", type=int, help="处理业务时刻 Unix 秒")
    a = ap.parse_args()
    store = jj.DataStore()
    if a.cmd == "init":
        now_ts = int(a.ts) if getattr(a, "ts", None) is not None else \
            (pa.ts_on(a.date, a.at) if getattr(a, "at", None) else None)
        out = init_flow(store, date_str=a.date, batch_limit=a.batch_limit,
                        auto_advance=not a.no_auto, now_ts=now_ts)
        print(json.dumps({"initialized": True, "total": out["flow"]["total"],
                          "l1_batch_limit": out["flow"]["l1_batch_limit"],
                          "business_now_str": out["flow"].get("now_str"),
                          "advance": out["advance"]}, ensure_ascii=False, indent=2))
        return
    if a.cmd == "status":
        p = flow_payload()
        print(json.dumps({k: p[k] for k in ("date", "total", "completed", "waiting", "pending", "counts",
                                            "business_now_str", "updated_at_str", "blocking",
                                            "blocking_message", "leading_l1")},
                         ensure_ascii=False, indent=2))
        return
    if a.cmd == "advance":
        fq0 = load_flow() or {}
        now_ts = int(a.ts) if getattr(a, "ts", None) is not None else \
            (pa.ts_on(fq0.get("date") or "2026-12-15", a.at) if getattr(a, "at", None) else None)
        print(json.dumps(advance(store, ts=now_ts), ensure_ascii=False, indent=2))
        return
    if a.cmd == "approve-l1":
        ids = [x.strip() for x in a.ids.split(",") if x.strip()]
        fq0 = load_flow() or {}
        now_ts = int(a.ts) if getattr(a, "ts", None) is not None else \
            (pa.ts_on(fq0.get("date") or "2026-12-15", a.at) if getattr(a, "at", None) else None)
        print(json.dumps(approve_l1(store, ids, note=a.note, now_ts=now_ts), ensure_ascii=False, indent=2))
        return
    if a.cmd == "approve-l2":
        fq0 = load_flow() or {}
        now_ts = int(a.ts) if getattr(a, "ts", None) is not None else \
            (pa.ts_on(fq0.get("date") or "2026-12-15", a.at) if getattr(a, "at", None) else None)
        print(json.dumps(approve_l2(store, a.task, resource_id=a.resource, note=a.note,
                                    now_ts=now_ts), ensure_ascii=False, indent=2))
        return
    if a.cmd == "manual":
        fq0 = load_flow() or {}
        now_ts = int(a.ts) if getattr(a, "ts", None) is not None else \
            (pa.ts_on(fq0.get("date") or "2026-12-15", a.at) if getattr(a, "at", None) else None)
        print(json.dumps(manual_resolve(store, a.task, a.mode, resource_id=a.resource, note=a.note,
                                        now_ts=now_ts),
                         ensure_ascii=False, indent=2))
        return


if __name__ == "__main__":
    main()
