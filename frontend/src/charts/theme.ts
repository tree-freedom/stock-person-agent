/**
 * 图表主题：颜色 / 字号 / 字体统一从 :root CSS 变量读取（DESIGN §3 / §9），
 * 图表 option 里不写裸 hex；换色只改 styles.css 的 :root。
 */
export interface ChartPalette {
  brand: string
  up: string
  warn: string
  ink: string
  ink2: string
  muted: string
  muted2: string
  surface: string
  canvas: string
  border: string
  borderSoft: string
  shadow: string
  fontFamily: string
  fs1: number
  fs2: number
}

export function readChartPalette(el: HTMLElement | null): ChartPalette {
  const target = el ?? document.documentElement
  const style = getComputedStyle(target)
  const css = (name: string) => style.getPropertyValue(name).trim()
  const px = (name: string, fallback: number) => {
    const value = Number.parseFloat(css(name))
    return Number.isFinite(value) ? value : fallback
  }
  return {
    brand: css('--brand'),
    up: css('--up'),
    warn: css('--warn'),
    ink: css('--ink'),
    ink2: css('--ink-2'),
    muted: css('--muted'),
    muted2: css('--muted-2'),
    surface: css('--surface'),
    canvas: css('--canvas'),
    border: css('--border'),
    borderSoft: css('--border-soft'),
    shadow: css('--shadow-float'),
    fontFamily: style.fontFamily || 'sans-serif',
    fs1: px('--fs-1', 11),
    fs2: px('--fs-2', 12),
  }
}
