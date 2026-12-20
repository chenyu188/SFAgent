# -*- coding: utf-8 -*-
"""任务队列目录存储：每个配送员 / 无人车一个队列文件（runtime/queues/<资源ID>.json）。

目录结构：
    runtime/queues/
      _index.json          # 元数据 + 全局订单/告警/事件/计数 + 资源文件索引
      C01.json ... V02.json # 每个运力自己的任务队列（趟次/停靠点/订单/执行状态）
      archive/<日期>/<plan_id>/  # 重排或次日时的历史队列归档

对外仍提供与旧版单文件 task_queue.json 兼容的聚合字典：
    {"plan_id","date","now","state","resources":{rid:{...}}, "orders", "alerts", "events", "counters", ...}
"""
import json
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNTIME_DIR = ROOT / "runtime"
QUEUES_DIR = RUNTIME_DIR / "queues"
INDEX_PATH = QUEUES_DIR / "_index.json"
ARCHIVE_DIR = QUEUES_DIR / "archive"
LEGACY_QUEUE_PATH = RUNTIME_DIR / "task_queue.json"

INDEX_META_KEYS = ("queue_version", "plan_id", "date", "timezone", "created_at", "updated_at",
                   "now", "state", "orders", "alerts", "alert_keys", "events", "counters")
RESOURCE_KEYS = ("resource_id", "resource_type", "name", "routing_mode", "home_node",
                 "op_start", "op_end", "status", "current_node", "current_trip", "current_point",
                 "delay_minutes", "delay_from", "assigned_orders", "trips")


def queue_file(rid):
    return QUEUES_DIR / f"{rid}.json"


def _read_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def queue_mtime():
    """索引文件 mtime（缓存失效依据；每次 save_queue 都会重写索引）。"""
    try:
        return INDEX_PATH.stat().st_mtime_ns
    except OSError:
        return None


def load_queue(queue_dir=None):
    """读取队列目录，返回聚合队列字典；目录不存在返回 None。"""
    qdir = Path(queue_dir) if queue_dir else QUEUES_DIR
    index_path = qdir / "_index.json"
    index = _read_json(index_path)
    if not isinstance(index, dict):
        # 兼容旧的单文件队列
        legacy = _read_json(LEGACY_QUEUE_PATH) if queue_dir is None else None
        return legacy if isinstance(legacy, dict) else None
    q = {k: index.get(k) for k in INDEX_META_KEYS}
    q["queue_dir"] = str(qdir.relative_to(ROOT)) if qdir.is_relative_to(ROOT) else str(qdir)
    resources = {}
    refs = index.get("resources") or {}
    for rid, fname in refs.items():
        body = _read_json(qdir / fname)
        if isinstance(body, dict):
            resources[rid] = body
    q["resources"] = resources
    q.setdefault("orders", {})
    q.setdefault("alerts", [])
    q.setdefault("alert_keys", [])
    q.setdefault("events", [])
    q.setdefault("counters", {})
    return q


def save_queue(q, queue_dir=None):
    """写队列目录：每个运力一个 <rid>.json + _index.json（不含运力正文）。"""
    qdir = Path(queue_dir) if queue_dir else QUEUES_DIR
    qdir.mkdir(parents=True, exist_ok=True)
    refs = {}
    for rid, r in (q.get("resources") or {}).items():
        body = {k: r.get(k) for k in RESOURCE_KEYS}
        body.update({"resource_id": rid, "updated_at": q.get("updated_at"), "plan_id": q.get("plan_id"),
                     "date": q.get("date")})
        fname = f"{rid}.json"
        with open(qdir / fname, "w", encoding="utf-8") as f:
            json.dump(body, f, ensure_ascii=False, indent=1)
        refs[rid] = fname
    index = {k: q.get(k) for k in INDEX_META_KEYS if k != "queue_version"}
    index["queue_version"] = 2
    index["resources"] = refs
    with open(qdir / "_index.json", "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=1)
    return str(qdir)


def archive_current_queue():
    """把当前队列目录中的队列文件归档到 archive/<date>/<plan_id>/，返回归档相对路径或 None。"""
    index = _read_json(INDEX_PATH)
    if not isinstance(index, dict):
        return None
    date_str = index.get("date") or "unknown"
    plan_id = index.get("plan_id") or "current"
    dest = ARCHIVE_DIR / str(date_str) / str(plan_id)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True, exist_ok=True)
    for p in QUEUES_DIR.glob("*.json"):
        shutil.move(str(p), str(dest / p.name))
    return str(dest.relative_to(ROOT))
