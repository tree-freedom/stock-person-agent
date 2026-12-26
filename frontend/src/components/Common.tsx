import { Empty, Space, Typography } from 'antd'
import { LinkOutlined } from '@ant-design/icons'
import type { AlertLevel, CandidateItem, Evidence, Priority, ResearchPoint } from '../types'
import { StateTag, type Tone } from './StateTag'

/**
 * 同一只票每天都会重新进榜（银行股尤其明显，一天一轮），一天一条就够表示
 * "这只还没研究"。按 symbol 只留最新的一次，否则同一只票会在表里出现五六行。
 */
export function latestPerSymbol(rows: CandidateItem[]): CandidateItem[] {
  const latest = new Map<string, CandidateItem>()
  for (const row of rows) {
    const prev = latest.get(row.symbol)
    if (!prev || row.scan_date > prev.scan_date) latest.set(row.symbol, row)
  }
  return [...latest.values()].sort((a, b) =>
    a.scan_date === b.scan_date
      ? (a.rank ?? 99) - (b.rank ?? 99)
      : a.scan_date < b.scan_date
        ? 1
        : -1,
  )
}

/**
 * 优先级不做彩色标签，降级成标的小字（DESIGN.md §6）：
 * 高优先级用琥珀色，中低和数据不足用 muted，一眼扫过去不会和状态标签混。
 */
const PRIORITY_TONE: Record<Priority, { text: string; tone: Tone }> = {
  high: { text: '高优先级', tone: 'warn' },
  medium: { text: '中优先级', tone: 'neutral' },
  low: { text: '低优先级', tone: 'neutral' },
  insufficient_data: { text: '数据不足', tone: 'neutral' },
}

export function PriorityTag({ value }: { value: Priority | null | undefined }) {
  // 老研报可能没填优先级：退回「数据不足」，别让页面在 null 上崩
  const key: Priority = value && value in PRIORITY_TONE ? value : 'insufficient_data'
  const item = PRIORITY_TONE[key]
  // 用 em 而不是 span：证券副行里的 .security-cell span 会被设成 display:block，
  // span 放进去会另起一行、把表格行高顶起来。
  return <em className={"prio prio-" + key}>{item.text}</em>
}

/** 研报里的把握度枚举（high / medium / low）翻成中文；不认识的保留原值，别显示成空白。 */
const CONFIDENCE_TEXT: Record<string, string> = { high: '高', medium: '中', low: '低' }

export function confidenceText(value: string | null | undefined): string {
  if (value == null || value === '') return '—'
  return CONFIDENCE_TEXT[value] ?? CONFIDENCE_TEXT[value.trim().toLowerCase()] ?? value
}

const ALERT_TONE: Record<string, { text: string; tone: Tone }> = {
  critical: { text: '紧急', tone: 'bad' },
  important: { text: '重要', tone: 'warn' },
  routine: { text: '常规', tone: 'neutral' },
  normal: { text: '常规', tone: 'neutral' },
}

export function AlertTag({ value }: { value: AlertLevel }) {
  // 老库 / 旧夹具里可能还有不在三档里的 level：降级成中性标签，不让整页崩
  const item = ALERT_TONE[value] ?? { text: value || '公告', tone: 'neutral' }
  return <StateTag tone={item.tone}>{item.text}</StateTag>
}

const SOURCE_TYPE_TEXT: Record<string, string> = {
  financial_data: '财务数据',
}

export function EvidenceList({ items }: { items: Evidence[] }) {
  if (!items?.length) return null
  return (
    <div className="evidence-stack">
      {items.map((item, index) => (
        <a key={`${item.source_title}-${index}`} href={item.source_url || '#'} target="_blank" rel="noreferrer">
          <LinkOutlined />
          <span>
            {item.page ? `第 ${item.page} 页` : SOURCE_TYPE_TEXT[item.source_type] || item.source_type}
          </span>
          {item.statement}
        </a>
      ))}
    </div>
  )
}

export function ResearchPointList({ items, empty = '暂无充分证据' }: { items: ResearchPoint[]; empty?: string }) {
  if (!items?.length) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={empty} />
  return (
    <div className="point-list">
      {items.map((item, index) => (
        <div className="point-item" key={`${item.title}-${index}`}>
          <div className="point-heading">
            <Typography.Text strong>{item.title}</Typography.Text>
            <span className="point-confidence">把握度 {confidenceText(item.confidence)}</span>
          </div>
          <Typography.Paragraph>{item.analysis}</Typography.Paragraph>
          <EvidenceList items={item.evidence} />
        </div>
      ))}
    </div>
  )
}

export function StatusPill({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return <span className={`status-pill ${ok ? 'ok' : 'off'}`}><i />{children}</span>
}

export function PageTitle({ eyebrow, title, description, extra }: { eyebrow?: string; title: string; description?: string; extra?: React.ReactNode }) {
  return (
    <div className="page-heading">
      <div>
        {eyebrow && <Typography.Text className="eyebrow">{eyebrow}</Typography.Text>}
        <Typography.Title level={2}>{title}</Typography.Title>
        {description && <Typography.Paragraph type="secondary">{description}</Typography.Paragraph>}
      </div>
      {extra && <Space wrap size={[8, 8]}>{extra}</Space>}
    </div>
  )
}
