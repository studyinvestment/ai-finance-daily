#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渲染器（数据层已实现，判断层留槽位）。

架构：**甲 + 局部乙**
- 数据层：本脚本生成，可回归、可比对字节（表格、位置、资金、结算、数据源）
- 判断层：模型撰写，但只能在 `<!-- AI:BEGIN xxx -->` 与 `<!-- AI:END xxx -->` 之间写

这样做的好处：换模型、换日期，数据部分逐字节一致；判断部分自由，但有槽位边界，
不会把表格写坏，也便于 `--check` 做交付前质检。

用法
----
    python generate_report.py --input daily.json --holdings holdings.json \
           --ledger ledger.json --out report.md
    python generate_report.py --check report.md      # 交付前质检

退出码：0 正常；1 质检不通过；2 输入错误。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

from regime import build, from_payload

# 分位软带的窗口长度从 collect 取，避免两处各写一个 60 然后悄悄漂开
try:
    from collect import HISTORY_WINDOW as HISTORY_WINDOW_LABEL
except ImportError:                                          # pragma: no cover
    HISTORY_WINDOW_LABEL = 60

# 哨兵里只影响「名称/可读性」、不影响力级的断言。渲染时单独措辞：
# 名字乱码不至于让指数涨跌、资金量级失真，把两者混成同一句「结论不得采纳」，
# 会让真正的量级告警贬值。
SOFT_CANARY_IDS = ("U06", "U06-fix")

SECTIONS = [
    ("0", "一句话结论"),
    ("1", "AI 领域 6 条"),
    ("2", "金融市场 10 条"),
    ("3", "A 股判断"),
    ("4", "持仓诊断"),
    ("5", "判据结算"),
    ("6", "GitHub Skill 推荐"),
    ("7", "数据源披露"),
    ("8", "下期必答 10 项"),
]

AI_SLOTS = ["s0", "s1_ai", "s2_market", "s3_judgement", "s5_recon", "s6_github", "s8_next"]

MISSING = "〈数据缺失〉"

# ---------------------------------------------------------------- 资讯锚点
# 采集流是「综合财经要闻」，不是 AI 专线。第一节要 AI 方向，只能按关键词捞；
# 捞不到就明说「本期无命中」，绝不硬凑——那会让第一节变成关键词拼凑的假新闻。
_AI_ASCII_KW = ("AI", "AIGC", "GPU", "OpenAI", "Anthropic", "DeepSeek", "NVIDIA")
_AI_CJK_KW = ("人工智能", "大模型", "智能体", "算力", "具身", "机器人", "人形",
              "芯片", "半导体", "英伟达", "鸿蒙", "自动驾驶", "智驾", "数据中心")

# 资讯块是「别人的原文」，可能自带「近期将」「不久后」这类词。
# 质检的禁用词规则是给模型写的（防含糊表述），不能拿它去判原文，故整块豁免。
NEWS_BLOCK_BEGIN = "<!-- NEWS:BEGIN -->"
NEWS_BLOCK_END = "<!-- NEWS:END -->"


def slot(name: str, hint: str) -> str:
    return (
        "<!-- AI:BEGIN %s -->\n"
        "> 【待填·判断层】%s\n"
        "<!-- AI:END %s -->" % (name, hint, name)
    )


def _v(x, fmt="%.2f", suffix=""):
    """None 一律渲染成缺失标记，不渲染成 0 或空字符串。"""
    if x is None:
        return MISSING
    try:
        return (fmt % x) + suffix
    except (TypeError, ValueError):
        return str(x)


def table(headers, rows) -> str:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(c) for c in r) + " |")
    return "\n".join(out)


def render_holdings(holdings, source="file"):
    """持仓表。优先用采集到的实时行情（含均线），而不是 holdings.json 里的静态价。

    判断依据很简单：`close` 字段只有行情采集会产出，`price` 才是配置文件的静态价。
    用静态价渲染等于把采集白做，还会在盘中给出与市价差几个点的浮盈亏。
    """
    if not holdings:
        return "> 未提供持仓 —— 本节省略，不输出占位表格。"
    rows = []
    for h in holdings:
        price = h.get("close") if h.get("close") is not None else h.get("price")
        cost = h.get("cost")
        if h.get("pl_pct") is not None:
            pnl = _v(h["pl_pct"], "%+.2f", "%")
        elif price and cost:
            pnl = _v((price / cost - 1) * 100, "%+.2f", "%")
        else:
            pnl = "成本未记录"
        rows.append([
            "%s %s" % (h.get("code", "?"), h.get("name", "")),
            _v(price), _v(cost) if cost else "—", pnl,
            _v(h.get("ma5")), _v(h.get("ma20")), _v(h.get("ma60")),
            "〈待填·动作〉",
        ])
    out = table(["标的", "现价", "成本", "浮盈亏", "MA5", "MA20", "MA60", "今日动作"], rows)
    if source == "live":
        bars = next((h.get("bars") for h in holdings if h.get("bars")), None)
        last = next((h.get("last_bar") for h in holdings if h.get("last_bar")), None)
        out += ("\n\n> 行情与均线取自采集快照；均线基于 %s 根日 K，最后一根 %s。"
                % (bars or MISSING, last or MISSING))
        no_ma = [h.get("code") for h in holdings if h.get("ma20") is None]
        if no_ma:
            out += "\n> ⚠️ 以下标的均线缺失，趋势判断降级：%s" % "、".join(map(str, no_ma))
    else:
        out += ("\n\n> ⚠️ 本表使用 `--holdings` 文件里的静态价（采集数据缺失）。"
                "**浮盈亏不代表市价，禁止据此下单。**")
    return out


def render_positions(indices, snapshot_ts=None):
    if not indices:
        return "> 指数数据缺失，关键位置无法计算。"
    rows = [
        [_v(i.get("name")), _v(i.get("close")), _v(i.get("pct"), "%+.2f", "%"),
         _v(i.get("high")), _v(i.get("low")), _v(i.get("open"))]
        for i in indices
    ]
    out = table(["指数", "最新", "涨跌", "最高", "最低", "今开"], rows)
    if snapshot_ts:
        out += "\n\n> 快照时间 %s（非收盘价时不得当作收盘口径引用）。" % snapshot_ts
    return out


def _sector_pct(s: dict):
    """板块当日涨跌。优先 `pct`（collect.py 修复后的契约），回退 `zdf`（腾讯原字段）。

    回退分支只为 11-19~11-24 那几份「修复前」的 payload 保留——不兼容的话，
    重渲染旧数据会整列空缺，看起来像新代码坏了。新数据不会再走这里。
    """
    p = s.get("pct")
    return p if p is not None else s.get("zdf")


def render_sectors(items, limit=5):
    if not items:
        return "> 板块资金数据缺失 —— **本节不得凭外盘涨幅推演**。"
    # 腾讯 getRank 只提供 sort_type=price，返回顺序是按价格降序——那不是「资金流入榜」。
    # 直接取前 5 条等于拿随便 5 个板块冒充「受益板块」，故这里显式按主力净流入重排。
    ranked = sorted(items, key=lambda s: (s.get("zljlr") is None, -(s.get("zljlr") or 0)))
    head = ""
    # 盘前采集：腾讯对全部板块返回涨跌 0、资金 0。那是「还没成交」，不是「零流入」，
    # 不点明就会被读成「今天资金没动」，进而推出错误结论。
    if all(_sector_pct(s) in (0, None) and s.get("zljlr") in (0, None) for s in ranked):
        head = ("> ⚠️ **全部 %d 个板块的涨跌与主力资金均为 0 —— 盘前未成交所致，不是「零流入」。**\n"
                "> 本表只能证明采集打通，**不得据此判断资金流向或板块强弱**，须用盘后数据复核。\n\n"
                % len(ranked))
    rows = []
    for s in ranked[:limit]:
        d5, d20 = s.get("zljlr_d5"), s.get("zljlr_d20")
        # 三列同号判定：只有 5 日与 20 日同向为正才算趋势资金
        if d5 is None or d20 is None:
            flag = MISSING
        elif d5 > 0 and d20 > 0:
            flag = "✅ 三列同号（趋势资金）"
        elif s.get("zljlr", 0) > 0 and (d5 <= 0 or d20 <= 0):
            flag = "⚠️ 抢反弹资金（当日正/中期负）"
        else:
            flag = "—"
        rows.append([s.get("name"), _v(_sector_pct(s), "%+.2f", "%"),
                     _v(s.get("zljlr", 0) / 1e4 if s.get("zljlr") is not None else None),
                     _v(d5 / 1e4 if d5 is not None else None),
                     _v(d20 / 1e4 if d20 is not None else None), flag,
                     "〈待填·触发价/仓位/止损〉"])
    return head + table(["板块", "当日涨跌", "当日主力(亿)", "5日(亿)", "20日(亿)", "资金形态", "操作三要素"], rows) + \
        "\n\n> 排序口径：按**当日主力净流入降序**取前 %d（腾讯原始返回按价格降序，不是资金榜）。" % limit


def _news_key(item) -> tuple:
    """时间排序键。解析不出时间的沉底（0 元组），不让它冒充「最新」。"""
    s = str(item.get("time") or item.get("showTime") or "")
    m = re.search(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})[ T]+(\d{1,2}):(\d{2})", s)
    if m:
        return tuple(int(x) for x in m.groups())
    return (0, 0, 0, 0, 0)


def _news_cell(text, n=44) -> str:
    """标题进表格前必须清洗：竖线会截断列、方括号会被当链接语法、换行会毁整块。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    for a, b in (("|", "｜"), ("[", "〔"), ("]", "〕"), ("\n", " ")):
        s = s.replace(a, b)
    return s if len(s) <= n else s[:n - 1] + "…"


def _ai_hit(title: str) -> bool:
    """只做标题关键词命中，不做语义判断——渲染器的活儿是把事实摆准，不是替模型定性。

    英文关键词必须带词边界：直接子串匹配会让 said / retail / chair 全中 "ai"。
    """
    t = str(title or "")
    if any(k in t for k in _AI_CJK_KW):
        return True
    return any(re.search(r"(?<![A-Za-z])%s(?![A-Za-z])" % re.escape(k), t, re.I)
               for k in _AI_ASCII_KW)


def render_news(news, date=None, limit=15) -> str:
    """第二节的事实锚点：把已采资讯原样列出，供判断层引用。

    刻意**不设「影响」列**。影响是判断，属于槽位；渲染器一旦给出倾向，
    模型就会照抄，第二节就从「自己的判断」退化成「抄渲染器」。
    """
    items = [n for n in (news or []) if str(n.get("title") or "").strip()]
    if not items:
        return ("> 资讯流未采集（东财 7×24 无返回或采集被跳过）—— 第二节须自行检索，"
                "**每条都要带来源与具体日期**，不得凭印象写。")
    items.sort(key=_news_key, reverse=True)
    rows = []
    for n in items[:limit]:
        y, mo, d, hh, mi = _news_key(n)
        if y:
            # 同一天只写时刻（报告读者默认都是当日）；跨日必须带月日，否则会被当成今天
            same_day = bool(date) and "%04d-%02d-%02d" % (y, mo, d) == str(date)
            stamp = "%02d:%02d" % (hh, mi) if same_day else "%02d-%02d %02d:%02d" % (mo, d, hh, mi)
        else:
            stamp = "未标时间"
        rows.append([stamp, _news_cell(n.get("title")),
                     _news_cell(n.get("media") or n.get("mediaName") or "—", 14)])
    out = [NEWS_BLOCK_BEGIN, table(["时间", "标题（原文，截断）", "来源"], rows)]
    if len(items) > limit:
        out.append("\n> 共采 %d 条，此处按时间倒序取前 %d 条；全量见 `payload.news`。"
                   % (len(items), limit))
    out.append("\n> 上表是**采集层事实**，不含任何判断。引用时标题、数字、日期一律以原文为准；"
               "「即将发生」类条目须另核日历——采集流是已发生新闻，不保证覆盖日程。")
    out.append(NEWS_BLOCK_END)
    return "\n".join(out)


def render_ai_anchor(news, limit=6) -> str:
    """第一节的 AI 命中。命不中就说命不中，比编 6 条「可能相关」诚实。"""
    items = [n for n in (news or []) if str(n.get("title") or "").strip()]
    hits = [n for n in items if _ai_hit(n.get("title"))]
    if not items:
        return ("> 采集流未取得 —— 第一节 6 条须自行检索，并逐条标注来源与日期。")
    if not hits:
        return ("> 本期采集流（东财财经要闻 %d 条）**无 AI 关键词命中** —— 第一节须自行检索，"
                "不得把「芯片/半导体」之外的泛科技新闻充作 AI 条目。" % len(items))
    hits.sort(key=_news_key, reverse=True)
    rows = []
    for n in hits[:limit]:
        y, mo, d, hh, mi = _news_key(n)
        stamp = "%02d-%02d %02d:%02d" % (mo, d, hh, mi) if y else "未标时间"
        rows.append([stamp, _news_cell(n.get("title")),
                     _news_cell(n.get("media") or "—", 14)])
    out = [table(["时间", "标题（原文，截断）", "来源"], rows)]
    if len(hits) > limit:
        out.append("\n> 命中 %d 条，取前 %d 条。" % (len(hits), limit))
    out.append("\n> 命中口径：**仅标题关键词**（AI/大模型/算力/具身/芯片…），非语义筛选；"
               "未命中的条目不代表不相关，第二节的完整流里可能有。")
    return "\n".join(out)


def render_ledger_summary(ledger):
    if not ledger:
        return "> 未提供 ledger.json —— 本节仅登记本期新增判据，不做累计统计。"
    cs = ledger.get("criteria", [])
    act = [c for c in cs if c["status"] == "active"]
    watch = [c for c in cs if c["status"] == "watch"]
    ret = [c for c in cs if c["status"] == "retired"]
    n = sum(c["hits"] + c["misses"] + c["partials"] for c in cs)
    hr = (sum(c["hits"] + 0.5 * c["partials"] for c in cs) / n * 100) if n else 0.0
    return (
        "**台账状态：共 %d 条 / 活跃 %d / 观察 %d / 退役 %d；累计命中率 %.1f%%**\n\n"
        "> 观察区与退役判据**不得进入当日推演**。\n\n"
        "本期新增判据见下方对账区；未新增则写「无」。" % (len(cs), len(act), len(watch), len(ret), hr)
    )


def session_label(meta) -> str:
    """按时段给标题定性。写死「盘前」会在盘中运行时撒谎，这是口径红线。"""
    snap = meta.get("snapshot_ts") or ""
    m = re.search(r"T(\d{2}):(\d{2})", snap)
    if not m:
        return "时段未定"
    hm = int(m.group(1)) * 60 + int(m.group(2))
    if hm < 9 * 60 + 30:
        return "盘前口径（行情截至前一交易日收盘）"
    if hm <= 15 * 60:
        return "盘中快照（非收盘）"
    return "盘后口径"


def render_canary(res):
    """口径告警区（第七节顶部）。

    三条铁律落到渲染：SKIP 必须显式列出原因，不许折叠成「通过」；取数失败必须
    写成「未判定」而不是「正常」；违规项一律带实测值，方便一眼看出差了几个量级。
    """
    if not res:
        return ("> **口径哨兵未运行** —— 本份数据未经量级校验，第七节数字请自行核对单位。")
    checks = res.get("checks") or []
    bad = [c for c in checks if c["status"] == "fail"]
    err = [c for c in checks if c["status"] == "error"]
    wrn = [c for c in checks if c["status"] == "warn"]
    skp = [c for c in checks if c["status"] == "skip"]
    pas = [c for c in checks if c["status"] == "pass"]

    if bad:
        hard = [c for c in bad if c["id"] not in SOFT_CANARY_IDS]
        soft = [c for c in bad if c["id"] in SOFT_CANARY_IDS]
        if not hard:
            # 只有名称类问题：别把「名字乱码」说成「数字全错」，否则下次真出错时
            # 老板已经习惯无视这条横幅了。
            head = ("> 🟠 **板块名乱码：%d 项** —— 涉及板块名的段落不可引用，"
                    "指数与资金量级结论不受影响。" % len(soft))
        else:
            head = "> 🔴 **口径告警：%d 项断言不成立，本份报告的数据层不可信，结论不得采纳。**" % len(bad)
    elif err:
        head = "> 🟠 **口径哨兵未判定：%d 项取数失败** —— 未判定不等于通过。" % len(err)
    elif wrn:
        head = ("> 🟡 **偏离历史区间：%d 项** —— 量级没错（都在硬带内），但落在近 %d 期"
                "少见区间。请人工确认是行情变化还是口径变了，不影响本份报告出报。"
                % (len(wrn), HISTORY_WINDOW_LABEL))
    else:
        head = "> 🟢 口径哨兵通过（时段 %s）：%d 项断言成立、%d 项不适配本时段。" % (
            res.get("slot", "?"), len(pas), len(skp))

    lines = [head, ""]
    if bad or err or wrn:
        rows = []
        for c in bad + err + wrn:
            rows.append([c["id"],
                         "违规" if c["status"] == "fail" else
                         ("取数失败" if c["status"] == "error" else "偏离区间"),
                         c["detail"]])
        lines.append(table(["断言", "结果", "实测与说明"], rows))
        lines.append("")
    if skp:
        lines.append("本时段未判定（不计为通过）：")
        for c in skp:
            lines.append("- `%s` %s" % (c["id"], c["detail"]))
        lines.append("")
    hard = [c for c in pas if c["detail"]]
    if hard and not bad:
        lines.append("已核：" + "；".join("`%s` %s" % (c["id"], c["detail"]) for c in hard))
        lines.append("")
    return "\n".join(lines).rstrip()


def render_datasources(meta, breadth=None) -> str:
    src = meta.get("sources", {}) or {}
    snap = meta.get("snapshot_ts") or MISSING
    col = meta.get("collected_at") or MISSING
    labels = [
        ("指数", "index", "腾讯 qt 实时快照"),
        ("外盘 / A50", "overseas", "新浪 hq（美股 gb_* / 港股 rt_hk* / 期货 hf_*）"),
        ("商品", "commodities", "新浪 hq（hf_* 连续合约）"),
        ("板块行情 / 资金流（行业）", "sectors_hy", "腾讯 getRank（zljlr/turnover 单位**万元**）"),
        ("板块行情（概念）", "sectors_gn", "腾讯 getRank（同口径，报告不直接引用明细）"),
        ("资讯流", "news", "东财 7×24 要闻（按标题指纹去重）"),
        ("成交额（用于量能环比）", "amount", "东财 push2his 日 K"),
        ("持仓", "holdings", "腾讯 qt，均线用腾讯日 K 前端复权"),
        ("自选", "watchlist", "腾讯 qt（板块白名单在此过滤）"),
    ]
    rows = []
    for name, key, caliber in labels:
        if src.get(key):
            rows.append([name, src[key], snap if key in ("index", "holdings", "watchlist") else col,
                         caliber])
    # 涨跌家数单独一行：数字比来源重要，且盘前与盘中要区别对待
    if breadth:
        st = breadth.get("status")
        if breadth.get("up") is not None:
            # 来源必须按实际取数源写：东财限流时会整体降级到新浪，
            # 那时若仍标「东财 clist」就是静默误导（两源只数本就不一样）。
            bsrc = breadth.get("source")
            if bsrc == "sina_hs_a":
                src_label = "新浪 hs_a（东财 clist 限流降级）"
            elif bsrc == "em_clist":
                src_label = "东财 clist（家数口径：新浪 hs_a %s）" % (breadth.get("listed") or "—")
            else:
                src_label = "未标注源"
            ratio = breadth.get("up_ratio_valid")
            if st == "partial":
                caliber = ("**缺页覆盖不全**（%s）；涨 **%s** / 跌 **%s**，不宜与全量日横比"
                           % (breadth.get("method") or "见 missing",
                              breadth.get("up"), breadth.get("down")))
            else:
                caliber = ("涨 **%d** / 跌 **%d** / 平 %d（有效 %d，缺 %d，涨占比 %s）"
                           % (breadth["up"], breadth["down"], breadth.get("flat") or 0,
                              breadth.get("valid_total") or 0, breadth.get("missing") or 0,
                              "%.1f%%" % (ratio * 100) if ratio is not None else "—"))
            rows.append(["涨跌家数", src_label, breadth.get("as_of") or col, caliber])
        elif st == "pre":
            rows.append(["涨跌家数", "—", col, "盘前不采：当日涨跌天然为 0，采了就是假数据"])
        elif st == "degraded":
            rows.append(["涨跌家数", "—", col, "取数失败（东财 + 新浪均不可用）：**本次无当日广度**，不得引用旧值"])
    for k, v in src.items():                       # 兜底：未登记的来源也要露出来
        if k not in {x[1] for x in labels} and k != "listed":
            rows.append([k, v, col, "（未登记口径，按原始返回）"])
    if not rows:
        return "> 数据源全部缺失。"
    out = table(["数据项", "来源", "时间戳", "口径"], rows)
    if meta.get("derived"):
        out += "\n\n**派生口径：**\n" + "\n".join(
            "- %s：%s" % (k, v) for k, v in meta["derived"].items())
    return out


def render(payload: dict, holdings, ledger, holdings_source: str = "file") -> str:
    meta = payload.get("meta", {})
    date = meta.get("date", "未知日期")
    ri = payload.get("regime_inputs", {})

    try:
        r = build(**from_payload(payload))
        regime_txt = "**%s**\n\n- 依据：%s\n- 外盘映射：%s\n- 板块依据：%s\n- 仓位系数：%.1f×" % (
            r["label"], "；".join(r["reasons"]),
            "可用" if r["constraints"]["overseas_mapping_allowed"] else "**禁用**",
            r["constraints"]["sector_basis"], r["constraints"]["position_factor"],
        )
    except ValueError as e:
        # 入参不可用时不崩，降级为保守结论——但必须在正文写明原因
        regime_txt = ("> 双轨判别不可用（%s）。\n> **本次推演一律禁用外盘映射，按双轨市保守处理。**" % e)

    # 缺失项集中披露
    missing = payload.get("missing") or []
    miss_block = (
        "\n".join("- `%s`：%s → 替代：%s" % (m["item"], m["reason"], m["fallback"]) for m in missing)
        if missing else "无"
    )

    parts = [
        "# AI 与金融日报 · %s" % date,
        "",
        "> %s｜行情快照 %s｜采集 %s｜状态 %s" % (
            session_label(meta), meta.get("snapshot_ts") or "未取得",
            meta.get("collected_at") or "未取得", meta.get("status") or "未取得"),
        "",
        "## 第零节 · 一句话结论",
        slot("s0", "三行以内：①今日做结构还是做方向 ②唯一核心数字 ③唯一核心位置"),
        "",
        "## 第一节 · AI 领域 6 条（AI coding / 具身智能 / 已上市与拟上市 AI 工具）",
        slot("s1_ai", "6 条。三个维度各至少 1 条：①AI coding 与具身智能 ②**已上市/即将上市的 AI 工具与软件**（须出现 ARR / IPO / 付费渗透之一）③对 A 股的传导链路"),
        "",
        "### 1.1 采集流 AI 命中（自动 · 事实层）",
        render_ai_anchor(payload.get("news")),
        "",
        "## 第二节 · 金融市场 10 条",
        slot("s2_market", "已发生 6 条 + 即将发生 4 条，全部带具体日期，禁用『近期/不久后』"),
        "",
        "### 2.1 资讯锚点（自动采集 · 事实层）",
        render_news(payload.get("news"), date),
        "",
        "## 第三节 · A 股判断",
        "",
        "### 3.0 双轨判别（决定本节的推演方式）",
        regime_txt,
        "",
        "### 3.1 关键位置",
        render_positions(payload.get("indices") or [], meta.get("snapshot_ts")),
        "",
        "### 3.2 受益板块（强制：触发价 / 仓位 / 止损）",
        render_sectors(payload.get("sectors", {}).get("hy") or []),
        "",
        "### 3.3 承压 / 回避",
        slot("s3_judgement", "逐条给『为什么今天不能碰』+ 关键数据，禁止只写方向词"),
        "",
        "## 第四节 · 持仓诊断",
        render_holdings(holdings, holdings_source),
        "",
        "## 第五节 · 判据结算",
        "### 上期必答逐条对账",
        slot("s5_recon", "表格三列：必验项 / 实际结果 / 判定（对·错·部分错）；错项必须写明回写哪条判据"),
        "",
        "### 台账状态",
        render_ledger_summary(ledger),
        "",
        "## 第六节 · GitHub Skill 推荐",
        slot("s6_github", "1–2 条，每条必须有：star / license / 最近提交 / 为什么对当前工作有用来"),
        "",
        "## 第七节 · 数据源披露",
        render_canary(payload.get("canary")),
        "",
        render_datasources(meta, payload.get("breadth")),
        "",
        "**本次缺失项：**",
        miss_block,
        "",
        "## 第八节 · 下期必答 10 项",
        slot("s8_next", "10 条，必须可证伪（二元或阈值），且至少 3 条是『动作验证』（执行没有/执行价/结果）"),
        "",
        "---",
        "",
        "*采集时间：%s｜采集状态：%s｜schema v%s*" % (
            meta.get("collected_at", MISSING), meta.get("status", MISSING),
            meta.get("schema_version", "?")),
    ]
    return "\n".join(parts) + "\n"


def check(path: str) -> int:
    """交付前质检：结构完整性 + 槽位是否已填 + 禁用表述。返回 0 通过 / 1 不通过。

    注意：判断槽位内的 `【待填·判断层】` 提示行本身含「不久后」等禁用词示例，
    直接全文扫会误判（负断言被自己的说明文字打中）。所以先剥离提示行，再扫残留。
    """
    with open(path, encoding="utf-8") as f:
        text = f.read()
    problems = []

    # 剥离槽位提示行后的正文，用于残留词扫描
    body = "\n".join(
        ln for ln in text.split("\n") if not ln.lstrip().startswith("> 【待填·判断层】")
    )

    # 资讯锚点整块豁免禁用词扫描：块里是采集到的**原文标题**，
    # 出现「不久后」是别人的措辞，不是模型的含糊表述。不豁免就会自伤（误报违规）。
    news_lines: set[int] = set()
    in_news = False
    for i, ln in enumerate(text.split("\n"), 1):
        s = ln.strip()
        if s == NEWS_BLOCK_BEGIN:
            in_news, news_lines = True, news_lines | {i}
            continue
        if s == NEWS_BLOCK_END:
            in_news, news_lines = False, news_lines | {i}
            continue
        if in_news:
            news_lines.add(i)

    for num, title in SECTIONS:
        head = re.search(r"^## 第%s节.*%s" % ("零一二三四五六七八"[int(num)], re.escape(title[:4])),
                         text, re.M)
        if not head:
            problems.append("缺少第 %s 节（%s）" % (num, title))

    for name in AI_SLOTS:
        if re.search(r"<!-- AI:BEGIN %s -->\s*<!-- AI:END %s -->" % (name, name), text):
            problems.append("槽位 %s 为空" % name)
        # 只剩提示行 = 未填写
        m = re.search(r"<!-- AI:BEGIN %s -->(.*?)<!-- AI:END %s -->" % (name, name), text, re.S)
        if m and m.group(1).strip().startswith("> 【待填·判断层】") and \
                len(m.group(1).strip().split("\n")) <= 1:
            problems.append("槽位 %s 未填写（仅剩提示行）" % name)

    for bad in ("待填·", "〈数据缺失〉", "近期将", "不久后", "TODO"):
        # 逐行扫并跳过槽位提示行（提示行自身含禁用词示例，会自己打中自己），带行号便于定位
        for i, ln in enumerate(text.split("\n"), 1):
            if ln.lstrip().startswith("> 【待填·判断层】"):
                continue
            if i in news_lines:            # 资讯原文，不按模型措辞判
                continue
            if bad in ln:
                problems.append("L%d 残留占位/模糊表述「%s」：%s" % (i, bad, ln.strip()[:60]))
                break

    lines = text.count("\n") + 1
    if lines > 220:
        problems.append("长度 %d 行，超出 220 行上限（应折叠进附录）" % lines)

    # 口径红线：没有快照时间就无法判断这份报告讲的是盘中还是收盘，属硬伤
    if not re.search(r"行情快照 \d{4}-\d{2}-\d{2}T\d{2}:\d{2}", text):
        problems.append("副标题缺行情快照时间（无法判定盘中/收盘口径）")

    if problems:
        print("质检不通过（%d 项）：" % len(problems))
        for p in problems:
            print("  - " + p)
        return 1
    print("质检通过：%d 行，9 节齐全，%d 个判断槽位均已填写。" % (lines, len(AI_SLOTS)))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="盘前日报渲染器")
    ap.add_argument("--input", help="collect.py 产出 JSON")
    ap.add_argument("--holdings")
    ap.add_argument("--ledger")
    ap.add_argument("--out")
    ap.add_argument("--check", metavar="MD", help="对已生成的 report.md 做交付前质检")
    args = ap.parse_args(argv)

    if args.check:
        return check(args.check)

    if not (args.input and args.out):
        print("ERROR: 需要 --input 与 --out（或用 --check 质检）", file=sys.stderr)
        return 2

    try:
        with open(args.input, encoding="utf-8") as f:
            payload = json.load(f)
    except (OSError, ValueError) as e:
        print("ERROR: 读取 input 失败：%s" % e, file=sys.stderr)
        return 2

    def _load(p):
        if not p:
            return None
        with open(p, encoding="utf-8") as f:
            return json.load(f)

    holdings_file = (_load(args.holdings) or {}).get("holdings") if args.holdings else None
    ledger = _load(args.ledger) if args.ledger else None

    # 采集到的实时持仓优先；文件版只作兜底，并在表下明确警示
    live = payload.get("holdings") or []
    if live:
        holdings, holdings_source = live, "live"
    else:
        holdings, holdings_source = holdings_file, ("file" if holdings_file else "none")

    md = render(payload, holdings, ledger, holdings_source)
    out_dir = os.path.dirname(os.path.abspath(args.out))
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir, exist_ok=True)
        print("已创建输出目录：%s" % out_dir)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(md)
    print("已写出 %s（%d 行，含 %d 个判断槽位待填）" % (args.out, md.count("\n"), len(AI_SLOTS)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
