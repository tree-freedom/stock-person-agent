import { useEffect, useRef } from 'react'
import { echarts, type ChartOption, type EChartsType } from './echarts'

interface EChartProps {
  option: ChartOption
  height: number
  ariaLabel: string
  className?: string
  /** 初始化完成回调（后续分时 / K 线要用实例挂事件 / dispatchAction） */
  onReady?: (chart: EChartsType) => void
}

/**
 * ECharts 薄封装：init / setOption / ResizeObserver / dispose 都收在这里。
 * 不引 echarts-for-react，少一个依赖；React 19 StrictMode 双挂载安全。
 */
export default function EChart({ option, height, ariaLabel, className, onReady }: EChartProps) {
  const hostRef = useRef<HTMLDivElement | null>(null)
  const chartRef = useRef<EChartsType | null>(null)
  const onReadyRef = useRef(onReady)
  onReadyRef.current = onReady

  useEffect(() => {
    const host = hostRef.current
    if (!host) return
    const chart = echarts.init(host, undefined, { renderer: 'canvas' })
    chartRef.current = chart
    onReadyRef.current?.(chart)
    const observer = new ResizeObserver(() => {
      if (!chart.isDisposed()) chart.resize()
    })
    observer.observe(host)
    return () => {
      observer.disconnect()
      chart.dispose()
      if (chartRef.current === chart) chartRef.current = null
    }
  }, [])

  useEffect(() => {
    chartRef.current?.setOption(option, { notMerge: true })
  }, [option])

  return (
    <div
      ref={hostRef}
      className={'chart-echart' + (className ? ' ' + className : '')}
      style={{ height }}
      role="img"
      aria-label={ariaLabel}
    />
  )
}
