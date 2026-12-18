# -*- coding: utf-8 -*-
"""权重股贡献点数 weight_contrib_points 的回归测试（P2-2，v0.9.1，2026-12-17）。

只依赖标准库，可单独跑：python tests/test_weight_contrib.py

覆盖：
  1. 纯函数 calc_weight_contrib：万元→元、权重、符号、合计与明细自洽
  2. collect_weight_contrib：三条失败路径都登记 missing（不猜数）；
     东财总市值失败 → 腾讯 f[45] 兜底；正常路径 sources/derived 留痕
  3. canary U09：None→skip、正常→pass、×10000 单位错→fail、占比越界→fail
"""
from __future__ import print_function
import os, sys, io, json

SKILL = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(SKILL, "scripts"))

import collect  # noqa: E402

FAILS = []


def ok(cond, msg):
    if not cond:
        FAILS.append(msg)
    print(("  [PASS] " if cond else "  [FAIL] ") + msg)


# 10 只「沪市大市值」假数据：mktcap 单位**万元**（新浪口径）
TOP10 = [
    {"symbol": "sh601398", "name": "工商银行", "mktcap": 309004224.90, "changepercent": -1.14},
    {"symbol": "sh601939", "name": "建设银行", "mktcap": 297960000.00, "changepercent": -1.04},
    {"symbol": "sh688825", "name": "长鑫科技", "mktcap": 274730000.00, "changepercent": 0.60},
    {"symbol": "sh601288", "name": "农业银行", "mktcap": 255490000.00, "changepercent": -0.55},
    {"symbol": "sh600941", "name": "中国移动", "mktcap": 223550000.00, "changepercent": -0.84},
    {"symbol": "sh601857", "name": "中国石油", "mktcap": 220720000.00, "changepercent": -0.41},
    {"symbol": "sh601988", "name": "中国银行", "mktcap": 217490000.00, "changepercent": -1.03},
    {"symbol": "sh600519", "name": "贵州茅台", "mktcap": 188510000.00, "changepercent": -0.40},
    {"symbol": "sh600938", "name": "中国海油", "mktcap": 141400000.00, "changepercent": 1.05},
    {"symbol": "sh601088", "name": "中国神华", "mktcap": 109420000.00, "changepercent": -0.64},
]
CAP_TOTAL = 63473676661903.71      # 元（东财 f116，2026-12-17 实测 63.47 万亿）
PREV = 3622.14                     # 上证昨收
INDICES = [{"code": "sh000001", "close": 3618.35, "prev_close": PREV, "change": -3.79}]


def to_top(rows):
    return [{"code": r["symbol"], "name": r["name"], "cap": r["mktcap"], "pct": r["changepercent"]}
            for r in rows]


def test_pure():
    print("▶ calc_weight_contrib（纯函数）")
    pts, items = collect.calc_weight_contrib(to_top(TOP10), CAP_TOTAL, PREV)
    # 手算工商银行：3.090042249e12 元 / 6.347367666190371e13 × 3622.14 × -1.14%
    w = TOP10[0]["mktcap"] * 1e4 / CAP_TOTAL
    exp0 = PREV * w * TOP10[0]["changepercent"] / 100.0
    ok(abs(items[0]["contrib"] - round(exp0, 2)) < 0.011, "工行贡献 = 昨收×权重×涨跌幅 (%.2f)" %
       exp0)
    ok(abs(items[0]["weight_pct"] - round(w * 100, 2)) < 0.011, "权重 %.2f%%" % (w * 100))
    ok(items[0]["cap_yi"] == round(TOP10[0]["mktcap"] / 1e4, 1), "市值 万元→亿元 换算正确")
    ok(abs(pts - sum(i["contrib"] for i in items)) < 0.02, "合计与明细自洽（点）")
    ok(pts < 0, "10 只里 8 只跌 → 合计为负（有符号，不自作主张取 abs）")
    ok(len(items) == 10 and items[2]["contrib"] > 0, "涨的那只贡献为正")
    try:
        collect.calc_weight_contrib(to_top(TOP10), 0, PREV)
        ok(False, "总市值=0 应抛 ValueError")
    except ValueError:
        ok(True, "总市值=0 → ValueError（不猜默认值）")


class _Stub(object):
    """把 collect.http_get 换成按 URL 分派的桩。"""

    def __init__(self, sina=None, em=None):
        self.sina, self.em = sina, em

    def __call__(self, url, headers=None, encoding="utf-8", retries=2, timeout=12,
                 allow_insecure=False):
        if "getHQNodeData" in url:
            if isinstance(self.sina, Exception):
                raise self.sina
            return json.dumps(self.sina, ensure_ascii=False)
        if "stock/get" in url:
            if isinstance(self.em, Exception):
                raise self.em
            return json.dumps(self.em, ensure_ascii=False)
        raise AssertionError("未预期的 URL: %s" % url)


def _run(stub, qt_f=None):
    real = collect.http_get
    collect.http_get = stub
    try:
        c = collect.Collector("2026-12-17")
        if qt_f is not None:
            c.qt = lambda codes: {"sh000001": qt_f}          # 兜底路径用
        out = {"weight_contrib_points": None, "weight_contrib_detail": None,
               "index_change_points": -3.79}
        c.collect_weight_contrib(INDICES, out)
        return c, out
    finally:
        collect.http_get = real


def test_collect():
    print("▶ collect_weight_contrib（取数桩）")
    em = {"data": {"f116": CAP_TOTAL, "f117": 5.69e13}}
    c, out = _run(_Stub(sina=TOP10, em=em))
    ok(out["weight_contrib_points"] is not None, "正常路径：weight_contrib_points 有值")
    d = out["weight_contrib_detail"]
    ok(d and d["top_n"] == 10 and d["cap_source"] == "eastmoney_f116", "明细：top_n=10 / 来源留痕")
    ok(abs(d["top_cap_yi"] / d["total_cap_yi"] - 0.3526) < 0.005,
       "前 10 市值占比 ≈35.26%%（%.2f%%）" % (d["top_cap_yi"] / d["total_cap_yi"] * 100))
    ok(not any(m["item"] == "regime:weight_contrib_points" for m in c.missing),
       "正常路径不登记 missing")
    ok(c.sources.get("weight_contrib", "").startswith("sina_sh_a_mktcap+"), "sources 留痕")
    ok("占比" in c.derived.get("weight_contrib_ref", ""), "derived 披露占比")
    # 数值与纯函数一致
    pts2, _ = collect.calc_weight_contrib(to_top(TOP10), CAP_TOTAL, PREV)
    ok(out["weight_contrib_points"] == pts2, "collect 与纯函数结果一致")

    # 新浪失败 → 登记 missing，不写数
    c, out = _run(_Stub(sina=RuntimeError("boom"), em=em))
    ok(out["weight_contrib_points"] is None, "新浪失败 → 不写数")
    ok(any(m["item"] == "regime:weight_contrib_points" for m in c.missing),
       "新浪失败 → 登记 missing")

    # 新浪不足 10 只 → 登记 missing
    c, out = _run(_Stub(sina=TOP10[:6], em=em))
    ok(out["weight_contrib_points"] is None and
       any("只取到 6 只" in (m["reason"] or "") for m in c.missing),
       "不足 10 只 → 不凑数，登记 missing")

    # 东财总市值失败 → 腾讯 f[45]（亿元）兜底
    qt_f = [""] * 46
    qt_f[45] = "%.2f" % (CAP_TOTAL / 1e8)
    c, out = _run(_Stub(sina=TOP10, em=RuntimeError("em down")), qt_f=qt_f)
    ok(out["weight_contrib_detail"] and
       out["weight_contrib_detail"]["cap_source"] == "tencent_qt_f45",
       "东财失败 → 腾讯 qt f[45] 亿元兜底")
    ok(out["weight_contrib_points"] == pts2, "兜底路径数值与主路径一致（亿元换算正确）")

    # 两条总市值源都失败 → missing
    c, out = _run(_Stub(sina=TOP10, em=RuntimeError("em down")))
    ok(out["weight_contrib_points"] is None and
       any("总市值取不到" in (m["reason"] or "") for m in c.missing),
       "两源总市值均失败 → 登记 missing，不猜")


def _payload(**ri):
    base = {"meta": {"date": "2026-12-17"}, "indices": INDICES,
            "regime_inputs": dict({"weight_contrib_points": -6.48,
                                   "weight_contrib_detail": {"top_cap_yi": 223000.0,
                                                             "total_cap_yi": 634700.0,
                                                             "cap_source": "eastmoney_f116"}},
                                  **ri)}
    return base


def test_canary_u09():
    print("▶ canary U09（权重贡献量级）")
    ids = lambda p: {c["id"]: c["status"] for c in
                     collect.canary(p, slot="post", fetch=False)["checks"]}
    ok(ids(_payload())["U09"] == "pass", "正常（-6.48 点 / 占比 35%）→ pass")
    p0 = _payload()
    p0["regime_inputs"]["weight_contrib_points"] = None
    ok(ids(p0)["U09"] == "skip", "无值 → skip（不计为通过）")
    ok(ids(_payload(weight_contrib_points=-64800.0))["U09"] == "fail",
       "×10000 单位错（-64800 点）→ fail")
    p2 = _payload()
    p2["regime_inputs"]["weight_contrib_detail"]["top_cap_yi"] = 600000.0   # 占比 94.5%
    ok(ids(p2)["U09"] == "fail", "前 10 占比 94.5% 越界 → fail")


def main():
    test_pure()
    test_collect()
    test_canary_u09()
    print("\n总结果：%s（%d 项失败）" % ("全部通过 ✅" if not FAILS else "有失败 ❌", len(FAILS)))
    for f in FAILS:
        print("  - " + f)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
