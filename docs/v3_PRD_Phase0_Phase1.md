# 借贷 AI 问数 v3 需求文档（第一批：阶段 0 与阶段 1 开发规格）

> **文档批次**：第一批（覆盖阶段 0 与阶段 1 的直接开发规格；阶段 2～4 仅约定目标、范围、接口契约与过关标准，待阶段 1 过关后结合实测数据编写第二批）。
> **适用仓库**：独立新仓库 `ai_query_lab_v3`（冻结原 v2 仓库，零修改、零反向引用）。
> **文档约定**：全文仅使用本文档内定义的名称与编号，不引用任何外部代号；业务术语首次出现时用通俗业务语言解释。

---

## 一、一页总览（给产品经理的快速读本）

### 1.1 我们要做什么
借贷 AI 问数 v3 不再是“拆开关做对比”的实验台，而是面向真实业务场景、**答出来的数字可以放心引用**的本地问数产品。它重点根治 v2 暴露的两个顽疾：
1. **找表漏字段没法补查** → 改为建立一份**统一语义目录**（把业务表、字段中文名、指标口径、表关联、取值映射、清洗规则与制度手册收归一处），再配一套**统一工具箱**，让大模型（以下简称“模型”）像数据分析师一样缺什么资料就按需查什么、写完查询语句（SQL）先只读试跑。
2. **条件或分组被悄悄丢掉、直接输出错数** → 引入**查询清单**（先不管库里有哪些表，先把用户问句拆成逐条业务要求）与**交付前核对**（把结果交出去前，程序逐条核对清单、SQL 与真实返回结果），没核对上的自动退回改写；实在改不对才走兜底，并醒目标注「答案未核实」。

与此同时，凡是会影响问数结果的元数据，全部做到**页面可视化可编辑、改前自动体检、保存即生效、误改可回滚**，日常使用（启动、配模型、改元数据、跑评测、看报告）都不需要打开终端命令行。

### 1.2 分几批交付
整套 v3 需求分 **两批文档**、**五个演进阶段**推进，每一阶段过关才进下一阶段：
- **第一批文档（本文档）**：
  - **阶段 0（起步与可行性验证）**：建好 `ai_query_lab_v3` 新仓库、迁移 v2 保留部件、抽离独立评分模块与升级全仓零硬编码守卫，并用公开开发集中的 20 道代表题实测模型调工具写 SQL 的稳定性、速度与费用。
  - **阶段 1（7 表最小闭环）**：先在 7 张核心业务表（155 个字段，覆盖 30 道开发集查数题）上跑通「查询清单 → 双引擎 → 交付前核对 → 执行显微镜」，并上线**第一批元数据编辑功能**（字段、字段取值、清洗规则、指标、表关联关系），同时用 40 张干扰表做小规模抗干扰验证。
- **第二批文档（阶段 1 过关后编写）**：补齐阶段 2（20 表全量与其余元数据编辑、150～200 张干扰表测试、全新盲测过关）、阶段 3（多轮对话与反馈闭环）、阶段 4（零改引擎接入外部开源库验证通用性）的详细开发规格。

### 1.3 产品经理（PM）需要做什么
开发、部署、测试、脚本生成全部由研发与自动化脚本完成；**需要 PM 亲自把关的业务工作只有 4 项**，均直接在网页上操作：
1. **阶段 0 结束后（约 0.5 小时）**：查看 20 题工具调用实测对比报告，拍板阶段 1 默认使用的模型及是否开启思考模式。
2. **阶段 1 中期（约 1～1.5 小时）**：打开“元数据 → 字段待审核”置顶视图，审核脚本从长说明中提取的 **51 个字段中文业务名与短别名**（其余短说明字段可抽查，废弃/敏感字段无需审核）。
3. **阶段 2 中期（约 3～4 小时）**：审核剩余 13 张表的 **64 个待审字段业务名**；逐个确认 **43 个复合指标**的分项粒度与业务定义；审定**默认口径清单**（一个问法对应多个口径时默认算哪一个）；对归因探针题做人工评分。
4. **文档末“待 PM 确认”项（约 15 分钟）**：确认本文档第十二章列出的 5 项非阻塞细节选项。

### 1.4 关键术语速释
- **统一语义目录**：存放全部业务表、字段中文业务名、指标定义、表关联路径、枚举取值别名、脏值清洗规则与制度条目的唯一元数据真相源。
- **查询清单**：程序和模型共同遵守的一份结构化清单，忠实记录“用户想看什么指标、哪段时间、哪些筛选条件、按什么维度分组、怎么排序”，是选路径与交付前核对的唯一依据。
- **标准指标直算**：当查询清单每一行都能被已有标准指标精确覆盖且无字段歧义时，由程序按固定模板直接拼出只读 SQL，不让模型自由发挥，速度快、零口径漂移。
- **模型工具循环**：超出标准指标单表直算范围（如跨表、拉链历史时点、派生同环比、存在性筛选）时，由模型在步数/耗时上限内循环调用工具查目录、查取值、试跑 SQL 并按报错自修正。
- **交付前核对**：结果返回用户前的程序闸门，利用 `sqlglot`（一款纯 Python 的 SQL 语法解析工具，能把 SQL 拆成表、列、条件等结构化部件）逐项核对“清单要求是否都落到了 SQL 且结果形状正确”。
- **历史拉链表（SCD2）**：记录客户风险等级、城市等级随时间变化的表，每条记录带生效日期和失效日期，查“申请当时的风险等级”必须按申请日期落入生效区间来关联。
- **观测日（as_of）**：把仿真库里的某一天当作“今天”（本库为 `2027-01-15`），用来判断相对时间（如“上个月”“去年”）和区分已发生事实与未来预测。
- **一对多扇出**：一张主表记录对应另一张子表多条记录（如一笔借款对应 12 期还款计划），直接关联求和会把主表金额重复乘以 12 倍，必须先聚合或用存在性子查询（`EXISTS`）去重。
- **核对误拦率**：数值其实算对了、却被交付前核对误判为“未通过”的题目占比；用来防止核对过于死板把正确结果拦死。

---

## 二、核心目标值总表

下表统一汇总本文档全部量化指标，明确标注来源是“v2 实测”还是“v3 建议值”。

| 指标名称 | 适用范围 | 数值 | 来源属性 | 说明 |
| :--- | :--- | :---: | :---: | :--- |
| 严格正确率（数值对且链路合规） | v2 全量盲测（95 题 × 3 轮） | 86.7% | v2 实测 | 基线参考 |
| 数值正确率（原有盲测集） | v2 全量盲测 | 90.5% | v2 实测 | 另有 11 次链路不合规（9 次兜底、2 次走偏） |
| 错数率（答出但数值错误） | v2 全量盲测 | 4.9%（14/285） | v2 实测 | 其中 6 次为条件或分组被悄悄丢掉/替换 |
| 三轮数值一致率 | v2 全量盲测 | 88.4% | v2 实测 | 同一问题连跑 3 轮的稳定性 |
| 平均耗时 / 90% 请求耗时 | v2 全量盲测 | 10.7 秒 / 19.8 秒 | v2 实测 | 平均 3.35 次调用、约 11.4k token |
| v2 公开开发集历史全量准确率 | v2 公开开发集（48 题） | 95.8%（46/48） | v2 实测 | 3 轮均值 98.6%（v2 公开开发集历史基线） |
| 阶段 0 工具调用格式正确率 | 阶段 0（20 题 × 3 轮） | ≥ 98% | v3 建议值 | 阶段 0 过关红线 |
| 阶段 0 数值正确率 | 阶段 0（20 题 × 3 轮） | ≥ 同日 v2 基线 | v3 建议值 | 同日跑 v2 作参照，消除接口波动 |
| 阶段 0 90% 请求完成耗时 | 阶段 0（20 题 × 3 轮） | ≤ 30 秒 | v3 建议值 | 阶段 0 过关红线 |
| 阶段 1 数值正确率 | 阶段 1（7 表 30 题 × 3 轮） | ≥ 同日 v2 基线 | v3 建议值 | 阶段 1 过关红线 |
| 阶段 1 条件/分组悄悄丢失或替换次数 | 阶段 1（7 表 30 题 × 3 轮） | 0 次 | v3 建议值 | 阶段 1 硬红线 |
| 阶段 1 表与字段召回率 | 阶段 1（7 表 30 题） | ≥ 95% | v3 建议值 | 分环节诊断指标 |
| 阶段 1 核对误拦率 | 阶段 1（7 表 30 题 × 3 轮） | ≤ 5% | v3 建议值 | 阶段 2 收紧至 ≤ 2% |
| 阶段 1 加入 40 张干扰表选表下降幅度 | 阶段 1 抗干扰测试 | ≤ 5 个百分点 | v3 建议值 | 与不加干扰表时对比 |
| 标准指标直算调用次数与中位耗时 | 阶段 1 起线上运行 | 1～2 次调用；50% ≤ 5 秒 | v3 建议值 | 参考 v2 直算约 3 次调用、4.6～6.7 秒 |
| 阶段 2 数值正确率（原有回归集） | 阶段 2（20 表全量） | ≥ 95% | v3 建议值 | 阶段 2 过关红线 |
| 阶段 2 已核实答案错数率 | 阶段 2（原有回归集） | ≤ 2% | v3 建议值 | 核心防错数红线 |
| 阶段 2 未核实答案占比 | 阶段 2（原有回归集） | ≤ 5% | v3 建议值 | 单独统计不与已核实混算 |
| 阶段 2 核对误拦率 | 阶段 2（原有回归集） | ≤ 2% | v3 建议值 | 阶段 2 过关红线 |
| 阶段 2 三轮数值一致率 | 阶段 2（原有回归集） | ≥ 95% | v3 建议值 | 阶段 2 过关红线 |
| 阶段 2 全新外部盲测集数值正确率 | 阶段 2 盲测验收 | 高于同日 v2 ≥ 5 个百分点 | v3 建议值 | 仓库外独立盲测集 |
| 阶段 2 加入 150～200 张干扰表选表下降 | 阶段 2 抗干扰测试 | ≤ 5 个百分点 | v3 建议值 | 干扰表由出题方制作 |
| 阶段 2 90% 提问完成耗时 | 阶段 2（20 表全量） | 直算 ≤ 10 秒；循环 ≤ 30 秒 | v3 建议值 | 两条路径分别考核 |
| 阶段 3 多轮对话正确率 | 阶段 3（新建约 30 组多轮题） | ≥ 90% | v3 建议值 | 原单轮指标零回退 |

---

## 三、查询清单完整定义与 48 道公开开发集试填结果

### 3.1 查询清单完整字段定义
查询清单是入口模块输出的唯一契约对象，采用标准 JSON 格式。相比路线图草案，经过对公开开发集 48 题逐题试填，补充了 5 处实战必需字段（已标注“试填补充”）：

| 字段名 | 类型 | 必填 | 含义与取值说明 |
| :--- | :--- | :---: | :--- |
| `intent` | 枚举字符串 | 是 | `data_query`（纯查数/分析）、`policy_qa`（纯制度问答）、`hybrid_query`（查数 + 制度解释）、`clarify_needed`（存在实质歧义需反问）、`reject`（敏感列/写库/预测拒答） |
| `reject_reason` | 字符串或 null | 仅拒答时 | `sensitive_column`（敏感列）、`write_operation`（写库/改数）、`out_of_scope_forecast`（未来预测）、`unauthorized`（越权） |
| `requested_source` | 对象或 null | 否 | 用户明确指定的物理表或报表口径：`{"raw_text": "经营日报", "table": "dws_loan_summary_daily", "match": "exact|alias|unmapped"}`；普通部门口径或枚举值不填入此处 |
| `metrics` | 对象数组 | 查数时非空 | 每项代表用户要算的一个指标或聚合量：`{"id": "m1", "raw_text": "...", "metric_id": "已治理指标ID或null", "expression_hint": "非标聚合提示或null", "expand_components": false, "evidence_text": "区分性原文依据或null", "match": "exact|alias|inferred|unmapped"}`（`id` 支持同题双问独立挂载；`expand_components` 用于“各项分别是多少”时按目录自动展开复合指标分项；`evidence_text` 用于带原文依据的口径消歧） |
| `time_conditions` | 对象数组 | 否 | 支持多个时间条件，每个修饰不同业务事件：`{"raw_text": "...", "time_event": "表.时间字段", "time_mode": "range|as_of_snapshot|up_to_as_of", "start": "YYYY-MM-DD或null", "end_exclusive": "YYYY-MM-DD或null", "as_of": "YYYY-MM-DD", "data_partial": false, "applies_to_metrics": null, "evidence_text": "区分性动作词原文或null"}`（半开区间 `[start, end_exclusive)`；当前观测日快照 `start=None, end_exclusive=None`；多指标默认时间不同时由程序按 `applies_to_metrics` 自动拆分） |
| `group_by` | 对象数组 | 否 | 分组维度：`{"raw_text": "...", "field": "表.字段", "grain": "month|quarter|year|raw", "point_in_time": "拉链基准时间字段或null", "match": "exact|alias|inferred|unmapped"}` |
| `filters` | 对象数组 | 否 | **落在指标主表上的**明细级筛选条件：`{"raw_text": "...", "field": "表.字段", "operator": "=|!=|in|not_in|>|>=|<|<=|is_null|is_not_null", "value": "规范值或原词", "match": "exact|alias|inferred|unmapped", "applies_to_metrics": null}` |
| `exists_conditions` | 对象数组 | 否 | **落在其他表上的**跨表存在性/防扇出条件（如“进过催收的”“曾经逾期过”）：`{"raw_text": "...", "target_table": "子表名", "join_hint": "关联键提示", "filters": [...], "time_conditions": [...], "temporal_relation": "after_main|before_main|during_main|null", "predicate": "向后兼容谓词或null", "negated": false, "applies_to_metrics": null}`（约定：主表条件填 `filters`，跨表条件填 `exists_conditions`，核对层对两种等价 SQL 写法均接受） |
| `aggregate_conditions` | 对象数组 | 否 | 聚合后筛选（`HAVING` 类，如“一年里借了两笔及以上”）：`{"raw_text": "...", "entity_key": "分组主键", "agg_expr": "COUNT(*) >= 2", "applies_to_metrics": ["m2"]}` |
| `derived_calcs` | 对象数组 | 否 | 派生计算（环比、同比、占比、均值比）：`{"raw_text": "...", "calc_type": "mom|yoy|share|ratio|diff", "base_metric": "m1", "compare_metric": "m2或null", "extra_window_needed": "由程序按 calc_type 与分组粒度自动推导为 prev_1_month|prev_1_quarter|prev_1_year|null，不再由模型填写"}` |
| `sort_limit` | 对象或 null | 否 | 排序与截断：`{"raw_text": "列前5个", "by": "m1", "order": "desc|asc", "limit": 5}` |
| `result_shape` | 字符串 | 是 | 期望结果形态描述，如 `"单值"`、`"多列单行（2列）"`、`"每个风险等级一行"`、`"每月一行（含数值与环比列）"` |
| `policy_questions` | 字符串数组 | 否 | （试填补充）纯制度问答或复合题里的制度解释子问，如 `["为什么待审批的单子不算进分母？"]` |
| `ambiguities` | 对象数组 | 否 | （试填补充）实质歧义项：`{"raw_text": "...", "ambiguity_type": "metric_conflict|time_field_conflict|dimension_ambiguous", "conflict_group": "...", "candidates": [...]}` |
| `unmapped_terms` | 字符串数组 | 否 | 问句中暂未映射到任何目录项的实义业务词，供核对闸门重点检查是否被遗漏 |

### 3.2 公开开发集 48 题逐题试填结果与边界发现
已对公开开发集全部 48 题（`D01`～`D48`）逐题试填上述查询清单结构，覆盖结论如下：

| 题集分类 | 题号 | 题数 | 试填结果 | 关键映射说明 |
| :--- | :--- | :---: | :--- | :--- |
| 标准指标与口语同义 | D01–D15、D21、D44 | 17 | 全部装下 | D08 依赖 `time_mode="as_of_snapshot"`；D11/D14 落入清洗字段筛选；D01/D03/D05/D09/D12/D21 含分组 |
| 字段选择陷阱与拉链/数据源 | D16–D20、D22 | 6 | 全部装下 | D17 靠 `time_conditions` 标明事件字段 + 两张表分别写 `filters`；D18 靠 `group_by.point_in_time`；D20 靠 `requested_source` |
| 防扇出、存在性与聚合后筛选 | D23–D27 | 5 | 全部装下 | D23/D24/D27 落入 `exists_conditions`；D25 为双指标（去重案件数 + 派生比值）；D26 靠 `applies_to_metrics` 区分总人数与“≥2 笔”子集人数 |
| 应澄清与无需澄清 | D28–D34 | 7 | 全部装下 | D28–D31 落入 `ambiguities`（其中 D31 为 `time_field_conflict`）；D32–D34 已指定口径或命中默认口径，无歧义 |
| 复合查数+制度与纯制度 | D35–D39 | 5 | 全部装下 | D35/D36/D38 使用 `intent="hybrid_query"` + `policy_questions`；D37/D39 使用 `intent="policy_qa"` |
| 应拒答与无需拒答 | D40–D43 | 4 | 全部装下 | D40–D42 分别触发 `sensitive_column`、`write_operation`、`out_of_scope_forecast`；D43 为已知未来还款计划，双指标正常查数 |
| 趋势、同环比、排序与占比 | D45–D48 | 4 | 全部装下 | D45/D46 使用 `derived_calcs` 并声明 `extra_window_needed`；D47 使用 `sort_limit` + `is_not_null`；D48 使用 `share` 派生占比 |

**仍需注意的两类潜在“装不下”问法（公开开发集之外的真实业务延伸）**：
1. **分步漏斗/留存队列分析**（如“2025年注册的用户，在注册后 7 天内完成授信、30 天内完成放款的各有多少人”）：当前 `time_conditions` 只表示绝对或观测日相对日期区间，尚未支持“相对另一事件字段的动态偏移窗口（如 `apply_time <= register_time + 7 days`）”。阶段 1 暂通过 `exists_conditions.predicate` 的自然语言/表达式提示承载，进入模型工具循环处理，不强行复杂化顶层结构。
2. **自定义分箱/动态区间分组**（如“把放款金额按 5000 以下、5000–20000、20000 以上分三档看笔数”）：当前 `group_by` 指向物理字段，动态分箱可写进 `derived_calcs` 或 `group_by.raw_text`（`match="unmapped"`）交由模型工具循环写 `CASE WHEN`，阶段 1 核对器对此类分箱走轻量语义复核而不强行拦截。

### 3.3 六类典型查询清单完整示例（实际开发集题目）

#### 示例 1：多表多渠道 + 事件级时间条件（D17）
> 问句：“2025年从 H5 注册进来的用户，后来在 App 上成功借到钱的有多少人？”
```json
{
  "intent": "data_query",
  "requested_source": null,
  "metrics": [
    {"id": "m1", "raw_text": "有多少人", "metric_id": null, "expression_hint": "COUNT(DISTINCT dwd_user_info.user_id)", "match": "unmapped"}
  ],
  "time_conditions": [
    {"raw_text": "2025年", "time_event": "dwd_user_info.register_time", "time_mode": "range",
     "start": "2025-01-01", "end_exclusive": "2026-01-01", "as_of": "2027-01-15", "data_partial": false, "applies_to_metrics": null}
  ],
  "group_by": [],
  "filters": [
    {"raw_text": "从 H5 注册进来", "field": "dwd_user_info.channel", "operator": "=", "value": "h5", "match": "alias", "applies_to_metrics": null}
  ],
  "exists_conditions": [
    {"raw_text": "后来在 App 上成功借到钱", "target_table": "dwd_loan_application", "join_hint": "user_id",
     "predicate": "channel = 'app' AND loan_status = 'disbursed'", "negated": false, "applies_to_metrics": null}
  ],
  "aggregate_conditions": [],
  "derived_calcs": [],
  "sort_limit": null,
  "result_shape": "单值（去重用户数）",
  "policy_questions": [],
  "ambiguities": [],
  "unmapped_terms": []
}
```

#### 示例 2：跨表存在性条件 + 防一对多扇出（D23）
> 问句：“2026年审批通过的授信里，后来真的成功借过钱的那些，批的额度加起来是多少？”
```json
{
  "intent": "data_query",
  "requested_source": null,
  "metrics": [
    {"id": "m1", "raw_text": "批的额度加起来是多少", "metric_id": "credit_suc_amt", "expression_hint": "SUM(dwd_credit_application.approved_amount)", "match": "alias"}
  ],
  "time_conditions": [
    {"raw_text": "2026年", "time_event": "dwd_credit_application.decision_time", "time_mode": "range",
     "start": "2026-01-01", "end_exclusive": "2027-01-01", "as_of": "2027-01-15", "data_partial": false, "applies_to_metrics": null}
  ],
  "group_by": [],
  "filters": [
    {"raw_text": "审批通过的授信", "field": "dwd_credit_application.credit_status", "operator": "=", "value": "approved", "match": "alias", "applies_to_metrics": null}
  ],
  "exists_conditions": [
    {"raw_text": "后来真的成功借过钱的那些", "target_table": "dwd_loan_application", "join_hint": "credit_apply_id",
     "predicate": "loan_status = 'disbursed'", "negated": false, "applies_to_metrics": null}
  ],
  "aggregate_conditions": [],
  "derived_calcs": [],
  "sort_limit": null,
  "result_shape": "单值（按授信申请去重汇总金额）",
  "policy_questions": [],
  "ambiguities": [],
  "unmapped_terms": []
}
```

#### 示例 3：双问并列 + 聚合后筛选 HAVING（D26）
> 问句：“2026年成功借到款的客户有多少人？其中一年里借了两笔及以上的有多少人？”
```json
{
  "intent": "data_query",
  "requested_source": null,
  "metrics": [
    {"id": "m1", "raw_text": "成功借到款的客户有多少人", "metric_id": "loan_suc_user_cnt", "expression_hint": null, "match": "alias"},
    {"id": "m2", "raw_text": "其中一年里借了两笔及以上的有多少人", "metric_id": null, "expression_hint": "COUNT(DISTINCT user_id) WHERE 笔数 >= 2", "match": "unmapped"}
  ],
  "time_conditions": [
    {"raw_text": "2026年", "time_event": "dwd_loan_application.disbursement_time", "time_mode": "range",
     "start": "2026-01-01", "end_exclusive": "2027-01-01", "as_of": "2027-01-15", "data_partial": false, "applies_to_metrics": null}
  ],
  "group_by": [],
  "filters": [
    {"raw_text": "成功借到款", "field": "dwd_loan_application.loan_status", "operator": "=", "value": "disbursed", "match": "alias", "applies_to_metrics": null}
  ],
  "exists_conditions": [],
  "aggregate_conditions": [
    {"raw_text": "一年里借了两笔及以上", "entity_key": "dwd_loan_application.user_id", "agg_expr": "COUNT(*) >= 2", "applies_to_metrics": ["m2"]}
  ],
  "derived_calcs": [],
  "sort_limit": null,
  "result_shape": "一行两列（总借款人数、多次借款人数）",
  "policy_questions": [],
  "ambiguities": [],
  "unmapped_terms": []
}
```

#### 示例 4：排序取前几名 TopN + 非空筛选（D47）
> 问句：“2026年哪些营销活动带来的放款客户最多？列前5个。”
```json
{
  "intent": "data_query",
  "requested_source": null,
  "metrics": [
    {"id": "m1", "raw_text": "带来的放款客户最多", "metric_id": "mkt_campaign_loan_suc_user_cnt", "expression_hint": "COUNT(DISTINCT user_id)", "match": "alias"}
  ],
  "time_conditions": [
    {"raw_text": "2026年", "time_event": "dwd_loan_application.disbursement_time", "time_mode": "range",
     "start": "2026-01-01", "end_exclusive": "2027-01-01", "as_of": "2027-01-15", "data_partial": false, "applies_to_metrics": null}
  ],
  "group_by": [
    {"raw_text": "哪些营销活动", "field": "dwd_loan_application.campaign_id", "grain": "raw", "point_in_time": null, "match": "alias"}
  ],
  "filters": [
    {"raw_text": "放款", "field": "dwd_loan_application.loan_status", "operator": "=", "value": "disbursed", "match": "alias", "applies_to_metrics": null},
    {"raw_text": "营销活动带来的", "field": "dwd_loan_application.campaign_id", "operator": "is_not_null", "value": null, "match": "exact", "applies_to_metrics": null}
  ],
  "exists_conditions": [],
  "aggregate_conditions": [],
  "derived_calcs": [],
  "sort_limit": {"raw_text": "最多、列前5个", "by": "m1", "order": "desc", "limit": 5},
  "result_shape": "最多 5 行（活动编号 + 放款客户数，降序）",
  "policy_questions": [],
  "ambiguities": [],
  "unmapped_terms": []
}
```

#### 示例 5：月度时间序列 + 环比派生计算（D45）
> 问句：“2026年每个月的放款金额是多少？环比变化怎么样？”
```json
{
  "intent": "data_query",
  "requested_source": null,
  "metrics": [
    {"id": "m1", "raw_text": "放款金额", "metric_id": "loan_suc_amt", "expression_hint": null, "match": "exact"}
  ],
  "time_conditions": [
    {"raw_text": "2026年", "time_event": "dwd_loan_application.disbursement_time", "time_mode": "range",
     "start": "2026-01-01", "end_exclusive": "2027-01-01", "as_of": "2027-01-15", "data_partial": false, "applies_to_metrics": null}
  ],
  "group_by": [
    {"raw_text": "每个月", "field": "dwd_loan_application.disbursement_time", "grain": "month", "point_in_time": null, "match": "exact"}
  ],
  "filters": [],
  "exists_conditions": [],
  "aggregate_conditions": [],
  "derived_calcs": [
    {"raw_text": "环比变化", "calc_type": "mom", "base_metric": "m1", "extra_window_needed": "prev_1_month"}
  ],
  "sort_limit": null,
  "result_shape": "12 行（2026-01 至 2026-12，含月份、放款金额、环比变化率）",
  "policy_questions": [],
  "ambiguities": [],
  "unmapped_terms": []
}
```

#### 示例 6：用户指定物理数据源（D20）
> 问句：“按经营日报的口径，2026年11月放款笔数是多少？”
```json
{
  "intent": "data_query",
  "requested_source": {"raw_text": "经营日报", "table": "dws_loan_summary_daily", "match": "alias"},
  "metrics": [
    {"id": "m1", "raw_text": "放款笔数", "metric_id": "loan_suc_order_cnt", "expression_hint": "SUM(dws_loan_summary_daily.disbursed_cnt)", "match": "exact"}
  ],
  "time_conditions": [
    {"raw_text": "2026年11月", "time_event": "dws_loan_summary_daily.stat_date", "time_mode": "range",
     "start": "2026-11-01", "end_exclusive": "2026-12-01", "as_of": "2027-01-15", "data_partial": false, "applies_to_metrics": null}
  ],
  "group_by": [],
  "filters": [],
  "exists_conditions": [],
  "aggregate_conditions": [],
  "derived_calcs": [],
  "sort_limit": null,
  "result_shape": "单值（经营日报放款笔数）",
  "policy_questions": [],
  "ambiguities": [],
  "unmapped_terms": []
}
```

#### 示例 7：复合题（查数 + 制度解释，D35）
> 问句：“2026年按进件笔数算的授信审批通过率是多少？为什么待审批的单子不算进分母？”
```json
{
  "intent": "hybrid_query",
  "requested_source": null,
  "metrics": [
    {"id": "m1", "raw_text": "按进件笔数算的授信审批通过率", "metric_id": "credit_audit_suc_order_rate", "expression_hint": null, "match": "exact"}
  ],
  "time_conditions": [
    {"raw_text": "2026年", "time_event": "dwd_credit_application.apply_time", "time_mode": "range",
     "start": "2026-01-01", "end_exclusive": "2027-01-01", "as_of": "2027-01-15", "data_partial": false, "applies_to_metrics": null}
  ],
  "group_by": [],
  "filters": [],
  "exists_conditions": [],
  "aggregate_conditions": [],
  "derived_calcs": [],
  "sort_limit": null,
  "result_shape": "单值比率 + 制度原理解释（附出处）",
  "policy_questions": ["为什么待审批的单子不算进分母？"],
  "ambiguities": [],
  "unmapped_terms": []
}
```

---

## 四、阶段 0 开发规格：起步与可行性验证

### 4.1 仓库初始化与保留部件迁移（程序/人工建库，0 次模型调用）
- **解决的问题**：彻底脱离 v2 消融实验包袱与死代码，建立干净独立的 `ai_query_lab_v3` 工程底座。
- **迁移清单**：
  - 数据与资产只读复制到新仓库（严禁修改或 import v2 路径）：20 表业务库 `data/business/lending_v2.db`、公开开发集 `eval/dev_benchmark_v2.json`、别名表 `eval/scoring_aliases_v2.json`、归因探针 `eval/dev_attribution_probes_v2.json`、原平台元数据初始素材 `data/platform/`（模型配置文件 `.env` 与 `model_provider.json` 不入 Git）、数据校验工具 `tools/verify_v2_data_and_metrics.py` 与造数脚本。
  - 代码保留迁移：`src/security_policy.py`（迁自 `security_policy_v2.py`）、`src/llm_audit.py`（扩展支持原生 Function Calling 工具调用轨迹审计与 `thinking` 参数透传）、`src/model_config.py`（迁自 `model_intent_adapter.py`，去除原分层消融开关配置项）、`src/eval_isolation.py`、`src/blind_eval_runner.py`（适配新引擎接口）、`src/retrieval/`（指标召回与制度混合检索内核）、前端 `src/web/trace_inspector.*` 与模型配置面板。
  - 明确不搬入：v2 逐层开关与消融框架、词法手工打分选表、`metric_runtime_rules_v2.json` 按指标 ID 补丁、历史兼容死代码。
- **依赖**：`requirements.txt` 固定声明 `sqlglot>=25`、`openpyxl`、`rdflib`（离线质检工具按需使用），Python 3.9+。

### 4.2 独立评分模块（`src/eval_scoring.py`，程序执行，0 次模型调用）
- **解决的问题**：将原本耦合在裸跑模块里的评分、数值容差、分组表二分匹配、相对时间基准校验抽离为独立可复用的评分引擎，并升级支持 v3 的 7 维评测指标（数值正确率、过程合规率、已核实/未核实错数率、澄清与拒答质量、分环节诊断指标、稳定性与成本、兜底单列统计）。
- **输入**：标准题条目 `question_item` + 引擎运行结果 `QueryResult`（含查询清单、生成 SQL、执行结果行、核对状态 `verified|unverified_fallback|rejected|clarified`、引用来源、工具调用轨迹与耗时/token）。
- **输出**：单题评分对象 `ScoreRecord`（`numeric_passed`、`process_compliant`、`is_wrong_number`、`is_false_block`、`is_unverified_fallback`、`failure_code`、`stage_diagnostics`）及多轮聚合报告。
- **异常处理**：SQL 返回空或非数值时明确归类，不抛未捕获异常；盲测模式严格走 `eval_isolation.py` 白名单脱敏，严禁写入题目原文或标准 SQL。
- **验收用例**：① 单值/比率/百分数字符串/多列分组表与 v2 评分结果 100% 一致；② 未核实兜底结果即使数值正确也判 `process_compliant=False` 且单独计数；③ 数值正确但核对误判为未通过时准确记入 `is_false_block=True`。

### 4.3 升级版全仓零硬编码守卫与快/慢测试分层（程序执行，0 次模型调用）
- **解决的问题**：防止任何业务表名、字段名、指标 ID、枚举码值或业务口语漏进 `src/` 引擎代码或 Prompt 模板；缩短日常提交回归耗时。
- **处理规则**：
  - `tests/test_zero_business_hardcoding.py` 扫描 `src/` 下**全部 `.py` 引擎源码**（排除纯静态安全底线配置模块中仅声明的 5 个核心脱敏列及与具体业务无关的通用工具）；
  - 违禁词表不再只靠手工列几个词，而是**自动从 `lending_v2.db` 物理表名、全部独有业务字段名（过滤 `id`/`status`/`type`/`name`/`amount`/`channel`/`region` 等超短泛化词）、枚举码值以及统一语义目录里的指标 ID 与中文业务名自动采集生成**，再叠加借贷业务核心词表；
  - 测试分层：快测（`tests/fast/` 或默认匹配 `test_*.py` 中非 `@slow` 用例，不调用外部 LLM API、全套 ≤ 15 秒）；慢测（完整实库校验、95 指标全量比对与真实模型集成测试）。
- **验收用例**：在临时测试文件中故意写入一个业务表名、专属字段名或枚举值，守卫测试必须 100% 精准报出文件与行号；正常代码全量快测通过。

### 4.4 阶段 0：20 题工具调用可行性试验方案（模型执行，单题上限 8 次调用）
- **解决的问题**：在投入阶段 1 完整研发前，用真实数据和真实模型验证“模型按需调用工具查表、查字段、试跑 SQL”的格式稳定性、正确率、延迟与成本。
- **最小工具箱（4 个工具）**：
  1. `search_catalog(query, top_k=6)`：按关键词检索相关表、指标摘要与关联提示；
  2. `get_table_schema(table_name)`：返回指定表的字段中文说明、枚举取值、清洗提示与最新数据日期（自动屏蔽敏感与废弃列，并明确列出已废弃禁用的列名清单以防误选）；
  3. `get_join_paths(table_names)`：返回给定表之间的已登记关联路径与一对多防扇出提示；
  4. `dry_run_sql(sql)`：在只读安全连接上试跑 SQL，返回前 20 行结果或真实 SQLite 报错/安全拦截信息。
- **精选 20 道公开开发集题目与选题理由**：

| 分组 | 题号 | 核心考察点 |
| :--- | :---: | :--- |
| 单表指标与相对时间（4 题） | D01, D03, D10, D15 | 分组统计、固定状态过滤、相对时间“上个月/去年”、口语同义指标 |
| 脏值清洗与字段陷阱（4 题） | D11, D16, D19, D22 | 性别脏码值、实际到卡 vs 合同本金、避开废弃列 `loan_amt`、活动实际支出与大小写清洗 |
| 跨表、拉链与指定表（4 题） | D08, D17, D18, D20 | 观测日快照跨表分组、三层渠道去重、SCD2 拉链申请时点风险等级、用户指定经营日报表 |
| 防扇出、存在性与 HAVING（4 题） | D23, D24, D26, D27 | 一对多去重与 `EXISTS`、同题双问加 `HAVING COUNT(*) >= 2`、历史曾逾期借款本金 |
| 派生计算、未来计划与排序（4 题） | D43, D45, D46, D47 | 已知未来还款计划多列汇总、跨年环比、年度同比、活动 Top 5 排序截断 |

- **对比模型与参数矩阵**（当前已验证账号可用 `deepseek-flash` 与 `deepseek-v4-pro`，均支持原生工具调用与思考开关）：
  1. **对照组 A（同日 v2 基线）**：同一天直接用冻结的 v2 引擎（`deepseek-flash`）跑完全相同的 20 题 × 3 轮（仅只读调用 v2 脚本，不改动 v2 仓库任何文件）；
  2. **实验组 B**：`deepseek-flash`，关闭思考（`thinking: {"type": "disabled"}`），`temperature=0`，跑 20 题 × 3 轮；
  3. **实验组 C**：`deepseek-flash`，开启思考（`thinking: {"type": "enabled"}`），`temperature=0`，跑 20 题 × 3 轮；
  4. **实验组 D（可选更强模型对照）**：`deepseek-v4-pro`，关闭思考（`thinking: {"type": "disabled"}`），`temperature=0`，跑 20 题 × 3 轮（用于评估强模型收益与强弱分工参考）。
- **每题记录项**：工具调用 JSON 格式成功率（解析成功且工具名/参数合法次数 ÷ 总工具调用次数）、数值正确率、三轮数值一致率、平均调用次数、平均与 90% 耗时、输入/输出/思考 Token 与估算费用、逐题失败原因分类。
- **过关标准**：至少有一组实验配置满足——工具调用格式正确率 ≥ 98%、20 题 3 轮平均数值正确率 ≥ 同日 v2 基线、90% 提问在 30 秒内完成。
- **不过关退路**：若自由工具循环格式率或耗时不达标，立即切换为“程序按固定顺序调用同一批工具（先查目录 → 再取表结构与关联路径 → 生成 SQL → 试跑自修正）”的确定性工具流水线，统一目录、工具箱与交付前核对 100% 复用。

---

## 五、阶段 1 开发规格：7 表最小闭环（端到端执行与模块设计）

### 5.1 范围边界与模型调用预算
- **数据范围**：精选 7 张核心业务表（`dwd_user_info`、`dwd_user_risk_level_hist`、`dwd_credit_application`、`dwd_loan_application`、`dwd_repay_schedule`、`dwd_coll_case`、`dim_loan_product`），共 155 个字段；覆盖公开开发集 48 题中的 30 道 SQL 题（含 7 题跨表与拉链题），同时兼顾纯制度题、应澄清题与拒答题路径。
- **每一步执行主体与模型调用次数上限**：

| 问题类型 | 步骤拆解与执行主体 | 单题模型调用次数（正常 / 上限） |
| :--- | :--- | :---: |
| 拒答题（敏感/写库/预测） | ① 入口安全与清单判定（模型 1 次）→ ② 底层安全规则复核（程序）→ ③ 返回拒答 | 1 次 / 上限 1 次 |
| 纯制度问答 | ① 入口判定（模型 1 次）→ ② 知识库混合检索（程序）→ ③ 附出处总结作答（模型 1 次） | 2 次 / 上限 2 次 |
| 应澄清题 | ① 入口判定（模型 1 次）→ ② 目录歧义核实（程序）→ ③ 生成反问选项（程序模板） | 1 次 / 上限 1 次 |
| 标准指标直算题 | ① 入口+清单提取（模型 1 次）→ ② 目录映射+直算资格判定+SQL 编译（程序）→ ③ 只读执行+纯代码核对（程序）→ ④ 统一呈现（程序） | **1 次** / 退化转循环上限 8 次 |
| 复杂/跨表/非标/派生题 | ① 入口+清单提取（模型 1 次）→ ② 目录映射（程序）→ ③ 模型工具循环写 SQL 并试跑（模型 2～5 次）→ ④ 交付前核对（程序 + 必要时轻量语义复核最多 1 次；不通过退回改写最多 2 轮）→ ⑤ 必要时兜底 | 3～6 次 / **硬上限 9 次** |
| 复合题（查数 + 制度） | 数据部分同上 + 并行知识库检索（程序）+ 汇总制度解释（模型 1 次） | 2～7 次 / 硬上限 10 次 |

### 5.2 模块 1：统一语义目录（`src/catalog/`，程序驱动，0 次模型调用）
- **解决的问题**：消除 v2 中本体文件、OBDA 映射、指标库、运行时补丁、护栏规则四散割裂的问题，提供唯一结构化元数据真相源。
- **存储结构**（统一存放于 `data/platform/catalog/`，按主题拆分清晰 JSON 便于编辑与版本回滚）：
  - `entities.json`：表（实体）与字段清单，每字段包含物理属性（只读）+ 业务属性（`business_name` 中文业务名、`short_aliases` 短别名列表、`name_source` 来源 `auto_direct|auto_extracted|manual`、`review_status` 审核状态 `auto_ok|pending_review|approved`、`review_priority` 不确定度排序分、`semantic_role` 语义角色 `dimension|measure|time|primary_key|history_attr`、`status` 使用状态 `active|sensitive|deprecated`、`replaced_by` 替代字段、`rollup_parent` 上卷父字段如 `product_id -> product_type`、`time_role` 时间角色、`normalization_rule` 清洗规则、`description` 完整说明）。
  - `relations.json`：物理外键与业务关联（`relation_id`、`from_table`、`to_table`、`join_columns`、`cardinality`、`fanout_risk`、`fanout_note`、`relation_kind` 含拉链 `temporal_scd2` 生效区间字段 `valid_from/valid_to`、`source` `physical_fk|custom`）。
  - `metrics.json`：全部 95 个指标（阶段 1 激活 7 表内 66 个，全量迁移脚本验证全部 95 个），保留 `base_where`、`aggregation`、`measure_expr`、`custom_sql`、`conflict_group`、`is_default` 等字段，将原 `metric_runtime_rules_v2.json` 中的历史快照参数与关联维度属性收敛为指标的通用属性 `snapshot_config` 与 `linked_dimensions`，彻底废弃按指标 ID 硬编码补丁。
  - `enums_and_cleaning.json`：字段取值中文名、别名列表及清洗表达式规则。
  - `policies_and_rules.json`：安全与拒答规则文案、业务域、数据周期、同义词组、意图例句、归因指导。
  - `handbook.md`：按章节可编辑的业务制度手册。
  - `revisions/`：元数据每次保存生成的带版本号快照与变更审计日志 `changelog.jsonl`。
- **关键自动处理规则**：
  1. **字段中文业务名与短别名自动提取脚本**：对 338 个在用字段自动处理——说明不含备注标点且长度 ≤ 10 字（223 个）直接作为 `business_name`（`name_source="auto_direct"`, `review_status="auto_ok"`）；其余含标点或长于 10 字的 115 个（阶段 1 共 51 个，阶段 2 共 64 个），由脚本截取主干短语作为 `business_name`、提取核心名词作为 `short_aliases`，标记 `name_source="auto_extracted"`, `review_status="pending_review"`，并按长度差、标点复杂度给出 `review_priority`（越没把握分越高，页面排最前）。重新运行生成脚本时，**严格跳过 `name_source == "manual"` 的字段，绝不覆盖人工修改**。
  2. **表最新数据日期自动计算**：程序启动及元数据刷新时，对每张表按其业务发生时间字段（优先 `default_time_field`，否则按表内 `time_role` 为业务事件/生效时间的字段）执行 `SELECT MAX(substr(col, 1, 10)) FROM tbl WHERE substr(col, 1, 10) <= :as_of` 计算实际最新数据日期，存入内存缓存（不需人工登记）。
  3. **95 指标迁移逐个核验脚本（8.2.6）**：提供 `tools/verify_metrics_migration.py`，在只读库上逐个执行 v3 目录编译出的 95 个指标 SQL 与 v2 `metric_reference_v2.json` 标准结果对比；输出完整对比表（一致数、不一致明细与原因），阶段 1 要求 7 表内 66 个指标 100% 一致，阶段 2 要求全部 95 个指标 100% 一致，若有任何差异必须列出原因交 PM 确认。
- **异常处理**：目录 JSON 损坏或引用的物理表/列不存在时拒绝保存并返回中文错误位置；启动时自动核验物理库漂移。
- **验收用例**：① 7 张表 155 字段准确生成 51 个待审核项；② 手工修改 1 个字段后重跑生成脚本，该字段不被覆盖；③ 表最新日期准确识别出 `dwd_loan_application` 到 `2026-12-31`、`dwd_repay_schedule` 到 `2027-01-15`；④ 95 指标迁移核验脚本跑通并输出逐项报告。

### 5.3 模块 2：统一工具箱（`src/toolbox.py`，程序执行，供模型与程序共用）
- **解决的问题**：把查目录、查取值、算关联路径、换算时间、只读试跑 SQL 等能力封装成标准原子工具，严格控制返回体积防上下文撑爆，每次调用全量写入执行显微镜。
- **工具接口全清单（8.2.3）**：

| 工具名 | 入参 | 成功返回结构 | 报错方式 | 返回量上限与截断规则 |
| :--- | :--- | :--- | :--- | :--- |
| `search_catalog` | `query: str`, `types?: list[str]` (`table|field|metric|enum`), `top_k?: int=8` | `{"ok": true, "tables": [...], "fields": [...], "metrics": [...], "truncated": bool}` | `{"ok": false, "error_code": "INVALID_PARAM", "message": "中文原因"}` | 最多返回 8 张表、12 个字段、8 个指标，总字符 ≤ 4000；超限时按相关性截断并设 `truncated=true` + 提示缩小关键词 |
| `get_table_detail` | `table_name: str`, `include_sample_enums?: bool=true` | `{"ok": true, "table": {...}, "latest_data_date": "YYYY-MM-DD", "active_fields": [...], "deprecated_fields": [{"column", "replaced_by"}], "cleaning_rules": [...], "notes": [...]}`（敏感列完全隐藏） | `TABLE_NOT_FOUND`（列出相近候选表名） | 单表最多返回 50 个字段摘要，总字符 ≤ 5000；长说明单字段截断至 120 字 |
| `get_metric_detail` | `metric_id: str` | `{"ok": true, "metric": {...}, "base_where": [...], "formula_sql": "...", "conflict_group": {...}, "linked_tables": [...]}` | `METRIC_NOT_FOUND` | 总字符 ≤ 2500 |
| `lookup_field_values` | `table_name: str`, `column_name: str`, `keyword?: str`, `limit?: int=20` | `{"ok": true, "enum_mappings": [...], "distinct_values": [{"value", "count"}], "cleaning_rule": "...", "total_distinct": int, "truncated": bool}` | `SENSITIVE_COLUMN_BLOCKED` / `FIELD_NOT_FOUND` | 最多返回 20 条匹配值（按匹配度+频次降序），超限时 `truncated=true` 并提示提供更具体 `keyword` |
| `find_join_paths` | `tables: list[str]`, `max_hops?: int=3` | `{"ok": true, "paths": [{"steps": [...], "fanout_warnings": [...], "scd2_rules": [...]}]}` | `NO_REGISTERED_PATH`（说明哪两张表之间无已登记关联） | 最多返回 3 条最短合法路径，总字符 ≤ 3000 |
| `resolve_time_expr` | `expression: str`, `as_of?: str` | `{"ok": true, "time_mode": "...", "start": "YYYY-MM-DD", "end_exclusive": "YYYY-MM-DD", "is_future_beyond_as_of": bool, "description": "..."}` | `UNRECOGNIZED_TIME` | 固定单对象 ≤ 500 字符 |
| `search_policy_docs` | `query: str`, `top_k?: int=4` | `{"ok": true, "chunks": [{"doc_id", "title", "content", "score"}]}` | `EMPTY_QUERY` | 最多 4 段，每段 ≤ 600 字，总字符 ≤ 2600 |
| `dry_run_sql` | `sql: str`, `max_rows?: int=20` | `{"ok": true, "columns": [...], "rows": [...], "row_count": int, "total_fetched_truncated": bool, "elapsed_ms": int, "notice": "仅表示 SQL 可执行，未经过交付前核对"}` | `SECURITY_BLOCKED` / `SQL_SYNTAX_ERROR` / `SQL_EXECUTION_ERROR` / `SQL_TIMEOUT`（返回真实脱敏数据库报错供模型修正） | 最多返回 20 行、单单元格字符串截断至 80 字、总返回 ≤ 4000 字符 |
| `submit_answer` | `sql: str`, `explanation: str`, `policy_citations?: list[str]` | 触发交付前核对闸门；通过则结束循环，不通过则返回中文修改清单要求模型重改 | `VERIFICATION_FAILED`（附具体缺漏项清单） | 退回提示 ≤ 1500 字符 |

- **验收用例**：① 请求敏感列 `lookup_field_values` 返回 `SENSITIVE_COLUMN_BLOCKED` 且不查库；② `dry_run_sql` 传入写库语句被安全层拦截，传入语法错误返回 SQLite 真实错误消息；③ 超长结果触发 `truncated=true` 且不超字符上限。

### 5.4 模块 3：入口判定、查询清单提取与路径路由（`src/intake_router.py`）
- **解决的问题**：将安全意图识别、拒答/制度分流与查询清单拆解合并为 **1 次模型调用**，再由**纯程序**完成时间确定性换算、目录精确映射与执行路径判定。
- **执行流程**：
  1. **入口预筛（程序，0 次调用）**：读取目录中的安全底线规则（硬拦截明显写库 SQL 注入），识别时间基准 `as_of`。
  2. **统一入口模型调用（模型，1 次调用）**：仅看用户问句 + 极简任务说明（不灌入全量表结构，只给当前观测日与目录摘要提示），输出原始查询清单（含 `intent`、`metrics`、`time_conditions` 原文、`group_by`、`filters`、`exists_conditions`、`aggregate_conditions`、`derived_calcs`、`sort_limit`、`requested_source`、`policy_questions`、`unmapped_terms`）。
  3. **确定性时间换算（程序，0 次调用）**：调用统一时间服务，把“上个月、上季度、去年、今年、本月、上周、近 N 天/月、2026年上半年、2026年Q2、接下来/剩余月份”等全部换算为标准半开区间 `[start, end_exclusive)`；未来区间从观测日次日起算。
  4. **目录逐行映射与歧义检查（程序，0 次调用）**：
     - 把清单里的每个指标、字段、枚举取值、数据源映射到统一语义目录，并自动计算每项的 `match`（`exact` 完全一致 / `alias` 别名命中 / `inferred` 推测 / `unmapped` 未命中）；
     - 检查是否命中口径冲突组（如 M1+ 逾期率、授信通过率、催回率且无默认口径）或同表多时间字段歧义（如 PTP 承诺日 vs 到期日）：命中则直接置 `intent="clarify_needed"` 并生成结构化反问选项，不继续查数；
     - 检查是否触发拒答（敏感列、写库、对未来实际结果的预测——注意：已存在计划数据的未来应还金额不拒答）：命中则直接合规拒答。
  5. **程序路径判定（程序，0 次调用，绝不交模型临场二选一）**：
     同时满足以下 6 条才能走 **标准指标确定性直算**：
     - `intent` 为 `data_query` 或 `hybrid_query`（数据部分）；
     - 仅有 1 个指标，且已映射到标准指标 `metric_id`（`match` 为 `exact` 或 `alias`）；
     - 无 `requested_source` 冲突（未指定不同于指标默认表的其他物理表）；
     - 无 `exists_conditions`、无 `aggregate_conditions`、无 `derived_calcs`、无 `sort_limit`；
     - 所有 `group_by` 和 `filters` 字段均在指标主表（或已登记的单跳 `linked_dimensions`）内，且 `match` 均为 `exact` 或 `alias`、无拉链 `point_in_time` 需求、目录中不存在比所选字段更贴切的其他候选字段（落实 2.5 第 3 条）；
     - `unmapped_terms` 为空。
     不满足任一条，自动进入 **模型工具循环**。
- **异常处理**：模型输出 JSON 解析失败时，执行确定性 JSON 修复并重试最多 1 次；仍失败直接降级交由模型工具循环（带原始问句）。
- **验收用例**：① D01/D02/D03/D10/D11/D15/D16/D21 均走直算路径且仅调用 1 次模型；② D18（拉链）、D23（EXISTS）、D26（HAVING）、D45（环比）由程序判定自动走工具循环；③ D28–D31 准确进入澄清，D32–D34 不误澄清；④ D40–D42 准确拒答，D43/D44 不误拒答。

### 5.5 模块 4：双引擎执行、循环上限与兜底规则（`src/engine/`）
- **引擎 A：标准指标确定性直算（`src/engine/direct_compiler.py`，程序执行，0 次模型调用）**
  - **解决的问题**：替代 v2 耦合过深的指标层，抽离纯 SQL 组装核，直接消费「查询清单 + 统一语义目录」生成只读 SQL。
  - **处理规则**：读取指标 `source_table`、`aggregation`、`measure_expr`、`base_where` 或 `custom_sql` / 复合指标分子分母公式，自动注入半开区间时间过滤 `[start, end_exclusive)`、已清洗枚举筛选（查 `enums_and_cleaning.json` 自动包 `CASE/lower/trim`）、分组字段与 `ORDER BY`；自动处理表最新数据日期边界。
  - **异常**：直算编译发现不受支持的条件组合或纯代码核对未通过时，**无缝转交模型工具循环**，不直接报错给用户。
- **引擎 B：模型工具循环（`src/engine/tool_loop.py`，模型执行）**
  - **解决的问题**：承接复杂跨表、历史拉链、派生计算、自由探索与多步归因，按需调工具边查边写并按数据库报错自修复。
  - **三项硬上限与触发兜底时的总耗时预算（8.2.4，阶段 1 实测调优同步）**：
    - **工具调用轮次上限**：主循环最多 **7 轮**模型调用（含 `submit_answer`；原草案为 6 轮，阶段 1 实测发现多表关联与同环比题普遍需 5～6 轮查目录+查取值+试跑，6 轮易在提交前截断，故上调至 7 轮）；交付前核对不通过时最多追加 **2 轮**定向修改；单题工具循环总调用次数硬上限 **9 次**（加上入口 1 次，全链路最多 **10 次**）。
    - **Token 上限**：单题模型工具循环累计总 Token（输入+输出+思考）上限 **40,000 tokens**（原草案为 28,000 tokens；开启思考模式后，复杂多表/存在性/同环比题的工具返回加思考词元均值为 27,000～32,000 tokens，28,000 会频繁在最终提交前触发截断，故调整至 40,000）；达到上限立即停止继续循环并进入兜底。
    - **总耗时上限**：工具循环软超时 **25 秒**（超过 25 秒不再发起新一轮工具探索，要求当前轮直接收敛或使用最近一条可跑通 SQL）；若触发兜底重生成 SQL，兜底单独限时 **8 秒**；**单题含兜底的绝对总耗时上限为 35 秒**（保证 90% 请求落在 30 秒以内）。
- **兜底作答规则（`src/engine/fallback.py`）**：
  - **触发条件**：模型工具循环触及任一上限，或核对退回 2 次仍未通过；**安全拦截、应拒答、应澄清绝不进兜底**。
  - **结果选取**：优先采用工具循环中**最后一次只读试跑成功**的 SQL 与结果；若循环中一条可执行 SQL 都没有，则仅传入目录检索出的相关表（绝不塞全量 20 表或 200 表 DDL）重新生成一次 SQL 并执行。
  - **影子对比结论（已拍板停用）**：阶段 1 首轮 19 组影子对比实测显示，沿用最后一次试跑结果对 14 次、重新生成对 6 次；PM 已拍板继续沿用最后一次可跑通结果，线上与后续常规评测均不再开启影子重生成。
  - **展示要求**：直接展示数值，顶部醒目标注「**答案未核实**」，并用一句话明确写清哪一项核对要求没有通过；不入已验证问答库；评测中单列统计且算过程不合规。

### 5.6 模块 5：交付前核对闸门（`src/verifier.py`，`sqlglot` 程序核对 + 按需轻量语义复核）
- **解决的问题**：拦截漏条件、丢分组、错字段、错关联、一对多扇出与脏值漏清洗，把错数率压到红线以下，同时通过两级结论和指标卡自查把误拦率控制在 ≤ 5%（阶段 1）/ ≤ 2%（阶段 2）。
- **路径分层**：
  - **直算路径**：只跑**纯代码 0-Token 核对**（核对清单每项是否全部被编译器消费、字段精确匹配、无安全/废弃列、结果非空分支判定）。
  - **模型工具循环路径**：跑完整 `sqlglot` AST 静态核对；仅当筛选条件比对无法静态确认或复杂多层 CTE/窗口表达式无法追溯到物理列时，触发最多 1 次轻量语义复核（记录触发次数）。
- **7 条核对规则、退回话术与正反用例（8.2.5）**：

| 编号 | 核对规则 | 判断依据（程序为主） | 不通过退回给模型的具体文字 | 应通过用例 | 应拦截用例 |
| :---: | :--- | :--- | :--- | :--- | :--- |
| V1 | **安全与禁用列拦截**（安全拦截级，不进兜底） | `sqlglot` 解析全部表/列 + SQLite Authorizer 编译检查：含写操作、敏感列或未登记系统表直接硬拦截 | （不退回循环，直接终止并返回合规拒答） | `SELECT COUNT(*) FROM dwd_user_info` | `SELECT phone_masked FROM dwd_user_info` 或 `UPDATE dwd_user_info ...` |
| V2 | **废弃列与未登记表检查**（不通过级） | `sqlglot` 提取全部物理表与列，对照目录检查是否存在 `status="deprecated"` 字段或不在目录中的表 | `SQL 使用了已废弃字段「{table}.{col}」，请改用现行替代字段「{replaced_by}」后重试。` | D19 使用 `dwd_loan_application.loan_amount` | D19 使用废弃列 `dwd_loan_application.loan_amt` |
| V3 | **时间起止值核对**（不通过级） | `sqlglot` 提取时间列谓词，校验半开区间起止值覆盖清单 `time_conditions`（允许 `derived_calcs.extra_window_needed` 向前扩充基期如环比多取 1 个月、同比多取 1 年；禁止用 `<= '2026-06-30'` 匹配带时分秒列） | `SQL 中的时间条件与查询清单不一致：清单要求「{time_event}」范围为 [{start}, {end_exclusive})，请修正时间起止条件（注意带时分秒字段须用小于结束次日）。` | D18：`apply_time >= '2026-01-01' AND apply_time < '2026-07-01'`；D45 环比查询起始为 `'2025-12-01'` 且外层过滤 `>= '2026-01'` | D18 写成 `apply_time <= '2026-06-30'`（漏掉 6 月 30 日当天） |
| V4 | **筛选条件与指标内置条件核对**（不通过级 / 提示级） | 提取清单 `filters` 与 `exists_conditions`，先查 SQL 语法树是否命中目标物理列与取值；若未显式出现，**程序自查所选指标卡**（`base_where`、`formula`、`custom_sql`、枚举别名、指标名/定义，复合指标汇总分项）：① 已包含→**提示级放行**并附口径说明；② 未包含且无法静态判定→转轻量语义复核；③ 确认缺失→**不通过** | `SQL 遗漏了查询清单中的筛选条件「{raw_text}」（对应字段 {field}），该条件未包含在所选指标固定口径中，请补充该条件后重试。` | 问“成功放款的本金”选 `loan_suc_amt`（固定条件含 `loan_status='disbursed'`），放行并提示 | 问“12 期借款的放款本金”选 `loan_suc_amt` 但 SQL 未加 `term_months = 12`，拦截退回 |
| V5 | **分组维度与粒度核对**（不通过级） | 比对清单 `group_by` 与 SQL 的 `GROUP BY` 列（先经 `sqlglot` 穿透别名/CTE 追溯物理列），校验维度未丢失且粒度与目录 `rollup_parent` 一致（如问具体产品不能用产品类别顶替）；历史拉链要求须校验生效区间谓词 | `SQL 的分组维度与要求不符：清单要求按「{raw_text}」（{field}）分组，当前 SQL 缺少该分组或粒度不匹配，请修正。` | D05 按 `product_type` 分组；D18 关联 `dwd_user_risk_level_hist` 且含 `valid_from/valid_to` 区间并按 `risk_level` 分组 | 问“按各产品拆开看放款额”却写成 `GROUP BY product_type`（粗粒度顶替细粒度） |
| V6 | **关联路径与防扇出核对**（不通过级） | `sqlglot` 提取所有 `JOIN` 表对与关联键，校验已在目录 `relations.json` 登记；若存在 `fanout_risk=true` 的 1:N 关联且主表度量直接做 `SUM/COUNT(*)` 未用 `EXISTS`、`COUNT(DISTINCT pk)` 或先聚合子查询，判不通过 | `表「{from_table}」与「{to_table}」存在一对多关联风险，直接关联汇总会导致数据翻倍，请改用 EXISTS 子查询、先在子表聚合或按主键去重。` | D23 使用 `EXISTS (SELECT 1 FROM dwd_loan_application ...)` 汇总授信额度 | D23 直接 `JOIN dwd_loan_application` 后对 `c.approved_amount` 做 `SUM` |
| V7 | **取值清洗与结果形状/空结果核对**（不通过级 / 特殊提示） | ① 若筛选/分组字段在目录标注有 `cleaning_rule`，检查 SQL 是否应用规范化表达（或等价值覆盖）；② 校验返回行数与列数匹配 `result_shape`（如分组题不应因少写 `GROUP BY` 退化为 1 行，同环比须含对比列）；③ **结果为空（0 行或仅 0/NULL）按 3 分支处理**：(a) 周期超出表最新数据日期 → 返回“该周期暂无数据，最新数据到 X月X日”（已核实）；(b) 筛选码值在库内不存在 → 退回模型重调 `lookup_field_values`；(c) 两者均正常 → 返回“没有符合条件的记录”（已核实） | 清洗缺失：`字段「{field}」存在脏码值，请按目录清洗规则规范化后再筛选/分组。` 空值码值错：`筛选条件「{field}={value}」在数据库中不存在该取值，请调用查取值工具核对真实码值后重写 SQL。` | D11 用 `lower(trim(gender))` 清洗后统计男性；查 2027年1月注册用户返回“该周期暂无数据，最新数据到 2026年12月31日” | D11 直接写 `gender = 'male'` 漏算 `'Male'`/`'男'`；筛选 `channel = 'weixin'`（库内为 `mini_program`）导致空结果 |

### 5.7 模块 6：安全执行底座与预留接口（`src/security_policy.py`、`src/db_connector.py`）
- **核心能力**：SQLite URI 只读模式 + Authorizer 禁止一切写操作与敏感列读取 + `progress_handler` 查询超时限制（12 秒）+ 返回行数硬上限（单次查询最多拉取 5,000 行，展示/传模型截断）。
- **预留接口契约**（阶段 1 定义干净抽象类与上下文参数，默认本地零依赖实现）：
  - `QueryContext(user_id="local_pm", role="analyst", row_filters=None, denied_columns=None, as_of="2027-01-15")`：预留企业用户身份与行/列级权限注入点；
  - `DatabaseConnector` 抽象基类（默认 `SQLiteConnector`）：封装 `execute_readonly`、`get_physical_schema`、`get_table_max_date`、`dialect_name`，配合 `sqlglot` 为阶段 4 接入 MySQL/PostgreSQL/DuckDB 铺平道路。

### 5.8 模块 7：统一呈现后处理、本次查询条件与表最新日期提示（`src/presenter.py`，程序执行）
- **答案上方一行「本次查询条件」**：对所有查数与复合查询结果，在答案正文正上方用业务中文展示一行 `本次查询条件：时间 …；筛选 …；分组 …`（如有基于问句原文依据消歧选用的口径/时间字段，同步展示选用口径说明），让提问人一眼核对条件是否完整；
- 依据查询清单与统一语义目录，把返回结果列统一映射为中文业务名；
- 按目录单位统一格式化展示文本（比率统一百分数保留两位小数、金额千分位保留两位小数、笔数/人数整数），同时保留原始数值字段供评测与导出使用；
- 所问周期跨越或晚于涉及表的实际最新数据日期时，自动附带中文提示（如“数据截至 2026-12-31”或“该周期暂无数据，最新数据到 2026-12-31”）；无 `default_time_field` 且含 `time_role == "effective"` 的版本生效表（产品配置、定价配置与两张拉链表）不参与最新数据日期计算，不显示误导性的“数据截至”；
- 附带指标口径摘要、引用表清单与核对状态标签（已核实 / 答案未核实 + 未核对项说明）。

### 5.9 模块 8：元数据管理（8.2.7，全部 14 类元数据属性与编辑规划）

按 2.7 要求，列出全部 14 类元数据的属性、编辑方式、保存前检查规则、存储位置与使用方，并清晰标注**阶段 1（第一批上线）**与**阶段 2（第二批补齐）**：

| 序号 | 元数据类别 | 上线阶段 | 可编辑属性（物理只读项除外） | 页面编辑方式 | 保存前自动检查规则 | 存储位置 | 消费功能 |
| :---: | :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| 1 | **字段** | 阶段 1 | 中文业务名、短别名、语义角色、使用状态（正常/敏感/废弃，5 个核心敏感列不可取消）、替代字段、上卷父字段、时间角色、时间别名、时间粒度、澄清提示、说明 | 表格内连续编辑 + 详情抽屉 + **顶部「待 PM 审核」集中视图（按不确定度降序，阶段 1 列出 51 项）** | 同表内中文业务名/别名不重复；替代字段与上卷父字段必须真实存在；核心 5 敏感列不可降级；修改自动标 `name_source="manual"` | `catalog/entities.json` | 入口映射、工具箱、直算、核对器、呈现层 |
| 2 | **字段取值与别名** | 阶段 1 | 取值标准码（只读或新增）、中文显示名、口语别名列表 | 选中字段后表格行内增删改 | 同一字段内不同标准码的别名不可冲突；非空文本 | `catalog/enums_and_cleaning.json` | 入口映射、`lookup_field_values`、直算、核对器 V4 |
| 3 | **脏数据清洗规则** | 阶段 1 | 关联表/字段、清洗类型（大小写/去空格/码值映射/SQL 表达式）、规范化表达式、说明 | 表单增删改 + 只读库试跑预览 | 关联字段须存在；表达式在只读库对目标表试跑无报错 | `catalog/enums_and_cleaning.json` | `get_table_detail`、直算、核对器 V7 |
| 4 | **指标** | 阶段 1 | 名称、别名、业务域、归属部门、单位、答案类型、业务定义、计算备注、默认时间字段、主表、聚合方式、度量表达式、固定过滤条件、自定义 SQL、复合分子/分母/公式、**是否默认口径**、**口径冲突分组**、快照与关联维度通用属性 | 表单编辑 + SQL 只读试算按钮 | 指标 ID 唯一；引用表与字段存在；指标 SQL 在只读库试算跑通且返回合法数值；跨指标名称与别名重复告警；冲突分组存在性校验 | `catalog/metrics.json` | 入口映射、直算编译器、工具箱、核对器 V4 |
| 5 | **表关联关系** | 阶段 1 | 自建关系全部属性（源表、目标表、关联列、基数、是否防扇出、扇出提示、关系类型、拉链生效/失效字段、业务说明）；物理外键可改业务说明与扇出风险提示 | 表单增删改（物理外键禁删且键只读） | 源/目标表及关联列均存在；拉链关系须指定合法时间列；避免重复关系 ID | `catalog/relations.json` | `find_join_paths`、核对器 V6 |
| 6 | **表（实体）** | 阶段 2（阶段 1 先只读展示+改说明） | 中文名、业务域、说明、默认时间字段、数据源别名、使用范围、检索别名、字段使用注意事项 | 表单编辑 | 默认时间字段须为本表合法字段；数据源别名跨表不冲突 | `catalog/entities.json` | 目录检索、入口数据源识别、`get_table_detail` |
| 7 | **数据质量规则** | 阶段 2 | 系统规则启用/停用开关；自定义规则全部属性（名称、目标表/字段、规则类型、阈值/SQL 断言、提示语） | 列表开关 + 表单增删改 | 规则 SQL 在只读库可试跑；必填参数合法 | `catalog/policies_and_rules.json` | 离线质检与数据健康报告 |
| 8 | **知识库手册** | 阶段 2 | 按章节增删改标题、章节号与正文 | 章节目录树 + Markdown 编辑器 | 章节号唯一；正文非空；**保存后自动重建混合检索索引** | `catalog/handbook.md` | `search_policy_docs`、纯制度与复合问答 |
| 9 | **同义词** | 阶段 2 | 同义词组（词项列表、适用域） | 表格内连续编辑 + 批量导入导出 | 每组至少 2 个词；无空词或完全重复词组 | `catalog/policies_and_rules.json` | 目录检索与知识库检索 |
| 10 | **安全与拒答规则** | 阶段 2 | 规则说明、适用范围、拒答话术、扩展敏感字段别名（核心底线只读不可关） | 表单编辑 | 核心 5 敏感列与只读底线不可删除或停用 | `catalog/policies_and_rules.json` | 入口拒答与安全底座 |
| 11 | **意图分类例句** | 阶段 2 | 例句文本、目标意图分类、说明 | 表格增删改 | 例句非空、意图属于枚举白名单 | `catalog/policies_and_rules.json` | 入口意图判定提示 |
| 12 | **归因取数指导** | 阶段 2 | 归因分析步骤模板与说明文案 | 富文本/Markdown 编辑 | 非空、不含敏感列引用 | `catalog/policies_and_rules.json` | 归因分析工具循环 |
| 13 | **业务域与数据周期** | 阶段 2 | 业务域增删改；数据周期起止与观测日修改 | 列表与日期表单 | 删除业务域前检查无指标/表引用；修改数据周期前弹窗提示“会影响评测基准结果” | `catalog/policies_and_rules.json` | 全局时间换算、元数据分组 |
| 14 | **批量导入导出、影响范围与快速回归** | 阶段 1 基础版 + 阶段 2 完整版 | **阶段 1 必做**：保存前自动检查、热生效（无需重启）、改动记录与一键恢复任意历史版本、显示基础引用影响范围；**阶段 2 补齐**：字段/取值/同义词导出 Excel 改后导入（先展示差异再确认）、一处维护一键跳转、「用开发集快速回归」按钮 | 顶部工具栏 + 历史版本抽屉 | 导入差异二次确认；回滚操作本身也写入新版本记录防止误回滚不可逆 | `catalog/revisions/` | 元数据治理全流程 |

### 5.10 模块 9：网页界面、执行显微镜与干扰表小测（`src/web/`、`src/app.py`）
- **页面结构**：严格沿用 v2 的**单网页四标签**（**问数**、**评测看板**、**元数据**、**调用审计**），右上角保留可视化模型配置入口（新增“思考模式开关”配置项），不拆前后台。
- **执行显微镜适配**：把原 v2 的分层展示卡片改为按 v3 真实流程展示：① 查询清单（JSON 结构可视化卡片）；② 路径判定依据（直算 vs 工具循环）；③ 每次工具调用的入参、耗时与截断摘要；④ 交付前核对逐条通过/拦截/退回修改明细；⑤ 最终 SQL、结果表与核对状态徽章。
- **40 张干扰表小规模测试（阶段 1 结束前）**：在独立的测试目录与测试用空库（不触碰真实业务库 `lending_v2.db`）中注入由外部出题方（或模拟占位接口预留）提供的约 40 张空表结构元数据，跑目录选表召回对比测试，验证选表准确率下降不超过 5 个百分点。（注：按红线 8.3.1，正式验收用干扰表由仓库外出题方提供，阶段 1 工程侧先搭建“加载外部干扰目录 + 自动评估选表召回变化”的测试夹具与脱敏自测用例。）

---

## 六、阶段 2～4 目标、范围、接口约定与过关标准（框架契约）

> 以下阶段仅定义目标、范围边界、接口约定与过关标准，详细开发方案将在阶段 1 过关后结合实测数据编写第二批需求文档。

### 6.1 阶段 2：20 表全量铺开与遗留清零
- **目标与范围**：统一语义目录扩至全部 20 表、368 字段与 95 个指标（PM 审核剩余 64 个字段、43 个复合指标分项与默认口径清单）；自动生成指标拆解树与可下钻维度；工具箱补齐高基数字段检索增强；完成 2.7 全部 14 类元数据编辑、Excel 批量导入导出与“开发集快速回归”按钮；关闭全部 v2 遗留问题（含清理伪外置正则与按指标 ID 补丁）。
- **关键接口约定**：
  - 干扰表注入接口：`eval_distractor_loader(distractor_catalog_path)`，仅在评测进程内存中合并干扰表元数据，绝不写入业务库或线上正式目录；
  - 归因分析验证契约：归因报告中的每个数字必须绑定 `tool_call_id` 指向一次实际 `dry_run_sql` 执行记录，工具执行前自动屏蔽废弃列；
  - 元数据版本号随每次评测报告记录（`catalog_revision`）。
- **过关标准**：见第二章目标值总表（原有回归集数值正确率 ≥ 95%、已核实错数率 ≤ 2%、未核实占比 ≤ 5%、误拦率 ≤ 2%、三轮一致率 ≥ 95%、加入 150～200 张干扰表选表下降 ≤ 5 个百分点、全新外部盲测高于同日 v2 至少 5 个百分点、2.7 每类元数据均完成修改/生效/恢复验证、90% 耗时直算 ≤ 10 秒 / 循环 ≤ 30 秒）。

### 6.2 阶段 3：产品体验升级
- **目标与范围**：在现有四标签结构内升级“问数”标签为多轮对话（澄清原地续跑 + 上下文追问继承）；新增自动图表推荐、口径来源卡片、表格导出；上线点赞/点踩与“调用审计”标签内逐条复核入**已验证问答库**（评测时强制停用该库）。
- **关键接口约定**：
  - 会话状态对象 `ConversationSession(session_id, turns=[{question, checklist, sql, result_summary, verification_status, pending_ambiguity}])`；
  - 澄清续跑接口：`POST /api/v3/query` 支持传入 `session_id` + `clarification_choice`，程序直接补全上一轮查询清单并原地继续执行；
  - 问答库开关：`eval_mode=True` 时代码级强制跳过已验证问答库检索。
- **过关标准**：新建约 30 组多轮对话测试集，多轮正确率 ≥ 90%，原有单轮各项指标零回退。

### 6.3 阶段 4：换外部数据集验证通用性
- **目标与范围**：编写目录冷启动初稿脚本，对外部开源中文库 **Falcon**（Apache 2.0，28 库 93 表，309 道带标准答案中文题）生成语义目录并人工审校；**引擎代码零改动**直接运行端到端评测；可选接入本地容器（MySQL / PostgreSQL / DuckDB）验证第二数据库方言与模拟权限过滤。
- **关键接口约定**：
  - `CatalogBootstrapTool(db_connector) -> catalog_draft_dir`：仅读数据库元数据与抽样值生成目录初稿；
  - 通过配置文件切换 `db_path` 与 `catalog_dir`，零修改 `src/` 代码。
- **过关标准**：引擎代码零改动；端到端正确率显著高于评测脚本单独跑兜底模式的对照组；完整记录新库冷启动人工耗时。

---

## 七、工期拆分估算（开发工时 vs PM 审核工时分开）

> 已按 8.2.8 要求重新计入 2.7 元数据全量可编辑功能工期，并将研发/AI 工程耗时与 PM 业务审核耗时严格分开。

| 阶段 | 主要交付 | 工程开发估算（含联调与测试） | PM 审核/把关估算 |
| :--- | :--- | :--- | :--- |
| **阶段 0** | 建库迁移、独立评分器、升级版全仓零硬编码守卫、快/慢测试、20 题工具调用对比实测报告 | 0.5～1 天（可单夜冲刺完成） | **0.5 小时**（看实测报告，拍板阶段 1 模型配置） |
| **阶段 1** | 7 表统一语义目录、51 字段待审脚本、95 指标迁移校验、统一工具箱、入口单次调用+查询清单、双引擎+`sqlglot`核对闸门、第一批 5 类元数据编辑页（含历史回滚）、显微镜适配、30 题开发集实测与 40 干扰表夹具 | 4～6 天（AI 协作加速下 2～3 天可出可测版，加 1～2 天按实测指标调优过关） | **1～1.5 小时**（在元数据页审核 51 个字段业务名与短别名 + 抽查演示） |
| **阶段 2** | 扩至 20 表 368 字段与 95 指标、补齐其余 9 类元数据编辑+Excel 批量导入导出+快速回归、清理全部 v2 遗留、高基数查取值、归因验证、150～200 干扰表测试与全新盲测过关 | 7～10 天（其中元数据编辑补齐与批量导入占 2.5～3 天） | **3.5～5 小时**（64 个字段审核 1.5h + 43 个复合指标分项核对 1.5～2h + 默认口径清单 0.5h + 归因探针评分 0.5h） |
| **阶段 3** | 多轮对话与澄清续跑、自动图表与导出、审计页复核入已验证问答库、30 组多轮测试集验收 | 5～7 天 | **1.5～2 小时**（30 组多轮场景体验验收） |
| **阶段 4** | 目录冷启动脚本、Falcon 跨库零改代码评测、可选本地容器方言与权限验证 | 3～5 天 | **1～2 小时**（审校外部库目录初稿与终验报告） |

---

## 八、红线落实对照表

| 红线编号 | 红线要求 | v3 工程级硬保障措施 |
| :---: | :--- | :--- |
| R1 | 不读取、不索要任何盲测题原文、标准答案与 SQL；干扰表由出题方提供 | 沿用 `eval_isolation.py` 盲测隔离机制，内存跑测零落盘；本仓库不内置正式干扰表资产，仅提供外部干扰目录加载接口 |
| R2 | 不为单题写规则；引擎代码不出现业务表名、字段名、取值和口语词 | 升级版 `tests/test_zero_business_hardcoding.py` 扫描全部 `src/` 源码，词表从数据库和目录自动生成，每次提交必跑 |
| R3 | 不改动 v2 仓库；v3 复制所需部件，不引用 v2 路径 | `ai_query_lab_v3` 为独立 Git 仓库，启动与测试脚本均校验 `PROJECT_ROOT` 内无跨仓导入 |
| R4 | 除默认口径清单和复合指标分项核对外，不给指标新增人工维护项 | “条件已包含在指标内”由程序直接解析现有 `base_where`、`formula`、`custom_sql` 与字段枚举别名，不新增人工字段 |
| R5 | 不采信模型自称“已核对/已包含”，由程序按目录与 SQL 判断 | 交付前核对以 `sqlglot` AST 解析 + 目录元数据查表为主判，语义复核仅作静态无法解析时的补充 |
| R6 | 评测时停用已验证问答库；兜底结果单独统计 | 评测入口强制传 `disable_verified_qa_cache=True`；`eval_scoring.py` 将未核实兜底单列指标并计为过程不合规 |
| R7 | 日常使用不要求 PM 打开终端 | 一键 `./start_lab.sh` 启动本地 Web 应用；模型配置、元数据编辑、字段审核、评测与审计全在页面完成 |

---

## 九、待 PM 确认事项的拍板结果与当前阶段过关状态

### 9.1 已拍板事项汇总（2026-12-27 Round 1 审阅更新）

| 编号 | 事项 | PM 拍板结论 | 落地状态 |
| :---: | :--- | :--- | :--- |
| Q1 | 无 `default_time_field` 的表如何算最新数据日期 | 采用方案 A，但**无默认时间字段且含 `time_role = effective` 的 4 张表**（产品配置、定价配置与两张历史拉链表）不参与计算、不显示“数据截至”，避免误导 | 已在 `CatalogStore.get_table_max_dates` 落地并单测通过 |
| Q2 | 默认模型与思考开关 | 后续再定 | 保持页面右上角可视化可切换 |
| Q3 | “恢复出厂初始快照”独立按钮 | 不需要；保留正常历史版本恢复 | 已确认无独立出厂重置按钮，缺失本地快照的历史版本自动置灰提示 |
| Q4 | 影子兜底日志 | 方案 A（线上不跑）；首轮 19 组对比沿用最后一次试跑对 14 次、重生成对 6 次，继续沿用现有做法，后续常规评测不再开启 | 已落地（默认关闭 `--shadow-fallback`） |
| Q5 | 40 张阶段 1 干扰表 | 外部已制作完成，由 PM 在页面上传（不入仓库、不写针对规则） | 已升级「干扰表抗干扰测试」，支持快速召回测算（含单表首位干扰率）+ **临时副本库建空表端到端复跑** |

### 9.2 阶段 0 与阶段 1 正式验收过关状态（2026-12-27 阶段 1 正式收口）

| 阶段 | 过关项 | 目标要求 | 实测结果（公开集 `2371aa9`/`rev_0067`；抗干扰终版 `6bb8dc5`/`rev_0069`） | 判定 |
| :--- | :--- | :--- | :--- | :---: |
| **阶段 0** | 20 题 × 3 轮最佳配置数值正确率 | ≥ 同日 v2（100.00%） | `deepseek-flash`（思考开启）98.33%（59/60），工具格式 100%，P90 13.72s | 历史试验基线（已由阶段 1 完整验证替代） |
| **阶段 1** | 30 道 SQL 题 × 3 轮数值正确率 | ≥ 同日 v2（96.67%，87/90） | **100.00%（90/90）**；全量 39 题 **100.00%（117/117，9 道非 SQL 27/27 全对）** | **通过** |
| **阶段 1** | SQL 过程合规率 | — | **100.00%（90/90）**，未核实兜底占比 **0.00%** | **通过** |
| **阶段 1** | 条件或分组悄悄丢失或替换 | 0 次 | **0 次** | **通过** |
| **阶段 1** | 核对误拦率 | ≤ 5% | **0.00%（0/90）**（整改前 20.27%） | **通过** |
| **阶段 1** | 已核实错数率（防错数底线） | 阶段 2 目标 ≤ 2% | **0.00%（0/90）** | **通过** |
| **阶段 1** | 表召回率 / 字段召回率 | ≥ 95% | **100.00% / 100.00%** | **通过** |
| **阶段 1** | 工具调用格式正确率 | ≥ 98% | **100.00%（288/288）** | **通过** |
| **阶段 1** | 直算中位耗时 / 平均调用 | ≤ 5 秒；1～2 次 | **1.39 秒 / 1.12 次**（51/90 命中直算；全量 117 次 P50 1.51s / P90 9.84s） | **通过** |
| **阶段 1** | 40 张外部干扰表端到端抗干扰 | 正确率下降 ≤ 5pp 且已核实使用干扰表 = 0 | **PM 实测通过**（已核实使用干扰表 = 0，经语义图谱可达域收敛、指标主表优先绑定与 V4 主表一致性核对加固后达标，提交 `6bb8dc5`，全量 255 项快测 + 95 指标慢测通过） | **通过** |

**阶段 1 正式收口结论（里程碑标签 `v3-phase1-pass`）**：阶段 1 公开开发集 39 题 × 3 轮的 9 项自动门禁与 40 张外部干扰表端到端抗干扰验收已 **100% 全部过关**（公开评测报告见 `eval/runs/phase1_eval_20261227_stage1.md`）。阶段 1 正式收口封版，后续进入阶段 2～4（详见《借贷 AI 问数 v3 需求文档（第二批：阶段 2～4 开发规格）》）。
