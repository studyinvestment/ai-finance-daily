#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""判据台账：计分、降级、统计。

为什么需要这个
--------------
只增不减的判据库，解释力在涨、预测力不涨。每条判据必须有代价：
连续失手就退出推演池，而不是继续用「补丁判据」给它兜底。

数据文件（ledger.json，不入库）
------------------------------
    {
      "version": 1,
      "criteria": [
        {"id": "J01", "rule": "一句话可证伪规则", "source": "2026-01-01",
         "hits": 3, "misses": 1, "partials": 0, "status": "active", "note": ""}
      ]
    }

status 取值
-----------
    active   参与当日推演
    watch    观察区，**不得进入当日推演**
    retired  退役，仅留档

降级规则（硬性，不提供关闭开关）
------------------------------
    misses >= 4                      -> retired
    misses >= 2 且 misses > hits     -> watch

字段隔离（v0.4.0 修正的静默缺陷）
----------------------------------
`note` = **结构性说明**（「是 J29 的边界修正」「被 J44 时间维度修正」），写入后不得被计分覆盖。
`history` = **计分履历**，每次 score 追加一条 `{date, result, note}`。

v0.3 及以前的 `score --note` 是**直接覆盖** `note`，导致判据的修正链被当日计分备注冲掉
（11-13 实测：J34/J40/J41 的「被 J44 修正」等说明全部丢失）。凡「说明」与「履历」共用一个字段，
履历一定会吃掉说明。故拆成两字段。

用法
----
    python ledger.py report --ledger ledger.json
    python ledger.py score  --ledger ledger.json --id J01 --result miss [--note "..."] [--date 2026-01-15]
    python ledger.py demote --ledger ledger.json          # 按规则批量降级并写回
    python ledger.py add    --ledger ledger.json --id J37 --rule "..." --source 2026-01-15
    python ledger.py sync   --ledger ledger.json --seed references/ledger.seed.json [--dry-run]

`sync` 解决的是另一处缺口：runtime 计分与新增判据若不回写 seed，换一台机器就是一本新账，
判据淘汰机制（misses>=2/4）永远拿不到跨期数据。sync 做三件事——
① 反向校验（seed 有而 runtime 无 → 拒绝，防误删判据）
② runtime 全量覆盖 seed 的条文与计分，`note` 结构性说明以非空者优先、冲突时报出
③ 写 `synced_at` / `synced_from`，幂等可重复执行

退出码：0 正常；2 参数/文件错误；3 sync 校验不通过（拒绝写入）。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import tempfile

VALID_RESULTS = ("hit", "miss", "partial")
FIELD_BY_RESULT = {"hit": "hits", "miss": "misses", "partial": "partials"}


# ---------------------------------------------------------------- 文件读写
def load(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data.get("criteria"), list):
        raise ValueError("%s 缺少 criteria 数组" % path)
    for c in data["criteria"]:
        for k in ("id", "rule", "hits", "misses", "partials", "status"):
            if k not in c:
                raise ValueError("判据 %s 缺字段 %s" % (c.get("id", "?"), k))
    return data


def save(path: str, data: dict) -> None:
    """原子写，避免中途失败把台账写坏。"""
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# ---------------------------------------------------------------- 核心逻辑
def hit_rate(c: dict) -> float:
    """部分对按 0.5 计。样本为 0 时返回 0.0，不返回 NaN。"""
    n = c["hits"] + c["misses"] + c["partials"]
    if n == 0:
        return 0.0
    return round((c["hits"] + 0.5 * c["partials"]) / n, 4)


def next_status(c: dict) -> str:
    """按硬性规则推导应然状态；已 retired 的不回升。"""
    if c["status"] == "retired":
        return "retired"
    if c["misses"] >= 4:
        return "retired"
    if c["misses"] >= 2 and c["misses"] > c["hits"]:
        return "watch"
    return "active"


def score_criterion(c: dict, result: str) -> dict:
    if result not in VALID_RESULTS:
        raise ValueError("result 必须是 %s，收到 %r" % ("/".join(VALID_RESULTS), result))
    c[FIELD_BY_RESULT[result]] += 1
    c["status"] = next_status(c)
    return c


def summarize(data: dict) -> dict:
    cs = data["criteria"]
    active = [c for c in cs if c["status"] == "active"]
    watch = [c for c in cs if c["status"] == "watch"]
    retired = [c for c in cs if c["status"] == "retired"]
    tot_h = sum(c["hits"] for c in cs)
    tot_m = sum(c["misses"] for c in cs)
    tot_p = sum(c["partials"] for c in cs)
    n = tot_h + tot_m + tot_p
    return {
        "total": len(cs),
        "active": len(active),
        "watch": len(watch),
        "retired": len(retired),
        "hits": tot_h,
        "misses": tot_m,
        "partials": tot_p,
        "overall_hit_rate": round((tot_h + 0.5 * tot_p) / n, 4) if n else 0.0,
        "stale_watch": [c["id"] for c in watch if c["misses"] >= 4],
        # 已达降级条件但 status 还没写回的，必须提示——否则它会继续参与当日推演
        "pending_demote": [c["id"] for c in cs if next_status(c) != c["status"]],
    }


def render_report(data: dict) -> str:
    s = summarize(data)
    lines = [
        "判据台账：共 %d 条 / 活跃 %d / 观察 %d / 退役 %d"
        % (s["total"], s["active"], s["watch"], s["retired"]),
        "累计：对 %d、错 %d、部分对 %d → 总命中率 %.1f%%"
        % (s["hits"], s["misses"], s["partials"], s["overall_hit_rate"] * 100),
        "",
        "%-6s %-7s %5s %5s %5s %8s  %s" % ("ID", "状态", "对", "错", "部分", "命中率", "规则"),
    ]
    order = {"active": 0, "watch": 1, "retired": 2}
    for c in sorted(data["criteria"], key=lambda x: (order[x["status"]], x["id"])):
        lines.append(
            "%-6s %-7s %5d %5d %5d %7.1f%%  %s"
            % (
                c["id"],
                c["status"],
                c["hits"],
                c["misses"],
                c["partials"],
                hit_rate(c) * 100,
                c["rule"][:46],
            )
        )
    if s["stale_watch"]:
        lines += ["", "⚠️ 观察区里 misses>=4 却未退役：%s" % ", ".join(s["stale_watch"])]
    if s["pending_demote"]:
        lines += ["", "⚠️ 已达降级条件但状态未写回：%s → 请跑 `ledger.py demote`"
                  % ", ".join(s["pending_demote"])]
    pushable = [c["id"] for c in data["criteria"] if c["status"] != "active"]
    if pushable:
        lines.append("提示：以下判据%s不得进入当日推演 → %s" % ("已退出", ", ".join(pushable)))
    return "\n".join(lines)


# ---------------------------------------------------------------- 覆盖检查
# 为什么不是「给所有条目都补 history」
# ------------------------------------
# T/U/O 是**结构性条目**（接口怎么取、单位是什么、流程红线），不存在「预测对了/
# 错了」这回事，硬给它们记 hit/miss 只会把总命中率稀释成一个没有意义的数。
# 2026-11-18 核查确认：ledger.json 的 `_note` 早就写明「T/U/O 不参与命中率」，
# 所以「75 条缺 history」不是缺陷。真正的问题是另一半——
# **J 系里有 35 条从建库起一次没被引用计分**，而报告第 5 节照样自称「台账快照」。
# 这个子命令就是把这件事说出来，让报告自曝覆盖缺口。
SCORED_KINDS = ("J",)


def coverage(data: dict, day: str | None = None) -> dict:
    cs = data["criteria"]
    scored = [c for c in cs if (c["id"][:1] in SCORED_KINDS)]
    structural = [c for c in cs if (c["id"][:1] not in SCORED_KINDS)]
    never = [c["id"] for c in scored if not (c.get("history") or [])]
    today = [c["id"] for c in scored
             if any(isinstance(h, dict) and h.get("date") == day
                    for h in (c.get("history") or []))]
    by_kind: dict[str, int] = {}
    for c in structural:
        by_kind[c["id"][:1]] = by_kind.get(c["id"][:1], 0) + 1
    return {
        "day": day,
        "scored_total": len(scored),
        "never_scored": never,
        "scored_today": today,
        "scored_today_n": len(today),
        "structural_total": len(structural),
        "structural_by_kind": by_kind,
    }


def render_coverage(cov: dict) -> str:
    lines = [
        "判据覆盖%s" % (" · %s" % cov["day"] if cov.get("day") else ""),
        "计分条目（J 系）：%d 条" % cov["scored_total"],
        "  本期已计分：%d 条%s"
        % (cov["scored_today_n"],
           "" if cov["scored_today_n"] else "  ← 零计分，第 5 节不得自称「台账快照」"),
        "  从未计分：%d 条%s"
        % (len(cov["never_scored"]),
           ("  → " + " ".join(cov["never_scored"])) if cov["never_scored"] else ""),
        "结构性条目（T/U/O）：%d 条 —— 不参与命中率，无 history 属设计，不是缺陷"
        % cov["structural_total"],
        "  " + " / ".join("%s %d" % (k, v)
                          for k, v in sorted(cov["structural_by_kind"].items())),
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------- seed 回写
SEED_FIELDS = (
    "id", "kind", "rule", "source", "source_note",
    "hits", "misses", "partials", "status", "note", "history",
)


def ordered(c: dict) -> dict:
    """固定字段顺序，避免每次 sync 都产生纯顺序噪音的 diff。"""
    out = {k: c[k] for k in SEED_FIELDS if k in c}
    for k, v in c.items():
        if k not in out:
            out[k] = v
    return out


def merge_history(seed_h, run_h) -> list:
    """按 (date, result, note) 去重合并；seed 在前，保证履历不被回写截断。"""
    seen, out = set(), []
    for e in list(seed_h or []) + list(run_h or []):
        if not isinstance(e, dict):
            continue
        key = (e.get("date") or "", e.get("result") or "", e.get("note") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    out.sort(key=lambda x: (x.get("date") or "", x.get("result") or ""))
    return out


def build_synced_seed(run: dict, seed: dict, source: str) -> tuple:
    """返回 (新 seed, 摘要 dict)。任何会导致判据减少的情况都抛 ValueError。"""
    rmap = {c["id"]: c for c in run["criteria"]}
    smap = {c["id"]: c for c in seed["criteria"]}

    missing = sorted(set(smap) - set(rmap))
    if missing:
        raise ValueError(
            "seed 有 %d 条判据在 runtime 中缺失：%s —— 拒绝同步，防止误删判据"
            % (len(missing), ", ".join(missing))
        )

    added = sorted(set(rmap) - set(smap))
    scored, conflicts, recovered = [], [], []
    out_criteria = []

    for cid, rc in rmap.items():
        sc = smap.get(cid)
        new = ordered(dict(rc))
        if sc is None:
            # 新增判据：整条搬过去
            new["history"] = merge_history([], rc.get("history"))
            if not new["history"]:
                new.pop("history")
            out_criteria.append(new)
            continue

        sn = (sc.get("note") or "").strip()
        rn = (new.get("note") or "").strip()
        if sn and not rn:
            new["note"] = sc["note"]          # 守住结构性说明
            recovered.append(cid)
        elif sn and rn and sn != rn:
            # 说明文本被改过：seed 是审核过的条文，优先保留；runtime 的差异进履历，不静默丢弃
            conflicts.append((cid, sn, rn))
            new["note"] = sc["note"]

        hist = merge_history(sc.get("history"), rc.get("history"))
        if hist:
            new["history"] = hist
        else:
            new.pop("history", None)

        before = (sc["hits"], sc["misses"], sc["partials"], sc["status"])
        after = (new["hits"], new["misses"], new["partials"], new["status"])
        if before != after:
            scored.append("%s %s→%s" % (cid, before, after))
        out_criteria.append(new)

    synced = ordered(dict(seed))
    synced["criteria"] = out_criteria
    synced["generated"] = seed.get("generated")
    synced["synced_at"] = datetime.date.today().isoformat()
    synced["synced_from"] = source
    synced["_sync_note"] = (
        "本文件是分发物：全量判据 + 截至 synced_at 的累计计分（跨机器可继承）。"
        "`note` 为结构性说明（修正链），`history` 为逐次计分履历。"
        "新机器初始化：cp references/ledger.seed.json ledger.json"
    )
    return synced, {
        "added": added,
        "scored": scored,
        "recovered": recovered,
        "conflicts": conflicts,
        "total": len(out_criteria),
    }


# ---------------------------------------------------------------- 交付出门
def check_gate(run: dict, seed_path: str, day: str) -> list:
    """交付前自检。返回问题列表；空列表 = 通过。

    只查三件「静默失败」：
    ① 本期有没有计分（漏跑 score 时报告照样能写出来，这是最隐蔽的空转）
    ② pending_demote 有没有清（未写回状态的判据会继续参与推演）
    ③ seed 有没有落后（不回写 = 换机器就丢，等于没计分）
    """
    problems = []
    today_scored = [
        c["id"] for c in run["criteria"]
        if any(isinstance(h, dict) and h.get("date") == day for h in (c.get("history") or []))
    ]
    if not today_scored:
        problems.append("本期(%s)零计分：history 中无该日期的记录 → 报告第 5 节不是台账快照" % day)

    pending = summarize(run)["pending_demote"]
    if pending:
        problems.append("pending_demote 非空：%s → 先跑 demote" % ", ".join(pending))

    try:
        seed = load(seed_path)
    except (OSError, ValueError) as e:
        problems.append("seed 读不到：%s" % e)
    else:
        smap = {c["id"]: c for c in seed["criteria"]}
        rmap = {c["id"]: c for c in run["criteria"]}
        if len(smap) != len(rmap):
            problems.append("seed %d 条 vs runtime %d 条 → 跑 sync（新增判据尚未入库）"
                            % (len(smap), len(rmap)))
        elif seed.get("synced_at", "") < day:
            scored_now = sum(1 for i, c in rmap.items()
                             if i in smap and (c["hits"], c["misses"], c["partials"])
                             != (smap[i]["hits"], smap[i]["misses"], smap[i]["partials"]))
            if scored_now:
                problems.append("seed 落后：synced_at=%s < %s，且 %d 条计分未回写 → 跑 sync"
                                % (seed.get("synced_at") or "无", day, scored_now))
    return problems


# ---------------------------------------------------------------- CLI
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="判据台账计分与降级")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_rep = sub.add_parser("report", help="打印台账统计")
    p_rep.add_argument("--ledger", required=True)

    p_score = sub.add_parser("score", help="给某条判据记一次结果")
    p_score.add_argument("--ledger", required=True)
    p_score.add_argument("--id", required=True)
    p_score.add_argument("--result", required=True, choices=VALID_RESULTS)
    p_score.add_argument("--note", default="", help="本次判定的理由，写入 history，不覆盖 note")
    p_score.add_argument("--date", default="", help="默认今天")

    p_dem = sub.add_parser("demote", help="按规则批量降级并写回")
    p_dem.add_argument("--ledger", required=True)

    p_add = sub.add_parser("add", help="新增判据")
    p_add.add_argument("--ledger", required=True)
    p_add.add_argument("--id", required=True)
    p_add.add_argument("--rule", required=True)
    p_add.add_argument("--source", required=True)

    p_sync = sub.add_parser("sync", help="把 runtime 的判据与计分回写 seed")
    p_sync.add_argument("--ledger", required=True, help="运行时副本 ledger.json")
    p_sync.add_argument("--seed", required=True, help="分发物 references/ledger.seed.json")
    p_sync.add_argument("--source", default="", help="如「第 32 期 / 2026-11-13」")
    p_sync.add_argument("--dry-run", action="store_true", help="只报差异，不写文件")

    p_chk = sub.add_parser("check", help="交付前自检：计分/降级/seed 同步三件事")
    p_chk.add_argument("--ledger", required=True)
    p_chk.add_argument("--seed", required=True)
    p_chk.add_argument("--date", default="", help="默认今天")

    p_cov = sub.add_parser("coverage",
                           help="覆盖检查：J 系哪些从未计分、本期是否零计分（结构性条目不在此列）")
    p_cov.add_argument("--ledger", required=True)
    p_cov.add_argument("--date", default="", help="默认今天；用于判断「本期是否零计分」")
    p_cov.add_argument("--strict", action="store_true",
                       help="本期零计分时退出码 1（给交付前闸门用）")

    args = ap.parse_args(argv)
    try:
        data = load(args.ledger)
    except (OSError, ValueError) as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 2

    if args.cmd == "report":
        print(render_report(data))
        return 0

    if args.cmd == "coverage":
        day = args.date or datetime.date.today().isoformat()
        cov = coverage(data, day)
        print(render_coverage(cov))
        if args.strict and cov["scored_today_n"] == 0:
            return 1
        return 0

    if args.cmd == "score":
        target = next((c for c in data["criteria"] if c["id"] == args.id), None)
        if target is None:
            print("ERROR: 台账中无判据 %s" % args.id, file=sys.stderr)
            return 2
        before = target["status"]
        score_criterion(target, args.result)
        # 履历追加，绝不覆盖结构性 note（v0.4.0 修正）
        entry = {"date": args.date or datetime.date.today().isoformat(), "result": args.result}
        if args.note:
            entry["note"] = args.note
        target.setdefault("history", []).append(entry)
        save(args.ledger, data)
        print("%s 记 %s → %d 对 / %d 错 / %d 部分，状态 %s%s"
              % (args.id, args.result, target["hits"], target["misses"],
                 target["partials"], target["status"],
                 "（%s→%s）" % (before, target["status"]) if before != target["status"] else ""))
        return 0

    if args.cmd == "demote":
        changed = []
        for c in data["criteria"]:
            new = next_status(c)
            if new != c["status"]:
                changed.append("%s: %s→%s" % (c["id"], c["status"], new))
                c["status"] = new
        save(args.ledger, data)
        print("降级完成：" + ("；".join(changed) if changed else "无变化"))
        return 0

    if args.cmd == "add":
        if any(c["id"] == args.id for c in data["criteria"]):
            print("ERROR: 判据 %s 已存在" % args.id, file=sys.stderr)
            return 2
        data["criteria"].append(
            {"id": args.id, "rule": args.rule, "source": args.source,
             "hits": 0, "misses": 0, "partials": 0, "status": "active", "note": ""}
        )
        save(args.ledger, data)
        print("已新增 %s：%s" % (args.id, args.rule))
        return 0

    if args.cmd == "sync":
        try:
            seed = load(args.seed)
            synced, info = build_synced_seed(data, seed, args.source or "未标注")
        except (OSError, ValueError) as e:
            print("ERROR: %s" % e, file=sys.stderr)
            return 3

        print("sync 预览：runtime %d 条 → seed %d 条"
              % (len(data["criteria"]), info["total"]))
        print("  新增判据：%s" % (", ".join(info["added"]) if info["added"] else "无"))
        print("  计分变动：%s" % ("；".join(info["scored"]) if info["scored"] else "无"))
        if info["recovered"]:
            print("  结构性 note 从 seed 恢复：%s" % ", ".join(info["recovered"]))
        for cid, sn, rn in info["conflicts"]:
            print("  ⚠️ note 冲突 %s：保留 seed=%r，runtime=%r 已丢弃（需人工确认）"
                  % (cid, sn[:40], rn[:40]))

        if args.dry_run:
            print("--dry-run：未写入")
            return 0

        save(args.seed, synced)
        after = load(args.seed)
        ok = len(after["criteria"]) == len(data["criteria"])
        print("已写回 %s（%d 条）%s" % (args.seed, len(after["criteria"]),
                                        "｜校验通过" if ok else "｜⚠️ 条数不一致"))
        return 0 if ok else 3

    if args.cmd == "check":
        day = args.date or datetime.date.today().isoformat()
        problems = check_gate(data, args.seed, day)
        s = summarize(data)
        print("台账自检 %s：%d 条 / 活跃 %d / 观察 %d / 退役 %d"
              % (day, s["total"], s["active"], s["watch"], s["retired"]))
        if not problems:
            print("通过：本期已计分、无 pending_demote、seed 已同步")
            return 0
        for i, p in enumerate(problems, 1):
            print("  %d) %s" % (i, p))
        print("不通过 —— 报告第 5 节不得交付")
        return 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
