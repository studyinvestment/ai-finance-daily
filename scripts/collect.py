#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""采集器 v0.6（L2–L4 已实现，唯一采集入口）。

当前实现范围
------------
✅ indices        腾讯 qt.gtimg.cn 批量，12 个 A 股指数
✅ overseas       新浪 hq.sinajs.cn：美股 / 港股 / 富时 A50 期货
✅ commodities    新浪 hf_* 系列：WTI / COMEX 金 / COMEX 银
✅ holdings       腾讯 qt 实时价 + 腾讯日 K 算 MA5/10/20/60
✅ watchlist      同 holdings（仅行情，不含均线成本）
✅ sectors        腾讯 getRank：hy 31 条（行业）+ gn 全量（概念），**资金单位万元**
✅ breadth        东财 clist 全 A 逐页计数；盘前只取家数；盘中/盘后落 runtime/breadth/
✅ news           东财 7×24 要闻，按标题指纹去重
✅ regime_inputs  部分：index_change_points + vol_chg_pct（东财 push2his 成交额）
✅ margin_chg      **沪深北全市场**两融余额日变动（中证数据每日 xlsx，深交所交叉校验，
                   2026-11-25 接通）；源排查见 collect_margin 上方注释
⬜ weight_contrib_points  需前 10 大市值个股权重明细（L5，暂用 3 只代理值）

⚠️ 单位契约（别再「统一」，2026-11-04 差 1e4 倍就是统一错的）
    indices[].amount            → **元**
    sectors[].zljlr / turnover  → **万元**（canary 判 U01 时自己 ×1e4）

输出 JSON 契约见 docs/schema.md；下游 regime.py / generate_report.py / canary 依赖它。

纪律
----
1. 所有请求显式 ProxyHandler({})，禁用 env 代理（沙箱会注入坏代理，见 docs/datasources.md）
2. 失败不静默：每个失败单元写进 missing，附 reason 与 fallback
3. 不猜默认值：拿不到就 None，让下游 --check 拦下来
4. 时间一致性：meta.snapshot_ts 记录行情快照时间，供报告披露「数据截至何时」
5. **一个脚本采完**：生产线只调这里，禁止现场另写采集（结构一变，下游全部要追）
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import io
import json
import os
import re
import ssl
import sys
import time
import urllib.request
import zipfile

SCHEMA_VERSION = "0.9.1"      # 0.9.1：weight_contrib_points 接通（新浪 sh_a 前10市值 +
                              #        东财 f116 上证总市值）→ regime 双轨判别不再每天降级；
                              #        regime_inputs 增 weight_contrib_detail
                              # 0.9：margin_chg 接通（中证数据 xlsx，沪深北全市场口径）+
                              #      regime_inputs 增 margin_basis / margin_detail，
                              #      canary 增 U08（两融量级，防元/亿元单位错）
                              # 0.8：指数带均线（indices[].ma5/10/20/60 + bars/last_bar）、
                              #      量能环比两条路径共用 _last_two_full（修盘前偏移错位）、
                              #      降级成功后 missing 销账（unmiss）
                              # 0.7：**盘前/竞价价口径修正**（settle_price / settle_index +
                              #      canary U07）—— 个股 f[3] 在 09:15–09:25 是集合竞价虚拟价，
                              #      不是收盘价；0.6 起的报告曾据此写出错误的持仓价与浮亏率。
                              # 0.6：sectors/breadth/news 转正 + meta.listed + 指数 12 个
                              # 0.5：canary 增加 warns/recorded（分位软带）；0.4：商品 quote_ts 补日期

# ---------------------------------------------------------------- 常量

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"

QT_HEADERS = {"User-Agent": UA, "Referer": "https://finance.qq.com/"}
SINA_HEADERS = {"User-Agent": UA, "Referer": "https://finance.sina.com.cn/"}
EM_HEADERS = {"User-Agent": UA, "Referer": "https://quote.eastmoney.com/"}

QT_URL = "https://qt.gtimg.cn/q=%s"
SINA_URL = "https://hq.sinajs.cn/list=%s"
KLINE_URL = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
             "?param=%s,day,,,%d,qfq")
EM_KLINE_URL = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
                "?secid=%s&fields1=f1,f2,f3,f4,f5,f6"
                "&fields2=f51,f52,f53,f54,f55,f56,f57&klt=101&fqt=1"
                "&end=20500101&lmt=%d")

# 板块行情（腾讯 getRank）。board_type 只认 hy / gn；count 上限 50，必须分页。
SECTOR_RANK_URL = ("https://proxy.finance.qq.com/cgi/cgi-bin/rank/pt/getRank"
                   "?board_type=%s&sort_type=price&direct=down&offset=%d&count=50")

# 全 A 逐页快照（东财 clist）。fs 覆盖 沪深主板 + 创业板 + 科创板 + 北交所，
# 与新浪 hs_a 的口径差异见 docs/datasources.md §13：东财 listed≈5916、新浪≈5574，
# 两源**不可横比**，涨跌家数只用东财这一路。
EM_CLIST_URL = ("https://push2.eastmoney.com/api/qt/clist/get"
                "?pn=%d&pz=100&po=0&np=1&fltt=2&invt=2&fid=f3"
                "&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
                "&fields=f2,f3,f12,f14")

# 资讯流（东财 7×24 快讯，column=350 为要闻）
EM_NEWS_URL = ("https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
               "?client=web&biz=web_news_col&column=350&order=1"
               "&needInteractData=0&page_index=1&page_size=%d&req_trace=1"
               "&fields=code,showTime,title,mediaName,summary,uniqueUrl")

# 权重股贡献点数（L5，v0.9.1 接通）。
#   前 10 大市值：新浪 sh_a 支持 sort=mktcap&asc=0（单页取 14 条足够）——
#                  东财 clist 是**路径级限流**（docs/datasources §12），2026-12-17 实测
#                  4 个镜像（push2 / 82 / 74 / push2delay）全断，不能靠它排市值。
#   上证总市值：东财 stock/get f116（元）；腾讯 qt 指数 f[45]（亿元）兜底。
#   单位：新浪 mktcap = 万元；f116 = 元；qt f[45] = 亿元 —— 全部归一到「元」再相除。
SINA_SH_CAP_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                   "Market_Center.getHQNodeData"
                   "?page=1&num=%d&sort=mktcap&asc=0&node=sh_a")
EM_INDEX_CAP_URL = ("https://push2.eastmoney.com/api/qt/stock/get"
                    "?secid=1.000001&fields=f43,f57,f58,f116,f117")
WEIGHT_TOP_N = 10

# 12 个指数：与生产线 raw 的指数覆盖面一致（v0.6 起原 7 个补到 12 个）。
# 名称以腾讯返回的 f[1] 为准，这里的第二个元素只是接口返回空名时的兜底。
INDICES = [
    ("sh000001", "上证指数"),
    ("sz399001", "深证成指"),
    ("sz399006", "创业板指"),
    ("sh000688", "科创50"),
    ("sh000698", "科创200"),
    ("sh000016", "上证50"),
    ("sh000300", "沪深300"),
    ("sh000905", "中证500"),
    ("sh000852", "中证1000"),
    ("sh000985", "中证全指"),
    ("sh000922", "中证红利"),
    ("bj899050", "北证50"),
]

OVERSEAS = [
    ("gb_dji", "道琼斯"),
    ("gb_ixic", "纳斯达克"),
    ("gb_inx", "标普500"),
    ("rt_hkHSI", "恒生指数"),
    ("rt_hkHSCEI", "国企指数"),
    ("rt_hkHSTECH", "恒生科技"),
    ("hf_CHA50CFD", "富时中国A50期货"),
]

COMMODITIES = [
    ("hf_CL", "WTI原油"),
    ("hf_GC", "COMEX黄金"),
    ("hf_SI", "COMEX白银"),
]

UNIMPLEMENTED = {
    # v0.6 起 sectors / breadth / news 已实现（见 Collector.collect_*），
    # v0.9 起 margin_chg 接通（collect_margin，交易所官网），
    # v0.9.1 起 weight_contrib_points 也接通（collect_weight_contrib，新浪市值+东财总市值）。
    # 目前无未实现项；保留这个 dict 是因为 skeleton()/build() 与测试都按它登记缺口。
}

# ---------------------------------------------------------------- 两融（L5，v0.9 接通）
#
# 源排查结论（2026-11-25 实测，别再走回头路）：
#   ① 东财 datacenter 的 RPT_MARGIN_MARKETSUM / RPT_RZRQ_LSHJ / RPT_MARGIN_DAILYSUM
#      → 全部返回「报表配置不存在, code 9501」：**报表已下架**，不是空返回。
#   ② 上交所 query.sse.com.cn/marketdata/tradedata/queryMargin.do
#      → 只给「最新一日、前 2000 只」的逐只明细：searchDate 传 2026-06-30 仍返回
#        opDate=20261124；pageNo=2 仍返回第 1 页（求和直接翻倍成 2 倍）。
#        日期与分页两个参数都**不生效** → 既拿不到历史、也拿不到全量 2019 只，弃用。
#   ③ 深交所 1837_xxpl → 一次请求给当日深市总量（亿元，带千分位），可用，但只有深市。
#   ④ ✅ 中证数据（证监会直属；2025-02-24 起两融每日数据由它统一披露）每日一个 xlsx，
#      含**沪深北全市场**的融资余额 / 融券余额 / 融资融券余额 等 18 项 —— 主源。
#
# 口径：margin_chg = **两融余额（沪深北全市场）的日变动**，与 regime.py 注释一致；
# 2026-11-25 与证券时报公告对账：融资余额 21,421.84 亿 = 沪 11,195.33 + 深 10,154.94
# + 北 71.57，**含北交所**；公告的「两市合计 21,350.27 亿」是剔除北交所的口径，别混用。
# 深市另取官方数做交叉校验（深市融资余额必须小于全市场合计，否则说明拿错数）。
CSDATA_INDEX_URL = "https://www.csdata.cn/cmsmc/cgfb/rzrqsj/rzrqscmrsjtj/index.html"
CSDATA_HEADERS = {"User-Agent": UA, "Referer": "https://www.csdata.cn/"}
CSDATA_LOOKBACK = 8            # 索引页第 1 页给 10 个交易日，够回溯两个有效日
CSDATA_DAY_URL = "https://www.csdata.cn%s"

SZSE_MARGIN_URL = ("https://www.szse.cn/api/report/ShowReport/data"
                   "?SHOWTYPE=JSON&CATALOGID=1837_xxpl&txtDate=%s&tab1PAGENO=1")
SZSE_HEADERS = {"User-Agent": UA, "Referer": "https://www.szse.cn/"}

# ---------------------------------------------------------------- HTTP


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

# 中证数据（csdata.cn）的证书链在本机被拦（自签），先用校验证书的正规通路，
# 只在**证书校验失败**时降级到不校验重试一次，并在 sources 留痕 ——
# 静默降级比不校验更危险：哪天换了张真证书我们就看不出来了。
_OPENER_INSECURE = urllib.request.build_opener(
    urllib.request.ProxyHandler({}),
    urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))


def _is_cert_error(e: BaseException) -> bool:
    """是不是「证书校验失败」这一类错误。

    urllib 会把 ssl.SSLError 包进 URLError.reason，直接 `except ssl.SSLError` 抓不到
    —— 2026-11-25 第一版就是这么静默失效的（降级分支根本没进）。
    """
    reason = getattr(e, "reason", e)
    if isinstance(reason, ssl.SSLError) or isinstance(e, ssl.SSLError):
        return True
    s = str(reason).lower()
    return "certificate_verify_failed" in s or "certificate verify failed" in s


def http_get(url: str, headers: dict | None = None, encoding: str = "utf-8",
             retries: int = 2, timeout: int = 12, allow_insecure: bool = False) -> str:
    """禁用 env 代理的 GET。失败重试后抛异常，由调用方登记 missing。

    allow_insecure=True：只对「证书校验失败」额外放行一次不校验请求（csdata.cn 用得上）。
    超时/连不上不在此列 —— 那不是证书的事。
    """
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers or QT_HEADERS)
            with _OPENER.open(req, timeout=timeout) as r:
                return r.read().decode(encoding, "replace")
        except Exception as e:                              # noqa: BLE001
            last = e
            if allow_insecure and _is_cert_error(e):
                req = urllib.request.Request(url, headers=headers or QT_HEADERS)
                with _OPENER_INSECURE.open(req, timeout=timeout) as r:
                    return r.read().decode(encoding, "replace")
        if i < retries:
            time.sleep(0.5 * (i + 1))
    raise RuntimeError("%s 请求失败：%s" % (url.split("?")[0], str(last)[:120]))


def http_get_bytes(url: str, headers: dict | None = None, retries: int = 1,
                   timeout: int = 30, allow_insecure: bool = True) -> bytes:
    """取二进制（xlsx 用）。证书校验失败时同样只降级一次。"""
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers or QT_HEADERS)
            with _OPENER.open(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:                              # noqa: BLE001
            last = e
            if allow_insecure and _is_cert_error(e):
                req = urllib.request.Request(url, headers=headers or QT_HEADERS)
                with _OPENER_INSECURE.open(req, timeout=timeout) as r:
                    return r.read()
        if i < retries:
            time.sleep(0.5 * (i + 1))
    raise RuntimeError("%s 请求失败：%s" % (url.split("?")[0], str(last)[:120]))


def _num(s, default=None):
    """安全转 float：'' / '--' / None / 非数字 → default。"""
    if s is None:
        return default
    s = str(s).strip().replace("%", "")
    if s in ("", "--", "null", "None", "-"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def _amt(v):
    """金额清洗：'10,154.94'（深交所带千分位）→ 10154.94；空值 → None。

    只做清洗，**不猜单位**：深交所 1837_xxpl 的字段本身就是亿元，上交所 rzye 是元，
    单位由调用方按源各自声明，函数不替它决定（11-04 的 ×1e4 就是这么来的）。
    """
    if v is None:
        return None
    s = str(v).strip().replace(",", "")
    if s in ("", "-", "--", "null", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _xlsx_metrics(blob: bytes) -> tuple[dict, str | None]:
    """读中证数据那种「指标名 → 数值」单列表 xlsx，返回 ({指标: 数值}, 数据日期)。

    不引 openpyxl / pandas：这条流水线只跑标准库（本机 python 3.13 里连 requests
    都没有），多一个依赖就多一个换机器直接挂的可能。
    版式假设 —— 中证数据每日两融表就是这个样子，变了会抛错，不会给出错数：
      · 每行**最后一个共享字符串单元格**是指标名，同一行 C 列的数值是它的值
      · C2 是 Excel 日期序列号（46350 → 2026-11-24），用来确认文件是哪一天的数据
    """
    z = zipfile.ZipFile(io.BytesIO(blob))
    names = z.namelist()
    strings: list[str] = []
    if "xl/sharedStrings.xml" in names:
        sx = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
        strings = [re.sub(r"<[^>]+>", "", s)
                   for s in re.findall(r"<t[^>]*>(.*?)</t>", sx, flags=re.S)]
    sheet = next((n for n in names if n.startswith("xl/worksheets/sheet")), None)
    if not sheet:
        raise RuntimeError("xlsx 没有 worksheet")
    xml = z.read(sheet).decode("utf-8", "replace")

    metrics: dict[str, float] = {}
    serial = None
    for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, flags=re.S):
        # 自闭合空单元格（<c r="A4" s="6"/>）必须先剔掉：否则 `<c[^>]*>` 会把它的
        # 「空」和下一个单元格的值一起吞进来 —— 2026-11-25 第一版就栽在这，
        # 融券余额 / 两融余额 全被解析成 0。本文件从第 4 行起 A 列正是这种空格。
        row = re.sub(r"<c[^>]*/>", "", row)
        label, val = None, None
        for attrs, inner in re.findall(r"<c([^>]*)>(.*?)</c>", row, flags=re.S):
            m_ref = re.search(r'r="([A-Z]+)(\d+)"', attrs)
            m_val = re.search(r"<v>(.*?)</v>", inner)
            if not m_val:
                continue
            col = m_ref.group(1) if m_ref else ""
            num = m_ref.group(2) if m_ref else ""
            if 't="s"' in attrs:                     # 共享字符串 → 指标名
                idx = _num(m_val.group(1))
                if idx is not None and 0 <= int(idx) < len(strings):
                    label = strings[int(idx)].strip()
            elif col == "C":                         # 数值列
                v = _num(m_val.group(1))
                if v is None:
                    continue
                if num == "2":
                    serial = v                       # 表头的日期序列号
                else:
                    val = v
        if label and val is not None:
            metrics[label] = val
    day = None
    if serial:
        day = (dt.date(1899, 12, 30) + dt.timedelta(days=int(serial))).isoformat()
    return metrics, day


class Collector:
    """一次采集的生命周期。missing 是公开属性，逐项追加，绝不吞错。"""

    def __init__(self, date: str):
        self.date = date
        self.missing: list[dict] = []
        self.sources: dict[str, str] = {}
        self.derived: dict = {}
        self._klines: dict[tuple[str, int], list[dict]] = {}

    def miss(self, item: str, reason: str, fallback: str = "") -> None:
        """登记一项缺失。同一 item 重复登记只保留最新原因，不堆重复行。"""
        for m in self.missing:
            if m.get("item") == item:
                m["reason"], m["fallback"] = reason, fallback
                return
        self.missing.append({"item": item, "reason": reason, "fallback": fallback})

    def unmiss(self, item: str, note: str = "") -> None:
        """降级成功后的**销账**：撤掉之前记的缺失条目。

        2026-11-24 的错法：东财成交额失败先记 `regime:vol_chg_pct` 缺失，
        退到腾讯日K后拿到了值，但 missing 没撤 —— 于是 payload 里
        `vol_chg_pct=21.02` 与「vol_chg_pct 缺失」同时存在，报告第七节说缺失、
        3.0 表说有值，读者无从判断该信哪个。
        「已经用别的方式拿到了」不等于「有缺失」，但降级的痕迹不能抹掉，
        所以 note 写进 derived，报告照样能披露口径来源。
        """
        before = len(self.missing)
        self.missing = [m for m in self.missing if m.get("item") != item]
        if note and len(self.missing) != before:
            self.derived.setdefault("degraded_notes", {})[item] = note

    # -------------------------------------------------- 腾讯 qt 批量

    def qt(self, codes: list[str]) -> dict[str, list[str]]:
        """返回 {带前缀代码: 字段列表}。空结果（如不存在的代码）自动跳过。"""
        out: dict[str, list[str]] = {}
        for i in range(0, len(codes), 50):
            chunk = codes[i:i + 50]
            raw = http_get(QT_URL % ",".join(chunk), QT_HEADERS, "gbk")
            for ln in raw.splitlines():
                if '="' not in ln:
                    continue
                key = ln.split("=", 1)[0].replace("v_", "").strip()
                body = ln.split('="', 1)[1].rstrip('";')
                fields = body.split("~")
                if len(fields) < 40 or not fields[1]:
                    continue                      # 退市 / 代码不存在
                out[key] = fields
        return out

    @staticmethod
    def qt_row(key: str, f: list[str]) -> dict:
        """腾讯行情字段映射。

        [1]名称 [2]代码 [3]现价 [4]昨收 [5]今开 [30]快照时间
        [31]涨跌额 [32]涨跌幅% [33]最高 [34]最低 [36]成交量(手)
        [37]成交额(万元) ← 必须 ×1e4 转元，这是最容易漏的单位换算
        """
        amt = _num(f[37])
        return {
            "code": key,
            "name": f[1],
            "close": _num(f[3]),
            "prev_close": _num(f[4]),
            "open": _num(f[5]),
            "high": _num(f[33]),
            "low": _num(f[34]),
            "change": _num(f[31]),
            "pct": _num(f[32]),
            "volume_lot": _num(f[36]),
            "amount": amt * 1e4 if amt is not None else None,
            "snapshot_raw": f[30],
        }

    # -------------------------------------------------- 新浪

    def sina(self, codes: list[str]) -> dict[str, list[str]]:
        raw = http_get(SINA_URL % ",".join(codes), SINA_HEADERS, "gbk")
        out: dict[str, list[str]] = {}
        for ln in raw.splitlines():
            if '="' not in ln:
                continue
            key = ln.split("=", 1)[0].replace("var hq_str_", "").strip()
            body = ln.split('="', 1)[1].rstrip('";')
            if body:
                out[key] = body.split(",")
        return out

    # -------------------------------------------------- 各采集单元

    def collect_indices(self, light: bool = False) -> list[dict]:
        """12 个 A 股指数。

        `light=True`（`--breadth-only`）时**不算均线**：均线要 70 根日K，12 个指数
        并发也要几秒，而轻量模式只用 `amount` 给 U01 做分母、用两个指数的快照判 U04，
        拉均线纯属浪费。轻量模式只对沪指/深成指做 settle_index（各 5 根 K）。
        """
        codes = [c for c, _ in INDICES]
        qt = self.qt(codes)
        if not light:
            self.preload_klines(codes, 70)
        need_settle = set(codes) if not light else {"sh000001", "sz399001"}
        rows = []
        for code, fallback_name in INDICES:
            f = qt.get(code)
            if not f:
                self.miss("index:" + code, "腾讯返回空（代码不存在或接口异常）")
                continue
            row = self.qt_row(code, f)
            row["name"] = row["name"] or fallback_name
            # v0.8：指数也带均线。此前只有持仓/自带有 ma*，报告每期都要自己
            # 复算 140 根 fqkline（第七节原文「payload 的 indices 无均线字段，
            # 本期均线全部复算」）—— 数据在 payload 里、判断却在报告里算，
            # 就会出现「同一张表两个数来自两条口径」的老问题。
            if not light:
                row = self.with_ma(row, code)
            if code in need_settle:
                row = self.settle_index(row)
            rows.append(row)
        if rows:
            self.sources["index"] = "tencent_qt"
        else:
            self.miss("indices", "腾讯 qt 全部为空", "报告不得输出指数点位")
        return rows

    def collect_overseas(self) -> list[dict]:
        sina = self.sina([c for c, _ in OVERSEAS])
        rows = []
        for code, fallback_name in OVERSEAS:
            f = sina.get(code)
            if not f:
                self.miss("overseas:" + code, "新浪返回空")
                continue
            row = self._parse_sina_quote(code, fallback_name, f)
            if row:
                rows.append(row)
        if rows:
            self.sources["overseas"] = "sina_hq"
        return rows

    def collect_commodities(self) -> list[dict]:
        sina = self.sina([c for c, _ in COMMODITIES])
        rows = []
        for code, fallback_name in COMMODITIES:
            f = sina.get(code)
            if not f:
                self.miss("commodity:" + code, "新浪返回空")
                continue
            row = self._parse_sina_quote(code, fallback_name, f)
            if row:
                rows.append(row)
        if rows:
            self.sources["commodities"] = "sina_hq"
        return rows

    # -------------------------------------------------- 板块 / 广度 / 资讯

    def collect_sectors(self, boards=("hy", "gn")) -> dict:
        """板块行情与资金流。hy 是行业（报告用它），gn 是概念（选股用）。

        行业板块必须是 31 条：多/少都说明口径或分页变了（U02 粒度）。
        概念板块不设下限 —— 腾讯会随时增删概念，写死条数就是给未来埋雷。
        """
        out = {"hy": [], "gn": []}
        for b in boards:
            try:
                raw = sector_funds(b)
            except Exception as e:                          # noqa: BLE001
                self.miss("sectors." + b, "腾讯 getRank 失败：%s" % str(e)[:110],
                          "报告板块节留空并注明「未采集」，不得用旧数据顶替")
                continue
            out[b] = [norm_sector_row(r) for r in raw]
            if out[b]:
                self.sources["sectors_" + b] = "tencent_getrank"
            else:
                self.miss("sectors." + b, "getRank 返回空列表", "板块节留空")
        if out["hy"] and len(out["hy"]) != 31:
            self.miss("sectors.hy", "行业板块 %d 条（预期 31 条）" % len(out["hy"]),
                      "U02 粒度异常：分页截断或腾讯改了板块口径")
        return out

    def collect_breadth(self, slot: str | None = None) -> dict:
        """全 A 涨跌家数。盘前只取家数，不取涨跌（盘前涨跌天然为 0，取了就是假数据）。

        返回字段同时给 `listed` 和 `listed_total`：canary 读前者，报告与午间
        skill 的历史文件用后者，两边都不用改。
        """
        slot = slot or infer_slot()
        br = {"slot": slot, "listed": None, "listed_total": None,
              "valid_total": None, "up": None, "down": None, "flat": None,
              "missing": None, "up_ratio_valid": None, "as_of": None,
              "status": "unknown", "method": None, "source": None}

        # 家数是静态值，任何时段都能取；取不到也不阻断（U03 有现场兜底）
        try:
            br["listed"] = br["listed_total"] = sina_listed()
            self.sources["listed"] = "sina_hs_a"
        except Exception as e:                              # noqa: BLE001
            self.miss("breadth.listed", "新浪家数失败：%s" % str(e)[:100],
                      "U03 稍后现场重试，可能记 error")

        if slot == "pre":
            br["status"] = "pre"
            br["method"] = "盘前跳过：无当日涨跌，家数已单独取"
            self.miss("breadth.updown", "盘前无当日涨跌家数（取到的全是 0）",
                      "报告不输出当日广度，引用最近有效日期并标注日期")
            return br

        br["source"] = "em_clist"
        try:
            pages, bad_pages = fetch_breadth_pages()
        except Exception as e:                              # noqa: BLE001
            # 东财 push2 是路径级间歇限流（见 docs/datasources.md §12）。
            # 降级到新浪 hs_a —— 但必须**整体换源**，不能「东财拿几页、新浪补几页」：
            # 家数与涨跌不同源时，占比的分子分母不是一批股票，算出来没有意义。
            try:
                pages, bad_pages = fetch_breadth_pages_sina()
                br["source"] = "sina_hs_a"
                self.miss("breadth.source",
                          "东财 clist 失败（%s），已降级新浪 hs_a" % str(e)[:60],
                          "当日涨跌家数为新浪口径（约 5580 只），与东财口径不可横比")
            except Exception as e2:                          # noqa: BLE001
                br["status"] = "degraded"
                br["method"] = "东财与新浪均取数失败，仅保留家数"
                self.miss("breadth.updown",
                          "东财失败(%s)；新浪亦失败(%s)" % (str(e)[:50], str(e2)[:50]),
                          "当日广度缺失；家数仍可用，不得用旧文件顶替涨跌数")
                return br

        if not pages:
            # 接口通、但一页有效数据都没有：多半是 fs 口径被改，不能当「0 涨 0 跌」
            br["status"] = "degraded"
            br["method"] = "东财 clist 返回 0 页，疑似 fs 口径变更"
            self.miss("breadth.updown", "东财 clist 返回 0 页", "当日广度缺失，禁止用旧值顶替")
            return br

        br.update(parse_breadth(pages, br["listed"]))
        br["status"] = "ok"
        br["as_of"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        if br.get("source") == "sina_hs_a":
            br["method"] = ("新浪 hs_a 逐页计数(num=100)，上涨占比按有效样本算；"
                            "东财限流期间的口径替代，与东财口径不可横比")
            # 新浪历史坑：changepercent 曾连续多期全为 0 —— 接口正常、字段正常、值全错。
            # 真实市场不可能全平盘，命中就是坑复发，必须判不可用而不是写「0 涨 0 跌」。
            if br["valid_total"] and (br["up"] + br["down"]) == 0:
                br["status"] = "degraded"
                br["method"] = "新浪降级源返回全平盘（疑似 changepercent 全 0 历史坑），不采信"
                for k in ("up", "down", "flat", "up_ratio_valid"):
                    br[k] = None
                self.miss("breadth.updown",
                          "新浪降级源 %d 条全为平盘，疑似历史「全 0」故障复发" % br["valid_total"],
                          "当日广度判为不可用；禁止写成「全市场 0 涨 0 跌」")
                return br

        if bad_pages:
            # 缺页不是全废：少 1 页约少 100 只（1.8%）。但必须标 partial 并写明页码，
            # 否则一份「少了两页」的广度和全量日放在一起比，就是静默偏差。
            br["status"] = "partial"
            br["method"] = ("全A逐页精确计数(pz=100)；缺页 %s（覆盖偏少，不宜与全量日直接横比）"
                            % ",".join(str(x) for x in bad_pages))
            self.miss("breadth.pages", "缺页 %s" % bad_pages,
                      "广度按现有页统计，已标 partial；报告需注明覆盖不全")

        if not br["valid_total"] or br["valid_total"] < 4000:
            self.miss("breadth.updown", "有效样本仅 %s 条（<4000）" % br["valid_total"],
                      "东财返回残缺，广度结论不可用")
            br["status"] = "partial"
        elif br["listed"] and abs(br["listed_total"] - br["listed"]) / br["listed"] > 0.15:
            self.miss("breadth.scope",
                      "东财全量 %d 与新浪家数 %d 偏差 >15%%"
                      % (br["listed_total"], br["listed"]),
                      "两者口径本不同（约 6%%），偏差这么大说明 fs 口径变了")

        if slot in ("intra", "post"):
            write_breadth(br, self.date)
        return br

    def collect_news(self, limit: int = 40) -> list[dict]:
        """东财 7×24 要闻。只做清洗与去重，分级（impact）留给报告层。"""
        try:
            txt = http_get(EM_NEWS_URL % limit, EM_HEADERS, "utf-8", retries=1)
            rows = parse_news(json.loads(txt or "{}"))
        except Exception as e:                              # noqa: BLE001
            self.miss("news", "东财资讯接口失败：%s" % str(e)[:110],
                      "报告资讯节留空并注明「未采集」")
            return []
        if rows:
            self.sources["news"] = "eastmoney_7x24"
        else:
            self.miss("news", "接口返回 0 条", "资讯节留空")
        return rows

    def _parse_sina_quote(self, code, fallback_name, f) -> dict | None:
        """新浪三套字段布局，按前缀分派。

        gb_* 美股 ：[0]名 [1]价 [2]涨跌% [3]时间 [4]涨跌额 [5]开 [6]高 [7]低 [26]昨收
        rt_hk* 港股：[0]代码 [1]名 [2]开 [3]昨收 [4]高 [5]低 [6]现价 [7]涨跌额
                     [8]涨跌% [17]日期 [18]时间
        hf_* 期货  ：[0]价 [4]高 [5]低 [6]时间 [7]昨收 [8]今开 [12]日期 [13]名
        """
        stale = False
        if code.startswith("gb_"):
            close, pct = _num(f[1]), _num(f[2])
            chg = _num(f[4]) if len(f) > 4 else None
            prev = _num(f[26]) if len(f) > 26 else None
            row = {"name": f[0] or fallback_name, "close": close, "pct": pct,
                   "change": chg, "open": _num(f[5]), "high": _num(f[6]),
                   "low": _num(f[7]), "prev_close": prev,
                   "quote_ts": f[3] if len(f) > 3 else None}
        elif code.startswith("rt_hk"):
            close, prev = _num(f[6]), _num(f[3])
            if not close:                                  # 盘前返回零值
                close = prev
                stale = True
            pct = _num(f[8])
            if stale:
                pct = None
                self.miss("overseas:" + code, "港股盘前返回零值，已用昨收兜底，涨跌幅置空",
                          "开盘后重取")
            row = {"name": f[1] or fallback_name, "close": close, "pct": pct,
                   "change": _num(f[7]), "open": _num(f[2]), "high": _num(f[4]),
                   "low": _num(f[5]), "prev_close": prev,
                   "quote_ts": ((f[17] + " " + f[18]).strip()
                                if len(f) > 18 else None)}
        elif code.startswith("hf_"):
            close, prev = _num(f[0]), _num(f[7]) if len(f) > 7 else None
            pct = round((close - prev) / prev * 100, 2) if close and prev else None
            # 日期在 f[12]、时间在 f[6]。只取 f[6] 会丢掉日期，下游「停更」检查
            # 就永远看不到商品这一路（旧版本就是这么丢的）。
            _d = f[12].strip() if len(f) > 12 and f[12].strip() else ""
            _t = f[6].strip() if len(f) > 6 and f[6].strip() else ""
            row = {"name": f[13] if len(f) > 13 else fallback_name,
                   "close": close, "pct": pct, "change": (
                       round(close - prev, 3) if close and prev else None),
                   "open": _num(f[8]) if len(f) > 8 else None,
                   "high": _num(f[4]), "low": _num(f[5]), "prev_close": prev,
                   "quote_ts": ("%s %s" % (_d, _t)).strip() or None}
        else:
            return None
        row["code"] = code
        if stale:
            row["stale"] = True
        return row

    # -------------------------------------------------- 日 K / 均线

    def kline(self, code: str, n: int = 70) -> list[dict]:
        key = (code, n)
        if key in self._klines:                     # 预取命中，避免重复请求
            return self._klines[key]
        j = json.loads(http_get(KLINE_URL % (code, n), QT_HEADERS))
        d = (j.get("data") or {}).get(code) or {}
        rows = d.get("qfqday") or d.get("day") or []
        out = [{"date": r[0], "open": _num(r[1]), "close": _num(r[2]),
                "high": _num(r[3]), "low": _num(r[4]),
                "volume_lot": _num(r[5])} for r in rows]
        self._klines[key] = out
        return out

    def preload_klines(self, codes: list[str], n: int = 70, workers: int = 4) -> None:
        """并发预取日 K，写进缓存供 `with_ma()` 命中。

        指数均线进 payload 之后，全量采集要拉 12 个指数 × 70 根 K。串行实测把
        一次采集从 34 秒拖到 **74.6 秒**（2026-11-24 13:29 实测），并发后回到 40 秒上下。
        子线程**只负责取数据**，异常带回主线程再登记 missing —— 避免多线程写
        `self.missing` 导致顺序错乱、也避免某个线程抛异常后整批丢失。
        """
        if not codes:
            return

        def _one(code: str):
            try:
                return code, self.kline(code, n), None
            except Exception as e:                  # noqa: BLE001
                return code, None, str(e)[:100]

        try:
            with cf.ThreadPoolExecutor(max_workers=workers) as ex:
                results = list(ex.map(_one, codes))
        except Exception as e:                      # noqa: BLE001
            self.miss("kline:preload", "并发预取失败：%s" % str(e)[:100],
                      "退回串行逐只拉取")
            return
        for code, k, err in results:
            if k:
                self._klines[(code, n)] = k
            elif err:
                self.miss("kline:" + code, err, "均线留空，该指数按原样输出")

    def with_ma(self, row: dict, code: str, periods=(5, 10, 20, 60)) -> dict:
        for n in periods:
            row["ma%d" % n] = None
        try:
            k = self.kline(code, 70)
        except Exception as e:                              # noqa: BLE001
            row["ma_status"] = "kline 失败：%s" % str(e)[:80]
            self.miss("kline:" + code, str(e)[:120], "均线留空，持仓诊断降级")
            return row
        closes = [r["close"] for r in k if r["close"]]
        if not closes:
            row["ma_status"] = "kline 空返回"
            self.miss("kline:" + code, "空返回", "均线留空")
            return row
        for n in periods:
            if len(closes) >= n:
                row["ma%d" % n] = round(sum(closes[-n:]) / n, 3)
        row["bars"] = len(closes)
        row["last_bar"] = k[-1]["date"]
        # 供 settle_price 用：日 K 最后一根的收盘与再前一根的收盘。
        # 盘前 f[3] 不可信时，这两个值才是「上一交易日收盘 + 当日涨跌幅」的正解。
        row["k_last_close"] = k[-1]["close"]
        if len(closes) >= 2:
            row["k_prev_close"] = closes[-2]
        return row

    def settle_price(self, row: dict) -> dict:
        """把「盘前 / 集合竞价」的假成交价钉回真实收盘价。

        **为什么必须做**：腾讯 qt 的 f[3]（现价）在 09:15–09:25 是**集合竞价虚拟成交价**，
        14:57–15:00 是收盘竞价虚拟价，两者都不是成交价。2026-11-24 的产线就栽在这：
        09:15:36 取到 000625 的 f[3]=14.10，而 11-23 真收盘是 13.79（f[4]），
        报告据此写出「收 14.10（+2.25%）」「浮亏 -23.29%」，并推出
        「价格离 MA5 只差 0.04 元」这种自相矛盾的结论（MA 是按日 K 算的，是对的）。

        **判据不靠时钟，靠数据**：日 K 最后一根的日期 < 快照日 ⇒ 当日还没形成 K 线
        ⇒ f[3] 不是当日成交价 ⇒ 回退到日 K 最后一根的收盘。
        这样盘中（当日 K 已形成）完全不受影响，也自动覆盖「节假日/停牌/延迟开盘」。
        时钟判断会误伤：09:30 整成交、但当日 K 可能还没落地。

        修正后 `close` = 上一交易日收盘，`pct` = **上一交易日**的涨跌幅（不是 0），
        `quote_price` 保留原始 f[3] 供复盘对账。
        """
        last_bar = str(row.get("last_bar") or "")[:10]
        snap = _date_of(row.get("snapshot_raw")) or ""
        if not last_bar or not snap or last_bar >= snap:
            return row                      # 当日 K 已形成，f[3] 就是真实现价
        row["quote_price"] = row.get("close")
        last_c = row.get("k_last_close")
        prev_c = row.get("k_prev_close")
        if last_c is None:
            last_c = row.get("prev_close")   # 日 K 取不到时的兜底
        if last_c is None:
            return row
        row["close"] = last_c
        if prev_c:
            row["change"] = round(last_c - prev_c, 3)
            row["pct"] = round((last_c / prev_c - 1) * 100, 2)
        row["price_basis"] = "kline(%s，快照日 %s 未形成日K，f[3]=%s 为竞价虚拟价)" % (
            last_bar, snap, row.get("quote_price"))
        return row

    def settle_index(self, row: dict) -> dict:
        """指数版的 settle_price。

        指数在 09:15 的 f[3] 与 f[4] 几乎相等（竞价不影响指数），点位误差可忽略，
        但 **`pct` 会被算成 0.00%** —— 报告若直接读 payload 的 pct，就会把
        「上证 +0.15%」写成「上证 0.00%」。所以这里仍按日 K 回填上一交易日涨跌幅。

        v0.8：**优先用 `with_ma()` 已落地的 `last_bar` / `k_last_close` / `k_prev_close`**
        —— 指数均线进 payload 之后，K 线已经拉过一遍，这里再拉一次纯属浪费。
        只有没被预处理过（直接单测调用、或 with_ma 的 kline 失败）才自己补拉；
        仍取不到两根就原样返回，**不猜**（北证50 的腾讯接口有时只回当日一根）。
        """
        snap = _date_of(row.get("snapshot_raw")) or ""
        last_bar = str(row.get("last_bar") or "")[:10]
        last_c = _num(row.get("k_last_close"))
        prev_c = _num(row.get("k_prev_close"))
        if not last_bar or not last_c:
            try:
                k = self.kline(row["code"], 5)
            except Exception:                               # noqa: BLE001
                return row
            if len(k) < 2 or not k[-1].get("close") or not k[-2].get("close"):
                return row
            last_bar = str(k[-1]["date"])[:10]
            last_c, prev_c = k[-1]["close"], k[-2]["close"]
        if not snap or last_bar >= snap:
            return row                      # 已有当日 K，f[3]/pct 有效
        if not last_c or not prev_c:
            return row
        row["quote_price"] = row.get("close")
        row["close"] = round(last_c, 3)
        row["change"] = round(last_c - prev_c, 2)
        row["pct"] = round((last_c / prev_c - 1) * 100, 2)
        row["price_basis"] = "kline(%s)" % last_bar
        return row

    # -------------------------------------------------- 持仓 / 自选

    def _load_codes(self, path: str, key: str) -> list[dict]:
        """读持仓/自选配置，**同时接受** dict 列表与 [code, name, cost] 行数组。

        T28（长期未修）：`holdings.json` 一直写成行数组
        `[["sz000625","长安汽车",12.50], ...]`，而这里原先只认 `h["code"]`，
        于是每期都要手搓一个 `holdings_compat_*.json` 才跑得起来。
        现在两种形态都归一化成 dict，兼容层彻底不需要了。
        """
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
        raw = cfg.get(key) or cfg.get("holdings") or cfg.get("codes") or []
        ctx = cfg.get("hold_ctx") or {}
        out = []
        for it in raw:
            if isinstance(it, dict):
                rec = dict(it)
            elif isinstance(it, (list, tuple)) and it:
                rec = {"code": it[0],
                       "name": it[1] if len(it) > 1 else None,
                       "cost": it[2] if len(it) > 2 else None,
                       "shares": it[3] if len(it) > 3 else None}
            else:
                continue
            extra = ctx.get(str(rec.get("code")))
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if rec.get(k) is None:      # 行数组/空值才用 hold_ctx 补
                        rec[k] = v
            out.append(rec)
        return out

    def collect_portfolio(self, holdings_path: str | None,
                          watchlist_path: str | None) -> tuple[list, list]:
        holdings, watch = [], []

        if holdings_path:
            try:
                items = self._load_codes(holdings_path, "holdings")
            except Exception as e:                          # noqa: BLE001
                self.miss("holdings", "读取失败：%s" % str(e)[:100])
                items = []
            if items:
                codes = [to_prefixed(h["code"]) for h in items]
                qt = self.qt(codes)
                for h in items:
                    code = to_prefixed(h["code"])
                    f = qt.get(code)
                    if not f:
                        self.miss("holding:" + str(h.get("code")),
                                  "行情取不到（代码不存在 / 已退市 / 停牌）",
                                  "该只标『行情缺失』并跳过浮盈亏")
                        continue
                    row = self.qt_row(code, f)
                    row["code"] = str(h["code"])
                    row["name"] = h.get("name") or row["name"]
                    # 顺序不可换：with_ma 先落地 last_bar / k_last_close，
                    # settle_price 才判得出「当日 K 是否已形成」。
                    row = self.with_ma(row, code)
                    row = self.settle_price(row)
                    cost = h.get("cost")
                    row["cost"] = cost
                    # 成本未记录时必须是 None，填 0 会算出 -100% 假浮亏
                    row["pl_pct"] = (round((row["close"] - cost) / cost * 100, 2)
                                     if cost and row["close"] else None)
                    row["shares"] = h.get("shares")
                    row["note"] = h.get("note")
                    holdings.append(row)
                if holdings:
                    self.sources["holdings"] = "tencent_qt"

        if watchlist_path:
            try:
                cfg = json.load(open(watchlist_path, encoding="utf-8"))
                codes_raw = cfg.get("codes") or []
                allowed = cfg.get("board_whitelist")
                banned = cfg.get("board_blacklist") or []
            except Exception as e:                          # noqa: BLE001
                self.miss("watchlist", "读取失败：%s" % str(e)[:100])
                codes_raw, allowed, banned = [], None, []
            if codes_raw:
                codes = [to_prefixed(c) for c in codes_raw]
                qt = self.qt(codes)
                for c in codes_raw:
                    code = to_prefixed(c)
                    f = qt.get(code)
                    if not f:
                        self.miss("watch:" + str(c), "行情取不到")
                        continue
                    row = self.qt_row(code, f)
                    row["code"] = str(c)
                    row["board_ok"] = is_board_ok(str(c), allowed, banned)
                    # 自选同样过一遍盘前口径修正 —— 竞价虚拟价对选股/T0 一样是毒
                    row = self.settle_price(self.with_ma(row, code))
                    watch.append(row)
                if watch:
                    self.sources["watchlist"] = "tencent_qt" + (
                        "（含板块白名单过滤）" if allowed else "")
        return holdings, watch

    # -------------------------------------------------- regime 入参

    def collect_weight_contrib(self, indices: list[dict], out: dict) -> None:
        """权重股贡献点数（L5，v0.9.1 接通）。

        「前 10 大市值个股贡献的点数」——与 regime.py 的 w_contrib 定义对齐：
        前 10 大贡献点数 ÷ 指数涨跌点数，≥50% 判护盘（双轨市）。
        取数三步，任一步失败都照实登记 missing（regime 自动降级），不猜数：
          1) 新浪 sh_a 按总市值倒序（万元）→ 前 10 只 + 各自涨跌幅
          2) 上证总市值：东财 stock/get f116（元）→ 腾讯 qt 指数 f[45]（亿元）兜底
          3) 纯函数 calc_weight_contrib 算点数
        时段一致性：新浪 changepercent 盘前 = 上一交易日涨跌，盘中/盘后 = 当日实盘，
        与 indices 快照同段（do_not：盘前拿上一日、盘中拿实时，会拼出跨日比值）。
        """
        sh = next((r for r in indices if r.get("code") == "sh000001"), None)
        prev = _num(sh.get("prev_close")) if sh else None
        if not prev and sh:
            c, ch = _num(sh.get("close")), _num(sh.get("change"))
            prev = (c - ch) if (c is not None and ch is not None) else None
        if not prev or prev <= 0:
            self.miss("regime:weight_contrib_points", "上证昨收取不到，无法折算贡献点数",
                      "regime 判别将主动降级为保守口径")
            return

        try:
            raw = http_get(SINA_SH_CAP_URL % (WEIGHT_TOP_N + 4), SINA_HEADERS,
                           "utf-8", retries=1)
            rows = json.loads(raw)
        except Exception as e:                              # noqa: BLE001
            self.miss("regime:weight_contrib_points",
                      "新浪 sh_a 总市值排序失败：%s" % str(e)[:80],
                      "regime 判别将主动降级为保守口径")
            return

        top = []
        for r in (rows or []):
            cap, pct = _num(r.get("mktcap")), _num(r.get("changepercent"))
            if not cap or cap <= 0 or pct is None:
                continue                                    # 停牌/无报价：跳过，不补 0
            top.append({"code": str(r.get("symbol") or ""), "name": r.get("name") or "",
                        "cap": cap, "pct": pct})
            if len(top) >= WEIGHT_TOP_N:
                break
        if len(top) < WEIGHT_TOP_N:
            self.miss("regime:weight_contrib_points",
                      "新浪 sh_a 市值前 10 只只取到 %d 只" % len(top),
                      "regime 判别将主动降级为保守口径")
            return

        cap_total, cap_src = None, None
        try:
            j = json.loads(http_get(EM_INDEX_CAP_URL, EM_HEADERS, "utf-8", retries=1))
            v = _num(((j or {}).get("data") or {}).get("f116"))
            if v and v > 0:
                cap_total, cap_src = v, "eastmoney_f116"
        except Exception:                                   # noqa: BLE001
            pass
        if not cap_total:
            try:
                f = (self.qt(["sh000001"]) or {}).get("sh000001")
                v = _num(f[45]) if f and len(f) > 45 else None
                if v and v > 0:
                    cap_total, cap_src = v * 1e8, "tencent_qt_f45"
            except Exception:                               # noqa: BLE001
                pass
        if not cap_total:
            self.miss("regime:weight_contrib_points",
                      "上证总市值取不到（东财 f116 / 腾讯 f45 均失败）",
                      "regime 判别将主动降级为保守口径")
            return

        pts, items = calc_weight_contrib(top, cap_total, prev)
        top_cap_yi = round(sum(float(r["cap"]) for r in top) / 1e4, 1)
        out["weight_contrib_points"] = pts
        out["weight_contrib_detail"] = {
            "top_n": len(items), "cap_source": cap_src,
            "top_cap_yi": top_cap_yi,
            "total_cap_yi": round(cap_total / 1e8, 1),
            "index_prev_close": prev,
            "items": items,
        }
        self.sources["weight_contrib"] = "sina_sh_a_mktcap+" + cap_src
        self.derived["weight_contrib_ref"] = (
            "前10大市值合计 %.0f 亿 / 上证总市值 %.0f 亿（占比 %.1f%%）；"
            "贡献 %+.2f 点；上证涨跌 %+.2f 点"
            % (top_cap_yi, cap_total / 1e8, top_cap_yi / (cap_total / 1e8) * 100,
               pts, _num(sh.get("change")) or 0))

    def collect_regime(self, indices: list[dict]) -> dict:
        out = {"weight_contrib_points": None, "weight_contrib_detail": None,
               "index_change_points": None,
               "margin_chg": None, "margin_basis": None, "margin_detail": None,
               "vol_chg_pct": None}

        sh = next((r for r in indices if r["code"] == "sh000001"), None)
        if sh:
            out["index_change_points"] = sh["change"]
            self.derived["index_change_points_ref"] = "上证 %s 快照，涨跌 %.2f 点" % (
                sh.get("snapshot_raw"), sh["change"] or 0)
        else:
            self.miss("regime:index_change_points", "上证指数缺失")

        self.collect_weight_contrib(indices, out)

        # 两融：真去取数（v0.9）。取不到就照实登记 missing，不用别的市场顶替。
        if os.environ.get("AI_FINANCE_SKIP_MARGIN"):
            self.miss("regime:margin_chg", "AI_FINANCE_SKIP_MARGIN=1，按需跳过",
                      "regime 判别将主动降级为保守口径")
        else:
            self.collect_margin(out)

        today = str(self.date)[:10]
        now = dt.datetime.now()
        # 「当日 K 是否走完」只能靠时钟：15:00 前当日成交额必然偏低，不能参与环比。
        # （价格口径那件事不靠时钟靠数据，这里没有等价的数据判据，如实按时段判。）
        intra = now.strftime("%Y-%m-%d") == today and now.hour * 60 + now.minute < 15 * 60

        try:
            pair = _last_two_full(self.em_amounts("1.000001", 6), today, intra)
            if not pair:
                raise RuntimeError("东财返回的完整交易日不足 2 个")
            (d0, a0), (d1, a1) = pair
            out["vol_chg_pct"] = round((a1 - a0) / a0 * 100, 2)
            self.derived["vol_chg_ref"] = "%s→%s 成交额 %.0f→%.0f 亿" % (
                d0, d1, a0 / 1e8, a1 / 1e8)
            self.sources["amount"] = "eastmoney_push2his"
        except Exception as e:                              # noqa: BLE001
            self.miss("regime:vol_chg_pct", "东财成交额失败：%s" % str(e)[:100],
                      "退化为按成交量(手)口径，报告须注明")
            try:
                k = self.kline("sh000001", 10)
                pair = _last_two_full([(r["date"], r["volume_lot"]) for r in k],
                                      today, intra)
                if not pair:
                    raise RuntimeError("腾讯日K完整交易日不足 2 个")
                (d0, v0), (d1, v1) = pair
                out["vol_chg_pct"] = round((v1 - v0) / v0 * 100, 2)
                self.derived["vol_chg_ref"] = ("腾讯日K 成交量口径 %s→%s"
                                               "（非成交额，仅方向参照）") % (d0, d1)
                self.sources["amount"] = "tencent_kline_volume"
                # 拿到值就销账，否则 payload 里「有值」与「缺失」并存（2026-11-24 的错法）
                self.unmiss("regime:vol_chg_pct",
                            "东财失败，已降级腾讯日K成交量口径（%s→%s）" % (d0, d1))
            except Exception as e2:                         # noqa: BLE001
                self.miss("regime:vol_chg_pct",
                          "东财失败且降级亦失败：%s / %s"
                          % (str(e)[:60], str(e2)[:60]))
        return out

    # -------------------------------------------------- 两融余额（L5，v0.9 接通）

    def szse_margin(self, day: str) -> dict | None:
        """深交所某日两融总量（**亿元**，源字段自带千分位）。非交易日/未披露 → None。

        只当**交叉校验**用（深市融资余额必须小于全市场合计）。非交易日与接口异常都
        返回 None —— 校验取不到就不校验，绝不因此编一个数出来。
        """
        try:
            txt = http_get(SZSE_MARGIN_URL % day, SZSE_HEADERS, "utf-8",
                           retries=1, timeout=15)
            j = json.loads(txt)
            rows = (j[0].get("data") if isinstance(j, list) and j else None) or []
            if not rows:
                return None
            r = rows[0]
            return {"rz": _amt(r.get("jrrzye")), "rq": _amt(r.get("jrrjye")),
                    "total": _amt(r.get("jrrzrjye"))}
        except Exception:                                   # noqa: BLE001
            return None

    def csdata_days(self) -> list[tuple[str, str]]:
        """中证数据两融日表索引 → [(日期, xlsx 绝对地址)]，日期倒序。

        索引页每个 <li> 是「<span>2026-11-24</span><a href="...xlsx">」，一页 10 条。
        这层结构比「猜文件名」稳：文件名是哈希，换个日期就猜不出来。
        """
        html = http_get(CSDATA_INDEX_URL, CSDATA_HEADERS, "utf-8",
                        retries=1, timeout=30, allow_insecure=True)
        pairs = re.findall(r"<li><span>(\d{4}-\d{2}-\d{2})</span>\s*"
                           r'<a href="(/cmsmc/articleFileDir/[^"]+\.xlsx)"', html)
        if not pairs:
            raise RuntimeError("索引页 0 条 xlsx 链接（页面结构变了）")
        return [(d, CSDATA_DAY_URL % u) for d, u in pairs][:CSDATA_LOOKBACK]

    def csdata_margin(self, url: str) -> dict:
        """中证数据某日 xlsx → {rz, rq, total, day}，单位亿元。"""
        blob = http_get_bytes(url, CSDATA_HEADERS, retries=1, timeout=40)
        m, day = _xlsx_metrics(blob)
        total = m.get("融资融券余额（亿）")
        if total is None:
            raise RuntimeError("xlsx 无「融资融券余额（亿）」行（版式变了）")
        return {"rz": m.get("融资余额（亿）"), "rq": m.get("融券余额（亿）"),
                "total": total, "day": day}

    def collect_margin(self, out: dict) -> None:
        """填 out["margin_chg"]：前两个**已披露**交易日全市场两融余额之差（亿元）。

        为什么按「索引页倒序取前两行」而不是「今天减昨天」：两融是 T 日晚间披露，
        盘前跑的时候当日数据根本不存在。索引页本身倒序，取前两行天然处理盘前 /
        盘后 / 周末三种情况，实际用到的两个日期写进 margin_detail 供报告披露。
        """
        try:
            days = self.csdata_days()
        except Exception as e:                              # noqa: BLE001
            self.miss("regime:margin_chg", "中证数据索引页失败：%s" % str(e)[:90],
                      "regime 判别将主动降级为保守口径")
            return

        rows: list[dict] = []
        for d, u in days:
            if len(rows) == 2:
                break
            try:
                r = self.csdata_margin(u)
            except Exception:                               # noqa: BLE001
                continue                                    # 单日失败就试下一天
            if r.get("day") and r["day"] != d:
                # 文件里自带的日期与索引日期不一致：宁可不出数，也不能把变动算错一天
                self.miss("regime:margin_chg",
                          "xlsx 内日期 %s ≠ 索引日期 %s，拒绝使用" % (r["day"], d),
                          "regime 判别将主动降级为保守口径")
                return
            rows.append(dict(r, date=d))
        if len(rows) < 2:
            self.miss("regime:margin_chg",
                      "中证数据只取到 %d 个可用交易日（回溯上限 %d）"
                      % (len(rows), CSDATA_LOOKBACK),
                      "regime 判别将主动降级为保守口径")
            return

        d0, d1 = rows[0], rows[1]
        # 恒等式：融资余额 + 融券余额 = 两融余额。差超过 1 亿说明三行不是同一天/同口径。
        for r in (d0, d1):
            if r.get("rz") is not None and r.get("rq") is not None:
                gap = abs(r["rz"] + r["rq"] - r["total"])
                if gap > 1.0:
                    self.miss("regime:margin_chg",
                              "%s 恒等式不成立：融资 %.2f + 融券 %.2f ≠ 两融 %.2f（差 %.2f 亿）"
                              % (r["date"], r["rz"], r["rq"], r["total"], gap),
                              "regime 判别将主动降级为保守口径")
                    return
        # 交叉校验：深市融资余额必须小于全市场合计，否则说明拿到的是分市场数而非合计
        sz_c = self.szse_margin(d0["date"])
        if sz_c and sz_c.get("rz") and sz_c["rz"] >= d0["total"]:
            self.miss("regime:margin_chg",
                      "交叉校验失败：深市融资余额 %.2f ≥ 全市场合计 %.2f（%s）"
                      % (sz_c["rz"], d0["total"], d0["date"]),
                      "regime 判别将主动降级为保守口径")
            return

        out["margin_chg"] = round(d0["total"] - d1["total"], 2)
        out["margin_basis"] = "两融余额（沪深北全市场 = 融资 + 融券，含北交所）"
        out["margin_detail"] = {
            "dates": [d0["date"], d1["date"]],
            "total": [round(d0["total"], 2), round(d1["total"], 2)],
            "rz": [r if r is None else round(r, 2) for r in (d0.get("rz"), d1.get("rz"))],
            "rq": [r if r is None else round(r, 2) for r in (d0.get("rq"), d1.get("rq"))],
            "sz_rz": [round(sz_c["rz"], 2), None] if sz_c and sz_c.get("rz") else None,
        }
        self.sources["margin"] = "csdata_xlsx（沪深北全市场）+ szse 交叉校验"
        self.derived["margin_ref"] = (
            "全市场两融余额 %s %.2f 亿 → %s %.2f 亿，变动 %+.2f 亿（融资 %.2f + 融券 %.2f；"
            "深市融资 %.2f 亿，占比 %.0f%%）"
            % (d1["date"], d1["total"], d0["date"], d0["total"],
               d0["total"] - d1["total"], d0.get("rz") or 0, d0.get("rq") or 0,
               (sz_c or {}).get("rz") or 0,
               ((sz_c or {}).get("rz") or 0) / d0["total"] * 100 if d0["total"] else 0))
        self.unmiss("regime:margin_chg", "已接通中证数据（证监会直属，沪深北全市场口径）")

    def em_amounts(self, secid: str, n: int) -> list[tuple[str, float]]:
        j = json.loads(http_get(EM_KLINE_URL % (secid, n), EM_HEADERS))
        kl = ((j.get("data") or {}).get("klines")) or []
        out = []
        for row in kl:
            p = row.split(",")
            if len(p) >= 7:
                out.append((p[0], _num(p[6], 0.0)))
        return out

    # -------------------------------------------------- 汇总

    def build(self, holdings_path, watchlist_path, with_holdings=True,
              with_sectors=True, with_breadth=True, with_news=True,
              slot: str | None = None, light: bool = False) -> dict:
        # light = 盘中轻量模式（--breadth-only）：只采指数 + 广度。
        # 指数不是多余的 —— U01（板块资金/成交额比值）必须有两市成交额作分母，
        # 不采指数就只能 skip，等于这次校验白跑。
        indices = self.collect_indices(light=light)
        overseas = [] if light else self.collect_overseas()
        commodities = [] if light else self.collect_commodities()
        if light:
            self.miss("overseas", "轻量模式跳过外盘（盘中不需要，报告也不引用）",
                      "需要时改用全量采集")
            self.miss("commodities", "轻量模式跳过商品（同上）", "同上")
        # v0.6：sectors / breadth / news 从「未实现」转正 —— 采集从此只有一个脚本，
        # 生产线不再每天现写一套（结构天天变是下游永远追不上的根因）。
        sectors = self.collect_sectors() if with_sectors else {"hy": [], "gn": []}
        breadth = self.collect_breadth(slot) if with_breadth else {}
        news = self.collect_news() if with_news else []

        for name, (plan, level) in UNIMPLEMENTED.items():
            self.miss(name, "%s（%s 未实现）" % (plan, level), "报告对应节留空并注明")

        holdings, watch = ([], [])
        if with_holdings:
            holdings, watch = self.collect_portfolio(holdings_path, watchlist_path)

        regime_inputs = self.collect_regime(indices)

        snap = next((r["snapshot_raw"] for r in indices if r.get("snapshot_raw")), None)
        snap_iso, snap_date = parse_qt_ts(snap)
        status = "ok" if indices else "failed"
        # 轻量模式下 overseas/commodities 本就是空，不能据此判 degraded ——
        # 否则每天午间都会产出一份「降级」payload，降级语义就被稀释了。
        if not light and indices and (not overseas or not commodities):
            status = "degraded"

        return {
            "meta": {
                "date": self.date,
                "collected_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                "schema_version": SCHEMA_VERSION,
                "sources": self.sources,
                "status": status,
                "snapshot_ts": snap_iso,
                "snapshot_date": snap_date,
                "listed": (breadth or {}).get("listed"),
                "light": light,
                "derived": self.derived,
            },
            "regime_inputs": regime_inputs,
            "indices": indices,
            "overseas": overseas,
            "commodities": commodities,
            "sectors": sectors,
            "breadth": breadth,
            "holdings": holdings,
            "watchlist": watch,
            "news": news,
            "missing": self.missing,
        }


# ---------------------------------------------------------------- 工具


def parse_qt_ts(raw: str | None) -> tuple[str | None, str | None]:
    """'20261111143436' → ('2026-11-11T14:34:36+08:00', '2026-11-11')。"""
    if not raw or not re.fullmatch(r"\d{14}", str(raw)):
        return None, None
    s = str(raw)
    try:
        t = dt.datetime.strptime(s, "%Y%m%d%H%M%S").replace(
            tzinfo=dt.timezone(dt.timedelta(hours=8)))
    except ValueError:
        return None, None
    return t.isoformat(), t.date().isoformat()


SH_PREFIX = ("110", "111", "113", "118", "132", "204")
SZ_PREFIX = ("123", "127", "128")


def to_prefixed(code) -> str:
    """6 位代码 → 带交易所前缀。转债段位必须显式判断：113xxx 是沪市、128xxx 是深市，
    只按首位数字分会把 113050 判成深市，取不到行情。"""
    c = str(code).strip().lower()
    if c[:2] in ("sh", "sz", "bj"):
        return c
    if not re.fullmatch(r"\d{6}", c):
        raise ValueError("非法代码：%r（需 6 位数字或带前缀）" % code)
    if c[:3] in SH_PREFIX or c[0] in "569":
        return "sh" + c
    if c[:3] in SZ_PREFIX or c[0] in "013":
        return "sz" + c
    if c[0] in "48":
        return "bj" + c
    return "sh" + c


def is_board_ok(code: str, allowed: list[str] | None, banned: list[str]) -> bool | None:
    """板块可买性。默认账户禁 688/300/301，只留主板 + ETF。

    返回 True 可买 / False 不可买 / None 无法判定（代码形态不认识）。
    无法判定时不返回 True —— 宁可漏掉，也不能把禁买标的放行。
    """
    c = str(code).strip()
    for b in (banned or []):
        if c.startswith(str(b)):
            return False
    if c.startswith(("688", "300", "301")):
        return False
    if c.startswith(("15", "51", "56", "58")):
        return True if (allowed is None or "etf" in allowed) else False
    if c.startswith(("60", "00")):
        return True if (allowed is None or "main" in allowed) else False
    return None


def skeleton(date: str) -> dict:
    """空壳产物：结构完整、数值为 None，便于下游先跑通链路。"""
    return {
        "meta": {
            "date": date, "collected_at": None, "schema_version": SCHEMA_VERSION,
            "sources": {}, "status": "skeleton", "snapshot_ts": None,
            "snapshot_date": None, "derived": {},
        },
        "regime_inputs": {"weight_contrib_points": None, "weight_contrib_detail": None,
                          "index_change_points": None,
                          "margin_chg": None, "margin_basis": None, "margin_detail": None,
                          "vol_chg_pct": None},
        "indices": [], "overseas": [], "commodities": [],
        "sectors": {"hy": [], "gn": []}, "breadth": {},
        "holdings": [], "watchlist": [], "news": [],
        "canary": None,
        "missing": [{"item": k, "reason": "未实现（%s）" % lv, "fallback": plan}
                    for k, (plan, lv) in UNIMPLEMENTED.items()],
    }


# ---------------------------------------------------------------- 口径哨兵
#
# 防的是「数字有、但量级或口径错了」的静默错误 —— 2026-11-04 那次把 zljlr 的
# 万元当元用，报告里板块资金凭空大 1e4 倍，全篇结论跟着漂，而 pipeline 一路绿。
#
# 铁律：
#   1. 只断言能机械判定的（数值量级 / 计数区间 / 时间戳一致）。流程纪律（该不该
#      交叉验证、该不该写推演过程）写不成断言，仍靠人工，绝不硬凑成假断言。
#   2. 时段不适用输出 SKIP + 原因，不输出 PASS。盘前没有当日资金流，硬判就是
#      天天假报警；而假报警会让哨兵在两周内被无视，比没有哨兵更糟。
#   3. 哨兵自己取不到数 ≠ 口径错：前者退出码 4（红字但出报），后者 3（阻断）。
#      把网络抖动判成数据错，等于教人关掉哨兵。

CANARY_BANDS = {
    # sum|zljlr| ÷ 两市成交额。2026-11-16 收盘实测 0.0457；缩量日会往下走，
    # 故下界放到 0.005（比原方案 0.001 更宽），上界 0.5 让 ×1e4 必破（→457）。
    "fund_over_turnover": (0.005, 0.5),
    # 板块成交额合计 ÷ 两市成交额。行业板块近乎完全分割全市场，实测 0.9995。
    # 抓的是「分页只取到一部分」——那种错法会让上面那条比值照样通过。
    "sector_cover": (0.90, 1.10),
    # 新浪 hs_a 家数。2026-11-16 实测 5578。
    "listed": (5000, 6500),
}

# 两融（U08）。余额是水平量，不是比值，所以硬带给得宽：只抓「差一个亿级」的错，
# 不抓行情变化 —— 2015 年极端日单日变动也就千亿级，3000 亿足够宽。
MARGIN_LEVEL_BAND = (10000.0, 60000.0)     # 全市场两融余额，亿元（2026 年约 2.2 万亿）
MARGIN_CHG_BAND = 3000.0                   # |日变动| 上限，亿元

# 断言 → 累积里的值键。只有「有连续量纲」的才进历史；家数变化太慢，跟着记但不用它调带。
CANARY_VALUE_KEY = {"U01": "fund_over_turnover", "U01-cov": "sector_cover",
                    "U03": "listed"}

# 分位软带只对这两条生效（它们才是会随行情漂移的量）
CANARY_SOFT = ("U01", "U01-cov")
CANARY_WARN_Q = (0.01, 0.99)      # 软带边界取 1% / 99% 分位
HISTORY_WINDOW = 60               # 只用最近 60 期同类样本
HISTORY_MIN = 20                  # 少于 20 期不出分位：样本太少的「分位数」是噪声

# 实测值累积文件：**运行时资产**，不进仓库（.gitignore 有 runtime/）。
# 放 runtime/ 而不是 .tmpdata/ —— .tmpdata 是随时可清的垃圾场，
# 这份是「让行情反过来校准阈值」的唯一证据，清掉就退化成写死的常数。
RUNTIME_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "runtime")
CANARY_HISTORY = os.path.join(RUNTIME_DIR, "canary_history.jsonl")

SINA_COUNT_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
                  "json_v2.php/Market_Center.getHQNodeStockCount?node=hs_a")

# 广度降级源：东财 clist 被限流时改走新浪分页（硬上限 100 条/页，hs_a 约 56 页）。
# 两源口径不同（新浪 hs_a ≈5580 / 东财 fs ≈5916），所以**只能整体换源，不能交叉拼**：
# 家数与涨跌必须同源，否则占比的分母和分子不是一批股票。
SINA_NODE_URL = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
                 "json_v2.php/Market_Center.getHQNodeData"
                 "?page=%d&num=100&sort=symbol&asc=1&node=hs_a&symbol=&_s_r_a=page")

# 涨跌家数落盘目录：**运行时资产**，跨期累积，与 canary_history 同级。
# 目录放 runtime/ 而不是 .tmpdata/ —— .tmpdata 会被当垃圾清掉，
# 这份是「某一交易日盘中/收盘的真实广度」，清掉就再也补不回来（历史快照不可重现）。
BREADTH_DIR = os.path.join(RUNTIME_DIR, "breadth")

# 断言 → 适用时段。盘前没有当日资金流与涨跌，相关断言只能 SKIP。
CANARY_SLOTS = {"U01": ("intra", "post"), "U03": ("pre", "intra", "post"),
                "U04": ("intra", "post")}


def infer_slot(now: dt.datetime | None = None) -> str:
    """按本地时间粗分 pre / intra / post。只决定断言适用性，不决定数据对错。"""
    now = now or dt.datetime.now()
    hm = now.hour * 60 + now.minute
    if hm < 9 * 60 + 30:
        return "pre"
    if hm <= 15 * 60 + 10:                 # 含收盘后 10 分钟：此时当日数据已定型
        return "intra"
    return "post"


def _in_band(v, band) -> bool:
    return isinstance(v, (int, float)) and band[0] < v < band[1]


# ---------------------------------------------------------------- 实测值累积
def load_canary_history(path: str | None = None) -> list[dict]:
    """读累积的哨兵实测值。坏行跳过 —— 一行坏不该让整条历史失效。"""
    path = path or CANARY_HISTORY
    out: list[dict] = []
    try:
        with open(path, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except OSError:
        return []
    return out


def _pctile(vals: list[float], q: float) -> float | None:
    """线性插值分位（不引第三方库）。"""
    s = sorted(vals)
    if not s:
        return None
    if len(s) == 1:
        return s[0]
    pos = (len(s) - 1) * q
    lo = int(pos)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (pos - lo)


def adaptive_band(cid: str, hard: tuple, history: list[dict] | None = None):
    """从历史实测值算「分位软带」。返回 (band 或 None, meta)。

    两条硬规矩：
    ① **只收窄、不外扩** —— 结果是与硬带的交集。分位再离谱也不能把硬带撑开，
       否则历史数据一漂，×10000 那种错就能大摇大摆走正门。
    ② 样本不足（< HISTORY_MIN）不出软带 —— 20 期以内的分位数是噪声，
       拿噪声当阈值等于给自己制造误报。
    """
    key = CANARY_VALUE_KEY.get(cid)
    hist = history if history is not None else load_canary_history()
    vals = []
    for h in hist[-HISTORY_WINDOW:]:
        v = (h.get("values") or {}).get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            vals.append(float(v))
    meta = {"key": key, "n": len(vals)}
    if not key or len(vals) < HISTORY_MIN:
        return None, meta
    lo = _pctile(vals, CANARY_WARN_Q[0])
    hi = _pctile(vals, CANARY_WARN_Q[1])
    band = (max(hard[0], lo), min(hard[1], hi))
    meta.update({"lo": round(lo, 6), "hi": round(hi, 6)})
    if not band[0] < band[1]:            # 分位带退化成一条线：不出软带，别拿它判
        return None, meta
    return band, meta


def canary_record(res: dict, date: str | None = None) -> dict:
    """把一次哨兵结果压成一行累积记录。只收 pass/warn 的值 —— 违规那天的数
    本身就是错的，混进分位会把基线带偏。"""
    values = {}
    for c in res.get("checks") or []:
        if c.get("status") in ("pass", "warn") and isinstance(c.get("value"), (int, float)):
            key = CANARY_VALUE_KEY.get(c.get("id"))
            if key:
                values[key] = c["value"]
    return {"ts": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "date": date, "slot": res.get("slot"), "values": values,
            "violations": res.get("violations") or []}


def append_canary_history(rec: dict, path: str | None = None) -> bool:
    """追加一行。同一 (date, slot) 且数值完全相同则跳过，避免重复跑把权重刷高。
    写失败只返回 False，绝不抛 —— 记不上历史不该影响出报。"""
    path = path or CANARY_HISTORY
    try:
        if os.path.exists(path):
            last = None
            with open(path, encoding="utf-8") as f:
                for ln in f:
                    ln = ln.strip()
                    if ln:
                        try:
                            last = json.loads(ln)
                        except ValueError:
                            pass
            if isinstance(last, dict) and \
                    last.get("date") == rec.get("date") and \
                    last.get("slot") == rec.get("slot") and \
                    last.get("values") == rec.get("values"):
                return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
        return True
    except OSError:
        return False


def bands_report(history: list[dict] | None = None) -> list[dict]:
    """给 `canary.py --bands` 用：当前硬带 / 软带 / 样本数，以及「建议硬带」。"""
    hist = history if history is not None else load_canary_history()
    rows = []
    for cid in CANARY_SOFT:
        hard = CANARY_BANDS[{"U01": "fund_over_turnover",
                             "U01-cov": "sector_cover"}[cid]]
        soft, meta = adaptive_band(cid, hard, hist)
        rows.append({"id": cid, "hard": hard, "soft": soft, "meta": meta,
                     "verdict": ("样本 %d 期，够出软带" % meta["n"]) if soft else
                                ("样本 %d 期（<%d），暂用硬带" % (meta["n"], HISTORY_MIN))})
    return rows


def _fund_str(yuan: float) -> str:
    """金额人读化：量级错的时候 %s 比 %.0f 亿 好看得多（6785610 亿 没人读得出来）。"""
    if abs(yuan) >= 1e12:
        return "%.2f 万亿" % (yuan / 1e12)
    if abs(yuan) >= 1e8:
        return "%.0f 亿" % (yuan / 1e8)
    return "%.0f 元" % yuan


def sina_listed() -> int:
    """新浪 hs_a 家数（字符串 "5578"）。取不到抛异常，由 canary 归为取数失败。"""
    raw = http_get(SINA_COUNT_URL, SINA_HEADERS, "utf-8", retries=1).strip().strip('"')
    n = _num(raw)
    if n is None or n <= 0:
        raise RuntimeError("新浪家数返回非数字：%r" % raw[:40])
    return int(n)


def calc_weight_contrib(top: list[dict], cap_total_yuan: float,
                        prev_close: float) -> tuple[float, list[dict]]:
    """纯函数：前 10 大市值 × 涨跌幅 → 贡献点数（regime 的 weight_contrib_points）。

    top 每项：{"code","name","cap"(万元),"pct"(%)}。
    逐只贡献 = 上证昨收 × (个股市值 / 上证总市值) × 涨跌幅%
             = prev_close × w_i × pct_i / 100
    上证综指本身就是总市值加权，所以分子分母同口径（个股总市值 / 综指总市值）。
    返回 (合计点数, 明细列表)；合计**有符号**，regime.py 自己取 abs 再除以指数涨跌点数。
    """
    if not cap_total_yuan or cap_total_yuan <= 0:
        raise ValueError("上证总市值无效：%r" % (cap_total_yuan,))
    items, pts = [], 0.0
    for r in top:
        w = float(r["cap"]) * 1e4 / float(cap_total_yuan)
        c = float(prev_close) * w * float(r["pct"]) / 100.0
        pts += c
        items.append({"code": r.get("code", ""), "name": r.get("name", ""),
                      "cap_yi": round(float(r["cap"]) / 1e4, 1),
                      "pct": r["pct"], "weight_pct": round(w * 100, 2),
                      "contrib": round(c, 2)})
    return round(pts, 2), items


SECTOR_NUM = ("zljlr", "zljlr_d5", "zljlr_d20", "turnover", "volume",
              "zdf", "zdf_d5", "zdf_d20", "zdf_d60", "zdf_w52", "zdf_y",
              "hsl", "lb", "speed", "ltsz")


def norm_sector_row(r: dict) -> dict:
    """腾讯 getRank 原始行 → 报告与哨兵共用的行（数值字段转 float）。

    ⚠️ **单位契约，别再「统一」**（2026-11-04 差 1e4 倍的根因）：
        zljlr / zljlr_d5 / zljlr_d20 / turnover / volume  → **万元**
        ltsz（流通市值）                                  → **亿元**
        zdf* / hsl / lb / speed                           → **百分数**（已是 %）
    而 `indices[].amount` 是**元**。canary 判 U01 时自己 ×1e4 换成元再比，
    所以这里**必须保持万元**；改成元会让 U01 比值大 1e4 倍，哨兵直接误杀当天报告。
    """
    out = dict(r)
    for k in SECTOR_NUM:
        if k in out:
            out[k] = _num(out[k])
    # 报告与哨兵读 `pct`，腾讯 getRank 的原始字段叫 `zdf`。历史回放适配器
    # （raw2payload._norm_sector）一直做了这层映射，而 collect.py 这条路漏了——
    # 于是 11-19 起走 collect.py 的那几期，报告 3.2 的「当日涨跌」列整列为空，
    # 还会把质检的「〈数据缺失〉」红线打出来。两处必须一致，否则「换来源」就换了字段名。
    # ⚠️ 必须用「键不存在」判断，不能写 `out.get("zdf") or None`：盘前 zdf 就是 0.0，
    #    被 falsy 吃掉又会变回缺失——同一个坑踩第二次。
    if "pct" not in out and "zdf" in out:
        out["pct"] = out["zdf"]
    return out


def sector_funds(board: str = "hy") -> list[dict]:
    """腾讯 getRank 板块全量（hy ≈31 条 / gn ≈800 条）。

    count 上限 50，须按 offset 步进到 total 为止 —— 只取第一页会让板块成交额
    覆盖比掉到 0.5 以下，正是 U01-cov 要抓的错法。
    """
    rows: list[dict] = []
    offset = 0
    while True:
        d = json.loads(http_get(SECTOR_RANK_URL % (board, offset), QT_HEADERS,
                                "utf-8", retries=1))
        data = (d or {}).get("data") or {}
        batch = data.get("rank_list") or []
        if not batch:
            break
        rows += batch
        offset += len(batch)
        if offset >= (data.get("total") or 0):
            break
        if offset > 5000:                     # total 缺失时的死循环保险
            break
    return rows


def fetch_breadth_pages(max_pages: int = 80,
                        max_fail: int = 2) -> tuple[list[list[dict]], list[int]]:
    """东财 clist 逐页拉全 A 快照。返回 `(每页一个 list, 失败页码列表)`。

    东财 push2 是**路径级间歇限流**（docs/datasources.md §12），但日常更多是
    **单页瞬时抖动**：2026-11-24 实测同一时刻 `retries=1` 失败、`retries=2` 成功。
    所以单页请求给到 2 次重试；且**一页坏不该让整份广度作废** ——
    坏页跳过后继续，页码回传给调用方标 `partial`（少一页 = 少 100 只，约占 1.8%，
    可接受但必须在 method 里写明，不能装作全量）。

    连续坏页超过 `max_fail` 才判为真限流，抛异常交给调用方降级。
    """
    pages: list[list[dict]] = []
    bad: list[int] = []
    for pn in range(1, max_pages + 1):
        try:
            d = json.loads(http_get(EM_CLIST_URL % pn, EM_HEADERS, "utf-8", retries=2))
        except Exception:                              # noqa: BLE001
            bad.append(pn)
            # 第 1 页就失败 = 真限流，立刻抛出交给降级链，别把 3 页重试的时间耗光
            if pn == 1 or len(bad) > max_fail:
                raise
            continue                                   # 跳坏页，继续翻
        data = (d or {}).get("data") or {}
        rows = data.get("diff") or []
        if isinstance(rows, dict):        # 东财偶尔把 diff 返回成 {"0": {...}, "1": {...}}
            rows = [v for _, v in sorted(rows.items(), key=lambda kv: int(kv[0]))]
        if not rows:
            break
        pages.append(rows)
        if len(rows) < 100:               # 最后一页不满，收工
            break
        time.sleep(0.12)                  # 别把限流阈值当挑战
    return pages, bad


def fetch_breadth_pages_sina(max_pages: int = 70,
                             max_fail: int = 2) -> tuple[list[list[dict]], list[int]]:
    """新浪 hs_a 分页（东财限流时的降级源）。返回 `(每页一个 list, 失败页码)`。

    输出刻意**转成东财的 `{"f3": 涨跌幅}` 形状**，好让 `parse_breadth()` 原样复用 ——
    两套统计算法迟早会因为一个边界条件跑偏，涨跌家数这种基础数不能有两份实现。

    新浪单页硬上限 100 条（试过 num=500/1000 都只返回 100），hs_a 约 56 页。
    串行约 45 秒，比东财慢，所以只在主源失败后启用。
    """
    pages: list[list[dict]] = []
    bad: list[int] = []
    for pn in range(1, max_pages + 1):
        try:
            s = http_get(SINA_NODE_URL % pn, SINA_HEADERS, "utf-8", retries=2)
        except Exception:                              # noqa: BLE001
            bad.append(pn)
            if pn == 1 or len(bad) > max_fail:
                raise
            continue
        try:
            rows = json.loads(s.strip().lstrip("(").rstrip(")"))
        except ValueError:
            bad.append(pn)
            if pn == 1 or len(bad) > max_fail:
                raise
            continue
        if not rows:
            break
        pages.append([{"f3": r.get("changepercent")} for r in rows])
        if len(rows) < 100:
            break
        time.sleep(0.06)                               # 新浪限流比东财松，仍需礼貌
    return pages, bad


def parse_breadth(pages: list[list[dict]], listed: int | None = None) -> dict:
    """逐页统计涨跌家数。纯函数，测试直接喂假页。

    `missing` = 无报价/停牌/`f3` 非数字的标的，不计入有效样本；
    上涨占比按**有效样本**算（沿用生产线 historical 口径，勿改成按全量）。
    """
    up = dn = fl = 0
    total = 0
    for rows in pages:
        for r in rows:
            total += 1
            p = _num(r.get("f3"))
            if p is None:
                continue
            if p > 0:
                up += 1
            elif p < 0:
                dn += 1
            else:
                fl += 1
    valid = up + dn + fl
    return {
        "listed_total": total,
        "valid_total": valid,
        "missing": total - valid,
        "up": up, "down": dn, "flat": fl,
        "up_ratio_valid": round(up / valid, 6) if valid else None,
        "method": "全A逐页精确计数(pz=100)，上涨占比按有效样本计算",
    }


def write_breadth(br: dict, date: str) -> str | None:
    """当日广度落盘到 runtime/breadth/YYYYMMDD.json。失败返回 None（不影响出报）。

    只落能落的那一份：`status` 也写进去，`pre`/`degraded` 的日子一眼能看出
    「这天没有广度数据」，而不是留下一份 up=0 的假文件。
    """
    try:
        os.makedirs(BREADTH_DIR, exist_ok=True)
        path = os.path.join(BREADTH_DIR, date.replace("-", "") + ".json")
        rec = {k: br.get(k) for k in
               ("slot", "listed", "listed_total", "valid_total", "up", "down", "flat",
                "missing", "up_ratio_valid", "as_of", "status", "method", "source")}
        with open(path, "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=1)
            f.write("\n")
        return path
    except Exception:                                       # noqa: BLE001
        return None


def parse_news(j: dict) -> list[dict]:
    """东财 7×24 列表 → 干净条目。按标题指纹去重（东财常同一条发两次）。"""
    items = ((j or {}).get("data") or {}).get("list") or []
    out, seen = [], set()
    for i in items:
        title = (i.get("title") or "").strip()
        if not title:
            continue
        fp = re.sub(r"[^\u4e00-\u9fa5A-Za-z0-9]", "", title)[:12]
        if fp in seen:
            continue
        seen.add(fp)
        out.append({"title": title, "time": i.get("showTime"),
                    "summary": (i.get("summary") or "")[:200],
                    "url": i.get("uniqueUrl"), "media": i.get("mediaName")})
    return out


def _last_two_full(rows: list[tuple[str, float]], today: str,
                   intra: bool) -> tuple[tuple[str, float], tuple[str, float]] | None:
    """从 [(日期, 数值)] 里取最后两个**完整交易日**，用于量能环比。

    v0.8 新增，东财成交额与腾讯日K成交量两条路径共用 —— 两条路径算出不同的数，
    等于「换个源就换个答案」，比算错更糟。

    **2026-11-24 的错法**：降级路径把偏移写死成 `[-2]/[-3]`。盘前最后一根本身就是
    前一交易日（11-23），`[-2]/[-3]` 取到的是 11-19→11-20，算出 +21.02%；
    正确应比 11-20→11-23（+2.5%）。写死偏移在盘前错一次、盘中再错一次，方向相反。
    判据用「最后一根是否就是采集日」而不是固定下标：盘前不砍、盘中砍掉未走完的当日。
    """
    rows = [(str(d)[:10], v) for d, v in rows if v]
    if intra and rows and rows[-1][0] >= today:
        rows = rows[:-1]                      # 当日还没走完，参与环比会系统性偏低
    if len(rows) < 2:
        return None
    return rows[-2], rows[-1]


def two_market_turnover(payload: dict) -> float | None:
    """两市成交额（元）。沪指 + 深成指的 amount 已由 qt_row 换算成元，直接相加。"""
    amt = 0.0
    for r in payload.get("indices") or []:
        if r.get("code") in ("sh000001", "sz399001") and r.get("amount"):
            amt += float(r["amount"])
    return amt or None


def _date_of(raw) -> str | None:
    """尽力取出日期，统一成 YYYY-MM-DD。三块采集物的时间戳格式各不相同：
    腾讯指数 `20261116152800`、新浪外盘 `2026-11-14 05:43:43`、
    新浪港股 `2026/11/16 15:35:48`（**斜杠**，漏了会让港股被静默跳过）、
    新浪商品 `2026-11-16 15:35:48`（v0.4 起补上 f[12] 日期；旧数据仍只有 `15:35:48`）。
    取不出就返回 None —— 不猜，「猜出来的时间戳」比没有更危险。
    """
    s = str(raw or "").strip()
    if re.fullmatch(r"\d{14}", s):
        return parse_qt_ts(s)[1]
    m = re.fullmatch(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T].*)?", s)
    if not m:
        return None
    y, mo, d = m.groups()
    return "%s-%02d-%02d" % (y, int(mo), int(d))


_MOJIBAKE_MARKS = ("\ufffd", "锟")


def _looks_mojibake(name) -> bool:
    """板块名是否是不可读的乱码（UTF-8 被按 GBK 解码的产物）。

    两种形态都能判，且都不猜：
    ① **已不可逆**：GBK 解不出的字节被替换成 U+FFFD（或全角「锟」）。这种还原不了，
       只能重抓 —— 2026-11-16 的 31 条里就有 12 条属于这一类。
    ② **可还原**：一串「假汉字」能被 `gbk → utf-8` 还原成真名（19 条属于这类）。

    判定 ② 必须要求「还原结果 ≠ 原文 且 含真汉字」。顺序很关键：正常名（如「食品饮料」）
    走 gbk 编码再按 utf-8 解会直接抛异常，因此不会被误杀；纯英文名（CPO / AI）能解码但
    结果与原文相同，也不会被误杀。
    """
    if not isinstance(name, str) or not name.strip():
        return False
    if any(m in name for m in _MOJIBAKE_MARKS):
        return True
    try:
        back = name.encode("gbk").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return False
    return back != name and any("\u4e00" <= ch <= "\u9fff" for ch in back)


def canary(payload: dict, slot: str | None = None, fetch: bool = True,
           history: list[dict] | None = None, record: bool = False) -> dict:
    """口径哨兵：返回 {slot, checks[], violations[], warns[], errors[], ok}。

    fetch=False 时不做网络请求（测试用），U01/U03 会因「无数据源」记 error，
    这样测试可以只验证纯逻辑分支而不会偷偷放行。

    history 传入历史实测值才启用「分位软带」（越界记 warn，不改退出码）；
    不传则只用写死的硬带 —— 测试默认走这条，保证可重复。
    record=True 时把本期实测值追加进 runtime/canary_history.jsonl。
    """
    slot = slot or infer_slot()
    checks: list[dict] = []

    def add(cid, status, detail, value=None):
        checks.append({"id": cid, "status": status, "detail": detail, "value": value})

    # -- U03 家数：任何时段都适用 -------------------------------------
    def judge_listed(n, src):
        n = int(n)
        band = CANARY_BANDS["listed"]
        if _in_band(n, band):
            add("U03", "pass", "家数 %d（%s）在 (%g, %g) 内"
                % (n, src, band[0], band[1]), n)
        else:
            add("U03", "fail", "家数 %d（%s）越界 (%g, %g)：全市场样本数不对，"
                "涨跌家数/封板率一类统计全部失真" % (n, src, band[0], band[1]), n)

    if slot not in CANARY_SLOTS["U03"]:
        add("U03", "skip", "时段 %s 不适用（家数为静态值，本不该走到这里）" % slot)
    else:
        # payload 自带家数就判它 —— 判「产线实际用的那个数」，而不是另抓一份。
        n = _num((payload.get("meta") or {}).get("listed"))
        if n is None:
            n = _num((payload.get("breadth") or {}).get("listed"))
        if n is not None:
            judge_listed(n, "payload")
        elif not fetch:
            add("U03", "error", "payload 无家数字段且 fetch=False：未判定（不等于通过）")
        else:
            try:
                judge_listed(sina_listed(), "现场取数")
            except Exception as e:                         # noqa: BLE001
                add("U03", "error", "取数失败：%s" % str(e)[:90])

    # -- U01 单位：只在盘中/盘后有当日资金流时判 ------------------------
    def judge_u01(rows, src, amt):
        z = [_num(r.get("zljlr")) for r in rows]
        z = [v for v in z if v is not None]
        tv = [_num(r.get("turnover")) for r in rows]
        tv = [v for v in tv if v is not None]
        if not z:
            add("U01", "error", "板块资金流 0 条有效值（%s，接口字段变更？）" % src)
            return
        flow = sum(abs(v) for v in z) * 1e4          # 腾讯 zljlr 单位=万元
        band = CANARY_BANDS["fund_over_turnover"]
        ratio = flow / amt
        soft, _meta = adaptive_band("U01", band, history) if history else (None, None)
        if _in_band(ratio, band):
            if soft and not _in_band(ratio, soft):
                add("U01", "warn", "板块主力流量 ÷ 成交额 = %.4f，在硬带 (%g, %g) 内但偏离"
                    "近 %d 期分位带 (%g, %g)：量级没错，属历史少见区间，请人工确认"
                    "口径是否变了（%s，%d 个板块）"
                    % (ratio, band[0], band[1], _meta["n"], soft[0], soft[1], src, len(rows)),
                    round(ratio, 6))
            else:
                add("U01", "pass", "板块主力流量合计 %.0f 亿 ÷ 两市成交额 %.0f 亿 = "
                    "%.4f，在 (%g, %g) 内（%s，%d 个板块）"
                    % (flow / 1e8, amt / 1e8, ratio, band[0], band[1], src, len(rows)),
                    round(ratio, 6))
        else:
            add("U01", "fail", "板块主力流量 ÷ 成交额 = %.6f 越界 (%g, %g)"
                "｜分子 %s、分母 %s（%s）。量级错通常来自单位（万元/元、亿/万）"
                % (ratio, band[0], band[1], _fund_str(flow), _fund_str(amt), src),
                round(ratio, 6))
        # 配套：板块成交额覆盖全市场。抓「分页只取一页」这类错法 ——
        # 它会让上面的比值照样落在区间内，只靠那条断言查不出来。
        if tv:
            cover = sum(tv) * 1e4 / amt
            cb = CANARY_BANDS["sector_cover"]
            csoft, cmeta = adaptive_band("U01-cov", cb, history) if history else (None, None)
            if _in_band(cover, cb):
                if csoft and not _in_band(cover, csoft):
                    add("U01-cov", "warn", "板块成交额覆盖 %.4f，在硬带 (%g, %g) 内但偏离"
                        "近 %d 期分位带 (%g, %g)（%d 个板块）：疑似板块口径变动或部分分页缺失，"
                        "请人工确认" % (cover, cb[0], cb[1], cmeta["n"], csoft[0], csoft[1],
                                        len(rows)), round(cover, 6))
                else:
                    add("U01-cov", "pass", "板块成交额合计 %.0f 亿 ÷ 两市 %.0f 亿 = "
                        "%.4f，覆盖正常（%d 个板块）"
                        % (sum(tv) * 1e4 / 1e8, amt / 1e8, cover, len(rows)),
                        round(cover, 6))
            else:
                add("U01-cov", "fail", "板块成交额合计 ÷ 两市 = %.4f 越界 (%g, %g)"
                    "（仅 %d 个板块）：疑似分页截断或板块口径不是全市场"
                    % (cover, cb[0], cb[1], len(rows)), round(cover, 6))

    amt = two_market_turnover(payload)
    if slot not in CANARY_SLOTS["U01"]:
        add("U01", "skip", "时段 %s 无当日资金流（盘前 zljlr 全 0），不判，避免假报警" % slot)
    elif not amt:
        add("U01", "skip", "缺两市成交额（指数采集失败），分母不存在，不判")
    else:
        # payload 自带板块资金就用它 —— 校验产线**实际会写进报告**的那个数。
        # payload 没有（如 collect.py 自己产出的空 sectors）才现场取数。
        rows = (payload.get("sectors") or {}).get("hy") or []
        if rows:
            judge_u01(rows, "payload", amt)
        elif not fetch:
            add("U01", "error", "payload 无 sectors.hy 且 fetch=False：未判定（不等于通过）")
        else:
            try:
                judge_u01(sector_funds(), "现场取数", amt)
            except Exception as e:                         # noqa: BLE001
                add("U01", "error", "取数失败：%s" % str(e)[:90])

    # -- U04 快照新鲜度 + 涨跌非全 0 ------------------------------------
    # 原方案写的是「三源时间戳一致」，实测做不成断言：指数是 14 位、外盘是
    # `YYYY-MM-DD HH:MM:SS`、商品**只有 HH:MM:SS 没有日期**；且外盘本身就是
    # 隔夜（周一报里是上周五的美股），「一致」在语义上也不成立。所以只断言
    # 两件真能判的事：①指数快照必须是当日（否则拿的是缓存/昨收）②当日涨跌
    # 不得全为 0（否则接口降级）。外盘时间戳只做「停更」下限检查，不做一致性。
    if slot not in CANARY_SLOTS["U04"]:
        add("U04", "skip", "时段 %s 盘前涨跌天然为 0、快照为昨收，不判" % slot)
    else:
        date = (payload.get("meta") or {}).get("date") or dt.date.today().isoformat()
        idx_dates = {d for d in (_date_of(r.get("snapshot_raw"))
                                 for r in payload.get("indices") or []) if d}
        ovs_dates = {d for d in (_date_of(r.get("quote_ts"))
                                 for r in payload.get("overseas") or []) if d}
        pcts = [float(r["pct"]) for r in payload.get("indices") or [] if r.get("pct") is not None]
        if not idx_dates:
            add("U04", "error", "指数没有可解析的快照时间戳")
        elif idx_dates != {date}:
            add("U04", "fail", "指数快照日期 %s ≠ 报告日 %s：拿到的是缓存或昨收，"
                "「今日涨跌」整列不可用" % ("、".join(sorted(idx_dates)), date))
        elif pcts and all(abs(v) < 1e-9 for v in pcts):
            add("U04", "fail", "指数当日涨跌 %d 项全为 0：疑似接口降级或价未更新" % len(pcts))
        else:
            stale = [d for d in ovs_dates if d < (dt.date.fromisoformat(date)
                                                 - dt.timedelta(days=4)).isoformat()]
            if stale:
                add("U04", "fail", "外盘时间戳停在 %s（早于报告日 4 天以上）：外盘源疑似停更"
                    % "、".join(sorted(stale)))
            else:
                add("U04", "pass", "指数快照为当日 %s，%d 项涨跌非全零；外盘最新 %s"
                    % (date, len(pcts), max(ovs_dates) if ovs_dates else "时间戳无日期(商品类)"))

    # -- U06 板块名可读性：防「UTF-8 被按 GBK 解码」的乱码进报告 ----------
    # 数值字段是 ASCII，乱码不影响 U01；但名字进报告就是「椋熷搧楗�鏂�」。
    # 2026-11-16 生产线 31 个行业 + 807 个概念全中招，11-17 重写脚本才自己好 ——
    # 靠人眼发现等于靠运气，故设断言。板块名与时段无关，任何 slot 都判。
    sectors = payload.get("sectors") or {}
    names = []
    for key in ("hy", "gn"):
        for r in sectors.get(key) or []:
            if isinstance(r, dict) and r.get("name") is not None:
                names.append(str(r["name"]))
    if not names:
        add("U06", "skip", "payload 无板块名（sectors 为空），无可判对象；不等于通过")
    else:
        bad = [n for n in names if _looks_mojibake(n)]
        if bad:
            add("U06", "fail", "板块名 %d/%d 条不可读（例：%s）——报告里会原样出现乱码，"
                "根因是采集器把 UTF-8 按 GBK 解码；含 U+FFFD 的那部分**不可逆**，只能重抓"
                % (len(bad), len(names), "、".join(bad[:3])), len(bad))
        else:
            add("U06", "pass", "%d 条板块名均可读" % len(names), len(names))
    # 产线若「自己修好了再交过来」，必须留痕：静默修复会把采集器编码错误藏起来，
    # 那正是哨兵要防的那类事。只报数，不判对错（修复本身可能是对的）。
    repaired = _num((payload.get("meta") or {}).get("sector_name_repaired"))
    if repaired:
        add("U06-fix", "fail", "产线报告 %d 条板块名原为乱码、已由适配器还原：本次报告可读，"
            "但采集器编码错误仍在（UTF-8 被当 GBK），不修就会复现"
            % int(repaired), int(repaired))

    # -- U07 价格口径：盘前不得把「集合竞价虚拟价」当收盘价 --------------
    # 2026-11-24 的产线错法：09:15:36 取 000625 的 f[3]=14.10（竞价虚拟价），
    # 当成 11-23 收盘写进报告，连带浮亏率、与 MA5 的距离全部算错。
    # 断言：日K还没形成当日 bar 时，close 必须等于日K最后一根的收盘。
    pos = list(payload.get("holdings") or []) + list(payload.get("watchlist") or [])
    bad, n_ok = [], 0
    for r in pos:
        lb = str(r.get("last_bar") or "")[:10]
        snap = _date_of(r.get("snapshot_raw")) or ""
        lastc = _num(r.get("k_last_close"))
        c = _num(r.get("close"))
        if not lb or not snap or not lastc:
            continue                        # 日K不可用 → 无法判定，不记 pass
        if lb >= snap or (c is not None and abs(c - lastc) / lastc <= 0.001):
            n_ok += 1
        else:
            bad.append("%s close=%s ≠ 日K收盘 %s（快照 %s）"
                       % (r.get("code"), c, lastc, r.get("snapshot_raw")))
    if bad:
        add("U07", "fail", "价格口径错：%s。盘前 f[3] 是集合竞价虚拟价，"
            "必须回退日K最后一根收盘（settle_price）" % "；".join(bad[:4]), len(bad))
    elif n_ok:
        add("U07", "pass", "%d 只持仓/自选价格与日K收盘一致（盘前已回退日K收盘）" % n_ok)
    else:
        add("U07", "skip", "无持仓/自选，或日K最后一根取不到：不判")

    # -- U08 两融量级：防「元 / 亿元」单位错（与 11-04 的 zljlr ×1e4 同类）----
    # 两融是唯一一条「从 xlsx 读出来、还要跨日期做差」的数：单位错、日期错、
    # 恒等式破，都表现为「方向还在、量级不对」。故按量级断言。
    ri = payload.get("regime_inputs") or {}
    mchg = _num(ri.get("margin_chg"))
    det = ri.get("margin_detail") or {}
    tot = det.get("total") or []
    cur = _num(tot[0]) if tot else None
    if mchg is None:
        add("U08", "skip", "payload 无 margin_chg（两融采集降级）：量级无从判断，"
            "不等于通过")
    elif not _in_band(abs(mchg) + 1e-9, (0.0, MARGIN_CHG_BAND)):
        add("U08", "fail", "两融余额日变动 %+.2f 亿，|x| 超过 %g 亿：量级可疑"
            "（典型原因是把「元」当「亿元」，或两个日期其实是同一天）"
            % (mchg, MARGIN_CHG_BAND), round(mchg, 2))
    elif cur is not None and not _in_band(cur, MARGIN_LEVEL_BAND):
        add("U08", "fail", "全市场两融余额 %.2f 亿越界 (%g, %g)：元/亿元换算出错"
            % (cur, MARGIN_LEVEL_BAND[0], MARGIN_LEVEL_BAND[1]), round(cur, 2))
    else:
        add("U08", "pass", "两融日变动 %+.2f 亿%s，量级正常"
            % (mchg, ("（余额 %.2f 亿）" % cur) if cur is not None else ""),
            round(mchg, 2))

    # -- U09 权重贡献量级：防「万元 / 元」「亿元 / 元」单位错（v0.9.1 新增）---
    # weight_contrib_points 横跨两处单位换算（新浪 mktcap 万元 → 元；上证总市值
    # f116 元 / qt f45 亿元），错一位就是万倍级 —— 与 U08 两融、11-04 的 zljlr
    # 是同一类错法，所以按量级断言。贡献点数应是个位到十几点，绝不可能接近指数点位。
    wcp = _num(ri.get("weight_contrib_points"))
    wcd = ri.get("weight_contrib_detail") or {}
    idx_sh = next((r for r in (payload.get("indices") or [])
                   if isinstance(r, dict) and r.get("code") == "sh000001"), None)
    lvl = _num((idx_sh or {}).get("close"))
    share = None
    if wcd.get("top_cap_yi") and wcd.get("total_cap_yi"):
        share = float(wcd["top_cap_yi"]) / float(wcd["total_cap_yi"])
    if wcp is None:
        add("U09", "skip", "payload 无 weight_contrib_points（未采集/降级）：量级无从判断，"
            "不等于通过")
    elif lvl and abs(wcp) > lvl * 0.06:
        add("U09", "fail", "权重股贡献 %+.2f 点，超过指数点位 %.0f 的 6%%：量级可疑"
            "（典型原因是市值用万元没换元，或总市值用亿元没换元）" % (wcp, lvl),
            round(wcp, 2))
    elif share is not None and not _in_band(share, (0.05, 0.70)):
        add("U09", "fail", "前 10 大市值占上证总市值 %.1f%% 越界 (5%%, 70%%)："
            "单位或市值排序口径可疑" % (share * 100), round(share, 4))
    else:
        add("U09", "pass", "权重股贡献 %+.2f 点%s，量级正常"
            % (wcp, ("（前 10 大市值占上证总市值 %.1f%%）" % (share * 100))
               if share is not None else ""), round(wcp, 2))

    violations = [c["id"] for c in checks if c["status"] == "fail"]
    warnings_ = [c["id"] for c in checks if c["status"] == "warn"]
    errors = [c["id"] for c in checks if c["status"] == "error"]
    res = {"slot": slot, "checks": checks, "violations": violations,
           "warns": warnings_, "errors": errors,
           "ok": not violations and not errors}
    if record:
        rec = canary_record(res, (payload.get("meta") or {}).get("date"))
        # 记不上就记不上，不因此改变判定 —— 但要说出来，静默失败最烦人
        if rec["values"]:
            res["recorded"] = append_canary_history(rec)
    return res


def render_canary_line(res: dict) -> str:
    """一行摘要，给控制台。完整明细进 payload['canary']，报告里再渲染。"""
    if not res:
        return "哨兵未运行"
    v, e = res["violations"], res["errors"]
    w = res.get("warns") or []
    if v:
        return "哨兵报警 %d 项：%s" % (len(v), "、".join(v))
    if e:
        return "哨兵取数失败 %d 项：%s（未判定，不等于通过）" % (len(e), "、".join(e))
    if w:
        return "哨兵通过，但 %d 项偏离历史区间需人工确认：%s" % (len(w), "、".join(w))
    n_skip = sum(1 for c in res["checks"] if c["status"] == "skip")
    if n_skip:
        return "哨兵通过，但 %d 项按时段 %s 跳过（见明细，跳过不等于通过）" % (n_skip, res["slot"])
    return "哨兵通过，时段 %s" % res["slot"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="盘前日报采集器（L2）")
    ap.add_argument("--date", default=dt.date.today().isoformat())
    ap.add_argument("--holdings", help="holdings.json 路径；不传则跳过持仓诊断")
    ap.add_argument("--watchlist", help="watchlist.json 路径")
    ap.add_argument("--out", required=True)
    ap.add_argument("--skeleton", action="store_true",
                    help="只写空壳 JSON（链路联调用），不发任何网络请求")
    ap.add_argument("--no-holdings", action="store_true", help="即使传了也跳过持仓")
    ap.add_argument("--no-sectors", action="store_true",
                    help="跳过板块行情（离线/限流时用，报告板块节会留空）")
    ap.add_argument("--no-breadth", action="store_true",
                    help="跳过涨跌家数（U03 会退回现场取数）")
    ap.add_argument("--breadth-only", action="store_true",
                    help="盘中轻量模式：只采指数 + 涨跌家数（约 10 秒），跳过板块/资讯/持仓/外盘/商品。"
                         "供盘中链路补广度落盘，并让 U01 拿到成交额分母（不采指数 U01 只能 skip）")
    ap.add_argument("--no-news", action="store_true", help="跳过资讯流")
    ap.add_argument("--news-limit", type=int, default=40, help="资讯条数上限，默认 40")
    ap.add_argument("--no-canary", action="store_true",
                    help="跳过口径哨兵（逃生门：哨兵自身故障时仍要能出报）")
    ap.add_argument("--no-record", action="store_true",
                    help="不把本期实测值追加进 runtime/canary_history.jsonl")
    ap.add_argument("--slot", choices=("pre", "intra", "post"),
                    help="强制时段，默认按本地时间推断；决定哪些断言适用")
    args = ap.parse_args(argv)

    if args.skeleton:
        payload = skeleton(args.date)
        payload["meta"]["collected_at"] = dt.datetime.now().astimezone().isoformat(
            timespec="seconds")
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.write("\n")
        print("已写出空壳：%s（status=skeleton，含 %d 项 missing）"
              % (args.out, len(payload["missing"])))
        return 0

    for p in (args.holdings, args.watchlist):
        if p and not os.path.exists(p):
            print("ERROR: 配置文件不存在：%s" % p, file=sys.stderr)
            return 2

    c = Collector(args.date)
    # 时段在采集前定：breadth 靠它决定「盘前只取家数」还是「逐页统计涨跌」。
    # 采集与哨兵必须用同一个 slot，否则会出现「按盘前采、按盘中判」的错配。
    slot = args.slot or infer_slot()
    if args.breadth_only:
        if args.no_breadth:
            print("ERROR: --breadth-only 与 --no-breadth 互斥", file=sys.stderr)
            return 2
        payload = c.build(None, None, False, with_sectors=False, with_breadth=True,
                          with_news=False, slot=slot, light=True)
    else:
        payload = c.build(args.holdings, args.watchlist, not args.no_holdings,
                          with_sectors=not args.no_sectors,
                          with_breadth=not args.no_breadth,
                          with_news=not args.no_news,
                          slot=slot)

    # 哨兵在写盘前跑：结果要进 payload，但同时保证「先落盘、后判退出码」，
    # 不让一次口径异常把整份数据变成没写成。
    res = None
    if not args.no_canary:
        res = canary(payload, slot, history=load_canary_history(),
                     record=not args.no_record)
        payload["canary"] = res

    out_dir = os.path.dirname(os.path.abspath(args.out))
    if not os.path.isdir(out_dir):
        # 只创建一层：--out 写错路径时，静默建出一整条目录树比报错更难发现
        if not os.path.isdir(os.path.dirname(out_dir)):
            print("ERROR: 输出目录的上级不存在，疑似路径写错：%s" % out_dir, file=sys.stderr)
            return 2
        os.makedirs(out_dir, exist_ok=True)
        print("已创建输出目录：%s" % out_dir)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")

    # P1-2 数据源健康计数器：把本期各域 ok/fail 记进 runtime/datasource_health.json。
    # 只记录完整 payload（轻量/仅广度模式会把未采集的域误记成故障）；任何异常都吞掉，
    # 绝不允许一个计数器的 bug 影响出报与退出码。
    if not args.breadth_only and not (payload.get("meta") or {}).get("light"):
        try:
            import ds_health
            ds_health.record_payload(payload)
            print("  " + ds_health.report_lines(ds_health._load(ds_health.HEALTH_FILE))[0])
        except Exception as _e:
            print("  [ds_health] 健康计数未记录（不影响出报）：%s" % _e)

    ok = len(payload["missing"])
    br = payload.get("breadth") or {}
    sec = payload.get("sectors") or {}
    print("已写出：%s" % args.out)
    if args.breadth_only:
        print("  轻量模式：板块/资讯/持仓/外盘/商品按设计跳过，非采集失败")
    print("  状态 %s ｜ 指数 %d ｜ 外盘 %d ｜ 商品 %d ｜ 板块 %d/%d ｜ 资讯 %d ｜ 持仓 %d ｜ 自选 %d ｜ missing %d"
          % (payload["meta"]["status"], len(payload["indices"]),
             len(payload["overseas"]), len(payload["commodities"]),
             len(sec.get("hy") or []), len(sec.get("gn") or []),
             len(payload.get("news") or []),
             len(payload["holdings"]), len(payload["watchlist"]), ok))
    if br:
        print("  广度 [%s] 家数 %s ｜ 涨 %s 跌 %s 平 %s ｜ 上涨占比 %s"
              % (br.get("status"), br.get("listed"),
                 br.get("up"), br.get("down"), br.get("flat"),
                 br.get("up_ratio_valid")))
    print("  快照时间 %s" % payload["meta"]["snapshot_ts"])
    for m in payload["missing"]:
        print("  - missing[%s] %s" % (m["item"], m["reason"][:70]))
    if res:
        print("  " + render_canary_line(res))
        for ck in res["checks"]:
            if ck["status"] != "pass":
                print("    [%s] %-8s %s" % (ck["status"].upper(), ck["id"], ck["detail"][:100]))
    # 退出码：3 = 口径违规（阻断交付）；4 = 哨兵自己取不到数（红字但出报）；
    # 1 = 核心数据拿不到；0 = 通过。missing 属正常降级，仍为 0。
    if res and res["violations"]:
        return 3
    if not payload["indices"]:
        return 1
    if res and res["errors"]:
        return 4
    return 0


if __name__ == "__main__":
    sys.exit(main())
