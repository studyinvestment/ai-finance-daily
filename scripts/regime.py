#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""双轨判别式：判定当日 A 股处于「存量+护盘」双轨市还是「增量+风险偏好」单轨市。

设计目的
--------
把「收盘后才想明白的市场结构」变成盘前就能算的三个数，避免用过时的
单轨框架（外盘涨→A股对应板块涨、风险偏好回升→银行跌）去套一个双轨市。

输入（均为前一交易日收盘后可得的量）
----------------------------------
w_contrib   前一日前 10 大市值个股贡献的点数 / 指数当日涨跌点数
            ⚠️ 分母是**点数**（如上证涨 11.71 点），不是百分比（0.32%）。
            两者混用会算出 7.51/0.32=23.5 这种荒谬值——这是本文件最容易出错的地方。
margin_chg  前一交易日两融余额变动（亿元，流入为正）
vol_chg     最近两个交易日成交额环比（%，缩量为负）

判据
----
w_contrib >= 0.50 且 margin_chg < 0        -> dual    双轨市（保守）
w_contrib <  0.30 且 margin_chg > 0        -> single  单轨市
其余                                        -> mixed   混合（按 dual 处理）

用法
----
    python regime.py --input daily.json
    python regime.py --w-contrib 0.62 --margin-chg -235.1 --vol-chg -10.57
    python regime.py --input daily.json --json

退出码：0 正常；2 入参缺失或非法（不猜默认值）。
"""
from __future__ import annotations

import argparse
import json
import sys

# 阈值集中在此，便于按市场状态调参（改这里要同步改 SKILL.md 的 3.0 节）
W_CONTRIB_DUAL = 0.50
W_CONTRIB_SINGLE = 0.30

RULES = {
    "single": {
        "label": "单轨市（增量资金 + 风险偏好）",
        "overseas_mapping": True,
        "bank": "易被抽血，红利属性优先被杀",
        "sector_basis": "外盘涨幅 + 当日主力净额",
        "position_factor": 1.0,
    },
    "dual": {
        "label": "双轨市（存量资金 + 护盘资金）",
        "overseas_mapping": False,
        "bank": "护盘工具，通常不跌；护盘收手时才跌",
        "sector_basis": "只允许看板块自身 5 日 + 20 日主力净额（三列同号）",
        "position_factor": 0.5,
    },
    "mixed": {
        "label": "混合市（结构不清晰，按双轨保守处理）",
        "overseas_mapping": False,
        "bank": "看当日权重贡献是否仍 >0.5",
        "sector_basis": "三列同号，且仓位再降一档",
        "position_factor": 0.5,
    },
}


def classify(w_contrib: float, margin_chg: float, vol_chg: float) -> str:
    """纯函数，无 IO，便于单测。"""
    if w_contrib >= W_CONTRIB_DUAL and margin_chg < 0:
        return "dual"
    if w_contrib < W_CONTRIB_SINGLE and margin_chg > 0:
        return "single"
    return "mixed"


def from_payload(payload: dict) -> dict:
    """从 collect.py 产出的 JSON 里提取三个入参。

    期望结构（缺任一字段即报错，不猜）：
        "regime_inputs": {
            "weight_contrib_points": 7.51,    # 权重股贡献的点数
            "index_change_points": 11.71,     # 指数当日涨跌点数（= 收盘 - 昨收）
            "margin_chg": -235.10,            # 两融余额变动（亿元）
            "vol_chg_pct": -10.57             # 成交额环比（%）
        }
    """
    ri = payload.get("regime_inputs") or {}
    missing = [
        k
        for k in ("weight_contrib_points", "index_change_points", "margin_chg", "vol_chg_pct")
        if ri.get(k) is None
    ]
    if missing:
        raise ValueError(
            "regime_inputs 缺字段: %s —— 不猜默认值，请先补齐采集" % ", ".join(missing)
        )
    total = abs(float(ri["index_change_points"]))
    if total < 0.01:
        raise ValueError("index_change_points 近似为 0（平盘日），权重贡献占比无定义，请人工判定")
    w_contrib = abs(float(ri["weight_contrib_points"])) / total
    return {
        "w_contrib": round(w_contrib, 4),
        "margin_chg": float(ri["margin_chg"]),
        "vol_chg": float(ri["vol_chg_pct"]),
    }


def build(w_contrib: float, margin_chg: float, vol_chg: float) -> dict:
    regime = classify(w_contrib, margin_chg, vol_chg)
    rule = RULES[regime]
    # 双轨市判定理由，供报告直接引用
    reasons = []
    if w_contrib >= W_CONTRIB_DUAL:
        reasons.append("权重股贡献占比 %.1f%% ≥ 50%%（护盘特征）" % (w_contrib * 100))
    else:
        reasons.append("权重股贡献占比 %.1f%% < 50%%" % (w_contrib * 100))
    if margin_chg < 0:
        reasons.append("两融净流出 %.2f 亿（杠杆未回补）" % margin_chg)
    elif margin_chg > 0:
        reasons.append("两融净流入 %.2f 亿" % margin_chg)
    else:
        reasons.append("两融余额持平")
    reasons.append("成交额环比 %+.2f%%" % vol_chg)

    return {
        "regime": regime,
        "label": rule["label"],
        "inputs": {
            "w_contrib": round(w_contrib, 4),
            "margin_chg": margin_chg,
            "vol_chg": vol_chg,
        },
        "reasons": reasons,
        "constraints": {
            "overseas_mapping_allowed": rule["overseas_mapping"],
            "bank_comment": rule["bank"],
            "sector_basis": rule["sector_basis"],
            "position_factor": rule["position_factor"],
        },
    }


def render_text(out: dict) -> str:
    c = out["constraints"]
    mapping = "✅ 可用外盘映射" if c["overseas_mapping_allowed"] else "❌ 禁用外盘映射"
    return "\n".join(
        [
            "【双轨判别】%s" % out["label"],
            "  依据：" + "；".join(out["reasons"]),
            "  → %s，板块选择依据：%s" % (mapping, c["sector_basis"]),
            "  → 银行：%s" % c["bank_comment"],
            "  → 建议仓位系数：%.1f×（相对常规试仓）" % c["position_factor"],
        ]
    )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="A股双轨判别式")
    ap.add_argument("--input", help="collect.py 产出的 JSON 路径")
    ap.add_argument("--w-contrib", type=float, help="权重股贡献点数 / 指数涨跌点数（0-1+，>1 说明个股贡献被其他个股抵消）")
    ap.add_argument("--margin-chg", type=float, help="两融余额变动（亿元）")
    ap.add_argument("--vol-chg", type=float, help="成交额环比（%%）")
    ap.add_argument("--json", action="store_true", help="输出 JSON 而非文本")
    args = ap.parse_args(argv)

    if args.input:
        with open(args.input, encoding="utf-8") as f:
            payload = json.load(f)
        try:
            params = from_payload(payload)
        except ValueError as e:
            print("ERROR: %s" % e, file=sys.stderr)
            return 2
    else:
        if None in (args.w_contrib, args.margin_chg, args.vol_chg):
            print(
                "ERROR: 需提供 --input，或同时提供 --w-contrib / --margin-chg / --vol-chg",
                file=sys.stderr,
            )
            return 2
        params = {
            "w_contrib": args.w_contrib,
            "margin_chg": args.margin_chg,
            "vol_chg": args.vol_chg,
        }

    out = build(**params)
    print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else render_text(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
