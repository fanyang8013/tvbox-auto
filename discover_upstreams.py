#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
上游仓发现器

从已有多仓配置的 urls 字段里，把别人引用的仓地址全部挖出来，逐个探测，
有用的写进 upstream_candidates.csv，等人复核后合并进 upstreams.csv。

只认 URL 形态的仓地址（能拉到 sites 或 urls），不抓网页、不猜地址。

用法：python discover_upstreams.py --upstreams upstreams.csv --out upstream_candidates.csv
"""
import argparse
import csv
import json
import os
import sys
import time
from urllib.parse import urlparse

from build_depot import http_get, parse_cfg, norm_url

MAX_URLS = 260
SKIP_HOSTS = ("cdn.jsdelivr.net", "raw.githubusercontent.com/qist",
              "purge.jsdelivr.net")


def load_known(path):
    known = set()
    if not os.path.exists(path):
        return known
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        for row in csv.DictReader(f):
            u = (row.get("url") or "").strip()
            if u:
                known.add(u)
    return known


def read_seeds(path):
    out = []
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        for row in csv.DictReader(f):
            u = (row.get("url") or "").strip()
            if u and u.startswith("http"):
                out.append((row.get("name") or u, u))
    return out


def probe(url, timeout):
    """返回 (sites_direct, urls_count, reason)。"""
    code, body, ms = http_get(url, timeout, retries=1)
    if code is None or code >= 400 or not body.strip():
        return 0, 0, str(code or body)
    obj, ok = parse_cfg(body)
    if not ok or not isinstance(obj, dict):
        return 0, 0, "non_json"
    sites = obj.get("sites") or obj.get("site") or []
    urls = obj.get("urls") or []
    ns = len(sites) if isinstance(sites, list) else 0
    nu = len(urls) if isinstance(urls, list) else 0
    return ns, nu, "ok"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstreams", default="upstreams.csv")
    ap.add_argument("--out", default="upstream_candidates.csv")
    ap.add_argument("--timeout", type=int, default=8)
    ap.add_argument("--depth", type=int, default=2)
    args = ap.parse_args()

    known = load_known(args.upstreams)
    seeds = read_seeds(args.upstreams)
    seen = set(known)
    queue = [(n, u, 0) for n, u in seeds]
    found, reports = [], []
    checked = 0

    while queue and checked < MAX_URLS:
        name, url, depth = queue.pop(0)
        if url in seen and depth > 0:
            continue
        checked += 1
        code, body, ms = http_get(url, args.timeout, retries=1)
        if code != 200 or not body:
            reports.append({"url": url, "reason": str(code), "new": 0})
            continue
        obj, ok = parse_cfg(body)
        if not ok or not isinstance(obj, dict):
            reports.append({"url": url, "reason": "non_json", "new": 0})
            continue
        subs = obj.get("urls") or []
        new = 0
        if isinstance(subs, list) and depth < args.depth:
            for s in subs:
                if not isinstance(s, dict):
                    continue
                u = (s.get("url") or "").strip()
                if not u.startswith("http") or u in seen:
                    continue
                if any(h in u for h in SKIP_HOSTS) and "tvbox-auto" in u:
                    continue
                seen.add(u)
                new += 1
                queue.append((s.get("name") or u, u, depth + 1))
        reports.append({"url": url, "reason": "ok", "new": new})
        print("  [d%d] %-52s 新仓 %d" % (depth, url[:52], new), flush=True)

    # 所有挖到的新地址（不在原 upstreams.csv 里）逐个体检
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    cands = [u for u in seen if u not in known and urlparse(u).hostname]
    print("\n共发现新地址 %d 个，开始体检" % len(cands), flush=True)
    for u in cands:
        ns, nu, reason = probe(u, args.timeout)
        if ns > 0:
            found.append({"name": "", "url": u, "found_in": "upstream.urls",
                          "sites": ns, "urls": nu, "checked_at": now,
                          "status": "可用"})
        else:
            found.append({"name": "", "url": u, "found_in": "upstream.urls",
                          "sites": ns, "urls": nu, "checked_at": now,
                          "status": "无站点" if reason == "ok" else reason})

    old = {}
    if os.path.exists(args.out):
        try:
            with open(args.out, encoding="utf-8-sig", newline="") as f:
                for row in csv.DictReader(f):
                    if row.get("url"):
                        old[row["url"]] = row
        except Exception:
            old = {}
    for row in found:
        old[row["url"]] = row

    rows = sorted(old.values(), key=lambda r: (-int(r.get("sites") or 0), r["url"]))
    with open(args.out, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["name", "url", "found_in", "sites",
                                          "urls", "checked_at", "status"])
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in w.fieldnames})

    usable = [r for r in rows if r.get("status") == "可用"]
    print("候选表已更新：%d 条，其中可用 %d 条 → %s" %
          (len(rows), len(usable), args.out), flush=True)
    for r in usable[:15]:
        print("  %-56s 站点 %s" % (r["url"][:56], r["sites"]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
