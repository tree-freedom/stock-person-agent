import { useCallback, useEffect, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { App, Button, Card, Collapse, Empty, Input, InputNumber, Segmented, Skeleton } from 'antd'
import { api } from '../api'
import { useAuth } from '../auth'
import { date, dateTime, latestQuoteClock, pct, quoteClock, signedPct } from '../format'
import { useQuotePolling } from '../hooks/useQuotePolling'
import type {
  KlineData,
  MinuteData,
  SecuritySearchItem,
  SimAccount,
  SimOrder,
  SimPositionItem,
  TradeItem,
  TrainingRuleItem,
  TrainingRulesView,
  TrainingSummary,
  WatchlistItem,
} from '../types'
import EditOrderModal from './EditOrderModal'
import KLineChart, {
  KLINE_DEFAULT_RANGE,
  type MaFlags,
  type MaKey,
} from './KLineChart'
import MinuteChart from './MinuteChart'
import OrderBookCard from './OrderBookCard'
import RecordTradeModal from './RecordTradeModal'
import TradeOrderPanel, { type OrderRequest } from './TradeOrderPanel'
import { StateTag } from './StateTag'
import { compactMoney, pnlClass, signedMoney, yuan } from '../trainingShared'

const SIDE_TEXT: Record<string, string> = {
  buy: '买入',
  add: '加仓',
  sell: '卖出',
  reduce: '减仓',
  hold: '持有',
  note: '备注',
}

function sideClass(side: string) {
  if (side === 'buy' || side === 'add') return 'sim-up'
  if (side === 'sell' || side === 'reduce') return 'sim-down'
  return ''
}

/** 条目式列表的键盘触发：只在条目本身聚焦时响应 Enter / 空格，不拦内部按钮。 */
function activateOnKey(run: () => void) {
  return (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.target !== event.currentTarget) return
    if (event.key === 'Enter' || event.key === ' ') {
      event.preventDefault()
      run()
    }
  }
}

type ActiveStock = { market: string; code: string; name: string }
type WatchSort = 'default' | 'change' | 'name'
type ChartPeriod = 'minute' | 'day' | 'week' | 'month'
type KlinePeriod = 'day' | 'week' | 'month'

const EMPTY_WATCHLIST: WatchlistItem[] = []

const PERIOD_LABEL: Record<KlinePeriod, string> = { day: '日线', week: '周线', month: '月线' }
const PERIOD_K: Record<KlinePeriod, string> = { day: '日K', week: '周K', month: '月K' }

function bigMoney(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return '—'
  if (value >= 1e8) return (value / 1e8).toFixed(2) + '亿'
  if (value >= 1e4) return (value / 1e4).toFixed(2) + '万'
  return value.toFixed(0)
}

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

/**
 * 交易页（/trade，模拟终端）：自选列表 + 日 K / 五档盘口 + 模拟下单 / 持仓成交委托；首屏不放资产卡，专心交易。
 * 我的 → 模拟 复用同一个组件并传 showOverview，四张资产总览卡只在那里显示。
 * 共用账本（trades.account=sim），不影响实盘；只记事实，不给买卖建议。
 */
export default function SimAccountView({ showOverview = false }: { showOverview?: boolean }) {
  const navigate = useNavigate()
  const { isGuest } = useAuth()
  const { modal, message } = App.useApp()
  const [searchParams, setSearchParams] = useSearchParams()
  const [account, setAccount] = useState<SimAccount | null>(null)
  const [trades, setTrades] = useState<TradeItem[]>([])
  const [summary, setSummary] = useState<TrainingSummary | null>(null)
  const [rules, setRules] = useState<TrainingRulesView | null>(null)
  const [loading, setLoading] = useState(true)
  const [creating, setCreating] = useState(false)
  const [initialCash, setInitialCash] = useState<number | null>(1000000)
  const [leftTab, setLeftTab] = useState<'positions' | 'trades' | 'orders'>('positions')
  const [dockOpen, setDockOpen] = useState(false)
  const [orders, setOrders] = useState<SimOrder[]>([])
  const [orderRequest, setOrderRequest] = useState<OrderRequest | null>(null)
  const [holdTarget, setHoldTarget] = useState<{ market: string; code: string; name: string } | null>(null)
  const [editTrade, setEditTrade] = useState<TradeItem | null>(null)
  const [editOrder, setEditOrder] = useState<SimOrder | null>(null)
  const [drafting, setDrafting] = useState(false)
  const [draftNote, setDraftNote] = useState('')
  const [active, setActive] = useState<ActiveStock | null>(null)
  const [kline, setKline] = useState<KlineData | null>(null)
  const [klineLoading, setKlineLoading] = useState(false)
  const [klineError, setKlineError] = useState(false)
  const [klineReload, setKlineReload] = useState(0)
  const [chartPeriod, setChartPeriod] = useState<ChartPeriod>('day')
  const [minute, setMinute] = useState<MinuteData | null>(null)
  const [minuteLoading, setMinuteLoading] = useState(false)
  const [minuteError, setMinuteError] = useState(false)
  const [minuteReload, setMinuteReload] = useState(0)
  const [maOn, setMaOn] = useState<MaFlags>({
    ma5: true,
    ma10: true,
    ma20: true,
    ma60: true,
    vma5: true,
    vma10: true,
  })
  const [chartCustom, setChartCustom] = useState(false)
  const [resetKey, setResetKey] = useState(0)
  const [watchSort, setWatchSort] = useState<WatchSort>('default')
  const [addOpen, setAddOpen] = useState(false)
  const [addKeyword, setAddKeyword] = useState('')
  const [addHits, setAddHits] = useState<SecuritySearchItem[]>([])
  const [addSearching, setAddSearching] = useState(false)
  const [addBusy, setAddBusy] = useState(false)
  const requestSeq = useRef(0)
  const klineSeq = useRef(0)
  const minuteSeq = useRef(0)
  const defaultedRef = useRef(false)
  const orderSigRef = useRef('')
  // 从榜单 / 个股页带进来的预填参数：先存着，等账户可用（已建户）再生效
  const prefillRef = useRef<Omit<OrderRequest, 'key'> | null>(null)
  const consumedQueryRef = useRef('')
  const prefillSig = searchParams.toString()

  const loadAll = useCallback(async (silent = false) => {
    if (!silent) setLoading(true)
    try {
      // 先拉委托：列表接口会按现价撮合，后面取的账户 / 成交才包含刚成交的单
      const orderBody = await api.trainingOrders()
      const orderList = orderBody.items
      const [acc, tradeBody, sum, ruleView] = await Promise.all([
        api.trainingAccount(),
        api.trades(200, 'sim'),
        api.trainingSummary(),
        api.trainingRules('sim'),
      ])
      setOrders(orderList)
      orderSigRef.current = orderList.map((item) => `${item.id}:${item.status}`).join(',')
      setAccount(acc)
      setTrades(tradeBody.items)
      setSummary(sum)
      setRules(ruleView)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    } finally {
      if (!silent) setLoading(false)
    }
  }, [])

  // 自选列表：30 秒轮询（后台 / 休市停；失败保留上一份静默处理；加删后 refresh 立即重拉）
  const {
    data: watchData,
    settled: watchSettled,
    stale: watchStale,
    refresh: refreshWatchlist,
  } = useQuotePolling(() => api.watchlist(), {
    intervalMs: 30000,
    onInitialError: (error) => message.error(error instanceof Error ? error.message : '自选加载失败'),
  })
  const watchlist = watchData?.items ?? EMPTY_WATCHLIST
  const watchLoading = !watchSettled
  const watchClock = latestQuoteClock(watchlist.map((item) => item.quote?.quote_as_of))

  useEffect(() => {
    void loadAll()
  }, [loadAll])

  // 只读一次 URL 上的 market/code/name/side：不合法就忽略，读完立刻清掉，刷新不重复预填
  useEffect(() => {
    if (showOverview) return
    if (!prefillSig) {
      // URL 清干净了，下次再带同样的参数进来还能重新生效
      consumedQueryRef.current = ''
      return
    }
    if (consumedQueryRef.current === prefillSig) return
    consumedQueryRef.current = prefillSig
    const market = searchParams.get('market') ?? ''
    const code = (searchParams.get('code') ?? '').trim()
    const rawSide = searchParams.get('side')
    if ((market !== 'A' && market !== 'HK') || !code) {
      setSearchParams({}, { replace: true })
      return
    }
    const name = (searchParams.get('name') ?? '').trim() || code
    const side: 'buy' | 'sell' = rawSide === 'sell' ? 'sell' : 'buy'
    // 别让「首次进页默认选自选第一只」把这只票盖掉
    defaultedRef.current = true
    prefillRef.current = { market, code, name, side }
    setSearchParams({}, { replace: true })
  }, [prefillSig, searchParams, setSearchParams, showOverview])

  // 预填等到账户可用再生效：没建户时先留在建户页，建好后再带进下单面板
  useEffect(() => {
    if (!account?.exists || !prefillRef.current) return
    const prefill = prefillRef.current
    prefillRef.current = null
    const target: ActiveStock = { market: prefill.market, code: prefill.code, name: prefill.name }
    requestSeq.current += 1
    setActive(target)
    setOrderRequest({ key: requestSeq.current, ...prefill })
  }, [account])

  // 委托列表 10 秒静默刷新：列表接口会先按现价撮合；有新成交 / 撤单 / 过期时重拉账户与成交
  useEffect(() => {
    const timer = window.setInterval(() => {
      if (document.hidden) return
      void (async () => {
        try {
          const body = await api.trainingOrders()
          setOrders(body.items)
          const sig = body.items.map((item) => `${item.id}:${item.status}`).join(',')
          if (sig !== orderSigRef.current) {
            orderSigRef.current = sig
            await loadAll(true)
          }
        } catch {
          // 轮询失败静默，不弹错
        }
      })()
    }, 10000)
    return () => window.clearInterval(timer)
  }, [loadAll])

  // 首次进页默认选中自选第一只，并把这只票带进下单面板
  useEffect(() => {
    if (defaultedRef.current || watchLoading || !watchlist.length) return
    defaultedRef.current = true
    const first = watchlist[0].security
    const target: ActiveStock = { market: first.market, code: first.code, name: first.name }
    requestSeq.current += 1
    setActive(target)
    setOrderRequest({ key: requestSeq.current, ...target, side: 'buy' })
  }, [watchLoading, watchlist])

  // 选中标的现价 + 摘要 + 五档盘口：10 秒（后台 / 休市停；切票清旧值；失败保留上一份）
  const activeMarket = active?.market ?? ''
  const activeCode = active?.code ?? ''
  const { data: quote, stale: quoteStale } = useQuotePolling(
    () => api.trainingQuote(activeMarket, activeCode),
    {
      intervalMs: 10000,
      enabled: Boolean(activeMarket && activeCode),
      resetKey: activeMarket + ':' + activeCode,
    },
  )

  // 日 / 周 / 月 K：一次取上市以来全部（days=0），时间窗预设只决定前端默认显示多少根
  // 请求失败 / 后端取数异常（error）单独记，不能和「真的没数据」共用同一个空态
  useEffect(() => {
    if (!active || chartPeriod === 'minute') {
      klineSeq.current += 1
      setKline(null)
      setKlineError(false)
      setKlineLoading(false)
      return
    }
    klineSeq.current += 1
    const seq = klineSeq.current
    const { market, code } = active
    let alive = true
    setKlineLoading(true)
    setKline(null)
    setKlineError(false)
    void (async () => {
      try {
        const data = await api.trainingKline(market, code, 0, chartPeriod)
        if (alive && seq === klineSeq.current) {
          if (data.error) {
            setKlineError(true)
          } else {
            setKline(data)
          }
        }
      } catch {
        if (alive && seq === klineSeq.current) setKlineError(true)
      } finally {
        if (alive && seq === klineSeq.current) setKlineLoading(false)
      }
    })()
    return () => {
      alive = false
    }
  }, [active, chartPeriod, klineReload])

  // 分时：当日 1 分钟价格 / 均价 / 成交量，60 秒静默刷新（后台跳过）
  // 首次加载失败 / 后端取数异常（error）单独记，静默轮询失败保留已有分时图
  useEffect(() => {
    if (!active || chartPeriod !== 'minute') {
      minuteSeq.current += 1
      setMinute(null)
      setMinuteError(false)
      setMinuteLoading(false)
      return
    }
    minuteSeq.current += 1
    const seq = minuteSeq.current
    const { market, code } = active
    let alive = true
    setMinuteLoading(true)
    setMinute(null)
    setMinuteError(false)
    const load = async (silent: boolean) => {
      try {
        const data = await api.trainingMinute(market, code)
        if (alive && seq === minuteSeq.current) {
          if (data.error) {
            if (!silent) setMinuteError(true)
          } else {
            setMinuteError(false)
            setMinute(data)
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
  }, [active, chartPeriod, minuteReload])

  useEffect(() => {
    setChartCustom(false)
  }, [active])

  const createAccount = async () => {
    if (!(initialCash != null && initialCash > 0)) {
      message.warning('初始资金要大于 0')
      return
    }
    setCreating(true)
    try {
      const body = await api.trainingAccountCreate(initialCash)
      message.success('模拟账户已建好')
      setAccount(body)
      await loadAll(true)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '建户失败')
    } finally {
      setCreating(false)
    }
  }

  const activeKey = active ? `${active.market}:${active.code}` : ''

  const pickWatch = (item: WatchlistItem) => {
    const security = item.security
    const key = `${security.market}:${security.code}`
    setActive({ market: security.market, code: security.code, name: security.name })
    if (key === activeKey) return
    requestSeq.current += 1
    setOrderRequest({
      key: requestSeq.current,
      market: security.market,
      code: security.code,
      name: security.name,
      side: 'buy',
    })
  }

  const pickInPanel = (security: { market: string; code: string; name: string }) => {
    setActive(security)
  }

  const openOrder = (position: SimPositionItem, side: 'buy' | 'sell') => {
    const target: ActiveStock = {
      market: position.market,
      code: position.code,
      name: position.name || position.code,
    }
    requestSeq.current += 1
    setActive(target)
    setOrderRequest({ key: requestSeq.current, ...target, side })
  }

  const focusRow = (
    security: { market: string; code: string; name: string },
    side: 'buy' | 'sell' = 'buy',
  ) => {
    const key = `${security.market}:${security.code}`
    setActive(security)
    if (key === activeKey && side === 'buy') return
    requestSeq.current += 1
    setOrderRequest({ key: requestSeq.current, ...security, side })
  }

  const changePeriod = (next: ChartPeriod) => {
    if (next === chartPeriod) return
    setChartPeriod(next)
    setChartCustom(false)
  }

  const toggleMa = (key: MaKey) => {
    setMaOn((prev) => ({ ...prev, [key]: !prev[key] }))
  }

  const searchAdd = async (value: string) => {
    const q = value.trim()
    if (!q) {
      setAddHits([])
      return
    }
    setAddSearching(true)
    try {
      const body = await api.securitiesSearch(q, 8)
      setAddHits(body.items)
      if (!body.items.length) {
        message.info(body.ready ? '没找到这只票' : '标的池还没同步好')
      }
    } catch (error) {
      message.error(error instanceof Error ? error.message : '搜索失败')
    } finally {
      setAddSearching(false)
    }
  }

  const addWatch = async (item: SecuritySearchItem) => {
    if (addBusy) return
    setAddBusy(true)
    try {
      // id 是 security_universe.id（可空）；没有 id 时就按代码查
      if (item.id != null) await api.watchlistAdd({ universe_id: item.id })
      else await api.watchlistAdd({ query: item.code })
      message.success(`已加自选：${item.name}`)
      setAddKeyword('')
      setAddHits([])
      setAddOpen(false)
      await refreshWatchlist()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加自选失败')
    } finally {
      setAddBusy(false)
    }
  }

  const removeWatch = (item: WatchlistItem) => {
    const { security } = item
    modal.confirm({
      title: '移出自选？',
      content: `${security.name}（${security.code}）。这只票的提醒也会一起暂停。`,
      okText: '移出',
      cancelText: '留着',
      onOk: async () => {
        try {
          await api.watchlistRemove(security.id)
          message.success('已移出自选')
          await refreshWatchlist()
        } catch (error) {
          message.error(error instanceof Error ? error.message : '移出失败')
        }
      },
    })
  }

  const confirmDelete = (row: TradeItem) => {
    modal.confirm({
      title: '删掉这笔模拟成交？',
      content: '删掉后模拟持仓和可用资金会重算，恢复不了',
      okText: '删掉',
      cancelText: '留着',
      onOk: async () => {
        try {
          await api.deleteTrade(row.id)
          message.success('已删掉')
          await loadAll(true)
        } catch (error) {
          message.error(error instanceof Error ? error.message : '删除失败')
        }
      },
    })
  }

  const confirmCancelOrder = (row: SimOrder) => {
    modal.confirm({
      title: '撤掉这笔委托？',
      content: `${row.name || row.code}（${row.code}） ${row.side === 'buy' ? '买入' : '卖出'} ${row.shares.toLocaleString()} 股 @ ${row.price.toFixed(2)}。撤单后冻结的${row.side === 'buy' ? '资金' : '可卖'}立即释放。`,
      okText: '撤单',
      cancelText: '留着',
      onOk: async () => {
        try {
          await api.trainingOrderCancel(row.id)
          message.success('已撤单')
          await loadAll(true)
        } catch (error) {
          message.error(error instanceof Error ? error.message : '撤单失败')
        }
      },
    })
  }

  const draft = async () => {
    setDrafting(true)
    setDraftNote('')
    try {
      const view = await api.trainingDraft('sim')
      setRules(view)
      if (!view.generated) message.info('证据还不够，这次没起草出规则')
      else message.success(`起草了 ${view.generated} 条规则草案`)
    } catch (error) {
      const text = error instanceof Error ? error.message : '生成失败'
      setDraftNote(text)
      message.warning(text)
    } finally {
      setDrafting(false)
    }
  }

  const adopt = async (rule: TrainingRuleItem) => {
    try {
      const body = await api.trainingAdopt(rule.id)
      if (rule.target === 'preference') {
        message.success('已记进记忆')
      } else if (body.rescan?.started) {
        message.success('已改口径，正在重扫找股')
      } else if (body.rescan?.queued) {
        message.success('已改口径，重扫已排队')
      } else {
        message.success('已改口径')
      }
      await loadAll(true)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '采纳失败')
    }
  }

  const dismiss = async (rule: TrainingRuleItem) => {
    try {
      await api.trainingDismiss(rule.id)
      message.success(rule.status === 'adopted' ? '已停用' : '已忽略，下次不再重复提')
      await loadAll(true)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    }
  }

  if (loading) return <Skeleton active paragraph={{ rows: 6 }} />
  if (!account) return null

  const setupCard = (
    <Card className="sim-setup trade-setup">
      <div className="sim-setup-body">
        <div className="sim-setup-title">开始训练</div>
        <div className="sim-setup-lead">
          用模拟资金按真实 A 股规则练手：T+1、100 股整数倍、自动算手续费。只记在自己的模拟账户里，不影响实盘。
        </div>
        <div className="sim-setup-row">
          <span className="sim-setup-label">初始资金</span>
          <InputNumber
            value={initialCash}
            onChange={(value) => setInitialCash(typeof value === 'number' ? value : null)}
            min={1000}
            step={100000}
            precision={0}
            style={{ width: 140 }}
          />
          {!isGuest ? (
            <Button type="primary" loading={creating} onClick={() => void createAccount()}>
              开始训练
            </Button>
          ) : null}
        </div>
        <div className="sim-setup-note">
          费率（简化）：买入 0.025% · 卖出 0.075%（含印花税，不算最低 5 元和过户费）。初始资金建户后不可改。
        </div>
      </div>
    </Card>
  )

  const sample = summary?.sample ?? account.sample
  const pendingRules = rules?.pending ?? []
  const adoptedRules = rules?.adopted ?? []
  const dismissedCount = rules?.dismissed.length ?? 0
  const pendingOrders = orders.filter((item) => item.status === 'pending')
  const bookMeta =
    leftTab === 'positions'
      ? account.missing_quotes > 0
        ? '部分行情取不到，市值按成本估算'
        : account.position_count + ' 只持仓'
      : leftTab === 'trades'
        ? trades.length + ' 条记录'
        : pendingOrders.length
          ? pendingOrders.length +
            ' 笔挂单' +
            (account.frozen_cash > 0 ? ' · 冻结 ' + yuan(account.frozen_cash) : '')
          : orders.length + ' 条委托'

  const confirmCancelAllOrders = () => {
    if (!pendingOrders.length) return
    modal.confirm({
      title: `撤掉全部 ${pendingOrders.length} 笔挂单？`,
      content: '撤单后冻结的资金和可卖立即释放，已成交的不受影响。',
      okText: '全部撤单',
      cancelText: '取消',
      okButtonProps: { danger: true },
      onOk: async () => {
        let done = 0
        let failed = 0
        for (const row of pendingOrders) {
          try {
            await api.trainingOrderCancel(row.id)
            done += 1
          } catch {
            failed += 1
          }
        }
        await loadAll(true)
        if (done) message.success(`已撤 ${done} 笔${failed ? `，${failed} 笔没撤成` : ''}`)
        else if (failed) message.error('撤单没成，可能已成交或过期，列表已刷新')
      },
    })
  }

  const summaryLabel = (
    <span className="sim-summary-head">
      <strong>训练小结</strong>
      <span>
        样本 {sample.trades}/{sample.trade_target} 笔 · {sample.stocks}/{sample.stock_target} 只
      </span>
      <span>
        规则草案 待确认 {pendingRules.length} · 已确认 {adoptedRules.length}
      </span>
    </span>
  )

  const summaryBody = (
    <div className="sim-summary-grid">
      <div className="sim-summary-block">
        <div className="sim-summary-title">标签分布（本地统计）</div>
        {summary?.by_tag.length ? (
          summary.by_tag.map((item) => (
            <div className="sim-tagstat" key={item.tag}>
              <div className="sim-tagstat-left">
                <strong>{item.tag}</strong>
                <span>
                  {item.count} 笔 · {pct(item.share)}
                </span>
              </div>
              <div className="sim-tagstat-meta">
                {item.pe_bucket ? `PE 分位桶 ${item.pe_bucket} · n=${item.pe_n}` : '无估值分位'}
                {item.enough ? '' : ' · 样本少'}
              </div>
            </div>
          ))
        ) : (
          <div className="sim-rule-state">还没有带理由标签的操作</div>
        )}
        <div className="sim-summary-facts">
          <span>已平仓 {summary?.closed.count ?? 0} 笔</span>
          <span>
            平均持有{' '}
            {summary?.closed.avg_holding_days == null ? '—' : summary.closed.avg_holding_days + ' 天'}
          </span>
          <span>
            中位{' '}
            {summary?.closed.median_holding_days == null
              ? '—'
              : summary.closed.median_holding_days + ' 天'}
          </span>
          <span>计划持有填写率 {pct(summary?.horizon_fill_rate)}</span>
          <span>失效条件填写率 {pct(summary?.invalidation_fill_rate)}</span>
        </div>
      </div>
      <div className="sim-summary-block">
        <div className="sim-rule-title-row">
          <span className="sim-summary-title">规则草案（只有你点采纳才生效）</span>
          {!isGuest ? (
            <Button size="small" loading={drafting} onClick={() => void draft()}>
              {pendingRules.length ? '重新生成' : '生成草案'}
            </Button>
          ) : null}
        </div>
        {draftNote ? (
          <div className="sim-rule-state">
            {draftNote}
            {draftNote.includes('模型') ? (
              <button type="button" className="sim-link" onClick={() => navigate('/settings')}>
                去设置
              </button>
            ) : null}
          </div>
        ) : null}
        {pendingRules.length ? (
          pendingRules.map((rule) => (
            <div className="sim-rule" key={rule.id}>
              <div className="sim-rule-main">
                <span className="sim-rule-text">{rule.text}</span>
                <span className="sim-rule-meta">
                  {rule.target === 'criterion'
                    ? `改口径「${rule.criterion_label}」：${rule.criterion_value ?? '—'} → ${rule.suggested_value ?? '—'}`
                    : '记进记忆'}
                  {rule.basis ? ` · ${rule.basis}` : ''}
                  {rule.evidence?.length ? ` · 依据：${rule.evidence.join('；')}` : ''}
                </span>
              </div>
              {!isGuest ? (
                <div className="sim-rule-acts">
                  <button type="button" className="my-act primary" onClick={() => void adopt(rule)}>
                    采纳
                  </button>
                  <button type="button" className="my-act" onClick={() => void dismiss(rule)}>
                    不要
                  </button>
                </div>
              ) : null}
            </div>
          ))
        ) : (
          <div className="sim-rule-state">
            {sample.ready ? '还没有待确认的草案，点「生成草案」让模型看你的标签统计。' : '样本到门槛后可以生成规则草案：≥20 笔带理由的操作且覆盖 ≥8 只股票。'}
          </div>
        )}
        {adoptedRules.length ? (
          <div className="sim-rule-adopted">
            <div className="sim-summary-title">已确认</div>
            {adoptedRules.map((rule) => (
              <div className="sim-rule" key={rule.id}>
                <div className="sim-rule-main">
                  <span className="sim-rule-text">{rule.text}</span>
                  <span className="sim-rule-meta">
                    {rule.target === 'criterion'
                      ? `口径「${rule.criterion_label}」已改为 ${rule.suggested_value ?? '—'}`
                      : '偏好规则 · 已进记忆与初判上下文'}
                  </span>
                </div>
                {!isGuest ? (
                  <div className="sim-rule-acts">
                    {rule.target === 'preference' ? (
                      <button type="button" className="my-act" onClick={() => void dismiss(rule)}>
                        停用
                      </button>
                    ) : null}
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        ) : null}
        {dismissedCount ? (
          <div className="sim-rule-state">已忽略 / 停用 {dismissedCount} 条（下次不再重复提）</div>
        ) : null}
      </div>
    </div>
  )

  const bars = kline?.bars ?? []
  const lastBar = bars.length ? bars[bars.length - 1] : null
  const prevBar = bars.length > 1 ? bars[bars.length - 2] : null
  const minuteLast = minute && minute.points.length ? minute.points[minute.points.length - 1] : null
  const minutePrev =
    minute?.prev_close != null && minute.prev_close > 0 ? minute.prev_close : null
  const headPrice = quote?.price ?? lastBar?.close ?? minuteLast?.price ?? null
  const headChange =
    quote?.change_pct ??
    (lastBar && prevBar && prevBar.close > 0
      ? ((lastBar.close - prevBar.close) / prevBar.close) * 100
      : minuteLast && minutePrev
        ? ((minuteLast.price - minutePrev) / minutePrev) * 100
        : null)
  const headName =
    active?.name || quote?.name || kline?.name || active?.code || ''

  const activePosition = active
    ? account.positions.find((item) => item.market === active.market && item.code === active.code)
    : undefined

  const watchRows = watchlist.map((item) => {
    const security = item.security
    const key = `${security.market}:${security.code}`
    const isActive = key === activeKey
    const price = isActive && quote?.price != null ? quote.price : (item.quote?.price ?? null)
    const change =
      isActive && quote?.change_pct != null ? quote.change_pct : (item.quote?.change_pct ?? null)
    return { item, security, key, isActive, price, change }
  })
  const sortedWatch = [...watchRows].sort((a, b) => {
    if (watchSort === 'change') {
      if (a.change == null && b.change == null) return 0
      if (a.change == null) return 1
      if (b.change == null) return -1
      return b.change - a.change
    }
    if (watchSort === 'name') return a.security.name.localeCompare(b.security.name, 'zh-CN')
    return 0
  })

  const watchCard = (
    <aside className="trade-watch-card" aria-label="自选股">
      <div className="trade-watch-head">
        <strong>自选</strong>
        <span className="trade-watch-head-right">
          <span className="trade-watch-count">{watchlist.length} 只</span>
          {!isGuest ? (
            <button
              type="button"
              className="trade-watch-add-btn"
              onClick={() => setAddOpen((open) => !open)}
            >
              {addOpen ? '收起' : '+ 加自选'}
            </button>
          ) : null}
        </span>
      </div>
      {!isGuest && addOpen ? (
        <div className="trade-watch-add">
          <Input.Search
            size="small"
            value={addKeyword}
            onChange={(event) => setAddKeyword(event.target.value)}
            onSearch={(value) => void searchAdd(value)}
            placeholder="代码 / 名称 / 拼音"
            loading={addSearching}
            allowClear
          />
          {addHits.length ? (
            <div className="pick-list sim-hits trade-watch-hits">
              {addHits.map((item) => (
                <button
                  type="button"
                  key={`${item.market}:${item.code}`}
                  className="pick-row"
                  disabled={addBusy}
                  onClick={() => void addWatch(item)}
                >
                  <strong>{item.name}</strong>
                  <span>
                    {item.code}
                    {item.market === 'HK' ? ' · 港股' : ' · A股'}
                  </span>
                </button>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}
      <div className="trade-watch-sort">
        <Segmented
          size="small"
          value={watchSort}
          options={[
            { label: '默认', value: 'default' },
            { label: '涨跌', value: 'change' },
            { label: '名称', value: 'name' },
          ]}
          onChange={(value) => setWatchSort(value as WatchSort)}
        />
      </div>
      {watchClock ? (
        <div className={'trade-watch-updated quote-stamp' + (watchStale ? ' is-stale' : '')}>
          更新于 {watchClock}
        </div>
      ) : null}
      {watchLoading ? (
        <div className="trade-watch-state">
          <Skeleton active title={false} paragraph={{ rows: 6 }} />
        </div>
      ) : watchlist.length ? (
        <div className="trade-watch-list">
          {sortedWatch.map((row) => (
            <div
              key={row.item.id}
              className={'trade-watch-row' + (row.isActive ? ' on' : '')}
              title={`${row.security.name} ${row.security.code}`}
            >
              <button type="button" className="trade-watch-pick" onClick={() => pickWatch(row.item)}>
                <span className="trade-watch-name">
                  <strong>{row.security.name}</strong>
                  <small>
                    {row.security.code}
                    {row.security.market === 'HK' ? ' · 港股' : ''}
                  </small>
                </span>
                <span className="trade-watch-quote">
                  <strong>{row.price == null ? '—' : row.price.toFixed(2)}</strong>
                  <small className={pnlClass(row.change)}>{signedPct(row.change, 2)}</small>
                </span>
              </button>
              {!isGuest ? (
                <button
                  type="button"
                  className="trade-watch-remove"
                  aria-label={`移出自选 ${row.security.name}`}
                  title="移出自选"
                  onClick={() => removeWatch(row.item)}
                >
                  ×
                </button>
              ) : null}
            </div>
          ))}
        </div>
      ) : (
        <div className="trade-watch-empty">
          <span>自选里还没有股票</span>
          {!isGuest ? (
            <Button size="small" onClick={() => navigate('/me?tab=watchlist')}>
              去加自选
            </Button>
          ) : null}
        </div>
      )}
    </aside>
  )

  const chartTitle = active ? (
    <div className="trade-chart-head">
      <strong>{headName}</strong>
      <span className="trade-chart-code">
        {active.code}
        {active.market === 'HK' ? ' · 港股' : ' · A股'}
      </span>
      {headPrice != null ? (
        <span className={'trade-chart-price ' + pnlClass(headChange)}>
          {headPrice.toFixed(2)}
          <small>{signedPct(headChange, 2)}</small>
        </span>
      ) : null}
      {quoteClock(quote?.as_of) ? (
        <span className={'trade-chart-updated quote-stamp' + (quoteStale ? ' is-stale' : '')}>
          更新于 {quoteClock(quote?.as_of)}
        </span>
      ) : null}
    </div>
  ) : (
    <strong>K 线</strong>
  )

  const sourceText =
    chartPeriod === 'minute'
      ? minute && minute.points.length
        ? '分时 · 当日'
        : ''
      : kline?.source
        ? `前复权 · ${PERIOD_LABEL[chartPeriod]}`
        : ''

  const chartExtra = sourceText ? (
    <div className="trade-chart-tools">
      <span className="trade-chart-source">{sourceText}</span>
    </div>
  ) : null

  const chartBar = active ? (
    <div className="trade-chart-bar">
      <Segmented
        className="trade-period"
        size="small"
        value={chartPeriod}
        options={[
          { label: '分时', value: 'minute' },
          { label: '日K', value: 'day' },
          { label: '周K', value: 'week' },
          { label: '月K', value: 'month' },
        ]}
        onChange={(value) => changePeriod(value as ChartPeriod)}
      />
      {chartPeriod !== 'minute' && chartCustom ? (
        <button
          type="button"
          className="trade-chart-reset"
          title="复位到默认缩放（也可以双击图表）"
          onClick={() => setResetKey((value) => value + 1)}
        >
          复位
        </button>
      ) : null}
    </div>
  ) : null

  const summaryBar =
    active && quote ? (
      <div className="trade-summary-line" aria-label="标的摘要">
        <span>
          开 <b>{quote.open == null ? '—' : quote.open.toFixed(2)}</b>
        </span>
        <span>
          高 <b>{quote.high == null ? '—' : quote.high.toFixed(2)}</b>
        </span>
        <span>
          低 <b>{quote.low == null ? '—' : quote.low.toFixed(2)}</b>
        </span>
        <span>
          昨收 <b>{quote.prev_close == null ? '—' : quote.prev_close.toFixed(2)}</b>
        </span>
        <span>
          量 <b>{handVolume(quote.volume, active.market)}</b>
        </span>
        <span>
          额 <b>{bigMoney(quote.amount)}</b>
        </span>
        <span>
          换手 <b>{ratioText(quote.turnover_pct)}</b>
        </span>
        <span>
          振幅 <b>{ratioText(quote.amplitude)}</b>
        </span>
        {quote.limit_up != null ? (
          <span>
            涨停 <b className="sim-up">{quote.limit_up.toFixed(2)}</b>
          </span>
        ) : null}
        {quote.limit_down != null ? (
          <span>
            跌停 <b className="sim-down">{quote.limit_down.toFixed(2)}</b>
          </span>
        ) : null}
        {activePosition ? (
          <span className="trade-summary-hold">
            持有 <b>{activePosition.shares.toLocaleString()}</b> 股 · 可卖{' '}
            <b>{activePosition.available.toLocaleString()}</b>
          </span>
        ) : null}
      </div>
    ) : null

  const chartLoading = chartPeriod === 'minute' ? minuteLoading : klineLoading

  const chartBody = (
    <div className="trade-chart-body">
      {!active ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={
            watchlist.length ? (
              '左边选一只自选股，或在右边搜一只'
            ) : (
              <span>
                自选里还没有股票
                <button
                  type="button"
                  className="sim-link"
                  onClick={() => navigate('/me?tab=watchlist')}
                >
                  去加自选
                </button>
              </span>
            )
          }
        />
      ) : chartLoading ? (
        <div className="trade-chart-state">
          <Skeleton active title={false} paragraph={{ rows: 5 }} />
        </div>
      ) : chartPeriod === 'minute' ? (
        minuteError ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="分时加载失败">
            <Button size="small" onClick={() => setMinuteReload((value) => value + 1)}>
              重试
            </Button>
          </Empty>
        ) : minute && minute.points.length ? (
          <MinuteChart data={minute} />
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有这只票的分时数据" />
        )
      ) : klineError ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={`${PERIOD_K[chartPeriod]}加载失败`}
        >
          <Button size="small" onClick={() => setKlineReload((value) => value + 1)}>
            重试
          </Button>
        </Empty>
      ) : bars.length ? (
        <KLineChart
          bars={bars}
          period={chartPeriod}
          range={KLINE_DEFAULT_RANGE[chartPeriod]}
          maOn={maOn}
          onToggleMa={toggleMa}
          resetKey={resetKey}
          onViewChange={setChartCustom}
        />
      ) : (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={`还没有这只票的${PERIOD_K[chartPeriod]}数据`}
        />
      )}
    </div>
  )

  return (
    <div className="sim-page trade-page">
      {showOverview && account.exists ? (
      <div className="sim-cards">
        <Card className="sim-stat-card">
          <div className="sim-stat-label">资金规模</div>
          <div className="sim-stat-main">{yuan(account.total_assets)}</div>
          <div className="sim-stat-facts">
            <span>持仓市值 {compactMoney(account.position_value)}</span>
            <span>可用 {compactMoney(account.available_cash ?? account.cash)}</span>
            <span>仓位 {pct(account.position_ratio)}</span>
          </div>
        </Card>
        <Card className="sim-stat-card">
          <div className="sim-stat-label">累计表现</div>
          <div className={`sim-stat-main ${pnlClass(account.cumulative_pnl)}`}>
            {signedMoney(account.cumulative_pnl)}
          </div>
          <div className="sim-stat-facts">
            <span className={pnlClass(account.cumulative_return_pct)}>
              累计收益率 {signedPct(account.cumulative_return_pct, 2)}
            </span>
            <span>初始资金 {compactMoney(account.initial_cash)}</span>
          </div>
        </Card>
        <Card className="sim-stat-card">
          <div className="sim-stat-label">今日表现</div>
          <div className={`sim-stat-main ${pnlClass(account.day_pnl)}`}>
            {signedMoney(account.day_pnl)}
          </div>
          <div className="sim-stat-facts">
            <span className={pnlClass(account.day_return_pct)}>
              当日收益率 {signedPct(account.day_return_pct, 2)}
            </span>
            <span>今日成交 {account.today_trade_count} 笔</span>
          </div>
        </Card>
        <Card className="sim-stat-card">
          <div className="sim-stat-label">交易统计</div>
          <div className="sim-stat-main">
            {account.trade_count}
            <small>笔</small>
          </div>
          <div className="sim-stat-grid">
            <span>
              持仓 <strong>{account.position_count}</strong> 只
            </span>
            <span>
              样本进度{' '}
              <strong>
                {sample.trades}/{sample.trade_target}
              </strong>{' '}
              笔
            </span>
            <span>
              覆盖股票{' '}
              <strong>
                {sample.stocks}/{sample.stock_target}
              </strong>{' '}
              只
            </span>
            <span>
              今日成交 <strong>{account.today_trade_count}</strong> 笔
            </span>
          </div>
        </Card>
      </div>
      ) : null}

      <div className={'trade-main' + (account.exists ? '' : ' trade-main-solo')}>
        {watchCard}
        <div className="trade-center">
          <Card className="trade-chart-card" title={chartTitle} extra={chartExtra}>
            {chartBar}
            {summaryBar}
            {chartBody}
          </Card>
          {account.exists ? <OrderBookCard quote={quote} loading={Boolean(active) && quote == null} /> : null}
        </div>
        <div className="sim-side trade-side">
          {account.exists ? (
            <>
              {!isGuest ? (
                <TradeOrderPanel
                  account={account}
                  request={orderRequest}
                  quote={quote}
                  onDone={() => void loadAll(true)}
                  onPick={pickInPanel}
                />
              ) : null}
              <Card
                className={'sim-book-card' + (dockOpen ? ' open' : '')}
                title={
                  <div className="sim-book-head">
                    <span className="sim-book-left">
                      <Segmented
                        className="sim-book-tabs"
                        value={leftTab}
                        options={[
                          { label: '持仓', value: 'positions' },
                          { label: '成交', value: 'trades' },
                          { label: '委托', value: 'orders' },
                        ]}
                        onChange={(value) =>
                          setLeftTab(value === 'trades' ? 'trades' : value === 'orders' ? 'orders' : 'positions')
                        }
                      />
                      <span className="sim-book-meta" title={bookMeta}>
                        {bookMeta}
                      </span>
                    </span>
                    <span className="sim-book-acts">
                      {!isGuest ? (
                        <>
                          <button
                            type="button"
                            className="sim-book-act"
                            disabled={!active}
                            title={active ? '记一笔 ' + (active.name || active.code) + ' 的持有' : '先选一只股票'}
                            onClick={() => active && setHoldTarget(active)}
                          >
                            记持有
                          </button>
                          {pendingOrders.length ? (
                            <button
                              type="button"
                              className="sim-book-act sim-danger"
                              onClick={confirmCancelAllOrders}
                            >
                              全部撤单
                            </button>
                          ) : null}
                        </>
                      ) : null}
                      <button
                        type="button"
                        className="sim-book-act sim-book-toggle"
                        aria-expanded={dockOpen}
                        onClick={() => setDockOpen((open) => !open)}
                      >
                        {dockOpen ? '收起 ▴' : '展开 ▾'}
                      </button>
                    </span>
                  </div>
                }
              >
                <div className="sim-book-summary">
                  <span title={'总资产 ' + yuan(account.total_assets)}>
                    总资产 <b>{compactMoney(account.total_assets)}</b>
                  </span>
                  <span title={'持仓市值 ' + yuan(account.position_value)}>
                    持仓市值 <b>{compactMoney(account.position_value)}</b>
                  </span>
                  <span title={'可用资金 ' + yuan(account.available_cash ?? account.cash)}>
                    可用 <b>{compactMoney(account.available_cash ?? account.cash)}</b>
                  </span>
                  {account.frozen_cash > 0 ? (
                    <span title={'挂单冻结 ' + yuan(account.frozen_cash)}>
                      冻结 <b>{compactMoney(account.frozen_cash)}</b>
                    </span>
                  ) : null}
                  <span title={'当日盈亏 ' + yuan(account.day_pnl)}>
                    当日盈亏 <b className={pnlClass(account.day_pnl)}>{signedMoney(account.day_pnl)}</b>
                  </span>
                  <span title={'累计盈亏 ' + yuan(account.cumulative_pnl)}>
                    累计盈亏 <b className={pnlClass(account.cumulative_pnl)}>{signedMoney(account.cumulative_pnl)}</b>
                  </span>
                </div>
                {leftTab === 'positions' ? (
                  account.positions.length ? (
                    <div className="sim-book-list">
                      {account.positions.map((row) => {
                        const target = { market: row.market, code: row.code, name: row.name || row.code }
                        return (
                          <div
                            key={row.market + ':' + row.code}
                            className="sim-book-item"
                            role="button"
                            tabIndex={0}
                            onClick={() => focusRow(target, 'buy')}
                            onKeyDown={activateOnKey(() => focusRow(target, 'buy'))}
                          >
                            <div className="sim-book-row">
                              <span className="sim-book-title">
                                <strong title={row.name}>{row.name || row.code}</strong>
                                <small>
                                  {row.code}
                                  {row.market === 'HK' ? ' · 港股' : ''}
                                </small>
                              </span>
                              <span className="sim-book-qty">
                                持仓 <b>{row.shares.toLocaleString()}</b> · 可卖 <b>{row.available.toLocaleString()}</b>
                              </span>
                            </div>
                            <div className="sim-book-row sim-book-row-mid">
                              <span>
                                成本 <b>{row.avg_cost == null ? '—' : row.avg_cost.toFixed(3)}</b>
                              </span>
                              <span>
                                现价 <b>{row.price == null ? '—' : row.price.toFixed(2)}</b>
                              </span>
                              <span>
                                市值 <b>{compactMoney(row.market_value)}</b>
                              </span>
                            </div>
                            <div className="sim-book-row sim-book-row-bot">
                              <span className="sim-book-pnl">
                                浮动 <b className={pnlClass(row.pnl)}>{signedMoney(row.pnl)}</b>
                                {row.pnl != null && row.pnl_pct != null ? (
                                  <small className={pnlClass(row.pnl_pct)}>{signedPct(row.pnl_pct, 2)}</small>
                                ) : null}
                              </span>
                              <span className="sim-book-pnl">
                                当日 <b className={pnlClass(row.day_pnl)}>{signedMoney(row.day_pnl)}</b>
                              </span>
                              {!isGuest ? (
                                <span className="sim-book-acts">
                                  <button
                                    type="button"
                                    className="my-act primary"
                                    onClick={(event) => {
                                      event.stopPropagation()
                                      openOrder(row, 'buy')
                                    }}
                                  >
                                    买入
                                  </button>
                                  <button
                                    type="button"
                                    className="my-act"
                                    onClick={(event) => {
                                      event.stopPropagation()
                                      openOrder(row, 'sell')
                                    }}
                                  >
                                    卖出
                                  </button>
                                </span>
                              ) : null}
                            </div>
                          </div>
                        )
                      })}
                    </div>
                  ) : (
                    <div className="sim-book-empty">
                      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有模拟持仓，上面选一只开始" />
                    </div>
                  )
                ) : leftTab === 'trades' ? (
                  trades.length ? (
                    <div className="sim-book-list">
                      {trades.map((row) => {
                        const side: 'buy' | 'sell' = row.side === 'sell' || row.side === 'reduce' ? 'sell' : 'buy'
                        const target = { market: row.market, code: row.code, name: row.name || row.code }
                        return (
                          <div
                            key={row.id}
                            className="sim-book-item"
                            role="button"
                            tabIndex={0}
                            onClick={() => focusRow(target, side)}
                            onKeyDown={activateOnKey(() => focusRow(target, side))}
                          >
                            <div className="sim-book-row">
                              <span className="sim-book-title">
                                <strong title={row.name}>{row.name || row.code}</strong>
                                <small>
                                  {row.code}
                                  {row.reason_tag ? ' · ' + row.reason_tag : ''}
                                </small>
                              </span>
                              <span className="sim-book-tags">
                                <small className="sim-book-date">{date(row.trade_date)}</small>
                                <span className={sideClass(row.side)}>{SIDE_TEXT[row.side] ?? row.side}</span>
                                {row.side === 'hold' ? (
                                  <StateTag tone="neutral">已记</StateTag>
                                ) : (
                                  <StateTag tone="ok">已成</StateTag>
                                )}
                              </span>
                            </div>
                            <div className="sim-book-row sim-book-row-bot">
                              <span className="sim-book-nums">
                                {row.price == null ? '—' : row.price.toFixed(2)}
                                {row.shares != null ? ' × ' + row.shares.toLocaleString() : ''}
                                {row.amount != null ? ' = ' + compactMoney(row.amount) : ''}
                                {' · 费用 ' + (row.fee == null ? '—' : row.fee.toFixed(2))}
                              </span>
                              {!isGuest && (row.source || '').startsWith('manual') ? (
                                <span className="sim-book-acts">
                                  <button
                                    type="button"
                                    className="my-act"
                                    onClick={(event) => {
                                      event.stopPropagation()
                                      setEditTrade(row)
                                    }}
                                  >
                                    改
                                  </button>
                                  <button
                                    type="button"
                                    className="my-act sim-danger"
                                    onClick={(event) => {
                                      event.stopPropagation()
                                      confirmDelete(row)
                                    }}
                                  >
                                    删
                                  </button>
                                </span>
                              ) : null}
                            </div>
                          </div>
                        )
                      })}
                    </div>
                  ) : (
                    <div className="sim-book-empty">
                      <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有成交记录" />
                    </div>
                  )
                ) : orders.length ? (
                  <div className="sim-book-list">
                    {orders.map((row) => {
                      const side: 'buy' | 'sell' = row.side === 'sell' ? 'sell' : 'buy'
                      const target = { market: row.market, code: row.code, name: row.name || row.code }
                      return (
                        <div
                          key={row.id}
                          className="sim-book-item"
                          role="button"
                          tabIndex={0}
                          onClick={() => focusRow(target, side)}
                          onKeyDown={activateOnKey(() => focusRow(target, side))}
                        >
                          <div className="sim-book-row">
                            <span className="sim-book-title">
                              <strong title={row.name}>{row.name || row.code}</strong>
                              <small>
                                {row.code}
                                {row.market === 'HK' ? ' · 港股' : ''}
                              </small>
                            </span>
                            <span className="sim-book-tags">
                              <small className="sim-book-date">{dateTime(row.created_at)}</small>
                              <span className={sideClass(row.side)}>{row.side === 'sell' ? '卖出' : '买入'}</span>
                              {row.status === 'pending' ? (
                                <StateTag tone="warn">挂单中</StateTag>
                              ) : row.status === 'filled' ? (
                                <StateTag tone="ok">已成</StateTag>
                              ) : row.status === 'cancelled' ? (
                                <StateTag tone="neutral">已撤</StateTag>
                              ) : (
                                <StateTag tone="neutral">已过期</StateTag>
                              )}
                            </span>
                          </div>
                          <div className="sim-book-row sim-book-row-bot">
                            <span className="sim-book-nums">
                              委托 {row.price.toFixed(2)} × {row.shares.toLocaleString()}
                              {row.filled_price != null ? ' · 成交 ' + row.filled_price.toFixed(2) : ''}
                            </span>
                            {!isGuest && row.status === 'pending' ? (
                              <span className="sim-book-acts">
                                <button
                                  type="button"
                                  className="my-act"
                                  onClick={(event) => {
                                    event.stopPropagation()
                                    setEditOrder(row)
                                  }}
                                >
                                  改
                                </button>
                                <button
                                  type="button"
                                  className="my-act sim-danger"
                                  onClick={(event) => {
                                    event.stopPropagation()
                                    confirmCancelOrder(row)
                                  }}
                                >
                                  撤
                                </button>
                              </span>
                            ) : null}
                          </div>
                        </div>
                      )
                    })}
                  </div>
                ) : (
                  <div className="sim-book-empty">
                    <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有委托记录" />
                  </div>
                )}
              </Card>
            </>
          ) : (
            setupCard
          )}
        </div>
      </div>

      {showOverview && account.exists ? (
        <Collapse
          className="sim-summary"
          expandIconPlacement="end"
          items={[{ key: 'summary', label: summaryLabel, children: summaryBody }]}
        />
      ) : null}

      <RecordTradeModal
        open={Boolean(holdTarget)}
        account="sim"
        market={holdTarget?.market}
        code={holdTarget?.code}
        name={holdTarget?.name}
        initialSide="hold"
        onClose={() => setHoldTarget(null)}
        onSaved={() => void loadAll(true)}
      />
      <EditOrderModal
        order={editOrder}
        onClose={() => setEditOrder(null)}
        onSaved={() => void loadAll(true)}
      />
      <RecordTradeModal
        open={Boolean(editTrade)}
        account="sim"
        trade={editTrade}
        onClose={() => setEditTrade(null)}
        onSaved={() => void loadAll(true)}
      />
    </div>
  )
}
