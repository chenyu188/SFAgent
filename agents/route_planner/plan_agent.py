# -*- coding: utf-8 -*-
"""配送规划智能体：多件装载 + 多趟次 + 路网多停靠点路径规划（Dijkstra 最短路）。

用法：
    python agents/route_planner/plan_agent.py --date 2026-12-15 --wave W1
    python agents/route_planner/plan_agent.py --day 2026-12-15 --limit 500
    python agents/route_planner/plan_agent.py --ids SF2600001,SF2600501
    python agents/route_planner/plan_agent.py --date 2026-12-15 --wave W1 --out plan_w1.json --json

复用 agents/takeover_judge/judge_agent.py 的数据加载与 Dijkstra；运力/容量/路网模式读取
config/couriers.json、config/vehicles.json、config/routing.json、data/map/hit_station_map.json。
规划模型为“给定一批订单的静态批次规划”：按订单余量紧急度顺序逐单插入最优运力与最优趟次位置。
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "agents" / "takeover_judge"))
import judge_agent as jj  # noqa: E402

TZ_SH = jj.TZ_SH
SERVICE_MINUTES = 4.0        # 每个停靠点（同点位合并）服务时间
HANDOFF_WALK_SPEED = 80.0    # 接入节点到点位的步行接驳速度 m/min
MAX_TRIPS_PER_RESOURCE = 60  # 防御性上限，正常每天 3~10 趟


# ---------------------------------------------------------------------------
# 时间辅助
# ---------------------------------------------------------------------------
def ts_on(date_str, hm):
    y, m, d = map(int, date_str.split("-"))
    hh, mm = map(int, hm.split(":"))
    return int(datetime(y, m, d, hh, mm, tzinfo=TZ_SH).timestamp())


def fmt_ts(ts):
    return jj.local_dt(int(ts)).strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------------------
# 运力池
# ---------------------------------------------------------------------------
def station_node(store):
    """网点节点（所有运力统一从网点出发、结束回网点，不再使用派送员 home_node）。"""
    return (store.map.get("station") or {}).get("node_id") or store.station.get("station_node") or "ST"


def build_resources(store, date_str, resource_ids=None):
    """按日期构建可用运力（在线 + 工作日 + 班次/运营时间），不复用未在线资源。"""
    weekday = datetime.strptime(date_str, "%Y-%m-%d").isoweekday()
    home = station_node(store)
    res = []
    for c in store.couriers:
        if not c.get("online") or weekday not in c.get("work_days", [1, 2, 3, 4, 5, 6, 7]):
            continue
        res.append({
            "id": c["courier_id"], "type": "courier", "name": c["name"],
            "mode": c["routing_mode"], "capacity": int(c["capacity_orders"]),
            "daily_max": int(c["daily_max_orders"]), "zones": list(c.get("service_areas", [])),
            "max_pieces": c.get("max_pieces"), "max_weight_kg": c.get("max_weight_kg"),
            "max_volume_m3": c.get("max_volume_m3"),
            "capacity_source": c.get("capacity_source"),
            "capacity_verified": bool(c.get("max_pieces") is not None
                                      and c.get("max_weight_kg") is not None
                                      and c.get("max_volume_m3") is not None),
            "home": home,
            "op_start": ts_on(date_str, c.get("shift_start", "08:00")),
            "op_end": ts_on(date_str, c.get("shift_end", "20:00")),
        })
    for v in store.vehicles:
        if not v.get("online") or v.get("status") == "maintenance":
            continue
        op = v.get("operating_hours", {})
        res.append({
            "id": v["vehicle_id"], "type": "vehicle", "name": v["name"],
            "mode": v["routing_mode"], "capacity": int(v["capacity_orders"]),
            "daily_max": int(v["daily_max_orders"]), "zones": list(v.get("service_areas", [])),
            "max_pieces": v.get("max_pieces"), "max_weight_kg": v.get("max_weight_kg"),
            "max_volume_m3": v.get("max_volume_m3"),
            "capacity_source": v.get("capacity_source"),
            "capacity_verified": bool(v.get("max_pieces") is not None
                                      and v.get("max_weight_kg") is not None
                                      and v.get("max_volume_m3") is not None),
            "home": home,
            "op_start": ts_on(date_str, op.get("start", "00:00")),
            "op_end": ts_on(date_str, op.get("end", "23:59")),
        })
    if resource_ids:
        res = [r for r in res if r["id"] in set(resource_ids)]
    for r in res:
        r["_trips"] = []
        r["_assigned"] = 0
    return res


# ---------------------------------------------------------------------------
# 路网行驶段（缓存）+ 停靠点模拟
# ---------------------------------------------------------------------------
def get_leg(store, mode, a, b, cache):
    key = (mode, a, b)
    if key not in cache:
        cache[key] = jj.dijkstra(store, a, b, mode)
    return cache[key]


def handoff_minutes(store, point_id):
    c = store.connectors.get(point_id)
    return (c["length_m"] / HANDOFF_WALK_SPEED) if c else 0.0


def load_seconds(store, trip):
    defaults = store.station.get("defaults", {}) or {}
    parcels = sum(jj.parcel_count_of(o) for s in trip for o in s["orders"])
    if parcels <= 0:
        return 0
    return int(defaults.get("load_prepare_seconds", 180)) + \
        int(defaults.get("load_seconds_per_parcel", 12)) * parcels


def simulate(store, res, trips, plan_start, cache):
    """模拟一个运力的全部趟次，返回时刻表与超时统计；不修改输入。"""
    mode = res["mode"]
    speed = store.modes[mode]["speed_m_per_min"]
    free_at = res.get("_ready_at")      # 多波次滚动：上一批任务结束回到网点后才能接新一批
    total_late = 0.0
    late_orders = 0
    total_dist = 0.0
    out_trips = []

    for trip in trips:
        if not trip:
            continue
        loading = max(int(o["eligible_at"]) for s in trip for o in s["orders"])
        load_start = max(int(plan_start), res["op_start"], loading)
        if free_at is not None:
            load_start = max(load_start, free_at)
        load_sec = load_seconds(store, trip)
        depart = load_start + load_sec
        cur = res["home"]
        t = float(depart)
        trip_dist = 0.0
        stops_out = []
        for s in trip:
            p = store.points[s["point_id"]]
            lg = get_leg(store, mode, cur, p["access_node"], cache)
            if not lg["reachable"]:
                return None
            walk = handoff_minutes(store, s["point_id"])
            arrive = t + (lg["distance_m"] / speed + walk) * 60.0
            ready = max(int(o["eligible_at"]) for o in s["orders"])
            start = max(arrive, ready)
            end = start + SERVICE_MINUTES * 60.0
            late_here = 0.0
            n_late = 0
            for o in s["orders"]:
                late_min = max(0.0, (end - int(o["deadline"])) / 60.0)
                late_here += late_min
                if late_min > 0:
                    n_late += 1
            total_late += late_here
            late_orders += n_late
            stops_out.append({
                "point_id": s["point_id"], "orders": s["orders"],
                "from_node": cur, "access_node": p["access_node"], "leg": lg,
                "handoff_minutes": round(walk, 2),
                "arrive_at": int(round(arrive)),
                "service_start_at": int(round(start)),
                "service_end_at": int(round(end)),
                "late_minutes": round(late_here, 2), "late_orders": n_late,
            })
            trip_dist += lg["distance_m"] + (store.connectors.get(s["point_id"], {}).get("length_m", 0.0))
            t = end
            cur = p["access_node"]
            # 每个停靠点服务完成后都要步行回接入点，再前往下一站/返站
            t += walk * 60.0
        ret = get_leg(store, mode, cur, res["home"], cache)
        if not ret["reachable"]:
            return None
        t = t + (ret["distance_m"] / speed) * 60.0
        trip_dist += ret["distance_m"]
        total_dist += trip_dist
        free_at = int(round(t))
        out_trips.append({
            "depart_at": int(round(depart)), "return_at": free_at,
            "load_start_at": int(round(load_start)), "load_end_at": int(round(depart)),
            "load_minutes": round(load_sec / 60.0, 2),
            "distance_m": round(trip_dist, 1),
            "load": sum(len(s["orders"]) for s in trip),
            "parcel_count": sum(jj.parcel_count_of(o) for s in trip for o in s["orders"]),
            "stops": stops_out, "return_leg": ret,
        })

    end_ok = not (free_at is not None and free_at > res["op_end"])
    return {
        "trips": out_trips, "lateness": round(total_late, 2), "late_orders": late_orders,
        "finish": free_at, "end_ok": end_ok, "distance_m": round(total_dist, 1),
    }


def _copy_trips(trips):
    return [[{"point_id": s["point_id"], "orders": list(s["orders"])} for s in trip] for trip in trips]


def try_insert(store, res, order, point_id, plan_start, cache):
    """尝试把一单插入某运力：已有趟次的所有位置（同点位合并）或新开一趟（回 home 补货）。"""
    cap = res["capacity"]
    trips = res["_trips"]
    old = simulate(store, res, trips, plan_start, cache)
    old_finish = old["finish"] if (old and old["finish"] is not None) else max(int(plan_start), res["op_start"])
    best = None  # ((lateness, added_minutes, assigned, id), new_trips)

    def consider(new_trips):
        nonlocal best
        capacity = jj.capacity_totals(res, [o for trip in new_trips for s in trip for o in s["orders"]])
        if capacity["exceeded"]:
            return
        sch = simulate(store, res, new_trips, plan_start, cache)
        if sch is None or not sch["end_ok"]:
            return
        added = round((sch["finish"] - old_finish) / 60.0, 2)
        # 评分：先保证不迟到；其次优先无人车（无人车段不计入人工耗时，见赛题 PDF §一）；
        # 再按“当日已排件数/每日上限”均衡负载（避免前几个人累死、后面的人闲着）；
        # 负载相同再比新增耗时，最后按运力编号。
        load_ratio = round((res["_assigned"] + 1) / float(res["daily_max"]), 4)
        is_vehicle = 0 if res["type"] == "vehicle" else 1
        key = (round(sch["lateness"], 2), is_vehicle, load_ratio, added, res["id"])
        if best is None or key < best[0]:
            best = (key, new_trips)

    for ti, trip in enumerate(trips):
        if sum(jj.parcel_count_of(o) for s in trip for o in s["orders"]) >= cap:
            continue
        same_idx = next((i for i, s in enumerate(trip) if s["point_id"] == point_id), None)
        if same_idx is not None:
            nt = _copy_trips(trips)
            nt[ti][same_idx]["orders"].append(order)
            consider(nt)
        else:
            for pos in range(len(trip) + 1):
                nt = _copy_trips(trips)
                nt[ti].insert(pos, {"point_id": point_id, "orders": [order]})
                consider(nt)

    if len(trips) < MAX_TRIPS_PER_RESOURCE:
        nt = _copy_trips(trips)
        nt.append([{"point_id": point_id, "orders": [order]}])
        consider(nt)

    return best


# ---------------------------------------------------------------------------
# 批次规划
# ---------------------------------------------------------------------------
def plan_batch(store, orders, date_str=None, plan_start_ts=None, resource_ids=None, revision=None,
               resource_state=None):
    """给定一批订单的静态规划，返回方案字典（不修改任何输入数据）。

    resource_state（多波次滚动调度可选）：
        ready_at: {resource_id: unix_ts}        该运力上一批任务回到网点的时刻（新趟次不得早于它）
        assigned_today: {resource_id: int}      该运力今天前面波次已分配的件数（计入 daily_max 与负载均衡）

    revision（审核退回后的修改指令，可选）：
        exclude_resources: [resource_id]          本轮排除的运力
        boost_orders: [dispatch_id]               提升到最优先排序的订单
        avoid_order_resources: {dispatch_id:[resource_id]}  指定订单不排给这些运力
        force_unassign: [dispatch_id]             剔除不参与自动规划（留人工）
    """
    orders = list(orders)
    if date_str is None:
        date_str = (orders[0].get("arrival_date") if orders else "") or "2026-12-15"
    weekday = datetime.strptime(date_str, "%Y-%m-%d").isoweekday()
    resources = build_resources(store, date_str, resource_ids)
    revision = dict(revision or {})
    excluded_res = set(revision.get("exclude_resources") or [])
    if excluded_res:
        resources = [r for r in resources if r["id"] not in excluded_res]
    boost_orders = set(revision.get("boost_orders") or [])
    force_unassign = set(revision.get("force_unassign") or [])
    avoid_order_res = {k: set(v) for k, v in (revision.get("avoid_order_resources") or {}).items()}
    resource_state = resource_state or {}
    ready_at = resource_state.get("ready_at") or {}
    assigned_today = resource_state.get("assigned_today") or {}
    for r in resources:
        r["_assigned_before"] = int(assigned_today.get(r["id"], 0))
        r["_assigned"] = r["_assigned_before"]
        rt = ready_at.get(r["id"])
        r["_ready_at"] = int(rt) if rt else None

    if plan_start_ts is None:
        elig = [v for o in orders if (v := jj.parse_order_timestamp(o.get("eligible_at"))) is not None]
        plan_start_ts = min(elig) if elig else ts_on(date_str, "08:00")
    plan_start = int(plan_start_ts)
    cache = {}

    unassigned = []
    valid = []
    for o in orders:
        pt = jj.match_point(store, o)
        if pt is None:
            unassigned.append({"dispatch_id": o.get("dispatch_id", ""), "point_id": None,
                               "reason": "点位无法匹配地图或坐标缺失"})
            continue
        eligible = jj.parse_order_timestamp(o.get("eligible_at"))
        deadline = jj.parse_order_timestamp(o.get("deadline"))
        if eligible is None or deadline is None:
            unassigned.append({"dispatch_id": o.get("dispatch_id", ""), "point_id": pt["point_id"],
                               "reason": "时间戳字段非法"})
            continue
        if deadline <= eligible:
            unassigned.append({"dispatch_id": o.get("dispatch_id", ""), "point_id": pt["point_id"],
                               "reason": "截止时间不晚于可排序时间"})
            continue
        normalized = dict(o)
        normalized["eligible_at"] = eligible
        normalized["deadline"] = deadline
        valid.append((normalized, pt))

    # 审核剔除的订单直接转人工
    still = []
    for o, pt in valid:
        if o["dispatch_id"] in force_unassign:
            unassigned.append({"dispatch_id": o["dispatch_id"], "point_id": pt["point_id"],
                               "reason": "审核/人工剔除，不纳入本次自动规划"})
        else:
            still.append((o, pt))
    valid = still

    # 紧急度优先：boost_orders 最优先，其余按 deadline 早的先排
    valid.sort(key=lambda x: (0 if x[0]["dispatch_id"] in boost_orders else 1,
                              int(x[0]["deadline"]), int(x[0]["eligible_at"]), x[0]["dispatch_id"]))

    for o, pt in valid:
        pid, zone = pt["point_id"], pt["zone_id"]
        serving = [r for r in resources if zone in r["zones"]]
        reachable_serving = [r for r in serving
                             if get_leg(store, r["mode"], r["home"], pt["access_node"], cache)["reachable"]]
        best = None
        for r in reachable_serving:
            if r["id"] in avoid_order_res.get(o["dispatch_id"], ()):
                continue
            if r["_assigned"] >= r["daily_max"]:
                continue
            ins = try_insert(store, r, o, pid, plan_start, cache)
            if ins is not None and (best is None or ins[0] < best[0]):
                best = (ins[0], r, ins[1])
        if best is None:
            if not serving:
                reason = "无匹配片区的可用运力"
            elif not reachable_serving:
                reason = "片区内运力路网不可达该点位"
            elif all(r["_assigned"] >= r["daily_max"] for r in reachable_serving):
                reason = "片区运力每日派送上限已满"
            else:
                reason = "班次/运营时间约束下无可插入趟次"
            unassigned.append({"dispatch_id": o.get("dispatch_id", ""), "point_id": pid, "reason": reason})
            continue
        _, r, new_trips = best
        r["_trips"] = new_trips
        r["_assigned"] += 1

    # ---- 输出明细 ----
    out_resources = []
    total_trips = 0
    total_distance = 0.0
    late_orders = 0
    late_minutes = 0.0
    for r in sorted(resources, key=lambda x: x["id"]):
        speed = store.modes[r["mode"]]["speed_m_per_min"]
        sch = simulate(store, r, r["_trips"], plan_start, cache)
        trips_out = []
        if sch:
            total_distance += sch["distance_m"]
            late_orders += sch["late_orders"]
            late_minutes += sch["lateness"]
            for i, tr in enumerate(sch["trips"], 1):
                stops_out = []
                for j, st in enumerate(tr["stops"], 1):
                    lg = st["leg"]
                    orders_out = []
                    for o in st["orders"]:
                        slack = round((int(o["deadline"]) - st["service_end_at"]) / 60.0, 2)
                        orders_out.append({
                            "dispatch_id": o["dispatch_id"],
                            "dispatch_type": o.get("dispatch_type", ""),
                            "deadline": int(o["deadline"]),
                            "deadline_str": fmt_ts(o["deadline"]),
                            "eligible_at": int(o["eligible_at"]),
                            "service_end_at": st["service_end_at"],
                            "service_end_at_str": fmt_ts(st["service_end_at"]),
                            "slack_minutes": slack,
                            "late": slack < 0,
                        })
                    min_slack = min(x["slack_minutes"] for x in orders_out)
                    p = store.points[st["point_id"]]
                    stops_out.append({
                        "seq": j, "point_id": st["point_id"], "point_name": p["name"], "zone_id": p["zone_id"],
                        "access_node": st["access_node"], "order_count": len(st["orders"]),
                        "order_ids": [o["dispatch_id"] for o in st["orders"]],
                        "leg": {
                            "from_node": st["from_node"], "to_node": st["access_node"],
                            "distance_m": lg["distance_m"],
                            "drive_minutes": round(lg["distance_m"] / speed, 2),
                            "handoff_minutes": st["handoff_minutes"],
                            "path_nodes": lg["path_nodes"], "edge_ids": lg["edge_ids"],
                            "road_names": lg["road_names"],
                        },
                        "arrive_at": st["arrive_at"], "arrive_at_str": fmt_ts(st["arrive_at"]),
                        "service_start_at": st["service_start_at"],
                        "service_start_at_str": fmt_ts(st["service_start_at"]),
                        "service_end_at": st["service_end_at"],
                        "service_end_at_str": fmt_ts(st["service_end_at"]),
                        "min_slack_minutes": min_slack, "late": min_slack < 0,
                        "orders": orders_out,
                    })
                rl = tr["return_leg"]
                trips_out.append({
                    "trip_no": i, "load": tr["load"], "parcel_count": tr.get("parcel_count"),
                    "load_start_at": tr.get("load_start_at"),
                    "load_end_at": tr.get("load_end_at"),
                    "load_minutes": tr.get("load_minutes"),
                    "depart_at": tr["depart_at"], "depart_at_str": fmt_ts(tr["depart_at"]),
                    "return_at": tr["return_at"], "return_at_str": fmt_ts(tr["return_at"]),
                    "distance_m": tr["distance_m"],
                    "stops": stops_out,
                    "return_leg": {
                        "from_node": stops_out[-1]["access_node"] if stops_out else r["home"],
                        "to_node": r["home"], "distance_m": rl["distance_m"],
                        "return_minutes": round(rl["distance_m"] / speed, 2),
                        "path_nodes": rl["path_nodes"], "road_names": rl["road_names"],
                    },
                })
        total_trips += len(trips_out)
        out_resources.append({
            "resource_id": r["id"], "resource_type": r["type"], "name": r["name"],
            "routing_mode": r["mode"], "home_node": r["home"], "service_areas": r["zones"],
            "capacity_orders": r["capacity"], "daily_max_orders": r["daily_max"],
            "op_start_str": fmt_ts(r["op_start"]), "op_end_str": fmt_ts(r["op_end"]),
            "assigned_orders": r["_assigned"],
            "assigned_before": r.get("_assigned_before", 0),
            "ready_at": r.get("_ready_at"),
            "trip_count": len(trips_out),
            "distance_m": sch["distance_m"] if sch else 0.0,
            "late_orders": sch["late_orders"] if sch else 0,
            "finish_at_str": fmt_ts(sch["finish"]) if (sch and sch["finish"]) else None,
            "trips": trips_out,
        })

    by_reason = {}
    for u in unassigned:
        by_reason[u["reason"]] = by_reason.get(u["reason"], 0) + 1

    return {
        "planner": "route_planner",
        "revision_applied": {
            "exclude_resources": sorted(excluded_res),
            "boost_orders": sorted(boost_orders),
            "avoid_order_resources": {k: sorted(v) for k, v in avoid_order_res.items()},
            "force_unassign": sorted(force_unassign),
        },
        "date": date_str,
        "weekday": weekday,
        "plan_start": plan_start,
        "plan_start_str": fmt_ts(plan_start),
        "timezone": store.station.get("timezone", "Asia/Shanghai"),
        "assumptions": {
            "service_minutes_per_stop": SERVICE_MINUTES,
            "handoff_walk_speed_m_per_min": HANDOFF_WALK_SPEED,
            "same_point_merged": True,
            "priority": "订单 deadline 紧急度排序；插入评分 = 迟到分钟 → 无人车优先 → 当日负载率(已排/每日上限) → 新增耗时 → 运力编号（均衡负载）",
            "trip_cyclic": "所有运力统一从网点 ST 出发，每趟送完返回网点 ST 补货再出发（不使用派送员 home_node）",
            "note": "L3 人工接管订单与未通过 L2 确认的订单不应传入；本智能体只规划传入订单",
        },
        "summary": {
            "total_orders": len(orders),
            "assigned_orders": len(orders) - len(unassigned),
            "unassigned_orders": len(unassigned),
            "late_orders": late_orders,
            "late_minutes": round(late_minutes, 2),
            "total_trips": total_trips,
            "total_distance_m": round(total_distance, 1),
            "by_unassigned_reason": by_reason,
        },
        "resources": out_resources,
        "unassigned": unassigned,
    }


# ---------------------------------------------------------------------------
# Agent 2 单票路径推荐（输入：订单 + 当前时间/实时位置与任务队列）
# ---------------------------------------------------------------------------
def recommend_for_order(store, order, evaluated_at=None, top=3, preferred_resource=None,
                       current_routes=None):
    """Agent 2：为单张订单给出路径推荐（推荐运力 + 起点状态 + 路网路径 + ETA/余量）。

    与 Agent 1 的分工：Agent 1 只判 L1/L2/L3；本函数在 L1/L2 时生成具体派送路径推荐。
    起点规则与位置感知一致：在途（车上有货）→ 先送完当前趟回网点 ST 再出发；
    空闲/在网点 → 从实时位置（GPS/位置日志/队列推演）沿路网出发；候选排序：可行 → 无人车优先 → 余量 → 距离。
    """
    point = jj.match_point(store, order)
    did = order.get("dispatch_id", "")
    if point is None:
        return {"agent": "agent2_route_recommend", "dispatch_id": did, "error": "点位无法匹配地图"}
    deadline = jj.parse_order_timestamp(order.get("deadline"))
    eligible = jj.parse_order_timestamp(order.get("eligible_at"))
    if deadline is None or eligible is None:
        return {"agent": "agent2_route_recommend", "dispatch_id": did, "error": "时间字段非法"}
    parsed_eval = jj.parse_timestamp(evaluated_at) if evaluated_at is not None else None
    ts = max(parsed_eval, eligible) if parsed_eval is not None else eligible
    point2 = dict(point)
    point2["_deadline"] = deadline
    thresholds = {"connector_walk_speed_m_per_min": HANDOFF_WALK_SPEED, "service_minutes_per_order": SERVICE_MINUTES}
    cands, excluded = jj.build_candidates(store, order, point2, ts, current_routes=current_routes)
    valid = [c for c in cands if c["valid"]]
    rec = valid[0] if valid else (cands[0] if cands else None)
    preferred_note = None
    if preferred_resource:
        pref = next((c for c in valid if c["resource_id"] == preferred_resource), None) or \
               next((c for c in cands if c["resource_id"] == preferred_resource), None)
        if pref is not None:
            rec = pref
            preferred_note = f"按人工指定运力 {preferred_resource} 生成方案"
        else:
            preferred_note = f"指定运力 {preferred_resource} 不在候选/不可用，已按系统规则推荐"
    out = {
        "agent": "agent2_route_recommend",
        "dispatch_id": did,
        "evaluated_at": ts,
        "evaluated_at_str": fmt_ts(ts),
        "point": {k: point[k] for k in ("point_id", "name", "zone_id", "access_node")},
        "deadline_str": fmt_ts(deadline),
        "feasible": bool(valid),
        "candidates_available": len(cands),
        "excluded_summary": [{"reason": k, "count": v} for k, v in
                             sorted({e["reason"]: sum(1 for x in excluded if x["reason"] == e["reason"]) for e in excluded}.items(),
                                    key=lambda x: -x[1])],
        "recommendation": None,
        "alternatives": [],
        "preferred_resource": preferred_resource,
        "preferred_note": preferred_note,
        "note": "起点取实时位置/任务队列：在途运力需先送完当前趟货物回网点 ST 后再装此单出发；"
                "排序=可行优先→立即可执行优先→无人车优先→余量降序",
    }
    if rec is not None:
        out["recommendation"] = {
            "resource_id": rec["resource_id"], "resource_type": rec["resource_type"], "name": rec["name"],
            "routing_mode": rec["routing_mode"],
            "start_position": rec["start_position"],
            "distance_m": rec["distance_m"], "connector_m": rec["connector_m"],
            "eta_minutes": rec["eta_minutes"], "eta_at": rec["eta_at"], "eta_at_str": fmt_ts(rec["eta_at"]),
            "slack_minutes": rec["slack_minutes"], "feasible": rec["valid"],
            "late": rec["slack_minutes"] < 0,
            "return_at": rec.get("return_at"), "return_at_str": rec.get("return_at_str"),
            "shift_end": rec.get("shift_end"), "shift_end_str": rec.get("shift_end_str"),
            "shift_ok": rec.get("shift_ok"),
            "wait_minutes": rec.get("wait_minutes"), "available_from": rec.get("available_from"),
            "available_from_str": (rec.get("start_position") or {}).get("available_from_str"),
            "immediate": rec.get("immediate"),
            "state_known": rec.get("state_known"),
            "capacity": rec.get("capacity"),
            "return_to_station_m": rec.get("return_to_station_m"),
            "return_minutes": rec.get("return_minutes"),
            "path_nodes": rec["path_nodes"], "edge_ids": rec["edge_ids"], "road_names": rec["road_names"],
        }
        alts_src = [c for c in valid if c["resource_id"] != rec["resource_id"]] if rec in valid else []
        out["alternatives"] = [
            {"resource_id": c["resource_id"], "resource_type": c["resource_type"], "name": c["name"],
             "eta_minutes": c["eta_minutes"], "slack_minutes": c["slack_minutes"],
             "start_source": c["start_position"].get("source"),
             "busy_until_str": c["start_position"].get("busy_until_str"),
             "shift_ok": c.get("shift_ok"), "immediate": c.get("immediate"),
             "wait_minutes": c.get("wait_minutes"),
             "capacity_verified": (c.get("capacity") or {}).get("verified"),
             "available_from_str": c["start_position"].get("available_from_str")}
            for c in alts_src[:top]
        ]
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def select_orders(store, args):
    if args.ids:
        out = []
        for x in args.ids.split(","):
            o = store.order_by_id(x.strip())
            if o is None:
                raise SystemExit(f"未找到订单 {x}")
            out.append(o)
        return out
    orders = store.orders()
    if args.date:
        orders = [o for o in orders if o["arrival_date"] == args.date]
    if args.batch:
        orders = [o for o in orders if o["batch_id"] == args.batch]
    if args.wave:
        bid = f"B{args.date.replace('-', '')}-{args.wave}"
        orders = [o for o in orders if o["batch_id"] == bid]
    if args.limit:
        orders = orders[: args.limit]
    return orders


def main():
    ap = argparse.ArgumentParser(description="配送规划智能体（多件装载 + 多趟次 + 路网路径）")
    ap.add_argument("--date", default="2026-12-15", help="规划日期 YYYY-MM-DD（默认 2026-12-15）")
    ap.add_argument("--wave", help="波次 W1–W6，按 batch_id 过滤")
    ap.add_argument("--batch", help="完整批次号，如 B20261215-W1")
    ap.add_argument("--day", action="store_true", help="取当日全部订单（可与 --limit 连用）")
    ap.add_argument("--limit", type=int, default=0, help="只取前 N 单")
    ap.add_argument("--ids", help="指定派单ID，逗号分隔")
    ap.add_argument("--at", help="规划起始时刻 HH:MM（默认取本批订单最早 eligible_at）")
    ap.add_argument("--resources", help="只用指定运力，逗号分隔，如 C07,C09,V01")
    ap.add_argument("--out", help="完整方案写入 JSON 文件")
    ap.add_argument("--json", action="store_true", help="向 stdout 输出完整 JSON 方案（默认只输出摘要）")
    ap.add_argument("--recommend", help="单票路径推荐（Agent 2 为 Agent 1 判定的 L1/L2 订单生成）：派单ID")
    a = ap.parse_args()

    store = jj.DataStore()
    if a.recommend:
        order = store.order_by_id(a.recommend)
        if order is None:
            raise SystemExit(f"未找到订单 {a.recommend}")
        ev = ts_on(order.get("arrival_date") or a.date, a.at) if a.at else None
        print(json.dumps(recommend_for_order(store, order, evaluated_at=ev), ensure_ascii=False, indent=2))
        return
    orders = select_orders(store, a)
    if not orders:
        raise SystemExit("没有符合条件的订单")
    date_str = orders[0].get("arrival_date") or a.date
    plan_start = ts_on(date_str, a.at) if a.at else None
    res_ids = [x.strip() for x in a.resources.split(",")] if a.resources else None
    plan = plan_batch(store, orders, date_str=date_str, plan_start_ts=plan_start, resource_ids=res_ids)

    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)
    if a.json:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        brief = {
            "plan_start": plan["plan_start_str"],
            "summary": plan["summary"],
            "resources": [
                {k: r[k] for k in ("resource_id", "resource_type", "assigned_orders", "trip_count",
                                   "distance_m", "late_orders", "finish_at_str")}
                for r in plan["resources"]
            ],
            "unassigned_sample": plan["unassigned"][:5],
        }
        print(json.dumps(brief, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
