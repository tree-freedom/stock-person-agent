import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import {
  Alert,
  Button,
  Card,
  Col,
  Collapse,
  Descriptions,
  Dropdown,
  Empty,
  Progress,
  Row,
  Segmented,
  Skeleton,
  Space,
  Table,
  Tabs,
  Typography,
  message,
} from 'antd'
import {
  ArrowLeftOutlined,
  CheckCircleFilled,
  CheckCircleOutlined,
  EditOutlined,
  FileTextOutlined,
  LinkOutlined,
  LoadingOutlined,
  ReadOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import dayjs from 'dayjs'
import utc from 'dayjs/plugin/utc'
import { api } from '../api'
import { date, dateTime, pct, quoteClock, signedPct } from '../format'
import { useQuotePolling } from '../hooks/useQuotePolling'
import type { BriefData, Catalyst, CheckpointItem, ClaimItem, DocumentItem, FinancialsData, FrameworkCheck, FrameworkCheckItem, KlineData, Metric, MinuteData, PeerRow, PeersData, PositionItem, ReportDiffRow, ResearchReport, ResearchStatus, ReturnsData, RoleLens, RoleReview, Scenario, SecurityDetailData, StatsData, ThesisData, TrainingQuote } from '../types'
import { FinancialsCard, PeersTable, ReturnsCard, StatsCard } from '../components/SecurityInsights'
import { SecurityOutline, type OutlineNode } from '../components/SecurityOutline'
import { EvidenceList, PriorityTag, ResearchPointList, confidenceText } from '../components/Common'
import KLineChart, {
  KLINE_DEFAULT_RANGE,
  type MaFlags,
  type MaKey,
} from '../components/KLineChart'
import MinuteChart from '../components/MinuteChart'
import RecordTradeModal from '../components/RecordTradeModal'
import TriggerModal from '../components/TriggerModal'
import ReitValuationSection, { isReitIndustry } from '../components/ReitValuationSection'
import { StateTag, type Tone } from '../components/StateTag'
import { pnlClass } from '../trainingShared'

dayjs.extend(utc)

/** 助理来源可带的研报页签参数（与 Tabs 的 key 一致）。 */
const SECURITY_TABS = new Set(['thesis', 'check', 'overview', 'fundamentals', 'roles', 'evidence'])
/** 助理来源可带的区块参数 → 页面内定位选择器。 */
const SECURITY_SECTION_SELECTORS: Record<string, string> = {
  quote: '.security-quote-grid',
  financials: '.security-insight-card[aria-label="财务摘要"]',
  docs: '.security-docs',
}
const SECTION_SCROLL_OFFSET = 12

/** 估值回归靠什么：盈利涨上来、估值倍数修复，还是两者都有。 */
const MECHANISM_LABELS: Record<string, string> = {
  earnings_growth: '盈利增长',
  multiple_recovery: '估值修复',
  both: '盈利+估值',
}

/** 财务指标的英文趋势枚举翻成中文；不认识的保留原文。 */
const TREND_TAGS: Record<string, { text: string; tone: Tone }> = {
  improving: { text: '改善', tone: 'ok' },
  deteriorating: { text: '恶化', tone: 'bad' },
  stable: { text: '平稳', tone: 'neutral' },
  unclear: { text: '不明确', tone: 'neutral' },
}

function trendTag(value: string): { text: string; tone: Tone } | null {
  if (!value) return null
  return TREND_TAGS[value] ?? { text: value, tone: 'neutral' }
}

/** 公告材料类型：库里的英文枚举翻成中文；不认识的保留原值。 */
const DOC_TYPE_TEXT: Record<string, string> = {
  announcement: '公告',
  annual_report: '年报',
  quarterly_report: '季报',
  interim_report: '中期报告',
}

/** 催化剂分类：模型会给英文枚举，也会直接写中文，两种都接。 */
const CATALYST_CATEGORY_TEXT: Record<string, string> = {
  asset_quality: '资产质量',
  balance_sheet: '资产负债表',
  business: '业务',
  'business development': '业务拓展',
  capital: '资本',
  capital_allocation: '资本配置',
  'capital allocation': '资本配置',
  capital_return: '资本回报',
  corporate_action: '公司行动',
  cost: '成本',
  dividend: '股息',
  earnings: '业绩',
  governance: '公司治理',
  macro: '宏观',
  margin: '利润率',
  operating: '经营',
  policy: '政策',
  portfolio: '组合调整',
  product: '产品',
  segment: '分部',
  shareholder_return: '股东回报',
}

function categoryText(value: string): string {
  return CATALYST_CATEGORY_TEXT[value] ?? CATALYST_CATEGORY_TEXT[value.trim().toLowerCase()] ?? value
}

/** 版本差异表里的研究优先级也是英文枚举，翻成和页头同一套中文。 */
const PRIORITY_DIFF_TEXT: Record<string, string> = {
  high: '高优先级',
  medium: '中优先级',
  low: '低优先级',
  insufficient_data: '数据不足',
}

function diffText(row: ReportDiffRow, value: string): string {
  if (row.field === 'research_priority') {
    return PRIORITY_DIFF_TEXT[value] ?? PRIORITY_DIFF_TEXT[value.trim().toLowerCase()] ?? value
  }
  return value
}

function formatElapsed(seconds: number) {
  const total = Math.max(0, Math.floor(seconds))
  const minutes = Math.floor(total / 60)
  const rest = total % 60
  return minutes > 0 ? minutes + ' 分 ' + String(rest).padStart(2, '0') + ' 秒' : rest + ' 秒'
}

type ChartPeriod = 'minute' | 'day' | 'week' | 'month'
type KlinePeriod = 'day' | 'week' | 'month'

const PERIOD_LABEL: Record<KlinePeriod, string> = { day: '日线', week: '周线', month: '月线' }
const PERIOD_K: Record<KlinePeriod, string> = { day: '日K', week: '周K', month: '月K' }

/** 涨跌额：保留两位小数，正数带 +。 */
function signedNumber(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return '—'
  const rounded = Number(value.toFixed(2))
  return (rounded > 0 ? '+' : '') + rounded.toFixed(2)
}

/** 成交额：与交易页摘要条同一口径（亿 / 万）。 */
function bigMoney(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return '—'
  if (value >= 1e8) return (value / 1e8).toFixed(2) + '亿'
  if (value >= 1e4) return (value / 1e4).toFixed(2) + '万'
  return value.toFixed(0)
}

/** 成交量：A 股单位手、港股单位股。 */
function handVolume(value: number | null | undefined, market: string): string {
  if (value == null) return '—'
  const unit = market === 'HK' ? '股' : '手'
  if (value >= 1e8) return (value / 1e8).toFixed(2) + '亿' + unit
  if (value >= 1e4) return (value / 1e4).toFixed(2) + '万' + unit
  return Math.round(value).toLocaleString('zh-CN') + unit
}

function ratioText(value: number | null | undefined): string {
  return value == null ? '—' : value.toFixed(2) + '%'
}

/** 股本：流通市值（元）÷ 现价。 */
function shareCount(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return '—'
  if (value >= 1e8) return (value / 1e8).toFixed(2) + '亿股'
  if (value >= 1e4) return (value / 1e4).toFixed(2) + '万股'
  return Math.round(value).toLocaleString('zh-CN') + '股'
}

/** 行情时间：A 股 20261215161436 / 港股 2026/12/15 16:08:53 → 2026-12-15 16:14。 */
function quoteTime(asOf: string | undefined): string {
  if (!asOf) return ''
  let digits = ''
  for (const ch of asOf) {
    if (ch >= '0' && ch <= '9') digits += ch
  }
  if (digits.length < 12) return ''
  return digits.slice(0, 4) + '-' + digits.slice(4, 6) + '-' + digits.slice(6, 8) + ' ' + digits.slice(8, 10) + ':' + digits.slice(10, 12)
}

function ResearchRunCard({
  status,
  elapsed,
  onRetry,
  onCancel,
  onOpenSettings,
  retrying,
  cancelling,
}: {
  status: ResearchStatus
  elapsed: number
  onRetry: () => void
  onCancel: () => void
  onOpenSettings: () => void
  retrying: boolean
  cancelling: boolean
}) {
  if (status.status === 'running' || status.status === 'cancelling') {
    const percent = Math.round((status.step / Math.max(1, status.total)) * 100)
    return (
      <Card className="research-run-card">
        <div className="rr-head">
          <div>
            <Typography.Text className="rr-label">深度研究</Typography.Text>
            <Typography.Title level={4}>{status.stage || '准备材料'}</Typography.Title>
            <Typography.Paragraph type="secondary" className="rr-detail">
              {status.cancelling ? '正在停止：当前步骤结束后退出' : status.detail || '后台任务正在启动'}
            </Typography.Paragraph>
          </div>
          <div className="rr-clock">
            <span>已用时</span>
            <strong>{formatElapsed(elapsed)}</strong>
            <small>
              第 {status.step}/{status.total} 步
            </small>
          </div>
        </div>
        <Progress percent={percent} showInfo={false} />
        <div className="rr-steps">
          {status.steps.map((label, index) => {
            const done = index + 1 < status.step
            const active = index + 1 === status.step
            return (
              <div key={label} className={'rr-step' + (done ? ' done' : '') + (active ? ' active' : '')}>
                {done ? <CheckCircleFilled /> : active ? <LoadingOutlined /> : <i className="rr-dot" />}
                <span>{label}</span>
              </div>
            )
          })}
        </div>
        <div className="rr-actions">
          <Button
            size="small"
            danger
            loading={cancelling}
            disabled={status.cancelling}
            onClick={onCancel}
          >
            {status.cancelling ? '正在停止…' : '暂停研究'}
          </Button>
        </div>
      </Card>
    )
  }

  const failed = status.status === 'failed'
  const cancelled = status.status === 'cancelled'
  const stalled = Boolean(status.stalled) && !failed && !cancelled
  const title = failed
    ? '这次研究没有跑完'
    : cancelled
      ? '研究已暂停'
      : stalled
        ? '研究任务疑似卡住'
        : '研究任务被中断'
  // 失败用 bad，暂停用中性，疑似卡住 / 被中断用 warn：都走 :root 的浅底 + 同色文字
  const tone: Tone = failed ? 'bad' : cancelled ? 'neutral' : 'warn'
  const tagText = failed ? '失败' : cancelled ? '已暂停' : stalled ? '疑似卡住' : '被中断'
  const detail =
    status.detail ||
    (stalled
      ? '进度超过 20 分钟没有更新，后台线程可能已经卡死。'
      : '服务重启导致后台任务丢失，需要重新发起。')
  return (
    <Card className="research-run-card">
      <div className="rr-head">
        <div>
          <Typography.Text className="rr-label">深度研究</Typography.Text>
          <Typography.Title level={4}>{title}</Typography.Title>
        </div>
        <StateTag tone={tone}>{tagText}</StateTag>
      </div>
      <div className={'rr-fail-detail rr-fail-' + tone}>{detail}</div>
      <div className="rr-actions">
        <Button size="small" icon={<ReloadOutlined />} loading={retrying} onClick={onRetry}>
          重新发起研究
        </Button>
        {failed && /ARK_API_KEY|未配置模型/.test(status.detail || '') ? (
          <Button size="small" type="link" onClick={onOpenSettings}>
            去设置 → 研究模型
          </Button>
        ) : null}
      </div>
    </Card>
  )
}

/** 财务指标：一张卡里两列对照，名称 + 趋势标签、数值、解读、证据，不再一格一张小卡。 */
function Metrics({ report }: { report: ResearchReport }) {
  if (!report.financial_metrics.length) return null
  return (
    <Card title="财务指标">
      <div className="metric-grid">
        {report.financial_metrics.map((metric: Metric) => {
          const trend = trendTag(metric.trend)
          return (
            <div className="metric-item" key={metric.name}>
              <div className="metric-head">
                <span className="metric-name">{metric.name}</span>
                {trend ? <StateTag tone={trend.tone}>{trend.text}</StateTag> : null}
              </div>
              <strong className="metric-value">{metric.current_value}</strong>
              <Typography.Paragraph>{metric.interpretation}</Typography.Paragraph>
              <EvidenceList items={metric.evidence} />
            </div>
          )
        })}
      </div>
    </Card>
  )
}

/** 三种情景：三列并排，颜色只放在情景标签上，不用彩色顶边。 */
function ScenarioCards({ scenarios }: { scenarios: Scenario[] }) {
  const labels: Record<string, string> = { bull: '乐观情景', base: '基准情景', bear: '悲观情景' }
  if (!scenarios.length) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无情景分析" />
  return (
    <div className="scenario-grid">
      {scenarios.map((scenario) => (
        <div className={'scenario-item ' + scenario.name} key={scenario.name}>
          <StateTag tone={scenario.name === 'bull' ? 'ok' : scenario.name === 'bear' ? 'bad' : 'neutral'}>
            {labels[scenario.name] ?? scenario.name}
          </StateTag>
          <Typography.Title level={5}>{scenario.thesis}</Typography.Title>
          <span className="item-label">关键假设</span>
          <ul>
            {scenario.assumptions.map((item) => <li key={item}>{item}</li>)}
          </ul>
          <span className="item-label">观察信号</span>
          <ul>
            {scenario.signposts.map((item) => <li key={item}>{item}</li>)}
          </ul>
        </div>
      ))}
    </div>
  )
}

/** 催化剂：两列并排，分类和时间窗翻成中文，确认信号与失效条件左右对照。 */
function CatalystCards({ catalysts }: { catalysts: Catalyst[] }) {
  if (!catalysts.length) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无明确催化剂" />
  return (
    <div className="catalyst-grid">
      {catalysts.map((item, index) => {
        const meta = [
          item.confidence ? '把握度 ' + confidenceText(item.confidence) : '',
          item.time_window,
        ].filter(Boolean).join(' · ')
        return (
          <div className="catalyst-item" key={item.title + '-' + index}>
            <div className="item-meta">
              {item.category ? <StateTag tone="neutral">{categoryText(item.category)}</StateTag> : null}
              {meta ? <span className="item-meta-text">{meta}</span> : null}
            </div>
            <Typography.Title level={5}>{item.title}</Typography.Title>
            <Typography.Paragraph>{item.impact_path}</Typography.Paragraph>
            <div className="item-cols">
              <div>
                <span className="item-label">确认信号</span>
                <ul>{item.confirmation_signals.map((signal) => <li key={signal}>{signal}</li>)}</ul>
              </div>
              <div>
                <span className="item-label">失效条件</span>
                <ul>{item.invalidation_conditions.map((condition) => <li key={condition}>{condition}</li>)}</ul>
              </div>
            </div>
            <EvidenceList items={item.evidence} />
          </div>
        )
      })}
    </div>
  )
}

function LensCard({ lens, title }: { lens: RoleLens; title: string }) {
  // 三个角色是并列视角，不是状态：风控用红（提防），基本面用琥珀，其余用绿
  const tone: Tone = lens.role === 'risk' ? 'bad' : lens.role === 'fundamental' ? 'warn' : 'ok'
  return (
    <Card
      className="lens-card"
      title={<StateTag tone={tone}>{title}</StateTag>}
      extra={<span className="lens-confidence">把握度 {confidenceText(lens.confidence)}</span>}
    >
      <Typography.Paragraph>{lens.view}</Typography.Paragraph>
      <span className="item-label">关键信号</span>
      <ul>
        {lens.key_signals.map((signal, index) => <li key={index}>{signal}</li>)}
      </ul>
      {lens.target_price_low != null && lens.target_price_high != null ? (
        <span className="lens-target">目标价 {lens.target_price_low.toFixed(2)} – {lens.target_price_high.toFixed(2)}</span>
      ) : null}
      {lens.objection ? (
        <div className="lens-objection">
          <span className="lens-objection-tag">异议</span>
          <span className="lens-objection-text">{lens.objection}</span>
        </div>
      ) : null}
    </Card>
  )
}

function RoleReviewPanel({ review }: { review: RoleReview }) {
  return (
    <div className="role-review">
      <Row gutter={[16, 12]}>
        <Col xs={24} xl={8}><LensCard lens={review.technical} title="技术派" /></Col>
        <Col xs={24} xl={8}><LensCard lens={review.fundamental} title="基本面派" /></Col>
        <Col xs={24} xl={8}><LensCard lens={review.risk} title="风控" /></Col>
      </Row>
      <Card className="crosscheck-card" title="交叉对账">
        <Row gutter={[24, 12]}>
          <Col xs={24} xl={12}>
            <span className="item-label">共识</span>
            <ul>{review.cross_check.agreements.map((item, index) => <li key={index}>{item}</li>)}</ul>
          </Col>
          <Col xs={24} xl={12}>
            <span className="item-label">冲突</span>
            <ul>{review.cross_check.conflicts.map((item, index) => <li key={index}>{item}</li>)}</ul>
          </Col>
        </Row>
        <Typography.Paragraph className="crosscheck-resolution">
          <strong>裁决</strong>{review.cross_check.resolution}
        </Typography.Paragraph>
        {review.cross_check.target_price_adjustment ? (
          <Typography.Text type="secondary">目标价处理：{review.cross_check.target_price_adjustment}</Typography.Text>
        ) : null}
      </Card>
    </div>
  )
}

type SnapshotMineProps = {
  watch: { thesis_note: string; added_at: string } | null
  mine: PositionItem | null
  triggers: SecurityDetailData['triggers']
}

/**
 * 「我的」信息条：持仓 / 提醒 / 自选 / 理由，放在页头标的名下方一行；
 * 全空时调用方不渲染这一行。
 */
function MineStrip({ watch, mine, triggers }: SnapshotMineProps) {
  const holding = mine
    ? mine.shares.toLocaleString() + ' 股 · 成本 ' + (mine.avg_cost == null ? '—' : mine.avg_cost.toFixed(3))
    : ''
  return (
    <div className="security-mine">
      {mine ? (
        <span className="security-mine-item"><span>持仓</span><strong title={holding}>{holding}</strong></span>
      ) : null}
      {triggers.map((item) => {
        const text = (item.direction === 'at_or_below' ? '≤ ' : '≥ ') + item.target_price.toFixed(2)
        return (
          <span className="security-mine-item" key={item.id}><span>提醒</span><strong title={text}>{text}</strong></span>
        )
      })}
      {watch ? (
        <span className="security-mine-item"><span>自选</span><strong>{date(watch.added_at)} 加入</strong></span>
      ) : null}
      {watch && watch.thesis_note ? (
        <span className="security-mine-item security-mine-note"><span>理由</span><strong title={watch.thesis_note}>{watch.thesis_note}</strong></span>
      ) : null}
    </div>
  )
}

/**
 * 估值与回报：库里算好的估值分位与回报（brief），不靠研报也不调模型。
 * 现价搬到页头行情头，其余两列贴成右栏数据卡；warning 非空时贴卡底一行。
 */
function BriefStrip({ brief }: { brief: BriefData }) {
  // 与关键统计卡同一精度：亿保留 1 位小数
  const money = (value: number | null) => (value == null ? '—' : (value / 1e8).toFixed(1) + ' 亿')
  const num = (value: number | null, digits = 1) => (value == null ? '—' : value.toFixed(digits))
  const tone = (value: number | null) => (value == null ? undefined : value >= 0 ? 'sim-up' : 'sim-down')
  const cells: { label: string; value: string; tone?: string }[] = [
    { label: 'PE(TTM)', value: num(brief.pe_ttm) },
    { label: 'PB', value: num(brief.pb, 2) },
    { label: 'PE 三年分位', value: pct(brief.pe_percentile_3y) },
    { label: 'PB 三年分位', value: pct(brief.pb_percentile_3y) },
    { label: 'ROE', value: pct(brief.roe_now) },
    { label: '总市值', value: money(brief.market_cap) },
    { label: '近一年', value: signedPct(brief.return_1y_pct), tone: tone(brief.return_1y_pct) },
    { label: '距 52 周高点', value: signedPct(brief.distance_from_52w_high_pct), tone: tone(brief.distance_from_52w_high_pct) },
  ]
  return (
    <section className="security-side-card" aria-label="估值与回报">
      <div className="security-side-head">
        <strong>估值与回报</strong>
        <span>数据截至 {date(brief.as_of)}</span>
      </div>
      <div className="security-side-body">
        <div className="security-side-cells">
          {cells.map((cell) => (
            <div className="security-side-cell" key={cell.label}>
              <span>{cell.label}</span>
              <strong className={cell.tone}>{cell.value}</strong>
            </div>
          ))}
        </div>
        {brief.warning ? <div className="snap-warning">{brief.warning}</div> : null}
      </div>
    </section>
  )
}

/**
 * 行情数据：当日行情摘要（昨收 / 今开 / 最高 / 最低 / 换手 / 振幅 / 涨跌停 / 总量 / 总额），
 * 港股没有涨跌停（limit_up / limit_down 为空）就不出这两格；卡头右侧「展开 / 折叠」补看
 * 量比 / 内盘 / 外盘 / 均价 / 流通股 / 流通值（A 股）或量比 / 52 周最高 / 52 周最低（港股）。
 * 收起态保持 A 股 10 格 / 港股 8 格与左图卡 506 对齐；展开后允许右栏高于图卡。
 */
function MarketDataCard({ quote, market, stale }: { quote: TrainingQuote | null; market: string; stale: boolean }) {
  const [expanded, setExpanded] = useState(false)
  const fixed = (value: number | null | undefined) => (value == null ? '—' : value.toFixed(2))
  const isHk = market === 'HK'
  const showLimit = quote ? quote.limit_up != null || quote.limit_down != null : market === 'A'
  const cells: { label: string; value: string; tone?: string }[] = [
    { label: '昨收', value: fixed(quote?.prev_close) },
    { label: '今开', value: fixed(quote?.open) },
    { label: '最高', value: fixed(quote?.high) },
    { label: '最低', value: fixed(quote?.low) },
    { label: '换手', value: ratioText(quote?.turnover_pct) },
    { label: '振幅', value: ratioText(quote?.amplitude) },
    ...(showLimit
      ? [
          { label: '涨停', value: fixed(quote?.limit_up), tone: 'sim-up' },
          { label: '跌停', value: fixed(quote?.limit_down), tone: 'sim-down' },
        ]
      : []),
    { label: '总量', value: handVolume(quote?.volume, market) },
    { label: '总额', value: bigMoney(quote?.amount) },
  ]
  const floatShares =
    quote?.float_cap != null && quote?.price != null && quote.price > 0
      ? quote.float_cap / quote.price
      : null
  const more: { label: string; value: string; tone?: string }[] = isHk
    ? [
        { label: '量比', value: fixed(quote?.volume_ratio) },
        { label: '52 周最高', value: fixed(quote?.week52_high) },
        { label: '52 周最低', value: fixed(quote?.week52_low) },
      ]
    : [
        { label: '量比', value: fixed(quote?.volume_ratio) },
        { label: '内盘', value: handVolume(quote?.inner_volume, market) },
        { label: '外盘', value: handVolume(quote?.outer_volume, market) },
        { label: '均价', value: fixed(quote?.avg_price) },
        { label: '流通股', value: shareCount(floatShares) },
        { label: '流通值', value: bigMoney(quote?.float_cap) },
      ]
  const rows = expanded ? [...cells, ...more] : cells
  const time = quoteTime(quote?.as_of)
  const clock = quoteClock(quote?.as_of)
  return (
    <section className="security-side-card" aria-label="行情数据">
      <div className="security-side-head">
        <strong>行情数据</strong>
        <span className="security-side-tools">
          {clock ? (
            <span className={'quote-stamp' + (stale ? ' is-stale' : '')} title={time ? '行情时间 ' + time : undefined}>
              更新于 {clock}
            </span>
          ) : null}
          <button
            type="button"
            className="security-side-toggle"
            aria-expanded={expanded}
            onClick={() => setExpanded((open) => !open)}
          >
            {expanded ? '折叠 ▴' : '展开 ▾'}
          </button>
        </span>
      </div>
      <div className="security-side-body">
        <div className="security-side-cells">
          {rows.map((cell) => (
            <div className="security-side-cell" key={cell.label}>
              <span>{cell.label}</span>
              <strong className={cell.tone}>{cell.value}</strong>
            </div>
          ))}
        </div>
      </div>
    </section>
  )
}

/**
 * 个股详情行情图卡：分时 / 日K / 周K / 月K（无时间窗选择器，K 线默认显示最近若干根并缓存缩放），
 * 复用交易页的 MinuteChart / KLineChart（均线开关、滚轮缩放、拖拽、双击 / 复位都在组件里）。
 * 分时 60 秒静默刷新（后台跳过）；K 线按周期一次取上市以来全部（days=0，后端缓存 600s）。
 */
function QuoteChart({ market, code }: { market: string; code: string }) {
  const [period, setPeriod] = useState<ChartPeriod>('day')
  const [kline, setKline] = useState<KlineData | null>(null)
  const [klineLoading, setKlineLoading] = useState(false)
  const [klineError, setKlineError] = useState(false)
  const [klineReload, setKlineReload] = useState(0)
  const [minute, setMinute] = useState<MinuteData | null>(null)
  const [minuteLoading, setMinuteLoading] = useState(false)
  const [minuteError, setMinuteError] = useState(false)
  const [minuteReload, setMinuteReload] = useState(0)
  const [maOn, setMaOn] = useState<MaFlags>({ ma5: true, ma10: true, ma20: true, ma60: true, vma5: true, vma10: true })
  const [chartCustom, setChartCustom] = useState(false)
  const [resetKey, setResetKey] = useState(0)
  const klineSeq = useRef(0)
  const minuteSeq = useRef(0)

  useEffect(() => {
    if (period === 'minute') {
      klineSeq.current += 1
      setKline(null)
      setKlineError(false)
      setKlineLoading(false)
      return
    }
    klineSeq.current += 1
    const seq = klineSeq.current
    let alive = true
    setKlineLoading(true)
    setKline(null)
    setKlineError(false)
    void (async () => {
      try {
        const body = await api.trainingKline(market, code, 0, period)
        if (alive && seq === klineSeq.current) {
          if (body.error) {
            setKlineError(true)
          } else {
            setKline(body)
          }
        }
      } catch {
        if (alive && seq === klineSeq.current) setKlineError(true)
      } finally {
        if (alive && seq === klineSeq.current) setKlineLoading(false)
      }
    })()
    return () => { alive = false }
  }, [market, code, period, klineReload])

  useEffect(() => {
    if (period !== 'minute') {
      minuteSeq.current += 1
      setMinute(null)
      setMinuteError(false)
      setMinuteLoading(false)
      return
    }
    minuteSeq.current += 1
    const seq = minuteSeq.current
    let alive = true
    setMinuteLoading(true)
    setMinute(null)
    setMinuteError(false)
    const load = async (silent: boolean) => {
      try {
        const body = await api.trainingMinute(market, code)
        if (alive && seq === minuteSeq.current) {
          if (body.error) {
            if (!silent) setMinuteError(true)
          } else {
            setMinuteError(false)
            setMinute(body)
          }
        }
      } catch {
        if (alive && seq === minuteSeq.current && !silent) setMinuteError(true)
      } finally {
        if (alive && seq === minuteSeq.current && !silent) setMinuteLoading(false)
      }
    }
    void load(false)
    const timer = window.setInterval(() => {
      if (document.hidden) return
      void load(true)
    }, 60000)
    return () => {
      alive = false
      window.clearInterval(timer)
    }
  }, [market, code, period, minuteReload])

  useEffect(() => {
    setChartCustom(false)
  }, [market, code, period])

  const toggleMa = (key: MaKey) => {
    setMaOn((prev) => ({ ...prev, [key]: !prev[key] }))
  }

  const changePeriod = (next: ChartPeriod) => {
    if (next === period) return
    setPeriod(next)
  }

  const bars = kline?.bars ?? []
  const loading = period === 'minute' ? minuteLoading : klineLoading
  const sourceText =
    period === 'minute'
      ? minute && minute.points.length ? '分时 · 当日' : ''
      : kline?.source ? '前复权 · ' + PERIOD_LABEL[period] : ''

  return (
    <section className="security-chart-card" aria-label="行情走势">
      <div className="security-chart-bar">
        <Segmented
          className="trade-period"
          size="small"
          value={period}
          options={[
            { label: '分时', value: 'minute' },
            { label: '日K', value: 'day' },
            { label: '周K', value: 'week' },
            { label: '月K', value: 'month' },
          ]}
          onChange={(value) => changePeriod(value as ChartPeriod)}
        />
        {period !== 'minute' && chartCustom ? (
          <button
            type="button"
            className="trade-chart-reset"
            title="复位到默认缩放（也可以双击图表）"
            onClick={() => setResetKey((value) => value + 1)}
          >
            复位
          </button>
        ) : null}
        {sourceText ? <span className="security-chart-source">{sourceText}</span> : null}
      </div>
      <div className="security-chart-body">
        {loading ? (
          <div className="security-chart-state">
            <Skeleton active title={false} paragraph={{ rows: 5 }} />
          </div>
        ) : period === 'minute' ? (
          minuteError ? (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="分时加载失败">
              <Button size="small" onClick={() => setMinuteReload((value) => value + 1)}>
                重试
              </Button>
            </Empty>
          ) : minute && minute.points.length ? (
            <MinuteChart data={minute} height={410} />
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有这只票的分时数据" />
          )
        ) : klineError ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={PERIOD_K[period] + '加载失败'}>
            <Button size="small" onClick={() => setKlineReload((value) => value + 1)}>
              重试
            </Button>
          </Empty>
        ) : bars.length ? (
          <KLineChart
            bars={bars}
            period={period}
            range={KLINE_DEFAULT_RANGE[period]}
            height={410}
            maOn={maOn}
            onToggleMa={toggleMa}
            resetKey={resetKey}
            onViewChange={setChartCustom}
          />
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={'还没有这只票的' + PERIOD_K[period] + '数据'} />
        )}
      </div>
    </section>
  )
}

const CHECKPOINT_TAGS: Record<string, { tone: Tone; text: string }> = {
  open: { tone: 'warn', text: '待验证' },
  confirmed: { tone: 'ok', text: '成立' },
  broken: { tone: 'bad', text: '推翻' },
  expired: { tone: 'bad', text: '已过期' },
  dropped: { tone: 'neutral', text: '作废' },
  superseded: { tone: 'neutral', text: '已取代' },
}

/** agent 自动判定的条目：状态旁边标出来，且允许你改回别的判断。 */
function isAutoJudged(row: CheckpointItem): boolean {
  return (row.resolve_note ?? '').startsWith('自动判定：')
}

/** AI 核对过、且给出了明确结论的条目：只在「判成立 / 判推翻」时标出来；「证据不足」不占标签位。 */
function aiTag(row: CheckpointItem): string | null {
  if (!row.ai_verdict || isAutoJudged(row)) return null
  if (row.ai_verdict === 'confirmed') return 'AI：判成立'
  if (row.ai_verdict === 'broken') return 'AI：判推翻'
  return null
}

/** 沉淀下来的判断：跨版本活着的那部分，跟"这一版的跟踪项"不是一回事。 */
function ClaimsPanel({ claims }: { claims: ClaimItem[] }) {
  if (!claims.length) return null
  return (
    <Card title="我的判断" className="claim-panel">
      <div className="claim-grid">
        {claims.map((row) => (
          <div className="claim-row" key={row.id}>
            <div className="claim-tags">
              <StateTag tone="neutral">{row.kind_label}</StateTag>
              <StateTag
                tone={
                  row.status === 'verified'
                    ? 'ok'
                    : row.status === 'rejected'
                      ? 'bad'
                      : row.status === 'validating'
                        ? 'warn'
                        : 'neutral'
                }
              >
                {row.status_label}
              </StateTag>
              <span className="claim-meta">
                v{row.version}
                {row.origin === 'human' ? ' · 我改过' : ''}
              </span>
            </div>
            <div className="claim-statement">{row.statement}</div>
            {row.time_window || row.invalidations.length ? (
              <div className="claim-foot">
                {row.time_window ? <span>时间窗 {row.time_window}</span> : null}
                {row.invalidations.length ? <span>失效条件 {row.invalidations.length} 条</span> : null}
              </div>
            ) : null}
          </div>
        ))}
      </div>
    </Card>
  )
}

/** 对照框架三态：满足 / 不满足 / 缺数据（只读事实，不给买卖建议）。 */
const CHECK_VERDICTS: Record<FrameworkCheckItem['verdict'], { text: string; tone: Tone }> = {
  met: { text: '满足', tone: 'ok' },
  unmet: { text: '不满足', tone: 'warn' },
  missing: { text: '缺数据', tone: 'neutral' },
}

/** 对照框架页签：最新研报逐条对照当前框架的选股口径与研究标准。 */
function FrameworkCheckPanel({ check }: { check: FrameworkCheck }) {
  const { met, unmet, missing } = check.summary
  return (
    <div className="framework-check">
      <div className="framework-check-summary">
        满足 {met} · 不满足 {unmet} · 缺数据 {missing}（框架 v{check.version}）
      </div>
      {check.groups.map((group) => (
        <Card key={group.layer} title={group.layer} className="framework-check-card">
          {group.items.length ? (
            <ul className="framework-check-list">
              {group.items.map((item) => {
                const verdict = CHECK_VERDICTS[item.verdict] ?? { text: item.verdict, tone: 'neutral' as Tone }
                return (
                  <li key={item.id} className="framework-check-item">
                    <div className="framework-check-head">
                      <span className="framework-check-title">{item.title}</span>
                      <StateTag tone={verdict.tone}>{verdict.text}</StateTag>
                    </div>
                    <div className="framework-check-fact">{item.fact}</div>
                  </li>
                )
              })}
            </ul>
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无生效条目" />
          )}
        </Card>
      ))}
    </div>
  )
}

/** 判断页签：这一版信什么、哪些话还等着验证、和上一版差在哪。 */
function ThesisPanel({
  thesis,
  onChanged,
}: {
  thesis: ThesisData
  onChanged: () => void
}) {
  const [busy, setBusy] = useState<number | null>(null)

  const summary = thesis.summary
  const settled = (summary?.confirmed ?? 0) + (summary?.broken ?? 0)

  const mark = async (row: CheckpointItem, status: string) => {
    setBusy(row.id)
    try {
      await api.updateCheckpoint(row.id, status)
      onChanged()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '更新失败')
    } finally {
      setBusy(null)
    }
  }

  const checkpointColumns = [
    {
      title: '类型',
      dataIndex: 'kind_label',
      width: 92,
      render: (value: string) => <StateTag tone="neutral">{value}</StateTag>,
    },
    {
      title: '判断与验证方式',
      dataIndex: 'text',
      render: (value: string, row: CheckpointItem) => (
        <div className="checkpoint-cell">
          <span>{value}</span>
          {row.detail ? <small>{row.detail}</small> : null}
          {row.evidence_note ? <small className="evidence-hint">新证据：{row.evidence_note}</small> : null}
          {row.resolve_note ? <small>{row.resolve_note}</small> : null}
        </div>
      ),
    },
    {
      title: '到期',
      dataIndex: 'due_at',
      width: 108,
      render: (value: string | null) =>
        value ? (
          // 到期日跨 2026–2028，只显示月日会看不出是哪一年；按 UTC 取日期，浏览器换时区也不会差一天
          <span className={dayjs(value).isBefore(dayjs()) ? 'overdue' : undefined}>
            {dayjs(value).utc().format('YYYY-MM-DD')}
          </span>
        ) : (
          <Typography.Text type="secondary">未设</Typography.Text>
        ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      width: 112,
      render: (value: string, row: CheckpointItem) => {
        const tag = CHECKPOINT_TAGS[value] ?? { tone: 'neutral' as Tone, text: value }
        const ai = aiTag(row)
        // 「证据不足」不改变状态、几乎每行都有，不占标签位；hover 状态列仍看得到 AI 核过
        const aiNote = row.ai_verdict === 'insufficient' && !isAutoJudged(row) ? 'AI 已核对：证据不足' : undefined
        return (
          <span title={aiNote}>
            <Space size={4} wrap>
              <StateTag tone={tag.tone}>{tag.text}</StateTag>
              {row.needs_review ? <StateTag tone="warn">待复核</StateTag> : null}
              {isAutoJudged(row) ? <StateTag tone="neutral">自动</StateTag> : null}
              {ai ? <StateTag tone="neutral">{ai}</StateTag> : null}
            </Space>
          </span>
        )
      },
    },
    {
      title: '操作',
      key: 'action',
      width: 172,
      render: (_: unknown, row: CheckpointItem) =>
        row.status === 'open' || isAutoJudged(row) ? (
          <Space size={0}>
            <Button type="text" size="small" loading={busy === row.id} onClick={() => void mark(row, 'confirmed')}>成立</Button>
            <Button type="text" size="small" danger loading={busy === row.id} onClick={() => void mark(row, 'broken')}>推翻</Button>
            <Dropdown
              trigger={['click']}
              placement="bottomRight"
              menu={{
                items: [{ key: 'dropped', label: '作废' }],
                onClick: () => void mark(row, 'dropped'),
              }}
            >
              <Button type="text" size="small" loading={busy === row.id}>更多</Button>
            </Dropdown>
          </Space>
        ) : null,
    },
  ]

  const changed = (thesis.diff ?? []).filter((row) => row.changed)

  return (
    <Card
      className="checkpoint-panel"
      title="判断点"
      extra={
        <div className="thesis-strip">
          <span>待验证 <strong>{summary?.open ?? 0}</strong></span>
          <span>已判定 <strong>{settled}</strong></span>
          <span>命中 <strong>{pct(summary?.hit_rate)}</strong></span>
          {summary && summary.needs_review > 0 ? (
            <span className="warn">{summary.needs_review} 项有新证据待复核</span>
          ) : null}
          {summary && summary.expired > 0 ? (
            <span className="overdue">{summary.expired} 项过期未验证</span>
          ) : null}
        </div>
      }
    >
      {changed.length ? (
        <Collapse
          ghost
          expandIconPlacement="end"
          className="diff-collapse"
          items={[
            {
              key: 'changes',
              label: '相比 v' + thesis.previous_version + '，' + changed.length + ' 项变化',
              children: (
                <Table
                  rowKey="field"
                  size="small"
                  tableLayout="fixed"
                  pagination={false}
                  dataSource={changed}
                  columns={[
                    { title: '项目', dataIndex: 'label', width: 110 },
                    {
                      title: 'v' + thesis.previous_version,
                      dataIndex: 'before',
                      ellipsis: true,
                      render: (value: string, row: ReportDiffRow) => diffText(row, value),
                    },
                    {
                      title: 'v' + thesis.version,
                      dataIndex: 'after',
                      ellipsis: true,
                      render: (value: string, row: ReportDiffRow) => diffText(row, value),
                    },
                  ]}
                />
              ),
            },
          ]}
        />
      ) : null}
      <Table
        rowKey="id"
        size="small"
        tableLayout="fixed"
        columns={checkpointColumns}
        dataSource={thesis.checkpoints.filter((row) => row.status !== 'superseded')}
        pagination={{ pageSize: 5, showSizeChanger: false }}
        scroll={{ x: 764 }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="这一版研报没有抽出可验证的判断" /> }}
      />
    </Card>
  )
}

export default function SecurityPage() {
  const { id = '' } = useParams()
  const navigate = useNavigate()
  const location = useLocation()
  const [searchParams] = useSearchParams()
  const tabParam = searchParams.get('tab')
  const sectionParam = searchParams.get('section')
  // 页头「返回」回上一页；直接打开 / 刷新进入（无站内历史）时兜底回今天
  const goBack = () => {
    if (location.key === 'default') {
      navigate('/', { replace: true })
      return
    }
    navigate(-1)
  }
  const [data, setData] = useState<SecurityDetailData | null>(null)
  const [loading, setLoading] = useState(true)
  const [researching, setResearching] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const [progress, setProgress] = useState<ResearchStatus | null>(null)
  const [thesis, setThesis] = useState<ThesisData | null>(null)
  const [claims, setClaims] = useState<ClaimItem[]>([])
  const [brief, setBrief] = useState<BriefData | null>(null)
  const [returns, setReturns] = useState<ReturnsData | null>(null)
  const [stats, setStats] = useState<StatsData | null>(null)
  const [financials, setFinancials] = useState<FinancialsData | null>(null)
  const [peers, setPeers] = useState<PeersData | null>(null)
  // 研报页签受控：右侧索引点「研报」子项直接切页签；带 ?tab= 时初始就落到对应页签
  const [researchTab, setResearchTab] = useState(() =>
    tabParam && SECURITY_TABS.has(tabParam) ? tabParam : 'thesis',
  )
  // 四块增量信息是否都已落定：落定后再挂右侧索引，避免节点数从 2 变 5 时圆点跳位
  const [insightsReady, setInsightsReady] = useState(false)
  const [recording, setRecording] = useState(false)
  const [triggerOpen, setTriggerOpen] = useState(false)
  const [watchBusy, setWatchBusy] = useState(false)
  const [positions, setPositions] = useState<PositionItem[]>([])
  // 点「刷新」时自增：行情与 brief 跟着重取一次
  const [refreshTick, setRefreshTick] = useState(0)
  // 研究模型配了没有：没配就在页面上直接指路，别等点了「开始研究」才失败
  const [modelReady, setModelReady] = useState<boolean | null>(null)
  // 轮询拿到的是"某一刻"的秒数，本地再按秒累加，进度条上的计时才不会每 3 秒跳一下
  const [statusFetchedAt, setStatusFetchedAt] = useState(() => Date.now())
  const [, setTick] = useState(0)
  const wasRunning = useRef(false)
  // 一次 ?section= 只滚一次，避免增量数据到达后把人从阅读位置拉走
  const scrollDoneRef = useRef('')

  const load = useCallback(async () => {
    setLoading(true)
    try { setData(await api.security(id)) }
    catch (error) { message.error(error instanceof Error ? error.message : '加载失败') }
    finally { setLoading(false) }
  }, [id])

  const loadProgress = useCallback(async () => {
    try {
      setProgress(await api.researchStatus(id))
      setStatusFetchedAt(Date.now())
    } catch {
      // 轮询失败不打扰用户：任务本身还在跑，下一轮会补上
    }
  }, [id])

  const loadThesis = useCallback(async () => {
    try { setThesis(await api.thesis(id)) }
    // 判断数据缺失不该挡住研报阅读：这里静默失败，页面其余部分照常
    catch { setThesis(null) }
  }, [id])

  const loadClaims = useCallback(async () => {
    try {
      const payload = await api.securityClaims(id)
      setClaims(payload.items)
    } catch {
      // 判断还没沉淀出来不该挡住研报阅读
      setClaims([])
    }
  }, [id])

  const loadPositions = useCallback(async () => {
    try { setPositions((await api.positions()).items) }
    // 持仓只是小卡上的一行，取不到不该挡住看数
    catch { setPositions([]) }
  }, [])

  useEffect(() => { void load(); void loadProgress(); void loadThesis(); void loadClaims(); void loadPositions() }, [load, loadProgress, loadThesis, loadClaims, loadPositions])

  useEffect(() => {
    api.health()
      .then((payload) => setModelReady(payload.ark_configured))
      .catch(() => setModelReady(null))
  }, [])

  // 初判：不靠研报的那组数。估值分位也在这里，没配模型也一样能看
  useEffect(() => {
    void api.brief(id).then(setBrief).catch(() => setBrief(null))
  }, [id, refreshTick])

  // 四块增量信息：并行取、各自失败不挡主页面；换标的先清空，不挂上一只票的数
  // 换标的时研报页签回到默认「判断」
  useEffect(() => { setResearchTab('thesis') }, [id])

  // 助理来源带 ?tab= 时落到指定研报页签（最新研报→研究摘要、判断清单→判断）
  useEffect(() => {
    if (tabParam && SECURITY_TABS.has(tabParam)) setResearchTab(tabParam)
  }, [id, tabParam, location.key])

  // 助理来源带 ?section= 时滚到区块：行情 / 财务摘要 / 公告（有研报时公告在「证据与材料」页签里）
  useEffect(() => {
    if (!sectionParam) return
    const selector = SECURITY_SECTION_SELECTORS[sectionParam]
    if (!selector) return
    if (sectionParam === 'docs' && data?.report && researchTab !== 'evidence') {
      setResearchTab('evidence')
      return
    }
    if (sectionParam === 'financials' && !financials) return
    if (!data) return
    const scrollKey = `${id}:${location.key}:${sectionParam}`
    if (scrollDoneRef.current === scrollKey) return
    const timer = window.setTimeout(() => {
      const target = document.querySelector(selector)
      if (!target) return
      scrollDoneRef.current = scrollKey
      const top = window.scrollY + target.getBoundingClientRect().top - SECTION_SCROLL_OFFSET
      const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches
      window.scrollTo({ top: Math.max(0, top), behavior: reduce ? 'auto' : 'smooth' })
    }, 80)
    return () => window.clearTimeout(timer)
  }, [sectionParam, id, location.key, data, financials, researchTab])

  useEffect(() => {
    let alive = true
    setInsightsReady(false)
    setReturns(null)
    setStats(null)
    setFinancials(null)
    setPeers(null)
    const jobs = [
      api.securityReturns(id).then((payload) => { if (alive) setReturns(payload) }).catch(() => null),
      api.securityStats(id).then((payload) => { if (alive) setStats(payload) }).catch(() => null),
      api.securityFinancials(id).then((payload) => { if (alive) setFinancials(payload) }).catch(() => null),
      api.securityPeers(id).then((payload) => { if (alive) setPeers(payload) }).catch(() => null),
    ]
    // 四块都落定后再挂右侧索引：节点一次到位，圆点不跳位；慢接口最多等 800ms 兜底出现
    const readyTimer = window.setTimeout(() => { if (alive) setInsightsReady(true) }, 800)
    void Promise.all(jobs).then(() => { if (alive) setInsightsReady(true) })
    return () => { alive = false; window.clearTimeout(readyTimer) }
  }, [id, refreshTick])

  const market = data?.security.market ?? ''
  const code = data?.security.code ?? ''

  // 页头现价 + 涨跌 + 行情数据：10 秒（后台 / 休市停；切票清旧值；失败保留上一份只灰显时间）
  const { data: quote, stale: quoteStale } = useQuotePolling(
    () => api.trainingQuote(market, code),
    {
      intervalMs: 10000,
      enabled: Boolean(market && code),
      resetKey: market + ':' + code,
      refreshKey: refreshTick,
    },
  )

  const running = Boolean(progress?.running)

  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(() => { void loadProgress() }, 3000)
    return () => window.clearInterval(timer)
  }, [running, loadProgress])

  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(() => setTick((value) => value + 1), 1000)
    return () => window.clearInterval(timer)
  }, [running])

  // 跑完自动把报告刷出来，用户不用自己按刷新
  useEffect(() => {
    if (wasRunning.current && progress && !progress.running) {
      if (progress.status === 'success') {
        message.success('研究报告已生成')
        void load()
        void loadThesis()
      }
    }
    wasRunning.current = Boolean(progress?.running)
  }, [progress, load, loadThesis])

  const elapsed = progress
    ? progress.elapsed_seconds + Math.floor((Date.now() - statusFetchedAt) / 1000)
    : 0

  const research = async () => {
    if (!data) return
    setResearching(true)
    try {
      const result = await api.research(data.security.id)
      message.success(result.message)
      await loadProgress()
    }
    catch (error) { message.error(error instanceof Error ? error.message : '任务启动失败') }
    finally { setResearching(false) }
  }

  const cancelResearch = async () => {
    if (!data) return
    setCancelling(true)
    try {
      const result = await api.cancelResearch(data.security.id)
      message.info(result.message)
      await loadProgress()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '暂停失败')
    } finally {
      setCancelling(false)
    }
  }

  /** 点同行行 / 名称：按代码建档后跳到那只票的个股页。 */
  const openPeer = async (row: PeerRow) => {
    try {
      const opened = await api.openSecurity(row.market, row.code, peers?.industry ?? '')
      navigate('/security/' + opened.id)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '打不开这只票')
    }
  }

  const toggleWatch = async () => {
    if (!data || watchBusy) return
    setWatchBusy(true)
    try {
      if (data.watchlist) {
        await api.watchlistRemove(data.security.id)
        message.success('已移出自选')
      } else {
        await api.watchlistAdd({ security_id: data.security.id })
        message.success('已加自选')
      }
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '自选没改成')
    } finally {
      setWatchBusy(false)
    }
  }

  const documentColumns = useMemo(() => [
    { title: '类型', dataIndex: 'doc_type', width: 120, render: (value: string) => <StateTag tone="neutral">{DOC_TYPE_TEXT[value] ?? value}</StateTag> },
    { title: '材料', dataIndex: 'title', render: (value: string, row: DocumentItem) => <a href={row.source_url} target="_blank" rel="noreferrer">{value} <LinkOutlined /></a> },
    { title: '日期', dataIndex: 'published_at', width: 120 },
    { title: '来源', dataIndex: 'source_name', width: 110 },
    { title: '解析', dataIndex: 'parsed', width: 90, render: (value: boolean) => value ? <StateTag tone="ok">已解析</StateTag> : <StateTag tone="neutral">仅索引</StateTag> },
  ], [])

  if (loading && !data) return <Skeleton active paragraph={{ rows: 15 }} />
  if (!data) return <Alert type="error" message="无法加载股票详情" showIcon />
  const { security, report } = data
  const showRunCard = Boolean(progress && progress.status !== 'idle' && progress.status !== 'success')
  const mine = positions.find((item) => item.market === security.market && item.code === security.code) ?? null
  const liveTriggers = data.triggers.filter((item) => item.status === 'active')
  const hasMine = Boolean(data.watchlist || mine || liveTriggers.length)
  const priceValue = quote?.price ?? brief?.last_price ?? null
  const changePct = quote?.change_pct ?? null
  const changeAbs = quote?.price != null && quote.prev_close != null ? quote.price - quote.prev_close : null
  const docCount = brief?.documents ?? data.documents.length
  const latestDoc = brief?.latest_document ?? ''
  const docMeta = '已入库公告 ' + docCount + ' 份' + (latestDoc ? ' · 最新 ' + latestDoc : '')

  // 右侧节点索引：只列当前真正渲染出来的区块；研报带 6 个子页签，无研报改列公告
  const outlineNodes: OutlineNode[] = [
    { key: 'quote', label: '行情', target: '.security-quote-grid' },
  ]
  if (stats) outlineNodes.push({ key: 'stats', label: '关键统计', target: '.security-insight-card[aria-label="关键统计"]' })
  if (financials) outlineNodes.push({ key: 'financials', label: '财务摘要', target: '.security-insight-card[aria-label="财务摘要"]' })
  if (peers) outlineNodes.push({ key: 'peers', label: '同行比较', target: '.security-insight-card[aria-label="同行比较"]' })
  if (isReitIndustry(security.industry)) outlineNodes.push({ key: 'reit', label: '估值测算', target: '.reit-valuation' })
  if (report) {
    outlineNodes.push({
      key: 'research',
      label: '研报',
      target: '.report-lead',
      children: [
        { key: 'thesis', label: '判断' },
        { key: 'check', label: '对照框架' },
        { key: 'overview', label: '研究摘要' },
        { key: 'fundamentals', label: '基本面' },
        { key: 'roles', label: '多视角对账' },
        { key: 'evidence', label: '证据与材料' },
      ],
    })
  } else {
    outlineNodes.push({ key: 'docs', label: '公告', target: '.security-docs' })
  }

  return (
    <div>
      <div className="security-head">
        <div className="security-head-row">
          <Button type="text" icon={<ArrowLeftOutlined />} onClick={goBack} className="back-button">返回</Button>
          <Space size={8} wrap>
            <Button icon={<ReloadOutlined />} onClick={() => { void load(); void loadProgress(); void loadPositions(); setRefreshTick((value) => value + 1) }}>刷新</Button>
            <Button loading={watchBusy} onClick={() => void toggleWatch()}>{data.watchlist ? '移出自选' : '加自选'}</Button>
            <Button onClick={() => setTriggerOpen(true)}>设提醒</Button>
            <Button
              onClick={() =>
                navigate(
                  '/trade?market=' + security.market +
                  '&code=' + security.code +
                  '&name=' + encodeURIComponent(security.name) +
                  '&side=buy',
                )
              }
            >
              模拟交易
            </Button>
            <Button icon={<EditOutlined />} onClick={() => setRecording(true)}>记录交易</Button>
            <Button icon={<ReadOutlined />} onClick={() => navigate('/study/' + security.id)}>研究资料</Button>
            {modelReady === true ? (
              <Button type="primary" icon={<FileTextOutlined />} loading={researching || running} disabled={running} onClick={research}>{running ? '研究进行中…' : report ? '更新深度研究' : '开始首次研究'}</Button>
            ) : null}
          </Space>
        </div>
        <div className="security-title">
          <Typography.Title level={2} className="security-name">{security.name}</Typography.Title>
          <span className="security-sub">
            {security.symbol} · {security.industry}
            {security.reit_type ? ' · ' + security.reit_type : ''}
          </span>
          <span className="security-quote" aria-label="实时行情">
            <strong className={'security-price ' + pnlClass(changePct)}>
              {priceValue == null ? '—' : priceValue.toFixed(2)}
            </strong>
            {changePct != null ? (
              <span className={'security-change ' + pnlClass(changePct)}>
                {signedNumber(changeAbs)} {signedPct(changePct, 2)}
              </span>
            ) : null}
          </span>
        </div>
        {hasMine ? <MineStrip watch={data.watchlist} mine={mine} triggers={liveTriggers} /> : null}
        {insightsReady ? <SecurityOutline nodes={outlineNodes} activeChild={researchTab} onPickChild={setResearchTab} resetKey={String(security.id)} /> : null}
      </div>
      {/* 没配模型时不展示研究任务卡：免得一条旧失败记录把人往「去配模型」上引 */}
      {progress && showRunCard && modelReady !== false ? (
        <ResearchRunCard status={progress} elapsed={elapsed} onRetry={research} onCancel={cancelResearch} onOpenSettings={() => navigate('/settings?tab=model')} retrying={researching} cancelling={cancelling} />
      ) : null}
      <div className="security-quote-grid">
        <QuoteChart market={security.market} code={security.code} />
        <div className="security-side">
          <MarketDataCard key={security.market + ':' + security.code} quote={quote} market={security.market} stale={quoteStale} />
          {brief ? <BriefStrip brief={brief} /> : null}
          {returns ? <ReturnsCard data={returns} /> : null}
        </div>
      </div>
      {stats || financials || peers ? (
        <div className="security-insights">
          <StatsCard data={stats} />
          <FinancialsCard key={financials?.security.id ?? 'fin'} data={financials} />
          <PeersTable data={peers} onOpen={(row) => { void openPeer(row) }} />
        </div>
      ) : null}
      {isReitIndustry(security.industry) ? (
        <ReitValuationSection
          key={security.id}
          security={{ id: security.id, code: security.code, name: security.name, industry: security.industry, market: security.market }}
          reitType={security.reit_type}
          latestPrice={priceValue}
          latestQuoteAt={quote?.as_of ?? brief?.as_of ?? null}
        />
      ) : null}
      {!report && thesis && thesis.checkpoints.some((row) => row.status !== 'superseded') ? (
        <ThesisPanel thesis={thesis} onChanged={() => void loadThesis()} />
      ) : null}
      {!report ? (
        <Card title="公告" className="security-docs" extra={<span className="card-extra-meta">{docMeta}</span>}>
          {data.documents.length ? (
            <Table rowKey="id" size="small" tableLayout="fixed" columns={documentColumns} dataSource={data.documents} pagination={{ pageSize: 8, showSizeChanger: false }} scroll={{ x: 760 }} />
          ) : (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={data.watchlist ? '暂未抓到公告' : '加自选后自动抓公告'}
            />
          )}
        </Card>
      ) : (
        <>
          <div className="report-lead">
            <div className="report-lead-meta">
              <PriorityTag value={report.research_priority} />
              {data.analysis?.version != null ? <span>研究 v{data.analysis.version}</span> : null}
              <span>数据截至 {report.data_as_of}</span>
              {data.analysis?.model ? <span>{data.analysis.model}</span> : null}
              {data.analysis?.created_at ? <span>{dateTime(data.analysis.created_at)}</span> : null}
            </div>
            <Typography.Paragraph className="report-lead-text" ellipsis={{ rows: 2, tooltip: report.one_line_view }}>
              {report.one_line_view}
            </Typography.Paragraph>
          </div>
          {/* 读者视角的页签：结论是什么 → 对照我的框架 → 数据说什么 → 谁有异议 → 凭什么信。
              催化剂/情景并进摘要（都是"接下来看什么"），财务+估值合成基本面，历史降为页脚 */}
          <Tabs
            className="research-tabs"
            activeKey={researchTab}
            onChange={setResearchTab}
            tabBarExtraContent={<span className="tabs-meta">{docMeta}</span>}
            items={[
              {
                key: 'thesis',
                label: '判断',
                children: (
                  <div className="thesis-pane">
                    {thesis ? (
                      <ThesisPanel thesis={thesis} onChanged={() => void loadThesis()} />
                    ) : (
                      <Card><Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="这一版还没有可跟踪的判断" /></Card>
                    )}
                    <ClaimsPanel claims={claims} />
                  </div>
                ),
              },
              {
                key: 'check',
                label: '对照框架',
                children: data.framework_check ? (
                  <FrameworkCheckPanel check={data.framework_check} />
                ) : (
                  <Card><Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="这一版还没有对照清单" /></Card>
                ),
              },
              {
                key: 'overview',
                label: '研究摘要',
                children: (
                  <Row gutter={[16, 12]}>
                    <Col span={24}>
                      <Card title="商业模式">
                        <Typography.Paragraph className="large-copy">{report.business_model}</Typography.Paragraph>
                      </Card>
                    </Col>
                    <Col xs={24} xl={12}>
                      <Card title={<><CheckCircleOutlined /> 核心优势</>}>
                        <ResearchPointList items={report.strengths} />
                      </Card>
                    </Col>
                    <Col xs={24} xl={12}>
                      <Card title={<><WarningOutlined /> 关键风险</>}>
                        <ResearchPointList items={report.risks} />
                      </Card>
                    </Col>
                    <Col span={24}>
                      <Card title="催化剂">
                        <CatalystCards catalysts={report.catalysts} />
                      </Card>
                    </Col>
                    <Col span={24}>
                      <Card title="情景分析">
                        <ScenarioCards scenarios={report.scenarios} />
                      </Card>
                    </Col>
                    <Col span={24}>
                      <Card title="下一步验证清单" className="checklist-card">
                        <ul>
                          {report.verification_checklist.map((item, index) => (
                            <li key={index}><CheckCircleOutlined className="check-icon" /><span>{item}</span></li>
                          ))}
                        </ul>
                      </Card>
                    </Col>
                  </Row>
                ),
              },
              {
                key: 'fundamentals',
                label: '基本面',
                children: (
                  <Row gutter={[16, 12]}>
                    <Col span={24}>
                      <Card title="目标价">
                        {report.target_price_status === 'resolved' && report.target_price_low != null && report.target_price_high != null ? (
                          <div className="target-block">
                            <div className="target-range">{report.target_price_low.toFixed(2)} – {report.target_price_high.toFixed(2)}</div>
                            <div className="target-note">
                              <strong>推导与复核</strong>
                              <span>{report.target_price_basis || '见研报说明'} · 复核日期 {report.valid_until || '未设定'}</span>
                            </div>
                            <div className="target-note">
                              <strong>失效条件</strong>
                              <span>{report.invalidation_condition || '见研报说明'}</span>
                            </div>
                          </div>
                        ) : (
                          <Typography.Text type="secondary">目标价未定：证据不足以复算估值。</Typography.Text>
                        )}
                      </Card>
                    </Col>
                    {report.valuation_regression && report.valuation_regression.mechanism !== 'unresolved' ? (
                      <Col span={24}>
                        <Card title="估值回归路径">
                          <div className="regression-meta">
                            {MECHANISM_LABELS[report.valuation_regression.mechanism] ?? report.valuation_regression.mechanism}
                            {report.valuation_regression.current_anchor ? ' · 起点 ' + report.valuation_regression.current_anchor : ''}
                            {report.valuation_regression.target_anchor ? ' · 终点 ' + report.valuation_regression.target_anchor : ''}
                            {report.valuation_regression.time_window ? ' · 时间窗 ' + report.valuation_regression.time_window : ''}
                          </div>
                          <Typography.Paragraph className="regression-path">{report.valuation_regression.path}</Typography.Paragraph>
                          {report.valuation_regression.milestones.length ? (
                            <div className="item-list-block">
                              <span className="item-label">路上节点</span>
                              <ul>{report.valuation_regression.milestones.map((item) => <li key={item}>{item}</li>)}</ul>
                            </div>
                          ) : null}
                          {report.valuation_regression.invalidation_conditions.length ? (
                            <div className="item-list-block">
                              <span className="item-label">失效条件</span>
                              <ul>{report.valuation_regression.invalidation_conditions.map((item) => <li key={item}>{item}</li>)}</ul>
                            </div>
                          ) : null}
                        </Card>
                      </Col>
                    ) : null}
                    <Col span={24}>
                      <Card title="估值判断">
                        <Typography.Paragraph className="large-copy">{report.valuation_view}</Typography.Paragraph>
                      </Card>
                    </Col>
                    <Col span={24}>
                      <Metrics report={report} />
                    </Col>
                    <Col span={24}>
                      <Card title={<><SafetyCertificateOutlined /> 治理与会计关注</>}>
                        <ResearchPointList items={report.governance_and_accounting} />
                      </Card>
                    </Col>
                    <Col xs={24} xl={12}>
                      <Card title="可能低估的依据">
                        <ResearchPointList items={report.undervaluation_hypotheses} />
                      </Card>
                    </Col>
                    <Col xs={24} xl={12}>
                      <Card title="价值陷阱风险">
                        <ResearchPointList items={report.value_trap_risks} />
                      </Card>
                    </Col>
                  </Row>
                ),
              },
              {
                key: 'roles',
                label: '多视角对账',
                children: report.role_review ? (
                  <RoleReviewPanel review={report.role_review} />
                ) : (
                  <Card><Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该研报尚未生成三角色交叉对账" /></Card>
                ),
              },
              {
                key: 'evidence',
                label: '证据与材料',
                children: (
                  <Card className="security-docs" title="公告与材料">
                    <Table rowKey="id" size="small" tableLayout="fixed" columns={documentColumns} dataSource={data.documents} pagination={{ pageSize: 15, showSizeChanger: false }} scroll={{ x: 760 }} />
                  </Card>
                ),
              },
            ]}
          />
          <div className="report-disclaimer" role="note">
            <strong>免责声明</strong>
            <span>{(report.disclaimer || '').trim() || '本内容由 AI 基于公开资料整理，仅用于研究与教育，不构成投资建议。'}</span>
          </div>
          {data.histories.length ? (
            <Collapse className="history-collapse" ghost expandIconPlacement="end" items={data.histories.map((item) => ({ key: item.id, label: '深度研究 v' + item.version + ' · ' + item.data_as_of, children: <Descriptions items={[{ key: 'model', label: '模型', children: item.model }, { key: 'time', label: '生成时间', children: dateTime(item.created_at) }]} /> }))} />
          ) : null}
        </>
      )}
      <TriggerModal
        open={triggerOpen}
        security={{ id: security.id, market: security.market, code: security.code, name: security.name }}
        onClose={() => setTriggerOpen(false)}
        onSaved={() => void load()}
      />
      <RecordTradeModal
        open={recording}
        market={security.market}
        code={security.code}
        name={security.name}
        onClose={() => setRecording(false)}
        onSaved={() => { void load(); void loadPositions() }}
      />
    </div>
  )
}
