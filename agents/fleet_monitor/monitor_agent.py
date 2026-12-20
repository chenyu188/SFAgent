# -*- coding: utf-8 -*-
"""实时监控智能体（Agent 4）：配送员/无人车任务队列状态机 + 告警检测。

用法：
    python agents/fleet_monitor/monitor_agent.py init --plan runtime/last_plan.json
    python agents/fleet_monitor/monitor_agent.py tick --at "09:30"
    python agents/fleet_monitor/monitor_agent.py tick --at "11:20" --delay C02:10 --event SF2600001:拒收
    python agents/fleet_monitor/monitor_agent.py status
    python agents/fleet_monitor/monitor_agent.py simulate --start 08:00 --end 20:00 --step 10

任务队列持久化在 runtime/queues/ 目录（每个配送员/无人车一个队列文件 + _index.json）；由审核下发智能体（Agent 3）通过 init_queue() 写入。
“实时”通过模拟时钟 now_ts 驱动（--at HH:MM 按队列日期换算）。
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "agents" / "takeover_judge"))
sys.path.insert(0, str(ROOT / "agents"))
import judge_agent as jj  # noqa: E402
import positions as pos_mod  # noqa: E402
import queue_store as qs  # noqa: E402
import exception_handler as exc_mod  # noqa: E402

_STORE = None


def _get_store():
    global _STORE
    if _STORE is None:
        _STORE = jj.DataStore()
    return _STORE

TZ_SH = jj.TZ_SH
RUNTIME_DIR = ROOT / "runtime"
QUEUE_DIR = qs.QUEUES_DIR            # runtime/queues/（每运力一个队列文件 + _index.json）
QUEUE_PATH = qs.INDEX_PATH           # runtime/queues/_index.json

LATE_RISK_MINUTES = 15
EXCEPTION_TYPES = ["改址", "拒收", "退货", "无人接", "无法进入"]
NON_DELIVERY_STATUSES = {
    "exception", "unassigned", "rolled_back", "return_to_sender", "manual_takeover",
    "awaiting_redispatch", "pending_exception_queue", "approved_redispatch",
    "manual_intervened",
}


def ts_on(date_str, hm):
    y, m, d = map(int, date_str.split("-"))
    hh, mm = map(int, hm.split(":"))
    return int(datetime(y, m, d, hh, mm, tzinfo=TZ_SH).timestamp())


def fmt_ts(ts):
    return jj.local_dt(int(ts)).strftime("%Y-%m-%d %H:%M:%S")


def now_hm(ts):
    return jj.local_dt(int(ts)).strftime("%H:%M")


# ---------------------------------------------------------------------------
# 队列读写与初始化
# ---------------------------------------------------------------------------
def load_queue():
    """读取队列目录 runtime/queues/（每个运力一个队列文件）并聚合返回。"""
    q = qs.load_queue()
    if not q:
        raise SystemExit(f"任务队列不存在：{QUEUE_DIR}，请先运行 Agent 3 下发（audit_agent.py）初始化")
    return q


def save_queue(q):
    """写队列目录：每个运力写 runtime/queues/<资源ID>.json，元数据/订单/告警写 _index.json。"""
    qs.save_queue(q)


def init_queue(plan, now_ts=None, write=True):
    """由已下发的规划方案初始化任务队列（全部订单状态 queued）。"""
    date_str = plan["date"]
    created = int(now_ts) if now_ts is not None else int(plan["plan_start"])
    resources = {}
    orders_map = {}
    for r in plan["resources"]:
        trips = []
        for tr in r["trips"]:
            stops = []
            for st in tr["stops"]:
                stop_orders = []
                for o in st["orders"]:
                    stop_orders.append({
                        "dispatch_id": o["dispatch_id"], "dispatch_type": o.get("dispatch_type", ""),
                        "deadline": int(o["deadline"]), "eligible_at": int(o.get("eligible_at", 0)),
                        "planned_service_end": int(o["service_end_at"]),
                        "status": "queued", "delivered_at": None,
                        "exception_type": None, "exception_at": None, "late_risk": False,
                    })
                    orders_map[o["dispatch_id"]] = {
                        "dispatch_id": o["dispatch_id"], "status": "queued",
                        "resource_id": r["resource_id"], "resource_type": r["resource_type"],
                        "trip_no": tr["trip_no"], "stop_seq": st["seq"], "point_id": st["point_id"],
                        "point_name": st["point_name"], "deadline": int(o["deadline"]),
                        "planned_service_end": int(o["service_end_at"]),
                        "delivered_at": None, "exception_type": None, "late_risk": False,
                    }
                leg = st.get("leg") or {}
                stops.append({
                    "seq": st["seq"], "point_id": st["point_id"], "point_name": st["point_name"],
                    "access_node": st["access_node"], "order_count": st["order_count"],
                    "from_node": leg.get("from_node"), "path_nodes": leg.get("path_nodes") or [],
                    "drive_minutes": leg.get("drive_minutes"), "handoff_minutes": leg.get("handoff_minutes", 0.0),
                    "arrive_at": int(st["arrive_at"]), "service_start_at": int(st["service_start_at"]),
                    "service_end_at": int(st["service_end_at"]),
                    "status": "pending", "orders": stop_orders,
                })
            return_leg = tr.get("return_leg") or {}
            trips.append({
                "trip_no": tr["trip_no"], "load": tr["load"], "distance_m": tr.get("distance_m", 0.0),
                "depart_at": int(tr["depart_at"]), "return_at": int(tr["return_at"]),
                "load_start_at": int(tr.get("load_start_at", tr["depart_at"])),
                "load_end_at": int(tr.get("load_end_at", tr["depart_at"])),
                "return_path_nodes": return_leg.get("path_nodes") or [],
                "status": "pending", "stops": stops,
            })
        resources[r["resource_id"]] = {
            "resource_id": r["resource_id"], "resource_type": r["resource_type"], "name": r["name"],
            "routing_mode": r["routing_mode"], "home_node": pos_mod.STATION_NODE,
            "op_start": ts_on(date_str, r["op_start_str"][11:16]),
            "op_end": ts_on(date_str, r["op_end_str"][11:16]),
            "status": "idle" if not trips else "waiting",
            "current_node": r["home_node"], "current_trip": None, "current_point": None,
            "delay_minutes": 0, "delay_from": None, "assigned_orders": r["assigned_orders"],
            "trips": trips,
        }
    for u in plan.get("unassigned", []):
        did = u["dispatch_id"]
        orders_map[did] = {
            "dispatch_id": did, "status": "unassigned", "resource_id": None, "resource_type": None,
            "trip_no": None, "stop_seq": None, "point_id": u.get("point_id"), "point_name": None,
            "deadline": None, "planned_service_end": None, "delivered_at": None,
            "exception_type": None, "late_risk": False, "reason": u.get("reason", ""),
        }
    q = {
        "queue_version": 1,
        "plan_id": plan.get("plan_id"),
        "date": date_str,
        "timezone": "Asia/Shanghai",
        "created_at": created,
        "updated_at": created,
        "now": created,
        "state": "active",
        "resources": resources,
        "orders": orders_map,
        "alerts": [],
        "alert_keys": [],
        "events": [],
        "counters": {},
    }
    q["counters"] = _counters(q)
    if write:
        save_queue(q)
    return q


def _trip_from_plan(tr, trip_no):
    stops = []
    for st in tr["stops"]:
        leg = st.get("leg") or {}
        stop_orders = []
        for o in st["orders"]:
            stop_orders.append({
                "dispatch_id": o["dispatch_id"], "dispatch_type": o.get("dispatch_type", ""),
                "deadline": int(o["deadline"]), "eligible_at": int(o.get("eligible_at", 0)),
                "planned_service_end": int(o["service_end_at"]),
                "status": "queued", "delivered_at": None,
                "exception_type": None, "exception_at": None, "late_risk": False,
            })
        stops.append({
            "seq": st["seq"], "point_id": st["point_id"], "point_name": st["point_name"],
            "access_node": st["access_node"], "order_count": st["order_count"],
            "from_node": leg.get("from_node"), "path_nodes": leg.get("path_nodes") or [],
            "drive_minutes": leg.get("drive_minutes"), "handoff_minutes": leg.get("handoff_minutes", 0.0),
            "arrive_at": int(st["arrive_at"]), "service_start_at": int(st["service_start_at"]),
            "service_end_at": int(st["service_end_at"]),
            "status": "pending", "orders": stop_orders,
        })
    return_leg = tr.get("return_leg") or {}
    return {
        "trip_no": trip_no, "load": tr["load"], "distance_m": tr.get("distance_m", 0.0),
        "depart_at": int(tr["depart_at"]), "return_at": int(tr["return_at"]),
        "load_start_at": int(tr.get("load_start_at", tr["depart_at"])),
        "load_end_at": int(tr.get("load_end_at", tr["depart_at"])),
        "return_path_nodes": return_leg.get("path_nodes") or [],
        "status": "pending", "stops": stops,
    }


def append_plan(q, plan, write=True):
    """把某一波次通过审核的方案追加进现有任务队列（多波次滚动调度）。

    - 该运力已有趟次则新趟次在末尾续编号，返回趟次接在上一波最后返回时刻之后出发（由规划时 ready_at 保证）
    - 订单状态新增/覆盖为 queued；未排入订单写入 unassigned
    """
    date_str = q["date"]
    now_val = q.get("updated_at") or q.get("now")
    for r in plan["resources"]:
        rid = r["resource_id"]
        res = q["resources"].get(rid)
        if res is None:
            res = {
                "resource_id": rid, "resource_type": r["resource_type"], "name": r["name"],
                "routing_mode": r["routing_mode"], "home_node": pos_mod.STATION_NODE,
                "op_start": ts_on(date_str, r["op_start_str"][11:16]),
                "op_end": ts_on(date_str, r["op_end_str"][11:16]),
                "status": "waiting", "current_node": pos_mod.STATION_NODE,
                "current_trip": None, "current_point": None, "delay_minutes": 0, "delay_from": None,
                "assigned_orders": 0, "trips": [],
            }
            q["resources"][rid] = res
        base_no = len(res.get("trips") or [])
        for idx, tr in enumerate(r.get("trips") or [], 1):
            t = _trip_from_plan(tr, base_no + idx)
            res.setdefault("trips", []).append(t)
            for st in t["stops"]:
                for o in st["orders"]:
                    q["orders"][o["dispatch_id"]] = {
                        "dispatch_id": o["dispatch_id"], "status": "queued",
                        "resource_id": rid, "resource_type": r["resource_type"],
                        "trip_no": t["trip_no"], "stop_seq": st["seq"],
                        "point_id": st["point_id"], "point_name": st["point_name"],
                        "deadline": int(o["deadline"]), "planned_service_end": int(st["service_end_at"]),
                        "delivered_at": None, "exception_type": None, "late_risk": False,
                    }
        wave_added = int(r.get("assigned_orders", 0) or 0) - int(r.get("assigned_before", 0) or 0)
        res["assigned_orders"] = int(res.get("assigned_orders", 0) or 0) + max(0, wave_added)
        if not res.get("trips"):
            res["status"] = "idle"
    for u in plan.get("unassigned", []):
        did = u["dispatch_id"]
        q["orders"][did] = {
            "dispatch_id": did, "status": "unassigned", "resource_id": None, "resource_type": None,
            "trip_no": None, "stop_seq": None, "point_id": u.get("point_id"), "point_name": None,
            "deadline": None, "planned_service_end": None, "delivered_at": None,
            "exception_type": None, "late_risk": False, "reason": u.get("reason", ""),
        }
    q["updated_at"] = now_val
    q["counters"] = _counters(q)
    if write:
        save_queue(q)
    return q


def mark_unassigned(q, orders, reason, write=True):
    """把未下发波次的订单登记为 unassigned（升级人工）。"""
    for o in orders:
        did = o["dispatch_id"]
        if did in q["orders"]:
            continue
        q["orders"][did] = {
            "dispatch_id": did, "status": "unassigned", "resource_id": None, "resource_type": None,
            "trip_no": None, "stop_seq": None, "point_id": None, "point_name": None,
            "deadline": None, "planned_service_end": None, "delivered_at": None,
            "exception_type": None, "late_risk": False, "reason": reason,
        }
    q["counters"] = _counters(q)
    if write:
        save_queue(q)
    return q


# ---------------------------------------------------------------------------
# 监控推进
# ---------------------------------------------------------------------------
def _add_alert(q, key, atype, severity, message, resource_id=None, dispatch_id=None, at=None):
    if key in q["alert_keys"]:
        return None
    q["alert_keys"].append(key)
    alert = {
        "alert_id": f"AL{len(q['alerts']) + 1:04d}", "key": key, "type": atype, "severity": severity,
        "at": int(at if at is not None else q["now"]), "at_str": fmt_ts(at if at is not None else q["now"]),
        "resource_id": resource_id, "dispatch_id": dispatch_id, "message": message,
    }
    q["alerts"].append(alert)
    return alert


def _counters(q):
    c = {"total_orders": len(q["orders"]), "delivered": 0, "in_delivery": 0, "queued": 0,
        "exception": 0, "rolled_back": 0, "pending_exception_queue": 0, "awaiting_redispatch": 0,
        "manual_takeover": 0, "return_to_sender": 0, "unassigned": 0, "late": 0, "late_risk": 0,
        "approved_redispatch": 0, "manual_intervened": 0,
        "alerts": len(q["alerts"])}
    now_ts = q.get("now")
    for o in q["orders"].values():
        st = o["status"]
        if st in c:
            c[st] += 1
        if o.get("late_risk"):
            c["late_risk"] += 1
        if st == "delivered" and o.get("delivered_at") and o.get("deadline") and o["delivered_at"] > o["deadline"]:
            c["late"] += 1
    return c


def _apply_events(q, now_ts, events):
    """订单到件异常事件：回退原任务 + 生成带 history 标记的新订单 + Agent 1 重新判定（详见 exception_handler）。"""
    for ev in events or []:
        new_point = None
        if isinstance(ev, (list, tuple)):
            did, etype = str(ev[0]), str(ev[1])
            new_point = str(ev[2]) if len(ev) > 2 and ev[2] else None
        else:
            parts = str(ev).split(":")
            did = parts[0]
            etype = parts[1] if len(parts) > 1 else ""
            new_point = parts[2] if len(parts) > 2 and parts[2] else None
        o = q["orders"].get(did)
        if etype not in EXCEPTION_TYPES:
            _add_alert(q, f"invalid_event:{did}:{etype}:{now_ts}", "event_rejected", "low",
                       f"不支持的异常类型 {etype}（仅支持 {'/'.join(EXCEPTION_TYPES)}）",
                       dispatch_id=did, at=now_ts)
            continue
        if o is None:
            _add_alert(q, f"unknown_order:{did}", "event_rejected", "low",
                       f"异常事件指向未知订单 {did}", dispatch_id=did, at=now_ts)
            continue
        try:
            exc_mod.enqueue_exception(_get_store(), q, did, etype, now_ts, new_point_id=new_point)
        except Exception as e:
            _add_alert(q, f"exception_failed:{did}:{etype}:{now_ts}", "event_rejected", "low",
                       f"订单 {did} 异常【{etype}】处理失败：{e}", dispatch_id=did, at=now_ts)


def tick(now_ts, delays=None, events=None, queue=None, save=True):
    """推进队列到 now_ts：更新趟次/停靠点/订单状态，检测告警。"""
    q = queue if queue is not None else load_queue()
    now_ts = int(now_ts)
    q["now"] = now_ts
    q["updated_at"] = now_ts

    # 1) 运力延误（分钟，累计叠加）
    for rid, minutes in (delays or {}).items():
        if rid not in q["resources"]:
            _add_alert(q, f"unknown_resource:{rid}", "event_rejected", "low",
                       f"延误参数指向未知运力 {rid}", resource_id=rid, at=now_ts)
            continue
        r = q["resources"][rid]
        if not r.get("delay_from"):
            r["delay_from"] = int(now_ts)
        r["delay_minutes"] = int(r.get("delay_minutes", 0)) + int(minutes)
        q["events"].append({"at": now_ts, "at_str": fmt_ts(now_ts), "type": "resource_delay",
                            "resource_id": rid, "minutes": int(minutes),
                            "total_delay_minutes": r["delay_minutes"]})
        _add_alert(q, f"resource_delayed:{rid}:{r['delay_minutes']}", "resource_delayed", "medium",
                   f"运力 {rid} 上报延误 {minutes} 分钟（累计 {r['delay_minutes']} 分钟），后续趟次顺延",
                   resource_id=rid, at=now_ts)

    # 2) 订单异常事件
    _apply_events(q, now_ts, events)

    # 3) 按虚拟时间推进每个运力（停靠点状态为唯一事实来源，随后同步到 orders）
    for rid, r in q["resources"].items():
        delay_sec = int(r.get("delay_minutes", 0)) * 60
        delay_from = r.get("delay_from")
        if delay_from and now_ts > int(delay_from):
            active_now = now_ts - min(now_ts - int(delay_from), delay_sec)
        else:
            active_now = now_ts
        r["current_node"] = r["home_node"]
        r["current_trip"] = None
        r["current_point"] = None
        if not r["trips"]:
            r["status"] = "idle"
            continue
        all_done = True
        delivering = False
        for trip in r["trips"]:
            if delay_from and int(trip["return_at"]) > int(delay_from):
                vnow = active_now
                trip_delay = delay_sec
            else:
                # 延误上报前已经完成的趟次保持原状态，不因整条时间轴平移而倒退
                vnow = now_ts
                trip_delay = 0
            if vnow < trip["depart_at"]:
                trip["status"] = "pending"
                all_done = False
                for st in trip["stops"]:
                    st["status"] = "pending"
                    for so in st["orders"]:
                        so["status"] = "exception" if so.get("exception_reported") else "queued"
                        so["delivered_at"] = None
            elif vnow >= trip["return_at"]:
                trip["status"] = "done"
                for st in trip["stops"]:
                    _complete_stop(st, trip_delay)
            else:
                all_done = False
                delivering = True
                trip["status"] = "active"
                r["current_trip"] = trip["trip_no"]
                prev_node = r["home_node"]
                for st in trip["stops"]:
                    if vnow < st["arrive_at"]:
                        st["status"] = "en_route"
                        for so in st["orders"]:
                            so["status"] = "exception" if so.get("exception_reported") else "queued"
                            so["delivered_at"] = None
                        if r["current_point"] is None:
                            r["current_node"] = prev_node
                            r["current_point"] = st["point_id"]
                    elif vnow < st["service_end_at"]:
                        st["status"] = "serving"
                        for so in st["orders"]:
                            so["status"] = "exception" if so.get("exception_reported") else "in_delivery"
                            so["delivered_at"] = None
                        if r["current_point"] is None:
                            r["current_point"] = st["point_id"]
                            r["current_node"] = st["access_node"]
                        prev_node = st["access_node"]
                    else:
                        _complete_stop(st, trip_delay)
                        prev_node = st["access_node"]
        if all_done:
            r["status"] = "done"
        elif delivering:
            r["status"] = "delivering"
        else:
            r["status"] = "waiting"

    # 3b) 同步订单状态（exception / unassigned 不被覆盖）
    for did, oo in q["orders"].items():
        if oo["status"] in NON_DELIVERY_STATUSES:
            continue
        oo["status"] = "queued"
        oo["delivered_at"] = None
        oo["late_risk"] = False
        if oo.get("resource_id") is None:
            continue
        rr = q["resources"].get(oo["resource_id"])
        if not rr:
            continue
        for trip in rr["trips"]:
            if trip["trip_no"] != oo.get("trip_no"):
                continue
            for st in trip["stops"]:
                if st["seq"] != oo.get("stop_seq"):
                    continue
                for so in st["orders"]:
                    if so["dispatch_id"] == did:
                        oo["status"] = so["status"]
                        oo["delivered_at"] = so["delivered_at"]

    # 4) 告警检测：超时预警 / 已超时
    warn_sec = LATE_RISK_MINUTES * 60
    for did, o in q["orders"].items():
        if o["status"] == "delivered" or o["status"] in NON_DELIVERY_STATUSES:
            o["late_risk"] = False
            continue
        if o.get("deadline") is None or o.get("resource_id") is None:
            continue
        r = q["resources"].get(o["resource_id"])
        delay_sec = int(r.get("delay_minutes", 0)) * 60 if r else 0
        planned_end = o.get("planned_service_end")
        actual_end = (planned_end + delay_sec) if planned_end is not None else None
        deadline = int(o["deadline"])
        if now_ts > deadline:
            o["late_risk"] = True
            _add_alert(q, f"late:{did}", "order_late", "high",
                       f"订单 {did} 已超过截止时间 {fmt_ts(deadline)} 仍未送达（状态 {o['status']}，运力 {o['resource_id']}）",
                       resource_id=o["resource_id"], dispatch_id=did, at=now_ts)
        elif actual_end is not None and actual_end > deadline - warn_sec and now_ts >= deadline - warn_sec:
            o["late_risk"] = True
            _add_alert(q, f"late_risk:{did}", "order_late_risk", "medium",
                       f"订单 {did} 预计 {fmt_ts(actual_end)} 完成，距截止 {fmt_ts(deadline)} 不足 {LATE_RISK_MINUTES} 分钟",
                       resource_id=o["resource_id"], dispatch_id=did, at=now_ts)

    q["counters"] = _counters(q)

    # 5) 全部完成
    all_resources_done = all(r["status"] in ("done", "idle") for r in q["resources"].values())
    if all_resources_done and q.get("state") != "completed":
        q["state"] = "completed"
        q["events"].append({"at": now_ts, "at_str": fmt_ts(now_ts), "type": "queue_completed"})

    if save:
        save_queue(q)
        pos_mod.update_live_positions(_get_store(), q, now_ts, write=True, tracks=True)
    return q


def _complete_stop(st, delay_sec):
    has_exception = any(o["status"] in ("exception", "rolled_back") for o in st["orders"])
    for so in st["orders"]:
        if so["status"] in ("delivered", "exception", "rolled_back"):
            continue
        if has_exception:
            # B14：同一停靠点内出现任一异常，整组停止自动签收，保留逐件状态交人工
            so["status"] = "exception"
            so["delivered_at"] = None
            so["exception_reported"] = True
            so.setdefault("exception_type", "同组异常待核实")
            continue
        so["status"] = "delivered"
        so["delivered_at"] = int(st["service_end_at"] + delay_sec)
    st["status"] = "exception" if has_exception else "delivered"


# ---------------------------------------------------------------------------
# 查询 / 模拟
# ---------------------------------------------------------------------------
def status(queue=None, resource_id=None, alert_limit=20, now_ts=None):
    q = queue if queue is not None else load_queue()
    resources = []
    for rid, r in q["resources"].items():
        if resource_id and rid != resource_id:
            continue
        stops_all = [st for tr in r["trips"] for st in tr["stops"]]
        delivered_stops = sum(1 for st in stops_all if st["status"] == "delivered")
        exc = sum(1 for st in stops_all for o in st["orders"] if o["status"] == "exception")
        next_stops = []
        for tr in r["trips"]:
            if tr["status"] == "pending":
                next_stops = [{"point_id": st["point_id"], "point_name": st["point_name"],
                               "arrive_at": fmt_ts(st["arrive_at"]), "order_count": st["order_count"]}
                              for st in tr["stops"]]
                break
            if tr["status"] == "active":
                next_stops = [{"point_id": st["point_id"], "point_name": st["point_name"],
                               "arrive_at": fmt_ts(st["arrive_at"]), "status": st["status"],
                               "order_count": st["order_count"]}
                              for st in tr["stops"] if st["status"] in ("pending", "en_route", "serving")]
                break
        resources.append({
            "resource_id": rid, "resource_type": r["resource_type"], "name": r["name"],
            "status": r["status"], "current_trip": r["current_trip"],
            "current_node": r["current_node"], "current_point": r["current_point"],
            "delay_minutes": r.get("delay_minutes", 0), "trip_count": len(r["trips"]),
            "assigned_orders": r["assigned_orders"], "delivered_stops": delivered_stops,
            "total_stops": len(stops_all), "exception_orders": exc,
            "upcoming_stops": next_stops,
        })
    alerts = q["alerts"][-alert_limit:] if alert_limit else q["alerts"]
    exceptions = [{"dispatch_id": o["dispatch_id"], "exception_type": o["exception_type"],
                   "resource_id": o["resource_id"], "point_id": o["point_id"]}
                  for o in q["orders"].values() if o["status"] == "exception"]
    late_risks = [{"dispatch_id": o["dispatch_id"], "deadline": fmt_ts(o["deadline"]),
                   "resource_id": o["resource_id"], "status": o["status"]}
                  for o in q["orders"].values() if o.get("late_risk") and o["status"] != "delivered"]
    return {
        "monitor": "fleet_monitor",
        "now": q["now"], "now_str": fmt_ts(q["now"]),
        "plan_id": q.get("plan_id"), "date": q["date"], "state": q["state"],
        "queue_dir": "runtime/queues",
        "counters": q["counters"],
        "resources": resources,
        "exceptions": exceptions,
        "late_risk_orders": late_risks,
        "alerts": alerts,
        "alert_count": len(q["alerts"]),
    }


def simulate(start_ts, end_ts, step_minutes=10, delay_schedule=None, order_events=None, queue=None,
             reset_now=True):
    """按步长模拟推进：delay_schedule=[(ts, rid, minutes)]，order_events=[(ts, did, etype)]。"""
    q = queue if queue is not None else load_queue()
    delay_schedule = sorted(delay_schedule or [], key=lambda x: x[0])
    order_events = sorted(order_events or [], key=lambda x: x[0])
    di = ei = 0
    timeline = []
    t = int(start_ts)
    end_ts = int(end_ts)
    step_sec = int(step_minutes) * 60
    while t <= end_ts:
        delays = {}
        while di < len(delay_schedule) and delay_schedule[di][0] <= t:
            _, rid, minutes = delay_schedule[di]
            delays[rid] = delays.get(rid, 0) + int(minutes)
            di += 1
        events = []
        while ei < len(order_events) and order_events[ei][0] <= t:
            ev = order_events[ei]
            events.append(list(ev[1:]))       # [did, etype] 或 [did, etype, new_point_id]
            ei += 1
        tick(t, delays=delays, events=events, queue=q, save=False)
        timeline.append({
            "at": t, "at_str": fmt_ts(t), "state": q["state"],
            "delivered": q["counters"]["delivered"], "in_delivery": q["counters"]["in_delivery"],
            "queued": q["counters"]["queued"], "exception": q["counters"]["exception"],
            "alerts": len(q["alerts"]),
            "resource_status": {rid: r["status"] for rid, r in q["resources"].items()},
        })
        t += step_sec
    save_queue(q)
    if timeline:
        pos_mod.update_live_positions(_get_store(), q, timeline[-1]["at"], write=True, tracks=True)
    return {"simulate": True, "timeline": timeline, "final": status(q, alert_limit=50)}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _parse_delay(x):
    rid, m = x.rsplit(":", 1)
    return rid, int(m)


def _parse_event(x):
    parts = x.split(":")
    return parts[:3] if len(parts) >= 3 else parts[:2]


def main():
    ap = argparse.ArgumentParser(description="实时监控智能体（任务队列状态机 + 告警）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="由规划方案 JSON 初始化任务队列")
    p_init.add_argument("--plan", required=True, help="plan JSON 文件（plan_batch/audit 输出）")

    p_tick = sub.add_parser("tick", help="推进到指定时刻并检测告警")
    p_tick.add_argument("--at", help="时刻 HH:MM（按队列日期换算）；省略用当前系统时间")
    p_tick.add_argument("--delay", action="append", default=[], help="运力延误 rid:分钟，可重复")
    p_tick.add_argument("--event", action="append", default=[], help="订单异常 派单ID:类型，可重复（改址/拒收/退货/无人接/无法进入）")
    p_tick.add_argument("--json", action="store_true", help="输出完整状态快照")

    p_status = sub.add_parser("status", help="查看当前队列状态")
    p_status.add_argument("--resource", help="只看某个运力")
    p_status.add_argument("--alerts", type=int, default=20, help="返回最近 N 条告警")
    p_status.add_argument("--json", action="store_true")

    p_pos = sub.add_parser("positions", help="查看实时位置快照 runtime/positions/live.json")
    p_pos.add_argument("--resource", help="只看某个运力")
    p_pos.add_argument("--json", action="store_true")

    p_rep = sub.add_parser("report", help="外部实时位置上报（GPS/车载），写入 runtime/positions/live.json source=gps")
    p_rep.add_argument("--positions", required=True,
                       help='JSON：{"C02":{"x":700,"y":500}} 或 {"C02":{"node_id":"MAIN"}}')
    p_rep.add_argument("--at", help="上报时刻 HH:MM（默认当前时间；按队列日期换算）")
    p_rep.add_argument("--ts", type=int, help="上报 Unix 时间戳（优先于 --at）")
    p_rep.add_argument("--json", action="store_true")

    p_exc = sub.add_parser("exception", help="注入订单到件异常：回退原任务、生成带 history 新单并回送 Agent 1 重新判定")
    p_exc.add_argument("--dispatch-id", required=True, help="派单ID，如 SF2600162")
    p_exc.add_argument("--type", required=True, help="异常类型：改址/拒收/退货/无人接/无法进入")
    p_exc.add_argument("--new-point", help="改址时的新点位ID（如 P05），省略则取同片区最近的其他点位模拟")
    p_exc.add_argument("--at", help="异常发生时刻 HH:MM（默认当前时间）")
    p_exc.add_argument("--ts", type=int, help="Unix 时间戳（优先于 --at）")
    p_exc.add_argument("--json", action="store_true")

    p_pend = sub.add_parser("pending", help="待处理任务队列（异常生成的新单 FIFO）：查看 / 处理")
    p_pend.add_argument("--action", choices=["list", "process"], default="list")
    p_pend.add_argument("--limit", default=1, help="处理条数：1（下一个）/ N / all（默认 1）")
    p_pend.add_argument("--at", help="处理时刻 HH:MM（默认队列当前时间与入队时刻+60s 的较大者）")
    p_pend.add_argument("--ts", type=int)
    p_pend.add_argument("--json", action="store_true")

    p_sim = sub.add_parser("simulate", help="按步长模拟推进一段时间")
    p_sim.add_argument("--start", default="08:00")
    p_sim.add_argument("--end", default="20:00")
    p_sim.add_argument("--step", type=int, default=10)
    p_sim.add_argument("--delay", action="append", default=[], help="AT:rid:分钟，如 10:30:C02:10")
    p_sim.add_argument("--event", action="append", default=[], help="AT:派单ID:类型，如 11:00:SF2600001:无人接")
    p_sim.add_argument("--json", action="store_true")

    a = ap.parse_args()

    if a.cmd == "init":
        with open(a.plan, encoding="utf-8") as f:
            plan = json.load(f)
        q = init_queue(plan)
        print(json.dumps({"initialized": True, "queue_dir": "runtime/queues", "queue_files": [f"{k}.json" for k in q["resources"]], "plan_id": q["plan_id"],
                          "resources": len(q["resources"]), "orders": len(q["orders"])},
                         ensure_ascii=False, indent=2))
        return

    if a.cmd == "positions":
        live = pos_mod.load_live_positions()
        items = live.get("positions", {})
        if a.resource:
            items = {k: v for k, v in items.items() if k == a.resource}
        print(json.dumps({"updated_at": live.get("updated_at"), "updated_at_str": live.get("updated_at_str"),
                          "positions": items}, ensure_ascii=False, indent=2))
        return

    if a.cmd == "report":
        store = _get_store()
        try:
            reports = json.loads(a.positions)
        except ValueError as e:
            raise SystemExit(f"--positions 不是合法 JSON：{e}")
        if a.ts is not None:
            ts = int(a.ts)
        elif a.at:
            q0 = load_queue()
            ts = ts_on(q0["date"], a.at)
        else:
            q0 = load_queue()
            ts = int(q0.get("now") or time.time())
        updated = pos_mod.report_positions(store, reports, ts=ts, write=True)
        print(json.dumps({"reported": len(updated), "live_positions": "runtime/positions/live.json",
                          "entries": updated}, ensure_ascii=False, indent=2))
        return

    if a.cmd == "exception":
        q0 = load_queue()
        if a.ts is not None:
            ts = int(a.ts)
        elif a.at:
            ts = ts_on(q0["date"], a.at)
        else:
            ts = int(q0.get("now") or time.time())
        try:
            rec = exc_mod.enqueue_exception(_get_store(), q0, a.dispatch_id, a.type, ts, new_point_id=a.new_point)
        except Exception as e:
            raise SystemExit(str(e))
        q0["updated_at"] = ts
        q0["now"] = max(int(q0.get("now", 0) or 0), ts)
        q0["counters"] = _counters(q0)
        save_queue(q0)
        pos_mod.update_live_positions(_get_store(), q0, q0["now"], write=True, tracks=False)
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        return

    if a.cmd == "pending":
        if a.action == "process":
            q0 = load_queue()
            if a.ts is not None:
                ts = int(a.ts)
            elif a.at:
                ts = ts_on(q0["date"], a.at)
            else:
                ts = None
            results = exc_mod.process_pending(_get_store(), q0, limit=a.limit, at_ts=ts)
            if results:
                q0["updated_at"] = results[-1]["processed_at"]
                q0["now"] = max(int(q0.get("now", 0) or 0), results[-1]["processed_at"])
                q0["counters"] = _counters(q0)
                save_queue(q0)
            if a.json:
                print(json.dumps({"processed": len(results), "results": results,
                                  "summary": exc_mod.pending_summary()}, ensure_ascii=False, indent=2))
            else:
                brief = [{
                    "task_id": r["task_id"], "new_dispatch_id": r["new_dispatch_id"],
                    "exception_type": r["exception_type"], "outcome": r["outcome"],
                    "agent1": {"level": r["agent1"]["level"], "rules": r["agent1"]["rules"], "reason": r["agent1"]["reason"]},
                    "action": r["action"], "new_status": r["new_status"],
                    "agent2_recommendation": (r["agent2_recommendation"] or {}).get("recommendation")
                    if isinstance(r.get("agent2_recommendation"), dict) else None,
                } for r in results]
                summ = exc_mod.pending_summary()
                print(json.dumps({"processed": len(results), "results": brief,
                                  "pending_count": summ["pending_count"], "processed_count": summ["processed_count"]},
                                 ensure_ascii=False, indent=2))
        else:
            summ = exc_mod.pending_summary()
            if a.json:
                print(json.dumps(summ, ensure_ascii=False, indent=2))
            else:
                print(json.dumps({
                    "pending_count": summ["pending_count"], "processed_count": summ["processed_count"],
                    "pending": [{"queue_position": t["queue_position"], "task_id": t["task_id"],
                                 "new_dispatch_id": t["new_dispatch_id"], "parent_dispatch_id": t["parent_dispatch_id"],
                                 "exception_type": t["exception_type"], "outcome": t["outcome"],
                                 "enqueued_at_str": t["enqueued_at_str"]} for t in summ["pending"]],
                    "processed": [{"task_id": t["task_id"], "new_dispatch_id": t["new_dispatch_id"],
                                   "agent1_level": t["agent1"]["level"] if t.get("agent1") else None,
                                   "action": t["action"], "processed_at_str": t["processed_at_str"]}
                                  for t in summ["processed"]],
                }, ensure_ascii=False, indent=2))
        return

    if a.cmd == "status":
        st = status(resource_id=a.resource, alert_limit=a.alerts)
        if a.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            print(json.dumps({k: st[k] for k in ("now_str", "plan_id", "state", "counters",
                                                 "resources", "exceptions", "late_risk_orders", "alerts")},
                             ensure_ascii=False, indent=2))
        return

    q = load_queue()

    if a.cmd == "tick":
        ts = ts_on(q["date"], a.at) if a.at else int(q.get("now") or time.time())
        delays = dict(_parse_delay(x) for x in a.delay)
        events = [_parse_event(x) for x in a.event]
        tick(ts, delays=delays, events=events, queue=q, save=True)
        st = status(q, alert_limit=20)
        if a.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            print(json.dumps({k: st[k] for k in ("now_str", "plan_id", "state", "counters",
                                                 "resources", "exceptions", "late_risk_orders")},
                             ensure_ascii=False, indent=2))
        return

    if a.cmd == "simulate":
        start_ts = ts_on(q["date"], a.start)
        end_ts = ts_on(q["date"], a.end)
        delay_sched = []
        for x in a.delay:
            at, rid, m = x.rsplit(":", 2)
            delay_sched.append((ts_on(q["date"], at), rid, int(m)))
        order_ev = []
        for x in a.event:
            at, did, etype = x.rsplit(":", 2)
            order_ev.append((ts_on(q["date"], at), did, etype))
        out = simulate(start_ts, end_ts, step_minutes=a.step, delay_schedule=delay_sched,
                       order_events=order_ev, queue=q)
        if a.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(json.dumps({
                "simulate": True, "steps": len(out["timeline"]),
                "final_state": out["final"]["state"],
                "counters": out["final"]["counters"],
                "exceptions": out["final"]["exceptions"],
                "unassigned": sum(1 for o in q["orders"].values() if o["status"] == "unassigned"),
                "alerts": out["final"]["alerts"],
            }, ensure_ascii=False, indent=2))
        return


if __name__ == "__main__":
    main()
