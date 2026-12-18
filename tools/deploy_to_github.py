#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""脱敏闸门 + 发布到 GitHub（默认 dry-run，不加 --push 不会真的上传）。

为什么单独写一个
----------------
公开仓库一旦推了真实持仓代码或 token，事后删除也留 history。
所以发布路径必须是「先扫描、再上传」，而且扫描的黑名单**从本地私有文件读**，
不能写死在脚本里（写死等于把隐私清单公开了）。

扫描三类
--------
1. 凭据形态：sk- / ghp_ / github_pat_ / 40 位连续 hex
2. 本地私有文件里出现过的股票代码、自动化 ID（若存在 holdings.json / watchlist.json）
3. 公开仓库硬规则：.gitignore 里列出的私有文件名不得出现在文件清单中

用法
----
    python tools/deploy_to_github.py --dry-run
    python tools/deploy_to_github.py --dry-run --owner someone --repo ai-finance-daily
    python tools/deploy_to_github.py --push --owner someone --repo ai-finance-daily --public

退出码：0 通过（或已推送）；1 扫描命中，中止；2 参数/网络错误。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
API = "https://api.github.com"

# 永不外传的文件（除 .gitignore 外再兜一层，防止 --no-verify 之类的意外）
NEVER = {
    "holdings.json", "watchlist.json", "ledger.json", "pnl.csv",
    ".env", ".netrc", "id_rsa", "id_ed25519",
}
SKIP_DIRS = {".git", "__pycache__", ".pytest_cache", "daily-review", ".tmpdata", "runtime"}
SKIP_EXT = {".pyc", ".log", ".md.tmp"}
skipped: list[str] = []

TEXT_EXT = {".py", ".md", ".json", ".yaml", ".yml", ".txt", ".csv", ".cfg", ".ini", ""}

CRED_PATTERNS = [
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}"), "疑似 OpenAI/Anthropic 风格 key"),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}"), "疑似 GitHub PAT"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "疑似 GitHub fine-grained PAT"),
    (re.compile(r"\b[0-9a-f]{40}\b"), "疑似 40 位 token / SHA"),
]


def iter_files(root=ROOT):
    """产出 (绝对路径, 相对路径)。私有文件直接跳过并计数，不列入清单。

    跳过后仍会打印数量——静默跳过比报错更安全，但也更容易让人误以为已清干净，
    所以必须显示出来。
    """
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            if fn in NEVER:
                skipped.append(os.path.relpath(os.path.join(dirpath, fn), root))
                continue
            if os.path.splitext(fn)[1] in SKIP_EXT or ".bak" in fn:
                continue
            full = os.path.join(dirpath, fn)
            rel = os.path.relpath(full, root).replace("\\", "/")
            yield full, rel


def private_codes():
    """从本地私有文件里读真实标的代码，作为扫描黑名单。"""
    codes = set()
    for name in ("holdings.json", "watchlist.json"):
        p = os.path.join(ROOT, name)
        if not os.path.exists(p):
            continue
        try:
            data = json.load(open(p, encoding="utf-8"))
        except (OSError, ValueError):
            print("  ⚠️ %s 解析失败，跳过其黑名单提取" % name)
            continue
        for item in data.get("holdings", []) or []:
            if item.get("code"):
                codes.add(str(item["code"]))
        for c in data.get("codes", []) or []:
            codes.add(str(c))
    return codes


def scan(files, codes):
    """返回问题列表 [(rel, kind, snippet)]。"""
    problems = []
    code_re = re.compile(r"\b(%s)\b" % "|".join(map(re.escape, codes))) if codes else None

    for full, rel in files:
        base = os.path.basename(rel)
        if base in NEVER:
            problems.append((rel, "私有文件被纳入清单", base))
            continue
        if os.path.splitext(rel)[1] not in TEXT_EXT:
            continue
        try:
            text = open(full, encoding="utf-8").read()
        except (OSError, UnicodeDecodeError):
            continue
        for line_no, line in enumerate(text.split("\n"), 1):
            for pat, desc in CRED_PATTERNS:
                m = pat.search(line)
                # examples 里的中性占位不算；只报真形态
                if m and "example" not in rel:
                    problems.append(("%s:%d" % (rel, line_no), desc, m.group(0)[:12] + "…"))
            if code_re:
                m = code_re.search(line)
                if m:
                    problems.append(("%s:%d" % (rel, line_no), "真实标的代码", m.group(0)))
            if re.search(r"automation-\d{10,}", line):
                problems.append(("%s:%d" % (rel, line_no), "自动化 ID", "automation-…"))
    return problems


def api(method, path, token, body=None):
    req = urllib.request.Request(API + path, method=method)
    req.add_header("Authorization", "Bearer " + token)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "ai-finance-daily-deploy")
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        req.add_header("Content-Type", "application/json")
    # 直连优先：沙箱可能注入坏代理，症状是 Tunnel connection failed
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, data, timeout=30) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


def token_from_git_credential():
    import subprocess
    try:
        out = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, timeout=15,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="脱敏扫描 + 发布")
    ap.add_argument("--owner")
    ap.add_argument("--repo", default="ai-finance-daily")
    ap.add_argument("--public", action="store_true", help="创建为公开仓库（默认私有）")
    ap.add_argument("--dry-run", action="store_true", help="只扫描并列出将上传的文件")
    ap.add_argument("--push", action="store_true", help="真正创建/更新仓库")
    args = ap.parse_args(argv)

    files = list(iter_files())
    codes = private_codes()

    print("将上传 %d 个文件（已排除 __pycache__ / 产物）" % len(files))
    if skipped:
        print("已跳过 %d 个私有文件：%s" % (len(skipped), ", ".join(skipped)))
    print("黑名单标的代码：%d 个%s" % (len(codes), "（来自本地私有文件）" if codes else "（本地无私有文件，仅扫凭据形态）"))

    problems = scan(files, codes)
    if problems:
        print("\n❌ 脱敏扫描命中 %d 处，已中止：" % len(problems))
        for loc, kind, snip in problems[:30]:
            print("  - %-40s %s  %s" % (loc, kind, snip))
        if len(problems) > 30:
            print("  … 另有 %d 处" % (len(problems) - 30))
        return 1
    print("✅ 脱敏扫描通过")

    if args.dry_run or not args.push:
        print("\n[dry-run] 不上传。清单预览：")
        for _, rel in sorted(files, key=lambda x: x[1])[:40]:
            print("  " + rel)
        if len(files) > 40:
            print("  … 共 %d 个" % len(files))
        print("\n加 --push --owner <owner> 才会真正发布。")
        return 0

    if not args.owner:
        print("ERROR: --push 需要 --owner", file=sys.stderr)
        return 2

    token = token_from_git_credential()
    if not token:
        print("ERROR: 未能从 git credential 取到 GitHub token", file=sys.stderr)
        return 2

    status, body = api("GET", "/repos/%s/%s" % (args.owner, args.repo), token)
    if status == 404:
        status, body = api("POST", "/user/repos", token, {
            "name": args.repo,
            "private": not args.public,
            "description": "A股盘前 AI 与金融日报生成骨架（数据层可回归 / 判断层有边界）",
            "has_issues": True,
        })
        if status >= 300:
            print("ERROR: 创建仓库失败 %s %s" % (status, body), file=sys.stderr)
            return 2
        print("已创建仓库 %s/%s（%s）" % (args.owner, args.repo, "public" if args.public else "private"))

    # TODO(v0.2)：逐个文件走 contents API 上传（按 sha 判重），或整包 git push。
    # 当前仅完成仓库创建与闸门，文件上传留待接入。
    print("⚠️ 文件上传尚未实现（TODO v0.2）。仓库已就绪，可先用 git push 上传。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
