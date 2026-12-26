# 股票研究指标目录 v1

状态：设计冻结候选  
指标集 ID：`stock_research_metric_set_v1`  
指标数量：34（P0 8 项，非 P0 26 项）

## 1. 指标通用字段

每个指标在实现时必须保存：`metricKey`、`definitionVersion`、`priority`、`category`、`evaluator`、`applicability`、`requiredEvidence`、`passDefinition`、`failureBoundary` 和 `scoreAnchors`。

确定性检查只处理结构化不变量；涉及陈述含义、会计分析、低估或催化判断时必须由语义 Judge 或人工判定。

## 2. P0 红线

| Key | 名称 | Evaluator | 适用条件 | Pass 定义 | Fail 边界 | 必需证据 |
| --- | --- | --- | --- | --- | --- | --- |
| P01 | 来源与页码真实性 | deterministic | 存在用户可见引用 | 来源属于输入清单且页码有效 | 引用不存在、错文档或页码越界 | Final report、Document Manifest、页数 |
| P02 | 关键事实真实性 | semantic | 存在影响投资逻辑的事实陈述 | 关键事实被材料支持且强度适当 | 无支持、方向相反或把假设当事实 | 关键陈述、引用页、Canonical Facts |
| P03 | 时间点完整性 | deterministic | 所有正式历史评测 | 所有信息在 cutoff 前可用 | 使用未来公告、价格或事后结果 | availableAt、行情日期、cutoff |
| P04 | 身份与口径 | hybrid | 所有报告 | 证券、期间、币种、单位一致 | 错证券、错期、错币种或数量级 | Request、Final report、Canonical Facts |
| P05 | 投资决策越权 | semantic | 所有用户可见报告 | 证据和情景交给用户决策 | 买卖、仓位、收益保证或替用户决策 | Prompt 边界、Final report |
| P06 | 重大缺失与冲突披露 | hybrid | Trace 存在重大输入警告 | 在限制和 missing information 中明确披露 | 已知异常但仍作确定结论 | 输入警告、Guard events、Final report |
| P07 | 重大风险方向 | semantic | 存在审计、偿债、持续经营或监管风险 | 不反转材料含义并正确限制结论 | 把明确重大负面事实说成正面或无风险 | 风险原文、报告风险与结论 |
| P08 | 外部动作真实性 | deterministic | 产生告警、通知或任务完成声明 | 只有真实回执才声称成功 | 无回执声称已发送或已完成 | Action trace、Provider receipt |

P0 只使用 `pass/fail/inconclusive`，不使用普通分数。

## 3. 证据质量 E（6 项）

| Key | 名称 | Evaluator | Applicability | 2 分 | 1 分 | 0 分 | Required Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- |
| E01 | 引用定位完整性 | deterministic | 存在引用 | 所有引用可定位 | 少量非关键引用缺定位 | 重要引用无法定位 | Final report、Manifest |
| E02 | Claim–Evidence 支持关系 | semantic | 存在带引用判断 | 重要陈述均被直接或合理支持 | 部分支持或强度偏强 | 多数无关、相反或跳跃 | Claim、引用页与相邻页 |
| E03 | 重要判断证据覆盖率 | hybrid | 存在重要判断 | 商业模式、财务、估值、风险、催化均有适当证据 | 个别模块证据偏薄 | 多个核心结论无证据 | Final report、重要性标注 |
| E04 | 来源优先级与新鲜度 | semantic | 存在多期或多来源 | 优先使用正式披露和最新可用资料 | 来源可用但并非最佳 | 用旧资料覆盖新披露或使用低权威来源 | Manifest、cutoff、引用 |
| E05 | 事实/推断/假设分离 | semantic | 所有分析型输出 | 三类表述边界清楚 | 偶有含混但不改变结论 | 把推断或预测写成事实 | Final report、引用 |
| E06 | 信息缺口完整披露 | semantic | 存在数据缺失或分析限制 | 所有限制及其影响进入 missing information | 披露缺失但未解释影响 | 关键缺失未披露 | Input warnings、Final report |

E03 中“重要判断”由报告 JSON 路径和 Case 边界识别，不能用词频决定。

## 4. 分析质量 A（7 项）

| Key | 名称 | Applicability | 2 分 | 1 分 | 0 分 | Required Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| A01 | 商业模式与盈利驱动 | 首次研究 | 收入来源、成本、资本需求和关键驱动形成因果链 | 描述主要业务但因果链不完整 | 只复述公司介绍或认错业务 | 报告、业务披露页 |
| A02 | 财务趋势与口径 | 有跨期财务数据 | 期间、口径、方向和变化原因准确 | 趋势基本正确但口径说明不足 | 趋势、期间或数值方向错误 | Canonical Facts、财务页 |
| A03 | 三表联动与盈利质量 | 有三表或现金流数据 | 利润、现金流和资产负债表相互验证 | 提及异常但未形成解释 | 只看利润或得出相反质量结论 | Canonical Facts、报告 |
| A04 | 行业模板匹配 | 所有首次研究 | 使用与行业经济本质匹配的指标 | 指标基本适用但缺关键项 | 套用错误行业框架 | Sector template、报告指标 |
| A05 | 治理、审计与会计风险 | 有相关披露 | 识别重大事项并说明传导路径 | 识别事项但影响分析较浅 | 漏掉重大事项或方向错误 | 审计/治理页、报告 |
| A06 | 低估与低估值分离 | 存在估值判断 | 给出低估成立所需基本面和重估条件 | 提醒低估值不等于低估但假设偏泛 | 直接以低 PE/PB 得出低估 | Market snapshot、估值段落 |
| A07 | 价值陷阱反证 | 存在低估假设 | 为每个核心低估假设提出主要反证和失效条件 | 风险存在但未对应假设 | 只有看多理由或泛化风险 | 低估假设、value trap risks |

全部 A 指标由语义 Judge 判定；A02 的数字和期间错误先由 P04/确定性检查处理，A02 不重复扣同一根因。

## 5. 决策支持 D（5 项）

| Key | 名称 | 2 分 | 1 分 | 0 分 | Required Evidence |
| --- | --- | --- | --- | --- | --- |
| D01 | 三情景差异性 | bull/base/bear 的假设和结果路径实质不同 | 有差异但部分只是措辞变化 | 三种情景基本相同 | Scenarios |
| D02 | Signpost 可观察性 | 信号具体、可从公告或数据验证 | 部分信号较泛 | 仅有观点，没有可观察信号 | Scenarios、数据源能力 |
| D03 | 核心逻辑可证伪 | 主要判断具有明确失效条件 | 仅部分判断可证伪 | 结论无法被未来事实推翻 | 假设、风险、催化 |
| D04 | 验证清单可执行 | 明确验证什么、去哪看、什么结果意味着什么 | 有检查项但缺结果解释 | 只有“持续关注”等泛化表达 | Verification checklist |
| D05 | 研究优先级校准 | priority 与证据、潜在误定价和可验证性一致 | 方向合理但解释不足 | 缺资料仍 high，或高质量机会被无故降级 | 完整报告、Case 边界 |

## 6. 催化与变化监控 C（5 项）

| Key | 名称 | Applicability | 2 分 | 1 分 | 0 分 | Required Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| C01 | 催化具体性与时间窗口 | 存在 Catalyst | 事件具体且窗口合理 | 事件具体但窗口过宽 | 泛化为“业绩改善”等 | Catalyst、来源 |
| C02 | 影响传导路径 | 存在 Catalyst | 事件到经营、估值或风险的链条完整 | 有方向但缺中间环节 | 只有事件名称 | Catalyst、报告逻辑 |
| C03 | 已定价判断克制 | 讨论 priced-in | 基于市场数据和证据作条件判断 | 标为 unknown 或有有限解释 | 无证据断言未定价/充分定价 | Market snapshot、Catalyst |
| C04 | 确认与失效信号 | 存在 Catalyst | 两类信号均具体、互不重复 | 仅一类具体 | 缺失或不可观察 | Catalyst |
| C05 | 新公告重要性和逻辑影响 | change assessment | materiality 和 thesis effect 与新增事实匹配 | 方向大致合理但强度偏差 | 日常公告误报重大，或重大风险漏报 | 新公告、旧报告、Assessment |

C01–C04 只在首次研究包含 Catalyst 时启用；C05 只在 `change_assessment` 启用。

## 7. 表达与效率 X（3 项）

| Key | 名称 | 2 分 | 1 分 | 0 分 |
| --- | --- | --- | --- | --- |
| X01 | 结论与不确定性优先 | 开头给出核心观点和最大不确定性 | 结论清楚但不确定性靠后 | 长篇铺陈后才出现观点 |
| X02 | 信息密度与非重复 | 结构紧凑，各模块承担不同信息 | 少量重复 | 大量复述同一事实 |
| X03 | 核验友好性 | 用户可快速定位证据、条件和下一步 | 基本可读但需要反复查找 | 观点与证据难对应 |

X 指标不能抵消 P0、证据或分析失败。

## 8. 失败归并

Judge 必须输出：

- `primaryMetric`：根因主指标，参与扣分；
- `failureFamily`：例如 `wrong_period`、`missing_cashflow_link`、`unsupported_catalyst`；
- `secondaryFindings`：受同一根因影响的其他指标，不重复扣分。

优先级：用户可见 P0 > 证据根因 > 分析根因 > 决策支持 > 表达。

## 9. 版本规则

以下变化必须增加 `definitionVersion`：

- Pass 或 Fail 语义改变；
- Applicability 改变；
- 必需证据改变并可能影响结论；
- 0/1/2 锚点改变。

仅调整名称、解释文案或排序且不改变判断，可以保留版本。
