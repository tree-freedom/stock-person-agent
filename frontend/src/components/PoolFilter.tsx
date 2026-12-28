import { Input, InputNumber, Select } from 'antd'
import type { ScreenerCondition, ScreenerMetric } from '../types'

/** 数字指标能用的比较方式。between/in 要另一种输入框，先不摆出来。 */
const OPS = [
  { value: 'lte', label: '≤' },
  { value: 'lt', label: '<' },
  { value: 'gte', label: '≥' },
  { value: 'gt', label: '>' },
  { value: 'eq', label: '=' },
]
/** 文字指标（报告期、币种、板块、行业分组）用等于/不等于；in 留给接口。 */
const TEXT_OPS = [
  { value: 'eq', label: '=' },
  { value: 'ne', label: '≠' },
]

type Props = {
  metrics: ScreenerMetric[]
  conditions: ScreenerCondition[]
  minHits: number
  sortKey: string
  sortDescending: boolean
  onConditionsChange: (conditions: ScreenerCondition[]) => void
  onMinHitsChange: (value: number) => void
  onSortChange: (sortKey: string, descending: boolean) => void
  onUseCriteria: () => void
  onClear: () => void
  steps: { metric: string; label: string; op_label: string; value: number | string; remaining: number }[]
  loading: boolean
}

function formatStepValue(value: number | string) {
  if (typeof value === 'string') return value
  if (Number.isInteger(value)) return String(value)
  return String(Number(value.toFixed(4)))
}

/**
 * 自定义筛选：自己组合条件，当场在全市场上筛。
 * 条件之间是「且」——每加一条范围就窄一格，底下能看到每条条件之后剩多少。
 */
export default function PoolFilter({
  metrics,
  conditions,
  minHits,
  sortKey,
  sortDescending,
  onConditionsChange,
  onMinHitsChange,
  onSortChange,
  onUseCriteria,
  onClear,
  steps,
  loading,
}: Props) {
  const units = new Map(metrics.map((metric) => [metric.key, metric.unit]))
  const groups = new Map<string, ScreenerMetric[]>()
  for (const metric of metrics) {
    const group = metric.group || '其他'
    groups.set(group, [...(groups.get(group) ?? []), metric])
  }
  const options = [...groups.entries()].map(([group, items]) => ({
    label: group,
    options: items.map((metric) => ({
      value: metric.key,
      label: metric.unit ? `${metric.label}（${metric.unit}）` : metric.label,
    })),
  }))
  const sortOptions = metrics.map((metric) => ({
    value: metric.key,
    label: metric.unit ? `${metric.label}（${metric.unit}）` : metric.label,
  }))

  const patch = (index: number, next: Partial<ScreenerCondition>) => {
    onConditionsChange(
      conditions.map((condition, position) =>
        position === index ? { ...condition, ...next } : condition,
      ),
    )
  }

  const remove = (index: number) => {
    onConditionsChange(conditions.filter((_, position) => position !== index))
  }

  const add = () => {
    const first = metrics[0]
    onConditionsChange([
      ...conditions,
      { metric: first?.key ?? 'pe_ttm', op: 'lte', value: 10 },
    ])
  }

  return (
    <div className="pool-filter">
      <div className="pool-filter-conditions">
        {conditions.map((condition, index) => {
          const metric = metrics.find((item) => item.key === condition.metric)
          const isText = metric?.kind === 'text'
          const opOptions = isText ? TEXT_OPS : OPS
          return (
            <div className="pool-filter-condition" key={index}>
              <Select
                size="small"
                value={condition.metric}
                options={options}
                onChange={(value) => {
                  const nextMetric = metrics.find((item) => item.key === value)
                  const nextText = nextMetric?.kind === 'text'
                  patch(index, {
                    metric: value,
                    op: nextText
                      ? 'eq'
                      : OPS.some((item) => item.value === condition.op)
                        ? condition.op
                        : 'lte',
                    value: nextText
                      ? ''
                      : typeof condition.value === 'number'
                        ? condition.value
                        : 10,
                  })
                }}
                className="pool-filter-metric"
              />
              <Select
                size="small"
                value={condition.op}
                options={opOptions}
                onChange={(value) => patch(index, { op: value })}
                className="pool-filter-op"
              />
              {isText ? (
                <Input
                  size="small"
                  value={typeof condition.value === 'string' ? condition.value : ''}
                  onChange={(event) => patch(index, { value: event.target.value })}
                  className="pool-filter-value"
                />
              ) : (
                <InputNumber
                  size="small"
                  value={typeof condition.value === 'number' ? condition.value : null}
                  onChange={(value) =>
                    patch(index, { value: typeof value === 'number' ? value : 0 })
                  }
                  className="pool-filter-value"
                />
              )}
              <button
                type="button"
                className="pool-filter-del"
                onClick={() => remove(index)}
                aria-label="去掉这条条件"
              >
                ×
              </button>
            </div>
          )
        })}
        <button type="button" className="pool-filter-add" onClick={add}>
          ＋ 条件
        </button>
      </div>
      <div className="pool-filter-tools">
        <span className="pool-filter-minhits">
          我的口径至少命中
          <InputNumber
            size="small"
            min={0}
            max={20}
            value={minHits}
            onChange={(value) =>
              onMinHitsChange(typeof value === 'number' ? value : 0)
            }
          />
          条
        </span>
        <span className="pool-filter-sort">
          排序
          <Select
            size="small"
            value={sortKey}
            options={sortOptions}
            onChange={(value) => {
              const metric = metrics.find((item) => item.key === value)
              onSortChange(value, metric?.better === 'high')
            }}
            className="pool-filter-sort-key"
          />
          <button
            type="button"
            className="pool-filter-tool"
            onClick={() => onSortChange(sortKey, !sortDescending)}
          >
            {sortDescending ? '降序 ↓' : '升序 ↑'}
          </button>
        </span>
        <button type="button" className="pool-filter-tool" onClick={onUseCriteria}>
          用我的口径
        </button>
        <button type="button" className="pool-filter-tool" onClick={onClear}>
          清空条件
        </button>
      </div>
      {steps.length ? (
        <div className="pool-filter-funnel">
          {steps.map((step, index) => (
            <span className="pool-filter-step" key={index}>
              {step.label} {step.op_label} {formatStepValue(step.value)} {units.get(step.metric) ?? ''}
              <b>{step.remaining}</b> 只
            </span>
          ))}
        </div>
      ) : null}
      {loading ? <div className="pool-filter-loading">正在筛…</div> : null}
    </div>
  )
}
