# -*- coding: utf-8 -*-
"""数据源健康计数器（P1-2，2026-12-17 立）。

背景：在此之前「某接口连续几期断了」全靠人脑记（source memory T09/T11/T20），
「连续 5 期/4 期/长期」这种字眼既不可验证，也容易自我欺骗。本工具把每期的
采集结果落成可数的状态机，供日报第 7 节直接引用。

阈值（写死，不猜）：
  fail_streak == 1   → 噪声，只记不报
  fail_streak >= 3   → 降级预案（该换源 / 该补采集）
  fail_streak >= 10  → 改道（登记为长期不可用，从必答里删掉）

落盘：<skill>/runtime/datasource_health.json（运行时资产，.gitignore 已排除）
只用标准库。

用法：
  python scripts/ds_health.py record --payload .tmpdata/payload_20261217.json
  python scripts/ds_health.py report [--date 2026-12-17] [--md]
  python scripts/ds_health.py list
"""
from __future__ import print_function
import os, io, sys, json, argparse, datetime

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNTIME_DIR = os.path.join(SKILL_DIR, "runtime")
HEALTH_FILE = os.path.join(RUNTIME_DIR, "datasource_health.json")
SCHEMA = 1
WARN_STREAK = 3
REROUTE_STREAK = 10
HIST_MAX = 60

# 域 → (人类可读名, 缺失归属的 missing 前缀)
DOMAINS = [
    ("index", "指数与均线", ()),
    ("kline", "日K均线", ("kline:",)),
    ("overseas", "外盘", ()),
    ("commodities", "商品", ()),
    ("sectors_hy", "申万一级资金", ()),
    ("sectors_gn", "概念资金", ()),
    ("listed", "涨跌家数源", ("breadth",)),
    ("news", "资讯流", ()),
    ("holdings", "持仓行情", ()),
    ("margin", "两融", ()),
    ("amount", "成交额", ()),
    ("breadth", "市场广度", ("breadth",)),
    ("breadth_src", "广度首选源(东财clist)", ("breadth.source",)),
    ("regime", "权重股贡献点数", ("regime",)),
]


def _load(path):
    if os.path.exists(path):
        try:
            j = json.load(io.open(path, encoding="utf-8"))
            if isinstance(j.get("sources"), dict):
                return j
        except Exception:
            pass
    return {"schema": SCHEMA, "sources": {}}


def _save(j, path=HEALTH_FILE):
    d = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    j["schema"] = SCHEMA
    j["updated"] = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
    with io.open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(j, f, ensure_ascii=False, indent=2)
        f.write("\n")


def evaluate(payload):
    """把一份 payload 判成 {域: {status, provider, reason}}。

    status ∈ ok / fail / skip
    - skip：按设计本来就没有（盘前无当日广度、北证50 盘前无均线）
    - fail：应当拿到但没拿到（missing 里登记了，或整段为空）
    """
    meta = payload.get("meta") or {}
    src = meta.get("sources") or {}
    miss = payload.get("missing") or []
    derived = meta.get("derived") or {}
    slot = (payload.get("canary") or {}).get("slot") or "?"
    reasons = {}
    for m in miss:
        it = str(m.get("item") or "")
        for dom, _nm, prefixes in DOMAINS:
            if any(it.startswith(p) for p in prefixes):
                reasons.setdefault(dom, []).append("%s（%s）" % (it, (m.get("reason") or "")[:40]))

    def count(seq):
        return len(seq or [])

    out = {}

    def put(dom, ok, provider, reason=""):
        out[dom] = {"status": "ok" if ok else "fail",
                    "provider": provider or "", "reason": reason}

    put("index", count(payload.get("indices")) > 0, src.get("index"),
        "indices 为空" if not count(payload.get("indices")) else "")
    put("kline", not reasons.get("kline"), "tencent_fqkline",
        "；".join(reasons.get("kline", [])))
    put("overseas", count(payload.get("overseas")) > 0, src.get("overseas"),
        "overseas 为空" if not count(payload.get("overseas")) else "")
    put("commodities", count(payload.get("commodities")) > 0, src.get("commodities"),
        "commodities 为空" if not count(payload.get("commodities")) else "")
    sec = payload.get("sectors") or {}
    put("sectors_hy", count(sec.get("hy")) > 0, src.get("sectors_hy"),
        "申万一级为空" if not count(sec.get("hy")) else "")
    put("sectors_gn", count(sec.get("gn")) > 0, src.get("sectors_gn"),
        "概念板块为空" if not count(sec.get("gn")) else "")
    put("listed", (meta.get("listed") or 0) > 0, src.get("listed"),
        "listed 为 0" if not (meta.get("listed") or 0) else "")
    put("news", count(payload.get("news")) > 0, src.get("news"),
        "news 为空" if not count(payload.get("news")) else "")
    put("holdings", count(payload.get("holdings")) > 0, src.get("holdings"),
        "持仓为空" if not count(payload.get("holdings")) else "")
    put("margin", bool(derived.get("margin_ref")), src.get("margin"),
        "无 margin_ref" if not derived.get("margin_ref") else "")
    put("amount", bool(derived.get("vol_chg_ref")), src.get("amount"),
        "无 vol_chg_ref" if not derived.get("vol_chg_ref") else "")

    br = payload.get("breadth") or {}
    st = br.get("status")
    if st == "ok":
        put("breadth", True, src.get("listed"), "")
    elif st and st != "ok":
        # 盘前状（pre）不是故障：按设计无当日广度
        out["breadth"] = {"status": "skip", "provider": src.get("listed"),
                          "reason": "广度状态 %s（盘前无当日家数，非故障）" % st}
    else:
        put("breadth", False, src.get("listed"), "；".join(reasons.get("breadth", [])) or "无 breadth 段")

    put("breadth_src", not reasons.get("breadth_src"), "eastmoney_clist",
        "；".join(reasons.get("breadth_src", [])) if reasons.get("breadth_src")
        else "")
    ri = payload.get("regime_inputs") or {}
    if ri.get("weight_contrib_points") is None:
        out["regime"] = {"status": "skip" if slot == "pre" else "fail",
                         "provider": "行情派生",
                         "reason": "；".join(reasons.get("regime", [])) or "weight_contrib_points 为空（本次未取到，见 payload.missing）"}
    else:
        out["regime"] = {"status": "ok", "provider": "行情派生", "reason": ""}
    return out


def record_payload(payload, health_path=HEALTH_FILE, asof=None):
    """把一份 payload 记进健康计数器。同一天重复跑是幂等的（覆盖当日条目）。"""
    date = asof or ((payload.get("meta") or {}).get("date")) or \
        datetime.datetime.now().strftime("%Y-%m-%d")
    ev = evaluate(payload)
    j = _load(health_path)
    for dom, _nm, _p in DOMAINS:
        e = ev.get(dom) or {"status": "fail", "provider": "", "reason": "未评估"}
        rec = j["sources"].setdefault(dom, {"history": [], "fail_streak": 0, "ok_streak": 0})
        hist = [h for h in rec.get("history", []) if h.get("date") != date]
        hist.append({"date": date, "status": e["status"],
                     "provider": e["provider"], "reason": e["reason"][:120]})
        hist = sorted(hist, key=lambda h: h["date"])[-HIST_MAX:]
        rec["history"] = hist
        rec["provider"] = e["provider"]
        rec["status"] = e["status"]
        rec["reason"] = e["reason"][:200]
        if e["status"] == "ok":
            rec["last_ok"] = date
        elif e["status"] == "fail":
            rec["last_fail"] = date
        # 连败/连胜按历史重算，避免同日重复记录把计数打乱
        fs = os_ = 0
        for h in reversed(hist):
            if h["status"] == "skip":
                continue
            if h["status"] == "fail":
                if os_:
                    break
                fs += 1
            else:
                if fs:
                    break
                os_ += 1
        rec["fail_streak"] = fs
        rec["ok_streak"] = os_
        rec["degraded_to"] = (rec.get("degraded_to") if e["status"] == "fail" else None)
    j["last_date"] = date
    _save(j, health_path)
    return j, ev


def summarize(j, date=None):
    src = j.get("sources") or {}
    date = date or j.get("last_date") or ""
    rows = []
    for dom, nm, _p in DOMAINS:
        r = src.get(dom) or {}
        rows.append({"domain": dom, "name": nm, "status": r.get("status") or "-",
                     "provider": r.get("provider") or "", "fail_streak": r.get("fail_streak") or 0,
                     "ok_streak": r.get("ok_streak") or 0, "last_ok": r.get("last_ok") or "",
                     "last_fail": r.get("last_fail") or "", "reason": r.get("reason") or ""})
    n_ok = sum(1 for x in rows if x["status"] == "ok")
    n_fail = sum(1 for x in rows if x["status"] == "fail")
    n_skip = sum(1 for x in rows if x["status"] == "skip")
    return {"date": date, "total": len(rows), "ok": n_ok, "fail": n_fail, "skip": n_skip, "rows": rows}


def report_lines(j, date=None):
    s = summarize(j, date)
    lines = ["数据源健康（%s）：%d 域 → %d 正常 / %d 降级 / %d 跳过"
             % (s["date"] or "-", s["total"], s["ok"], s["fail"], s["skip"])]
    for r in s["rows"]:
        if r["status"] == "fail":
            fs = r["fail_streak"]
            tag = "噪声" if fs < WARN_STREAK else ("⚠️ 连续 %d 期 → 该上降级预案" % fs
                                              if fs < REROUTE_STREAK else "❗连续 %d 期 → 登记长期不可用/改道" % fs)
            lines.append("- [降级] %s：%s（provider=%s，%s）"
                         % (r["name"], r["reason"] or "无原因记录", r["provider"] or "-", tag))
    for r in s["rows"]:
        if r["status"] == "skip":
            lines.append("- [跳过] %s：%s" % (r["name"], r["reason"] or "按设计无"))
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser(description="数据源健康计数器（P1-2）")
    sub = ap.add_subparsers(dest="cmd")
    p1 = sub.add_parser("record", help="把一份 payload 记入健康计数器")
    p1.add_argument("--payload", required=True)
    p1.add_argument("--health", default=HEALTH_FILE)
    p1.add_argument("--asof", default=None)
    p2 = sub.add_parser("report", help="打印汇总（供日报第 7 节引用）")
    p2.add_argument("--health", default=HEALTH_FILE)
    p2.add_argument("--date", default=None)
    p2.add_argument("--md", action="store_true")
    sub.add_parser("list", help="打印全部域的最新状态")
    args = ap.parse_args(argv)
    if args.cmd == "record":
        payload = json.load(io.open(args.payload, encoding="utf-8"))
        j, ev = record_payload(payload, args.health, asof=args.asof)
        print("\n".join(report_lines(j)))
        return 0
    if args.cmd in ("report", "list"):
        j = _load(args.health)
        if not j.get("sources"):
            print("尚无健康记录：先跑 record --payload <payload.json>")
            return 0
        lines = report_lines(j, getattr(args, "date", None))
        print(("\n".join("> " + x for x in lines)) if getattr(args, "md", False) else "\n".join(lines))
        return 0
    ap.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
