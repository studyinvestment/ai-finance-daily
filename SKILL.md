---
name: ai-finance-daily
description: 生成 A股「AI 与金融日报」Markdown 报告。8 节固定结构（一句话结论 / AI 领域 6 条 / 金融市场 10 条 / A股受益与承压 / 持仓诊断 / 判据结算 / GitHub Skill 推荐 / 数据源披露 + 下期必答）。内置双轨判别式（存量市 vs 增量市）与判据台账计分降级机制，每条板块建议强制给出触发价 / 仓位 / 止损。数据源三级降级链：可观测连接器 → 腾讯/新浪公开接口 → 媒体口径。持仓、自选股、盈亏由外部 JSON/CSV 提供（私有，永不随模板分发）；判据库是方法论资产，随 skill 分发于 `references/`（全量判据 + 累计计分，换机器可直接继承）。**仅在显式调用时使用**（`$ai-finance-daily`，或用户明确说出「盘前日报 / AI 与金融日报」）；不参与隐式场景匹配，避免与其他日报类 skill 抢触发。
compatibility: "Python 3.9+（仅标准库，无第三方依赖）；需可访问 qt.gtimg.cn / hq.sinajs.cn / web.ifzq.gtimg.cn / push2his.eastmoney.com。MCP 连接器为可选增强，非必需——无连接器环境走公开接口即可跑通。"
metadata:
  agent_created: true
  version: "0.8.1-draft"
  trust: "时间一致性 / 数据可审计 / 判据可对账"
---

# AI 与金融日报（盘前版）

把「盘前读一份、09:30 能下手」这件事做成标准件。

**核心设计取舍：判断可以主观，但结构、字段、对账方式必须可复现。**
所以本 skill 的产物分两层——**数据层由脚本产出（可回归、可比对字节）**，**判断层由模型撰写（受必填字段约束，但不模板化）**。这两层在文件里用固定小节分隔，不得混写。

---

## 何时使用

- 盘前定时自动化（建议 08:50—09:20 之间触发）。
- 用户请求「盘前日报 / AI 与金融日报 / 今天盘前看一下 / 隔夜外盘对 A 股影响」。
- 需要**跨期对账**：上一期给的判断，这一期逐条结算。

**不适用**：午间复盘、收盘日报、个股深度研究（那是另外的 skill）。

---

## 跨环境安装与运行（Agent Skills 开放标准）

本 skill 遵循 Agent Skills 开放标准（目录内 `SKILL.md` + `name`/`description` frontmatter），
`SKILL.md` 与 `scripts/` 是**同一份文件**，在 WorkBuddy / Codex / Cursor / Gemini CLI / Copilot 等环境无需改动即可加载。

| 环境 | 作用域 | 路径 |
| --- | --- | --- |
| WorkBuddy | 用户级 | `~/.workbuddy/skills/ai-finance-daily/` |
| Codex CLI | 用户级 | `~/.agents/skills/ai-finance-daily/` |
| 其他 Agent（项目级） | 项目级 | `<repo>/.agents/skills/ai-finance-daily/` |

调用：**只走显式路径** —— `$ai-finance-daily`，或用户明确说出「盘前日报 / AI 与金融日报」。
description 刻意标注「仅在显式调用时使用」，是为了不与其他日报类 skill 抢隐式触发
（同一 workspace 里挂多个日报自动化时，隐式匹配会导致行为漂移）。

---

## 8 节结构（固定顺序，不可增删）

| # | 小节 | 产出层 | 必须包含 |
|---|---|---|---|
| 0 | 一句话结论 | 判断 | ①今日方向（做结构/做方向）②唯一核心数字 ③唯一核心位置 |
| 1 | AI 领域 6 条 | 判断 | 见下方「AI 三条硬约束」 |
| 2 | 金融市场 10 条 | 判断 | 已发生（带日期）+ 即将发生（带具体日期，禁用「近期/不久后」） |
| 3 | A股判断 | **数据+判断** | 3.0 双轨判别 / 3.1 关键位置 / 3.2 受益（含三列）/ 3.3 承压 / 3.4 一条结构判断 |
| 4 | 持仓诊断 | **数据+判断** | 逐只：现价 / 均线 / 距目标位 / 动作（不动手也要写「不动」） |
| 5 | 判据结算 | **纯数据** | 上期必答逐条 对/错/部分错 + 本期新增判据编号 + 累计命中率 |
| 6 | GitHub Skill 推荐 | 判断 | 1–2 条，必须带：star / license / 最近提交 / **为什么对当前工作有用来** |
| 7 | 数据源披露 | **纯数据** | 顶部「口径告警」区（哨兵结论，SKIP 与取数失败必须显式列出）；每个数据点的源 / 时间戳 / 口径；两源不一致必须并列，禁止取平均 |
| 8 | 下期必答 | 判断 | 10 条，每条必须是**可证伪的二元或阈值判定**，且至少 3 条是**动作验证**而非指数预测 |

### 0.1 资讯锚点（1.1 / 2.1 小节，纯数据，自动生成）

第 1、2 节正文仍由模型写，但这两节顶部会自动插入采集到的**事实锚点**，引用时以它对齐：

- **1.1 采集流 AI 命中** —— 从当日约 40 条财经要闻里按**标题关键词**捞 AI 相关（AI / 大模型 / 算力 /
  具身 / 芯片…）。命不中时明写「本期无 AI 关键词命中」，**不得**把泛科技新闻充作 AI 条目；
  第一节该自行检索的部分照旧自行检索。命中口径是关键词、不是语义筛，未命中不等于不相关。
- **2.1 资讯锚点** —— 时间倒序取前 15 条（时间 / 原文标题（截断）/ 媒体）。**只摆事实、不设「影响」列**：
  影响是判断，属于槽位；渲染器一旦给出倾向，第二节就从「自己的判断」退化成「抄渲染器」。
  跨日条目带月日，防止被读成今天；标题里的 `|` 会被替换成 `｜`，否则表格列会被截断。
- 两块都用 `<!-- NEWS:BEGIN -->` / `<!-- NEWS:END -->` 包裹，**质检的禁用词扫描整块豁免**——
  块里是别人原文，可能自带「不久后」，不能按模型的含糊表述判违规；判断层出现该词仍照旧拦。

### 0.2 3.2 板块表的两个硬约束

- **排序**：按**当日主力净流入降序**取前 5。腾讯 getRank 原始返回是按**价格**降序，那不是资金榜；
  直接取前 5 等于拿随便 5 个板块冒充「受益板块」。
- **盘前**：09:00 采集时全部板块涨跌与资金均为 0，那是**未成交**而非「零流入」。渲染器会在表头
  打警示；盘前报告不得据此判断资金流向或板块强弱，须盘后复核。

### 0.3 AI 三条硬约束（第 1 节）

用户需求原文是三个维度，**必须各占至少 1 条**，缺一条即视为不合格：

1. **AI coding / 具身智能** —— 模型能力、评测、开发工具链、机器人硬件与大脑
2. **已上市 / 即将上市的 AI 工具与软件** —— 付费渗透、ARR、IPO 进度、定价倍数
3. **对 A 股的传导** —— 该事件映射到哪个板块、经由什么链路、是否已被定价

> ⚠️ 历史缺陷：极易退化成「4 条芯片 + 2 条机器人」，第 2 维度（工具层商业化）被吃掉。
> 生成后自检：全文 `ARR` / `IPO` / 订阅类关键词是否在第 1 节出现。

---

## 3.0 双轨判别式（v0.1 核心，必填）

**这一步在 3.1 之前，且结果决定 3.1 的推演方式。**目的：把「收盘后才想明白的结构」变成盘前就能算的数。

```
输入：
  w_contrib   = 前一日权重股（前 10 大市值）贡献的点数 / 指数当日涨跌点数
                ⚠️ 分母是「点数」（如 +11.71 点），不是「百分比」（0.32%）。
                混用会算出 7.51/0.32 = 23.5 这种荒谬值——这是全 skill 最易错的一处单位。
  margin_chg  = 前一交易日两融余额变动（亿元）
  vol_chg     = 最近两个交易日成交额环比（%）

判别：
  if w_contrib >= 0.5 and margin_chg < 0  →  regime = "dual"    （存量 + 护盘 双轨市）
  elif w_contrib < 0.3 and margin_chg > 0 →  regime = "single"  （增量 + 风险偏好 单轨市）
  else                                    →  regime = "mixed"   （混合，按 dual 保守处理）
```

**regime 决定的三条硬规则（违反即判据失效）：**

| regime | 外盘映射推演 | 银行/红利 | 板块选择依据 |
|---|---|---|---|
| `single` | 可用「费半涨→A股半导体涨」类映射 | 易被抽血 | 外盘涨幅 + 当日资金 |
| `dual` | **禁用**，只允许看板块自身 5 日主力净额 | 护盘工具，不跌 | **只看** 5 日与 20 日资金三列同号 |
| `mixed` | 禁用 | 看当日权重贡献是否仍 >0.5 | 同上，且额外降一档仓位 |

实现见 `scripts/regime.py`。**判别结果必须原样写进 3.0，不允许只在内部使用。**

---

## 3.2 板块建议表（强制三列）

每个受益板块必须给三列，缺一列视为不合格：

| 列 | 要求 | 反例（不合格） |
|---|---|---|
| **触发价** | 具体价格或价格区间，来自实际 K 线位置 | 「等回踩接」 |
| **仓位** | 占总资金百分比，或「试仓 1/3」这类可执行表述 | 「适当参与」 |
| **止损** | 具体价格 + 触发后的动作 | 「注意风险」 |

> 历史缺陷：指数点位算到小数点后两位，个股动作却只有一句「等 10:00 后第一次回踩接」——
> 预测精度和可执行精度倒挂。指数预测错了一分钱不亏，个股动作模糊却要真下单。

---

## 5. 判据台账机制（ledger）

**机制与判据都是方法论，必须随 skill 分发；只有计分状态和持仓是私有的。**
这是本 skill 与「一次性报告」最大的区别——换一台机器、换一个模型，判断力资产不能归零。

### 5.1 判据是两层，别混

| 层 | 文件 | 入库 | 作用 |
|---|---|---|---|
| **种子（分发物）** | `references/ledger.seed.json` | ✅ 必须 | 全量判据（J/T/U/O）+ 截至 `synced_at` 的累计计分，随 skill 走 |
| **人读版** | `references/judgments.md` | ✅ 必须 | J 类原文 + 主题分组 + 修正链，解释为什么改 |
| **运行时副本** | `ledger.json` | ❌ 不入库 | 本地计分状态，每人不同，会漂移 |

新机器初始化：`cp references/ledger.seed.json ledger.json`，然后照常计分。
`examples/ledger.example.json` 只保留 3–5 条中性示例，供不装种子时跑通链路。

### 5.2 每条判据的结构

```json
{
  "id": "J01",
  "kind": "J",
  "rule": "一句话规则，必须可证伪",
  "source": "11-05",
  "source_note": "可选，验证记录",
  "hits": 0,
  "misses": 0,
  "partials": 0,
  "status": "active",
  "note": "结构性说明：被 J35 条件化改写",
  "history": [
    {"date": "2026-11-13", "result": "partial", "note": "本次判定的具体理由"}
  ]
}
```

`kind` 取值 `J`（判断力）/ `T`（数据源）/ `U`（口径）/ `O`（操作纪律）。
**T/U/O 是结构性条目，不参与命中率统计**，但同样需要随 skill 分发——它们是「不许犯的错」。

**`note` 与 `history` 是两个字段，不许合并（v0.4.0 修正的静默缺陷）：**

| 字段 | 存什么 | 谁会写 | 会不会被覆盖 |
|---|---|---|---|
| `note` | **结构性说明**——修正链（「是 J29 的边界修正」）、失效宣告 | 人，改判据时手工写 | **永不被计分覆盖** |
| `history` | **计分履历**——每次 score 追加 `{date, result, note}` | `ledger.py score` 自动追加 | 只追加不覆盖 |

v0.3 及以前 `score --note` 是直接 `note = args.note`，结果 11-13 首跑就把 J34/J40/J41 的修正链冲成了当日计分备注。
**凡「说明」与「履历」共用一个字段，履历一定会吃掉说明**——这种丢失是静默的，只有回溯时才会发现判据为什么被改都查不到了。

### 5.3 计数初始值不是 0 就是 0 分

`hits/misses` 为 0 表示**未计分**，不是**全错**。种子里的非零值来自两条路：

1. 原文明确记载的历史验证次数（如 J05 的 3 对 1 错）；
2. `ledger.py sync` 从某台机器回写的累计计分（见 `synced_at` / `synced_from`）。

本 skill 的正式计分起点写死在 `scoring_since` 字段。跨期对账以 `synced_at` 为界：
**`synced_at` 之前的计分是「前序机器的累计验证」，新机器初始化后可以继承，但不得与本机当期命中率混算。**

盲区分：一个判据 `hits=3 / misses=0` 与 `hits=0 / misses=0` 的含义完全不同——前者「验证过 3 次都对」，
后者「从没验证过」。**把后者的 0 读成全错、把前者的 3 读成当前机器跑出来的，都是误读。**

### 5.4 降级与状态

- **降级规则（硬性）**：`misses >= 2` 且 `misses > hits` → `status = "watch"`，**不得再进入当日推演**；
  `misses >= 4` → `status = "retired"`，从推演池移除，仅留档。
- 每期第 5 节必须打印：`活跃判据 N 条 / 观察 M 条 / 已退役 K 条 / 本期命中率`。
- `pending_demote` 非空时必须原样出现在报告里，**不允许悄悄跳过**——它代表「已达降级条件但没写回状态」，
  这种判据会继续参与推演，是静默错误。

实现见 `scripts/ledger.py`（`report` / `score` / `demote` / `add` / `sync` / `check` 六个子命令）。

### 5.5 每期强制序列（四步，交付出门前跑不通就不许交付）

**为什么必须写成硬序列**：报告第 5 节写「对 8 错 2」这种人工统计时，漏计分**看不出来**——
报告照样写得完整、照样能发出去，只是台账一年下来一条数据都没涨。这是本机制唯一会静默空转的地方。

```bash
# ① 逐条计分（对被本期第 5 节引用的每条判据各跑一次）
python scripts/ledger.py score  --ledger ledger.json --id J45 --result hit --note "为什么判它成立"
# ② 按规则批量降级并写回
python scripts/ledger.py demote --ledger ledger.json
# ③ 回写 seed（不回写 = 换机器就丢，等于没计分）
python scripts/ledger.py sync   --ledger ledger.json --seed references/ledger.seed.json --source "第 N 期 / YYYY-MM-DD"
# ④ 出闸门（退出码 1 = 不通过，禁止交付第 5 节）
python scripts/ledger.py check  --ledger ledger.json --seed references/ledger.seed.json
python scripts/ledger.py report --ledger ledger.json      # 原文贴进报告
```

`check` 只查三件静默失败，正好对应上面三步各自的遗漏：

| 症状 | 它怎么发现 | 后果（若不查） |
|---|---|---|
| 漏跑 score | `history` 里没有该日期的记录 | 报告第 5 节是本期手写的统计，不是台账快照 |
| 漏跑 demote | `pending_demote` 非空 | 已达降级条件的判据继续参与当日推演 |
| 漏跑 sync | seed 条数少 / `synced_at` 落后且有未回写计分 | 换一台机器就是一本新账，淘汰机制永远拿不到跨期数据 |

**`sync` 的三条硬约束**：① 反向校验（seed 有而 runtime 无 → 退出码 3 拒绝写入，防误删判据）；
② `note` 结构性说明以非空者优先、冲突时报出而不静默覆盖；③ 幂等，同一天重复执行无差异。

> 历史缺陷：判据只进不出，累积到 36 条时，其中 3 条是「旧判据失效后的补丁」，
> 而失效的那条旧判据仍占着位置参与推演。**只增不减的判据库，解释力在涨、预测力不涨。**
>
> 历史缺陷 2（v0.3.0 修正）：v0.1–v0.2 把判据库归入「私有数据」且不入库，导致 skill 分发出去的是空壳——
> 换机器跑只剩 3–5 条假判据，判断力等于 0。**判据是方法论，不是隐私。**

---

## 6. 资产分类（四类文件，硬边界）

**判断标准只有一句：这东西换个使用者还成立吗？成立就是方法论，跟着 skill 走；不成立就是私有，留在本地。**

| 类别 | 文件 | 是否入库 | 说明 |
|---|---|---|---|
| **方法论** | `references/ledger.seed.json` / `references/judgments.md` / `docs/datasources.md` / `SKILL.md` | ✅ **必须** | 判据、踩坑、口径、流程——这是 skill 的判断力本身 |
| **私有** | `holdings.json` / `watchlist.json` / `pnl.csv` / `ledger.json` | ❌ 永不 | 真实持仓、自选、盈亏、运行时计分状态 |
| **模板** | `examples/*.example.json` | ✅ | 中性假数据，代码一律用 `600000`/`110000` 类占位 |
| **产物** | `daily-review/*.md` | 视仓库策略 | 若公开仓库，产物应只保留脱敏样例 |

**易错点（v0.1–v0.2 实际犯过）：** `ledger.json` 和 `ledger.seed.json` 名字像、命运完全不同。
前者是某人某天的计分状态（私有），后者是全量判据条文（方法论）。**把后者也当隐私，skill 就退化成模板。**

`README.md` 顶部必须有免责声明；发布前必须扫：真实持仓代码、token、API key、自动化 ID、真实姓名。

---

## 7. 数据源降级链

| 级别 | 源 | 覆盖 | v0.2 实现状态 |
|---|---|---|---|
| L1 | 可观测连接器（如自选股 MCP / 通达信 MCP） | 全字段、板块细分 | ⬜ 未接（可选增强，非必需） |
| L2 | 腾讯 `qt.gtimg.cn` | 7 大指数 / 个股 / 转债实时价；日 K 算 MA5·10·20·60 | ✅ 已实现 |
| L2 | 东财 `push2his` | 指数日 K 成交额 → 量能环比 | ✅ 已实现（失败降级为腾讯成交量口径并注明） |
| L2 | 腾讯 `proxy.finance.qq.com` `getRank` | 板块资金（含 5/20 日） | ⏳ L3 待做（v0.5 起仅哨兵用它算全市场资金流量与覆盖比；报告 3.2 的板块明细仍未接） |
| L3 | 新浪 `hq.sinajs.cn` | 美股 `gb_*` / 港股 `rt_hk*` / 商品 `hf_*` / A50 | ✅ 已实现 |
| L4 | 媒体口径（财联社 / 交易所公告 / 官网每日明细） | 涨跌家数、两融 | ✅ 两融已实现（v0.9：中证数据每日 xlsx，沪深北全市场口径 + 深交所交叉校验）；涨跌家数仍走 L2 东财/新浪 |

**纪律：**
- 全部请求显式 `ProxyHandler({})` 禁 env 代理（沙箱可能注入坏代理，症状是 `Tunnel connection failed`）。
- 两源不一致 → **并列披露，禁止取平均、禁止只留好看的那个**。
- 单一源失效 → 登记进 `docs/datasources.md`，写明失效日期与替代方案；**不得用滞后 >1 个交易日的数据论证当日结论**。

> 历史缺陷：曾用 T-2 日的两融数据论证 T 日「杠杆没回来」。跨日嫁接必须显式标注「滞后 N 日，仅作方向参照」。

---

## 7.5 口径哨兵（v0.5 起，采集时自动跑）

防的是**「数字有、但量级或口径错了」的静默错误**：2026-11-04 把 `zljlr` 的万元当元用，
报告里板块资金凭空大 1e4 倍，整篇结论跟着漂，而 pipeline 一路绿。

### 断言清单（`collect.canary()`，结果写入 `payload["canary"]`）

| ID | 断言 | 区间 | 抓什么错 |
|---|---|---|---|
| U01 | `sum(\|zljlr\|)` ÷ 两市成交额 | (0.005, 0.5) | 单位错（万元/元差 1e4）、字段改单位 |
| U01-cov | 板块成交额合计 ÷ 两市成交额 | (0.90, 1.10) | 分页只取一页、板块口径不是全市场 |
| U03 | 新浪 `hs_a` 家数 | (5000, 6500) | 全市场样本数不对 → 涨跌家数/封板率全失真 |
| U04 | 指数快照日期 = 报告日 + 当日涨跌非全 0 + 外盘未停更 | — | 拿缓存/昨收冒充当日；接口降级返回 0 |
| U06 | 板块名可读性（`sectors.*[].name`） | — | UTF-8 被按 GBK 解码 → 报告里出现 `椋熷搧楗�鏂�` |
| U06-fix | 产线自报「还原过 N 条乱码名」 | `N = 0` | 适配器静默修好了、根因（采集器编码）还在 |
| U07 | 日K未形成当日 bar 时，持仓/自选 `close` = 日K最后一根收盘（容差 0.1%） | — | 盘前把 f[3]（集合竞价虚拟价）当收盘价 → 浮亏率、与均线距离全错（2026-11-24 实际发生过） |

区间是**实测锚定**的，不是拍的：2026-11-16 收盘实测 U01 = 0.0457、U01-cov = 0.9995、U03 = 5578；
2026-11-24 盘中实测 U01 = 0.0217–0.0305、U01-cov = 0.9995–1.0023。

状态有五种，**不要混着读**：`pass`（成立）/ `fail`（违规，阻断）/ `warn`（偏离历史分位带，
不阻断）/ `skip`（本时段不适用，不等于通过）/ `error`（取不到数，不等于通过）。

### 三条实施铁律

1. **只断言能机械判定的。** 流程纪律（该不该交叉验证、该不该写推演过程）写不成断言，
   仍靠人工 —— 硬凑出来的假断言会让哨兵变成「永远通过」的装饰。
2. **时段不适用输出 `SKIP` + 原因，不输出 `PASS`。** 盘前没有当日资金流、涨跌天然为 0，
   硬判就是天天假报警；假报警会在两周内让人无视哨兵，比没有哨兵更糟。
3. **取数失败 ≠ 口径错。** 退出码分开：`3` = 口径违规（阻断交付）、`4` = 哨兵自己取不到数
   （红字但出报）。把网络抖动判成数据错，等于教人关掉哨兵。逃生门 `--no-canary`。

### 已知的「断不了」的部分（原样保留给人工）

- **U04 原方案「三源时间戳一致」做不成断言**，但理由不是「拿不到日期」——三路日期其实都拿得到：
  腾讯指数 14 位、新浪美股/商品 `YYYY-MM-DD HH:MM:SS`（商品日期在 `f[12]`，v0.4 起已补）、
  新浪港股 `YYYY/MM/DD HH:MM:SS`（**斜杠**，v0.5.1 前 `_date_of` 漏解析，导致港股被静默跳过）。
  真正成立的理由是**语义**：外盘本来就是异步的（周一报告里美股是上周五收盘），「同日」永不成立。
  现只判「指数快照当日 + 当日涨跌非全 0 + 外盘未停更」三件。
- 板块资金流的**口径本身**（主力 = 什么单）无法由脚本验证，只能靠披露。
- **U06 只覆盖「写进 payload 的板块名」**。若报告正文的名字是 AI 直接从接口读的、或人工敲的，
  就绕过哨兵了 —— 这时只能靠「报告里的板块名必须与 payload 一致」这条人工红线。
  同理，`sectors` 为空时 U06 输出 `SKIP` 而不是 `PASS`：没名字可判 ≠ 名字没问题。
- **乱码还原有假阳性陷阱**：`煤炭` 的 GBK 字节 `c3ba ccbf` 恰好是合法 UTF-8，会解成 `ú̿`。
  因此「还原结果必须含 ≥2 个汉字」才算真还原，否则原样保留（2026-11-17 实测踩过）。
  判据侧同样如此：`_looks_mojibake()` 要求还原结果与原文不同**且**含汉字，才判乱码。
- 跨日嫁接（用 T-1 数据论证 T 日）脚本查不出，仍是人工红线。

### 独立入口：`scripts/canary.py`（校验外部 / 历史 payload）

`collect.py` 已内置哨兵（采完即判）。独立入口解决的是**别的 payload**：历史 raw 回放、
外部数据源、以及任何不是本 skill 采出来的 schema。没有它，哨兵只保护自己那条路。

```bash
python scripts/canary.py --input payload.json --write-back   # 校验并把结果写回 payload["canary"]
#   → 之后 generate_report.py 会在第七节顶部自动渲染「口径告警」区
#   退出码 0 通过 / 3 违规 / 4 取数失败 / 2 文件错
```

**前置条件**：payload 必须是 skill schema（`indices` 带 `amount`、`meta.date`、外盘带 `quote_ts`）。
只喂原始抓取缓存（如 `raw_*.json` 的 `sina_gb` / `rank_hy`）时，U01 会 SKIP、U04 会 ERROR——
这是**如实报「接不上」而不是假装通过**，此时必须先做 raw → payload 的适配。

### 生产线接入（v0.7 起：生产线直接跑 `collect.py`）

**旧做法（已废弃）**：生产线每天现写一次性采集脚本 → `raw_YYYYMMDD.json` → 适配器转 schema。
2026-11-16 / 17 / 18 三天出了三套不同结构（文本块 / 字典 / 另一套字典），
下游适配器永远在追——**这是所有口径问题的源头**，也是 P0 要治的本。

**现做法**：生产线只跑 `collect.py`，它自己就是唯一采集入口，直接产 skill schema：

```bash
python "$USERPROFILE/.workbuddy/skills/ai-finance-daily/scripts/collect.py" \
       --out .tmpdata/payload_YYYYMMDD.json
#   采完即判：结果在 payload.canary，退出码 0 通过 / 3 口径违规 / 4 取数失败（皆可出报，加告警）
```

四条约定：

- **不再产出 `raw_*.json`**。`raw2payload.py` 降级为**历史回放工具**（复算 11-18 之前的旧 raw 时才用），
  日常流水线不碰它。
- **盘前 09:00 的 `payload.breadth.status == "pre"` 是正常状态**（只取家数、不取涨跌，
  盘前涨跌天然为 0），不要在报告里当故障写。
- 坏数据一律进 `payload.missing`（附 `reason` / `fallback`），按它降级；**不猜、不静默、不拿旧文件顶替**。
- 需要板块/广度/资讯以外的扩展就改 `collect.py` 本身，不要在外面再套一层采集脚本——
  加一层就多一个漂移点。

`canary.py --input` 仍然保留，用于校验**别人拼好的 payload**（历史 raw 回放、外部数据源）。
此时 U01/U03 走「payload 优先」：payload 里有 `sectors.hy` 就判它，有 `meta.listed` /
`breadth.listed` 就判它；没有才联网取数。这样校验的是**产线真会写进报告的那个数**。

回放历史 raw 时仍需注意：raw 结构每天变，适配器必须同时吃三种形态
（`{"raw": "文本块"}`、`{代码: {price, pct, amount, ts}}`、空 `tencent_qt`）；
时段按 raw 采集时刻推断（`_slot_from_raw()`），不按墙钟，否则盘前 raw 补跑会误报 U04。

### 阈值校准：分位软带 + 硬兜底（v0.6 起）

写死的常数不会随行情变。v0.6 起把每期实测值追加进 `runtime/canary_history.jsonl`
（**运行时资产，`.gitignore` 已排除**），用近 60 期分位算「软带」，与写死的「硬带」两层并用：

| 层 | 来源 | 越界后果 |
|---|---|---|
| 硬带 | `CANARY_BANDS`，实测锚定的常数 | `fail` → 退出码 3，阻断交付 |
| 软带 | 近 60 期 1%–99% 分位（**≥20 期才出**） | `warn` → 退出码仍 0，报告标 🟡 请人工确认 |

**为什么软带只做 warn、不做阻断**：分位会随样本漂移，拿它当阻断线等于让历史数据决定
今天能不能出报；而硬带负责的正是「×1e4 必须拦住」这件事。所以软带的构造是
**与硬带求交集** —— 它只能收窄，永远撑不开硬带（`test_canary_history` 用测试锁着）。

```bash
python scripts/canary.py --bands     # 看当前硬带 / 软带 / 样本数
```

只收 `pass`/`warn` 的值进历史：违规那天的数本身是错的，混进分位会把基线带偏。
同一 `(date, slot, values)` 重复跑不会重复计入；写历史失败只返回 `False`，绝不影响出报。

### 验收（每次改哨兵都要重跑）

```bash
# ① 离线断言全过
python tests/run_tests.py            # 应为 159 项全 PASS，退出码 0

# ② 故障注入：把 zljlr 人为放大 1e4 倍，必须报警且退出码 3（这才是「防静默」的证据）
python - <<'PY'
import sys; sys.path.insert(0, "scripts"); import collect
o = collect.sector_funds
def bad():
    return [dict(r, zljlr=str(float(r["zljlr"]) * 10000)) for r in o()]
collect.sector_funds = bad
sys.exit(collect.main(["--no-holdings", "--out", ".tmpdata/fault.json", "--slot", "post"]))
PY
echo "exit=$?"                       # 期望 3，且输出里有 [FAIL] U01 与 457 附近的比值

# ③ 盘前不误报：同一份数据用 pre 时段跑，应输出 SKIP 而不是 FAIL
python scripts/collect.py --no-holdings --out .tmpdata/pre.json --slot pre
```

---

## 7.6 数据源健康计数器（P1-2，2026-12-17 立）

防的是**「我记得它断了」这种不可验证的叙述**。规则只写进 memory 时，连续期数靠印象报，
「连续 5 期 / 4 期」既无法复核也没人被打脸。

- 工具：`scripts/ds_health.py`（纯标准库）；落盘 `runtime/datasource_health.json`（运行时资产，`.gitignore` 已排除，各机器独立积累）。
- 接入：`collect.py` 写完 payload 后**自动调用**（轻量模式与 `--breadth-only` 不记，避免把未采集的域误记成故障；任何异常吞掉，不影响出报与退出码）。
- 14 个域：指数 / 日K均线 / 外盘 / 商品 / 申万一级资金 / 概念资金 / 涨跌家数源 / 广度首选源(东财 clist) / 资讯流 / 持仓行情 / 两融 / 成交额 / 市场广度 / 权重股贡献点数。
- 三态：`ok` / `fail`（应当拿到却没拿到，missing 里登记的也算）/ `skip`（按设计本来就没有，如盘前广度为 `pre`；轻量模式未采的域）。**skip 不打断连败计数**，也不计入故障。
- 阈值写死，不猜：`fail_streak == 1` 噪声 → `>= 3` 该上降级预案 → `>= 10` 登记长期不可用/改道。
- 取用：`python scripts/ds_health.py report --md` 的输出可直接进第 7 节「数据源披露」；
  `record` 同一天重复跑是**幂等**的（覆盖当日条目，历史按日期排序重算连败，不会把 3 打成 4）。

## 7.7 动手前闸门（P1-3 / O01，2026-12-17 立）

O01 的教训：Windows Git Bash 下 `bash -c` / `python -c` / heredoc 写含反引号或 `$` 的长中文文本会炸成
`unexpected EOF while looking for matching`；破坏性命令必须先说明再执行。**这条规则只写在 memory 里时已复发多次，
提示级措施失效 → 升为脚本闸门。**

- 工具：`tools/guard.py`；`--cmd "…"`（可重复）/ `--file plan.txt`（逐行）/ `--stdin` / `--self-test`。
- 退出码：**0 通过 / 1 被拦 / 2 参数错误**。被拦即改写后再执行，不得绕过。
- 规则：G01 `python -c` 含反引号或 `$` · G02 heredoc 含反引号或 `$(` · G03 `rm -rf` 指向个人目录/主目录/盘根 ·
  G04 `git push --force` / `reset --hard` / `clean -f` · G05 `curl|wget … | sh|bash` · G06 `chmod 777` / `chown -R` 到根或主目录。
- 回归：`tests/test_guard_and_health.py`（guard 10 项 + health 12 项，含「连续 3 期出预案 / 连续 10 期出改道 / 同日幂等」）。
- **边界**：闸门检查的是「即将执行的命令字符串」，管不住直接调工具的动作。破坏性外部操作仍按 O01 走人工确认。

## 7.8 权重股贡献点数（P2-2 / weight_contrib_points，2026-12-17 立）

`regime_inputs.weight_contrib_points` = **前 10 大市值个股贡献的点数**（有符号）。
regime.py 用它除以 `index_change_points`（取 abs）得到 `w_contrib`，≥50% 判护盘（双轨市）。

- 公式：`逐只贡献 = 上证昨收 × (个股总市值 / 上证总市值) × 个股涨跌幅%`；合计进位到 2 位小数。
  上证综指本身是总市值加权 → 分子分母同口径（不用流通市值）。
- 取数三步（任一失败 → 登记 `regime:weight_contrib_points` 进 missing，regime 自动降级，**不猜数**）：
  1. **前 10 大市值**：新浪 `Market_Center.getHQNodeData?sort=mktcap&asc=0&node=sh_a`（`mktcap` 单位**万元**）。
     不用东财 clist 排市值：push2 的 clist 路径级限流（docs/datasources §12），2026-12-17 实测 4 个镜像全断。
  2. **上证总市值**：东财 `stock/get?secid=1.000001` 的 `f116`（元）→ 腾讯 qt 指数 `f[45]`（亿元）兜底；
     两者单位不同，兜底路径 `× 1e8` 后才入同一公式（`weight_contrib_detail.cap_source` 留痕主/备源）。
  3. 纯函数 `calc_weight_contrib(top, cap_total_yuan, prev_close)`（可单测）。
- 明细：`regime_inputs.weight_contrib_detail = {top_n, cap_source, top_cap_yi, total_cap_yi,
  index_prev_close, items[{code,name,cap_yi,pct,weight_pct,contrib}]}`；derived 写 `weight_contrib_ref`
  （「前10大市值合计 X 亿 / 上证总市值 Y 亿（占比 Z%）；贡献 ±N 点」）可直接进第 7 节。
- 时段：新浪 `changepercent` 盘前 = 上一交易日涨跌、盘中/盘后 = 当日实盘，与 indices 快照同段，不跨日拼接。
- 哨兵 **U09**：`|weight_contrib_points|` 不得超指数点位 6%；前 10 市值占比须在 (5%, 70%)；
  无值 → skip（不计为通过）。抓的是「万元/元」「亿元/元」万倍级换算错（与 U08 同类）。
- 回归：`tests/test_weight_contrib.py`（纯函数 7 项 + 取数桩 13 项 + U09 5 项）。

---

## 8. 运行方式

```bash
# 1) 采集（产出单份 JSON，date-agnostic）；末尾自动跑口径哨兵
python scripts/collect.py --date 2026-01-15 --holdings holdings.json --watchlist watchlist.json \
       --out .tmpdata/daily_20260115.json
#    退出码：0 通过 / 3 口径违规（阻断交付）/ 4 哨兵取数失败（红字但出报）
#    --no-canary 跳过哨兵；--slot pre|intra|post 强制时段（默认按本地时间推断）
#    --no-sectors / --no-breadth / --no-news 单独关模块（离线或限流时用）
#    --news-limit 40 资讯条数上限；耗时参考：全套 25–65 秒（gn 17 页 + 广度 59 页；
#      广度走新浪降级时最慢。指数均线已并发预取，collect_indices 实测 0.6 秒）

# 1b) 盘中轻量模式：只采指数 + 涨跌家数（约 10–50 秒），供午间/收盘链路补广度
python scripts/collect.py --breadth-only --slot intra --out .tmpdata/breadth_20260115.json
#    为什么连指数一起采：U01（板块资金÷两市成交额）必须有成交额作分母，
#    只采广度的话 U01 只能 SKIP，这次校验就白跑。板块/资讯/持仓/外盘/商品按设计跳过，
#    跳过的项会写进 missing（不静默），meta.light=true 标记来源。

# 2) 双轨判别（读上一步 JSON，只输出 regime）
python scripts/regime.py --input .tmpdata/daily_20260115.json

# 3) 渲染（数据层）；判断层由模型补写
python scripts/generate_report.py --input .tmpdata/daily_20260115.json \
       --ledger ledger.json --holdings holdings.json --out daily-review/AI与金融日报_20260115.md

# 4) 判据计分 → 降级 → 回写种子 → 出闸门
#    时序硬要求：必须在「第 5 节的当日判定已写完」之后跑，不能先计分再写判定
#    首次运行先初始化：cp references/ledger.seed.json ledger.json
python scripts/ledger.py score  --ledger ledger.json --id J01 --result miss --note "判定理由"
python scripts/ledger.py demote --ledger ledger.json
python scripts/ledger.py sync   --ledger ledger.json --seed references/ledger.seed.json --source "第 N 期 / YYYY-MM-DD"
python scripts/ledger.py check  --ledger ledger.json --seed references/ledger.seed.json
#    退出码 1 = 本期漏计分 / 有 pending_demote / seed 落后 → 第 5 节不得交付
#    通过后：python scripts/ledger.py report --ledger ledger.json 原文贴进第 5 节

# 5) 交付前质检（退出码 1 = 不通过，禁止交付）
python scripts/generate_report.py --check daily-review/AI与金融日报_20260115.md

# 联调下游而无需联网
python scripts/collect.py --date 2026-01-15 --skeleton --out .tmpdata/skeleton.json
```

**v0.9.1 采集覆盖**：指数（12 个）/ 外盘 / 商品 / **板块行情与资金流**（hy 31 + gn 全量）/
**涨跌家数** / **资讯流** / 持仓行情与均线 / 量能环比 / **两融余额变动**（中证数据每日
xlsx，沪深北全市场口径，深交所交叉校验）/ **权重股贡献点数**（前 10 大市值 × 涨跌幅，
见 §7.8）。`UNIMPLEMENTED` 已清空，骨架 missing 为空；任一项临时取不到仍会进
第七节「本次缺失项」并让 regime 主动降级——这是设计行为，不是 bug。

**单位契约（唯一一处最容易搞错的地方）**：

| 字段 | 单位 | 谁能改 |
|---|---|---|
| `indices[].amount` | **元** | `qt_row()` 里 `×1e4` 后转换，勿再乘 |
| `sectors[].zljlr / zljlr_d5 / zljlr_d20 / turnover` | **万元** | `norm_sector_row()` 保持原样，`canary` 判 U01 时自己 `×1e4` |
| `sectors[].ltsz` | **亿元** | 原样 |

把这两组「统一」成同一个单位，就是 2026-11-04 那次报告板块资金凭空大 1e4 倍的原因。

**涨跌家数的三条纪律**：

- 只在 `intra` / `post` 采集。盘前取到的涨跌是真值 0，写进报告就是假数据，故 `status="pre"` 且只有家数。
- 落盘 `runtime/breadth/YYYYMMDD.json`（**运行时资产，`.gitignore` 已排除**）。这是当日盘中快照，
  **历史无法事后回补**——漏一天就是永久缺一天，所以要提前跑，不要事后补。
- **降级必须整体换源，不能交叉拼**：东财 `clist` 被限流时自动切新浪 `hs_a` 分页
  （`fetch_breadth_pages_sina()`，单页硬上限 100 条、约 56 页、45 秒），
  换源结果记在 `breadth.source`（`em_clist` / `sina_hs_a`），报告按它标来源。
  绝不允许「东财拿几页 + 新浪补几页」——家数与涨跌不同源时，占比的分子分母不是一批股票。

**每日广度靠谁留存（v0.7.1 起）**：

| 链路 | 时段 | 是否落盘 | 说明 |
|---|---|---|---|
| 早报 09:00（晨间任务） | `pre` | ❌ 不落盘 | 盘前无涨跌，只取家数；U01/U04 必然 SKIP |
| 午间 12:00（午间任务） | `intra` | ✅ 落盘 | 固定跑 `--breadth-only --slot intra`；**U01 首次在真实盘中生效** |
| 收盘链路 | `post` | ⬜ 未接 | 「收盘全模块日报」当前是 PAUSED，接上后同日覆盖为收盘值 |

**`partial` 是新增状态**（东财某几页抖掉、其余正常）：少 1 页 ≈ 少 100 只（1.8%），
不当故障丢弃，但必须标 `partial` 并在 `method` 写明缺失页码——否则一份「少两页」的广度
和全量日放在一起比，就是静默偏差。连续坏页超过 2 页才判定真限流并降级。

**判据覆盖检查（v0.7 起）**：

```bash
python scripts/ledger.py coverage --ledger ledger.json [--date YYYY-MM-DD] [--strict]
#   → 报「J 系多少条从未计分 / 本期是否零计分」，并把 T/U/O 结构性条目单列
#   --strict：本期零计分时退出码 1（交付前闸门用）
```

**T/U/O 没有 `history` 是设计，不是缺陷**（`ledger.json` 的 `_note` 已写明它们不参与命中率）。
真正的缺口是「J 系有 35 条从建库起一次没被引用计分」——`coverage` 就是把这件事说出来。

**持仓渲染优先级**：采集产物里的 `holdings`（实时价 + 均线）优先；只有采集缺失时才回退到
`--holdings` 文件的静态价，且表下会强制加「浮盈亏不代表市价，禁止据此下单」的警示。

`--pnl pnl.csv` 可选：传入则第 4 节末追加「本期建议累计浮盈亏」，不传则整节省略（**不输出「暂无数据」占位**）。

**时间一致性闸门（硬）：** 本地 `date` + 数据源响应头 `Date:` + 快照时间戳三者必须同属一个交易日。
不在盘前窗口内（非交易日 / 已开盘）→ **不得套盘前模板虚构盘前行情**，应改名「盘后补记」并注明口径。

---

## 9. 输出与推送

- 格式：**Markdown**（不是 HTML）。表格优先，正文精炼。
- 目标长度 **≤ 220 行**。超出即折叠：不影响当日动作的信息进「附录」。
- 完成后调用 `present_files` 推送，文件路径用绝对路径。
- 文末固定「数据采集时间区间 + 各源时间戳」一行，便于日后审计。

---

## 10. 分发到 GitHub

```bash
python tools/deploy_to_github.py --owner <owner> --repo ai-finance-daily --public
```

- 走 `api.github.com` REST（规避 `github.com:443` 上行 TLS 不稳定）。
- 内置脱敏闸门：命中黑名单（真实持仓代码 / token 形态 / `sk-` 前缀）即中止上传。
- 发布前 `--dry-run` 预览将上传的文件清单。

---

## 11. 变更记录

| 版本 | 日期 | 变更 |
|---|---|---|
| 0.9.2-draft | 2026-12-17 | **P2-2 补齐：`weight_contrib_points` 接通**（最后一个 L5 缺口）。① `collect.py` 新增 `collect_weight_contrib()` + 纯函数 `calc_weight_contrib()`：新浪 `sh_a` 按总市值取前 10（万元）+ 东财 `stock/get` f116 上证总市值（元），腾讯 qt `f[45]`（亿元）兜底；`regime_inputs` 增 `weight_contrib_detail` 明细，derived 增 `weight_contrib_ref`。② 哨兵新增 **U09**（贡献点数 ≤ 指数点位 6%；前 10 占比 ∈ (5%,70%)；无值 skip）。③ `UNIMPLEMENTED` 清空，skeleton missing 为空；SCHEMA_VERSION 0.9 → 0.9.1。④ 新增 `tests/test_weight_contrib.py`（25 项）；`run_tests.py` 两处断言更新（regime_inputs 七键 / skeleton missing 为空）。真实采集：missing 3→2（只剩盘前 breadth.pre 与北证50 K线），regime 双轨可算 |
| 0.9.1-draft | 2026-12-17 | **台账方案 P1-2 / P1-3 落地**。① 新增 `scripts/ds_health.py`（T 接口健康计数器，14 域 × ok/fail/skip，阈值 1 噪声 / 3 预案 / 10 改道，同日幂等，落 `runtime/datasource_health.json`）并**接入 `collect.py` 末尾**（轻量模式不记、异常吞掉、不影响退出码）——本期首跑：14 域 12 正常 / 1 降级（`kline:bj899050` 空返回）/ 1 跳过。② 新增 `tools/guard.py`（O01 升为脚本闸门，G01–G06 六条规则，退出码 0/1/2，带 `--self-test` 11 项）。③ 新增 `tests/test_guard_and_health.py`（guard 10 项 + health 12 项）——**只增不改**，原有 `tests/run_tests.py` 全绿未回归。④ 日期无关：两个工具都用外部 payload / 命令行输入，不写死任何一期数据。 |
| 0.1.0-draft | 2026-11-11 | 骨架立项：8 节结构 / 双轨判别式 / 三列规范 / ledger 机制 / 隐私三分类 |
| 0.2.0-draft | 2026-11-11 | 采集层 L2 落地：腾讯 qt（指数/个股/转债/日K）、新浪 hq（美股/港股/商品/A50）、东财 push2his（量能）。修复三个真问题：①持仓表误用配置静态价而非实时价 ②数据源披露只列一项 ③标题写死「盘前」在盘中运行时会撒谎（改为按快照时间自动定性）。description 收紧为「仅显式调用」。测试 69 项 |
| 0.3.0-draft | 2026-11-12 | **判据资产入库**：新增 `references/ledger.seed.json`（84 条 J44/T25/U8/O7）与 `references/judgments.md`（J 类原文 + 主题分组 + 修正链）。纠正 v0.1–v0.2 的错误切分——判据是方法论随 skill 分发，只有计分状态与持仓私有。第 6 节由「隐私三分类」改为「资产四分类」，新增判断标准与易错点。`ledger.json` 仍不入库但定位改为运行时副本。 |
| 0.4.0-draft | 2026-11-13 | **计分闭环合龙**（P0-2 收尾）。① 新增 `ledger.py sync`：runtime → seed 全量回写，含反向校验（退出码 3 拒绝误删）、note 冲突报出、幂等。② 新增 `ledger.py check`：交付出门前查「漏计分 / pending_demote / seed 落后」三件静默失败，退出码 1 阻断交付。③ **修静默缺陷**：`score --note` 原为直接覆盖 `note`，11-13 首跑把 J34/J40/J41 的修正链冲成当日备注；改为拆字段——`note` 存结构性说明（永不覆盖）、`history` 存逐次计分履历。④ seed 由 84 条补至 87 条（J45/J46/J47 入库）并带上本期 10 条计分。⑤ 5.3 补「`synced_at` 之前计分可继承但不得与本机当期混算」。 |
| 0.8.1-draft | 2026-11-24 | **量能口径错位修复 + 指数均线上线 + 缺失销账**。背景：11-24 早报 v2 勘误暴露两件事——0.7 的 `settle_price` 修完**没有一条测试**，且 payload 里「有值」与「缺失」并存。① **`_last_two_full()` 统一量能环比口径**：降级到腾讯日K时原代码把偏移写死 `[-2]/[-3]`，盘前最后一根本身就是前一交易日（11-23），于是算出 11-19→11-20 的 +21.02%，正确应为 11-20→11-23（实测 +5.11%）；东财与腾讯两条路径现在共用同一函数，避免「换个源就换个答案」。② **`miss()` 同 item 不堆行 + 新增 `unmiss()`**：降级成功后销账，降级痕迹写 `derived.degraded_notes`。③ **指数均线进 payload**：`indices[].ma5/10/20/60 + bars/last_bar`，报告不再每期自己复算 140 根 K；`settle_index()` 改为复用 `with_ma()` 已落地的 K，不重复请求。④ **并发预取 `preload_klines()`**：12 个指数 × 70 根 K 串行把采集拖到 **74.6 秒**，并发后 `collect_indices` 仅 **0.6 秒**；`--breadth-only` 轻量模式不算均线（只用 amount 做 U01 分母）。⑤ **补 U07/settle 测试 27 项**（原覆盖为 **0**）：竞价价回退、当日K已形成不回退、`k_last_close` 缺失用 `prev_close` 兜底、settle_index 不重复拉K、U07 三态、`_last_two_full` 三时段、销账、端到端降级取对数。⑥ **holdings 兼容层退役**：4 份 `holdings_compat_*.json` 归档至 `.tmpdata/_retired_compat/`，早报 prompt 锁死 `--holdings holdings.json` 为唯一真源。测试 228 → **255** 项；schema 0.7 → 0.8。 |
| 0.8.0-draft | 2026-11-24 | **资讯锚点上线 + 板块字段契约修复**。① 新增 `render_news()`：第二节顶部把已采的 40 条资讯原样列前 15（时间/标题/媒体），按时间倒序、跨日带月日、`|`→`｜` 防截断；**刻意不设「影响」列**——影响属判断层，渲染器给倾向就会被照抄。② 新增 `render_ai_anchor()`：第一节顶部按**标题关键词**捞 AI 相关（英文带词边界，避免 said/retail 命中 AI），命不中明写「本期无命中」，不硬凑。③ 两块用 `<!-- NEWS:BEGIN/END -->` 包裹，`check()` 对块内禁用词整块豁免（原文自带「不久后」不该判模型违规），判断层照旧拦——已加反向控制用例。④ **修 P0 遗留的字段契约缺口**：`collect.py` 产 `zdf`、报告读 `pct`，只有历史回放适配器做了映射，导致 11-19~11-24 四期报告 3.2 的「当日涨跌」整列为空并触发质检缺失红线；现由 `norm_sector_row()` 派生 `pct`（`0.0` 不被 falsy 吃掉），渲染器保留 `zdf` 回退以兼容旧 payload。⑤ **3.2 排序改正**：腾讯 getRank 只支持价格序，原「前 5 条」与受益板块无关 → 改为按当日主力净流入降序，并在表下注明排序口径。⑥ **盘前全零警示**：31 个板块涨跌与资金全为 0 时（09:00 采集）表头明示「未成交 ≠ 零流入，不得据此判断资金流向」。⑦ 测试 208 → 228 项（含「schema 断言跟常量走」，不再写死版本号）。 |
| 0.7.1-draft | 2026-11-24 | **广度止血：新增盘中轻量采集 + 新浪降级源**。背景核查：P0 治本后早报 11-19/20/23/24 四期均产 `payload`、`raw` 已停产；但哨兵每天只判到 `U03`+`U06`（`U01`/`U01-cov`/`U04` 因盘前无数全部 SKIP），且 `runtime/breadth/` 从 11-19 起**连续 5 个交易日无落盘**（早报是 `pre`，设计上不落）。① 新增 `--breadth-only`（`meta.light=true`）：只采指数 + 广度，板块/资讯/持仓/外盘/商品按设计跳过并写 `missing`；**指数不能省**——U01 没有成交额分母就只能 SKIP，等于校验白跑。② `fetch_breadth_pages()` 抗抖动：单页 `retries` 1→2，坏页跳过后继续、页码回传给调用方标 `partial`（新增状态），连续坏页 >2 才判真限流（第 1 页失败立刻抛，省重试时间——实测东财盘中失败时 3 页重试要耗 67 秒）。③ 新增 `fetch_breadth_pages_sina()` 降级源：东财 `clist` 限流时整体切新浪 `hs_a` 分页（硬上限 100 条/页、约 56 页、45 秒），输出转成东财 `{"f3":…}` 形状复用 `parse_breadth()`，**绝不为统计写第二套实现**；`breadth.source` 记录换源，报告按它标来源（修「降级后仍标东财 clist」的静默误导）。④ 午间自动化任务 prompt 加固定采集段：`--breadth-only --slot intra`，广度自此每天留存，U01 首次在真实盘中生效。⑤ 实测 11-24 10:05：东财失败 → 新浪拿到涨 4560 / 跌 860 / 平 160（有效 5580，涨占比 81.7%）并落盘 `20261124.json`；U01=0.034237、U01-cov=1.00034、U04 pass，仅 U06 因轻量模式无板块名 SKIP。⑥ 测试 192 → 204 项。 |
| 0.7.0-draft | 2026-11-18 | **采集治本（P0）+ 累积补齐（P3）**。① `collect.py` 补齐 `sectors`（腾讯 getRank hy 31 + gn 全量分页，**zljlr/turnover 保持万元**）、`breadth`（东财 clist 全 A 逐页，盘前只取家数、盘中/盘后落 `runtime/breadth/YYYYMMDD.json`）、`news`（东财 7×24，按标题指纹去重）三项，`UNIMPLEMENTED` 由 5 项降到 2 项（仅剩 L5 的权重贡献与两融变动）。② 指数由 7 个扩到 12 个（补上证50/中证500/中证1000/中证全指/中证红利/北证50），schema 0.5 → 0.6，`meta.listed` 供 U03 直接判 payload。③ 新增 `--no-sectors/--no-breadth/--no-news/--news-limit`；采集一次约 20 秒。④ **生产线从此只跑 `collect.py`**，不再现写采集脚本、不再产 `raw_*.json`；`raw2payload.py` 降级为历史回放工具，自动化 prompt 的采集段与门禁段同步改写。⑤ **P3-2 改判**：核查确认 T/U/O 不参与命中率（`ledger.json._note` 原文），「75 条缺 history」不是缺陷；真缺口是 J 系 35 条从未计分 → 新增 `ledger.py coverage`（`--strict` 零计分退 1），报告第 5 节引用它自曝覆盖。⑥ 实测：真实采一次 21.6 秒产出 12 指数/31 行业/807 概念/40 资讯/breadth ok(涨 1318 跌 4133)，U01=0.0296 与历史实测 0.029636 吻合（证明单位未被改坏），哨兵 5/5 通过。⑦ 测试 159 → 192 项。 |
| 0.6.0-draft | 2026-11-18 | **阈值校准 + 门禁上线（P1+P2）**。① 新增实测值累积 `runtime/canary_history.jsonl`（gitignore），每期追加 `{date,slot,values,violations}`，只收 pass/warn 的值。② 新增分位软带 `adaptive_band()`：近 60 期 1%–99% 分位，≥20 期才生效，**与硬带求交集（只收窄、绝不撑开）**；越界记 `warn` 而非 `fail`，退出码仍 0。③ `canary()` 新增 `warns` / `recorded` 字段，schema 0.4 → 0.5；`collect.py`/`canary.py`/`raw2payload.py` 三处入口接线，新增 `--no-record`，`canary.py --bands` 查看阈值现状。④ 报告第七节新增 🟡 态（偏离区间），与 🔴 违规、🟠 未判定分开，不滥用「结论不得采纳」。⑤ 生产线适配器兼容三种 raw 形态（文本块 / 已解析字典 / 空），并把时段改为**按 raw 采集时刻**推断（修「盘前 raw 补跑被判 intra → 误报 U04」）。⑥ 自动化 prompt 加 5 行口径门禁（退出码 0 不写任何话、3/4 加告警、脚本报错注明未运行）。⑦ 测试 136 → 159 项。 |
| 0.5.3-draft | 2026-11-17 | **U06 板块名可读性**。① 新增断言 U06：`sectors.*[].name` 含 U+FFFD/「锟」或可被 `gbk→utf8` 还原成真汉字即判乱码（抓「UTF-8 被按 GBK 解码」，2026-11-16 生产线 31 条全中招）。② 新增 U06-fix：产线适配器自报 `meta.sector_name_repaired > 0` 即报警——**静默修复会把采集器编码错误藏起来**，那正是哨兵要防的事。③ 修正 `raw2payload._fix_mojibake()` 的假阳性：`煤炭` 的 GBK 字节凑巧是合法 UTF-8，旧实现会把它「还原」成 `ú̿`（把好名字弄坏），现要求还原结果含 ≥2 个汉字。④ 报告渲染：只有名称类违规时横幅改措辞（「板块名乱码」而非「结论不得采纳」），避免真正的量级告警贬值。⑤ 实测 5 天 raw：11-12/13/17 全 PASS，11-16 判 12/31 不可读（U+FFFD 不可逆）+ 19 条已还原 → 退出码 3。⑥ 测试 120 → 136 项；`collect.py` 主路径不受影响（sectors 空 → U06 输出 SKIP）。 |
| 0.5.2-draft | 2026-11-17 | **生产线接入（A 方案）**。① `canary()` 的 U01/U03 改为 **payload 优先**：payload 自带 `sectors.hy` / `meta.listed` 就判它，没有才联网；`fetch=False` 只在**真的没数据**时记 error（此前一律 error，导致 `--no-fetch` 路径直接走不通）。② 明细里标注数据来源（payload / 现场取数），避免「判的是哪份数」说不清。③ 生产线适配器 `raw2payload.py` 落在自动化目录（自动化目录 `scripts/`），复用 `qt_row` / `_parse_sina_quote` 组装 schema，**不在 skill 内耦 raw 结构**。④ 实测：生产线 11-16 的 raw 组装后 U01=0.0523、U01-cov=0.9941、U03=5573 全 PASS，退出码 0；同一份 raw 把 zljlr×10000 → U01 报警（523.2）退出码 3。⑤ 测试 115 → 120 项。 |
| 0.5.1-draft | 2026-11-17 | **哨兵补漏（P0）**。① `_date_of()` 支持 `YYYY/MM/DD` 斜杠格式——新浪港股时间戳是斜杠，v0.5.0 漏解析导致 3 只港股在「外盘停更」检查里被**静默跳过**（当日 e2e 显示「外盘最新 2026-11-14」其实是漏了港股当日 15:37）。② 商品 `quote_ts` 补上 `f[12]` 日期（此前只取 `f[6]` 时间，日期被 parser 丢掉），schema 0.3 → 0.4。③ 新增 `scripts/canary.py` 独立入口 + `--write-back`，让**不走 `collect.py` 的流水线**也能在出报前过一次哨兵。④ 更正两处上一版写错的表述：SKILL §7.5「商品无日期」实为 parser 丢字段；`docs §12`「东财整体不可用」实为**路径级间歇限流**（实测 ulist.np / push2ex / 首页 / datacenter-web 均正常，仅 clist 与 push2his-kline 被 reset，且同日 09:16 尚可、14:03 起挂）。⑤ 测试 98 → 115 项。 |
| 0.5.0-draft | 2026-11-16 | **口径哨兵（P1-1）**。① `collect.py` 新增 `canary()` + `sina_listed()` + `sector_funds()` + `_date_of()`，结果写入 `payload["canary"]`，schema 升 0.3。② 四条断言 U01/U01-cov/U03/U04，区间全部实测锚定（U01 0.0457、U01-cov 0.9995、U03 5578）。③ **时段分级**：`--slot` / 自动推断，盘前 U01·U04 输出 SKIP 而非 PASS（否则天天假报警）。④ **退出码分层**：3 = 口径违规，4 = 哨兵取数失败（红字但出报），`--no-canary` 逃生门；JSON 一律先落盘再判码。⑤ 报告第七节顶部新增「口径告警」区，SKIP 与取数失败显式列出。⑥ **砍掉做不成的断言**：原 U04「三源时间戳一致」实测无法断言（商品时间戳无日期、外盘本就隔夜），改为「指数快照当日 + 涨跌非全 0 + 外盘未停更」。⑦ 新增 §7.5，测试 80 → 98 项。**未动 ledger 任何机制。** |
