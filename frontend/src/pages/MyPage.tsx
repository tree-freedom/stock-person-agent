import { useCallback, useEffect, useMemo, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { App, Button, Dropdown, Empty, Input, Modal, Pagination, Segmented, Skeleton, message } from 'antd'
import { api } from '../api'
import { useAuth } from '../auth'
import { alertHeadline, date, dateTime, latestQuoteClock, normalizePct, pct } from '../format'
import { useQuotePolling } from '../hooks/useQuotePolling'
import type { AlertItem, PositionItem, SecuritySearchItem, TriggerEventItem, TriggerItem, WatchlistItem } from '../types'
import FrameworkPanel from '../components/FrameworkPanel'
import RecordTradeModal from '../components/RecordTradeModal'
import SimAccountView from '../components/SimAccountView'
import TradePanel from '../components/TradePanel'
import TriggerModal from '../components/TriggerModal'
import { StateTag } from '../components/StateTag'

type TabKey = 'positions' | 'watchlist' | 'triggers' | 'trades' | 'sim' | 'framework'
type Picked = { id: number; market: string; code: string; name: string }

const TABS: { label: string; value: TabKey }[] = [
  { label: '持仓', value: 'positions' },
  { label: '自选', value: 'watchlist' },
  { label: '提醒', value: 'triggers' },
  { label: '交易', value: 'trades' },
  { label: '模拟', value: 'sim' },
  { label: '框架', value: 'framework' },
]

/** 自选一页 10 只：88 只一次铺开要滚很久，一页正好一屏。 */
const WATCH_PAGE = 10

const EMPTY_WATCHLIST: WatchlistItem[] = []

function money(value: number | null | undefined) {
  if (value == null) return '—'
  return (value / 1e4).toFixed(1) + ' 万'
}

function price(value: number | null | undefined, digits = 2) {
  if (value == null) return '—'
  return value.toFixed(digits)
}

/** 持仓：有券商快照就以快照为准，没有按流水推算——都是后端算好的事实。 */
function PositionsTab({ onGoTrades }: { onGoTrades: () => void }) {
  const navigate = useNavigate()
  const { isGuest } = useAuth()
  const [items, setItems] = useState<PositionItem[]>([])
  const [loading, setLoading] = useState(true)
  const [triggerOpen, setTriggerOpen] = useState(false)
  const [triggerSecurity, setTriggerSecurity] = useState<Picked | null>(null)
  const [record, setRecord] = useState<{ market: string; code: string; name: string } | null>(null)

  const load = useCallback(async () => {
    try {
      setItems((await api.positions()).items)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const openSecurity = async (item: PositionItem): Promise<Picked | null> => {
    try {
      const opened = await api.openSecurity(item.market, item.code, '')
      return { id: opened.id, market: opened.market, code: opened.code, name: opened.name || item.name || item.code }
    } catch (error) {
      message.error(error instanceof Error ? error.message : '打不开这只票')
      return null
    }
  }

  const view = async (item: PositionItem) => {
    const sec = await openSecurity(item)
    if (sec) navigate('/security/' + sec.id)
  }

  const remind = async (item: PositionItem) => {
    const sec = await openSecurity(item)
    if (!sec) return
    setTriggerSecurity(sec)
    setTriggerOpen(true)
  }

  if (loading) return <Skeleton active paragraph={{ rows: 4 }} />

  const invested = items.reduce((total, item) => total + (item.invested || 0), 0)
  const snapshot = items.map((item) => item.as_of ?? '').filter(Boolean).sort().pop()

  if (!items.length) {
    return (
      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有持仓">
        {!isGuest ? <Button type="primary" onClick={onGoTrades}>去记录交易</Button> : null}
      </Empty>
    )
  }

  return (
    <div className="my-panel">
      <div className="my-scope-line">
        <span className="my-scope">
          持仓 {items.length} 只 · 投入 {money(invested)}
          {snapshot ? ' · 快照 ' + snapshot : ''}
        </span>
        {!isGuest ? (
          <Button size="small" type="primary" onClick={() => setRecord({ market: '', code: '', name: '' })}>
            记录交易
          </Button>
        ) : null}
      </div>
      <div className="my-list">
        {items.map((item) => (
          <div className="my-row" key={item.market + ':' + item.code}>
            <div className="my-row-main">
              <div className="my-row-title">
                <strong>{item.name || item.code}</strong>
                <span>{item.code}{item.market === 'HK' ? ' · 港股' : ''}</span>
              </div>
              <div className="my-row-facts">
                <span>{item.shares.toLocaleString()} 股</span>
                <span>成本 {price(item.avg_cost, 3)}</span>
                <span>投入 {money(item.invested)}</span>
                {item.market_value != null ? <span>市值 {money(item.market_value)}</span> : null}
                {item.first_buy_date ? <span>首次 {item.first_buy_date}</span> : null}
              </div>
              {item.note ? <div className="my-row-note" title={item.note}>{item.note}</div> : null}
            </div>
            <div className="my-row-acts">
              <button type="button" className="my-act primary" onClick={() => void view(item)}>看个股</button>
              {!isGuest ? (
                <>
                  <button type="button" className="my-act" onClick={() => setRecord({ market: item.market, code: item.code, name: item.name })}>记录交易</button>
                  <Dropdown
                    trigger={['click']}
                    placement="bottomRight"
                    menu={{
                      items: [{ key: 'remind', label: '设提醒' }],
                      onClick: () => void remind(item),
                    }}
                  >
                    <button type="button" className="my-act more">更多</button>
                  </Dropdown>
                </>
              ) : null}
            </div>
          </div>
        ))}
      </div>
      <TriggerModal open={triggerOpen} security={triggerSecurity} onClose={() => setTriggerOpen(false)} onSaved={() => void load()} />
      <RecordTradeModal
        open={record !== null}
        market={record?.market}
        code={record?.code}
        name={record?.name}
        onClose={() => setRecord(null)}
        onSaved={() => void load()}
      />
    </div>
  )
}

/** 自选：88 只都在这里。现价 + 估值分位来自后端批量取的那一份。 */
function WatchlistTab() {
  const navigate = useNavigate()
  const { isGuest } = useAuth()
  const { modal } = App.useApp()
  const [sortBy, setSortBy] = useState<'added' | 'pe' | 'name'>('added')
  const [page, setPage] = useState(1)
  const [keyword, setKeyword] = useState('')
  const [hits, setHits] = useState<SecuritySearchItem[]>([])
  const [searching, setSearching] = useState(false)
  const [adding, setAdding] = useState('')
  const [triggerOpen, setTriggerOpen] = useState(false)
  const [triggerSecurity, setTriggerSecurity] = useState<Picked | null>(null)
  const [noteTarget, setNoteTarget] = useState<WatchlistItem | null>(null)
  const [noteText, setNoteText] = useState('')
  const [savingNote, setSavingNote] = useState(false)

  // 自选列表：30 秒轮询（后台 / 休市停；失败保留上一份静默处理；加删改备注后立即重拉）
  const {
    data: watchData,
    settled,
    stale: watchStale,
    refresh,
  } = useQuotePolling(() => api.watchlist(), {
    intervalMs: 30000,
    onInitialError: (error) => message.error(error instanceof Error ? error.message : '加载失败'),
  })
  const items = watchData?.items ?? EMPTY_WATCHLIST
  const loading = !settled
  const watchClock = latestQuoteClock(items.map((item) => item.quote?.quote_as_of))

  const search = async (value: string) => {
    const q = value.trim()
    if (!q) {
      setHits([])
      return
    }
    setSearching(true)
    try {
      const body = await api.securitiesSearch(q, 8)
      setHits(body.items)
      if (!body.items.length) message.info('没找到这只票')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '搜索失败')
    } finally {
      setSearching(false)
    }
  }

  const addHit = async (hit: SecuritySearchItem) => {
    const key = hit.market + ':' + hit.code
    setAdding(key)
    try {
      await api.watchlistAdd(hit.id != null ? { universe_id: hit.id } : { query: hit.code })
      message.success('已加自选')
      setKeyword('')
      setHits([])
      await refresh()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加不进自选')
    } finally {
      setAdding('')
    }
  }

  const saveNote = async () => {
    if (!noteTarget) return
    setSavingNote(true)
    try {
      await api.watchlistNote(noteTarget.security.id, noteText)
      message.success('备注已存')
      setNoteTarget(null)
      await refresh()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败')
    } finally {
      setSavingNote(false)
    }
  }

  const remove = async (item: WatchlistItem) => {
    try {
      await api.watchlistRemove(item.security.id)
      message.success('已移出自选')
      await refresh()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '移出失败')
    }
  }

  const sorted = useMemo(() => {
    const list = [...items]
    if (sortBy === 'pe') {
      list.sort((a, b) => (a.quote?.pe_percentile_3y ?? 9999) - (b.quote?.pe_percentile_3y ?? 9999))
    } else if (sortBy === 'name') {
      list.sort((a, b) => a.security.name.localeCompare(b.security.name, 'zh'))
    } else {
      list.sort((a, b) => (a.added_at < b.added_at ? 1 : -1))
    }
    return list
  }, [items, sortBy])

  const pages = Math.max(1, Math.ceil(sorted.length / WATCH_PAGE))
  const current = Math.min(page, pages)
  const paged = sorted.slice((current - 1) * WATCH_PAGE, current * WATCH_PAGE)

  return (
    <div className="my-panel">
      <div className="my-toolbar">
        {!isGuest ? (
          <Input.Search
            className="my-search"
            value={keyword}
            onChange={(event) => setKeyword(event.target.value)}
            onSearch={(value) => void search(value)}
            placeholder="加一只：代码或名称"
            loading={searching}
            allowClear
          />
        ) : null}
        {!loading && items.length ? (
          <div className="my-toolbar-right">
            <span className={'my-scope quote-stamp' + (watchStale ? ' is-stale' : '')}>
              自选 {items.length} 只{watchClock ? ` · 更新于 ${watchClock}` : ''}
            </span>
            <Segmented
              size="small"
              value={sortBy}
              onChange={(value) => {
                setSortBy(value as 'added' | 'pe' | 'name')
                setPage(1)
              }}
              options={[
                { label: '最近添加', value: 'added' },
                { label: 'PE 分位', value: 'pe' },
                { label: '名称', value: 'name' },
              ]}
            />
          </div>
        ) : null}
      </div>
      {hits.length ? (
        <div className="pick-list">
          {hits.map((hit) => {
            const key = hit.market + ':' + hit.code
            return (
              <div className="pick-row" key={key}>
                <strong>{hit.name}</strong>
                <span>{hit.code}{hit.market === 'HK' ? ' · 港股' : ''}{hit.industry ? ' · ' + hit.industry : ''}</span>
                <button type="button" className="my-act primary" disabled={adding === key} onClick={() => void addHit(hit)}>
                  加自选
                </button>
              </div>
            )
          })}
        </div>
      ) : null}
      {loading ? <Skeleton active paragraph={{ rows: 5 }} /> : !items.length ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有自选" />
      ) : (
        <>
          <div className="my-list">
            {paged.map((item) => (
              <div className="my-row" key={item.security.id}>
                <div className="my-row-main">
                  <div className="my-row-title">
                    <strong>{item.security.name}</strong>
                    <span>
                      {item.security.code}
                      {item.security.market === 'HK' ? ' · 港股' : ''}
                      {item.security.industry ? ' · ' + item.security.industry : ''}
                    </span>
                  </div>
                  <div className="my-row-facts">
                    <span>现价 {price(item.quote?.price)}</span>
                    <span>PE 分位 {pct(item.quote?.pe_percentile_3y)}</span>
                    <span>PB 分位 {pct(item.quote?.pb_percentile_3y)}</span>
                    {item.quote?.roe_now != null ? <span>ROE {pct(item.quote.roe_now)}</span> : null}
                    <span>{date(item.added_at)} 加入</span>
                  </div>
                  {item.thesis_note ? <div className="my-row-note" title={item.thesis_note}>{item.thesis_note}</div> : null}
                </div>
                <div className="my-row-acts">
                  <button type="button" className="my-act primary" onClick={() => navigate('/security/' + item.security.id)}>看个股</button>
                  {!isGuest ? (
                    <>
                      <button
                        type="button"
                        className="my-act"
                        onClick={() => {
                          setTriggerSecurity({
                            id: item.security.id,
                            market: item.security.market,
                            code: item.security.code,
                            name: item.security.name,
                          })
                          setTriggerOpen(true)
                        }}
                      >
                        设提醒
                      </button>
                      <Dropdown
                        trigger={['click']}
                        placement="bottomRight"
                        menu={{
                          items: [
                            { key: 'note', label: '改备注' },
                            { key: 'remove', label: '移出' },
                          ],
                          onClick: ({ key }) => {
                            if (key === 'note') {
                              setNoteText(item.thesis_note || '')
                              setNoteTarget(item)
                            }
                            if (key === 'remove') {
                              modal.confirm({
                                title: '移出自选？',
                                content: '这只票的提醒也会一起暂停',
                                okText: '移出',
                                cancelText: '留着',
                                onOk: () => remove(item),
                              })
                            }
                          },
                        }}
                      >
                        <button type="button" className="my-act more">更多</button>
                      </Dropdown>
                    </>
                  ) : null}
                </div>
              </div>
            ))}
          </div>
          {sorted.length > WATCH_PAGE ? (
            <div className="my-pager">
              <Pagination
                size="small"
                current={current}
                pageSize={WATCH_PAGE}
                total={sorted.length}
                showSizeChanger={false}
                onChange={setPage}
              />
            </div>
          ) : null}
        </>
      )}
      <TriggerModal
        open={triggerOpen}
        security={triggerSecurity}
        onClose={() => setTriggerOpen(false)}
        onSaved={() => void refresh()}
      />
      <Modal
        open={noteTarget !== null}
        title={noteTarget ? '关注理由 · ' + noteTarget.security.name : ''}
        onCancel={() => setNoteTarget(null)}
        onOk={() => void saveNote()}
        okText="保存"
        cancelText="取消"
        confirmLoading={savingNote}
        destroyOnHidden
      >
        <Input.TextArea rows={3} maxLength={200} value={noteText} onChange={(event) => setNoteText(event.target.value)} placeholder="我为什么关注它" />
      </Modal>
    </div>
  )
}

/** 提醒：到价提醒、已触发、公告告警，三类都在这里管。 */
function TriggersTab() {
  const navigate = useNavigate()
  const { isGuest } = useAuth()
  const { modal } = App.useApp()
  const [triggers, setTriggers] = useState<TriggerItem[]>([])
  const [events, setEvents] = useState<TriggerEventItem[]>([])
  const [alerts, setAlerts] = useState<AlertItem[]>([])
  const [loading, setLoading] = useState(true)
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(0)
  const [eventBusy, setEventBusy] = useState(0)

  const load = useCallback(async () => {
    try {
      const [triggerBody, dash] = await Promise.all([api.triggers(), api.dashboard()])
      setTriggers(triggerBody.triggers)
      setEvents(triggerBody.events)
      setAlerts(dash.alerts.filter((row) => row.kind === 'notice'))
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const pauseToggle = async (item: TriggerItem) => {
    setBusy(item.id)
    try {
      await api.triggerStatus(item.id, item.status === 'active' ? 'paused' : 'active')
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '改不动这条提醒')
    } finally {
      setBusy(0)
    }
  }

  const remove = async (item: TriggerItem) => {
    setBusy(item.id)
    try {
      await api.triggerDelete(item.id)
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '删不掉这条提醒')
    } finally {
      setBusy(0)
    }
  }

  const handleAlert = async (alert: AlertItem) => {
    try {
      await api.alertHandled(alert.id, true)
      setAlerts((prev) => prev.map((row) => (row.id === alert.id ? { ...row, handled: true } : row)))
    } catch (error) {
      message.error(error instanceof Error ? error.message : '标记失败')
    }
  }

  const handleEvent = async (event: TriggerEventItem) => {
    setEventBusy(event.id)
    try {
      await api.triggerEventHandled(event.id, true)
      setEvents((prev) => prev.map((row) => (row.id === event.id ? { ...row, handled: true } : row)))
    } catch (error) {
      message.error(error instanceof Error ? error.message : '标记失败')
    } finally {
      setEventBusy(0)
    }
  }

  if (loading) return <Skeleton active paragraph={{ rows: 4 }} />

  const live = triggers.filter((item) => item.status === 'active').length
  const pendingAlerts = alerts.filter((item) => !item.handled).length

  return (
    <div className="my-panel">
      <div className="my-scope-line">
        <span className="my-scope">生效中 {live} 条 · 已触发 {events.length} 条 · 公告告警 {pendingAlerts} 条</span>
        {!isGuest ? <Button size="small" type="primary" onClick={() => setOpen(true)}>设提醒</Button> : null}
      </div>
      {!triggers.length && !events.length && !alerts.length ? (
        <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没设提醒">
          {!isGuest ? <Button type="primary" onClick={() => setOpen(true)}>设提醒</Button> : null}
        </Empty>
      ) : null}
      {triggers.length ? (
        <div className="my-block">
          <div className="my-block-title">我的提醒</div>
          <div className="my-list">
            {triggers.map((item) => (
              <div className="my-row" key={item.id}>
                <div className="my-row-main">
                  <div className="my-row-title">
                    <strong>{item.security_name}</strong>
                    <span>{item.security_symbol}</span>
                    <StateTag tone={item.status === 'active' ? 'ok' : item.status === 'triggered' ? 'warn' : 'neutral'}>
                      {item.status === 'active' ? '生效中' : item.status === 'triggered' ? '已触发' : '已暂停'}
                    </StateTag>
                  </div>
                  <div className="my-row-facts">
                    <span>{(item.direction === 'at_or_below' ? '≤ ' : '≥ ') + item.target_price.toFixed(2)}</span>
                    {item.current_price != null || item.base_price != null ? (
                      <span>现价 {(item.current_price ?? item.base_price ?? 0).toFixed(2)}</span>
                    ) : null}
                    {item.distance_pct != null ? <span>距离 {pct(item.distance_pct)}</span> : null}
                  </div>
                  {item.note ? <div className="my-row-note" title={item.note}>{item.note}</div> : null}
                </div>
                <div className="my-row-acts">
                  <button type="button" className="my-act primary" onClick={() => navigate('/security/' + item.security_id)}>看个股</button>
                  {!isGuest && item.status !== 'triggered' ? (
                    <button type="button" className="my-act" disabled={busy === item.id} onClick={() => void pauseToggle(item)}>
                      {item.status === 'active' ? '暂停' : '恢复'}
                    </button>
                  ) : null}
                  {!isGuest ? (
                    <Dropdown
                      trigger={['click']}
                      placement="bottomRight"
                      menu={{
                        items: [{ key: 'delete', label: '删掉', disabled: busy === item.id }],
                        onClick: ({ key }) => {
                          if (key !== 'delete') return
                          modal.confirm({
                            title: '删掉这条提醒？',
                            okText: '删掉',
                            cancelText: '留着',
                            onOk: () => remove(item),
                          })
                        },
                      }}
                    >
                      <button type="button" className="my-act more" disabled={busy === item.id}>更多</button>
                    </Dropdown>
                  ) : null}
                </div>
              </div>
            ))}
          </div>
        </div>
      ) : null}
      {events.length ? (
        <div className="my-block">
          <div className="my-block-title">已经到过价</div>
          <div className="my-list">
            {events.map((event) => (
              <div className="my-row" key={event.id}>
                <div className="my-row-main">
                  <div className="my-row-title">
                    <strong>{event.security_name}</strong>
                    <span>{event.security_symbol}</span>
                    {event.handled ? <StateTag tone="neutral">已处理</StateTag> : <StateTag tone="warn">未处理</StateTag>}
                  </div>
                  <div className="my-row-facts">
                    <span>触发 {event.observed_price.toFixed(2)}</span>
                    <span>目标 {event.target_price.toFixed(2)}</span>
                    <span>{dateTime(event.created_at)}</span>
                  </div>
                </div>
                <div className="my-row-acts">
                  <button type="button" className="my-act primary" onClick={() => navigate('/security/' + event.security_id)}>看个股</button>
                  {!isGuest && !event.handled ? (
                    <button type="button" className="my-act" disabled={eventBusy === event.id} onClick={() => void handleEvent(event)}>标已处理</button>
                  ) : null}
                </div>
              </div>
            ))}
          </div>
        </div>
      ) : null}
      {alerts.length ? (
        <div className="my-block">
          <div className="my-block-title">公告告警</div>
          <div className="my-list">
            {alerts.map((alert) => (
              <div className="my-row" key={alert.id}>
                <div className="my-row-main">
                  <div className="my-row-title">
                    <strong>{alert.security_name}</strong>
                    <span>{alert.security_symbol}</span>
                    {alert.handled ? <StateTag tone="neutral">已处理</StateTag> : <StateTag tone="warn">未处理</StateTag>}
                  </div>
                  <div className="my-row-fact">{normalizePct(alertHeadline(alert.title))}</div>
                  <div className="my-row-facts">
                    <span>{dateTime(alert.created_at)}</span>
                  </div>
                </div>
                <div className="my-row-acts">
                  <button type="button" className="my-act primary" onClick={() => navigate('/security/' + alert.security_id)}>看个股</button>
                  {!isGuest && !alert.handled ? (
                    <button type="button" className="my-act" onClick={() => void handleAlert(alert)}>标已处理</button>
                  ) : null}
                </div>
              </div>
            ))}
          </div>
        </div>
      ) : null}
      <TriggerModal open={open} onClose={() => setOpen(false)} onSaved={() => void load()} />
    </div>
  )
}

/** 我的：持仓 / 自选 / 提醒 / 交易 / 模拟 / 框架。都是我自己的东西。 */
export default function MyPage() {
  const [params, setParams] = useSearchParams()
  const raw = params.get('tab')
  const tab: TabKey =
    raw === 'watchlist' || raw === 'triggers' || raw === 'trades' || raw === 'sim' || raw === 'framework'
      ? raw
      : 'positions'

  const change = (next: TabKey) => setParams(next === 'positions' ? {} : { tab: next })

  return (
    <div className="my-page">
      <Segmented className="my-tabs" value={tab} options={TABS} onChange={(value) => change(value as TabKey)} />
      {tab === 'positions' ? <PositionsTab onGoTrades={() => change('trades')} /> : null}
      {tab === 'watchlist' ? <WatchlistTab /> : null}
      {tab === 'triggers' ? <TriggersTab /> : null}
      {tab === 'trades' ? <TradePanel /> : null}
      {tab === 'sim' ? <SimAccountView showOverview /> : null}
      {tab === 'framework' ? <FrameworkPanel /> : null}
    </div>
  )
}
