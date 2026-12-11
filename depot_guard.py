#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自建仓发布闸门

在 build_depot.py 之后运行，做两件事：

1. 缩水保护
   拿本次收录数和上一个提交里的收录数比，明显变少就不发布：
   成品仓 dist/depot.json 回滚成上一个提交的版本，只把保护原因写进状态文件。

2. 上游台账
   把每个上游仓这一轮的站点数、失败原因记进 upstream_health.json，
   连续失败自动降级成"不稳"/"待替换"，只标记，不自动删除。

用法：python depot_guard.py --dist dist --upstreams upstreams.csv
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import time


def sh(args, cwd):
    try:
        p = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                           timeout=30)
        if p.returncode != 0:
            return None
        return p.stdout
    except Exception:
        return None


def git_show(path, cwd):
    return sh(["git", "show", "HEAD:%s" % path], cwd)


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def dump_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", default="dist")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--upstreams", default="upstreams.csv")
    ap.add_argument("--health", default="upstream_health.json")
    ap.add_argument("--min-sites", type=int, default=10)
    ap.add_argument("--min-ratio", type=float, default=0.7)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    status_path = os.path.join(args.dist, "depot_status.json")
    depot_path = os.path.join(args.dist, "depot.json")
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    cur = load_json(status_path) or {}
    cur_picked = int(cur.get("picked") or 0)
    cur_items = cur.get("items") or []

    prev_txt = git_show(status_path.replace(os.sep, "/"), args.repo)
    prev = {}
    if prev_txt:
        try:
            prev = json.loads(prev_txt)
        except Exception:
            prev = {}
    prev_picked = int(prev.get("picked") or 0)
    prev_items = prev.get("items") or []

    # ---- 上游台账 ----
    tops = {}
    if os.path.exists(args.upstreams):
        with open(args.upstreams, encoding="utf-8-sig", errors="replace",
                  newline="") as f:
            for row in csv.DictReader(f):
                u = (row.get("url") or "").strip()
                if u:
                    tops[u] = (row.get("name") or "").strip()
    health = load_json(args.health) or {}
    hs = health.get("upstreams")
    if not isinstance(hs, dict):
        hs = {}
    # build_depot 拉取失败时会把报告写成非列表结构，这里只收字典项，
    # 拉取失败的仓根本不会出现在报告里，统一补一条 sites=0 的失败记录
    reports = {}
    for rep in (cur.get("upstreams") or []):
        if isinstance(rep, dict) and rep.get("url") in tops:
            reports[rep["url"]] = rep
    for u, nm in tops.items():
        reports.setdefault(u, {"name": nm, "url": u, "sites": 0,
                               "reason": "no_report"})
    cleaned = []
    seen_urls = set()
    for u in tops:
        rep = reports[u]
        seen_urls.add(u)
        rec = hs.get(u) or {"first_seen": now, "runs": 0, "ok_runs": 0,
                            "fail_streak": 0}
        rec["name"] = tops[u] or rec.get("name", "")
        rec["runs"] = int(rec.get("runs", 0)) + 1
        rec["last_checked_at"] = now
        sites = int(rep.get("sites") or 0)
        if sites > 0:
            rec["ok_runs"] = int(rec.get("ok_runs", 0)) + 1
            rec["fail_streak"] = 0
            rec["last_ok_at"] = now
            rec["last_sites"] = sites
            rec.pop("last_fail_reason", None)
        else:
            rec["fail_streak"] = int(rec.get("fail_streak", 0)) + 1
            rec["last_fail_reason"] = str(rep.get("reason"))
        fs = int(rec.get("fail_streak", 0))
        rec["status"] = "待替换" if fs >= 7 else ("不稳" if fs >= 3 else "正常")
        hs[u] = rec
        cleaned.append({"name": rec.get("name"), "url": u, "sites": sites,
                        "reason": rep.get("reason")})
    cur["upstreams"] = cleaned
    health["upstreams"] = hs
    health["updated_at"] = now
    health["summary"] = {
        "total": len(hs),
        "healthy": sum(1 for v in hs.values() if v.get("status") == "正常"),
        "unstable": sum(1 for v in hs.values() if v.get("status") == "不稳"),
        "dead": sum(1 for v in hs.values() if v.get("status") == "待替换"),
    }
    dump_json(args.health, health)
    dump_json(status_path, cur)
    print("上游台账：正常 %d / 不稳 %d / 待替换 %d（本次检查到 %d 个）" %
          (health["summary"]["healthy"], health["summary"]["unstable"],
           health["summary"]["dead"], len(seen_urls)), flush=True)
    for u, rec in hs.items():
        if rec.get("status") in ("不稳", "待替换"):
            print("  %-14s 连续失败 %d 次  %s" %
                  (rec.get("name") or u[:14], rec.get("fail_streak"),
                   rec.get("last_fail_reason") or ""), flush=True)

    # ---- 缩水保护 ----
    floor = max(args.min_sites, int(prev_picked * args.min_ratio))
    if args.force or prev_picked <= 0 or cur_picked >= floor:
        print("本次收录 %d 个，门槛 %d，正常发布" % (cur_picked, floor), flush=True)
        return 0

    reason = ("本次只能收录 %d 个，低于门槛 %d（上一版 %d 个的 %.0f%% 与下限 %d 个取大），"
              "已回滚为上一版仓" % (cur_picked, floor, prev_picked,
                                  args.min_ratio * 100, args.min_sites))
    prev_depot = git_show(depot_path.replace(os.sep, "/"), args.repo)
    if prev_depot is not None:
        with open(depot_path, "w", encoding="utf-8") as f:
            f.write(prev_depot)
        print("缩水保护触发：" + reason, flush=True)
    else:
        reason += "；但读不到上一版 depot.json，成品仓保持本次结果"
        print("缩水保护读到异常（无上一版 depot.json）：" + reason, flush=True)

    cur.update({"protected": bool(prev_depot is not None),
                "protected_reason": reason,
                "prev_picked": prev_picked, "would_pick": cur_picked,
                "picked": prev_picked, "items": prev_items,
                "today_items": cur_items})
    dump_json(status_path, cur)
    return 0


if __name__ == "__main__":
    sys.exit(main())
