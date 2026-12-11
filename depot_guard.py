#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自建仓发布闸门

在 build_depot.py 之后运行，保证每天电视端拿到的仓不少于目标条数：

1. 补足
   本次收录不足目标条数时，从上一版仓里挑本次没收录的站点，重新探一次活，
   活的补进来。补不进来才认输。

2. 缩水保护
   补足后仍低于目标（或低于上一版实际条数）就整版回滚成上一个提交的版本，
   只把原因写进状态文件，成品仓不动。

3. 上游台账
   把每个上游仓这一轮的站点数、失败原因记进 upstream_health.json，
   连续失败自动降级成"不稳"/"待替换"，只标记，不自动删除。

用法：python depot_guard.py --dist dist --upstreams upstreams.csv --target 20
"""
import argparse
import csv
import json
import os
import subprocess
import sys
import time
from urllib.parse import urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from build_depot import http_get

TARGET = 20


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


def api_key(api):
    u = urlparse(api or "")
    if not u.hostname:
        return ("raw", api)
    return (u.hostname.lower(), u.path.rstrip("/").lower())


def probe_alive(sites, timeout, workers):
    """并发探一遍站点列表，返回还能取到片单的，按延迟从低到高。"""
    from concurrent.futures import ThreadPoolExecutor

    def one(s):
        api = (s.get("api") or "").strip()
        if not api.startswith("http"):
            return None
        sep = "&" if "?" in api else "?"
        code, body, ms = http_get(api + sep + "ac=videolist&pg=1", timeout,
                                  retries=0)
        if code != 200 or not body:
            return None
        try:
            d = json.loads(body)
        except Exception:
            return None
        lst = d.get("list") if isinstance(d, dict) else None
        if not isinstance(lst, list) or not lst:
            return None
        return {"site": s, "ms": ms, "items": len(lst)}

    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = [r for r in ex.map(one, sites) if r]
    res.sort(key=lambda r: (r["ms"], -r["items"]))
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", default="dist")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--upstreams", default="upstreams.csv")
    ap.add_argument("--health", default="upstream_health.json")
    ap.add_argument("--target", type=int, default=TARGET)
    ap.add_argument("--timeout", type=int, default=6)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--max-protect-days", type=int, default=3)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()

    status_path = os.path.join(args.dist, "depot_status.json")
    depot_path = os.path.join(args.dist, "depot.json")
    now = time.strftime("%Y-%m-%d %H:%M:%S")

    cur = load_json(status_path) or {}
    cur_items = cur.get("items") or []

    prev_txt = git_show(status_path.replace(os.sep, "/"), args.repo)
    prev = {}
    if prev_txt:
        try:
            prev = json.loads(prev_txt)
        except Exception:
            prev = {}
    prev_picked = int(prev.get("picked") or 0)

    prev_depot_txt = git_show(depot_path.replace(os.sep, "/"), args.repo)
    prev_sites = []
    if prev_depot_txt:
        try:
            prev_sites = (json.loads(prev_depot_txt) or {}).get("sites") or []
        except Exception:
            prev_sites = []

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
    for u in tops:
        rep = reports[u]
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
    print("上游台账：正常 %d / 不稳 %d / 待替换 %d" %
          (health["summary"]["healthy"], health["summary"]["unstable"],
           health["summary"]["dead"]), flush=True)
    for u, rec in hs.items():
        if rec.get("status") in ("不稳", "待替换"):
            print("  %-14s 连续失败 %d 次  %s" %
                  (rec.get("name") or u[:14], rec.get("fail_streak"),
                   rec.get("last_fail_reason") or ""), flush=True)

    # ---- 补足到目标条数 ----
    cur_depot = load_json(depot_path) or {}
    cur_sites = cur_depot.get("sites") or []
    cur_picked = len(cur_sites) if cur_sites else int(cur.get("picked") or 0)
    target = max(args.target, 1)
    if cur_picked < target and prev_sites:
        have = set(api_key(s.get("api")) for s in cur_sites)
        cand = [s for s in prev_sites if api_key(s.get("api")) not in have]
        print("本次 %d 条，距目标 %d 还差 %d；从上版 %d 个站点里挑 %d 个复查" %
              (cur_picked, target, target - cur_picked, len(prev_sites),
               len(cand)), flush=True)
        alive = probe_alive(cand, args.timeout, args.workers)
        alive = alive[:target - cur_picked]
        if alive:
            cur_sites = cur_sites + [a["site"] for a in alive]
            cur_depot["sites"] = cur_sites
            dump_json(depot_path, cur_depot)
            for a in alive:
                cur_items.append({"name": a["site"].get("name"),
                                  "api": a["site"].get("api"),
                                  "upstream": "上一版补足",
                                  "ok": True, "playable": False,
                                  "ms": a["ms"], "items": a["items"], "k4": 0})
            cur["items"] = cur_items
            cur["picked"] = len(cur_sites)
            cur["topped_up"] = [a["site"].get("name") for a in alive]
            cur_picked = len(cur_sites)
            print("  补进 %d 个：%s" % (len(alive), "、".join(cur["topped_up"])),
                  flush=True)
        else:
            print("  上一版里也没有还能取到片单的站点", flush=True)
    cur["target"] = target
    dump_json(status_path, cur)

    # ---- 缩水保护 ----
    floor = target if prev_picked <= 0 else min(target, prev_picked)
    protect_days = int(prev.get("protected_days") or 0) + 1 if prev.get("protected") else 0
    if args.force or cur_picked >= floor:
        print("本次 %d 条（目标 %d，门槛 %d），正常发布" %
              (cur_picked, target, floor), flush=True)
        cur["protected"] = False
        cur["protected_days"] = 0
        dump_json(status_path, cur)
        return 0
    # 连续几天凑不满就不硬撑，按实际条数发布，避免仓长期停在旧版本上
    if protect_days >= args.max_protect_days:
        print("已连续 %d 天凑不满，放弃回滚，按本次 %d 条发布" %
              (protect_days, cur_picked), flush=True)
        cur.update({"protected": False, "protected_days": 0,
                    "force_published": True, "picked": cur_picked})
        dump_json(status_path, cur)
        return 0

    reason = ("本次只能凑到 %d 条，低于门槛 %d（目标 %d 与上一版 %d 取小），"
              "整版回滚上一版仓" % (cur_picked, floor, target, prev_picked))
    if prev_depot_txt is not None:
        with open(depot_path, "w", encoding="utf-8") as f:
            f.write(prev_depot_txt)
        print("缩水保护触发：" + reason, flush=True)
    else:
        reason += "；但读不到上一版 depot.json，成品仓保持本次结果"
        print("缩水保护读到异常（无上一版 depot.json）：" + reason, flush=True)

    kept = load_json(depot_path) or {}
    cur.update({"protected": prev_depot_txt is not None,
                "protected_days": protect_days,
                "protected_reason": reason,
                "prev_picked": prev_picked, "would_pick": cur_picked,
                "picked": len(kept.get("sites") or []),
                "items": prev.get("items") or [],
                "today_items": cur_items})
    dump_json(status_path, cur)
    return 0


if __name__ == "__main__":
    sys.exit(main())
