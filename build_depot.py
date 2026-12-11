#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自建精选仓生成器

从上游仓（含多仓）抽取站点，改写成绝对地址，再逐个实测：
  1. 列表接口延迟、返回条数
  2. 能否搜到 4K 内容
  3. 第一个播放地址能不能拉下来
按"能播 > 有4K > 延迟低"排序取前 N 个，封装成独立单仓 dist/depot.json。

用法：python build_depot.py --upstreams upstreams.csv --outdir dist --top 20
"""
import argparse
import csv
import json
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse, urlunparse, quote, urljoin

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/149.0.0.0 Safari/537.36")
K4_WORDS = ("4k", "4K", "uhd", "UHD")


def norm_url(url):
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
        res.append(c); i += 1
    return "".join(res)


def parse_cfg(body):
    for parser in (json.loads, lambda s: json.loads(strip_jsonc(s))):
        try:
            return parser(body), True
        except Exception:
            continue
    return None, False


def http_get(url, timeout, retries=1, headers=None):
    u = norm_url(url)
    if not u:
        return None, "bad_url", 0
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    last = "unreachable"
    t0 = time.time()
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(u, headers=h)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
                return resp.status, body, int((time.time() - t0) * 1000)
        except urllib.error.HTTPError as e:
            return e.code, "", int((time.time() - t0) * 1000)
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
            time.sleep(0.4)
    return None, last, int((time.time() - t0) * 1000)


def absolutize(base, path):
    if not isinstance(path, str):
        return path
    p = path.strip()
    if not p or p.startswith(("http://", "https://", "csp_", "assets://", "file://")):
        return p
    if p.startswith(("./", "../")):
        return urljoin(base, p)
    if p.startswith("/"):
        u = urlparse(base)
        return "%s://%s%s" % (u.scheme, u.netloc, p)
    if p.endswith((".js", ".json", ".py", ".txt", ".m3u")):
        return urljoin(base + "/", p)
    return p


def site_kind(site):
    api = str(site.get("api") or "").strip()
    if not api:
        return "no_api"
    if api.startswith("csp_"):
        return "need_jar"
    if api.startswith(("http://", "https://")):
        return "cms"
    if api.endswith(".js") or api.endswith(".json"):
        return "js"
    return "unknown"


def sep_of(api):
    return "&" if "?" in api else "?"


def get_first_play(items):
    for it in items:
        pu = it.get("vod_play_url") or ""
        if not isinstance(pu, str):
            continue
        for part in pu.split("#"):
            u = part.split("$")[-1].strip()
            if u.startswith("http") and (".m3u8" in u or ".mp4" in u or "/play/" in u):
                return u
    return None


def probe_site(site, timeout):
    """返回 ok/ms/items/k4/playable/play_ms。"""
    api = site["api"]
    sep = sep_of(api)
    r = {"ok": False, "ms": 99999, "items": 0, "k4": 0,
         "playable": False, "play_ms": 0, "reason": "fail"}

    code, body, ms = http_get(api + sep + "ac=videolist&pg=1", timeout, retries=0)
    if code != 200 or not body:
        r["reason"] = "http_%s" % code if code else body
        return r
    try:
        data = json.loads(body)
    except Exception:
        data = None
    if not isinstance(data, dict):
        r["reason"] = "non_json"
        return r
    items = data.get("list") or []
    if not isinstance(items, list) or not items:
        r["reason"] = "empty_list"
        return r
    r.update(ok=True, ms=ms, items=len(items), reason="ok")

    # 4K 检索
    code2, body2, _ = http_get(api + sep + "ac=detail&wd=4K&pg=1", timeout, retries=0)
    if code2 == 200 and body2:
        try:
            d2 = json.loads(body2)
            lst = d2.get("list") if isinstance(d2, dict) else None
            if isinstance(lst, list):
                r["k4"] = len(lst)
        except Exception:
            pass
    if not r["k4"]:
        names = [str(x.get("vod_name", "")) for x in items]
        r["k4"] = sum(1 for n in names if any(w in n for w in K4_WORDS))

    # 拉第一条播放地址
    play = get_first_play(items)
    if play:
        code3, body3, pms = http_get(play, timeout, retries=0)
        if code3 == 200 and body3 and ("#EXTM3U" in body3 or body3.strip().startswith("{")):
            r.update(playable=True, play_ms=pms)
    return r


def probe_js(site, timeout):
    """JS 规则站点：只能确认规则文件拉得到，解析能力要壳里执行才知道。"""
    api = site["api"]
    code, body, ms = http_get(api, timeout, retries=1)
    ok = code == 200 and bool(body) and len(body) > 200
    return {"ok": ok, "reachable": ok, "ms": ms, "k4": 0,
            "items": 0, "playable": False, "play_ms": 0,
            "reason": "ok" if ok else ("http_%s" % code if code else body)}


def score(item):
    r = item["probe"]
    return (1 if r["playable"] else 0, 1 if r["ok"] else 0,
            r["k4"], -min(r["ms"], 60000), r["items"])


def load_upstreams(path):
    out = []
    low = path.lower()
    if low.endswith(".csv"):
        with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
            for row in csv.DictReader(f):
                u = (row.get("url") or "").strip()
                if u and not u.startswith("#"):
                    out.append({"name": (row.get("name") or "").strip(), "url": u})
    else:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            for ln in f:
                if ln.strip() and not ln.startswith("#"):
                    out.append({"name": "", "url": ln.strip()})
    return out


def expand(url, name, timeout, depth=1, limit=10):
    """拉一个上游，返回 (站点列表[(site, base)], 报告)。多仓递归一层。"""
    code, body, ms = http_get(url, timeout, retries=2)
    if code is None or code >= 400 or not body.strip():
        return [], {"name": name, "url": url, "sites": 0, "reason": code or body}
    obj, ok = parse_cfg(body)
    if not ok:
        return [], {"name": name, "url": url, "sites": 0, "reason": "non_json"}
    sites, reps = [], []
    if isinstance(obj, dict):
        raw = obj.get("sites") or obj.get("site") or []
        if isinstance(raw, list):
            sites.extend((s, url) for s in raw if isinstance(s, dict))
        subs = obj.get("urls") or []
        if isinstance(subs, list) and depth > 0:
            subs = [s for s in subs if isinstance(s, dict) and s.get("url")][:limit]
            for s in subs:
                ss, rp = expand(s["url"], s.get("name") or s["url"], timeout,
                                depth - 1, 0)
                sites.extend(ss)
                reps.append(rp)
    reps.insert(0, {"name": name, "url": url, "sites": len(sites), "reason": "ok"})
    return sites, reps


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--upstreams", default="upstreams.csv")
    ap.add_argument("--outdir", default="dist")
    ap.add_argument("--top", type=int, default=20)
    ap.add_argument("--timeout", type=int, default=8)
    ap.add_argument("--workers", type=int, default=20)
    ap.add_argument("--sub-limit", type=int, default=10)
    ap.add_argument("--name", default="自建精选仓")
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    ups = load_upstreams(args.upstreams)
    print("上游 %d 个" % len(ups), flush=True)

    raw, report = [], []
    for up in ups:
        sites, reps = expand(up["url"], up["name"], args.timeout, 1, args.sub_limit)
        report.extend(reps)
        for s, base in sites:
            raw.append((s, base, up["name"]))
        print("  %-20s 站点 %d" % (up["name"][:20] or up["url"][:20], len(sites)), flush=True)

    seen, cands = set(), []
    stat = {"cms": 0, "js": 0, "need_jar": 0, "no_api": 0, "unknown": 0}
    for s, base, upname in raw:
        kind = site_kind(s)
        stat[kind] = stat.get(kind, 0) + 1
        if kind not in ("cms", "js"):
            continue
        api = absolutize(base, str(s.get("api") or "").strip())
        if kind == "cms":
            api = norm_url(api) or api
        if not api:
            continue
        # 去重按 主机+路径 算，忽略 http/https 和 ?ac=list 这类尾巴，
        # 同一个采集站被不同上游写成两个地址时只留一个
        u = urlparse(api)
        if kind == "cms" and u.hostname:
            key = (u.hostname.lower(), u.path.rstrip("/").lower())
        else:
            key = ("url", api)
        if key in seen:
            continue
        seen.add(key)
        site = dict(s)
        site["api"] = api
        if "ext" in site:
            site["ext"] = absolutize(base, site["ext"])
        cands.append({"site": site, "kind": kind, "up": upname})

    print("去重后候选 %d（cms %d / js %d / 依赖jar %d）" %
          (len(cands), stat["cms"], stat["js"], stat["need_jar"]), flush=True)

    cms = [c for c in cands if c["kind"] == "cms"]
    jss = [c for c in cands if c["kind"] == "js"]
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        probes = list(ex.map(lambda c: probe_site(c["site"], args.timeout), cms))
    for c, p in zip(cms, probes):
        c["probe"] = p
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        jprobes = list(ex.map(lambda c: probe_js(c["site"], args.timeout), jss))
    for c, p in zip(jss, jprobes):
        c["probe"] = p

    ok = [c for c in cms if c["probe"]["ok"]]
    ok.sort(key=score, reverse=True)
    js_ok = [c for c in jss if c["probe"]["reachable"]]
    js_ok.sort(key=lambda c: -c["probe"]["ms"])
    print("采集接口有内容 %d / %d（可直接播放 %d），JS 规则可达 %d / %d" %
          (len(ok), len(cms), sum(1 for c in ok if c["probe"]["playable"]),
           len(js_ok), len(jss)), flush=True)

    picked = ok[:args.top]
    filled = 0
    if len(picked) < args.top:
        add = js_ok[:args.top - len(picked)]
        picked.extend(add)
        filled = len(add)
        if filled:
            print("采集接口不足，补入 %d 个 JS 规则站点（已确认规则文件可下载）" % filled,
                  flush=True)

    sites_out = []
    for c in picked:
        s = dict(c["site"])
        s.pop("jar", None)
        s.pop("spider", None)
        sites_out.append(s)

    depot = {
        "name": args.name,
        "sites": sites_out,
        "parses": [],
        "flags": ["youku", "qq", "iqiyi", "qiyi", "letv", "sohu", "tudou",
                  "pptv", "mgtv", "wasu", "bilibili"],
        "spider": "",
    }
    with open(os.path.join(args.outdir, "depot.json"), "w", encoding="utf-8") as f:
        json.dump(depot, f, ensure_ascii=False, indent=2)

    detail = []
    for c in picked:
        p = c.get("probe", {})
        detail.append({"name": c["site"].get("name"), "api": c["site"]["api"],
                       "kind": c["kind"], "upstream": c["up"],
                       "ok": p.get("ok", False), "playable": p.get("playable", False),
                       "ms": p.get("ms", 0), "play_ms": p.get("play_ms", 0),
                       "k4": p.get("k4", 0), "items": p.get("items", 0)})
    with open(os.path.join(args.outdir, "depot_status.json"), "w", encoding="utf-8") as f:
        json.dump({"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "upstreams": report, "stats": stat,
                   "candidates": len(cands), "cms_tested": len(cms),
                   "cms_ok": len(ok), "js_ok": len(js_ok), "filled_by_js": filled,
                   "picked": len(picked), "items": detail},
                  f, ensure_ascii=False, indent=2)

    # 把自建仓挂到多仓清单第一位，让壳默认就用它
    multi_path = os.path.join(args.outdir, "multi.json")
    depot_url = ("https://cdn.jsdelivr.net/gh/fanyang8013/tvbox-auto@main/"
                 "dist/depot.json")
    if os.path.exists(multi_path) and sites_out:
        try:
            with open(multi_path, encoding="utf-8") as f:
                multi = json.load(f)
            urls = [u for u in (multi.get("urls") or [])
                    if u.get("url") != depot_url]
            urls.insert(0, {"name": "自建精选仓（每日实测）", "url": depot_url})
            multi["urls"] = urls
            with open(multi_path, "w", encoding="utf-8") as f:
                json.dump(multi, f, ensure_ascii=False, indent=2)
            print("已把自建仓插入 dist/multi.json 第一位，共 %d 个仓" % len(urls), flush=True)
        except Exception as e:
            print("写 multi.json 失败：%s" % e, flush=True)

    print("\n封装完成：%d 个站点 → dist/depot.json" % len(picked), flush=True)
    for d in detail:
        print("  %-18s 4K%-3d 条目%-4d 接口%5dms 播放%s  %s" %
              (str(d["name"])[:18], d["k4"], d["items"], d["ms"],
               "OK" if d["playable"] else "--", d["upstream"]), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
