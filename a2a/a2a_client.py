# -*- coding: utf-8 -*-
"""SFAgent A2A 客户端（纯标准库）。

用法：
    python a2a/a2a_client.py --url http://127.0.0.1:8765 --card
    python a2a/a2a_client.py --url http://127.0.0.1:8765 --skill takeover-judge --text SF2600001
    python a2a/a2a_client.py --url http://127.0.0.1:8765 --skill audit-dispatch --args '{"date":"2026-12-15","wave":"W1"}'
    python a2a/a2a_client.py --url http://127.0.0.1:8765 --skill fleet-monitor --args '{"action":"status"}'
    python a2a/a2a_client.py --url http://127.0.0.1:8765 --task task-xxxxxxxx   # 查询任务
"""
import argparse
import json
import sys
import urllib.error
import urllib.request
import uuid


def _post(url, payload, timeout=300):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json; charset=utf-8"},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_card(base):
    with urllib.request.urlopen(base.rstrip("/") + "/.well-known/agent-card.json", timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def send_message(base, skill=None, text=None, args=None, message_id=None):
    parts = []
    if args is not None:
        parts.append({"kind": "text", "text": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)})
    elif text is not None:
        parts.append({"kind": "text", "text": text})
    message = {
        "role": "user", "messageId": message_id or f"msg-{uuid.uuid4().hex[:12]}", "kind": "message",
        "parts": parts, "metadata": {"skillId": skill} if skill else {},
    }
    return _post(base.rstrip("/") + "/", {
        "jsonrpc": "2.0", "id": f"req-{uuid.uuid4().hex[:8]}", "method": "message/send",
        "params": {"message": message},
    })


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="SFAgent A2A 客户端")
    ap.add_argument("--url", default="http://127.0.0.1:8765")
    ap.add_argument("--card", action="store_true", help="只获取 Agent Card")
    ap.add_argument("--skill", help="技能ID：takeover-judge / delivery-plan / audit-dispatch / fleet-monitor / dispatch-pipeline")
    ap.add_argument("--text", help="纯文本消息（如派单ID）")
    ap.add_argument("--args", help="JSON 参数对象字符串")
    ap.add_argument("--task", help="查询任务 ID（tasks/get）")
    ap.add_argument("--raw", action="store_true", help="输出原始 JSON-RPC 响应")
    a = ap.parse_args()

    if a.card:
        print(json.dumps(get_card(a.url), ensure_ascii=False, indent=2))
        return
    if a.task:
        resp = _post(a.url.rstrip("/") + "/", {"jsonrpc": "2.0", "id": "req-get", "method": "tasks/get",
                                               "params": {"id": a.task}})
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        return
    if not a.skill and not a.text and not a.args:
        raise SystemExit("需要 --skill/--text/--args/--card/--task 之一")
    args = json.loads(a.args) if a.args else None
    resp = send_message(a.url, skill=a.skill, text=a.text, args=args)
    if a.raw or "error" in resp:
        print(json.dumps(resp, ensure_ascii=False, indent=2))
        if "error" in resp:
            sys.exit(1)
        return
    task = resp["result"]
    status = task.get("status", {})
    out = {"task_id": task.get("id"), "context_id": task.get("contextId"),
           "state": status.get("state"), "skill": (task.get("metadata") or {}).get("skillId")}
    for art in task.get("artifacts", []):
        txt = art["parts"][0]["text"]
        try:
            out["result"] = json.loads(txt)
        except ValueError:
            out["result"] = txt
    if status.get("state") == "failed":
        out["error"] = (status.get("message") or {}).get("parts", [{}])[0].get("text")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    if status.get("state") == "failed":
        sys.exit(1)


if __name__ == "__main__":
    main()
