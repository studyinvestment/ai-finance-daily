# ai-finance-daily

> **免责声明**
> 本项目是个人研究用的**报告生成骨架**，不构成任何投资建议。
> 所有判断由使用者自己的模型/人工给出，作者不对依据本工具产生的任何交易结果负责。
> 内置数据源均为**公开、非官方授权的第三方接口**（腾讯财经、新浪财经等），仅供个人研究参考，
> 请遵守相应网站的服务条款；生产或商业用途请自行接入合规数据供应商。
> 代码以 MIT 协议开源，不提供任何形式的担保。

把「盘前读一份、09:30 能下手」做成标准件。

## 它解决什么问题

盘前日报容易退化成两种东西：**数据搬运**（写了一堆数字但没有动作），或者**事后叙事**（收盘后解释得很好，盘前给不出可执行条件）。本 skill 用三个约束对抗这两件事：

| 约束 | 对抗的退化 |
|---|---|
| **双轨判别式**：先算今天是「存量+护盘」还是「增量+风险偏好」 | 用过时的单轨框架（外盘涨→A股对应板块涨）套所有日子 |
| **三列强制**：每个板块建议必须给触发价 / 仓位 / 止损 | 指数点位算到小数点后两位，个股动作只有一句「等回踩」 |
| **判据计分降级**：连续失手的判据退出推演池 | 判据库只进不出，解释力涨、预测力不涨 |

## 架构：数据层与判断层分离

```
collect.py（采集）→ daily.json
        ↓
regime.py（双轨判别）→ 决定第 3 节能不能用外盘映射
        ↓
generate_report.py（渲染数据层）→ report.md，留 7 个判断槽位
        ↓
模型/人工填槽位 → --check 质检 → 交付
```

数据部分换日期、换模型都逐字节一致，可做回归；判断部分自由，但有槽位边界，不会把表格写坏。

## 快速开始

```bash
# 0) 准备配置：判据台账从种子初始化，持仓换成本地真实值（后者不进 git）
cp references/ledger.seed.json    ledger.json
cp examples/holdings.example.json  holdings.json
cp examples/watchlist.example.json watchlist.json

# 1) 采集真实数据（12 指数 / 外盘 / 商品 / 板块资金 / 涨跌家数 / 资讯 / 持仓均线 / 量能）
#    末尾自动跑口径哨兵；退出码 0 通过 / 3 口径违规 / 4 哨兵取数失败
python scripts/collect.py --date 2026-01-15 --holdings holdings.json \
       --watchlist watchlist.json --out daily_20260115.json

# 1b) 盘中轻量采集：只采指数 + 涨跌家数，给午间/收盘链路用（10–50 秒）
#     为什么连指数一起采：U01 没成交额作分母就只能 SKIP，校验等于白跑
python scripts/collect.py --breadth-only --slot intra --out breadth_20260115.json

# 2) 判别今天是哪种市
python scripts/regime.py --input daily_20260115.json

# 3) 渲染（数据层全自动，留 7 个判断槽位等人填）
python scripts/generate_report.py --input daily_20260115.json \
       --holdings holdings.json --ledger ledger.json --out report_20260115.md

# 4) 判据计分 → 降级 → 回写种子 → 出闸门
python scripts/ledger.py score  --ledger ledger.json --id J45 --result hit --note "判定理由"
python scripts/ledger.py demote --ledger ledger.json
python scripts/ledger.py sync   --ledger ledger.json --seed references/ledger.seed.json --source "第 N 期 / 2026-01-15"
python scripts/ledger.py check  --ledger ledger.json --seed references/ledger.seed.json
#    退出码 1 = 漏计分 / 有 pending_demote / seed 落后 → 第 5 节不得交付
python scripts/ledger.py coverage --ledger ledger.json
#    覆盖检查：J 系哪些从未计分、本期是否零计分（T/U/O 结构性条目不在此列）

# 5) 填完判断层后质检（退出码 1 = 不通过，禁止交付）
python scripts/generate_report.py --check report_20260115.md
```

想先跑通链路、不联网：

```bash
python scripts/collect.py --date 2026-01-15 --skeleton --out daily_20260115.json
```

## 当前状态（v0.9.2-draft）

| 模块 | 状态 |
|---|---|
| `SKILL.md` 8 节结构与字段规范 | ✅ 完成 |
| `references/ledger.seed.json` 判据种子 | ✅ **169 条**（J / T / U / O 四类，active 168 / watch 1），含累计计分，`synced_at 2026-12-17` |
| `references/judgments.md` 判据人读版 | ✅ 主题分组 + 修正链 |
| `regime.py` 双轨判别 | ✅ 完成，纯逻辑无网络 |
| `ledger.py` 计分 / 降级 / 回写 / 出闸门 / 覆盖 | ✅ 完成（7 子命令，sync 带反向校验，check 阻断漏计分，coverage 自曝未计分） |
| `generate_report.py` 数据层渲染 + 质检 | ✅ 完成，含「未填槽位必须报错」负断言 |
| `collect.py` 采集 | ✅ **L4 全覆盖**：指数 12 个（含均线）/ 外盘 / 商品 / 板块行情与资金流（hy 31 + gn 807）/ 涨跌家数 / 资讯流 / 持仓均线 / 量能。一次 25–65 秒（广度走新浪降级时最慢；指数均线已并发预取） |
| **口径哨兵** `collect.canary()` | ✅ 九条断言（U01 单位 / U01-cov 覆盖 / U03 家数 / U04 快照新鲜度 / U06 板块名可读性 / U06-fix 编码根因 / U07 价格口径 / **U08 两融量级** / **U09 权重贡献量级**），时段分级 + 退出码 3/4 分层；区间实测锚定 |
| 哨兵独立入口 `scripts/canary.py` | ✅ 对任意 skill-schema payload 校验，`--write-back` 让外部/历史 payload 也能带告警区 |
| **采集治本（P0）** | ✅ 生产线**只跑 `collect.py`**，不再现写采集脚本、不再产 `raw_*.json`；`raw2payload.py` 降级为历史回放工具 |
| **阈值校准** 分位软带 + 硬兜底 | ✅ 实测值累积 `runtime/canary_history.jsonl`（gitignore），近 60 期 1%–99% 分位作 `warn` 软带（≥20 期生效、只收窄不撑开），硬带仍唯一阻断线；`canary.py --bands` 查现状 |
| **广度累积（P3）** | ✅ 盘中/盘后落 `runtime/breadth/YYYYMMDD.json`；盘前只取家数（`status="pre"`）。**历史 5 个交易日不可回补**（当日快照）。v0.7.1 起由午间链路 `--breadth-only --slot intra` 每天留存 |
| **盘中轻量采集** `--breadth-only` | ✅ 只采指数 + 广度（10–50 秒），板块/资讯/持仓/外盘/商品按设计跳过并写 `missing`。**指数不能省**：U01 没有成交额分母就只能 SKIP |
| **广度降级链** | ✅ 东财 `clist` → 新浪 `hs_a` **整体换源**（不交叉拼）；`breadth.source` 记录来源，报告按它标注。新增 `partial` 状态（缺页 1–2 页不丢整份，但必须写明页码） |
| **权重股贡献点数** `collect_weight_contrib`（v0.9.1） | ✅ `regime_inputs.weight_contrib_points` = 前 10 大市值贡献点数（新浪 `sh_a` 按总市值取前 10［万元］× 东财 `f116` 上证总市值［元］，腾讯 qt `f[45]`［亿元］兜底）；明细进 `weight_contrib_detail`，derived 写 `weight_contrib_ref`。任一失败 → missing + regime 降级，不猜数 |
| **数据源健康计数器** `scripts/ds_health.py` | ✅ 14 域 × ok/fail/skip，阈值 1 噪声 / 3 预案 / 10 改道，同日幂等；`collect.py` 末尾自动记（轻量模式不记、异常吞掉）；`report --md` 可直接进第 7 节 |
| **动手前闸门** `tools/guard.py` | ✅ O01 升为脚本闸门：G01–G06（`python -c` 含反引号 / heredoc / `rm -rf` 个人目录 / git 破坏性 / 远程脚本直执行 / chmod 777），退出码 0 通过 1 被拦，含 `--self-test` |
| **判据覆盖（P3）** | ✅ `ledger.py coverage`：J 系未计分条目点名 + 本期零计分告警；T/U/O 结构性条目不误判为缺陷 |
| 自动化门禁 | ✅ 每日 AI 新闻推送 prompt 已改为「固定跑 `collect.py`」+ 门禁四条（0 不写话、3/4 加告警、脚本错注明未运行、无 canary 字段等同未运行） |
| **资讯锚点**（1.1 / 2.1 小节） | ✅ 采集流不再白采：第二节顶部列前 15 条（时间/原文标题/媒体），第一节顶部按标题关键词捞 AI 命中。**只摆事实不设「影响」列**；块内原文的禁用词对质检豁免 |
| **板块字段契约** | ✅ `collect.py` 的 `zdf` 与报告的 `pct` 已对齐（`norm_sector_row` 派生，`0.0` 不当缺失）；3.2 改按**主力净流入降序**（腾讯原始是价格序）；盘前全零时表头警示「未成交 ≠ 零流入」 |
| **指数均线** | ✅ `indices[].ma5/10/20/60 + bars/last_bar` 已进 payload（v0.8.1），报告不再每期自己复算 140 根 K。12 个指数用**并发预取**，`collect_indices` 实测 0.6 秒；`--breadth-only` 轻量模式不算均线 |
| **价格口径** `settle_price` / `settle_index` + U07 | ✅ 盘前 f[3] 是集合竞价虚拟价，按「日K最后一根日期 < 快照日」回退收盘价并留 `price_basis` / `quote_price`；U07 不一致即 exit 3。**判据不靠时钟靠数据**，盘中与节假日自动不触发 |
| **量能环比口径** | ✅ `_last_two_full()` 统一两条取数路径：东财成交额与腾讯日K成交量都取「最后两个完整交易日」，盘中自动砍掉未走完的当日。修掉写死 `[-2]/[-3]` 导致盘前算成 11-19→11-20 的错位 |
| **缺失销账** `unmiss()` | ✅ 降级成功后撤掉 `missing` 条目，降级痕迹写 `derived.degraded_notes`；同一 item 重复登记不堆行 |
| `docs/datasources.md` 接口踩坑 | ⏳ 持续补充（已登记 14 类） |
| `tests/run_tests.py` | ✅ 255 项断言，含离线样本回归、台账回写/闸门/覆盖、哨兵故障注入（×10000 必报警）、payload 优先、乱码识别与假阳性防护、分位软带边界（只收窄/不外扩）、累积去重、板块单位与字段契约、广度恒等式与降级链、资讯去重与渲染、质检豁免的正反用例、build 接线、light 模式、settle/U07 三态、量能环比三时段、缺失销账 |
| `tools/deploy_to_github.py` | 🔶 脱敏闸门可用；文件上传待做 |

### 已知限制

- **双轨判别的四个入参已全部接通**（v0.9.1 起）：`margin_chg`（两融余额变动，中证数据每日 xlsx）
  与 `weight_contrib_points`（前 10 大市值贡献点数，新浪市值排名 × 上证总市值）都走真实采集。
  任一项临时取不到时 `regime.py` 仍不猜默认值，直接降级为「禁用外盘映射」的保守口径
  —— 这是有意设计，宁可保守，不要用猜出来的参数做推演。
- **早报的哨兵只覆盖一半**：09:00 属盘前，`U01`/`U01-cov`/`U04` 必然 SKIP，实际只判 `U03`（家数）
  与 `U06`（板块名可读性）。量级断言要盘中/盘后那两期才真正生效。
- **涨跌家数的历史缺口补不回来**：它是当日盘中快照，2026-11-11 ~ 11-17 那 5 个交易日已永久缺失，
  2026-11-19 ~ 11-24 又缺 5 天（早报 `pre` 不落盘，午间链路 v0.7.1 才接）。补的方式只有「以后每天都跑」。
- **资讯锚点覆盖有限**：采集流是东财「财经要闻」约 40 条，报告只列前 15 条（行数受 220 行上限约束），
  AI 命中靠**标题关键词**、非语义筛选。它只是「引用时的事实锚」，不能替代模型检索；
  第一节的 AI 六条、第二节的「即将发生」类日程仍须自行核实。
- **东财 clist 会间歇限流**（路径级，可持续十几小时）：此时自动降级新浪 `hs_a`（约 45 秒、56 页）。
  两源口径不同（≈5580 vs ≈5916），**不可横比**；两个源都失败才是 `status="degraded"`（只有家数），
  那时报告不得引用当日涨跌家数——降级是显式的，不是静默的。
- **量能环比有两套口径，不能混**：东财 `push2his` 给的是**成交额（元）**，腾讯日K给的是**成交量（手）**。
  东财失败时自动降级到后者，`sources.amount = tencent_kline_volume`，报告必须注明「非成交额口径，
  仅方向参照」。两者的**日期对必须一致**（最后两个完整交易日），否则同一份报告里会出现两个环比。
- **指数均线只有 70 根窗口**：`ma60` 只需 60 根，但 `bars` 显示的是取到的根数（约 71）。
  报告若要用「140 根窗口」这种更长区间的说法，仍需自己拉数据，不要拿 `bars=71` 冒充。


## 资产边界

判据是方法论，跟着仓库走；持仓和计分状态是私有的，留在本地。

| 类别 | 文件 | 入库 |
|---|---|---|
| 方法论 | `references/*.json`、`references/*.md`、`docs/*.md`、`SKILL.md` | ✅ 必须 |
| 私有 | `holdings.json` / `watchlist.json` / `pnl.csv` / `ledger.json` | ❌ 永不 |
| 模板 | `examples/*.example.json` | ✅ 中性假数据 |

`ledger.seed.json`（全量判据条文）与 `ledger.json`（某人的计分状态）名字像、命运相反——
把后者当隐私是对的，把前者也当隐私，skill 就退化成空壳模板。

新增文件时请确认：不含真实持仓代码、token、API key、自动化 ID、真实姓名。

## 许可

MIT
