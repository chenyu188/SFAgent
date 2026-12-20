# -*- coding: utf-8 -*-
"""调度工作流编排：把 4 个智能体（判定 / 规划 / 审核下发 / 实时监控）封装成统一 Python API。
供 MCP Server 与 A2A Server 调用，避免各接口重复实现选单与参数解析。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for _sub in ("takeover_judge", "route_planner", "plan_auditor", "fleet_monitor"):
    p = str(ROOT / "agents" / _sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import judge_agent as jj  # noqa: E402
import plan_agent as pa  # noqa: E402
import audit_agent as aa  # noqa: E402
import monitor_agent as ma  # noqa: E402


def _split(value):
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in str(value).split(",") if x.strip()]


def get_store():
    return jj.DataStore()


def select_orders(store, date="2026-12-15", wave=None, batch=None, limit=0, ids=None):
    ids = _split(ids)
    if ids:
        out = []
        for x in ids:
            o = store.order_by_id(x)
            if o is None:
                raise ValueError(f"未找到订单 {x}")
            out.append(o)
        return out
    orders = store.orders()
    if date:
        orders = [o for o in orders if o["arrival_date"] == date]
    if batch:
        orders = [o for o in orders if o["batch_id"] == batch]
    if wave:
        bid = f"B{(date or '2026-12-15').replace('-', '')}-{wave}"
        orders = [o for o in orders if o["batch_id"] == bid]
    if limit:
        orders = orders[: int(limit)]
    return orders


# ---------------------------------------------------------------------------
# Agent 1：接管判定
# ---------------------------------------------------------------------------
def run_judge(dispatch_id=None, date=None, wave=None, limit=0, store=None):
    store = store or get_store()
    if dispatch_id:
        order = store.order_by_id(dispatch_id)
        if order is None:
            raise ValueError(f"未找到订单 {dispatch_id}")
        return jj.judge_order(store, order)
    orders = select_orders(store, date=date or "2026-12-15", wave=wave, limit=limit or 0)
    level_counts, rule_counts = {}, {}
    for o in orders:
        r = jj.judge_order(store, o)
        level_counts[r["level"]] = level_counts.get(r["level"], 0) + 1
        for rule in r["rules"]:
            rule_counts[rule] = rule_counts.get(rule, 0) + 1
    return {"evaluated_orders": len(orders), "level_counts": level_counts,
            "rule_counts": dict(sorted(rule_counts.items()))}


# ---------------------------------------------------------------------------
# Agent 2：配送规划
# ---------------------------------------------------------------------------
def run_plan(date="2026-12-15", wave=None, batch=None, limit=0, ids=None, at=None,
             resources=None, revision=None, include_plan=False, store=None, orders=None):
    store = store or get_store()
    if orders is None:
        orders = select_orders(store, date=date, wave=wave, batch=batch, limit=limit, ids=ids)
    if not orders:
        raise ValueError("没有符合条件的订单")
    date_str = orders[0].get("arrival_date") or date
    plan_start_ts = pa.ts_on(date_str, at) if at else None
    plan = pa.plan_batch(store, orders, date_str=date_str, plan_start_ts=plan_start_ts,
                         resource_ids=_split(resources), revision=revision)
    return {
        "workflow": "delivery_plan",
        "date": date_str,
        "plan_start_str": plan["plan_start_str"],
        "summary": plan["summary"],
        "resources": [
            {k: r[k] for k in ("resource_id", "resource_type", "assigned_orders", "trip_count",
                               "distance_m", "late_orders", "finish_at_str")}
            for r in plan["resources"]
        ],
        "unassigned_sample": plan["unassigned"][:10],
        "assumptions": plan["assumptions"],
        "plan": plan if include_plan else None,
    }


# ---------------------------------------------------------------------------
# Agent 3：审核 → 退回修订 → 下发任务队列
# ---------------------------------------------------------------------------
def run_audit_dispatch(date="2026-12-15", wave=None, batch=None, limit=0, ids=None, at=None,
                       resources=None, max_rounds=None, dispatch=True, existing_plan=None,
                       include_plan=False, store=None, orders=None):
    store = store or get_store()
    if orders is None:
        if existing_plan is not None and not ids:
            seen = []
            for r in existing_plan.get("resources", []):
                for tr in r.get("trips", []):
                    for st in tr.get("stops", []):
                        seen.extend(o["dispatch_id"] for o in st.get("orders", []))
            seen.extend(u["dispatch_id"] for u in existing_plan.get("unassigned", []))
            orders = [o for o in (store.order_by_id(x) for x in seen) if o is not None]
        else:
            orders = select_orders(store, date=date, wave=wave, batch=batch, limit=limit, ids=ids)
    if not orders:
        raise ValueError("没有符合条件的订单")
    date_str = existing_plan.get("date") if existing_plan else (orders[0].get("arrival_date") or date)
    plan_start = pa.ts_on(date_str, at) if at else None
    return aa.run_audit_workflow(store, orders, date_str=date_str, plan_start_ts=plan_start,
                                 resource_ids=_split(resources), max_rounds=max_rounds,
                                 dispatch=dispatch, existing_plan=existing_plan,
                                 include_plan=include_plan)


def run_day_dispatch(date="2026-12-15", limit=0, waves=None, max_rounds=None, dispatch=True,
                     include_plan=False, store=None):
    """全天多波次滚动调度：W1→W6 逐批 规划→审核→修订→追加下发（负载均衡）。"""
    store = store or get_store()
    orders = select_orders(store, date=date, limit=limit)
    if not orders:
        raise ValueError("没有符合条件的订单")
    return aa.run_day_workflow(store, orders, date_str=orders[0].get("arrival_date") or date,
                               waves=waves, max_rounds=max_rounds, dispatch=dispatch,
                               include_plan=include_plan)


# ---------------------------------------------------------------------------
# 端到端流水线：Agent 1 判定 → 放行订单 → Agent 2/3 规划审核下发
# ---------------------------------------------------------------------------
def run_pipeline(date="2026-12-15", wave=None, batch=None, limit=0, ids=None, at=None,
                 resources=None, confirm_l2=False, max_rounds=None, store=None):
    """端到端调度流水线：
    Agent 1 判定（只输出 L1/L2/L3）→ L1/L2 交 Agent 2 生成路径推荐 → L1 直接给 Agent 3 审核下发；
    L2 先经人工确认（confirm_l2=True 表示模拟人工确认通过并记录）后进入 Agent 3；
    L3 不进入 Agent 2，直接转人工接管。
    """
    store = store or get_store()
    orders = select_orders(store, date=date, wave=wave, batch=batch, limit=limit, ids=ids)
    if not orders:
        raise ValueError("没有符合条件的订单")
    level_counts, rule_counts = {}, {}
    l1, l2, l3 = [], [], []
    triage_sample = []
    for o in orders:
        r = jj.judge_order(store, o, now_ts=int(at) if isinstance(at, int) else None)
        level_counts[r["level"]] = level_counts.get(r["level"], 0) + 1
        for rule in r["rules"]:
            rule_counts[rule] = rule_counts.get(rule, 0) + 1
        if r["level"] == "L1":
            l1.append(o)
        elif r["level"] == "L2":
            l2.append(o)
        else:
            l3.append(o)
        if len(triage_sample) < 10:
            triage_sample.append({"dispatch_id": o["dispatch_id"], "level": r["level"],
                                  "rules": r["rules"], "reason": r["reason"]})
    passed = l1 + (l2 if confirm_l2 else [])
    pending_l2 = [] if confirm_l2 else l2
    result = {
        "workflow": "dispatch_pipeline",
        "flow": "Agent1 判定 → L1/L2 交 Agent2 路径推荐 → L1 直接 Agent3 审核；L2 人工确认后 Agent3；L3 不进 Agent2 直接人工",
        "date": orders[0].get("arrival_date") or date,
        "agent1_triage": {
            "evaluated_orders": len(orders), "level_counts": level_counts,
            "rule_counts": dict(sorted(rule_counts.items())),
            "L1_auto": len(l1), "L2_confirm": len(l2), "L3_manual": len(l3),
            "l2_mode": "simulated_confirmed" if confirm_l2 else "pending_confirmation",
            "passed_to_agent2": len(passed),
            "l3_orders": [o["dispatch_id"] for o in l3],
            "pending_confirmation_orders": [o["dispatch_id"] for o in pending_l2],
            "triage_sample": triage_sample,
        },
        "audit_dispatch": None,
    }
    if passed:
        wf = run_audit_dispatch(date=date, ids=[o["dispatch_id"] for o in passed], at=at,
                                resources=resources, max_rounds=max_rounds, dispatch=True, store=store)
        result["audit_dispatch"] = wf
    return result


# ---------------------------------------------------------------------------
# Agent 4：实时监控
# ---------------------------------------------------------------------------
def report_exception(dispatch_id, exception_type, new_point_id=None, at=None, now_ts=None):
    """注入到件异常：回退原任务 → 生成带 delivery_history 新单 → 追加到待处理任务队列尾部（不立刻交 Agent 1）。"""
    import time
    import exception_handler as exc_mod
    store = get_store()
    q = ma.load_queue()
    if now_ts is not None:
        ts = int(now_ts)
    elif at:
        ts = ma.ts_on(q["date"], at)
    else:
        ts = int(q.get("now") or time.time())
    rec = exc_mod.enqueue_exception(store, q, dispatch_id, exception_type, ts, new_point_id=new_point_id)
    q["updated_at"] = ts
    q["now"] = max(int(q.get("now", 0) or 0), ts)
    q["counters"] = ma._counters(q)
    ma.save_queue(q)
    ma.pos_mod.update_live_positions(store, q, q["now"], write=True, tracks=False)
    return rec


def pending_queue(include_items=True):
    import exception_handler as exc_mod
    summ = exc_mod.pending_summary()
    if not include_items:
        return {k: summ[k] for k in ("pending_count", "processed_count", "updated_at", "updated_at_str")}
    return summ


def process_pending_queue(limit=1, at=None, now_ts=None):
    """按 FIFO 处理待处理任务队列：Agent 1 重新判定 →（L1/L2 且非逆向）Agent 2 路径推荐。"""
    import exception_handler as exc_mod
    store = get_store()
    q = ma.load_queue()
    if now_ts is not None:
        ts = int(now_ts)
    elif at:
        ts = ma.ts_on(q["date"], at)
    else:
        ts = None
    results = exc_mod.process_pending(store, q, limit=limit, at_ts=ts)
    if results:
        q["updated_at"] = results[-1]["processed_at"]
        q["now"] = max(int(q.get("now", 0) or 0), results[-1]["processed_at"])
        q["counters"] = ma._counters(q)
        ma.save_queue(q)
        ma.pos_mod.update_live_positions(store, q, q["now"], write=True, tracks=False)
    return {"processed": len(results), "results": results, "pending_count": exc_mod.pending_summary()["pending_count"]}


def run_monitor(action="status", at=None, now_ts=None, delays=None, events=None, resource=None,
                start="08:10", end="20:00", step=10, alert_limit=20, reports=None, **kwargs):
    action = (action or "status").lower()
    if action == "status":
        return ma.status(resource_id=resource, alert_limit=int(alert_limit))
    if action == "positions":
        live = ma.pos_mod.load_live_positions()
        items = live.get("positions", {})
        if resource:
            items = {k: v for k, v in items.items() if k == resource}
        return {"updated_at": live.get("updated_at"), "updated_at_str": live.get("updated_at_str"),
                "positions": items}
    q = ma.load_queue()
    if action == "report":
        if reports is None:
            raise ValueError("report 需要 positions 参数，如 {\"C02\": {\"x\": 780, \"y\": 600}}")
        if now_ts is not None:
            ts = int(now_ts)
        elif at:
            ts = ma.ts_on(q["date"], at)
        else:
            import time
            ts = int(q.get("now") or time.time())
        updated = ma.pos_mod.report_positions(ma._get_store(), reports, ts=ts, write=True)
        return {"reported": len(updated), "live_positions": "runtime/positions/live.json", "entries": updated}
    if action == "tick":
        if now_ts is not None:
            ts = int(now_ts)
        elif at:
            ts = ma.ts_on(q["date"], at)
        else:
            import time
            ts = int(q.get("now") or time.time())
        d = {}
        for k, v in (delays or {}).items():
            d[str(k)] = int(v)
        evs = []
        for x in (events or []):
            if isinstance(x, (list, tuple)):
                evs.append([str(v) for v in x])
            else:
                evs.append(str(x).split(":"))
        ma.tick(ts, delays=d, events=evs, queue=q, save=True)
        return ma.status(queue=q, alert_limit=int(alert_limit))
    if action == "simulate":
        ds = []
        for x in (delays or []):
            if isinstance(x, (list, tuple)) and len(x) == 3:
                ds.append((int(x[0]), str(x[1]), int(x[2])))
            else:
                at_s, rid, m = str(x).rsplit(":", 2)
                ds.append((ma.ts_on(q["date"], at_s), rid, int(m)))
        es = []
        for x in (events or []):
            if isinstance(x, (list, tuple)) and len(x) >= 3:
                es.append((int(x[0]), str(x[1]), str(x[2])))
            else:
                parts = str(x).split(":")
                if len(parts) == 4:
                    at_s, did, etype, npt = parts
                    es.append((ma.ts_on(q["date"], at_s), did, etype, npt))
                else:
                    at_s, did, etype = parts
                    es.append((ma.ts_on(q["date"], at_s), did, etype))
        out = ma.simulate(ma.ts_on(q["date"], start), ma.ts_on(q["date"], end),
                          step_minutes=int(step), delay_schedule=ds, order_events=es, queue=q)
        return {"simulate": True, "steps": len(out["timeline"]),
                "final_state": out["final"]["state"], "counters": out["final"]["counters"],
                "exceptions": out["final"]["exceptions"], "alerts": out["final"]["alerts"]}
    if action == "exception":
        return report_exception(dispatch_id=kwargs["dispatch_id"], exception_type=kwargs["exception_type"],
                                new_point_id=kwargs.get("new_point_id"), at=at, now_ts=now_ts)
    if action == "pending":
        return pending_queue(include_items=True)
    if action == "process_pending":
        return process_pending_queue(limit=kwargs.get("limit", 1), at=at, now_ts=now_ts)
    raise ValueError(f"未知的监控动作 {action}（支持 status/tick/simulate/positions/report/exception/pending/process_pending）")
