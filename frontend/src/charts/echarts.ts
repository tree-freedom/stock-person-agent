/**
 * ECharts 按需注册（DESIGN §9：2026-12-17 起图表库用 ECharts）。
 * 只注册用到的图表 / 组件 / 渲染器，避免把整包（约 1MB）打进产物。
 */
import * as echarts from 'echarts/core'
import type { ComposeOption } from 'echarts/core'
import { BarChart, LineChart } from 'echarts/charts'
import type { BarSeriesOption, LineSeriesOption } from 'echarts/charts'
import {
  AxisPointerComponent,
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  TooltipComponent,
} from 'echarts/components'
import type {
  AxisPointerComponentOption,
  DataZoomComponentOption,
  GridComponentOption,
  LegendComponentOption,
  TooltipComponentOption,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([
  BarChart,
  LineChart,
  AxisPointerComponent,
  DataZoomComponent,
  GridComponent,
  LegendComponent,
  TooltipComponent,
  CanvasRenderer,
])

/** 当前用到的图表 option 组合；后续加分时 / K 线时在这里扩展。 */
export type ChartOption = ComposeOption<
  | BarSeriesOption
  | LineSeriesOption
  | AxisPointerComponentOption
  | DataZoomComponentOption
  | GridComponentOption
  | LegendComponentOption
  | TooltipComponentOption
>

export type { EChartsType } from 'echarts/core'
export { echarts }
