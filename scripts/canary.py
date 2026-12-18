#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""口径哨兵独立入口 —— 给「不走 collect.py」的流水线用。

为什么要有它
------------
`collect.py` 内置的哨兵只保护走 `collect.py` 的那条路径。但线上的「AI 与金融日报」
自动化是自己写一次性采集脚本拼 payload 的（2026-11-16 实测：`collect_20261116.py`
产出 709KB raw，全程没经过任何量词校验）。哨兵如果不能对**别人拼好的 payload**
独立跑，它对真实生产线就等于不存在。

用法
----
    python scripts/canary.py --input payload.json                  # 只校验
    python scripts/canary.py --input payload.json --write-back     # 校验并把结果写回 payload
    python scripts/canary.py --input payload.json --slot post      # 强制时段
    python scripts/canary.py --input payload.json --no-fetch       # 只评已有字段，不联网

`--write-back` 之后，payload["canary"] 就有了结果，`generate_report.py` 会自动在
第七节顶部渲染「口径告警」区 —— 这样非 collect.py 的流水线也能带上告警。

退出码
------
    0 通过 ｜ 3 口径违规（阻断交付）｜ 4 哨兵取数失败（红字但可出报）｜ 2 参数/文件错
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import collect                                              # noqa: E402


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="口径哨兵：对任意 payload 做量级/口径校验")
    ap.add_argument("--input", help="payload JSON 路径（--bands 时可不传）")
    ap.add_argument("--slot", choices=("pre", "intra", "post"),
                    help="强制时段，默认按本地时间推断")
    ap.add_argument("--no-fetch", action="store_true",
                    help="不联网：只用 payload 里已有字段判定（U01/U03 会记 error）")
    ap.add_argument("--write-back", action="store_true",
                    help="把结果写入 payload['canary']，供 generate_report.py 渲染")
    ap.add_argument("--no-record", action="store_true",
                    help="不把本期实测值追加进 runtime/canary_history.jsonl")
    ap.add_argument("--bands", action="store_true",
                    help="只打印当前硬带/分位软带与样本数，不校验（不传 --input）")
    args = ap.parse_args(argv)

    if args.bands:
        print("口径哨兵 · 阈值现状（runtime/canary_history.jsonl）")
        hist = collect.load_canary_history()
        print("  历史样本 %d 期（窗口 %d、最少 %d 期才出分位）"
              % (len(hist), collect.HISTORY_WINDOW, collect.HISTORY_MIN))
        for r in collect.bands_report(hist):
            print("  %-8s 硬带 (%g, %g) ｜ 软带 %s ｜ %s"
                  % (r["id"], r["hard"][0], r["hard"][1],
                     ("(%g, %g)" % r["soft"]) if r["soft"] else "—（未启用）",
                     r["verdict"]))
        return 0

    if not args.input:
        print("ERROR: 缺少 --input（或用 --bands 只看阈值）", file=sys.stderr)
        return 2

    if not os.path.exists(args.input):
        print("ERROR: 文件不存在：%s" % args.input, file=sys.stderr)
        return 2
    with open(args.input, encoding="utf-8") as f:
        payload = json.load(f)

    res = collect.canary(payload, args.slot, fetch=not args.no_fetch,
                         history=collect.load_canary_history(),
                         record=not args.no_record)

    print("口径哨兵 · 时段 %s" % res["slot"])
    for c in res["checks"]:
        print("  [%-5s] %-8s %s" % (c["status"].upper(), c["id"], c["detail"]))
    print("  → " + collect.render_canary_line(res))

    if args.write_back:
        payload["canary"] = res
        with open(args.input, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print("  已写回 %s['canary']（generate_report 第七节会带上告警区）" % os.path.basename(args.input))

    if res["violations"]:
        return 3
    if res["errors"]:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
