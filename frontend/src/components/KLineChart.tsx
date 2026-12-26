import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { PointerEvent as ReactPointerEvent } from 'react'
import { signedPct } from '../format'
import { pnlClass } from '../trainingShared'
import type { KlineBar } from '../types'

/**
 * K 线（交易页与个股详情共用）：原生 Canvas 自绘（图表库已放开，见 DESIGN.md §9；当前仍自绘）。
 * 底层是全部历史；默认显示最近 range 根（调用方传 KLINE_DEFAULT_RANGE[period]，即默认缩放比例），
 * 用户缩放后的可见根数按周期存 localStorage（alphadesk.kline.zoom），切股票 / 刷新 / 切周期保持；
 * 蜡烛 + 成交量 + MA5/10/20/60 + 成交量均线 VMA5/10 + 十字光标；滚轮按滚动量连续缩放
 * （鼠标一格约 ±15%，触控板小步不跳档；最少 20 根、最多全部），
 * 横向滚动（触控板横扫 / Shift+滚轮）平移，图例右侧 － / + 按钮缩放，
 * 指针捕获拖拽平移（拖出画布仍跟手）、双击 / 复位按钮回默认缩放并清掉该周期缓存；均线开关点图例切换。
 * 颜色取 .kline-chart 局部变量（指向 :root 色板）。
 */

export type MaKey = 'ma5' | 'ma10' | 'ma20' | 'ma60' | 'vma5' | 'vma10'
export type MaFlags = Record<MaKey, boolean>
export type KlineRangePeriod = 'day' | 'week' | 'month'

/**
 * 时间窗预设：value 是默认显示最近多少根，0 = 上市以来全部。
 * 日K 3个月 / 6个月 / 1年、周K 1年 / 3年 / 5年、月K 5年 / 10年 / 20年，末尾统一「全部」。
 */
export const KLINE_RANGE_OPTIONS: Record<KlineRangePeriod, { label: string; value: number }[]> = {
  day: [
    { label: '3个月', value: 60 },
    { label: '6个月', value: 120 },
    { label: '1年', value: 250 },
    { label: '全部', value: 0 },
  ],
  week: [
    { label: '1年', value: 52 },
    { label: '3年', value: 156 },
    { label: '5年', value: 260 },
    { label: '全部', value: 0 },
  ],
  month: [
    { label: '5年', value: 60 },
    { label: '10年', value: 120 },
    { label: '20年', value: 240 },
    { label: '全部', value: 0 },
  ],
}
/** 各周期默认缩放（默认显示最近多少根）：日K 120（约半年）/ 周K 156（约 3 年）/ 月K 120（约 10 年） */
export const KLINE_DEFAULT_RANGE: Record<KlineRangePeriod, number> = { day: 120, week: 156, month: 120 }

/** 缩放缓存（localStorage）：按周期记可见根数，切股票 / 刷新保持；写不进（隐私模式）不挡交互 */
const ZOOM_CACHE_KEY = 'alphadesk.kline.zoom'
const ZOOM_PERIODS: KlineRangePeriod[] = ['day', 'week', 'month']

function readZoomCache(): Partial<Record<KlineRangePeriod, number>> {
  try {
    const raw = window.localStorage.getItem(ZOOM_CACHE_KEY)
    if (!raw) return {}
    const parsed: unknown = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const out: Partial<Record<KlineRangePeriod, number>> = {}
    for (const period of ZOOM_PERIODS) {
      const value = Number((parsed as Record<string, unknown>)[period])
      if (Number.isFinite(value) && value > 0) out[period] = Math.round(value)
    }
    return out
  } catch {
    return {}
  }
}

function readZoom(period: KlineRangePeriod): number | null {
  return readZoomCache()[period] ?? null
}

function writeZoom(period: KlineRangePeriod, count: number | null): void {
  try {
    const cache = readZoomCache()
    if (count == null) delete cache[period]
    else cache[period] = Math.round(count)
    if (Object.keys(cache).length) window.localStorage.setItem(ZOOM_CACHE_KEY, JSON.stringify(cache))
    else window.localStorage.removeItem(ZOOM_CACHE_KEY)
  } catch {
    // 隐私模式 / 配额满时忽略
  }
}

interface KLineChartProps {
  bars: KlineBar[]
  /** 当前周期：取默认缩放、读写该周期的缩放缓存 */
  period: KlineRangePeriod
  /** 默认显示最近多少根（调用方传 KLINE_DEFAULT_RANGE[period]；0 = 全部历史） */
  range: number
  height?: number
  maOn: MaFlags
  onToggleMa: (key: MaKey) => void
  /** 每次自增都把缩放 / 平移复位到默认并清掉该周期缓存（工具栏「复位」按钮用；双击画布也会复位） */
  resetKey?: number
  /** 是否处在缩放 / 平移后的自定义窗口（工具栏据此显示「复位」） */
  onViewChange?: (custom: boolean) => void
}

interface Geom {
  width: number
  height: number
  plotW: number
  step: number
  start: number
  count: number
  priceTop: number
  priceBottom: number
  volTop: number
  volBottom: number
  hi: number
  lo: number
}

interface HoverPoint {
  idx: number
  y: number | null
  date: string
}

const PAD_L = 8
const PAD_R = 56
const PAD_T = 6
const PAD_B = 22
const VOL_GAP = 12
const PRICE_TICKS = 4
const MIN_VISIBLE = 20
const ZOOM_STEP = 1.15
/** 滚轮每 1px deltaY 的缩放系数（指数）：一格约 ±15%，小步滚动平滑过渡 */
const ZOOM_SENSITIVITY = 0.0018

function movingAverage(values: number[], window: number): (number | null)[] {
  const out: (number | null)[] = new Array(values.length).fill(null)
  if (window <= 0) return out
  let sum = 0
  for (let i = 0; i < values.length; i += 1) {
    sum += values[i]
    if (i >= window) sum -= values[i - window]
    if (i >= window - 1) out[i] = sum / window
  }
  return out
}

function readColor(el: HTMLElement, name: string, fallback: string): string {
  const value = getComputedStyle(el).getPropertyValue(name).trim()
  return value || fallback
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(Math.max(value, min), max)
}

function priceText(value: number): string {
  return value.toFixed(2)
}

/** 带方向的两位小数百分比（悬浮「至今涨幅」用）：固定保留两位，-0 归成 0.00% */
function signedFixedPct(value: number): string {
  const rounded = Number(value.toFixed(2))
  const safe = Object.is(rounded, -0) ? 0 : rounded
  return `${safe > 0 ? '+' : ''}${safe.toFixed(2)}%`
}

function maText(value: number | null | undefined): string {
  return value == null ? '—' : value.toFixed(2)
}

function volumeText(value: number): string {
  if (value >= 1e8) return (value / 1e8).toFixed(1) + ' 亿'
  if (value >= 1e4) return (value / 1e4).toFixed(1) + ' 万'
  return Math.round(value).toLocaleString('zh-CN')
}

function vmaText(value: number | null | undefined): string {
  return value == null ? '—' : volumeText(value)
}

export default function KLineChart({
  bars,
  period,
  range,
  height = 336,
  maOn,
  onToggleMa,
  resetKey = 0,
  onViewChange,
}: KLineChartProps) {
  const rootRef = useRef<HTMLDivElement | null>(null)
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const baseRef = useRef<HTMLCanvasElement | null>(null)
  const geomRef = useRef<Geom | null>(null)
  const colorsRef = useRef<Record<string, string>>({})
  const fontRef = useRef('sans-serif')
  const hoverRef = useRef<HoverPoint | null>(null)
  const [width, setWidth] = useState(0)
  const [hover, setHover] = useState<HoverPoint | null>(null)
  const [zoom, setZoom] = useState<number | null>(() => readZoom(period))
  const [offset, setOffset] = useState(0)
  const [dragging, setDragging] = useState(false)
  const dragRef = useRef<{ startX: number; startOffset: number; step: number } | null>(null)

  const closes = useMemo(() => bars.map((bar) => bar.close), [bars])
  const volumes = useMemo(() => bars.map((bar) => bar.volume), [bars])
  const ma = useMemo(
    () => ({
      ma5: movingAverage(closes, 5),
      ma10: movingAverage(closes, 10),
      ma20: movingAverage(closes, 20),
      ma60: movingAverage(closes, 60),
      vma5: movingAverage(volumes, 5),
      vma10: movingAverage(volumes, 10),
    }),
    [closes, volumes],
  )

  const total = bars.length
  const baseCount =
    range > 0 ? Math.max(1, Math.min(range, Math.max(total, 1))) : Math.max(total, 1)
  const minCount = Math.min(MIN_VISIBLE, Math.max(total, 1))
  const count = clamp(zoom ?? baseCount, minCount, Math.max(total, 1))
  const maxOffset = Math.max(0, total - count)
  const safeOffset = clamp(offset, 0, maxOffset)
  const start = Math.max(0, total - count - safeOffset)
  const visible = useMemo(() => bars.slice(start, start + count), [bars, start, count])
  const viewRef = useRef({ total, count, offset: safeOffset, start })
  viewRef.current = { total, count, offset: safeOffset, start }
  const custom = count !== baseCount || safeOffset > 0

  useEffect(() => {
    const el = rootRef.current
    if (!el) return
    const sync = () => {
      const next = Math.floor(el.getBoundingClientRect().width)
      setWidth((prev) => (prev === next ? prev : next))
    }
    sync()
    const observer = new ResizeObserver(sync)
    observer.observe(el)
    return () => observer.disconnect()
  }, [])

  // 换股票 / 换周期 / 换默认根数：位置回到最新一根，缩放读该周期缓存（没有就用默认根数）
  useEffect(() => {
    setZoom(readZoom(period))
    setOffset(0)
  }, [bars, range, period])

  // 工具栏「复位」：回到默认缩放并清掉该周期缓存（resetKey 初值不算一次复位）
  const resetSeenRef = useRef(resetKey)
  useEffect(() => {
    if (resetSeenRef.current === resetKey) return
    resetSeenRef.current = resetKey
    writeZoom(period, null)
    setZoom(null)
    setOffset(0)
  }, [resetKey, period])

  useEffect(() => {
    hoverRef.current = null
    setHover(null)
  }, [bars, range, start, count])

  useEffect(() => {
    onViewChange?.(custom)
  }, [custom, onViewChange])

  useEffect(() => {
    const stopDrag = () => {
      if (!dragRef.current) return
      dragRef.current = null
      setDragging(false)
    }
    window.addEventListener('mouseup', stopDrag)
    return () => window.removeEventListener('mouseup', stopDrag)
  }, [])

  // 滚轮：竖向按滚动量连续缩放（鼠标一格约 ±15%，触控板小步平滑），以鼠标所在位置为锚；
  // 横向（触控板横扫 / Shift+滚轮）平移。整个图表区（含图例）都能滚，最少 20 根、最多全部。
  useEffect(() => {
    const root = rootRef.current
    const canvas = canvasRef.current
    if (!root || !canvas) return
    let panAcc = 0
    const onWheel = (event: WheelEvent) => {
      const geom = geomRef.current
      const view = viewRef.current
      if (!geom || view.total <= 0) return
      event.preventDefault()
      // Firefox 的滚轮按行（deltaMode=1）或按页（deltaMode=2）给，先折算成像素再算缩放量
      const unit = event.deltaMode === 1 ? 33 : event.deltaMode === 2 ? Math.max(1, geom.height) : 1
      const dx = event.deltaX * unit
      const dy = event.deltaY * unit
      if (Math.abs(dx) > Math.abs(dy)) {
        panAcc += -dx / Math.max(4, geom.step)
        const whole = Math.trunc(panAcc)
        if (whole === 0) return
        panAcc -= whole
        const nextOffset = clamp(view.offset + whole, 0, Math.max(0, view.total - view.count))
        if (nextOffset !== view.offset) setOffset(nextOffset)
        return
      }
      const rect = canvas.getBoundingClientRect()
      const ratio = clamp((event.clientX - rect.left - PAD_L) / geom.plotW, 0, 1)
      // dy < 0（滚轮向上 / 双指上推）放大：可见根数变少；dy > 0 缩小：可见根数变多
      const factor = clamp(Math.exp(dy * ZOOM_SENSITIVITY), 1 / ZOOM_STEP, ZOOM_STEP)
      const minVisible = Math.min(MIN_VISIBLE, view.total)
      const nextCount = clamp(Math.round(view.count * factor), minVisible, view.total)
      if (nextCount === view.count) return
      const anchor = view.start + ratio * view.count
      const nextStart = clamp(Math.round(anchor - ratio * nextCount), 0, view.total - nextCount)
      setZoom(nextCount)
      setOffset(view.total - nextCount - nextStart)
      writeZoom(period, nextCount)
    }
    root.addEventListener('wheel', onWheel, { passive: false })
    return () => root.removeEventListener('wheel', onWheel)
  }, [period])

  const paintOverlay = useCallback(() => {
    const canvas = canvasRef.current
    const base = baseRef.current
    const geom = geomRef.current
    const colors = colorsRef.current
    if (!canvas || !base || !geom) return
    const ctx = canvas.getContext('2d')
    if (!ctx) return
    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, geom.width, geom.height)
    ctx.drawImage(base, 0, 0, geom.width, geom.height)
    const point = hoverRef.current
    if (!point) return
    const local = point.idx - geom.start
    if (local < 0 || local >= geom.count) return
    const cx = PAD_L + (local + 0.5) * geom.step
    const font = fontRef.current

    ctx.save()
    ctx.strokeStyle = colors.cross
    ctx.lineWidth = 1
    ctx.setLineDash([3, 3])
    ctx.beginPath()
    ctx.moveTo(Math.round(cx) + 0.5, geom.priceTop)
    ctx.lineTo(Math.round(cx) + 0.5, geom.volBottom)
    ctx.stroke()
    if (point.y != null) {
      ctx.beginPath()
      ctx.moveTo(PAD_L, Math.round(point.y) + 0.5)
      ctx.lineTo(PAD_L + geom.plotW, Math.round(point.y) + 0.5)
      ctx.stroke()
    }
    ctx.restore()

    ctx.font = `11px ${font}`
    ctx.textBaseline = 'middle'
    ctx.textAlign = 'center'

    // 底部日期刻度：黑底白字的小标签
    const dateText = point.date
    const dateW = Math.max(64, ctx.measureText(dateText).width + 10)
    const dateX = Math.min(Math.max(cx, PAD_L + dateW / 2), PAD_L + geom.plotW - dateW / 2)
    const dateY = geom.height - 10
    ctx.fillStyle = colors.ink
    ctx.fillRect(dateX - dateW / 2, dateY - 8, dateW, 16)
    ctx.fillStyle = colors.surface
    ctx.fillText(dateText, dateX, dateY)

    // 右侧价格刻度
    if (point.y != null) {
      const ratio = (point.y - geom.priceTop) / (geom.priceBottom - geom.priceTop)
      const price = geom.hi - ratio * (geom.hi - geom.lo)
      const label = priceText(price)
      const priceW = 50
      const labelY = Math.min(Math.max(point.y, geom.priceTop + 8), geom.priceBottom - 8)
      ctx.fillStyle = colors.ink
      ctx.fillRect(geom.width - priceW - 2, labelY - 8, priceW, 16)
      ctx.fillStyle = colors.surface
      ctx.textAlign = 'right'
      ctx.fillText(label, geom.width - 7, labelY)
    }
  }, [])

  useEffect(() => {
    const canvas = canvasRef.current
    const root = rootRef.current
    if (!canvas || !root || width <= 0) return
    const dpr = Math.min(window.devicePixelRatio || 1, 2)
    const pxW = Math.round(width * dpr)
    const pxH = Math.round(height * dpr)
    if (canvas.width !== pxW || canvas.height !== pxH) {
      canvas.width = pxW
      canvas.height = pxH
    }
    if (!baseRef.current) baseRef.current = document.createElement('canvas')
    const base = baseRef.current
    if (base.width !== pxW || base.height !== pxH) {
      base.width = pxW
      base.height = pxH
    }
    const ctx = base.getContext('2d')
    if (!ctx) return
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
    ctx.clearRect(0, 0, width, height)
    geomRef.current = null

    if (!visible.length) {
      const main = canvas.getContext('2d')
      if (main) {
        main.setTransform(dpr, 0, 0, dpr, 0, 0)
        main.clearRect(0, 0, width, height)
      }
      return
    }

    const colors = {
      up: readColor(root, '--k-up', '#c23b31'),
      down: readColor(root, '--k-down', '#0b6b50'),
      grid: readColor(root, '--k-grid', '#eef1ee'),
      axis: readColor(root, '--k-axis', '#62726a'),
      ma5: readColor(root, '--k-ma5', '#9d5c09'),
      ma10: readColor(root, '--k-ma10', '#326a9f'),
      ma20: readColor(root, '--k-ma20', '#62726a'),
      ma60: readColor(root, '--k-ma60', '#16231d'),
      cross: readColor(root, '--k-cross', '#8a948e'),
      ink: readColor(root, '--k-ink', '#16231d'),
      surface: readColor(root, '--k-surface', '#ffffff'),
    }
    colorsRef.current = colors
    const font = getComputedStyle(root).fontFamily || 'sans-serif'
    fontRef.current = font
    ctx.font = `11px ${font}`

    const plotW = Math.max(10, width - PAD_L - PAD_R)
    const bodyH = height - PAD_T - PAD_B
    const volH = Math.max(40, Math.round(bodyH * 0.2))
    const priceH = bodyH - volH - VOL_GAP
    const priceTop = PAD_T
    const priceBottom = priceTop + priceH
    const volTop = priceBottom + VOL_GAP
    const volBottom = volTop + volH

    const priceSeries: (number | null)[][] = []
    if (maOn.ma5) priceSeries.push(ma.ma5)
    if (maOn.ma10) priceSeries.push(ma.ma10)
    if (maOn.ma20) priceSeries.push(ma.ma20)
    if (maOn.ma60) priceSeries.push(ma.ma60)

    let hi = -Infinity
    let lo = Infinity
    for (const bar of visible) {
      hi = Math.max(hi, bar.high)
      lo = Math.min(lo, bar.low)
    }
    for (const series of priceSeries) {
      for (let i = start; i < start + visible.length; i += 1) {
        const value = series[i]
        if (value != null) {
          hi = Math.max(hi, value)
          lo = Math.min(lo, value)
        }
      }
    }
    if (!Number.isFinite(hi) || !Number.isFinite(lo)) return
    if (hi === lo) {
      const span = Math.abs(hi) > 0 ? Math.abs(hi) * 0.01 : 1
      hi += span
      lo -= span
    }
    const margin = (hi - lo) * 0.06
    hi += margin
    lo -= margin
    const yPrice = (price: number) => priceTop + ((hi - price) / (hi - lo)) * priceH
    const step = plotW / visible.length
    const bodyW = Math.max(1, Math.min(11, step * 0.66))
    const xCenter = (index: number) => PAD_L + (index + 0.5) * step

    geomRef.current = {
      width,
      height,
      plotW,
      step,
      start,
      count: visible.length,
      priceTop,
      priceBottom,
      volTop,
      volBottom,
      hi,
      lo,
    }

    // 网格与右侧价格刻度
    ctx.textBaseline = 'middle'
    for (let t = 0; t <= PRICE_TICKS; t += 1) {
      const price = hi - ((hi - lo) * t) / PRICE_TICKS
      const yy = yPrice(price)
      ctx.strokeStyle = colors.grid
      ctx.lineWidth = 1
      ctx.beginPath()
      ctx.moveTo(PAD_L, Math.round(yy) + 0.5)
      ctx.lineTo(PAD_L + plotW, Math.round(yy) + 0.5)
      ctx.stroke()
      ctx.fillStyle = colors.axis
      ctx.textAlign = 'right'
      ctx.fillText(priceText(price), width - 6, yy)
    }

    const drawSeries = (
      series: (number | null)[],
      color: string,
      yOf: (value: number) => number,
      lineWidth = 1.2,
    ) => {
      ctx.strokeStyle = color
      ctx.lineWidth = lineWidth
      ctx.beginPath()
      let drawing = false
      for (let i = 0; i < visible.length; i += 1) {
        const value = series[start + i]
        if (value == null) {
          drawing = false
          continue
        }
        const px = xCenter(i)
        const py = yOf(value)
        if (drawing) ctx.lineTo(px, py)
        else {
          ctx.moveTo(px, py)
          drawing = true
        }
      }
      ctx.stroke()
    }

    // 成交量（含成交量均线 VMA5/10）
    const volSeries: { series: (number | null)[]; color: string }[] = []
    if (maOn.vma5) volSeries.push({ series: ma.vma5, color: colors.ma5 })
    if (maOn.vma10) volSeries.push({ series: ma.vma10, color: colors.ma10 })
    let maxVol = 0
    for (const bar of visible) maxVol = Math.max(maxVol, bar.volume)
    for (const item of volSeries) {
      for (let i = start; i < start + visible.length; i += 1) {
        const value = item.series[i]
        if (value != null) maxVol = Math.max(maxVol, value)
      }
    }
    if (maxVol > 0) {
      ctx.fillStyle = colors.axis
      ctx.textAlign = 'right'
      ctx.textBaseline = 'top'
      ctx.fillText('量 ' + volumeText(maxVol), width - 6, volTop)
      ctx.save()
      ctx.globalAlpha = 0.55
      visible.forEach((bar, i) => {
        const h = Math.max(1, (bar.volume / maxVol) * volH)
        ctx.fillStyle = bar.close >= bar.open ? colors.up : colors.down
        ctx.fillRect(xCenter(i) - bodyW / 2, volBottom - h, bodyW, h)
      })
      ctx.restore()
      for (const item of volSeries) {
        drawSeries(
          item.series,
          item.color,
          (value) => volBottom - (value / maxVol) * volH,
          1,
        )
      }
    }

    // 蜡烛
    visible.forEach((bar, i) => {
      const cx = Math.round(xCenter(i)) + 0.5
      const color = bar.close >= bar.open ? colors.up : colors.down
      ctx.strokeStyle = color
      ctx.fillStyle = color
      ctx.lineWidth = 1
      ctx.beginPath()
      ctx.moveTo(cx, yPrice(bar.high))
      ctx.lineTo(cx, yPrice(bar.low))
      ctx.stroke()
      const yOpen = yPrice(bar.open)
      const yClose = yPrice(bar.close)
      const top = Math.min(yOpen, yClose)
      const h = Math.max(1, Math.abs(yClose - yOpen))
      ctx.fillRect(xCenter(i) - bodyW / 2, top, bodyW, h)
    })

    // 均线
    if (maOn.ma5) drawSeries(ma.ma5, colors.ma5, yPrice)
    if (maOn.ma10) drawSeries(ma.ma10, colors.ma10, yPrice)
    if (maOn.ma20) drawSeries(ma.ma20, colors.ma20, yPrice)
    if (maOn.ma60) drawSeries(ma.ma60, colors.ma60, yPrice)

    // 底部日期刻度
    const n = visible.length
    const ticks = Array.from(
      new Set([0, Math.round((n - 1) / 3), Math.round(((n - 1) * 2) / 3), n - 1]),
    )
    ctx.fillStyle = colors.axis
    ctx.textBaseline = 'top'
    ctx.font = `11px ${font}`
    ticks.forEach((idx) => {
      const text = visible[idx].date
      if (idx === 0) {
        ctx.textAlign = 'left'
        ctx.fillText(text, PAD_L, height - 17)
      } else if (idx === n - 1) {
        ctx.textAlign = 'right'
        ctx.fillText(text, PAD_L + plotW, height - 17)
      } else {
        ctx.textAlign = 'center'
        ctx.fillText(text, xCenter(idx), height - 17)
      }
    })

    paintOverlay()
  }, [bars, height, ma, maOn, paintOverlay, start, visible, width])

  const resetView = useCallback(() => {
    writeZoom(period, null)
    setZoom(null)
    setOffset(0)
  }, [period])

  // 图例右侧 − / + 按钮：一步 ±15%，以当前窗口最右一根为锚（往左扩展 / 向右收拢）
  const zoomByStep = useCallback((direction: 1 | -1) => {
    const view = viewRef.current
    if (view.total <= 0) return
    const factor = direction > 0 ? 1 / ZOOM_STEP : ZOOM_STEP
    const minVisible = Math.min(MIN_VISIBLE, view.total)
    const nextCount = clamp(Math.round(view.count * factor), minVisible, view.total)
    if (nextCount === view.count) return
    const anchor = view.start + view.count
    const nextStart = clamp(Math.round(anchor - nextCount), 0, view.total - nextCount)
    setZoom(nextCount)
    setOffset(view.total - nextCount - nextStart)
    writeZoom(period, nextCount)
  }, [period])
  const canZoomIn = count > minCount
  const canZoomOut = count < total

  const handlePointerDown = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    if (event.button !== 0) return
    const geom = geomRef.current
    const view = viewRef.current
    if (!geom || view.total <= 0) return
    try {
      event.currentTarget.setPointerCapture(event.pointerId)
    } catch {
      // 指针捕获不可用时退化为画布内拖拽（window 的 mouseup 仍会收尾）
    }
    dragRef.current = { startX: event.clientX, startOffset: view.offset, step: geom.step }
    setDragging(true)
    if (hoverRef.current) {
      hoverRef.current = null
      setHover(null)
      paintOverlay()
    }
  }

  const handlePointerMove = (event: ReactPointerEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current
    const geom = geomRef.current
    if (!canvas || !geom) return
    const drag = dragRef.current
    if (drag) {
      const view = viewRef.current
      const dx = event.clientX - drag.startX
      const nextOffset = clamp(
        drag.startOffset + Math.round(dx / drag.step),
        0,
        Math.max(0, view.total - view.count),
      )
      if (nextOffset !== view.offset) setOffset(nextOffset)
      return
    }
    const rect = canvas.getBoundingClientRect()
    const px = event.clientX - rect.left
    const py = event.clientY - rect.top
    const local = Math.floor((px - PAD_L) / geom.step)
    if (local < 0 || local >= geom.count || px > PAD_L + geom.plotW + 4) {
      handleLeave()
      return
    }
    const idx = geom.start + local
    const next: HoverPoint = {
      idx,
      y: py >= geom.priceTop && py <= geom.priceBottom ? py : null,
      date: bars[idx]?.date ?? '',
    }
    const prev = hoverRef.current
    if (prev && prev.idx === next.idx && prev.y === next.y) return
    hoverRef.current = next
    setHover(next)
    paintOverlay()
  }

  const handlePointerUp = () => {
    if (!dragRef.current) return
    dragRef.current = null
    setDragging(false)
  }

  const handleLeave = () => {
    if (dragRef.current) return
    if (!hoverRef.current) return
    hoverRef.current = null
    setHover(null)
    paintOverlay()
  }

  const legendIdx =
    hover && hover.idx >= 0 && hover.idx < bars.length ? hover.idx : start + visible.length - 1
  const legendBar = legendIdx >= 0 ? bars[legendIdx] : null
  const prevClose = legendIdx > 0 ? bars[legendIdx - 1].close : null
  const legendChange =
    legendBar && prevClose != null && prevClose > 0
      ? ((legendBar.close - prevClose) / prevClose) * 100
      : null
  const currentClose = bars.length ? bars[bars.length - 1].close : null
  const gainSince =
    hover && legendBar && legendBar.close > 0 && currentClose != null
      ? ((currentClose - legendBar.close) / legendBar.close) * 100
      : null

  return (
    <div className="kline-chart" ref={rootRef}>
      <div className="kline-legend">
        <div className="kline-legend-row">
          {legendBar ? (
            <>
              <span className="kline-legend-date">{legendBar.date}</span>
              <span>
                开 <b>{priceText(legendBar.open)}</b>
              </span>
              <span>
                高 <b>{priceText(legendBar.high)}</b>
              </span>
              <span>
                低 <b>{priceText(legendBar.low)}</b>
              </span>
              <span>
                收 <b className={pnlClass(legendChange)}>{priceText(legendBar.close)}</b>
              </span>
              <span className={pnlClass(legendChange)}>{signedPct(legendChange, 2)}</span>
              {gainSince != null ? (
                <span className="kline-legend-vs">
                  至今涨幅 <b className={pnlClass(gainSince)}>{signedFixedPct(gainSince)}</b>
                </span>
              ) : null}
              <span className="kline-zoom-ctl">
                <button
                  type="button"
                  className="kline-zoom-btn"
                  aria-label="缩小 K 线（显示更多根）"
                  title="缩小（显示更多根）"
                  disabled={!canZoomOut}
                  onClick={() => zoomByStep(-1)}
                >
                  −
                </button>
                <button
                  type="button"
                  className="kline-zoom-btn"
                  aria-label="放大 K 线（显示更少根）"
                  title="放大（显示更少根）"
                  disabled={!canZoomIn}
                  onClick={() => zoomByStep(1)}
                >
                  +
                </button>
              </span>
            </>
          ) : null}
        </div>
        <div className="kline-legend-row kline-legend-ma-row">
          {legendBar ? (
            <>
              <button
                type="button"
                className={'kline-ma kline-ma5 kline-ma-btn' + (maOn.ma5 ? '' : ' off')}
                aria-pressed={maOn.ma5}
                title="点击显示 / 隐藏 MA5"
                onClick={() => onToggleMa('ma5')}
              >
                MA5 <b>{maOn.ma5 ? maText(ma.ma5[legendIdx]) : '—'}</b>
              </button>
              <button
                type="button"
                className={'kline-ma kline-ma10 kline-ma-btn' + (maOn.ma10 ? '' : ' off')}
                aria-pressed={maOn.ma10}
                title="点击显示 / 隐藏 MA10"
                onClick={() => onToggleMa('ma10')}
              >
                MA10 <b>{maOn.ma10 ? maText(ma.ma10[legendIdx]) : '—'}</b>
              </button>
              <button
                type="button"
                className={'kline-ma kline-ma20 kline-ma-btn' + (maOn.ma20 ? '' : ' off')}
                aria-pressed={maOn.ma20}
                title="点击显示 / 隐藏 MA20"
                onClick={() => onToggleMa('ma20')}
              >
                MA20 <b>{maOn.ma20 ? maText(ma.ma20[legendIdx]) : '—'}</b>
              </button>
              <button
                type="button"
                className={'kline-ma kline-ma60 kline-ma-btn' + (maOn.ma60 ? '' : ' off')}
                aria-pressed={maOn.ma60}
                title="点击显示 / 隐藏 MA60"
                onClick={() => onToggleMa('ma60')}
              >
                MA60 <b>{maOn.ma60 ? maText(ma.ma60[legendIdx]) : '—'}</b>
              </button>
              <span className="kline-ma-sep" aria-hidden="true" />
              <button
                type="button"
                className={'kline-ma kline-vma5 kline-ma-btn' + (maOn.vma5 ? '' : ' off')}
                aria-pressed={maOn.vma5}
                title="点击显示 / 隐藏成交量均线 VMA5"
                onClick={() => onToggleMa('vma5')}
              >
                VMA5 <b>{maOn.vma5 ? vmaText(ma.vma5[legendIdx]) : '—'}</b>
              </button>
              <button
                type="button"
                className={'kline-ma kline-vma10 kline-ma-btn' + (maOn.vma10 ? '' : ' off')}
                aria-pressed={maOn.vma10}
                title="点击显示 / 隐藏成交量均线 VMA10"
                onClick={() => onToggleMa('vma10')}
              >
                VMA10 <b>{maOn.vma10 ? vmaText(ma.vma10[legendIdx]) : '—'}</b>
              </button>
            </>
          ) : null}
        </div>
      </div>
      <canvas
        ref={canvasRef}
        className={'kline-canvas' + (dragging ? ' dragging' : '')}
        style={{ height }}
        role="img"
        aria-label="K线图"
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={handlePointerUp}
        onPointerCancel={handlePointerUp}
        onPointerLeave={handleLeave}
        onDoubleClick={resetView}
      />
    </div>
  )
}
