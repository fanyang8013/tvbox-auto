#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TVBox 多仓源自动生成器

核验 candidates.csv 里的每个接口，输出：
  dist/multi.json        多仓配置（每个 url 指向一份完整配置，各用各的 spider jar）
  dist/single_best.json  排名第一的配置原文，给不认多仓的壳兜底
  dist/status.json       本次跑批明细

用法：python build_sources.py --candidates candidates.csv --outdir dist
"""
import argparse
import csv
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, urlunparse, quote

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36")
SITE_KEYS = ("sites", "site", "站点", "urls", "lives", "parses",
             "storeHouse", "storehouse", "drives", "cms")


def norm_url(url):
    """中文域名 IDN 转码 + 中文路径百分号编码。"""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return None
    try:
        p = urlparse(url)
        host = p.hostname or ""
        try:
            host = host.encode("idna").decode("ascii")
        except Exception:
            pass
        netloc = "%s:%d" % (host, p.port) if p.port else host
        return urlunparse((p.scheme, netloc,
                           quote(p.path, safe="/%:@!$&'()*+,;=-._~"),
                           p.params,
                           quote(p.query, safe="=&?%/:+;,-._~"),
                           p.fragment))
    except Exception:
        return url


def strip_jsonc(text):
    """去 // /* */ # 注释，并把字符串内的裸换行转义（TVBox 配置常见）。"""
    out, i, n = [], 0, len(text)
    in_str = esc = False
    ctrl = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                out.append(ch); esc = False
            elif ch == "\\":
                out.append(ch); esc = True
            elif ch == '"':
                out.append(ch); in_str = False
            elif ch in ctrl:
                out.append(ctrl[ch])
            else:
                out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_str = True; out.append(ch); i += 1; continue
        if text.startswith("//", i):
            j = text.find("\n", i); i = n if j < 0 else j + 1; continue
        if text.startswith("/*", i):
            j = text.find("*/", i + 2); i = n if j < 0 else j + 2; continue
        if ch == "#":
            j = text.find("\n", i); i = n if j < 0 else j + 1; continue
        out.append(ch); i += 1

    chars = "".join(out)
    res, i, n = [], 0, len(chars)
    while i < n:
        c = chars[i]
        if c == ",":
            j = i + 1
            while j < n and chars[j].isspace():
                j += 1
            if j < n and chars[j] in "}]":
                i += 1
                continue
        res.append(c)
        i += 1
    return "".join(res)


def parse_cfg(body):
    for parser in (json.loads, lambda s: json.loads(strip_jsonc(s))):
        try:
            return parser(body), True
        except Exception:
            continue
    return None, False


def walk_sites(obj, acc):
    if isinstance(obj, dict):
        for k in ("sites", "site"):
            v = obj.get(k)
            if isinstance(v, list):
                acc.extend(x for x in v if isinstance(x, dict))
        for v in obj.values():
            if isinstance(v, (dict, list)):
                walk_sites(v, acc)
    elif isinstance(obj, list):
        for v in obj:
            walk_sites(v, acc)


def count_sites(obj):
    if isinstance(obj, dict):
        for k in SITE_KEYS:
            v = obj.get(k)
            if isinstance(v, list) and v:
                return len(v)
    return 0


def http_get(url, timeout, retries=2):
    """纯标准库 GET，返回 (状态码, 文本)。瞬态失败重试。"""
    u = norm_url(url)
    if not u:
        return None, "bad_url"
    last = "unreachable"
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < retries:
                last = "http_%d" % e.code
                time.sleep(1)
                continue
            return e.code, ""
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", None)
            if isinstance(reason, ssl.SSLError):
                last = "tls"
            elif isinstance(reason, socket.timeout):
                last = "timeout"
            else:
                last = "connection"
        except socket.timeout:
            last = "timeout"
        except Exception as e:
            last = type(e).__name__
        if attempt < retries:
            time.sleep(1)
    return None, last


def check(item, timeout, min_sites):
    rows = []
    code, body = http_get(item["url"], timeout)
    base = {"name": item["name"] or (urlparse(item["url"]).hostname or ""),
            "url": item["url"], "source": item["source"],
            "http": code, "site_count": 0, "k4_count": 0, "spider_ok": None}
    if code is None or code >= 400 or not body or not body.strip():
        base.update(uptime=False, reason=body if code is None else "http_%s" % code)
        return base
    obj, ok = parse_cfg(body)
    if not ok:
        base.update(uptime=False, reason="non_json")
        return base
    walk_sites(obj, rows)
    n = count_sites(obj) or len(rows)
    if n < min_sites:
        base.update(uptime=False, reason="too_few_sites", site_count=n)
        return base
    k4 = sum(1 for s in rows if "4k" in str(s.get("name", "")).lower())
    spider_ok = None
    spider = obj.get("spider") if isinstance(obj, dict) else None
    if spider:
        sp = str(spider).split(";md5;")[0].strip()
        if sp.startswith("./") or sp.startswith("../"):
            sp = item["url"].rsplit("/", 1)[0] + sp[1:]
        if sp.startswith("http"):
            sc, _ = http_get(sp, timeout, retries=1)
            spider_ok = bool(sc and sc < 400)
    base.update(uptime=True, reason="ok", site_count=n, k4_count=k4,
                spider_ok=spider_ok)
    return base


def load_candidates(path):
    with open(path, encoding="utf-8-sig", errors="replace") as f:
        head = f.read(4096)
    if path.lower().endswith(".csv"):
        with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
            out = []
            for row in csv.DictReader(f):
                url = (row.get("url") or "").strip()
                if url and not url.startswith("#"):
                    out.append({"name": (row.get("name") or "").strip(),
                                "url": url,
                                "source": (row.get("source") or "").strip()})
            return out
    return [{"name": "", "url": ln.strip(), "source": ""} for ln in head.splitlines()
            if ln.strip() and not ln.startswith("#")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candidates", default="candidates.csv")
    ap.add_argument("--outdir", default="dist")
    ap.add_argument("--timeout", type=int, default=15)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--min-sites", type=int, default=5)
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    cands = load_candidates(args.candidates)
    print("候选 %d 个" % len(cands), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        results = list(ex.map(lambda c: check(c, args.timeout, args.min_sites), cands))

    for r in results:
        print("  %-58s %-14s sites=%-4d 4k=%-3d spider=%s" %
              (r["url"][:58], "PASS" if r["uptime"] else r["reason"],
               r["site_count"], r["k4_count"], r["spider_ok"]), flush=True)

    passed = [r for r in results if r["uptime"]]
    passed.sort(key=lambda r: (1 if r["spider_ok"] else 0, r["k4_count"], r["site_count"]),
                reverse=True)

    with open(os.path.join(args.outdir, "multi.json"), "w", encoding="utf-8") as f:
        json.dump({"urls": [{"name": r["name"], "url": r["url"]} for r in passed]},
                  f, ensure_ascii=False, indent=2)

    if passed:
        code, body = http_get(passed[0]["url"], args.timeout)
        if code and code < 400 and body:
            with open(os.path.join(args.outdir, "single_best.json"), "w",
                      encoding="utf-8") as f:
                f.write(body)

    reasons = {}
    for r in results:
        reasons[r["reason"]] = reasons.get(r["reason"], 0) + 1
    with open(os.path.join(args.outdir, "status.json"), "w", encoding="utf-8") as f:
        json.dump({"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "candidates": len(cands), "passed": len(passed),
                   "failed": len(cands) - len(passed), "reasons": reasons,
                   "items": results}, f, ensure_ascii=False, indent=2)

    print("\n完成：%d 候选 → %d 通过 / %d 剔除" %
          (len(cands), len(passed), len(cands) - len(passed)))
    for k, v in sorted(reasons.items(), key=lambda x: -x[1]):
        print("  %-16s %d" % (k, v))
    return 0


if __name__ == "__main__":
    sys.exit(main())