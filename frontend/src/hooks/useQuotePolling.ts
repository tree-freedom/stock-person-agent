import { useCallback, useEffect, useRef, useState } from 'react'

/**
 * 行情轮询（个股页 10 秒 / 自选列表 30 秒共用）：
 * - 进入或换标的（resetKey 变化）立即拉一次并清掉上一只的旧值，切票不串价；
 * - 轮询 tick 遇到 document.hidden 直接跳过；后台停止，回到前台立刻补拉一次；
 * - 响应里的 market_open === false（午休 / 收盘 / 周末）就停掉定时器，只拉过这一次；
 * - 失败静默保留上一份数据，只把 stale 置真（页面把「更新于」灰显），不弹错；
 * - 同一时刻只允许一个请求在飞；卸载 / 换标的后的旧响应作废。
 */
export interface QuotePollingOptions<T> {
  /** 轮询间隔（毫秒）：个股页 10 秒、自选列表 30 秒 */
  intervalMs: number
  /** false 时不请求（例如个股详情还没拿到 market / code） */
  enabled?: boolean
  /** 换标的 / 换来源时变化：清空旧数据并立即重拉 */
  resetKey?: string | number
  /** 手动刷新计数：变化时立即重拉，保留旧值 */
  refreshKey?: string | number
  /** 从响应里读交易时段标记；默认读顶层的 market_open */
  getMarketOpen?: (data: T) => boolean | undefined
  /** 仅首次加载失败时回调一次（之后轮询失败静默） */
  onInitialError?: (error: unknown) => void
}

export interface QuotePollingResult<T> {
  data: T | null
  /** 首次请求是否已有结果（成功或失败）；用来收掉首次骨架 */
  settled: boolean
  /** 最近一次成功响应里的交易时段；没带该字段时为 null（按盘中处理） */
  marketOpen: boolean | null
  /** 最近一次拉取失败、当前显示的是旧数据 */
  stale: boolean
  /** 立即重拉一次（不清旧值，失败静默）；返回本次请求的 Promise */
  refresh: () => Promise<void>
}

interface Snapshot<T> {
  key: string
  data: T | null
  settled: boolean
  marketOpen: boolean | null
  stale: boolean
}

export function useQuotePolling<T>(
  fetcher: () => Promise<T>,
  options: QuotePollingOptions<T>,
): QuotePollingResult<T> {
  const {
    intervalMs,
    enabled = true,
    resetKey = '',
    refreshKey,
    getMarketOpen,
    onInitialError,
  } = options
  const key = String(resetKey)
  const [snapshot, setSnapshot] = useState<Snapshot<T>>({
    key,
    data: null,
    settled: false,
    marketOpen: null,
    stale: false,
  })

  const fetcherRef = useRef(fetcher)
  fetcherRef.current = fetcher
  const getterRef = useRef(getMarketOpen)
  getterRef.current = getMarketOpen
  const initialErrorRef = useRef(onInitialError)
  initialErrorRef.current = onInitialError
  const enabledRef = useRef(enabled)
  enabledRef.current = enabled
  const keyRef = useRef(key)
  keyRef.current = key

  const seqRef = useRef(0)
  const fetchingSeqRef = useRef<number | null>(null)
  const closedRef = useRef(false)
  const hasDataRef = useRef(false)
  const errorNotifiedRef = useRef(false)

  const run = useCallback(async () => {
    if (!enabledRef.current) return
    const seq = seqRef.current
    const requestKey = keyRef.current
    if (fetchingSeqRef.current === seq) return
    fetchingSeqRef.current = seq
    try {
      const body = await fetcherRef.current()
      if (seq !== seqRef.current || requestKey !== keyRef.current) return
      const rawOpen = getterRef.current
        ? getterRef.current(body)
        : (body as { market_open?: boolean } | null)?.market_open
      const open = typeof rawOpen === 'boolean' ? rawOpen : null
      closedRef.current = open === false
      hasDataRef.current = true
      errorNotifiedRef.current = false
      setSnapshot((prev) => ({
        key: requestKey,
        data: body,
        settled: true,
        marketOpen: open ?? (prev.key === requestKey ? prev.marketOpen : null),
        stale: false,
      }))
    } catch (error) {
      if (seq !== seqRef.current || requestKey !== keyRef.current) return
      if (!hasDataRef.current && !errorNotifiedRef.current) {
        errorNotifiedRef.current = true
        initialErrorRef.current?.(error)
      }
      setSnapshot((prev) =>
        prev.key === requestKey
          ? { ...prev, settled: true, stale: true }
          : { key: requestKey, data: null, settled: true, marketOpen: null, stale: true },
      )
    } finally {
      if (fetchingSeqRef.current === seq) fetchingSeqRef.current = null
    }
  }, [])

  // 进入 / 换标的 / 启用变化：清旧值、立即拉一次，旧代次的响应作废
  useEffect(() => {
    seqRef.current += 1
    const seq = seqRef.current
    fetchingSeqRef.current = null
    closedRef.current = false
    hasDataRef.current = false
    errorNotifiedRef.current = false
    setSnapshot({
      key: keyRef.current,
      data: null,
      settled: false,
      marketOpen: null,
      stale: false,
    })
    if (!enabled) {
      return () => {
        if (seqRef.current === seq) {
          seqRef.current += 1
          fetchingSeqRef.current = null
        }
      }
    }
    void run()
    return () => {
      if (seqRef.current === seq) {
        seqRef.current += 1
        fetchingSeqRef.current = null
      }
    }
  }, [enabled, key, run])

  // 手动刷新（重拉保留旧值；同拍若刚换标的则被单飞挡住）
  const refreshKeyRef = useRef(refreshKey)
  useEffect(() => {
    if (refreshKeyRef.current === refreshKey) return
    refreshKeyRef.current = refreshKey
    if (enabledRef.current) void run()
  }, [refreshKey, run])

  const visible = enabled && snapshot.key === key
  const marketOpen = visible ? snapshot.marketOpen : null

  // 盘中定时轮询；休市（market_open === false）不挂定时器
  useEffect(() => {
    if (!enabled || marketOpen === false) return
    const timer = window.setInterval(() => {
      if (document.hidden || closedRef.current) return
      void run()
    }, intervalMs)
    return () => window.clearInterval(timer)
  }, [enabled, marketOpen, intervalMs, run])

  // 从后台切回前台：补拉一次（休市时也可能借此发现已开盘）
  useEffect(() => {
    if (!enabled) return
    const onVisible = () => {
      if (document.hidden) return
      void run()
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => document.removeEventListener('visibilitychange', onVisible)
  }, [enabled, run])

  return {
    data: visible ? snapshot.data : null,
    settled: visible ? snapshot.settled : false,
    marketOpen,
    stale: visible ? snapshot.stale : false,
    refresh: run,
  }
}
