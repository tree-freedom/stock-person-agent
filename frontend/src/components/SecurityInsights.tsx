import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent as ReactKeyboardEvent, type PointerEvent as ReactPointerEvent, type ReactNode } from 'react'
import { Table } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import { date, pct, signedPct } from '../format'
import { FinBarChart } from '../charts/FinBarChart'
import type {
  FinancialDetail,
  FinancialRow,
  FinancialsData,
  FinStatementRow,
  FinValueKind,
  FinView,
  PeerRow,
  PeersData,
  ReturnsData,
  StatCell,
  StatsData,
} from '../types'

const NARROW_QUERY = '(max-width: 1079px)'

/** 窄屏检测：与 styles.css 窄屏层断点一致（<1080px）。 */
function useNarrowScreen(): boolean {
  const [narrow, setNarrow] = useState(() => window.matchMedia(NARROW_QUERY).matches)
  useEffect(() => {
    const query = window.matchMedia(NARROW_QUERY)
    const sync = () => setNarrow(query.matches)
    sync()
    query.addEventListener('change', sync)
    return () => query.removeEventListener('change', sync)
  }, [])
  return narrow
}

/** 涨红跌绿（与全站 .sim-up / .sim-down 一致）；0 与空值不着色。 */
function toneOf(value: number | null | undefined): string {
  if (value == null || value === 0) return ''
  return value > 0 ? 'sim-up' : 'sim-down'
}

/** 金额：亿 / 万（DESIGN §7：数字与单位之间留空格）。 */
function moneyText(value: number | null): string {
  if (value == null) return '—'
  const abs = Math.abs(value)
  if (abs >= 1e8) return (value / 1e8).toFixed(1) + ' 亿'
  if (abs >= 1e4) return (value / 1e4).toFixed(0) + ' 万'
  return value.toFixed(0)
}

function fixed(value: number | null, digits: number): string {
  return value == null ? '—' : value.toFixed(digits)
}

function statText(cell: StatCell): string {
  if (cell.value == null) return '—'
  if (cell.format === 'money') return moneyText(cell.value)
  if (cell.format === 'pct') return pct(cell.value)
  if (cell.format === 'signed_pct') return signedPct(cell.value)
  if (cell.format === 'num2') return fixed(cell.value, 2)
  return fixed(cell.value, 1)
}

type FinKey =
  | 'revenue'
  | 'net_profit_parent'
  | 'gross_margin_pct'
  | 'net_margin_pct'
  | 'roe_pct'
  | 'eps'

const FIN_METRICS: { key: FinKey; label: string; kind: 'money' | 'pct' | 'num2' }[] = [
  { key: 'revenue', label: '营业收入', kind: 'money' },
  { key: 'net_profit_parent', label: '归母净利润', kind: 'money' },
  { key: 'gross_margin_pct', label: '毛利率', kind: 'pct' },
  { key: 'net_margin_pct', label: '净利率', kind: 'pct' },
  { key: 'roe_pct', label: 'ROE', kind: 'pct' },
  { key: 'eps', label: '每股收益', kind: 'num2' },
]

function finText(kind: 'money' | 'pct' | 'num2', value: number | null): string {
  if (value == null) return '—'
  if (kind === 'money') return moneyText(value)
  if (kind === 'pct') return pct(value)
  return fixed(value, 2)
}

/** 周期表现：十个区间涨幅贴进右栏卡片（两列）；涨红跌绿，缺数据 —。 */
export function ReturnsCard({ data }: { data: ReturnsData | null }) {
  if (!data) return null
  return (
    <section className="security-side-card" aria-label="周期表现">
      <div className="security-side-head">
        <strong>周期表现</strong>
        <span>{data.as_of ? '截至 ' + date(data.as_of) : ''}</span>
      </div>
      <div className="security-side-body">
        <div className="security-side-cells">
          {data.items.map((item) => (
            <div className="security-side-cell" key={item.key}>
              <span>{item.label}</span>
              <strong className={toneOf(item.pct)}>{signedPct(item.pct, 2)}</strong>
            </div>
          ))}
        </div>
        {data.warning ? <div className="snap-warning">{data.warning}</div> : null}
      </div>
    </section>
  )
}

/** 关键统计：4 组 × 6 格；带方向的值涨红跌绿，缺数据 —。 */
export function StatsCard({ data }: { data: StatsData | null }) {
  if (!data) return null
  const meta = [
    data.report_period ? '报告期 ' + data.report_period : '',
    data.as_of ? '行情截至 ' + date(data.as_of) : '',
  ]
    .filter(Boolean)
    .join(' · ')
  return (
    <section className="security-insight-card" aria-label="关键统计">
      <div className="security-insight-head">
        <strong>关键统计</strong>
        <span>{meta}</span>
      </div>
      <div className="security-insight-body">
        <div className="security-stats-grid">
          {data.groups.map((group) => (
            <div className="security-stats-row" key={group.title}>
              <span className="security-stats-title">{group.title}</span>
              {group.cells.map((cell) => (
                <div className="security-stats-cell" key={cell.key}>
                  <span>{cell.label}</span>
                  <strong
                    className={cell.format === 'signed_pct' ? toneOf(cell.value) : ''}
                  >
                    {statText(cell)}
                  </strong>
                </div>
              ))}
            </div>
          ))}
        </div>
        {data.warning ? <div className="snap-warning">{data.warning}</div> : null}
      </div>
    </section>
  )
}

type FinMetric = (typeof FIN_METRICS)[number]
type FinTab = 'indicators' | 'income' | 'balance' | 'cash'
type FinViewKind = 'annual' | 'report'

const FIN_TABS: { key: FinTab; label: string }[] = [
  { key: 'indicators', label: '主要指标' },
  { key: 'income', label: '利润表' },
  { key: 'balance', label: '资产负债表' },
  { key: 'cash', label: '现金流量表' },
]

const FIN_VIEWS: { key: FinViewKind; label: string }[] = [
  { key: 'annual', label: '年度' },
  { key: 'report', label: '报告期' },
]

type FinSpan = 'recent' | 'all'
/** 默认展示全部；超过 8 期时表格 / 柱图转固定列宽 + 横向滚动、首列冻结（§6.3 例外）；「近 6 期」仍可手动切。 */
const RECENT_PERIODS = 6
const SCROLL_OVER_PERIODS = 8
const SCROLL_FIRST_WIDTH = 300
const SCROLL_PERIOD_WIDTH = 120
/** 窄屏：不管几期都固定列宽 + 横向滚动，首列与每期收窄，避免挤成不可读。 */
const NARROW_FIRST_WIDTH = 128
const NARROW_PERIOD_WIDTH = 104
const FIN_SPANS: { key: FinSpan; label: string }[] = [
  { key: 'recent', label: '近 6 期' },
  { key: 'all', label: '全部' },
]

/** 报表金额：亿 / 万保留 2 位小数，小额保留 2 位；空值 —。精确值放 title。 */
function statementMoney(value: number | null): string {
  if (value == null) return '—'
  const abs = Math.abs(value)
  if (abs >= 1e8) return (value / 1e8).toFixed(2) + ' 亿'
  if (abs >= 1e4) return (value / 1e4).toFixed(2) + ' 万'
  return value.toFixed(2)
}

function finCellText(kind: FinValueKind, value: number | null): string {
  if (value == null) return '—'
  if (kind === 'money') return statementMoney(value)
  if (kind === 'pct') return pct(value)
  if (kind === 'num1') return fixed(value, 1)
  return fixed(value, 2)
}

function exactText(value: number | null): string | undefined {
  if (value == null) return undefined
  return value.toLocaleString('zh-CN', { maximumFractionDigits: 2 })
}

function periodWidth(periodCount: number): string {
  return (76 / Math.max(1, periodCount)).toFixed(2) + '%'
}

/** 按显示窗口（近 6 期 / 全部）切列；空指标行 / 空组 / 尾部分节按窗口过滤，规则同后端。 */
function windowedView(view: FinView, span: FinSpan): FinView {
  const metrics = span === 'all' ? view.metrics : view.metrics.slice(0, RECENT_PERIODS)
  const count = metrics.length
  const indicator_groups = view.indicator_groups
    .map((group) => ({
      title: group.title,
      rows: group.rows
        .map((row) => ({
          ...row,
          values: row.values.slice(0, count),
          yoy: row.yoy ? row.yoy.slice(0, count) : row.yoy,
        }))
        .filter((row) => row.values.some((value) => value != null)),
    }))
    .filter((group) => group.rows.length > 0)
  const cut = (rows: FinStatementRow[]): FinStatementRow[] => {
    const visible = rows
      .map((row) => ({
        ...row,
        values: row.section ? [] : row.values.slice(0, count),
      }))
      .filter((row) => row.section || row.values.some((value) => value != null))
    return visible.filter((row, index) => {
      if (!row.section) return true
      const next = visible[index + 1]
      return Boolean(next && !next.section)
    })
  }
  return {
    metrics,
    indicator_groups,
    statements: {
      income: cut(view.statements.income),
      balance: cut(view.statements.balance),
      cash: cut(view.statements.cash),
    },
  }
}

/** 指标切换（六个常用指标）：只在「主要指标」页签与旧降级态出现。 */
function FinMetricTabs({
  metricKey,
  onMetric,
}: {
  metricKey: FinKey
  onMetric: (key: FinKey) => void
}) {
  return (
    <div className="security-fin-tabs" role="tablist" aria-label="财务指标">
      {FIN_METRICS.map((item) => (
        <button
          key={item.key}
          type="button"
          role="tab"
          aria-selected={item.key === metricKey}
          className={'security-fin-tab' + (item.key === metricKey ? ' active' : '')}
          onClick={() => onMetric(item.key)}
        >
          {item.label}
        </button>
      ))}
    </div>
  )
}

/** 全部期数柱图：每根固定宽 76 + 间距 8，键盘左右一次走一根。 */
const CHART_WIDE_STEP = 84

/** 全部期数柱图外层：横向滚动容器 + 下方拖动轴（拖动 / 点轨 / 键盘，与柱图滚动双向同步）。已被 charts/FinBarChart.tsx 的 ECharts 柱图替代，保留待清理清单确认。 */
function FinChartScroller({
  resetKey,
  label,
  children,
}: {
  resetKey: string
  label: string
  children: ReactNode
}) {
  const scrollRef = useRef<HTMLDivElement | null>(null)
  const scrollerId = useId()
  const [scope, setScope] = useState({ left: 0, max: 0, view: 0, total: 0 })
  const [dragging, setDragging] = useState(false)
  const dragRef = useRef<{ pointerId: number; startX: number; startLeft: number; max: number; travel: number } | null>(null)

  const sync = useCallback(() => {
    const el = scrollRef.current
    if (!el) return
    const total = el.scrollWidth
    const view = el.clientWidth
    const next = { left: el.scrollLeft, max: Math.max(0, total - view), view, total }
    setScope((prev) => (
      prev.left === next.left && prev.max === next.max && prev.view === next.view && prev.total === next.total
        ? prev
        : next
    ))
  }, [])

  // 进入 / 切指标 / 切维度 / 换窗口：重置到最新（右）端并同步滑块
  useLayoutEffect(() => {
    const el = scrollRef.current
    if (!el) return
    el.scrollLeft = el.scrollWidth
    sync()
  }, [resetKey, sync])

  useLayoutEffect(() => {
    const el = scrollRef.current
    if (!el) return
    el.addEventListener('scroll', sync, { passive: true })
    const observer = new ResizeObserver(sync)
    observer.observe(el)
    return () => {
      el.removeEventListener('scroll', sync)
      observer.disconnect()
    }
  }, [sync])

  const handlePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return
    const el = scrollRef.current
    if (!el) return
    const max = Math.max(0, el.scrollWidth - el.clientWidth)
    if (max <= 0) return
    const track = event.currentTarget
    const rect = track.getBoundingClientRect()
    const innerW = rect.width
    if (innerW <= 0) return
    const thumbW = Math.min(innerW, innerW * (el.clientWidth / el.scrollWidth))
    const travel = Math.max(1, innerW - thumbW)
    const localX = event.clientX - rect.left
    const thumbLeft = (el.scrollLeft / max) * travel
    if (localX < thumbLeft || localX > thumbLeft + thumbW) {
      // 点轨道：把滑块中心挪到指针处
      const nextLeft = Math.min(travel, Math.max(0, localX - thumbW / 2))
      el.scrollLeft = (nextLeft / travel) * max
      sync()
    }
    dragRef.current = { pointerId: event.pointerId, startX: event.clientX, startLeft: el.scrollLeft, max, travel }
    track.setPointerCapture(event.pointerId)
    setDragging(true)
    event.preventDefault()
  }

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current
    const el = scrollRef.current
    if (!drag || !el || drag.pointerId !== event.pointerId) return
    const delta = ((event.clientX - drag.startX) / drag.travel) * drag.max
    el.scrollLeft = Math.min(drag.max, Math.max(0, drag.startLeft + delta))
    sync()
  }

  const handlePointerEnd = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current
    if (!drag || drag.pointerId !== event.pointerId) return
    dragRef.current = null
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId)
    }
    setDragging(false)
  }

  const handleKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    const el = scrollRef.current
    if (!el) return
    const max = Math.max(0, el.scrollWidth - el.clientWidth)
    if (max <= 0) return
    const page = Math.max(CHART_WIDE_STEP, el.clientWidth * 0.8)
    let next: number | null = null
    if (event.key === 'ArrowLeft') next = el.scrollLeft - CHART_WIDE_STEP
    else if (event.key === 'ArrowRight') next = el.scrollLeft + CHART_WIDE_STEP
    else if (event.key === 'PageUp') next = el.scrollLeft - page
    else if (event.key === 'PageDown') next = el.scrollLeft + page
    else if (event.key === 'Home') next = 0
    else if (event.key === 'End') next = max
    if (next === null) return
    event.preventDefault()
    el.scrollLeft = Math.min(max, Math.max(0, next))
    sync()
  }

  const thumbWidth = scope.total > 0 ? Math.max(0, Math.min(100, (scope.view / scope.total) * 100)) : 100
  const thumbLeft = scope.max > 0 ? (scope.left / scope.max) * (100 - thumbWidth) : 100 - thumbWidth
  const percent = scope.max > 0 ? Math.round((scope.left / scope.max) * 100) : 100

  return (
    <>
      <div className="security-fin-chart-scroll" id={scrollerId} ref={scrollRef}>
        {children}
      </div>
      <div
        className={'security-fin-zoom' + (dragging ? ' dragging' : '')}
        role="scrollbar"
        aria-label={label}
        aria-orientation="horizontal"
        aria-controls={scrollerId}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={percent}
        tabIndex={0}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerEnd}
        onPointerCancel={handlePointerEnd}
        onLostPointerCapture={handlePointerEnd}
        onKeyDown={handleKeyDown}
      >
        <span
          className="security-fin-zoom-thumb"
          style={{ width: thumbWidth + '%', left: thumbLeft + '%' }}
        />
      </div>
    </>
  )
}

/** CSS 柱图：旧 → 新；负值柱用跌色，数值带符号；全部期数时横向滚动并停在新（右）端，下方带拖动轴。已被 charts/FinBarChart.tsx 的 ECharts 柱图替代，保留待清理清单确认。 */
// eslint-disable-next-line @typescript-eslint/no-unused-vars -- 旧 CSS 柱图保留待清理，当前由 FinBarChart 渲染
function FinChart({
  rows,
  viewKind,
  metric,
}: {
  rows: FinancialRow[]
  viewKind: FinViewKind
  metric: FinMetric
}) {
  const scrolls = rows.length > SCROLL_OVER_PERIODS
  const values = rows.map((row) => row[metric.key])
  const maxAbs = Math.max(1, ...values.map((value) => (value == null ? 0 : Math.abs(value))))
  const hasAny = values.some((value) => value != null)
  if (!rows.length || !hasAny) {
    return (
      <div className="security-insight-empty">
        {viewKind === 'annual' ? '暂无年度数据' : '暂无报告期数据'}
      </div>
    )
  }
  const suffix = viewKind === 'annual' ? '年度趋势' : '报告期趋势'
  const chart = (
    <div
      className={'security-fin-chart' + (scrolls ? ' wide' : '')}
      aria-label={metric.label + ' ' + suffix}
    >
      {rows.map((row, index) => {
        const value = values[index]
        const height = value == null ? 0 : Math.max(2, (Math.abs(value) / maxAbs) * 100)
        const label = viewKind === 'annual' ? row.report_date.slice(0, 4) : row.period
        return (
          <div className="security-fin-bar" key={row.report_date || index}>
            <span className="security-fin-value">{finText(metric.kind, value)}</span>
            <div className="security-fin-track">
              <div
                className={'security-fin-fill' + (value != null && value < 0 ? ' down' : '')}
                style={{ height: height + '%' }}
              />
            </div>
            <span className="security-fin-year">{label}</span>
          </div>
        )
      })}
    </div>
  )
  if (!scrolls) return chart
  const kindText = viewKind === 'annual' ? '年度' : '报告期'
  return (
    <FinChartScroller
      resetKey={viewKind + '|' + metric.key + '|' + rows.length}
      label={metric.label + ' ' + kindText + '历史滚动'}
    >
      {chart}
    </FinChartScroller>
  )
}

interface IndicatorTableRow {
  label: string
  kind: FinValueKind
  values: (number | null)[]
  yoy?: (number | null)[] | null
  group?: boolean
}

/** 主要指标分组表：组标题整行，值 + 同比小字；全部期数时固定列宽 + 首列冻结。 */
function FinIndicatorTable({ view, scrollable }: { view: FinView; scrollable: boolean }) {
  const narrow = useNarrowScreen()
  const periods = view.metrics
  const scrolling = narrow ? periods.length > 0 : scrollable && periods.length > SCROLL_OVER_PERIODS
  const firstWidth = narrow ? NARROW_FIRST_WIDTH : SCROLL_FIRST_WIDTH
  const periodColWidth = narrow ? NARROW_PERIOD_WIDTH : SCROLL_PERIOD_WIDTH
  const rows: IndicatorTableRow[] = []
  view.indicator_groups.forEach((group) => {
    rows.push({ label: group.title, kind: 'money', values: [], group: true })
    group.rows.forEach((item) => {
      rows.push({ label: item.label, kind: item.kind, values: item.values, yoy: item.yoy })
    })
  })
  const columns: ColumnsType<IndicatorTableRow> = [
    {
      title: '指标',
      dataIndex: 'label',
      width: scrolling ? firstWidth : '24%',
      fixed: scrolling ? ('left' as const) : undefined,
      onCell: (row) => (row.group ? { colSpan: scrolling ? 1 : periods.length + 1 } : {}),
      render: (value: string, row: IndicatorTableRow) =>
        row.group ? (
          <span className="security-fin-group-title">{value}</span>
        ) : (
          <span className="security-fin-row-label">{value}</span>
        ),
    },
    ...periods.map((period, index) => ({
      title: <span title={period.report_date}>{period.period}</span>,
      key: period.report_date + '-' + index,
      width: scrolling ? periodColWidth : periodWidth(periods.length),
      align: 'right' as const,
      onCell: (row: IndicatorTableRow) =>
        row.group ? { colSpan: scrolling ? (index === 0 ? periods.length : 0) : 0 } : {},
      render: (_: unknown, row: IndicatorTableRow) => {
        if (row.group) return null
        const value = row.values[index] ?? null
        const yoy = row.yoy ? (row.yoy[index] ?? null) : null
        return (
          <span className="security-fin-cell">
            <span className="security-fin-num" title={exactText(value)}>
              {finCellText(row.kind, value)}
            </span>
            {row.yoy ? (
              <small className={'security-fin-yoy ' + toneOf(yoy)}>{signedPct(yoy)}</small>
            ) : null}
          </span>
        )
      },
    })),
  ]
  return (
    <Table<IndicatorTableRow>
      className="security-fin-table"
      rowKey="label"
      size="small"
      tableLayout="fixed"
      columns={columns}
      dataSource={rows}
      pagination={false}
      scroll={
        scrolling ? { x: firstWidth + periods.length * periodColWidth } : undefined
      }
      rowClassName={(row) => (row.group ? 'security-fin-group-row' : '')}
    />
  )
}

/** 三大报表全量：行 = 科目（含分节标题），列 = 报告期（最新在左）。 */
function FinStatementTable({
  rows,
  periods,
  scrollable,
}: {
  rows: FinStatementRow[]
  periods: FinancialRow[]
  scrollable: boolean
}) {
  const narrow = useNarrowScreen()
  const scrolling = narrow ? periods.length > 0 : scrollable && periods.length > SCROLL_OVER_PERIODS
  const firstWidth = narrow ? NARROW_FIRST_WIDTH : SCROLL_FIRST_WIDTH
  const periodColWidth = narrow ? NARROW_PERIOD_WIDTH : SCROLL_PERIOD_WIDTH
  const columns: ColumnsType<FinStatementRow> = [
    {
      title: '科目',
      dataIndex: 'label',
      width: scrolling ? firstWidth : '24%',
      fixed: scrolling ? ('left' as const) : undefined,
      onCell: (row) => (row.section ? { colSpan: scrolling ? 1 : periods.length + 1 } : {}),
      render: (value: string, row: FinStatementRow) =>
        row.section ? (
          <span className="security-fin-group-title">{value}</span>
        ) : (
          <span className="security-fin-row-label">{value}</span>
        ),
    },
    ...periods.map((period, index) => ({
      title: <span title={period.report_date}>{period.period}</span>,
      key: period.report_date + '-' + index,
      width: scrolling ? periodColWidth : periodWidth(periods.length),
      align: 'right' as const,
      onCell: (row: FinStatementRow) =>
        row.section ? { colSpan: scrolling ? (index === 0 ? periods.length : 0) : 0 } : {},
      render: (_: unknown, row: FinStatementRow) => {
        if (row.section) return null
        const value = row.values[index] ?? null
        return (
          <span className="security-fin-num" title={exactText(value)}>
            {finCellText(row.kind, value)}
          </span>
        )
      },
    })),
  ]
  return (
    <Table<FinStatementRow>
      className="security-fin-table"
      rowKey="label"
      size="small"
      tableLayout="fixed"
      columns={columns}
      dataSource={rows}
      pagination={false}
      scroll={
        scrolling ? { x: firstWidth + periods.length * periodColWidth } : undefined
      }
      rowClassName={(row) => (row.section ? 'security-fin-group-row' : '')}
    />
  )
}

/** 财务摘要的页签条：左 四个报表页签，右 近 6 期 / 全部 + 年度 / 报告期。 */
function FinNav({
  tab,
  onTab,
  viewKind,
  onView,
  detail,
  span,
  onSpan,
  periodCount,
}: {
  tab: FinTab
  onTab: (key: FinTab) => void
  viewKind: FinViewKind
  onView: (key: FinViewKind) => void
  detail: FinancialDetail
  span: FinSpan
  onSpan: (key: FinSpan) => void
  periodCount: number
}) {
  return (
    <div className="security-fin-nav">
      <div className="security-fin-nav-tabs" role="tablist" aria-label="财务报表">
        {FIN_TABS.map((item) => (
          <button
            key={item.key}
            type="button"
            role="tab"
            aria-selected={item.key === tab}
            className={'security-fin-nav-tab' + (item.key === tab ? ' active' : '')}
            onClick={() => onTab(item.key)}
          >
            {item.label}
          </button>
        ))}
      </div>
      <div className="security-fin-controls">
        {periodCount > RECENT_PERIODS ? (
          <div className="security-fin-window" role="group" aria-label="显示期数">
            {FIN_SPANS.map((item) => (
              <button
                key={item.key}
                type="button"
                aria-pressed={item.key === span}
                className={'security-fin-view-tab' + (item.key === span ? ' active' : '')}
                onClick={() => onSpan(item.key)}
              >
                {item.label}
              </button>
            ))}
          </div>
        ) : null}
        <div className="security-fin-views" role="group" aria-label="报告维度">
          {FIN_VIEWS.map((item) => (
            <button
              key={item.key}
              type="button"
              aria-pressed={item.key === viewKind}
              disabled={!detail[item.key]}
              className={'security-fin-view-tab' + (item.key === viewKind ? ' active' : '')}
              onClick={() => onView(item.key)}
            >
              {item.label}
            </button>
          ))}
        </div>
      </div>
    </div>
  )
}

/** 财务摘要：主要指标分组表 + 柱图 + 三大报表全量（年度 / 报告期）；无明细时回退旧年度柱图。 */
export function FinancialsCard({ data }: { data: FinancialsData | null }) {
  const [metricKey, setMetricKey] = useState<FinKey>('revenue')
  const [tab, setTab] = useState<FinTab>('indicators')
  const [viewKind, setViewKind] = useState<FinViewKind>('annual')
  // 默认展示全部期数（仍可手动切回近 6 期）
  const [span, setSpan] = useState<FinSpan>('all')
  const detail = data?.detail ?? null
  const rawView = detail ? detail[viewKind] : null
  const view = useMemo(
    () => (rawView ? windowedView(rawView, span) : null),
    [rawView, span],
  )
  const metric = FIN_METRICS.find((item) => item.key === metricKey) ?? FIN_METRICS[0]
  // 柱图 props 必须跨父组件重渲染保持稳定：行情 10 秒轮询会让本页重渲染，
  // 新数组 / 新函数会让 ECharts option 重建并重置滑块窗口
  const formatFinValue = useCallback(
    (value: number | null) => finText(metric.kind, value),
    [metric.kind],
  )
  const chartRows = useMemo(() => (view ? [...view.metrics].reverse() : []), [view])
  if (!data) return null
  const unit = data.currency === 'HKD' ? '港元' : '元'
  const meta = [data.report_period ? '最新 ' + data.report_period : '', '金额单位 ' + unit]
    .filter(Boolean)
    .join(' · ')
  const hasDetail = Boolean(detail && (detail.annual || detail.report))
  const tabLabel = FIN_TABS.find((item) => item.key === tab)?.label ?? ''
  const allMode = span === 'all'
  return (
    <section className="security-insight-card" aria-label="财务摘要">
      <div className="security-insight-head">
        <strong>财务摘要</strong>
        <span>{meta}</span>
      </div>
      <div className="security-insight-body">
        {hasDetail && detail ? (
          <FinNav
            tab={tab}
            onTab={setTab}
            viewKind={viewKind}
            onView={setViewKind}
            detail={detail}
            span={span}
            onSpan={setSpan}
            periodCount={rawView ? rawView.metrics.length : 0}
          />
        ) : null}
        {!hasDetail ? (
          <>
            <FinMetricTabs metricKey={metricKey} onMetric={setMetricKey} />
            <FinBarChart
              rows={data.annual}
              viewKind="annual"
              metric={metric}
              formatValue={formatFinValue}
            />
          </>
        ) : null}
        {hasDetail && tab === 'indicators' ? (
          <>
            <FinMetricTabs metricKey={metricKey} onMetric={setMetricKey} />
            {view ? (
              <>
                <FinBarChart
                  rows={chartRows}
                  viewKind={viewKind}
                  metric={metric}
                  formatValue={formatFinValue}
                />
                {view.indicator_groups.length ? (
                  <FinIndicatorTable
                    key={'indicators-' + viewKind + '-' + span}
                    view={view}
                    scrollable={allMode}
                  />
                ) : (
                  <div className="security-insight-empty">暂无指标数据</div>
                )}
              </>
            ) : (
              <div className="security-insight-empty">暂无该维度数据</div>
            )}
          </>
        ) : null}
        {hasDetail && tab !== 'indicators' ? (
          view ? (
            view.statements[tab].length ? (
              <FinStatementTable
                key={tab + '-' + viewKind + '-' + span}
                rows={view.statements[tab]}
                periods={view.metrics}
                scrollable={allMode}
              />
            ) : (
              <div className="security-insight-empty">暂无{tabLabel}数据</div>
            )
          ) : (
            <div className="security-insight-empty">暂无该维度数据</div>
          )
        ) : null}
        {detail?.warning ? <div className="snap-warning">{detail.warning}</div> : null}
        {data.warning ? <div className="snap-warning">{data.warning}</div> : null}
      </div>
    </section>
  )
}

/** 同行比较：同行业按总市值前 10；行点击或点名称打开该票个股页。 */
export function PeersTable({
  data,
  onOpen,
}: {
  data: PeersData | null
  onOpen: (row: PeerRow) => void
}) {
  const narrow = useNarrowScreen()
  if (!data) return null
  const columns: ColumnsType<PeerRow> = [
    {
      title: '名称',
      dataIndex: 'name',
      render: (value: string, row: PeerRow) => (
        <span className="security-peer-name">
          <button
            type="button"
            className="security-peer-link"
            onClick={(event) => {
              event.stopPropagation()
              onOpen(row)
            }}
          >
            {value}
          </button>
          <small>{row.code}</small>
        </span>
      ),
    },
    {
      title: '现价',
      dataIndex: 'price',
      width: 100,
      align: 'right',
      render: (value: number | null) => fixed(value, 2),
    },
    {
      title: '涨跌幅',
      dataIndex: 'change_pct',
      width: 110,
      align: 'right',
      render: (value: number | null) => (
        <span className={toneOf(value)}>{signedPct(value, 2)}</span>
      ),
    },
    {
      title: '总市值',
      dataIndex: 'market_cap',
      width: 130,
      align: 'right',
      render: (value: number | null) => moneyText(value),
    },
    {
      title: 'PE(TTM)',
      dataIndex: 'pe_ttm',
      width: 110,
      align: 'right',
      render: (value: number | null) => fixed(value, 1),
    },
    { title: 'PB', dataIndex: 'pb', width: 90, align: 'right', render: (value: number | null) => fixed(value, 2) },
    { title: 'ROE', dataIndex: 'roe_pct', width: 100, align: 'right', render: (value: number | null) => pct(value) },
  ]
  const meta = data.industry ? data.industry + ' · 按总市值前 ' + data.items.length : ''
  return (
    <section className="security-insight-card" aria-label="同行比较">
      <div className="security-insight-head">
        <strong>同行比较</strong>
        <span>{meta}</span>
      </div>
      <div className="security-insight-body">
        {data.items.length ? (
          <Table<PeerRow>
            rowKey="code"
            size="small"
            tableLayout="fixed"
            columns={columns}
            dataSource={data.items}
            pagination={false}
            scroll={narrow ? { x: 820 } : undefined}
            onRow={(row) => ({ onClick: () => onOpen(row), className: 'security-peer-row' })}
          />
        ) : (
          <div className="security-insight-empty">{data.warning || '暂无同行数据'}</div>
        )}
      </div>
    </section>
  )
}
