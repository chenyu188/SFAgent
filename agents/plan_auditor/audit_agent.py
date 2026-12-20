# -*- coding: utf-8 -*-
"""审核下发智能体（Agent 3）：独立复核 Agent 2 的规划方案 → 不通过退回修订 → 通过下发任务队列。

用法：
    python agents/plan_auditor/audit_agent.py --date 2026-12-15 --wave W1
    python agents/plan_auditor/audit_agent.py --day --date 2026-12-15 --limit 500
    python agents/plan_auditor/audit_agent.py --plan-file plan_w1.json      # 审核已有方案文件
    python agents/plan_auditor/audit_agent.py --date 2026-12-15 --wave W1 --audit-only --json

规则与阈值读取 config/audit_rules.json。审核全程独立重算：
- 路网：逐条 leg 校验节点衔接、通行模式允许的道路、路径长度 = 该段独立 Dijkstra 最短路
- 时间：用 Agent 2 的模拟器按方案重建趟次并逐时刻比对（出发/到达/服务开始/服务结束/返回）
- 运力/容量/时效/完整性：见 A01–A07
通过（PASS）后调用 fleet_monitor.init_queue 写入 runtime/queues/ 目录（每运力一个队列文件 + _index.json，旧队列先归档）并追加 runtime/dispatch_log.jsonl。
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for _sub in ("takeover_judge", "route_planner", "fleet_monitor"):
    sys.path.insert(0, str(ROOT / "agents" / _sub))
import judge_agent as jj  # noqa: E402
import plan_agent as pa  # noqa: E402
import monitor_agent as ma  # noqa: E402
import queue_store as qs  # noqa: E402

AUDIT_CONFIG_PATH = ROOT / "config" / "audit_rules.json"
RUNTIME_DIR = ROOT / "runtime"
DISPATCH_LOG = RUNTIME_DIR / "dispatch_log.jsonl"


def load_cfg():
    with open(AUDIT_CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def _edge_adj(store, mode, cache):
    if mode not in cache:
        adj = {}
        for u, lst in store._adj[mode].items():
            for v, w, _eid, _rname in lst:
                du = adj.setdefault(u, {})
                if v not in du or w < du[v]:
                    du[v] = float(w)
        cache[mode] = adj
    return cache[mode]


def _independent_simulate(store, res, trips, plan_start, cache):
    """Agent 3 独立时间复算：不复用 Agent 2 的 simulate 实现。"""
    mode = res.get("mode")
    if mode not in store._adj:
        return None
    speed = store.modes[mode]["speed_m_per_min"]
    defaults = store.station.get("defaults", {}) or {}
    load_prepare = int(defaults.get("load_prepare_seconds", 180))
    load_per_parcel = int(defaults.get("load_seconds_per_parcel", 12))
    service_sec = float(defaults.get("service_minutes_per_order", 4)) * 60.0
    walk_speed = 80.0
    free_at = res.get("_ready_at")
    total_late, late_orders, total_dist = 0.0, 0, 0.0
    out_trips = []

    def leg(a, b):
        key = (mode, a, b)
        if key not in cache:
            cache[key] = jj.dijkstra(store, a, b, mode)
        return cache[key]

    for trip in trips:
        eligible = max(int(o["eligible_at"]) for s in trip for o in s["orders"])
        load_start = max(int(plan_start), int(res["op_start"]), eligible)
        if free_at is not None:
            load_start = max(load_start, int(free_at))
        parcels = sum(jj.parcel_count_of(o) for s in trip for o in s["orders"])
        load_sec = load_prepare + load_per_parcel * parcels
        depart = load_start + load_sec
        cur = res["home"]
        t = float(depart)
        trip_dist = 0.0
        stops_out = []
        for stop in trip:
            point = store.points[stop["point_id"]]
            lg = leg(cur, point["access_node"])
            if not lg["reachable"]:
                return None
            connector = store.connectors.get(stop["point_id"])
            handoff_m = connector["length_m"] if connector else 0.0
            walk = handoff_m / walk_speed
            arrive = t + (lg["distance_m"] / speed + walk) * 60.0
            ready = max(int(o["eligible_at"]) for o in stop["orders"])
            start = max(arrive, ready)
            end = start + service_sec
            late_here = 0.0
            n_late = 0
            for o in stop["orders"]:
                late_min = max(0.0, (end - int(o["deadline"])) / 60.0)
                late_here += late_min
                n_late += 1 if late_min > 0 else 0
            total_late += late_here
            late_orders += n_late
            stops_out.append({
                "point_id": stop["point_id"], "orders": stop["orders"],
                "from_node": cur, "access_node": point["access_node"], "leg": lg,
                "handoff_minutes": round(walk, 2),
                "arrive_at": int(round(arrive)), "service_start_at": int(round(start)),
                "service_end_at": int(round(end)), "late_minutes": round(late_here, 2),
                "late_orders": n_late,
            })
            trip_dist += lg["distance_m"] + handoff_m
            t = end + walk * 60.0
            cur = point["access_node"]
        ret = leg(cur, res["home"])
        if not ret["reachable"]:
            return None
        t += ret["distance_m"] / speed * 60.0
        trip_dist += ret["distance_m"]
        total_dist += trip_dist
        free_at = int(round(t))
        out_trips.append({
            "depart_at": int(round(depart)), "return_at": free_at,
            "load_start_at": int(round(load_start)), "load_end_at": int(round(depart)),
            "load_minutes": round(load_sec / 60.0, 2), "distance_m": round(trip_dist, 1),
            "load": sum(len(s["orders"]) for s in trip),
            "parcel_count": parcels, "stops": stops_out, "return_leg": ret,
        })
    end_ok = not (free_at is not None and free_at > int(res["op_end"]))
    return {"trips": out_trips, "lateness": round(total_late, 2), "late_orders": late_orders,
            "finish": free_at, "end_ok": end_ok, "distance_m": round(total_dist, 1)}


# ---------------------------------------------------------------------------
# 审核
# ---------------------------------------------------------------------------
def audit_plan(store, orders, plan, cfg=None):
    cfg = cfg or load_cfg()
    th = cfg["thresholds"]
    tol_t = float(th["time_tolerance_seconds"])
    tol_d = float(th["route_length_tolerance_m"])
    rules_cfg = cfg["rules"]
    issues = []

    def add(rule, message, dispatch_id=None, resource_id=None, trip_no=None, stop_seq=None,
            severity="error", action="replan", fix=None):
        item = {"rule": rule, "severity": severity, "message": message,
                "dispatch_id": dispatch_id, "resource_id": resource_id,
                "trip_no": trip_no, "stop_seq": stop_seq, "suggested_action": action}
        if fix:
            item["fix"] = fix
        issues.append(item)

    order_by_id = {}
    for o in orders:
        normalized = dict(o)
        for field in ("eligible_at", "deadline", "arrived_at"):
            if field in normalized:
                parsed = jj.parse_timestamp(normalized.get(field))
                if parsed is not None:
                    normalized[field] = parsed
        order_by_id[normalized.get("dispatch_id")] = normalized
    date_str = plan.get("date") or "2026-12-15"
    plan_start = int(plan.get("plan_start") or 0)
    try:
        available = {r["id"]: r for r in pa.build_resources(store, date_str)}
    except ValueError:
        available = {}
        add("A02", f"规划日期非法：{date_str}", action="escalate_manual")

    # ---- 收集方案中的订单出现位置 ----
    appearances = {}
    for r in plan.get("resources", []):
        rid = r.get("resource_id")
        for tr in r.get("trips", []):
            for st in tr.get("stops", []):
                for o in st.get("orders", []):
                    appearances.setdefault(o["dispatch_id"], []).append(
                        (rid, tr.get("trip_no"), st.get("seq")))
    unassigned_entries = plan.get("unassigned", [])
    unassigned_ids = [u.get("dispatch_id") for u in unassigned_entries]
    unassigned_set = set(unassigned_ids)
    assigned_set = set(appearances)

    # ---- A01 订单完整性 ----
    for did in order_by_id:
        if did not in appearances and did not in unassigned_set:
            add("A01", f"订单 {did} 未出现在已排与未排清单中（漏单）", dispatch_id=did, action="escalate_manual")
    for did, locs in appearances.items():
        if did not in order_by_id:
            add("A01", f"方案中出现未知订单 {did}", dispatch_id=did, action="escalate_manual")
        if len(locs) > 1:
            add("A01", f"订单 {did} 被重复排入 {len(locs)} 次：{locs}", dispatch_id=did, action="escalate_manual")
        if did in unassigned_set:
            add("A01", f"订单 {did} 同时出现在已排与未排清单", dispatch_id=did, action="escalate_manual")
    seen_un = set()
    for did in unassigned_ids:
        if did in seen_un:
            add("A01", f"未排清单中订单 {did} 重复", dispatch_id=did, action="escalate_manual")
        seen_un.add(did)
        if did not in order_by_id:
            add("A01", f"未排清单中出现未知订单 {did}", dispatch_id=did, action="escalate_manual")

    # ---- A02–A06 逐运力检查 ----
    cache = {}
    late_findings = []
    resources_used = 0
    trips_checked = 0
    for r in plan.get("resources", []):
        rid = r.get("resource_id")
        trips = r.get("trips", [])
        trip_orders_flat = [o["dispatch_id"] for tr in trips for st in tr.get("stops", []) for o in st.get("orders", [])]
        assigned_count = len(trip_orders_flat)
        if not trips and assigned_count == 0 and int(r.get("assigned_orders", 0) or 0) == 0:
            continue
        resources_used += 1
        avail = available.get(rid)
        if avail is None:
            add("A02", f"运力 {rid} 在 {date_str} 不可用（不存在/未在线/休息日）", resource_id=rid,
                fix={"exclude_resources": [rid]})
            continue
        mode = avail["mode"]
        reported_mode = r.get("routing_mode")
        mode_valid = True
        if reported_mode != mode:
            add("A02", f"运力 {rid} 通行模式 {reported_mode} 与配置 {mode} 不一致", resource_id=rid,
                fix={"exclude_resources": [rid]})
            mode_valid = False
        if mode not in store._adj:
            add("A02", f"运力 {rid} 配置的通行模式 {mode} 不存在于 routing.json", resource_id=rid,
                fix={"exclude_resources": [rid]})
            mode_valid = False
        home = avail["home"]
        cap = avail["capacity"]
        dmax = avail["daily_max"]
        before = int(r.get("assigned_before", 0) or 0)
        declared = int(r.get("assigned_orders", 0) or 0)
        if declared - before != assigned_count:
            add("A02", f"运力 {rid} 声明本批 {declared - before} 单（累计 {declared} - 之前 {before}），实际 {assigned_count} 单，统计不一致",
                resource_id=rid, fix={"exclude_resources": [rid]})
        if before + assigned_count > dmax:
            add("A03", f"运力 {rid} 全天累计排入 {before + assigned_count} 单，超过每日上限 {dmax}", resource_id=rid,
                fix={"exclude_resources": [rid]})
        # 片区匹配（不匹配同样按 A02 处理）
        pts = {st.get("point_id") for tr in trips for st in tr.get("stops", [])}
        bad_zones = sorted({store.points[p]["zone_id"] for p in pts if p in store.points and store.points[p]["zone_id"] not in avail["zones"]})
        if bad_zones:
            add("A02", f"运力 {rid} 服务片区 {avail['zones']} 不包含订单片区 {bad_zones}", resource_id=rid,
                fix={"exclude_resources": [rid]})

        if not mode_valid:
            # 未知/不匹配的通行模式无法复核路网；已记录 A02，跳过依赖该模式的计算
            continue
        adj = _edge_adj(store, mode, cache)
        trips_rebuilt = []
        resource_leg_bad = False
        for tr in trips:
            trips_checked += 1
            tno = tr.get("trip_no")
            stops = tr.get("stops", [])
            load_actual = sum(len(st.get("orders", [])) for st in stops)
            if int(tr.get("load", -1)) != load_actual:
                add("A03", f"运力 {rid} 第 {tno} 趟 load={tr.get('load')} 与实际 {load_actual} 单不一致",
                    resource_id=rid, trip_no=tno, fix={"exclude_resources": [rid]})
            if load_actual > cap:
                add("A03", f"运力 {rid} 第 {tno} 趟装载 {load_actual} 单，超过容量 {cap}", resource_id=rid,
                    trip_no=tno, fix={"exclude_resources": [rid]})
            trip_orders = [order_by_id[o["dispatch_id"]] for st in stops
                           for o in st.get("orders", []) if o.get("dispatch_id") in order_by_id]
            cap3 = jj.capacity_totals(avail, trip_orders)
            if cap3["exceeded"]:
                add("A03", f"运力 {rid} 第 {tno} 趟三维容量超限："
                           f"{json.dumps(cap3['exceeded'], ensure_ascii=False)}",
                    resource_id=rid, trip_no=tno, fix={"exclude_resources": [rid]})
            if not cap3["verified"]:
                add("A03", f"运力 {rid} 第 {tno} 趟三维容量未核实（缺 {','.join(cap3['missing_fields'])}）",
                    resource_id=rid, trip_no=tno, severity="warning", action="accept")

            # ---- A04 路网逐段校验 ----
            prev_node = home
            rebuilt_stops = []
            for st in stops:
                pid = st.get("point_id")
                p = store.points.get(pid)
                if p is None:
                    add("A04", f"运力 {rid} 第 {tno} 趟停靠点 {pid} 不存在于地图", resource_id=rid, trip_no=tno,
                        stop_seq=st.get("seq"), fix={"exclude_resources": [rid]})
                    resource_leg_bad = True
                    continue
                leg = st.get("leg") or {}
                reasons = []
                if leg.get("from_node") != prev_node:
                    reasons.append(f"起点节点 {leg.get('from_node')} 应为 {prev_node}")
                if leg.get("to_node") != p["access_node"]:
                    reasons.append(f"终点节点 {leg.get('to_node')} 应为接入节点 {p['access_node']}")
                pnodes = leg.get("path_nodes") or []
                if len(pnodes) < 1 or pnodes[0] != leg.get("from_node") or pnodes[-1] != leg.get("to_node"):
                    reasons.append("path_nodes 首尾与 from_node/to_node 不一致")
                else:
                    total = 0.0
                    illegal = None
                    for a, b in zip(pnodes, pnodes[1:]):
                        w = adj.get(a, {}).get(b)
                        if w is None:
                            illegal = f"{a}->{b}"
                            break
                        total += w
                    if illegal:
                        reasons.append(f"含通行模式 {mode} 不允许的道路段 {illegal}")
                    else:
                        dm = float(leg.get("distance_m", -1))
                        if abs(total - dm) > tol_d:
                            reasons.append(f"路径长度 {dm}m 与路段累加 {round(total, 1)}m 不符")
                        shortest = jj.dijkstra(store, prev_node, p["access_node"], mode)
                        if not shortest["reachable"] or abs(total - shortest["distance_m"]) > tol_d:
                            reasons.append(f"路径长度 {round(total, 1)}m 不是最短路 {shortest['distance_m']}m")
                if reasons:
                    add("A04", f"运力 {rid} 第 {tno} 趟到 {pid} 的路径非法：" + "；".join(reasons),
                        resource_id=rid, trip_no=tno, stop_seq=st.get("seq"), fix={"exclude_resources": [rid]})
                    resource_leg_bad = True
                expected_to = p["access_node"]
                prev_node = expected_to
                rebuilt_stops.append({
                    "point_id": pid,
                    "orders": [order_by_id[o["dispatch_id"]] for o in st.get("orders", []) if o["dispatch_id"] in order_by_id],
                })

            # 返程段校验
            rl = tr.get("return_leg") or {}
            if rl.get("from_node") != prev_node or rl.get("to_node") != home:
                add("A04", f"运力 {rid} 第 {tno} 趟返程起点/终点应为 {prev_node}->{home}，实际 {rl.get('from_node')}->{rl.get('to_node')}",
                    resource_id=rid, trip_no=tno, fix={"exclude_resources": [rid]})
                resource_leg_bad = True
            else:
                rnodes = rl.get("path_nodes") or []
                total = 0.0
                illegal = None
                for a, b in zip(rnodes, rnodes[1:]):
                    w = adj.get(a, {}).get(b)
                    if w is None:
                        illegal = f"{a}->{b}"
                        break
                    total += w
                if illegal:
                    add("A04", f"运力 {rid} 第 {tno} 趟返程含不允许的道路段 {illegal}", resource_id=rid,
                        trip_no=tno, fix={"exclude_resources": [rid]})
                    resource_leg_bad = True
                elif len(rnodes) >= 2:
                    dm = float(rl.get("distance_m", -1))
                    if abs(total - dm) > tol_d:
                        add("A04", f"运力 {rid} 第 {tno} 趟返程长度 {dm}m 与路段累加 {round(total, 1)}m 不符",
                            resource_id=rid, trip_no=tno, fix={"exclude_resources": [rid]})
                        resource_leg_bad = True
                    shortest = jj.dijkstra(store, prev_node, home, mode)
                    if not shortest["reachable"] or abs(total - shortest["distance_m"]) > tol_d:
                        add("A04", f"运力 {rid} 第 {tno} 趟返程 {round(total, 1)}m 不是最短路 {shortest['distance_m']}m",
                            resource_id=rid, trip_no=tno, fix={"exclude_resources": [rid]})
                        resource_leg_bad = True
            trips_rebuilt.append(rebuilt_stops)

        if resource_leg_bad:
            continue
        if not trip_orders_flat:
            continue

        # ---- A05 时间与里程一致性（用独立模拟器重算）----
        res_sim = {"id": rid, "mode": mode, "home": home,
                   "op_start": avail["op_start"], "op_end": avail["op_end"],
                   "_ready_at": r.get("ready_at")}
        sch = _independent_simulate(store, res_sim, trips_rebuilt, plan_start, cache)
        if sch is None:
            add("A04", f"运力 {rid} 的路线在路网上不可达（模拟失败）", resource_id=rid,
                fix={"exclude_resources": [rid]})
            continue
        if not sch["end_ok"]:
            add("A05", f"运力 {rid} 末趟返回 {ma.fmt_ts(sch['finish'])} 晚于班次/运营结束 {ma.fmt_ts(avail['op_end'])}",
                resource_id=rid, fix={"exclude_resources": [rid]})
        if len(sch["trips"]) != len(trips):
            add("A05", f"运力 {rid} 模拟趟数 {len(sch['trips'])} 与方案趟数 {len(trips)} 不一致", resource_id=rid)
        else:
            for tr_plan, tr_sim in zip(trips, sch["trips"]):
                tno = tr_plan.get("trip_no")
                diffs = []
                if abs(int(tr_plan.get("depart_at", -1)) - tr_sim["depart_at"]) > tol_t:
                    diffs.append(f"出发 {tr_plan.get('depart_at')} != 重算 {tr_sim['depart_at']}")
                if abs(int(tr_plan.get("return_at", -1)) - tr_sim["return_at"]) > tol_t:
                    diffs.append(f"返回 {tr_plan.get('return_at')} != 重算 {tr_sim['return_at']}")
                if abs(float(tr_plan.get("distance_m", -1)) - float(tr_sim["distance_m"])) > max(tol_d, 1.0):
                    diffs.append(f"里程 {tr_plan.get('distance_m')} != 重算 {tr_sim['distance_m']}")
                stops_plan = tr_plan.get("stops", [])
                if len(stops_plan) != len(tr_sim["stops"]):
                    diffs.append(f"停靠点数 {len(stops_plan)} != 重算 {len(tr_sim['stops'])}")
                else:
                    for st_plan, st_sim in zip(stops_plan, tr_sim["stops"]):
                        for field in ("arrive_at", "service_start_at", "service_end_at"):
                            if abs(int(st_plan.get(field, -1)) - st_sim[field]) > tol_t:
                                diffs.append(f"{st_plan.get('point_id')}.{field} {st_plan.get(field)} != 重算 {st_sim[field]}")
                if diffs:
                    add("A05", f"运力 {rid} 第 {tno} 趟时刻/里程与重算不一致：" + "；".join(diffs[:4]),
                        resource_id=rid, trip_no=tno, fix={"exclude_resources": [rid]})
                # ---- A06 时效（从重算结果取）----
                for st_sim in tr_sim["stops"]:
                    for o in st_sim["orders"]:
                        dl = int(o["deadline"])
                        if st_sim["service_end_at"] > dl:
                            late_findings.append({
                                "dispatch_id": o["dispatch_id"], "resource_id": rid, "trip_no": tno,
                                "late_minutes": round((st_sim["service_end_at"] - dl) / 60.0, 2),
                            })

    # ---- A06 时效汇总 ----
    blocking_late = bool(th.get("late_blocking", True))
    for lf in late_findings:
        did, rid = lf["dispatch_id"], lf["resource_id"]
        if blocking_late:
            add("A06", f"订单 {did} 排给 {rid} 预计迟到 {lf['late_minutes']} 分钟（排除该运力并提升优先级重排）",
                dispatch_id=did, resource_id=rid, trip_no=lf["trip_no"],
                action="replan", fix={"boost_orders": [did], "avoid_order_resources": {did: [rid]}})
        else:
            add("A06", f"订单 {did} 排给 {rid} 预计迟到 {lf['late_minutes']} 分钟（仅警告）",
                dispatch_id=did, resource_id=rid, trip_no=lf["trip_no"], severity="warning", action="accept")

    # ---- A07 未排入订单 ----
    for u in unassigned_entries:
        did = u.get("dispatch_id")
        if did in order_by_id:
            add("A07", f"订单 {did} 未排入：{u.get('reason', '未知原因')}，需人工处理",
                dispatch_id=did, action="escalate_manual")

    # ---- 修订指令 ----
    exclude_res = set()
    boost = set()
    avoid = {}
    for it in issues:
        if it["severity"] != "error":
            continue
        fx = it.get("fix") or {}
        exclude_res.update(fx.get("exclude_resources", []))
        boost.update(fx.get("boost_orders", []))
        for k, v in (fx.get("avoid_order_resources") or {}).items():
            avoid.setdefault(k, set()).update(v)
    revision = {}
    if exclude_res:
        revision["exclude_resources"] = sorted(exclude_res)
    if boost:
        revision["boost_orders"] = sorted(boost)
    if avoid:
        revision["avoid_order_resources"] = {k: sorted(v) for k, v in sorted(avoid.items())}
    if revision.get("force_unassign"):
        pass  # 保留扩展位：当前不自动剔除订单

    # ---- 判定 ----
    repairable_errors = [i for i in issues if i["severity"] == "error"
                         and rules_cfg.get(i["rule"], {}).get("repairable")]
    nonrepairable_errors = [i for i in issues if i["severity"] == "error"
                            and not rules_cfg.get(i["rule"], {}).get("repairable")]
    if repairable_errors:
        verdict = "REJECT"
    elif nonrepairable_errors:
        verdict = "ESCALATE"
    else:
        verdict = "PASS"

    checks = {}
    for code, rc in rules_cfg.items():
        errs = [i for i in issues if i["rule"] == code and i["severity"] == "error"]
        warns = [i for i in issues if i["rule"] == code and i["severity"] == "warning"]
        checks[code] = {"name": rc.get("name", ""), "passed": len(errs) == 0,
                        "errors": len(errs), "warnings": len(warns)}

    plan_summary = plan.get("summary", {})
    return {
        "auditor": "plan_auditor",
        "checked_at": int(time.time()),
        "date": date_str,
        "plan_id": plan.get("plan_id"),
        "verdict": verdict,
        "issues": issues,
        "revision": revision,
        "checks": checks,
        "stats": {
            "orders_in": len(orders),
            "appearances": sum(len(v) for v in appearances.values()),
            "assigned_orders": len(assigned_set),
            "unassigned_orders": len(unassigned_entries),
            "resources_used": resources_used,
            "trips_checked": trips_checked,
            "late_orders": len(late_findings),
            "plan_start_str": ma.fmt_ts(plan_start) if plan_start else None,
            "plan_reported_assigned": plan_summary.get("assigned_orders"),
            "plan_reported_late": plan_summary.get("late_orders"),
        },
        "notes": [
            "审核独立重算路网最短路与时刻表，不信任规划器输出的距离/时刻字段",
            f"迟到处理：{'阻断退回' if blocking_late else '仅警告放行'}（late_blocking={blocking_late}）",
        ],
    }


def merge_revision(old, new):
    merged = {
        "exclude_resources": sorted(set(old.get("exclude_resources", [])) | set(new.get("exclude_resources", []))),
        "boost_orders": sorted(set(old.get("boost_orders", [])) | set(new.get("boost_orders", []))),
        "avoid_order_resources": {},
    }
    keys = set((old.get("avoid_order_resources") or {}).keys()) | set((new.get("avoid_order_resources") or {}).keys())
    for k in sorted(keys):
        a = set((old.get("avoid_order_resources") or {}).get(k, []))
        b = set((new.get("avoid_order_resources") or {}).get(k, []))
        merged["avoid_order_resources"][k] = sorted(a | b)
    merged = {k: v for k, v in merged.items() if v}
    return merged


def collect_escalated_orders(orders, plan, audit):
    """把最终轮仍未通过的阻断性问题反查到原订单号。

    优先使用 issue.dispatch_id；只有 resource_id/trip_no 时按最终方案反查
    该趟涉及的订单。未排入订单也纳入。按原单号去重。
    """
    order_ids = {o.get("dispatch_id") for o in orders}
    out = set()
    if audit:
        for issue in audit.get("issues", []):
            if issue.get("severity") != "error":
                continue
            did = issue.get("dispatch_id")
            if did in order_ids:
                out.add(did)
                continue
            rid, tno = issue.get("resource_id"), issue.get("trip_no")
            if not rid or not plan:
                continue
            for r in plan.get("resources", []):
                if r.get("resource_id") != rid:
                    continue
                for tr in r.get("trips", []):
                    if tno is not None and tr.get("trip_no") != tno:
                        continue
                    for st in tr.get("stops", []):
                        for so in st.get("orders", []):
                            if so.get("dispatch_id") in order_ids:
                                out.add(so["dispatch_id"])
    if plan:
        for u in plan.get("unassigned", []):
            if u.get("dispatch_id") in order_ids:
                out.add(u["dispatch_id"])
    return sorted(out)


def queue_resource_state(date_str):
    """从当前执行队列提取同一业务日的 ready_at / assigned_today，供新批次继承占用。"""
    q = qs.load_queue()
    if not q or q.get("date") != date_str:
        return None
    ready_at, assigned_today = {}, {}
    for rid, r in (q.get("resources") or {}).items():
        assigned_today[rid] = int(r.get("assigned_orders", 0) or 0)
        trips = r.get("trips") or []
        ready_at[rid] = max(int(t["return_at"]) for t in trips) if trips else 0
    return {"ready_at": ready_at, "assigned_today": assigned_today}


def dispatch_plan(plan, orders, now_ts=None):
    """PASS 后下发：写任务队列 + 追加下发日志。"""
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    real_now = int(time.time())
    dispatched_at = int(now_ts) if now_ts is not None else int(plan.get("plan_start") or real_now)
    date_code = plan["date"].replace("-", "")
    batches = sorted({o.get("batch_id", "") for o in orders if o.get("batch_id")})
    tag = batches[0].split("-")[-1] if len(batches) == 1 else "BATCH"
    seq = 1
    if DISPATCH_LOG.exists():
        with open(DISPATCH_LOG, encoding="utf-8") as f:
            seq = sum(1 for line in f if line.strip()) + 1
    plan_id = f"PLAN-{date_code}-{tag}-{seq:03d}"
    plan_with_id = dict(plan)
    plan_with_id["plan_id"] = plan_id
    plan_with_id["dispatched_at"] = dispatched_at
    plan["plan_id"] = plan_id

    queue_now = int(now_ts) if now_ts is not None else int(plan["plan_start"])
    existing = qs.load_queue()
    archived = None
    if existing and existing.get("date") == plan["date"]:
        # 同一业务日：继承在途/已批准任务，只追加新批次，不重新初始化
        overlap = sorted({o.get("dispatch_id") for o in orders}
                         & set((existing.get("orders") or {}).keys()))
        if overlap:
            raise ValueError("执行队列已包含本批订单，禁止重复下发：" + ",".join(overlap[:8]))
        q = ma.append_plan(existing, plan, write=True)
    else:
        archived = qs.archive_current_queue()      # 旧队列归档到 runtime/queues/archive/<日期>/<plan_id>/
        q = ma.init_queue(plan_with_id, now_ts=queue_now)
    used = [r["resource_id"] for r in plan["resources"] if r.get("trip_count", 0) > 0]
    rec = {
        "plan_id": plan_id,
        "dispatched_at": dispatched_at,
        "dispatched_at_str": ma.fmt_ts(dispatched_at),
        "recorded_at": real_now,
        "recorded_at_str": ma.fmt_ts(real_now),
        "date": plan["date"],
        "orders_total": len(orders),
        "assigned_orders": plan["summary"]["assigned_orders"],
        "unassigned_orders": plan["summary"]["unassigned_orders"],
        "trips": plan["summary"]["total_trips"],
        "resources": used,
        "queue_dir": "runtime/queues",
        "queue_path": "runtime/queues/_index.json",
        "archived_previous_to": archived,
    }
    with open(DISPATCH_LOG, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return {
        "dispatched": True, "plan_id": plan_id,
        "dispatched_at_str": rec["dispatched_at_str"],
        "queue_dir": "runtime/queues",
        "queue_files": [f"runtime/queues/{rid}.json" for rid in sorted(q["resources"].keys())],
        "queue_path": "runtime/queues/_index.json",
        "archived_previous_to": archived,
        "queue_orders": len(q["orders"]),
        "dispatch_log": "runtime/dispatch_log.jsonl",
        "assigned_orders": rec["assigned_orders"], "unassigned_orders": rec["unassigned_orders"],
        "trips": rec["trips"], "resources": used,
    }


def run_audit_workflow(store, orders, date_str=None, plan_start_ts=None, resource_ids=None, max_rounds=None,
                       dispatch=True, existing_plan=None, now_ts=None, cfg=None, include_plan=False,
                       resource_state=None):
    """规划（Agent 2）→ 审核（Agent 3）⇄ 修订 → 通过下发任务队列。"""
    cfg = cfg or load_cfg()
    th = cfg["thresholds"]
    if max_rounds is None:
        max_rounds = int(th["max_revision_rounds"])
    orders = list(orders)
    if date_str is None:
        date_str = existing_plan["date"] if existing_plan else ((orders[0].get("arrival_date") if orders else "") or "2026-12-15")
    base_resource_state = resource_state if resource_state is not None else queue_resource_state(date_str)

    revision = {}
    rounds = []
    plan = None
    audit = None
    final_verdict = None
    for rnd in range(1, int(max_rounds) + 1):
        if rnd == 1 and existing_plan is not None:
            plan = existing_plan
        else:
            ps = plan_start_ts if (rnd == 1 and existing_plan is None) else (plan["plan_start"] if plan else plan_start_ts)
            plan = pa.plan_batch(store, orders, date_str=date_str, plan_start_ts=ps,
                                 resource_ids=resource_ids, revision=revision or None,
                                 resource_state=base_resource_state)
        audit = audit_plan(store, orders, plan, cfg)
        rounds.append({
            "round": rnd,
            "revision_used": revision,
            "plan_summary": plan["summary"],
            "verdict": audit["verdict"],
            "issue_count": len(audit["issues"]),
            "issues": [{"rule": i["rule"], "dispatch_id": i.get("dispatch_id"),
                        "resource_id": i.get("resource_id"), "message": i["message"]}
                       for i in audit["issues"]][:20],
        })
        if audit["verdict"] == "PASS":
            final_verdict = "PASS"
            break
        if audit["verdict"] == "ESCALATE":
            final_verdict = "ESCALATE"
            break
        new_rev = merge_revision(revision, audit["revision"])
        if new_rev == revision:
            final_verdict = "ESCALATE"
            audit["verdict"] = "ESCALATE"
            audit["escalation_note"] = "审核退回但没有可执行的修订指令，升级人工"
            break
        if rnd == int(max_rounds):
            final_verdict = "ESCALATE"
            audit["verdict"] = "ESCALATE"
            audit["escalation_note"] = f"达到最大修订轮次 {max_rounds} 仍不通过，升级人工"
            break
        revision = new_rev

    escalated = collect_escalated_orders(orders, plan, audit)
    dispatch_info = None
    if final_verdict == "PASS" and dispatch:
        business_dispatch_at = int(now_ts) if now_ts is not None else int(plan.get("plan_start") or time.time())
        dispatch_info = dispatch_plan(plan, orders, now_ts=business_dispatch_at)
    result = {
        "workflow": "audit_dispatch",
        "verdict": final_verdict,
        "date": date_str,
        "max_rounds": int(max_rounds),
        "rounds": rounds,
        "revision": revision,
        "issues": audit["issues"],
        "escalated_orders": escalated,
        "escalation_note": audit.get("escalation_note"),
        "dispatch": dispatch_info,
    }
    if include_plan:
        result["final_plan"] = plan
    return result


# ---------------------------------------------------------------------------
# 全天多波次滚动调度：W1→W6 逐批 规划→审核→修订→追加下发
# ---------------------------------------------------------------------------
def _wave_key(batch_id):
    try:
        return int(str(batch_id).rsplit("W", 1)[-1])
    except (ValueError, IndexError):
        return 99


def run_day_workflow(store, orders, date_str=None, waves=None, max_rounds=None, dispatch=True,
                     now_ts=None, cfg=None, include_plan=False, triage=True, confirm_l2=False):
    """全天多到港波次滚动调度（含 Agent 1 三级判定的分流）。

    每个到港批次（W1 08:00 / W2 10:00 / W3 13:00 / W4 16:00 / W5 18:00 / W6 19:30）：
      0. Agent 1 判定：只看订单 + 当前时间 + 运力状态/任务队列 → 输出 L1 / L2 / L3
         - L3：不进 Agent 2，直接人工接管（订单登记 unassigned 原因 L3）
         - L1：进 Agent 2 生成路径推荐 → 直接进 Agent 3 审核
         - L2：进 Agent 2 生成路径推荐 → 人工确认（confirm_l2=True 表示模拟人工确认通过并记录；
               False 则留待确认不下发）
      1. 读取累计任务队列 → 每个运力 ready_at（上一批最后回网点时刻）与 assigned_today
      2. Agent 2 本批规划（无人车优先 + 负载均衡，在途运力先送完当前趟回网点）
      3. Agent 3 独立审核；REJECT 带修订指令重排；PASS/仅 A07 → 本批趟次追加进任务队列
      4. 结束时写下发日志；未排入/人工接管订单列入 escalated_orders
    """
    cfg = cfg or load_cfg()
    th = cfg["thresholds"]
    if max_rounds is None:
        max_rounds = int(th["max_revision_rounds"])
    orders = list(orders)
    if not orders:
        raise ValueError("没有符合条件的订单")
    if date_str is None:
        date_str = orders[0].get("arrival_date") or "2026-12-15"

    groups = {}
    for o in orders:
        groups.setdefault(o.get("batch_id") or "UNBATCHED", []).append(o)
    batch_ids = sorted(groups.keys(), key=lambda b: (_wave_key(b), b))
    if waves:
        wanted = [str(w).upper() for w in waves]
        batch_ids = [b for b in batch_ids if any(b == w or b.endswith("-" + w) for w in wanted)]

    q = None
    plan_id = None
    archived = None
    existing = qs.load_queue()
    if existing and existing.get("date") == date_str:
        q = existing
    if dispatch:
        date_code = date_str.replace("-", "")
        seq = 1
        if DISPATCH_LOG.exists():
            with open(DISPATCH_LOG, encoding="utf-8") as f:
                seq = sum(1 for line in f if line.strip()) + 1
        plan_id = f"PLAN-{date_code}-DAY-{seq:03d}"
    last_dispatch_business = None
    dispatched_any = False
    wave_results = []
    active_resources = set()

    for bi in batch_ids:
        worders = groups[bi]
        wave_tag = bi.rsplit("-", 1)[-1] if "-" in bi else bi
        resource_state = None
        if q is not None:
            ready_at, assigned_today = {}, {}
            for rid, r in q["resources"].items():
                assigned_today[rid] = int(r.get("assigned_orders", 0) or 0)
                trips = r.get("trips") or []
                ready_at[rid] = max(int(t["return_at"]) for t in trips) if trips else 0
            resource_state = {"ready_at": ready_at, "assigned_today": assigned_today}

        # ---- 0. Agent 1 判定分流 ----
        l3_orders, l2_orders, l1_orders = [], [], []
        triage_info = None
        if triage:
            lvl_counts = {"L1": 0, "L2": 0, "L3": 0}
            rule_counts = {}
            l3_detail = []
            for o in worders:
                tr = jj.judge_order(store, o)
                lvl_counts[tr["level"]] = lvl_counts.get(tr["level"], 0) + 1
                for rule in tr["rules"]:
                    rule_counts[rule] = rule_counts.get(rule, 0) + 1
                if tr["level"] == "L1":
                    l1_orders.append(o)
                elif tr["level"] == "L2":
                    l2_orders.append(o)
                else:
                    l3_orders.append(o)
                    l3_detail.append({"dispatch_id": o["dispatch_id"], "rules": tr["rules"], "reason": tr["reason"]})
            plan_orders = l1_orders + (l2_orders if confirm_l2 else [])
            triage_info = {
                "triage_orders": len(worders),
                "counts": lvl_counts, "rule_counts": rule_counts,
                "L1_auto": len(l1_orders), "L2_confirm": len(l2_orders), "L3_manual": len(l3_orders),
                "l2_mode": "simulated_confirmed" if confirm_l2 else "pending_confirmation",
                "passed_to_agent2": len(plan_orders),
                "l3_orders": [x["dispatch_id"] for x in l3_detail],
                "l3_sample": l3_detail[:5],
                "pending_confirmation_orders": [] if confirm_l2 else [o["dispatch_id"] for o in l2_orders],
            }
        else:
            plan_orders = worders
        l3_ids = [o["dispatch_id"] for o in l3_orders]
        pending_l2_ids = [] if confirm_l2 else [o["dispatch_id"] for o in l2_orders]

        revision = {}
        rounds = []
        plan = None
        audit = None
        verdict = None
        if plan_orders:
            for rnd in range(1, int(max_rounds) + 1):
                plan = pa.plan_batch(store, plan_orders, date_str=date_str, plan_start_ts=None,
                                     revision=revision or None, resource_state=resource_state)
                audit = audit_plan(store, plan_orders, plan, cfg)
                rounds.append({
                    "round": rnd, "revision_used": revision, "plan_summary": plan["summary"],
                    "verdict": audit["verdict"], "issue_count": len(audit["issues"]),
                    "issues": [{"rule": i["rule"], "dispatch_id": i.get("dispatch_id"),
                                "resource_id": i.get("resource_id"), "message": i["message"]}
                               for i in audit["issues"]][:10],
                })
                if audit["verdict"] == "PASS":
                    verdict = "PASS"
                    break
                if audit["verdict"] == "ESCALATE":
                    errs = [i for i in audit["issues"] if i["severity"] == "error"]
                    if errs and all(i["rule"] == "A07" for i in errs) and plan["summary"]["assigned_orders"] > 0:
                        verdict = "PARTIAL"
                    else:
                        verdict = "ESCALATE"
                    break
                new_rev = merge_revision(revision, audit["revision"])
                if new_rev == revision:
                    verdict = "ESCALATE"
                    audit["escalation_note"] = "审核退回但没有可执行的修订指令，升级人工"
                    break
                if rnd == int(max_rounds):
                    verdict = "ESCALATE"
                    audit["escalation_note"] = f"达到最大修订轮次 {max_rounds} 仍不通过，升级人工"
                    break
                revision = new_rev
        else:
            verdict = "MANUAL"      # 本批全部为 L3 / 待确认，不进入 Agent 2

        wres = {
            "batch_id": bi, "wave": wave_tag, "orders": len(worders), "verdict": verdict,
            "plan_start_str": plan.get("plan_start_str") if plan else None,
            "triage": triage_info,
            "assigned_orders": plan["summary"]["assigned_orders"] if plan else 0,
            "unassigned_orders": plan["summary"]["unassigned_orders"] if plan else 0,
            "late_orders": plan["summary"]["late_orders"] if plan else 0,
            "trips": plan["summary"]["total_trips"] if plan else 0,
            "distance_m": plan["summary"]["total_distance_m"] if plan else 0.0,
            "resources": [r["resource_id"] for r in plan["resources"] if r.get("trip_count", 0) > 0] if plan else [],
            "rounds": rounds,
            "escalated_orders": sorted(set(l3_ids) | (
                set(collect_escalated_orders(plan_orders, plan, audit)) if plan else set())),
            "pending_confirmation_orders": pending_l2_ids,
            "dispatched": False,
        }

        if dispatch and verdict in ("PASS", "PARTIAL") and plan:
            if q is None:
                archived = qs.archive_current_queue()
                plan_with_id = dict(plan)
                plan_with_id["plan_id"] = plan_id
                plan_with_id["dispatched_at"] = int(now_ts) if now_ts is not None else int(plan["plan_start"])
                last_dispatch_business = plan_with_id["dispatched_at"]
                q = ma.init_queue(plan_with_id, now_ts=int(now_ts) if now_ts is not None else int(plan["plan_start"]), write=False)
                wres["plan_id"] = plan_id
                dispatched_any = True
            else:
                plan_id = plan_id or f"PLAN-{date_str.replace('-', '')}-DAY-001"
                ma.append_plan(q, plan, write=False)
                last_dispatch_business = int(now_ts) if now_ts is not None else int(plan["plan_start"])
                dispatched_any = True
            wres["dispatched"] = True
            active_resources.update(r["resource_id"] for r in plan["resources"] if r.get("trip_count", 0) > 0)

        if dispatch and q is not None:
            if l3_orders:
                ma.mark_unassigned(q, l3_orders, "L3 人工接管（Agent 1 判定），不进入 Agent 2", write=False)
            if not confirm_l2 and l2_orders:
                ma.mark_unassigned(q, l2_orders, "L2 待人工确认（Agent 2 路径推荐已生成，暂不下发）", write=False)
            if verdict == "ESCALATE" and plan_orders:
                ma.mark_unassigned(q, plan_orders, "本波次审核升级人工，未自动下发", write=False)
        wave_results.append(wres)

    dispatch_info = None
    if dispatch and q is not None and dispatched_any:
        q["updated_at"] = int(now_ts) if now_ts is not None else int(q.get("now") or 0)
        q["counters"] = ma._counters(q)
        ma.save_queue(q)
        real_now = int(time.time())
        dispatched_at = int(now_ts) if now_ts is not None else int(last_dispatch_business or real_now)
        assigned_total = sum(1 for o in q["orders"].values() if o["status"] != "unassigned")
        unassigned_total = sum(1 for o in q["orders"].values() if o["status"] == "unassigned")
        all_trips = sum(len(r.get("trips") or []) for r in q["resources"].values())
        rec = {
            "plan_id": plan_id, "dispatched_at": dispatched_at, "dispatched_at_str": ma.fmt_ts(dispatched_at),
            "recorded_at": real_now, "recorded_at_str": ma.fmt_ts(real_now),
            "date": date_str, "mode": "day_multi_wave",
            "orders_total": len(orders), "assigned_orders": assigned_total, "unassigned_orders": unassigned_total,
            "trips": all_trips, "resources": sorted(active_resources),
            "waves": [{"wave": w["wave"], "batch_id": w["batch_id"], "orders": w["orders"], "verdict": w["verdict"],
                       "assigned": w["assigned_orders"], "unassigned": w["unassigned_orders"],
                       "trips": w["trips"], "resources": w["resources"],
                       "triage": (w["triage"] or {}).get("counts") if w.get("triage") else None}
                      for w in wave_results],
            "queue_dir": "runtime/queues", "queue_path": "runtime/queues/_index.json",
            "archived_previous_to": archived,
        }
        with open(DISPATCH_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        dispatch_info = {
            "dispatched": True, "plan_id": plan_id, "dispatched_at_str": rec["dispatched_at_str"],
            "queue_dir": "runtime/queues",
            "queue_files": [f"runtime/queues/{rid}.json" for rid in sorted(q["resources"].keys())],
            "queue_path": "runtime/queues/_index.json",
            "archived_previous_to": archived,
            "queue_orders": len(q["orders"]),
            "assigned_orders": assigned_total, "unassigned_orders": unassigned_total,
            "trips": all_trips, "resources": sorted(active_resources),
            "dispatch_log": "runtime/dispatch_log.jsonl",
        }

    all_escalated = sorted({d for w in wave_results for d in w["escalated_orders"]})
    all_pending = sorted({d for w in wave_results for d in w.get("pending_confirmation_orders", [])})
    triage_totals = {"L1": 0, "L2": 0, "L3": 0}
    for w in wave_results:
        if w.get("triage"):
            for k in ("L1", "L2", "L3"):
                triage_totals[k] += w["triage"]["counts"].get(k, 0)
    if all(w["verdict"] in ("PASS", "MANUAL") for w in wave_results):
        overall = "PASS"
    elif any(w["dispatched"] for w in wave_results):
        overall = "PARTIAL"
    else:
        overall = "ESCALATE"
    result = {
        "workflow": "day_audit_dispatch",
        "flow": "Agent1 判定 L1/L2/L3 → L3 人工接管不进 Agent2；L1/L2 交 Agent2 路径规划 → L1 直接 Agent3 审核；L2 人工确认后 Agent3",
        "date": date_str,
        "plan_id": plan_id,
        "verdict": overall,
        "max_rounds": int(max_rounds),
        "agent1_triage": {"totals": triage_totals,
                          "l2_mode": "simulated_confirmed" if confirm_l2 else "pending_confirmation"},
        "waves": wave_results,
        "escalated_orders": all_escalated,
        "escalated_count": len(all_escalated),
        "pending_confirmation_orders": all_pending,
        "dispatch": dispatch_info,
    }
    if include_plan:
        result["last_plan"] = plan
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _select_orders(store, a):
    if a.ids:
        out = []
        for x in a.ids.split(","):
            o = store.order_by_id(x.strip())
            if o is None:
                raise SystemExit(f"未找到订单 {x}")
            out.append(o)
        return out
    orders = store.orders()
    if a.date:
        orders = [o for o in orders if o["arrival_date"] == a.date]
    if a.batch:
        orders = [o for o in orders if o["batch_id"] == a.batch]
    if a.wave:
        bid = f"B{(a.date or '2026-12-15').replace('-', '')}-{a.wave}"
        orders = [o for o in orders if o["batch_id"] == bid]
    if a.limit:
        orders = orders[: a.limit]
    return orders


def main():
    ap = argparse.ArgumentParser(description="审核下发智能体（Agent 3）：复核 Agent 2 方案，退回修订或下发")
    ap.add_argument("--date", default="2026-12-15")
    ap.add_argument("--wave", help="W1–W6")
    ap.add_argument("--batch", help="完整批次号")
    ap.add_argument("--day", action="store_true", help="全天多波次滚动调度 W1→W6（可配 --limit）")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--ids", help="派单ID，逗号分隔")
    ap.add_argument("--at", help="规划起始时刻 HH:MM")
    ap.add_argument("--resources", help="只用指定运力")
    ap.add_argument("--max-rounds", type=int, default=None, help="最大修订轮次（默认读 config/audit_rules.json）")
    ap.add_argument("--plan-file", help="直接审核已有规划 JSON 文件（不合格会退回 Agent 2 修订）")
    ap.add_argument("--audit-only", action="store_true", help="只审核/修订，不下发任务队列")
    ap.add_argument("--hold-l2", action="store_true", help="兼容旧参数：L2 默认即留待人工确认")
    ap.add_argument("--simulate-l2", action="store_true",
                    help="仅演示用：模拟 L2 人工确认通过（不得计入真实人工审批）")
    ap.add_argument("--include-plan", action="store_true", help="输出中包含最终完整方案")
    ap.add_argument("--json", action="store_true", help="stdout 输出完整 JSON")
    a = ap.parse_args()

    store = jj.DataStore()
    existing_plan = None
    if a.plan_file:
        with open(a.plan_file, encoding="utf-8") as f:
            existing_plan = json.load(f)
        if not a.ids:
            # 按方案中出现的订单顺序取原订单
            ids = []
            for r in existing_plan.get("resources", []):
                for tr in r.get("trips", []):
                    for st in tr.get("stops", []):
                        ids.extend(o["dispatch_id"] for o in st.get("orders", []))
            ids.extend(u["dispatch_id"] for u in existing_plan.get("unassigned", []))
            orders = [store.order_by_id(x) for x in ids if store.order_by_id(x)]
            date_str = existing_plan.get("date", a.date)
        else:
            orders = _select_orders(store, a)
            date_str = existing_plan.get("date", a.date)
    else:
        orders = _select_orders(store, a)
        if not orders:
            raise SystemExit("没有符合条件的订单")
        date_str = orders[0].get("arrival_date") or a.date

    res_ids = [x.strip() for x in a.resources.split(",")] if a.resources else None
    plan_start = pa.ts_on(date_str, a.at) if a.at else None
    if a.day and not a.wave and not a.plan_file:
        out = run_day_workflow(store, orders, date_str=date_str, max_rounds=a.max_rounds,
                               dispatch=not a.audit_only, include_plan=a.include_plan,
                               confirm_l2=a.simulate_l2)
        if a.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            brief = {k: out[k] for k in ("workflow", "date", "plan_id", "verdict", "max_rounds",
                                         "escalated_count", "dispatch")}
            brief["agent1_triage"] = out["agent1_triage"]
            brief["waves"] = [
                {"wave": w["wave"], "batch_id": w["batch_id"], "plan_start": w["plan_start_str"],
                 "orders": w["orders"], "verdict": w["verdict"],
                 "agent1": (w["triage"] or {}).get("counts") if w.get("triage") else None,
                 "assigned": w["assigned_orders"], "unassigned": w["unassigned_orders"],
                 "late": w["late_orders"], "trips": w["trips"],
                 "resources": w["resources"], "rounds": [(r["round"], r["verdict"], r["issue_count"]) for r in w["rounds"]]}
                for w in out["waves"]
            ]
            print(json.dumps(brief, ensure_ascii=False, indent=2))
        return
    out = run_audit_workflow(store, orders, date_str=date_str, plan_start_ts=plan_start, resource_ids=res_ids,
                             max_rounds=a.max_rounds, dispatch=not a.audit_only, existing_plan=existing_plan,
                             include_plan=a.include_plan)
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        brief = {k: out[k] for k in ("workflow", "verdict", "date", "max_rounds", "escalation_note",
                                     "escalated_orders", "dispatch", "revision")}
        brief["rounds"] = [
            {"round": r["round"], "verdict": r["verdict"], "issue_count": r["issue_count"],
             "assigned": r["plan_summary"]["assigned_orders"], "unassigned": r["plan_summary"]["unassigned_orders"],
             "late_orders": r["plan_summary"]["late_orders"],
             "issues_sample": r["issues"][:5]}
            for r in out["rounds"]
        ]
        print(json.dumps(brief, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
