import type { QuoteLevel, TrainingQuote } from '../types'
import { pnlClass } from '../trainingShared'

interface BookRow {
  label: string
  level: QuoteLevel | null
  kind: 'ask' | 'bid'
}

/**
 * 五档盘口：A 股用腾讯行情的买卖五档（卖 5→卖 1、买 1→买 5），价格按昨收涨跌着色。
 * 港股该接口没有五档，显示空态；行情还没回来时显示加载中。
 */
export default function OrderBookCard({
  quote,
  loading = false,
}: {
  quote: TrainingQuote | null
  loading?: boolean
}) {
  const bids = quote?.bids ?? []
  const asks = quote?.asks ?? []
  const prevClose = quote?.prev_close ?? null
  const empty = !bids.length && !asks.length
  const market = quote?.market ?? ''
  const emptyText = market === 'HK' ? '港股暂无五档盘口' : '暂无五档盘口'

  const askRows: BookRow[] = Array.from({ length: 5 }, (_, index) => ({
    label: `卖${5 - index}`,
    level: asks[4 - index] ?? null,
    kind: 'ask',
  }))
  const bidRows: BookRow[] = Array.from({ length: 5 }, (_, index) => ({
    label: `买${index + 1}`,
    level: bids[index] ?? null,
    kind: 'bid',
  }))

  const renderRow = (row: BookRow, firstBid = false) => {
    const level = row.level
    const change = level && prevClose != null ? level.price - prevClose : null
    return (
      <div
        className={'trade-book-row ' + row.kind + (firstBid ? ' first-bid' : '')}
        key={row.label}
      >
        <span className="trade-book-side">{row.label}</span>
        <span className={'trade-book-price ' + pnlClass(change)}>
          {level ? level.price.toFixed(2) : '—'}
        </span>
        <span className="trade-book-vol">
          {level ? Math.round(level.volume).toLocaleString('zh-CN') : '—'}
        </span>
      </div>
    )
  }

  return (
    <aside className="trade-book-card" aria-label="五档盘口">
      <div className="trade-book-head">
        <strong>五档盘口</strong>
        {!empty && market !== 'HK' ? <span>量：手</span> : null}
      </div>
      {empty ? (
        <div className="trade-book-empty">{loading ? '盘口加载中…' : emptyText}</div>
      ) : (
        <div className="trade-book-body">
          {askRows.map((row) => renderRow(row))}
          {bidRows.map((row, index) => renderRow(row, index === 0))}
        </div>
      )}
    </aside>
  )
}
