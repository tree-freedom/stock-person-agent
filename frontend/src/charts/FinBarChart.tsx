import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { FinancialRow } from '../types'
import EChart from './EChart'
import type { ChartOption } from './echarts'
import { readChartPalette } from './theme'

type FinBarViewKind = 'annual' | 'report'
type FinBarKey =
  | 'revenue'
  | 'net_profit_parent'
  | 'gross_margin_pct'
  | 'net_margin_pct'
  | 'roe_pct'
  | 'eps'

export interface FinBarMetric {
  key: FinBarKey
  label: string
  kind: 'money' | 'pct' | 'num2'
}

interface FinBarChartProps {
  rows: FinancialRow[]
  viewKind: FinBarViewKind
  metric: FinBarMetric
  /** 数值格式化（复用财务摘要的 finText：money 亿 / 万、pct、num2） */
  formatValue: (value: number | null) => string
}

/** 超过 8 期转可拖窗口（与表格首列冻结 / 横向滚动同一阈值） */
const FIN_SCROLL_OVER = 8
/** 一根柱子的视觉步长：76 宽 + 8 间距（与旧 CSS 柱图一致，可见根数按容器宽 / 84 算） */
const FIN_BAR_STEP = 84
const FIN_BAR_WIDTH = 46
/** 全部模式含底部 dataZoom 滑块（轨道 16 + 下留白 8，视觉总高与旧 172 柱图 + 28 轴区一致） */
const FIN_HEIGHT_TALL = 202
const FIN_HEIGHT_SHORT = 172

/**
 * 财务摘要柱图（ECharts 6，DESIGN §6.8）：柱图旧 → 新，正值柱 --brand、负值柱 --up（按 0 轴上下画）；
 * 超过 8 根时底部挂 dataZoom 滑块（替代原自绘拖动轴），默认窗口停最新端、可拖滑块平移 / 拖两端缩放；
 * 切指标 / 维度 / 窗口由 resetKey 对应的 option 重建回到最新端；≤ 8 根不挂 dataZoom（与近 6 期一致）。
 */
export function FinBarChart({ rows, viewKind, metric, formatValue }: FinBarChartProps) {
  const wrapRef = useRef<HTMLDivElement | null>(null)
  const [width, setWidth] = useState(0)

  const values = useMemo(() => rows.map((row) => row[metric.key]), [rows, metric.key])
  const hasAny = values.some((value) => value != null)
  const active = rows.length > 0 && hasAny
  const scrolls = rows.length > FIN_SCROLL_OVER
  const height = scrolls ? FIN_HEIGHT_TALL : FIN_HEIGHT_SHORT

  useLayoutEffect(() => {
    if (!active) return
    const el = wrapRef.current
    if (!el) return
    const update = () => setWidth(Math.round(el.clientWidth))
    update()
    const observer = new ResizeObserver(update)
    observer.observe(el)
    return () => observer.disconnect()
  }, [active])

  const option = useMemo<ChartOption | null>(() => {
    if (!active || width <= 0) return null
    const palette = readChartPalette(wrapRef.current)
    const labels = rows.map((row) => (viewKind === 'annual' ? row.report_date.slice(0, 4) : row.period))
    const visible = Math.max(1, Math.round(width / FIN_BAR_STEP))
    const startValue = Math.max(0, rows.length - visible)
    const endValue = Math.max(0, rows.length - 1)
    const zoom = scrolls
      ? [
          {
            type: 'slider' as const,
            xAxisIndex: 0,
            left: 0,
            right: 0,
            bottom: 8,
            height: 16,
            startValue,
            endValue,
            // 保持全局纵轴刻度（旧 CSS 柱图按全量最大值定高），不随窗口重算
            filterMode: 'none' as const,
            zoomLock: false,
            // 拖两端缩放时至少保留 4 根，避免把手交叉出 1 根退化窗口
            minValueSpan: 3,
            brushSelect: false,
            showDetail: false,
            showDataShadow: false as const,
            borderColor: 'transparent',
            borderRadius: 8,
            backgroundColor: palette.canvas,
            fillerColor: palette.muted2,
            handleSize: '100%',
            handleStyle: { color: palette.brand, borderColor: 'transparent', borderWidth: 0 },
            moveHandleSize: 0,
            emphasis: {
              handleStyle: { color: palette.brand, borderColor: 'transparent', borderWidth: 0 },
            },
          },
        ]
      : undefined
    const built: ChartOption = {
      animation: false,
      textStyle: { fontFamily: palette.fontFamily },
      grid: { left: 0, right: 4, top: 24, bottom: scrolls ? 46 : 24 },
      tooltip: {
        trigger: 'axis',
        confine: true,
        backgroundColor: palette.surface,
        borderColor: palette.border,
        borderWidth: 1,
        padding: [8, 12],
        textStyle: { color: palette.ink2, fontSize: palette.fs2, fontFamily: palette.fontFamily },
        extraCssText: 'border-radius: 8px; box-shadow: ' + palette.shadow + ';',
        axisPointer: { type: 'shadow', shadowStyle: { color: palette.canvas } },
        formatter: (params) => {
          const list = Array.isArray(params) ? params : [params]
          const first = list[0]
          const index = first ? first.dataIndex : -1
          const row = rows[index]
          if (!row) return ''
          return row.period + '<br/>' + metric.label + ' ' + formatValue(values[index])
        },
      },
      xAxis: {
        type: 'category',
        data: labels,
        boundaryGap: true,
        axisLine: { lineStyle: { color: palette.border } },
        axisTick: { show: false },
        axisLabel: { color: palette.muted, fontSize: palette.fs2, margin: 8, hideOverlap: true },
      },
      yAxis: {
        type: 'value',
        show: false,
        min: ({ min }) => (min >= 0 ? 0 : min * 1.15),
        max: ({ max }) => (max <= 0 ? (max === 0 ? 1 : max * 1.15) : max * 1.15),
      },
      dataZoom: zoom,
      series: [
        {
          type: 'bar',
          name: metric.label,
          barWidth: '60%',
          barMaxWidth: FIN_BAR_WIDTH,
          itemStyle: { opacity: 0.82 },
          label: {
            show: true,
            distance: 4,
            color: palette.ink,
            fontSize: palette.fs2,
            fontWeight: 600,
            formatter: (params) => {
              const value = values[params.dataIndex]
              return value == null ? '' : formatValue(value)
            },
          },
          data: values.map((value) =>
            value == null
              ? null
              : {
                  value,
                  itemStyle: {
                    color: value < 0 ? palette.up : palette.brand,
                    borderRadius: value < 0 ? [0, 0, 4, 4] : [4, 4, 0, 0],
                  },
                  label: { position: value < 0 ? ('bottom' as const) : ('top' as const) },
                },
          ),
        },
      ],
    }
    return built
  }, [active, formatValue, metric.label, rows, scrolls, values, viewKind, width])

  if (!active) {
    return (
      <div className="security-insight-empty">
        {viewKind === 'annual' ? '暂无年度数据' : '暂无报告期数据'}
      </div>
    )
  }
  const ariaLabel = metric.label + ' ' + (viewKind === 'annual' ? '年度趋势' : '报告期趋势')
  return (
    <div ref={wrapRef} className={'security-fin-echart' + (scrolls ? ' wide' : '')}>
      {option ? <EChart option={option} height={height} ariaLabel={ariaLabel} /> : null}
    </div>
  )
}
