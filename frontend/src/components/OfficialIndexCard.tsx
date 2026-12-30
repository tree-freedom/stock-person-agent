import { useEffect, useState } from 'react'
import { Segmented } from 'antd'
import { api } from '../api'
import { dateTime, pct, signedPct } from '../format'
import { pnlClass } from '../trainingShared'
import type { OfficialIndexItem, OfficialIndexesData } from '../types'

const FALLBACK_NOTES = {
  big4: '官方指数含四大行，仅作对照',
  quote: '点位为第三方转发，以指数公司公布为准',
}

function pointText(value: number | null | undefined) {
  if (value == null || Number.isNaN(value)) return '暂不可用'
  return value.toFixed(2)
}

function returnText(value: number | null | undefined) {
  if (value == null || Number.isNaN(value)) return '暂不可用'
  return signedPct(value, 2)
}

function weightText(value: number | null | undefined) {
  if (value == null || Number.isNaN(value)) return '暂不可用'
  return pct(value, 2)
}

/** 一条官方指数：点位、当日涨跌、三个区间涨跌、银行 / 四大行权重（带截至日期与来源）。 */
function IndexRow({ item }: { item: OfficialIndexItem }) {
  const quoteOk = item.quote.status !== 'unavailable' && item.quote.last != null
  const weightsOk = item.weights.status !== 'unavailable'
  const metaParts: string[] = []
  if (quoteOk && item.quote.as_of) {
    metaParts.push('点位 ' + dateTime(item.quote.as_of) + (item.quote.status === 'cached' ? '（缓存）' : ''))
  }
  if (item.returns.status === 'ok' && item.returns.as_of) {
    metaParts.push('区间截至 ' + item.returns.as_of)
  }
  return (
    <article className="index-row">
      <div className="index-row-head">
        <div className="index-row-name">
          <strong>{item.name}</strong>
          <span>{item.code}</span>
        </div>
        <div className="index-row-quote">
          {quoteOk ? (
            <>
              <strong className="index-point">{pointText(item.quote.last)}</strong>
              <span className={pnlClass(item.quote.change_pct)}>{returnText(item.quote.change_pct)}</span>
            </>
          ) : (
            <span className="index-unavailable">暂不可用</span>
          )}
        </div>
      </div>
      {metaParts.length ? <div className="index-row-meta">{metaParts.join(' · ')}</div> : null}
      <div className="index-row-returns">
        <span>
          近 1 月 <b className={pnlClass(item.returns.one_month_pct)}>{returnText(item.returns.one_month_pct)}</b>
        </span>
        <span>
          年初至今 <b className={pnlClass(item.returns.ytd_pct)}>{returnText(item.returns.ytd_pct)}</b>
        </span>
        <span>
          近 1 年 <b className={pnlClass(item.returns.one_year_pct)}>{returnText(item.returns.one_year_pct)}</b>
        </span>
      </div>
      <div className="index-row-weights">
        {weightsOk ? (
          <>
            <div className="index-weight-line">
              <span>
                四大行权重 <b>{weightText(item.weights.big4_pct)}</b>
              </span>
              {item.weights.bank_pct != null ? (
                <span>
                  银行权重 <b>{weightText(item.weights.bank_pct)}</b>
                </span>
              ) : null}
              {item.weights.status === 'cached' ? <span className="index-cache-tag">缓存</span> : null}
            </div>
            <div className="index-weight-meta">
              截至 {item.weights.as_of ?? '暂不可用'} · 来源：
              <a href={item.weights.source_url} target="_blank" rel="noreferrer">
                {item.weights.source_name}
              </a>
            </div>
            {item.weights.note ? <div className="index-weight-note">{item.weights.note}</div> : null}
          </>
        ) : (
          <span className="index-unavailable">四大行权重暂不可用</span>
        )}
      </div>
    </article>
  )
}

/**
 * 找股页顶部「官方指数对照」卡片（自定义指数 A 批）。
 * A 股 / 港股切换，只放官方指数，自建指数与折线在 B 批加到同一张卡里。
 */
export default function OfficialIndexCard() {
  const [market, setMarket] = useState<'A' | 'HK'>('A')
  const [data, setData] = useState<OfficialIndexesData | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [reloadKey, setReloadKey] = useState(0)

  useEffect(() => {
    let alive = true
    setLoading(true)
    setError('')
    api
      .officialIndexes()
      .then((body) => {
        if (alive) setData(body)
      })
      .catch((err) => {
        if (alive) setError(err instanceof Error ? err.message : '取数失败')
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [reloadKey])

  const items = (data?.items ?? []).filter((item) => item.market === market)
  const notes = data?.notes ?? FALLBACK_NOTES

  return (
    <section className="index-card" aria-label="官方指数对照">
      <div className="index-card-head">
        <div className="index-card-title">
          <h3>官方指数对照</h3>
          <span className="index-card-sub">官方宽基只作对照，不含剔除后的自建指数</span>
        </div>
        <div className="index-card-tools">
          {loading ? <span className="index-card-loading">取数中…</span> : null}
          <button
            type="button"
            className="index-card-refresh"
            disabled={loading}
            onClick={() => setReloadKey((key) => key + 1)}
          >
            刷新
          </button>
          <Segmented
            size="small"
            value={market}
            onChange={(value) => setMarket(value as 'A' | 'HK')}
            options={[
              { label: 'A 股', value: 'A' },
              { label: '港股', value: 'HK' },
            ]}
          />
        </div>
      </div>
      {error && items.length ? (
        <div className="index-card-error">刷新失败：{error}（以下为上次取到的数据，可能不是最新）</div>
      ) : null}
      <div className="index-grid">
        {items.map((item) => (
          <IndexRow item={item} key={item.code} />
        ))}
        {!loading && !items.length ? (
          <div className="index-empty">暂不可用{error ? '（' + error + '）' : ''}</div>
        ) : null}
      </div>
      {/* B 批：自建指数（板式：剔除 XX 名单，非官方）折线与这里的官方对照折线同图放在此卡内 */}
      <p className="index-card-notes">
        <span>{notes.big4}</span>
        <span>{notes.quote}</span>
      </p>
    </section>
  )
}
