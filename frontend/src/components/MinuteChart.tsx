import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import type { MouseEvent } from 'react'
import { signedPct } from '../format'
import { pnlClass } from '../trainingShared'
import type { MinuteData, MinutePoint } from '../types'

/**
 * 交易页分时：原生 Canvas 自绘。
 * 价格线 + 均价线 + 昨收虚线 + 分钟成交量 + 十字光标；按交易时段固定槽位排布（A 股 242 槽、港股 332 槽）。
 * 颜色取 .minute-chart 局部变量（指向 :root 色板）。
 */

interface MinuteChartProps {
  data: MinuteData
  height?: number
}

interface Geom {
  width: number
  height: number
  plotW: number
  step: number
  slots: number
  priceTop: number
  priceBottom: number
  volTop: number
  volBottom: number
  hi: number
  lo: number
}

interface HoverPoint {
  index: number
  slot: number
  y: number | null
  time: string
}

const PAD_L = 8
const PAD_R = 56
const PAD_T = 6
const PAD_B = 22
const VOL_GAP = 12

function readColor(el: HTMLElement, name: string, fallback: string): string {
  const value = getComputedStyle(el).getPropertyValue(name).trim()
  return value || fallback
}

function priceText(value: number): string {
  return value.toFixed(2)
}

function volumeText(value: number): string {
  if (value >= 1e8) return (value / 1e8).toFixed(1) + ' 亿'
  if (value >= 1e4) return (value / 1e4).toFixed(1) + ' 万'
  return Math.round(value).toLocaleString('zh-CN')
}

/** 交易时间 → 槽位（0 起）：A 股 09:30–11:30 共 121 槽 + 13:00–15:00 共 121 槽；港股 09:30–12:00 + 13:00–16:00。 */
function minuteSlot(time: string, market: string): number | null {
  const match = /^(\d{2}):?(\d{2})$/.exec(time.trim())
  if (!match) return null
  const minutes = Number(match[1]) * 60 + Number(match[2])
  if (market === 'HK') {
    if (minutes >= 570 && minutes <= 720) return minutes - 570
    if (minutes >= 780 && minutes <= 960) return 151 + (minutes - 780)
    return null
  }
  if (minutes >= 570 && minutes <= 690) return minutes - 570
  if (minutes >= 780 && minutes <= 900) return 121 + (minutes - 780)
  return null
}

function sessionSlots(market: string): number {
  return market === 'HK' ? 332 : 242
}

function sessionBoundary(market: string): number {
  return market === 'HK' ? 151 : 121
}

export default function MinuteChart({ data, height = 336 }: MinuteChartProps) {
  const rootRef = useRef<HTMLDivElement | null>(null)
  const canvasRef = useRef<HTMLCanvasElement | null>(null)
  const baseRef = useRef<HTMLCanvasElement | null>(null)
  const geomRef = useRef<Geom | null>(null)
  const colorsRef = useRef<Record<string, string>>({})
  const fontRef = useRef('sans-serif')
  const hoverRef = useRef<HoverPoint | null>(null)
  const itemsRef = useRef<{ slot: number; point: MinutePoint }[]>([])
  const [width, setWidth] = useState(0)
  const [hover, setHover] = useState<HoverPoint | null>(null)

  const points = data.points
  const items = useMemo(() => {
    const list: { slot: number; point: MinutePoint }[] = []
    for (const point of points) {
      const slot = minuteSlot(point.time, data.market)
      if (slot != null) list.push({ slot, point })
    }
    return list
  }, [points, data.market])
  itemsRef.current = items

  const totalVolume = useMemo(() => {
    let total = 0
    for (const item of items) total += item.point.volume
    return total
  }, [items])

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

  useEffect(() => {
    hoverRef.current = null
    setHover(null)
  }, [items])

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
    const cx = PAD_L + (point.slot / (geom.slots - 1)) * geom.plotW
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

    const timeW = Math.max(44, ctx.measureText(point.time).width + 10)
    const timeX = Math.min(Math.max(cx, PAD_L + timeW / 2), PAD_L + geom.plotW - timeW / 2)
    const timeY = geom.height - 10
    ctx.fillStyle = colors.ink
    ctx.fillRect(timeX - timeW / 2, timeY - 8, timeW, 16)
    ctx.fillStyle = colors.surface
    ctx.fillText(point.time, timeX, timeY)

    if (point.y != null) {
      const ratio = (point.y - geom.priceTop) / (geom.priceBottom - geom.priceTop)
      const price = geom.hi - ratio * (geom.hi - geom.lo)
      const priceW = 50
      const labelY = Math.min(Math.max(point.y, geom.priceTop + 8), geom.priceBottom - 8)
      ctx.fillStyle = colors.ink
      ctx.fillRect(geom.width - priceW - 2, labelY - 8, priceW, 16)
      ctx.fillStyle = colors.surface
      ctx.textAlign = 'right'
      ctx.fillText(priceText(price), geom.width - 7, labelY)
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

    if (!items.length) {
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
      cross: readColor(root, '--k-cross', '#8a948e'),
      ink: readColor(root, '--k-ink', '#16231d'),
      surface: readColor(root, '--k-surface', '#ffffff'),
      line: readColor(root, '--k-line', '#326a9f'),
      avg: readColor(root, '--k-avg', '#9d5c09'),
      prev: readColor(root, '--k-prev', '#8a948e'),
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
    const slots = sessionSlots(data.market)
    const boundary = sessionBoundary(data.market)
    const step = plotW / (slots - 1)
    const xSlot = (slot: number) => PAD_L + slot * step

    let hi = -Infinity
    let lo = Infinity
    for (const item of items) {
      const point = item.point
      hi = Math.max(hi, point.price, point.avg ?? point.price)
      lo = Math.min(lo, point.price, point.avg ?? point.price)
    }
    if (!Number.isFinite(hi) || !Number.isFinite(lo)) return
    const prevClose = data.prev_close != null && data.prev_close > 0 ? data.prev_close : null
    if (prevClose != null) {
      const dev = Math.max(Math.abs(hi - prevClose), Math.abs(lo - prevClose), prevClose * 0.005)
      hi = prevClose + dev * 1.06
      lo = prevClose - dev * 1.06
    } else {
      if (hi === lo) {
        const span = Math.abs(hi) > 0 ? Math.abs(hi) * 0.01 : 1
        hi += span
        lo -= span
      }
      const margin = (hi - lo) * 0.06
      hi += margin
      lo -= margin
    }
    const yPrice = (price: number) => priceTop + ((hi - price) / (hi - lo)) * priceH

    geomRef.current = {
      width,
      height,
      plotW,
      step,
      slots,
      priceTop,
      priceBottom,
      volTop,
      volBottom,
      hi,
      lo,
    }

    // 时段分隔线（开盘 / 午休 / 收盘）
    ctx.strokeStyle = colors.grid
    ctx.lineWidth = 1
    ;[0, boundary - 0.5, slots - 1].forEach((slot) => {
      const xx = Math.round(xSlot(slot)) + 0.5
      ctx.beginPath()
      ctx.moveTo(xx, priceTop)
      ctx.lineTo(xx, volBottom)
      ctx.stroke()
    })

    // 价格网格：顶部 / 中部（昨收）/ 底部
    ctx.textBaseline = 'middle'
    const prevY = prevClose != null ? yPrice(prevClose) : (priceTop + priceBottom) / 2
    ;[priceTop, prevY, priceBottom].forEach((yy, index) => {
      if (index !== 1) {
        ctx.strokeStyle = colors.grid
        ctx.beginPath()
        ctx.moveTo(PAD_L, Math.round(yy) + 0.5)
        ctx.lineTo(PAD_L + plotW, Math.round(yy) + 0.5)
        ctx.stroke()
      }
      ctx.fillStyle = colors.axis
      ctx.textAlign = 'right'
      const value = index === 0 ? hi : index === 1 ? (prevClose ?? (hi + lo) / 2) : lo
      ctx.fillText(priceText(value), width - 6, yy)
    })
    if (prevClose != null) {
      ctx.save()
      ctx.strokeStyle = colors.prev
      ctx.lineWidth = 1
      ctx.setLineDash([4, 3])
      ctx.beginPath()
      ctx.moveTo(PAD_L, Math.round(prevY) + 0.5)
      ctx.lineTo(PAD_L + plotW, Math.round(prevY) + 0.5)
      ctx.stroke()
      ctx.restore()
    }

    // 底部时间刻度
    ctx.fillStyle = colors.axis
    ctx.textBaseline = 'top'
    ctx.font = `11px ${font}`
    const midday = data.market === 'HK' ? '12:00/13:00' : '11:30/13:00'
    const closeText = data.market === 'HK' ? '16:00' : '15:00'
    ctx.textAlign = 'left'
    ctx.fillText('09:30', PAD_L, height - 17)
    ctx.textAlign = 'center'
    ctx.fillText(midday, PAD_L + plotW / 2, height - 17)
    ctx.textAlign = 'right'
    ctx.fillText(closeText, PAD_L + plotW, height - 17)

    // 价格线（线下淡色面积）
    ctx.save()
    ctx.beginPath()
    items.forEach((item, index) => {
      const xx = xSlot(item.slot)
      const yy = yPrice(item.point.price)
      if (index === 0) ctx.moveTo(xx, yy)
      else ctx.lineTo(xx, yy)
    })
    const lastX = xSlot(items[items.length - 1].slot)
    const firstX = xSlot(items[0].slot)
    ctx.lineTo(lastX, priceBottom)
    ctx.lineTo(firstX, priceBottom)
    ctx.closePath()
    ctx.fillStyle = colors.line
    ctx.globalAlpha = 0.06
    ctx.fill()
    ctx.restore()

    ctx.save()
    ctx.strokeStyle = colors.line
    ctx.lineWidth = 1.4
    ctx.lineJoin = 'round'
    ctx.beginPath()
    items.forEach((item, index) => {
      const xx = xSlot(item.slot)
      const yy = yPrice(item.point.price)
      if (index === 0) ctx.moveTo(xx, yy)
      else ctx.lineTo(xx, yy)
    })
    ctx.stroke()
    ctx.restore()

    // 均价线
    ctx.save()
    ctx.strokeStyle = colors.avg
    ctx.lineWidth = 1.1
    ctx.lineJoin = 'round'
    ctx.beginPath()
    let drawing = false
    items.forEach((item) => {
      const avg = item.point.avg
      if (avg == null) {
        drawing = false
        return
      }
      const xx = xSlot(item.slot)
      const yy = yPrice(avg)
      if (drawing) ctx.lineTo(xx, yy)
      else {
        ctx.moveTo(xx, yy)
        drawing = true
      }
    })
    ctx.stroke()
    ctx.restore()

    // 分钟成交量
    let maxVol = 0
    for (const item of items) maxVol = Math.max(maxVol, item.point.volume)
    if (maxVol > 0) {
      ctx.fillStyle = colors.axis
      ctx.textAlign = 'right'
      ctx.textBaseline = 'top'
      ctx.fillText('量 ' + volumeText(maxVol), width - 6, volTop)
      const barW = Math.max(1, Math.min(5, step * 0.72))
      ctx.save()
      ctx.globalAlpha = 0.55
      items.forEach((item, index) => {
        const ref =
          index > 0
            ? items[index - 1].point.price
            : (prevClose ?? item.point.price)
        const h = Math.max(1, (item.point.volume / maxVol) * volH)
        ctx.fillStyle = item.point.price >= ref ? colors.up : colors.down
        ctx.fillRect(xSlot(item.slot) - barW / 2, volBottom - h, barW, h)
      })
      ctx.restore()
    }

    paintOverlay()
  }, [data.market, data.prev_close, height, items, paintOverlay, width])

  const handleMove = (event: MouseEvent<HTMLCanvasElement>) => {
    const canvas = canvasRef.current
    const geom = geomRef.current
    if (!canvas || !geom || !items.length) return
    const rect = canvas.getBoundingClientRect()
    const px = event.clientX - rect.left
    const py = event.clientY - rect.top
    if (px < PAD_L - 2 || px > PAD_L + geom.plotW + 2) {
      handleLeave()
      return
    }
    const raw = ((px - PAD_L) / geom.plotW) * (geom.slots - 1)
    let best = 0
    let bestDiff = Infinity
    for (let i = 0; i < items.length; i += 1) {
      const diff = Math.abs(items[i].slot - raw)
      if (diff < bestDiff) {
        bestDiff = diff
        best = i
      }
    }
    const y = py >= geom.priceTop && py <= geom.priceBottom ? py : null
    const prev = hoverRef.current
    if (prev && prev.index === best && prev.y === y) return
    const next: HoverPoint = {
      index: best,
      slot: items[best].slot,
      y,
      time: items[best].point.time,
    }
    hoverRef.current = next
    setHover(next)
    paintOverlay()
  }

  const handleLeave = () => {
    if (!hoverRef.current) return
    hoverRef.current = null
    setHover(null)
    paintOverlay()
  }

  const legendIdx = hover && hover.index >= 0 && hover.index < items.length ? hover.index : items.length - 1
  const legendPoint = legendIdx >= 0 ? items[legendIdx]?.point ?? null : null
  const prevClose = data.prev_close != null && data.prev_close > 0 ? data.prev_close : null
  const legendChange =
    legendPoint && prevClose != null
      ? ((legendPoint.price - prevClose) / prevClose) * 100
      : null
  const lastAvg = items.length ? items[items.length - 1].point.avg : null

  return (
    <div className="minute-chart" ref={rootRef}>
      <div className="minute-legend">
        <div className="minute-legend-row">
          {legendPoint ? (
            <>
              <span className="minute-legend-time">{legendPoint.time}</span>
              <span>
                价 <b>{priceText(legendPoint.price)}</b>
              </span>
              <span className="minute-legend-avg">
                均 <b>{legendPoint.avg == null ? '—' : priceText(legendPoint.avg)}</b>
              </span>
              <span className={pnlClass(legendChange)}>{signedPct(legendChange, 2)}</span>
              <span>
                量 <b>{volumeText(legendPoint.volume)}</b>
              </span>
            </>
          ) : null}
        </div>
        <div className="minute-legend-row">
          {legendPoint ? (
            <>
              <span>
                昨收 <b>{prevClose == null ? '—' : priceText(prevClose)}</b>
              </span>
              <span>
                总量 <b>{volumeText(totalVolume)}</b>
              </span>
              <span className="minute-legend-avg">
                均价 <b>{lastAvg == null ? '—' : priceText(lastAvg)}</b>
              </span>
            </>
          ) : null}
        </div>
      </div>
      <canvas
        ref={canvasRef}
        className="minute-canvas"
        style={{ height }}
        role="img"
        aria-label="分时图"
        onMouseMove={handleMove}
        onMouseLeave={handleLeave}
      />
    </div>
  )
}
