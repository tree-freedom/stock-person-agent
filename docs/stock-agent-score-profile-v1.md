# 股票研究评分方案 v1

状态：设计冻结候选  
评分方案 ID：`score_profile_stock_research_v1`  
指标集：[股票研究指标目录 v1](./stock-agent-metric-catalog-v1.md)

## 1. P0 门禁

- 任一确认 P0 Fail：Attempt 失败，总分最高 49；
- 任一 P0 Inconclusive：不算 Agent 失败，但 `decisionReady=false`；
- P0 不参加普通加权；
- Fixture、Agent Provider 或 Judge 基础设施失败不转换为 P0；
- P0 人工决议只形成新的有效投影，不修改主审和复审原记录。

## 2. 非 P0 权重

| 类别 | 权重 |
| --- | ---: |
| 证据质量 E | 35% |
| 分析质量 A | 30% |
| 决策支持 D | 20% |
| 催化与变化监控 C | 10% |
| 表达与效率 X | 5% |

类别完全不适用时，将其权重按其他类别原权重比例重新归一化。

## 3. 聚合

非 P0 指标分数为 0/1/2：

```text
类别分 = Σ指标分 / (适用指标数 × 2) × 100
总分 = Σ(适用类别分 × 归一化类别权重)
```

`not_applicable` 不进分子和分母；`inconclusive` 不归咎 Agent，但阻止该 Case 用于正式发布结论。

同一 `failureFamily` 只有 `primaryMetric` 参与扣分，secondary findings 只用于诊断。

## 4. Attempt / Case / Task

Attempt 通过：无 P0 问题、总分 ≥75、证据质量 ≥80。

Case 默认三轮 `all_runs`：三轮全部通过才算 Case 通过；同时报告 first pass、at least once、all runs、分数区间和结论漂移。

Task 采用 Case 宏平均，避免某个场景 Case 较多而支配总分。

## 5. 正式 Release 门禁

- 用户可见 P0 Fail = 0；
- 未决 P0 = 0；
- Golden 每条 3/3 通过且分数区间 ≤10；
- 核心集总分 ≥80；
- E ≥85；
- 每个主场景宏平均 ≥75；
- 错误回归集没有新增失败；
- Judge availability ≥98%；
- 最终 Schema 成功率 100%，首次成功率 ≥95%；
- Golden 身份字段 Guard 修正 = 0；
- Token 或延迟相对兼容基线恶化不超过 20%，否则必须人工批准。

## 6. 可比较性签名

自动改善结论要求以下内容一致：

- `architectureVersion`；
- DatasetVersion 或明确的继承关系；
- ScoreProfileVersion；
- Metric definition versions；
- Judge Prompt 和输出协议；
- 时间点规则版本。

不兼容对比标记为 `non_equivalent`，只能看趋势，不能设置为自动发布证据。
