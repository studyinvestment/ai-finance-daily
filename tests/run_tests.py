#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""冒烟测试：证明「数据层可回归、判断层有边界」。

四组：
  1. regime.classify 三档判定
  2. ledger 计分与降级规则
  3. 端到端：skeleton → 渲染 → 填槽位 → 质检应通过
  4. 确定性：同输入渲染两次，数据层逐字节一致（sha256）

运行：python tests/run_tests.py        退出码 0 全过 / 1 有失败
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
EXAMPLES = os.path.join(ROOT, "examples")
sys.path.insert(0, SCRIPTS)

import collect  # noqa: E402
import generate_report  # noqa: E402
import ledger  # noqa: E402
import regime  # noqa: E402

FAILED = []


def ok(name, cond, detail=""):
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  ← " + detail) if detail and not cond else ""))
    if not cond:
        FAILED.append(name)


# ---------------------------------------------------------------- 1. regime
def test_regime():
    print("[1] regime 双轨判别")
    ok("双轨：权重贡献 62% + 两融流出",
       regime.classify(0.62, -235.1, -10.57) == "dual")
    ok("单轨：权重贡献 18% + 两融流入",
       regime.classify(0.18, 66.2, 4.5) == "single")
    ok("混合：权重贡献 40% + 两融流入（不满足单轨的 <30%）",
       regime.classify(0.40, 66.2, 4.5) == "mixed")
    ok("边界：权重贡献恰 0.50 + 两融流出 → dual（>= 含等号）",
       regime.classify(0.50, -1.0, 0.0) == "dual")
    out = regime.build(0.62, -235.1, -10.57)
    ok("双轨市禁用外盘映射",
       out["constraints"]["overseas_mapping_allowed"] is False)
    ok("双轨市仓位系数 0.5", out["constraints"]["position_factor"] == 0.5)
    ok("单轨市允许外盘映射",
       regime.build(0.18, 66.2, 4.5)["constraints"]["overseas_mapping_allowed"] is True)


# ---------------------------------------------------------------- 2. ledger
def test_ledger():
    print("[2] ledger 计分与降级")
    c = {"id": "JX", "hits": 1, "misses": 1, "partials": 0, "status": "active"}
    ok("1对1错 → 仍 active", ledger.next_status(c) == "active")

    c = {"id": "JX", "hits": 1, "misses": 2, "partials": 0, "status": "active"}
    ok("2错且有净失手 → watch", ledger.next_status(c) == "watch")

    c = {"id": "JX", "hits": 3, "misses": 2, "partials": 0, "status": "active"}
    ok("2错但净胜 → 不降级", ledger.next_status(c) == "active")

    c = {"id": "JX", "hits": 0, "misses": 4, "partials": 0, "status": "watch"}
    ok("4错 → retired", ledger.next_status(c) == "retired")

    c = {"id": "JX", "hits": 9, "misses": 2, "partials": 0, "status": "retired"}
    ok("已退役不回升", ledger.next_status(c) == "retired")

    c = {"id": "JX", "hits": 0, "misses": 0, "partials": 0, "status": "active"}
    ok("零样本命中率 0.0（不是 NaN）", ledger.hit_rate(c) == 0.0)

    c = {"id": "JX", "hits": 1, "misses": 0, "partials": 1, "status": "active"}
    ok("部分对按 0.5 计 → 75%", abs(ledger.hit_rate(c) - 0.75) < 1e-9)

    c = {"id": "JX", "hits": 0, "misses": 0, "partials": 0, "status": "active"}
    ledger.score_criterion(c, "miss")
    ledger.score_criterion(c, "miss")
    ok("连续两次 miss 后 score 即刻降级", c["status"] == "watch", "实际 " + c["status"])

    # -- coverage：T/U/O 不算「缺 history」，J 系零计分才是缺口
    data = {"criteria": [
        {"id": "J01", "hits": 0, "misses": 0, "partials": 0, "status": "active"},
        {"id": "J02", "hits": 1, "misses": 0, "partials": 0, "status": "active",
         "history": [{"date": "2026-11-18", "result": "hit"}]},
        {"id": "T01", "hits": 0, "misses": 0, "partials": 0, "status": "active"},
        {"id": "U01", "hits": 0, "misses": 0, "partials": 0, "status": "active"},
        {"id": "O01", "hits": 0, "misses": 0, "partials": 0, "status": "active"},
    ]}
    cov = ledger.coverage(data, "2026-11-18")
    ok("coverage 只统计 J 系参与计分", cov["scored_total"] == 2, str(cov["scored_total"]))
    ok("coverage 暴露从未计分的 J", cov["never_scored"] == ["J01"], str(cov["never_scored"]))
    ok("coverage 认本期已计分", cov["scored_today"] == ["J02"], str(cov["scored_today"]))
    ok("coverage 结构性条目单列且不判缺陷", cov["structural_total"] == 3,
       str(cov["structural_by_kind"]))
    ok("coverage 文本能贴进报告", "不参与命中率" in ledger.render_coverage(cov))


# ---------------------------------------------------------------- 2b. 回写与出闸门
def test_ledger_sync(tmp):
    print("[2b] ledger 回写（sync）与出闸门（check）")

    def base(i, **kw):
        c = {"id": i, "kind": "J", "rule": "规则 " + i, "source": "2026-01-01",
             "hits": 0, "misses": 0, "partials": 0, "status": "active", "note": ""}
        c.update(kw)
        return c

    # ① 结构性 note 保护：这是 v0.3 的真实事故（J34/J40/J41 的修正链被计分备注冲掉）
    seed = {"version": 2, "scoring_since": "2026-01-01",
            "criteria": [base("J01", note="是 J29 的边界修正")]}
    run_ = {"criteria": [base("J01", hits=1, note="",
                              history=[{"date": "2026-01-02", "result": "hit"}])]}
    synced, info = ledger.build_synced_seed(run_, seed, "T")
    ok("sync 保住结构性 note", synced["criteria"][0]["note"] == "是 J29 的边界修正",
       repr(synced["criteria"][0]["note"]))
    ok("sync 带回计分变动", bool(info["scored"]) and "J01" in info["scored"][0])
    ok("sync 写 synced_from", synced.get("synced_from") == "T")

    # ② 幂等：同步结果再做一次 runtime，必须无新增无变动
    _, info2 = ledger.build_synced_seed(synced, synced, "T")
    ok("sync 幂等", not info2["added"] and not info2["scored"], str(info2["scored"]))

    # ③ 反向校验：seed 有而 runtime 无 → 拒绝（防误删判据）
    seed_extra = {"criteria": [base("J01"), base("J02")]}
    try:
        ledger.build_synced_seed({"criteria": [base("J01")]}, seed_extra, "T")
        ok("seed 多出判据时拒绝同步", False, "未抛 ValueError")
    except ValueError as e:
        ok("seed 多出判据时拒绝同步", "J02" in str(e))

    # ④ score 追加 history，绝不覆盖 note
    p = os.path.join(tmp, "l.json")
    json.dump({"criteria": [base("J01", note="结构性说明")]},
              open(p, "w", encoding="utf-8"), ensure_ascii=False)
    import contextlib
    import io
    with contextlib.redirect_stdout(io.StringIO()):
        ledger.main(["score", "--ledger", p, "--id", "J01", "--result", "miss",
                     "--note", "本次理由", "--date", "2026-01-02"])
    d = json.load(open(p, encoding="utf-8"))["criteria"][0]
    ok("score 不覆盖 note", d["note"] == "结构性说明", repr(d["note"]))
    ok("score 追加 history",
       d.get("history") == [{"date": "2026-01-02", "result": "miss", "note": "本次理由"}],
       str(d.get("history")))

    # ⑤ check 三种症状必须各自报出来
    sp = os.path.join(tmp, "s.json")
    json.dump({"criteria": [base("J01")]}, open(sp, "w", encoding="utf-8"), ensure_ascii=False)
    hit_today = {"criteria": [base("J01", history=[{"date": "2026-01-02", "result": "hit"}])]}
    ok("check 全通过时返回空", ledger.check_gate(hit_today, sp, "2026-01-02") == [],
       str(ledger.check_gate(hit_today, sp, "2026-01-02")))

    no_score = {"criteria": [base("J01")]}
    ok("check 发现零计分",
       any("零计分" in x for x in ledger.check_gate(no_score, sp, "2026-01-03")))

    demoted = {"criteria": [base("J01", misses=2, status="active",
                                 history=[{"date": "2026-01-03", "result": "miss"}])]}
    ok("check 发现 pending_demote",
       any("demote" in x for x in ledger.check_gate(demoted, sp, "2026-01-03")))

    lag = {"criteria": [base("J01", history=[{"date": "2026-01-03", "result": "hit"}]),
                        base("J02")]}
    ok("check 发现 seed 条数落后",
       any("sync" in x for x in ledger.check_gate(lag, sp, "2026-01-03")))


# ---------------------------------------------------------------- 3. 端到端
def fill_slots(text: str) -> str:
    """模拟模型填槽 + 填表格内的动作列（这两类都是判断层，本来就该由模型写）。"""
    def repl(m):
        name = m.group(1)
        return ("<!-- AI:BEGIN %s -->\n判断内容占位：%s 已填写。\n<!-- AI:END %s -->"
                % (name, name, name))
    text = re.sub(r"<!-- AI:BEGIN (\w+) -->.*?<!-- AI:END \1 -->", repl, text, flags=re.S)
    text = text.replace("〈待填·动作〉", "不动")
    text = text.replace("〈待填·触发价/仓位/止损〉", "10.20 / 1/3 / 9.90")
    return text


def full_payload(tmp):
    """在 skeleton 基础上补最小可用数据，用于验证「有数据时质检应通过」。"""
    daily = os.path.join(tmp, "daily.json")
    payload = json.load(open(daily, encoding="utf-8"))
    payload["meta"]["status"] = "ok"
    payload["meta"]["snapshot_ts"] = "2026-01-15T09:03:00+08:00"
    payload["meta"]["sources"] = {"index": "tencent_qt", "overseas": "sina_hq",
                                  "sectors": "tencent_getrank"}
    # 单位是「点数」不是「百分比」：7.51/11.71=64% 才是护盘特征
    payload["regime_inputs"] = {"weight_contrib_points": 7.51, "index_change_points": 11.71,
                                "margin_chg": -235.10, "vol_chg_pct": -10.57}
    payload["indices"] = [{"code": "sh000001", "name": "上证指数", "close": 3660.79,
                           "pct": 0.32, "open": 3659.02, "high": 3679.09, "low": 3653.05}]
    payload["sectors"] = {"hy": [
        {"name": "示例行业甲", "pct": 0.85, "zljlr": 925800, "zljlr_d5": 3179000,
         "zljlr_d20": 12000000, "zgb": "64/494"},
        {"name": "示例行业乙", "pct": 1.20, "zljlr": 410000, "zljlr_d5": -2043100,
         "zljlr_d20": -10303100, "zgb": "12/494"}], "gn": []}
    payload["missing"] = []
    open(daily, "w", encoding="utf-8").write(json.dumps(payload, ensure_ascii=False, indent=2))
    return daily


def run(cmd):
    return subprocess.run(cmd, cwd=SCRIPTS, capture_output=True, text=True, encoding="utf-8")


def test_e2e(tmp):
    print("[3] 端到端：skeleton → 渲染 → 填槽 → 质检")
    daily = os.path.join(tmp, "daily.json")
    rep = os.path.join(tmp, "report.md")

    r = run([sys.executable, "collect.py", "--date", "2026-01-15",
             "--skeleton", "--out", daily])
    ok("collect --skeleton 成功", r.returncode == 0, r.stderr[:200])
    payload = json.load(open(daily, encoding="utf-8"))
    # v0.9 起 regime_inputs 增 margin_basis / margin_detail（两融口径与明细可追溯），
    # 键集合从 4 个变 6 个；点名断言而非数个数 —— 键还会再增，点名不会误伤。
    ok("schema 含 regime_inputs 七键（v0.9.1 增 weight_contrib_detail）",
       set(payload["regime_inputs"]) ==
       {"weight_contrib_points", "weight_contrib_detail", "index_change_points",
        "margin_chg", "margin_basis", "margin_detail", "vol_chg_pct"},
       str(sorted(payload["regime_inputs"])))
    # v0.6 起 sectors/breadth/news 已转正；v0.9 起 margin_chg 也接通，
    # 骨架里只剩 weight_contrib_points 这一项真缺口（L5 未实现）。
    # 断言不再数「≥5」，改为点名——数量会随实现推进减少，点名不会。
    miss_items = {m["item"] for m in payload["missing"]}
    # v0.9.1 起 weight_contrib_points 接通，UNIMPLEMENTED 已清空 → 骨架 missing 为空
    ok("skeleton missing 已无未实现项（weight_contrib 已接通）",
       not miss_items, str(sorted(miss_items)))
    ok("sectors/breadth/news 已不属未实现", 
       not ({"sectors", "breadth", "news"} & miss_items), str(sorted(miss_items)))

    r = run([sys.executable, "generate_report.py", "--input", daily,
             "--holdings", os.path.join(EXAMPLES, "holdings.example.json"),
             "--ledger", os.path.join(EXAMPLES, "ledger.example.json"),
             "--out", rep])
    ok("generate 成功", r.returncode == 0, r.stderr[:200])

    text = open(rep, encoding="utf-8").read()
    for sec in ["第零节", "第一节", "第二节", "第三节", "第四节",
                "第五节", "第六节", "第七节", "第八节"]:
        ok("含 " + sec, sec in text)
    ok("3.0 双轨判别存在", "3.0 双轨判别" in text)
    # 缺失必须显式标注，不能渲染成 0.00（0 是「真实为零」，缺失是「不知道」，两者不可混）
    ok("缺失时显式标注，不虚构 0", "指数数据缺失" in text and "0.00" not in text, text[:0])
    ok("_v(None) 渲染为缺失标记而非 0.00",
       generate_report._v(None) == "〈数据缺失〉", generate_report._v(None))

    r = run([sys.executable, "generate_report.py", "--check", rep])
    ok("未填槽位时质检不通过（负断言）", r.returncode == 1, "实际 %d" % r.returncode)

    # 补数据 + 填判断层，两道闸门都过了才算合格
    full = full_payload(tmp)
    r = run([sys.executable, "generate_report.py", "--input", full,
             "--holdings", os.path.join(EXAMPLES, "holdings.example.json"),
             "--ledger", os.path.join(EXAMPLES, "ledger.example.json"), "--out", rep])
    ok("有数据时重新渲染成功", r.returncode == 0, r.stderr[:200])

    fulltext = open(rep, encoding="utf-8").read()
    # 断言必须打到「真输出了判别结论」，而不是「出现了双轨市三个字」——
    # 降级文案里也含「按双轨市保守处理」，用 in 判断会假阳性（本轮真踩过）
    seg = fulltext[fulltext.find("### 3.0"):fulltext.find("### 3.1")]
    ok("双轨判别真出结论（非降级）", "不可用" not in seg and "外盘映射：**禁用**" in seg,
       seg[:90].replace("\n", " "))
    ok("三列操作要素存在", "触发价" in fulltext)
    ok("三列同号标记生效", "三列同号" in fulltext)

    open(rep, "w", encoding="utf-8").write(fill_slots(fulltext))
    r = run([sys.executable, "generate_report.py", "--check", rep])
    ok("数据齐 + 槽位满 → 质检通过", r.returncode == 0, (r.stdout or "")[:300])


# ---------------------------------------------------------------- 5. 纯函数
def test_collect_helpers():
    print("[5] 采集层纯函数（无网络）")
    cases = [("600000", "sh600000"), ("000625", "sz000625"),
             ("113050", "sh113050"), ("128101", "sz128101"),
             ("510000", "sh510000"), ("159001", "sz159001"),
             ("688981", "sh688981"), ("300750", "sz300750"),
             ("899050", "bj899050"), ("sh000001", "sh000001")]
    for raw, want in cases:
        got = collect.to_prefixed(raw)
        ok("to_prefixed %s → %s" % (raw, want), got == want, got)

    try:
        collect.to_prefixed("ABC")
        ok("非法代码应抛错", False, "未抛错")
    except ValueError:
        ok("非法代码应抛错", True)

    allow, ban = ["main", "etf"], ["688", "300", "301"]
    ok("主板可买", collect.is_board_ok("600000", allow, ban) is True)
    ok("创业板不可买", collect.is_board_ok("300750", allow, ban) is False)
    ok("科创板不可买", collect.is_board_ok("688981", allow, ban) is False)
    ok("ETF 可买", collect.is_board_ok("510000", allow, ban) is True)
    # 转债形态不认识时返回 None，绝不能默认放行成 True
    ok("转债返回 None（不误放行）", collect.is_board_ok("113050", allow, ban) is None)

    ok("parse_qt_ts 正常解析",
       collect.parse_qt_ts("20261111143603") ==
       ("2026-11-11T14:36:03+08:00", "2026-11-11"))
    ok("parse_qt_ts 空值 → (None, None)", collect.parse_qt_ts("") == (None, None))
    ok("parse_qt_ts 脏值 → (None, None)", collect.parse_qt_ts("2026-ab") == (None, None))

    # _date_of 必须认三种真实格式：腾讯 14 位、新浪美股/商品横杠、新浪港股斜杠
    for raw, want in (("20261116153548", "2026-11-16"),
                      ("2026-11-14 05:43:43", "2026-11-14"),
                      ("2026/11/16 15:35:48", "2026-11-16"),
                      ("2026-11-16", "2026-11-16"),
                      ("2026/1/6 09:03:00", "2026-01-06")):
        ok("_date_of %s → %s" % (raw, want), collect._date_of(raw) == want, collect._date_of(raw))
    for raw in ("15:35:48", "", None, "2026-ab-16"):
        ok("_date_of 脏值 %r → None" % (raw,), collect._date_of(raw) is None, collect._date_of(raw))

    # 商品 quote_ts 必须带日期（只取 f[6] 会丢掉日期，下游停更检查看不到商品这一路）
    hf = ["88.785", "", "", "", "89.5", "88.1", "15:35:48", "88.20", "88.5",
          "", "", "", "2026-11-16", "WTI原油"]
    row = collect.Collector("2026-11-16")._parse_sina_quote("hf_CL", "WTI原油", hf)
    ok("商品 quote_ts 已拼上日期", row["quote_ts"] == "2026-11-16 15:35:48", row["quote_ts"])
    ok("商品 quote_ts 可被 _date_of 解析", collect._date_of(row["quote_ts"]) == "2026-11-16")
    hf_old = hf[:12] + []                       # 旧返回：没有 f[12]
    row2 = collect.Collector("2026-11-16")._parse_sina_quote("hf_CL", "WTI原油", hf_old[:13])
    ok("商品旧返回（无 f[12]）不崩、退回纯时间",
       row2["quote_ts"] == "15:35:48" or row2["quote_ts"] is None, row2["quote_ts"])

    ok("09:03 → 盘前", "盘前" in generate_report.session_label(
        {"snapshot_ts": "2026-11-11T09:03:00+08:00"}))
    ok("14:36 → 盘中", "盘中" in generate_report.session_label(
        {"snapshot_ts": "2026-11-11T14:36:00+08:00"}))
    ok("16:10 → 盘后", "盘后" in generate_report.session_label(
        {"snapshot_ts": "2026-11-11T16:10:00+08:00"}))
    ok("无快照时间 → 时段未定", generate_report.session_label({}) == "时段未定")


# ---------------------------------------------------------------- 6. 离线样本
def test_offline_fixture(tmp):
    print("[6] 离线样本回归（采集真实返回固化而成）")
    src = os.path.join(ROOT, "tests", "fixtures", "daily_live_sample.json")
    rep = os.path.join(tmp, "fixture.md")
    r = run([sys.executable, "generate_report.py", "--input", src,
             "--holdings", os.path.join(EXAMPLES, "holdings.example.json"),
             "--ledger", os.path.join(EXAMPLES, "ledger.example.json"),
             "--out", rep])
    ok("离线样本渲染成功", r.returncode == 0, r.stderr[:200])
    t = open(rep, encoding="utf-8").read()
    sec4 = t[t.find("## 第四节"):t.find("## 第五节")]
    # 关键回归：持仓必须用采集到的 close，而不是配置文件的静态 price
    ok("持仓用实时价 10.22（非配置价 10.50）", "10.22" in sec4 and "10.50" not in sec4,
       sec4[:200].replace("\n", " "))
    ok("浮盈亏按实时价重算 -7.09%", "-7.09%" in sec4, sec4[:200].replace("\n", " "))
    ok("均线已填充（MA5 10.08）", "10.08" in sec4)
    ok("数据源披露含外盘来源", "sina_hq" in t)
    ok("数据源披露含派生口径", "派生口径" in t)
    ok("标题按时段定性为盘中快照", "盘中快照" in t)
    ok("3.1 表头用「最新」而非「收盘」", "| 指数 | 最新 |" in t)



def test_determinism(tmp):
    print("[4] 数据层确定性（同输入 → 同字节）")
    daily = os.path.join(tmp, "daily.json")
    a = os.path.join(tmp, "a.md")
    b = os.path.join(tmp, "b.md")
    for out in (a, b):
        run([sys.executable, "generate_report.py", "--input", daily,
             "--holdings", os.path.join(EXAMPLES, "holdings.example.json"),
             "--ledger", os.path.join(EXAMPLES, "ledger.example.json"), "--out", out])
    ha = hashlib.sha256(open(a, "rb").read()).hexdigest()
    hb = hashlib.sha256(open(b, "rb").read()).hexdigest()
    ok("两次渲染 sha256 一致", ha == hb, "%s vs %s" % (ha[:12], hb[:12]))


# ---------------------------------------------------------------- 7. 口径哨兵
def _payload(pct=1.23, ovs_ts="2026-11-14 05:43:43"):
    """造一份最小 payload：两市成交额 ≈1.48 万亿，指数快照为当日 2026-11-16。"""
    return {
        "meta": {"date": "2026-11-16"},
        "indices": [{"code": "sh000001", "amount": 7.06e11, "pct": pct,
                     "snapshot_raw": "20261116150000"},
                    {"code": "sz399001", "amount": 7.78e11, "pct": 0.0 if pct == 0 else pct - 0.5,
                     "snapshot_raw": "20261116150000"}],
        "overseas": [{"name": "道琼斯", "pct": 0.4, "quote_ts": ovs_ts}],
        "commodities": [{"name": "WTI原油", "pct": 0.2, "quote_ts": "15:28:43"}],
    }


def _sector_rows(scale=1.0, pages_truncated=False):
    """31 个板块：zljlr / turnover 单位均为万元。scale 注入单位错。"""
    rows = []
    n = 10 if pages_truncated else 31
    per = 1.4837e8 / 31                     # 每板块成交额守恒：截断时总额必然掉
    for i in range(n):
        rows.append({"name": "板块%d" % i, "zljlr": str((3.0 + i) * 1e4 * scale),
                     "turnover": str(per)})
    return rows


def test_canary():
    print("[7] 口径哨兵（离线，取数用桩替换）")
    real_sina, real_sector = collect.sina_listed, collect.sector_funds
    try:
        # -- 正常盘后：四项全过
        collect.sina_listed = lambda: 5578
        collect.sector_funds = lambda: _sector_rows()
        r = collect.canary(_payload(), slot="post")
        ids = {c["id"]: c["status"] for c in r["checks"]}
        ok("盘后正常 → 全过", r["ok"] and not r["violations"], str(ids))
        ok("盘后 U01/U01-cov/U03/U04 均为 pass",
           all(ids.get(k) == "pass" for k in ("U01", "U01-cov", "U03", "U04")), str(ids))

        # -- 验收核心：×10000 单位错必须被拦下
        collect.sector_funds = lambda: _sector_rows(scale=10000.0)
        r = collect.canary(_payload(), slot="post")
        ok("zljlr ×10000 → U01 报警", "U01" in r["violations"], str(r["violations"]))
        ok("zljlr ×10000 → 整体不通过", r["ok"] is False)

        # -- 分页截断：比值可能仍落在区间内，靠覆盖比抓
        collect.sector_funds = lambda: _sector_rows(pages_truncated=True)
        r = collect.canary(_payload(), slot="post")
        ok("板块只取到一页 → U01-cov 报警", "U01-cov" in r["violations"], str(r["violations"]))

        # -- 家数越界
        collect.sector_funds = lambda: _sector_rows()
        collect.sina_listed = lambda: 7000
        r = collect.canary(_payload(), slot="post")
        ok("listed=7000 越界 → U03 报警", "U03" in r["violations"], str(r["violations"]))

        # -- 盘前：没有当日资金流，必须 SKIP，不许 PASS、不许误报
        collect.sina_listed = lambda: 5578
        r = collect.canary(_payload(pct=0.0), slot="pre")
        ids = {c["id"]: c["status"] for c in r["checks"]}
        ok("盘前 U01/U04 为 skip 而非 pass",
           ids.get("U01") == "skip" and ids.get("U04") == "skip", str(ids))
        ok("盘前不产生违规", not r["violations"], str(r["violations"]))
        ok("盘前 U03 仍判 pass", ids.get("U03") == "pass", str(ids))

        # -- U04：快照必须当日 / 涨跌全 0 / 外盘停更
        r = collect.canary(_payload(pct=0.0), slot="post")
        ok("涨跌全为 0 → U04 报警", "U04" in r["violations"], str(r["violations"]))
        p = _payload()
        p["indices"][0]["snapshot_raw"] = "20261113150000"
        p["indices"][1]["snapshot_raw"] = "20261113150000"
        r = collect.canary(p, slot="post")
        ok("指数快照停在 3 天前 → U04 报警", "U04" in r["violations"], str(r["violations"]))
        r = collect.canary(_payload(ovs_ts="2026-11-05 05:43:43"), slot="post")
        ok("外盘停更（早 11 天）→ U04 报警", "U04" in r["violations"], str(r["violations"]))
        r = collect.canary(_payload(ovs_ts="2026-11-14 05:43:43"), slot="post")
        ok("外盘隔夜 2 天属正常 → U04 不报警", "U04" not in r["violations"], str(r["violations"]))

        # -- U06 板块名可读性：两种乱码形态 + 不误杀正常名
        p = _payload()
        p["sectors"] = {"hy": [{"name": "食品饮料", "zljlr": "1e4", "turnover": "1e5"},
                               {"name": "CPO", "zljlr": "1e4", "turnover": "1e5"},
                               {"name": "AI算力", "zljlr": "1e4", "turnover": "1e5"}], "gn": []}
        r = collect.canary(p, slot="post")
        ids = {c["id"]: c["status"] for c in r["checks"]}
        ok("正常板块名 → U06 pass（不误杀中英文）", ids.get("U06") == "pass", str(ids))
        ok("无 sector_name_repaired → 不出 U06-fix", "U06-fix" not in ids, str(ids))

        p["sectors"] = {"hy": [{"name": "瀹剁敤鐢靛櫒", "zljlr": "1e4", "turnover": "1e5"}], "gn": []}
        r = collect.canary(p, slot="post")
        ok("可还原乱码（家用电器）→ U06 报警", "U06" in r["violations"], str(r["violations"]))

        p["sectors"] = {"hy": [{"name": "椋熷搧楗�鏂�", "zljlr": "1e4", "turnover": "1e5"}], "gn": []}
        r = collect.canary(p, slot="post")
        ok("含 U+FFFD 的不可逆乱码 → U06 报警", "U06" in r["violations"], str(r["violations"]))

        p["sectors"] = {"hy": [], "gn": []}
        r = collect.canary(p, slot="post")
        ok("无板块名 → U06 skip 而非 pass",
           {c["id"]: c["status"] for c in r["checks"]}.get("U06") == "skip",
           str(r["violations"]))
        ok("U06 skip 不产生违规", not r["violations"], str(r["violations"]))

        p = _payload()
        p["sectors"] = {"hy": [{"name": "食品饮料", "zljlr": "1e4", "turnover": "1e5"}], "gn": []}
        p["meta"] = {"date": "2026-11-16", "sector_name_repaired": 19}
        r = collect.canary(p, slot="post")
        ok("适配器报告还原过 19 条 → U06-fix 报警（根因未修）",
           "U06-fix" in r["violations"], str(r["violations"]))
        p["meta"] = {"date": "2026-11-16", "sector_name_repaired": 0}
        r = collect.canary(p, slot="post")
        ok("还原数 0 → 不出 U06-fix", "U06-fix" not in r["violations"], str(r["violations"]))

        # 判据本身：正常名不得被误判（这是 U06 唯一的假阳性来源）
        ok("_looks_mojibake 正常中文名 → False",
           collect._looks_mojibake("食品饮料") is False)
        ok("_looks_mojibake 纯英文名 → False", collect._looks_mojibake("CPO") is False)
        ok("_looks_mojibake 空串 → False", collect._looks_mojibake("") is False)
        ok("_looks_mojibake 乱码 → True", collect._looks_mojibake("瀹剁敤鐢靛櫒") is True)
        # 反向陷阱：正常名的 GBK 字节恰好是合法 UTF-8（煤炭 → ú̿），不得判为乱码
        ok("_looks_mojibake 「煤炭」→ False（GBK 字节凑巧合法 UTF-8）",
           collect._looks_mojibake("煤炭") is False)

        # -- 取数失败 ≠ 口径错：记 error，不进 violations
        def boom():
            raise RuntimeError("模拟接口超时")
        collect.sina_listed = boom
        collect.sector_funds = boom
        r = collect.canary(_payload(), slot="post")
        ok("取数失败记 error 不入 violations",
           r["errors"] and not r["violations"], str(r["errors"]))
        # -- fetch=False 也不许静默放行（测试桩不能变成假通过）
        r = collect.canary(_payload(), slot="post", fetch=False)
        ok("fetch=False 不放行（记 error）", bool(r["errors"]), str(r["errors"]))

        # -- payload 自带数据：即使 fetch=False 也必须能判（生产线接入靠这个）
        p = _payload()
        p["sectors"] = {"hy": _sector_rows(), "gn": []}
        p["meta"] = {"listed": 5578}
        r = collect.canary(p, slot="post", fetch=False)
        ids = {c["id"]: c["status"] for c in r["checks"]}
        ok("payload 自带数据 + fetch=False 仍判 U01/U03",
           ids.get("U01") == "pass" and ids.get("U03") == "pass", str(ids))
        ok("payload 优先时 no errors", not r["errors"], str(r["errors"]))
        ok("明细标注数据来源=payload",
           all("payload" in c["detail"] for c in r["checks"]
               if c["id"] in ("U01", "U03")), str([c["detail"] for c in r["checks"]]))

        # -- 生产线最常见的错法：单位错发生在 payload 里，而不是接口里
        p2 = _payload()
        p2["sectors"] = {"hy": _sector_rows(scale=10000.0), "gn": []}
        r = collect.canary(p2, slot="post", fetch=False)
        ok("payload 内 zljlr×10000 → U01 报警（纯离线可复现）",
           "U01" in r["violations"], str(r["violations"]))

        # -- 分页截断：只有 10 个板块，U01 比值照样合规，必须靠 U01-cov 抓
        p3 = _payload()
        p3["sectors"] = {"hy": _sector_rows(pages_truncated=True), "gn": []}
        r = collect.canary(p3, slot="post", fetch=False)
        ok("payload 板块只有 10 个（分页截断）→ U01-cov 报警",
           "U01-cov" in r["violations"], str(r["violations"]))
    finally:
        collect.sina_listed, collect.sector_funds = real_sina, real_sector

    # -- 报告渲染：违规要说「不可信」，未运行要说「未校验」
    bad = {"slot": "post", "ok": False, "violations": ["U01"], "errors": [],
           "checks": [{"id": "U01", "status": "fail", "detail": "比值 457 越界", "value": 457}]}
    md = generate_report.render_canary(bad)
    ok("违规渲染含「不可信」", "不可信" in md, md[:80])
    md = generate_report.render_canary(
        {"slot": "pre", "ok": True, "violations": [], "errors": [],
         "checks": [{"id": "U01", "status": "skip", "detail": "盘前无当日资金流"}]})
    ok("SKIP 渲染显式标「不计为通过」", "不计为通过" in md, md[:120])
    ok("未运行渲染提示「未经量级校验」",
       "未经量级校验" in generate_report.render_canary(None))
    # 只有名称类违规时，不许套用「数据层不可信/结论不得采纳」的重话
    soft = {"slot": "post", "ok": False, "violations": ["U06"], "errors": [],
            "checks": [{"id": "U06", "status": "fail", "detail": "板块名 12/31 条不可读"}]}
    md = generate_report.render_canary(soft)
    ok("仅 U06 违规 → 标语为「板块名乱码」", "板块名乱码" in md, md[:80])
    ok("仅 U06 违规 → 不说「结论不得采纳」", "结论不得采纳" not in md, md[:80])
    mix = {"slot": "post", "ok": False, "violations": ["U01", "U06"], "errors": [],
           "checks": [{"id": "U01", "status": "fail", "detail": "比值 457 越界"},
                      {"id": "U06", "status": "fail", "detail": "板块名乱码"}]}
    ok("U01+U06 同时违规 → 仍按量级告警（不可信）",
       "不可信" in generate_report.render_canary(mix), generate_report.render_canary(mix)[:80])


def test_canary_cli(tmp):
    """独立入口：给「不走 collect.py」的流水线用。离线，--no-fetch 不联网。"""
    print("[8] 口径哨兵独立入口 canary.py")
    p_ok = os.path.join(tmp, "p_ok.json")
    p_bad = os.path.join(tmp, "p_bad.json")
    for path, payload in ((p_ok, _payload()), (p_bad, _payload(pct=0.0))):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)

    r = run([sys.executable, "canary.py", "--input", p_ok, "--slot", "post",
             "--no-fetch", "--write-back"])
    ok("canary.py --no-fetch 记 error 不误判为通过 → 退出码 4", r.returncode == 4,
       "rc=%d %s" % (r.returncode, (r.stdout or "")[-200:]))
    with open(p_ok, encoding="utf-8") as f:
        back = json.load(f)
    ok("--write-back 把结果写进 payload['canary']", bool(back.get("canary")))
    ok("写回结果可被报告渲染（含 SKIP/取数失败文案）",
       "未判定" in generate_report.render_canary(back["canary"]))

    r = run([sys.executable, "canary.py", "--input", p_bad, "--slot", "post", "--no-fetch"])
    ok("涨跌全 0 → canary.py 退出码 3（违规优先于取数失败）", r.returncode == 3,
       "rc=%d %s" % (r.returncode, (r.stdout or "")[-200:]))

    r = run([sys.executable, "canary.py", "--input", os.path.join(tmp, "nope.json")])
    ok("文件不存在 → 退出码 2", r.returncode == 2, "rc=%d" % r.returncode)


def _hist(vals, key="fund_over_turnover", slot="post"):
    """造历史记录。只造一个键，够验分位逻辑。"""
    return [{"ts": "2026-11-01T15:30:00", "date": "2026-11-01", "slot": slot,
             "values": {key: v}, "violations": []} for v in vals]


def test_canary_history(tmp):
    """P2：实测值累积 + 分位软带。核心不是「能出软带」，而是「软带越不了硬带」。"""
    print("[9] 哨兵实测值累积与分位软带（P2）")
    hard = collect.CANARY_BANDS["fund_over_turnover"]

    ok("_pctile 中位数", abs(collect._pctile([1.0, 2.0, 3.0], 0.5) - 2.0) < 1e-9)
    ok("_pctile 单样本不炸", collect._pctile([5.0], 0.99) == 5.0)
    ok("_pctile 空 → None", collect._pctile([], 0.5) is None)

    band, meta = collect.adaptive_band("U01", hard, _hist([0.03] * 10))
    ok("样本 10 期（<%d）不出软带" % collect.HISTORY_MIN, band is None, str(meta))

    band, meta = collect.adaptive_band("U01", hard, _hist([0.02 + i * 0.0004 for i in range(30)]))
    ok("样本 30 期 → 出软带", band is not None, str(meta))
    ok("软带下界不低于硬带下界（只收窄）", band[0] >= hard[0], str(band))
    ok("软带上界不高于硬带上界（只收窄）", band[1] <= hard[1], str(band))

    # 关键：历史里混进离谱值，也不能把硬带撑开 —— 否则 ×10000 能大摇大摆走正门
    b2, _ = collect.adaptive_band("U01", hard, _hist([0.0001] * 10 + [5.0] * 10))
    ok("历史漂移不能撑开硬带（分位被硬带夹住）",
       b2 is None or (b2[0] >= hard[0] and b2[1] <= hard[1]), str(b2))

    # ---- 软带生效：比值落在硬带内、却偏离分位带 → warn，且不算违规 ----
    p = _payload()
    p["meta"] = {"date": "2026-11-16", "listed": 5578}
    p["sectors"] = {"hy": _sector_rows(), "gn": []}
    r = collect.canary(p, slot="post", fetch=False)
    ids = {c["id"]: c["status"] for c in r["checks"]}
    ok("不传 history → 只用硬带，U01 pass（可重复）", ids.get("U01") == "pass", str(ids))
    ok("不传 history → 无 warns 字段值", not r.get("warns"), str(r.get("warns")))

    # 历史区间压窄（0.020–0.0316），当前比值约 0.0376 → 必然落在软带外
    hist_lo = _hist([0.020 + i * 0.0004 for i in range(20)])
    r = collect.canary(p, slot="post", fetch=False, history=hist_lo)
    ids = {c["id"]: c["status"] for c in r["checks"]}
    ok("比值偏离分位带 → U01 记 warn", ids.get("U01") == "warn", str(ids))
    ok("warn 不计入违规（退出码仍为 0）", not r["violations"], str(r["violations"]))
    ok("warn 进入 warns 列表", r.get("warns") == ["U01"], str(r.get("warns")))
    ok("warn 文案说清「量级没错、需人工确认」",
       "量级没错" in [c for c in r["checks"] if c["id"] == "U01"][0]["detail"]
       and "人工确认" in [c for c in r["checks"] if c["id"] == "U01"][0]["detail"])
    _rendered = generate_report.render_canary(r)
    ok("warn 在报告里写成「偏离区间」而非「违规」", "偏离区间" in _rendered)
    ok("warn 不触发「结论不得采纳」", "不得采纳" not in _rendered, _rendered[:120])

    # ---- 软带再宽也不能放过 ×10000 ----
    p_bad = _payload()
    p_bad["meta"] = {"date": "2026-11-16", "listed": 5578}
    p_bad["sectors"] = {"hy": _sector_rows(scale=10000.0), "gn": []}
    r = collect.canary(p_bad, slot="post", fetch=False, history=hist_lo)
    ok("有软带时 ×10000 仍判 fail", "U01" in r["violations"], str(r["violations"]))

    # ---- 记录：只收 pass/warn，违规期不污染基线 ----
    ok("违规期的错值不进累积", collect.canary_record(r)["values"].get("fund_over_turnover") is None,
       str(collect.canary_record(r)["values"]))

    hp = os.path.join(tmp, "canary_history.jsonl")
    rec = {"ts": "2026-11-18T15:30:00", "date": "2026-11-18", "slot": "post",
           "values": {"fund_over_turnover": 0.04}, "violations": []}
    ok("首次追加成功", collect.append_canary_history(rec, hp) is True)
    ok("同 date+slot+数值重复追加被跳过",
       collect.append_canary_history(dict(rec), hp) is False)
    ok("不同时段照常追加", collect.append_canary_history(dict(rec, slot="intra"), hp) is True)
    ok("历史文件读到 2 行", len(collect.load_canary_history(hp)) == 2,
       str(len(collect.load_canary_history(hp))))
    ok("历史文件不存在 → 空列表不炸",
       collect.load_canary_history(os.path.join(tmp, "nope.jsonl")) == [])


# ---------------------------------------------------------------- 8. v0.6 采集三件套
def test_collect_v06(tmp):
    print("[8] v0.6 采集：板块 / 广度 / 资讯 / build 接线")

    # -- 板块单位契约：万元必须原样保留，canary 判 U01 时自己 ×1e4
    row = collect.norm_sector_row({"name": "银行", "zljlr": "-91318.37",
                                   "turnover": "2616547", "zdf_d5": "3.08"})
    ok("板块 zljlr 转 float 且保持万元", row["zljlr"] == -91318.37, str(row["zljlr"]))
    ok("板块 turnover 转 float（万元）", row["turnover"] == 2616547.0)
    ok("板块百分数字段不被再放大", row["zdf_d5"] == 3.08, str(row["zdf_d5"]))
    ok("板块名字原样保留", row["name"] == "银行")
    ok("板块缺字段不凭空造", "zdf_d20" not in collect.norm_sector_row({"name": "x"}))

    # -- 广度：有效样本 / 缺失 / 占比口径
    pages = [[{"f3": 1.2}, {"f3": -0.5}, {"f3": 0}, {"f3": "-"}],
             [{"f3": None}, {"f3": 2.0}]]
    br = collect.parse_breadth(pages)
    ok("广度四项之和 == 总数",
       br["up"] + br["down"] + br["flat"] + br["missing"] == br["listed_total"], str(br))
    ok("广度 up/down/flat 计数正确", (br["up"], br["down"], br["flat"]) == (2, 1, 1), str(br))
    ok("广度无报价样本计入 missing", br["missing"] == 2, str(br["missing"]))
    ok("广度占比按有效样本算（2/4）", br["up_ratio_valid"] == 0.5, str(br["up_ratio_valid"]))
    ok("广度空页不炸", collect.parse_breadth([])["valid_total"] == 0)
    ok("广度零有效样本 → 占比 None（不是 0）",
       collect.parse_breadth([[{"f3": "-"}]])["up_ratio_valid"] is None)

    # -- 东财 diff 两种形态（list / dict）+ 空返回 + 单页抖动容错
    real_get = collect.http_get
    try:
        collect.http_get = lambda *a, **k: json.dumps(
            {"data": {"diff": {"1": {"f3": -1.0}, "0": {"f3": 2.0}}}})
        pages, bad = collect.fetch_breadth_pages()
        ok("东财 diff 为 dict 时按序号还原",
           bool(pages) and pages[0][0]["f3"] == 2.0, str(pages)[:80])
        ok("成功路径无坏页", bad == [], str(bad))
        collect.http_get = lambda *a, **k: json.dumps({"data": {"diff": []}})
        ok("东财空 diff → 空页列表", collect.fetch_breadth_pages() == ([], []))

        # 第 2 页抖一次：应跳过并继续，坏页号回传（不能整份作废）
        state = {"n": 0}
        def flaky(url, *a, **k):
            state["n"] += 1
            if state["n"] == 2:
                raise RuntimeError("瞬时抖动")
            return json.dumps({"data": {"diff": [{"f3": 1.0} for _ in range(100)]}})
        collect.http_get = flaky
        pages, bad = collect.fetch_breadth_pages(max_pages=3)
        ok("单页抖动不废整份", bad == [2] and len(pages) == 2, "bad=%s pages=%d" % (bad, len(pages)))

        # 连续 3 页全坏：超过 max_fail 必须抛（真限流要降级，不能假装 partial）
        collect.http_get = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("限流"))
        try:
            collect.fetch_breadth_pages(max_fail=2)
            ok("连续坏页超限必须抛异常", False, "未抛")
        except Exception:                               # noqa: BLE001
            ok("连续坏页超限必须抛异常", True)

        # -- 新浪降级源：必须转成 {"f3": changepercent} 好让 parse_breadth 原样复用
        collect.http_get = lambda *a, **k: json.dumps(
            [{"changepercent": 1.5}, {"changepercent": "-"}, {"changepercent": 0}])
        spages, sbad = collect.fetch_breadth_pages_sina()
        ok("新浪降级源转成东财 f3 形状",
           spages == [[{"f3": 1.5}, {"f3": "-"}, {"f3": 0}]], str(spages)[:80])
        ok("新浪降级源无坏页", sbad == [], str(sbad))
        sbr = collect.parse_breadth(spages, 3)
        ok("新浪降级数据能被 parse_breadth 直接统计",
           (sbr["up"], sbr["down"], sbr["flat"]) == (1, 0, 1), str(sbr))
    finally:
        collect.http_get = real_get

    # -- 资讯：去重 / 空标题 / 摘要截断
    news = collect.parse_news({"data": {"list": [
        {"title": "央行公开市场净投放", "showTime": "2026-11-18 09:00:00"},
        {"title": "央行公开市场净投放！", "showTime": "2026-11-18 09:01:00"},
        {"title": "   ", "showTime": "x"},
        {"title": "北向资金净买入", "summary": "a" * 500},
    ]}})
    ok("资讯按标题指纹去重", len(news) == 2, str(len(news)))
    ok("资讯空标题剔除", all(x["title"].strip() for x in news))
    ok("资讯 summary 截到 200", len(news[-1]["summary"]) == 200)

    # -- 广度落盘：按日期命名、status 一并写入
    real_dir = collect.BREADTH_DIR
    try:
        collect.BREADTH_DIR = os.path.join(tmp, "breadth")
        p = collect.write_breadth({"listed": 5579, "up": 1318, "status": "ok"},
                                  "2026-11-18")
        ok("广度落盘按日期命名", bool(p) and p.endswith("20261118.json"), str(p))
        rec = json.load(open(p, encoding="utf-8"))
        ok("落盘带 status（pre/degraded 的日子看得出没数据）", rec["status"] == "ok")
        ok("落盘保留全部计数字段", "valid_total" in rec and "missing" in rec)
        ok("落盘保留 source（降级换源可追溯）", "source" in rec)
    finally:
        collect.BREADTH_DIR = real_dir

    # -- build 接线：三块必须真的进 payload，开关必须真的生效
    class Fake(collect.Collector):
        def collect_indices(self, light=False):
            return [{"code": "sh000001", "amount": 7.06e11, "pct": 1.0,
                     "snapshot_raw": "20261118150000"}]

        def collect_overseas(self):
            return []

        def collect_commodities(self):
            return []

        def collect_portfolio(self, h, w):
            return [], []

        def collect_regime(self, indices):
            return {}

        def collect_sectors(self, boards=("hy", "gn")):
            return {"hy": [{"name": "银行", "zljlr": 1.0}], "gn": []}

        def collect_breadth(self, slot=None):
            return {"status": "pre", "listed": 5579}

        def collect_news(self, limit=40):
            return [{"title": "t"}]

    p = Fake("2026-11-18").build(None, None, False, slot="pre")
    ok("build 接上 sectors", len(p["sectors"]["hy"]) == 1)
    ok("build 接上 breadth 并写进 meta.listed", p["meta"]["listed"] == 5579)
    ok("build 接上 news", len(p["news"]) == 1)
    # 断言跟常量走，不再写死版本号：写死的话每次升 schema 都要手改一遍测试，
    # 而且漏改时测试报的是「版本不对」，看起来像功能坏了（0.6→0.7 就这么发生过一次）
    ok("schema 与常量一致（≥0.6）",
       p["meta"]["schema_version"] == collect.SCHEMA_VERSION
       and tuple(map(int, collect.SCHEMA_VERSION.split("."))) >= (0, 6),
       "%s vs %s" % (p["meta"]["schema_version"], collect.SCHEMA_VERSION))

    # -- light 模式（--breadth-only）：盘中链路专用，只采指数+广度
    pl = Fake("2026-11-18").build(None, None, False, with_sectors=False,
                                  with_breadth=True, with_news=False,
                                  slot="intra", light=True)
    ok("light 模式标记进 meta", pl["meta"].get("light") is True)
    ok("light 模式不因缺外盘/商品判 degraded", pl["meta"]["status"] == "ok",
       str(pl["meta"]["status"]))
    ok("light 模式仍采指数（U01 要成交额作分母）", len(pl["indices"]) == 1)
    ok("light 模式跳过板块与资讯", pl["sectors"]["gn"] == [] and pl["news"] == [])
    ok("light 模式把跳过项写进 missing（不静默）",
       {m["item"] for m in pl["missing"]} >= {"overseas", "commodities"},
       str([m["item"] for m in pl["missing"]]))

    # -- 降级链：东财失败 → 新浪整体换源；新浪全平盘必须判不可用
    real_dir = collect.BREADTH_DIR
    real_fns = (collect.fetch_breadth_pages, collect.fetch_breadth_pages_sina,
                collect.sina_listed)
    try:
        collect.BREADTH_DIR = os.path.join(tmp, "breadth_deg")
        collect.sina_listed = lambda: 2
        collect.fetch_breadth_pages = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("东财限流"))

        collect.fetch_breadth_pages_sina = lambda *a, **k: ([[{"f3": 1.5}, {"f3": -0.8}]], [])
        br = collect.Collector("2026-11-24").collect_breadth("intra")
        # 样本仅 2 条会触发 valid_total<4000 的 partial，这里只验「换源 + 统计」两件事
        ok("东财失败自动整体降级新浪",
           br["source"] == "sina_hs_a" and br["status"] in ("ok", "partial"),
           "source=%s status=%s" % (br.get("source"), br.get("status")))
        ok("降级后仍统计涨跌", (br["up"], br["down"]) == (1, 1), str(br)[:80])

        collect.fetch_breadth_pages_sina = lambda *a, **k: ([[{"f3": 0}, {"f3": 0}]], [])
        c2 = collect.Collector("2026-11-24")
        br2 = c2.collect_breadth("intra")
        ok("新浪全平盘判 degraded（不写 0 涨 0 跌）",
           br2["status"] == "degraded" and br2["up"] is None, str(br2)[:110])
        ok("新浪全平盘写进 missing（不静默）",
           any(m["item"] == "breadth.updown" for m in c2.missing))
    finally:
        collect.BREADTH_DIR = real_dir
        (collect.fetch_breadth_pages, collect.fetch_breadth_pages_sina,
         collect.sina_listed) = real_fns

    p = Fake("2026-11-18").build(None, None, False, with_sectors=False,
                                 with_breadth=False, with_news=False, slot="pre")
    ok("--no-sectors → 空列表但结构仍在", p["sectors"] == {"hy": [], "gn": []})
    ok("--no-breadth → 空 dict", p["breadth"] == {})
    ok("--no-breadth → meta.listed 为 None（不编数）", p["meta"]["listed"] is None)
    ok("--no-news → 空列表", p["news"] == [])


def test_news_sectors(tmp):
    print("[10] 资讯锚点 + 板块字段契约 + 质检豁免")
    gr = generate_report

    # -- 板块 pct 契约：腾讯原字段叫 zdf，报告读 pct。collect.py 这条路曾漏掉映射，
    #    结果 11-19~11-24 四期报告的 3.2「当日涨跌」整列为空，还把质检的缺失红线打出来。
    r = collect.norm_sector_row({"name": "电子", "zdf": "0.0", "zljlr": "1"})
    ok("norm_sector_row 由 zdf 派生 pct（0 不能被当缺失）", r.get("pct") == 0.0, str(r))
    r2 = collect.norm_sector_row({"name": "电子", "zdf": -1.5, "pct": 9.9})
    ok("已有 pct 不被 zdf 覆盖", r2["pct"] == 9.9, str(r2))
    ok("_sector_pct 回退 zdf（兼容修复前的 payload）",
       gr._sector_pct({"zdf": -2.0}) == -2.0 and gr._sector_pct({"pct": 0.0, "zdf": -2.0}) == 0.0)

    # -- 盘前全零：那是「没成交」，不是「零流入」
    zero = [{"name": "甲", "pct": 0.0, "zljlr": 0.0, "zljlr_d5": -1, "zljlr_d20": -2}]
    ztxt = gr.render_sectors(zero)
    ok("盘前板块全零 → 明示不得判断资金流向",
       "盘前未成交" in ztxt and "零流入" in ztxt, ztxt[:90])
    live = [{"name": "乙", "pct": 1.2, "zljlr": 5e4, "zljlr_d5": 1, "zljlr_d20": 2},
            {"name": "甲", "pct": 0.3, "zljlr": -2e4, "zljlr_d5": 1, "zljlr_d20": 2}]
    ltxt = gr.render_sectors(live)
    ok("板块按主力净流入降序（腾讯原始是价格序）",
       ltxt.index("| 乙 |") < ltxt.index("| 甲 |"), ltxt[:160])
    ok("非全零时不打盘前警示", "盘前未成交" not in ltxt)

    # -- 资讯锚点
    empty = gr.render_news([])
    ok("无资讯时给明确说明而非空表", "未采集" in empty and "|" not in empty, empty[:60])
    news = [{"title": "乙条|含竖线", "time": "2026-11-24 09:00:00", "media": "甲社"},
            {"title": "甲条", "time": "2026-11-24 10:30:00", "media": "乙社"},
            {"title": "丙条", "time": "2026-11-23 23:10:00", "media": "丙社"}]
    cut = gr.render_news(news, date="2026-11-24", limit=2)
    ok("资讯按时间倒序 + limit 截断（最旧的被裁掉）",
       "甲条" in cut and "乙条" in cut and "丙条" not in cut
       and cut.index("甲条") < cut.index("乙条"), cut[:160])
    ok("同日只写时刻", "| 10:30 |" in cut, cut[:120])
    full = gr.render_news(news, date="2026-11-24", limit=9)
    ok("标题竖线被替换，表格列数不被破坏",
       all(ln.count("|") == 4 for ln in full.split("\n") if ln.startswith("| ")), full[:200])
    ok("跨日条目带月日（防止被读成今天）", "11-23 23:10" in full, full[:200])

    # -- AI 命中：只做关键词，英文必须词边界（said / retail 不能命中 AI）
    ok("AI 词边界：said 不命中", not gr._ai_hit("Fed said rates stay put"))
    ok("AI 命中：中文关键词与 AI coding",
       gr._ai_hit("国产大模型发布") and gr._ai_hit("AI coding 工具开始收费"))
    hit = gr.render_ai_anchor([{"title": "具身智能融资", "time": "2026-11-24 08:00:00", "media": "x"},
                               {"title": "地方债发行", "time": "2026-11-24 07:00:00", "media": "y"}])
    ok("AI 锚点只列命中项", "具身智能" in hit and "地方债" not in hit, hit[:150])
    ok("无命中时明说，不硬凑",
       "无 AI 关键词命中" in gr.render_ai_anchor([{"title": "地方债发行"}]))

    # -- 质检：资讯块内是采集原文，「不久后」是别人的措辞，不该判模型违规
    src = os.path.join(tmp, "news_daily.json")
    rep = os.path.join(tmp, "news_report.md")
    run([sys.executable, "collect.py", "--date", "2026-01-15", "--skeleton", "--out",
         os.path.join(tmp, "daily.json")])
    payload = json.load(open(full_payload(tmp), encoding="utf-8"))
    payload["news"] = [{"title": "某部委表示将于不久后出台配套细则",
                        "time": "2026-01-15 08:30:00", "media": "示例社"}]
    open(src, "w", encoding="utf-8").write(json.dumps(payload, ensure_ascii=False, indent=2))

    r = run([sys.executable, "generate_report.py", "--input", src,
             "--holdings", os.path.join(EXAMPLES, "holdings.example.json"),
             "--ledger", os.path.join(EXAMPLES, "ledger.example.json"), "--out", rep])
    ok("含资讯的报告渲染成功", r.returncode == 0, r.stderr[:200])
    text = fill_slots(open(rep, encoding="utf-8").read())
    ok("报告锁进资讯块", gr.NEWS_BLOCK_BEGIN in text and gr.NEWS_BLOCK_END in text)
    open(rep, "w", encoding="utf-8").write(text)
    r = run([sys.executable, "generate_report.py", "--check", rep])
    ok("资讯原文含「不久后」不影响质检（块内豁免）", r.returncode == 0, (r.stdout or "")[:300])

    # 反向控制：同一个词出现在判断层，必须照旧拦住——否则豁免就把红线一起废了
    open(rep, "w", encoding="utf-8").write(
        text.replace("判断内容占位：s2_market 已填写。", "判断内容占位：s2_market 将于不久后更新。"))
    r = run([sys.executable, "generate_report.py", "--check", rep])
    ok("判断层出现「不久后」仍被判违规（负断言未被削弱）", r.returncode == 1, "实际 %d" % r.returncode)

    # -- 行数预算：40 条资讯不能把报告顶出 220 行上限
    many = [{"title": "示例资讯第 %d 条" % i, "time": "2026-11-24 %02d:%02d:00" % (9 + i // 60, i % 60),
             "media": "示例社"} for i in range(40)]
    nlines = gr.render_news(many, date="2026-11-24").count("\n") + 1
    nrows = sum(1 for ln in gr.render_news(many, date="2026-11-24").split("\n") if ln.startswith("| "))
    ok("40 条资讯仍只渲染 15 条（行数受控）",
       nrows == 16 and nlines <= 24, "表格 %d 行 / 全块 %d 行" % (nrows, nlines))


def test_settle_and_volchg():
    print("[12] 价格口径（settle）/ 量能环比 / 缺失销账（v0.8 新增）")

    # -- settle_price：盘前竞价价必须钉回日K收盘 -------------------------
    # 2026-11-24 的产线实况：09:15:36 取到 000625 的 f[3]=14.10（集合竞价虚拟价），
    # 11-23 真收盘 13.79。报告据此写出「收 14.10（+2.25%）」与错误的浮亏率，
    # 又并列写「离 MA5 只差 0.04 元」—— MA 是日K算的，两条口径混在一张表里。
    c = collect.Collector("2026-11-24")
    pre = {"code": "sz000625", "close": 14.10, "pct": 2.25, "prev_close": 13.80,
           "last_bar": "2026-11-23", "k_last_close": 13.79, "k_prev_close": 13.80,
           "snapshot_raw": "20261124091536"}
    r = c.settle_price(dict(pre))
    ok("盘前 settle_price 把竞价价钉回日K收盘",
       abs(r["close"] - 13.79) < 1e-9, str(r["close"]))
    ok("settle 后 pct 回填为上一交易日涨跌幅",
       r["pct"] == round((13.79 / 13.80 - 1) * 100, 2), str(r["pct"]))
    ok("settle 保留原始竞价价 quote_price",
       r.get("quote_price") == 14.10, str(r.get("quote_price")))
    ok("settle 写 price_basis 留痕",
       "kline(2026-11-23" in str(r.get("price_basis")), str(r.get("price_basis")))

    # 当日 K 已形成（盘中/盘后）→ 一律不动，否则会把真实现价改错
    post = dict(pre, last_bar="2026-11-24", snapshot_raw="20261124150000")
    r2 = c.settle_price(dict(post))
    ok("当日K已形成 → 不回退",
       r2["close"] == 14.10 and "price_basis" not in r2, str(r2["close"]))

    # 日K拿不到 → 不猜（宁可真值可疑，也不要编一个收盘价）
    r3 = c.settle_price({"code": "sz000625", "close": 14.10,
                         "snapshot_raw": "20261124091536"})
    ok("无 last_bar → 原样返回（不猜）",
       r3["close"] == 14.10 and "price_basis" not in r3)

    # k_last_close 缺失时退回 prev_close：不能因此把竞价价留下
    r4 = c.settle_price({"code": "sz000625", "close": 14.10, "prev_close": 13.80,
                         "last_bar": "2026-11-23", "snapshot_raw": "20261124091536"})
    ok("k_last_close 缺失 → 用 prev_close 兜底",
       abs(r4["close"] - 13.80) < 1e-9, str(r4["close"]))

    # -- settle_index：优先复用行内 K，不重复拉网络 ---------------------
    irow = {"code": "sh000001", "close": 3538.95, "pct": 0.0, "prev_close": 3538.95,
            "last_bar": "2026-11-23", "k_last_close": 3538.95,
            "k_prev_close": 3533.79, "snapshot_raw": "20261124091500"}
    real_kline = c.kline
    try:
        def _boom(*a, **k):
            raise RuntimeError("不该再拉 K 线：with_ma 已经拉过了")
        c.kline = _boom
        ri = c.settle_index(dict(irow))
        ok("settle_index 复用行内 K（不重复拉网络）",
           ri.get("price_basis") == "kline(2026-11-23)", str(ri.get("price_basis")))
        ok("settle_index 回填上一交易日 pct",
           ri["pct"] == round((3538.95 / 3533.79 - 1) * 100, 2), str(ri["pct"]))
    finally:
        c.kline = real_kline

    c2 = collect.Collector("2026-11-24")
    real2 = c2.kline
    try:
        c2.kline = lambda *a, **k: [{"date": "2026-11-24", "close": 3550.0}]
        rk = c2.settle_index({"code": "bj899050", "close": 795.38, "pct": 0.0,
                              "snapshot_raw": "20261124091500"})
        ok("不足两根K → 不动（北证50 只回一根时不猜）",
           rk["close"] == 795.38 and "price_basis" not in rk, str(rk["close"]))
    finally:
        c2.kline = real2

    # -- U07：价格口径断言 ----------------------------------------------
    p = _payload()
    p["holdings"], p["watchlist"] = [dict(r)], []      # r = 已经 settle 过的行
    rr = collect.canary(p, slot="pre", fetch=False)
    ids = {x["id"]: x["status"] for x in rr["checks"]}
    ok("settle 后的持仓 → U07 pass", ids.get("U07") == "pass", str(ids))

    p["holdings"] = [dict(pre, close=14.10)]        # 竞价价没回退
    rr = collect.canary(p, slot="pre", fetch=False)
    ok("竞价价未回退 → U07 fail", "U07" in rr["violations"], str(rr["violations"]))
    ok("竞价价未回退 → 整体不通过（退出码 3 的来源）", rr["ok"] is False)

    p["holdings"] = []
    rr = collect.canary(p, slot="pre", fetch=False)
    ids = {x["id"]: x["status"] for x in rr["checks"]}
    ok("无持仓 → U07 skip（不计为通过）", ids.get("U07") == "skip", str(ids))

    # -- 量能环比：两条取数路径必须取到同一对数 --------------------------
    base = [("2026-11-19", 412912755.0), ("2026-11-20", 499711727.0),
            ("2026-11-23", 512192714.0)]
    pair = collect._last_two_full(base, "2026-11-24", intra=False)
    ok("盘前取最后两个完整交易日（11-20→11-23）",
       bool(pair) and pair[0][0] == "2026-11-20" and pair[1][0] == "2026-11-23", str(pair))
    pair = collect._last_two_full(base + [("2026-11-24", 314063258.0)],
                                  "2026-11-24", intra=True)
    ok("盘中砍掉未走完的当日",
       bool(pair) and pair[1][0] == "2026-11-23", str(pair))
    pair = collect._last_two_full(base + [("2026-11-24", 314063258.0)],
                                  "2026-11-24", intra=False)
    ok("盘后保留当日（已走完可比）",
       bool(pair) and pair[1][0] == "2026-11-24", str(pair))
    ok("不足两根 → None（不硬凑）",
       collect._last_two_full(base[:1], "2026-11-24", False) is None)
    ok("0 值行被过滤，不冒充有效交易日",
       collect._last_two_full([("2026-11-20", 0.0), ("2026-11-23", 5.0)],
                              "2026-11-24", False) is None)

    # -- 端到端降级：东财挂 → 腾讯日K，且不许留 missing ------------------
    c4 = collect.Collector("2026-11-24")
    real_em, real_kl = c4.em_amounts, c4.kline
    try:
        def _em_boom(*a, **k):
            raise RuntimeError("push2his Remote end closed")
        c4.em_amounts = _em_boom
        c4.kline = lambda code, n=70: [
            {"date": "2026-11-19", "close": 3577.62, "volume_lot": 412912755.0},
            {"date": "2026-11-20", "close": 3533.79, "volume_lot": 499711727.0},
            {"date": "2026-11-23", "close": 3538.95, "volume_lot": 512192714.0}]
        g = c4.collect_regime([])
        want = round((512192714.0 - 499711727.0) / 499711727.0 * 100, 2)
        ok("降级取 11-20→11-23（不再写死 -2/-3 的错位）",
           g["vol_chg_pct"] == want,
           "实际 %s 期望 %s" % (g["vol_chg_pct"], want))
        ok("降级成功后 missing 里没有 vol_chg（销账）",
           not any(m["item"] == "regime:vol_chg_pct" for m in c4.missing),
           str([m["item"] for m in c4.missing]))
        ok("降级口径写进 derived（痕迹不抹）",
           "腾讯日K" in str(c4.derived.get("vol_chg_ref")), str(c4.derived.get("vol_chg_ref")))
    finally:
        c4.em_amounts, c4.kline = real_em, real_kl

    # -- miss/unmiss：同 item 不堆行，销账留痕 --------------------------
    c3 = collect.Collector("2026-11-24")
    c3.miss("regime:vol_chg_pct", "东财失败")
    c3.miss("regime:vol_chg_pct", "东财再次失败")
    ok("同一缺失项不重复堆行", len(c3.missing) == 1, str(c3.missing))
    ok("重复登记保留最新原因", "再次" in c3.missing[0]["reason"], c3.missing[0]["reason"])
    c3.unmiss("regime:vol_chg_pct", "已降级腾讯日K")
    ok("降级成功后销账", not c3.missing, str(c3.missing))
    ok("销账留下降级痕迹（derived.degraded_notes）",
       c3.derived.get("degraded_notes", {}).get("regime:vol_chg_pct") == "已降级腾讯日K",
       str(c3.derived))
    c3.unmiss("不存在的项", "noop")
    ok("销账不存在的项不写痕迹",
       "不存在的项" not in c3.derived.get("degraded_notes", {}), str(c3.derived))


def _make_xlsx(strings, rows_xml):
    """造一个只有 sharedStrings + sheet1 的最小 xlsx（测试用，不依赖 openpyxl）。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/sharedStrings.xml",
                   "<sst>%s</sst>" % "".join("<si><t>%s</t></si>" % s for s in strings))
        z.writestr("xl/worksheets/sheet1.xml",
                   "<worksheet><sheetData>%s</sheetData></worksheet>" % rows_xml)
    return buf.getvalue()


def test_margin():
    print("\n-- 两融（v0.9 中证数据 xlsx + 交叉校验）--")
    S = ["标题", "统计指标", "融资融券余额情况", "融资余额（亿）",
         "融券余额（亿）", "融资融券余额（亿）"]
    rows = (
        '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" s="3"/><c r="C1" s="3"/></row>'
        '<row r="2"><c r="A2" t="s"><v>1</v></c><c r="B2" s="4"/>'
        '<c r="C2" t="n"><v>46350.0</v></c></row>'
        '<row r="3"><c r="A3" t="s"><v>2</v></c><c r="B3" t="s"><v>3</v></c>'
        '<c r="C3" t="n"><v>21421.83837442</v></c></row>'
        '<row r="4"><c r="A4" s="6"/><c r="B4" t="s"><v>4</v></c>'
        '<c r="C4" t="n"><v>295.87057475</v></c></row>'
        '<row r="5"><c r="A5" s="6"/><c r="B5" t="s"><v>5</v></c>'
        '<c r="C5" t="n"><v>21717.70894917</v></c></row>'
    )
    metrics, day = collect._xlsx_metrics(_make_xlsx(S, rows))
    # 回归锁：A4/A5 是自闭合空单元格，不先剔掉就会把 B4/B5 的标签连同 C 列的值
    # 一起吞掉，融券余额与两融余额被解析成 0（2026-11-25 第一版正是这个错）。
    ok("xlsx 自闭合空格不吞邻格：融资余额", abs(metrics.get("融资余额（亿）", 0)
                                       - 21421.83837442) < 1e-6, str(metrics))
    ok("xlsx 自闭合空格不吞邻格：融券余额", abs(metrics.get("融券余额（亿）", 0)
                                       - 295.87057475) < 1e-6, str(metrics))
    ok("xlsx 自闭合空格不吞邻格：两融余额", abs(metrics.get("融资融券余额（亿）", 0)
                                       - 21717.70894917) < 1e-6, str(metrics))
    ok("xlsx C2 日期序列号 → 数据日期", day == "2026-11-24", str(day))

    DAYS = {"u24": {"rz": 21421.84, "rq": 295.87, "total": 21717.71, "day": "2026-11-24"},
            "u23": {"rz": 21419.23, "rq": 292.07, "total": 21711.30, "day": "2026-11-23"}}

    def mk(pairs, sz_rz=10154.94):
        c = collect.Collector("2026-11-25")
        c.csdata_days = lambda: pairs
        c.csdata_margin = lambda u: dict(DAYS[u])
        c.szse_margin = lambda d: {"rz": sz_rz, "rq": 105.46, "total": 10260.41}
        out = {"margin_chg": None}
        c.collect_margin(out)
        return c, out

    c, out = mk([("2026-11-24", "u24"), ("2026-11-23", "u23")])
    ok("正常：两融日变动 = +6.41 亿", out.get("margin_chg") == 6.41, str(out))
    ok("正常：口径写明是两融余额", "两融余额" in (out.get("margin_basis") or ""), str(out))
    ok("正常：明细带两个日期与恒等三行",
       (out.get("margin_detail") or {}).get("dates") == ["2026-11-24", "2026-11-23"],
       str(out.get("margin_detail")))
    ok("正常：不留 missing", not [m for m in c.missing if m["item"] == "regime:margin_chg"],
       str(c.missing))
    ok("正常：source 留痕", "csdata" in (c.sources.get("margin") or ""), str(c.sources))

    # 恒等式：融资 + 融券 必须等于两融余额，差 >1 亿判为「三行不同天/不同口径」
    bad = dict(DAYS["u24"], rq=0.0)
    c2 = collect.Collector("2026-11-25")
    c2.csdata_days = lambda: [("2026-11-24", "u24"), ("2026-11-23", "u23")]
    c2.csdata_margin = lambda u: dict(bad if u == "u24" else DAYS[u])
    c2.szse_margin = lambda d: {"rz": 10154.94}
    out2 = {"margin_chg": None}
    c2.collect_margin(out2)
    ok("恒等式破 → 不出数", out2.get("margin_chg") is None, str(out2))
    ok("恒等式破 → 登记 missing",
       any("恒等式" in m["reason"] for m in c2.missing), str(c2.missing))

    # 文件内日期 ≠ 索引日期：宁可不出数，也不能把变动算错一天
    drifted = dict(DAYS["u24"], day="2026-11-21")
    c3 = collect.Collector("2026-11-25")
    c3.csdata_days = lambda: [("2026-11-24", "u24"), ("2026-11-23", "u23")]
    c3.csdata_margin = lambda u: dict(drifted if u == "u24" else DAYS[u])
    c3.szse_margin = lambda d: {"rz": 10154.94}
    out3 = {"margin_chg": None}
    c3.collect_margin(out3)
    ok("日期漂移 → 拒绝使用", out3.get("margin_chg") is None
       and any("≠ 索引日期" in m["reason"] for m in c3.missing), str(c3.missing))

    # 只有一天可用
    c4, out4 = mk([("2026-11-24", "u24")])
    ok("只取到 1 个交易日 → 不出数", out4.get("margin_chg") is None, str(out4))

    # 交叉校验：深市融资余额 ≥ 两市合计说明拿的是分市场数，不是合计
    c5, out5 = mk([("2026-11-24", "u24"), ("2026-11-23", "u23")], sz_rz=99999.0)
    ok("深市 ≥ 两市合计 → 拒绝使用", out5.get("margin_chg") is None
       and any("交叉校验" in m["reason"] for m in c5.missing), str(c5.missing))

    # U08：量级断言
    def u08(mchg, total=None):
        p = {"meta": {"date": "2026-11-25"}, "regime_inputs": {"margin_chg": mchg}}
        if total is not None:
            p["regime_inputs"]["margin_detail"] = {"total": [total, total - 1]}
        return {c["id"]: c["status"] for c in collect.canary(p, slot="intra",
                                                             fetch=False)["checks"]}.get("U08")
    ok("U08：+6.41 亿 → pass", u08(6.41, 21717.71) == "pass")
    ok("U08：99,999 亿 → fail（量级错）", u08(99999.0, 21717.71) == "fail")
    ok("U08：余额 1e8 级 → fail（元当亿元）", u08(6.41, 21717710000.0) == "fail")
    ok("U08：无值 → skip（不计为通过）", u08(None) == "skip")


def main():
    with tempfile.TemporaryDirectory() as tmp:
        test_regime()
        test_ledger()
        test_ledger_sync(tmp)
        test_e2e(tmp)
        test_determinism(tmp)
        test_collect_helpers()
        test_offline_fixture(tmp)
        test_canary()
        test_canary_cli(tmp)
        test_canary_history(tmp)
        test_collect_v06(tmp)
        test_news_sectors(tmp)
        test_settle_and_volchg()
        test_margin()
    print()
    if FAILED:
        print("失败 %d 项：%s" % (len(FAILED), "；".join(FAILED)))
        return 1
    print("全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
