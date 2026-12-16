# -*- coding: utf-8 -*-
"""实时位置日志器：按配送员/无人车的任务队列（runtime/queues/）计算当前位置，
每 5 秒写入一行快照到 runtime/positions/position_log.jsonl（JSONL，按 ts 递增）。

- 真实/演示运行：`python agents/position_logger.py run --interval 5`（每 5 秒真实时间写一条）
- 模拟加速：`python agents/position_logger.py simulate --start 08:00 --end 20:00 --interval 5`
  （不等待真实时间，一口气把全天 5 秒粒度的位置算完写完）
- 查询最新位置：`python agents/position_logger.py latest [--at HH:MM] [--resource C02]`
- 查询某时刻位置：`python agents/position_logger.py query --resource C02 --at "10:00"`

Agent 1（接管判定）通过 agents/positions.py 的 query_log_position / start_candidates
优先读取本日志中的最新位置作为路径规划与 ETA 计算起点（按 mtime 缓存索引）。
"""
import argparse
import bisect
import json
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "agents") not in sys.path:
    sys.path.insert(0, str(ROOT / "agents"))
sys.path.insert(0, str(ROOT / "agents" / "takeover_judge"))
import judge_agent as jj  # noqa: E402
import positions as pos_mod  # noqa: E402
import queue_store as qs  # noqa: E402

LOG_PATH = pos_mod.POSITION_LOG_PATH
QUEUE_PATH = qs.QUEUES_DIR
STATION_NODE = pos_mod.STATION_NODE


def load_queue(path=None):
    """读取队列目录（默认 runtime/queues/）；path 可传目录、_index.json 或旧版单文件。"""
    if path:
        p = Path(path)
        if p.is_dir():
            q = qs.load_queue(p)
        elif p.exists():
            if p.name == "_index.json":
                q = qs.load_queue(p.parent)
            else:
                with open(p, encoding="utf-8") as f:
                    q = json.load(f)
        else:
            q = None
    else:
        q = qs.load_queue()
    if not q:
        raise SystemExit(f"任务队列不存在：{QUEUE_PATH}，请先运行 Agent 3 下发（audit_agent.py）")
    return q


def _derive_status(r, ts):
    """按趟次判定状态：waiting=在网点待命(开班前/两波之间)，delivering=某趟执行中，done=全天结束回网点。"""
    trips = sorted(r.get("trips") or [], key=lambda t: int(t["depart_at"]))
    if not trips:
        return "idle"
    delay_sec = int(r.get("delay_minutes", 0)) * 60
    for t in trips:
        d, ret = int(t["depart_at"]) + delay_sec, int(t["return_at"]) + delay_sec
        if ts < d:
            return "waiting"
        if ts < ret:
            return "delivering"
    return "done"


def snapshot_at(store, q, ts, segs_cache=None):
    """计算 q 中所有运力在 ts 时刻的位置快照。"""
    ts = int(ts)
    segs_cache = segs_cache if segs_cache is not None else {}
    positions = {}
    for rid, r in q.get("resources", {}).items():
        segs = segs_cache.get(rid)
        if segs is None:
            segs = pos_mod.build_segments(store, r)
            segs_cache[rid] = segs
        delay_sec = int(r.get("delay_minutes", 0)) * 60
        pos = pos_mod.position_at(store, r, ts - delay_sec, segs)
        positions[rid] = {
            "x": pos["x"], "y": pos["y"], "node_id": pos["node_id"], "on_edge": pos["on_edge"],
            "on_point": pos.get("on_point"), "heading_to": pos.get("heading_to"),
            "phase": pos["phase"], "trip_no": pos.get("trip_no"),
            "status": _derive_status(r, ts), "source": "simulated",
        }
    return {"ts": ts, "ts_str": pos_mod.fmt_ts(ts), "plan_id": q.get("plan_id"), "positions": positions}


def _write_line(f, snap):
    f.write(json.dumps(snap, ensure_ascii=False, separators=(",", ":")) + "\n")


def simulate_log(store, q, start_ts, end_ts, interval=5, write=True, clear=True, path=None):
    """模拟加速：从 start_ts 到 end_ts 每 interval 秒算一条快照写入位置日志。"""
    path = Path(path) if path is not None else LOG_PATH
    start_ts, end_ts, interval = int(start_ts), int(end_ts), max(1, int(interval))
    segs_cache = {}
    count = 0
    if write:
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "w" if clear else "a", encoding="utf-8")
    else:
        f = None
    try:
        t = start_ts
        while t <= end_ts:
            snap = snapshot_at(store, q, t, segs_cache)
            if f is not None:
                _write_line(f, snap)
            count += 1
            t += interval
    finally:
        if f is not None:
            f.close()
    if write:
        pos_mod.update_live_positions(store, q, end_ts, write=True, tracks=False)
    return {"wrote": count, "path": str(path), "start_ts": start_ts, "end_ts": end_ts,
            "interval_seconds": interval, "size_bytes": path.stat().st_size if write and path.exists() else 0}


def run_realtime(store, q, start_ts, interval=5, loops=None, sleep=True, path=None):
    """实时模式：每 interval 秒（真实时间）写一条当前位置；默认跑到所有任务完成。"""
    path = Path(path) if path is not None else LOG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    segs_cache = {}
    last_return = max((int(tr["return_at"]) + int(r.get("delay_minutes", 0)) * 60
                       for r in q.get("resources", {}).values() for tr in (r.get("trips") or [])),
                      default=start_ts)
    t = int(start_ts)
    # 保持日志 ts 严格递增：若日志已有更晚记录，则从最后一条之后继续写
    existing = pos_mod.load_position_log()
    if existing["ts"] and t <= existing["ts"][-1]:
        t = int(existing["ts"][-1]) + interval
    n = 0
    with open(path, "a", encoding="utf-8") as f:
        while True:
            snap = snapshot_at(store, q, t, segs_cache)
            _write_line(f, snap)
            f.flush()
            pos_mod.update_live_positions(store, q, t, write=True, tracks=False)
            n += 1
            if loops is not None and n >= int(loops):
                break
            if loops is None and t >= last_return:
                break
            if sleep:
                time.sleep(interval)
            t += interval
    return {"wrote": n, "path": str(path), "last_ts": t, "last_ts_str": pos_mod.fmt_ts(t),
            "interval_seconds": interval, "mode": "realtime" if sleep else "fast"}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _ts_on(date_str, hm):
    y, m, d = map(int, date_str.split("-"))
    hh, mm = map(int, hm.split(":"))
    return int(datetime(y, m, d, hh, mm, tzinfo=pos_mod.TZ_SH).timestamp())


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="位置日志器：每 5 秒按任务队列计算并写入当前位置")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_sim = sub.add_parser("simulate", help="模拟加速：按间隔一口气算完一段时间的位置日志")
    p_sim.add_argument("--start", default="08:00", help="开始时刻 HH:MM（队列日期，默认 08:00）")
    p_sim.add_argument("--end", default="20:00", help="结束时刻 HH:MM（默认 20:00）")
    p_sim.add_argument("--interval", type=int, default=5, help="写日志间隔秒数（默认 5）")
    p_sim.add_argument("--queue", help="任务队列文件路径（默认 runtime/queues/）")
    p_sim.add_argument("--no-write", action="store_true", help="只计算不写文件（测速用）")

    p_run = sub.add_parser("run", help="实时模式：每 interval 秒写一条，默认到所有任务完成")
    p_run.add_argument("--interval", type=int, default=5)
    p_run.add_argument("--loops", type=int, default=None, help="只写 N 条后退出（测试用）")
    p_run.add_argument("--no-sleep", action="store_true", help="不等待真实时间（测试用）")
    p_run.add_argument("--start", help="起始时刻 HH:MM（默认队列当前时刻）")
    p_run.add_argument("--queue", help="任务队列文件路径")

    p_latest = sub.add_parser("latest", help="查询最新位置（位置日志中 ts<=查询时刻的最后一条）")
    p_latest.add_argument("--at", help="查询时刻 HH:MM；省略取日志最后一条")
    p_latest.add_argument("--resource", help="只看某个运力，如 C02")

    p_q = sub.add_parser("query", help="查询某运力在某时刻的位置（走 Agent 1 同样的查询函数）")
    p_q.add_argument("--resource", required=True)
    p_q.add_argument("--at", help="时刻 HH:MM；省略取最新")
    p_q.add_argument("--ts", type=int, help="Unix 时间戳（优先于 --at）")

    a = ap.parse_args()
    store = jj.DataStore()

    if a.cmd == "simulate":
        q = load_queue(a.queue)
        date_str = q["date"]
        out = simulate_log(store, q, _ts_on(date_str, a.start), _ts_on(date_str, a.end),
                           interval=a.interval, write=not a.no_write)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    if a.cmd == "run":
        q = load_queue(a.queue)
        start = _ts_on(q["date"], a.start) if a.start else int(q.get("now") or q.get("plan_start"))
        out = run_realtime(store, q, start, interval=a.interval, loops=a.loops, sleep=not a.no_sleep)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    if a.cmd == "latest":
        log = pos_mod.load_position_log()
        if not log["ts"]:
            raise SystemExit(f"位置日志为空或不存在：{LOG_PATH}，请先运行 simulate 或 run")
        ts = int(log["ts"][-1])
        if a.at:
            log_q = load_queue()
            ts = _ts_on(log_q["date"], a.at)
        idx = max(0, bisect.bisect_right(log["ts"], ts) - 1)
        row = log["rows"][idx]
        items = row["positions"]
        if a.resource:
            items = {k: v for k, v in items.items() if k == a.resource}
        print(json.dumps({"queried_at_ts": ts, "log_ts": row["ts"], "log_ts_str": row["ts_str"],
                          "plan_id": row.get("plan_id"), "positions": items}, ensure_ascii=False, indent=2))
        return

    if a.cmd == "query":
        if a.ts is not None:
            ts = int(a.ts)
        elif a.at:
            ts = _ts_on(load_queue()["date"], a.at)
        else:
            log = pos_mod.load_position_log()
            if not log["ts"]:
                raise SystemExit("位置日志为空")
            ts = int(log["ts"][-1])
        pos = pos_mod.query_log_position(a.resource, ts)
        if pos is None:
            raise SystemExit(f"位置日志中 {pos_mod.fmt_ts(ts)} 前后 {pos_mod.POSITION_LOG_TOLERANCE_SECONDS} 秒内没有 {a.resource} 的位置记录")
        cands = pos_mod.candidates_from_position(store, pos, store.couriers[0]["routing_mode"] if store.couriers else "human_ebike")
        print(json.dumps({"queried_at": pos_mod.fmt_ts(ts), "position": pos, "start_candidates": cands},
                         ensure_ascii=False, indent=2))
        return


if __name__ == "__main__":
    main()
