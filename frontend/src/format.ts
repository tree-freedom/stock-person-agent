import dayjs from 'dayjs'

/**
 * 全站格式统一（DESIGN.md §7）：
 * - 百分比：百分号紧跟数字、不留空格；最多 1 位小数，末尾的 .0 去掉。
 *   涨跌这类带方向的值用 signedPct，正数带 +，零不带符号。
 * - 日期：一律 YYYY-MM-DD；带时分用 YYYY-MM-DD HH:mm（本地时区）。
 */

/** 四舍五入到指定位数，并把 -0 归成 0。 */
function round(value: number, digits: number): number {
  const rounded = Number(value.toFixed(digits))
  return Object.is(rounded, -0) ? 0 : rounded
}

/** 百分比：null / NaN 显示 —。20.0 → 20%，12.55 → 12.6%。 */
export function pct(value: number | null | undefined, digits = 1): string {
  if (value == null || Number.isNaN(value)) return '—'
  return `${round(value, digits)}%`
}

/** 带方向的百分比：正数带 +，零和负数按普通数字写。 */
export function signedPct(value: number | null | undefined, digits = 1): string {
  if (value == null || Number.isNaN(value)) return '—'
  const rounded = round(value, digits)
  return `${rounded > 0 ? '+' : ''}${rounded}%`
}

/** 日期：YYYY-MM-DD（本地时区）。 */
export function date(value: string | null | undefined): string {
  return value ? dayjs(value).format('YYYY-MM-DD') : '—'
}

/** 日期时间：YYYY-MM-DD HH:mm（本地时区）。 */
export function dateTime(value: string | null | undefined): string {
  return value ? dayjs(value).format('YYYY-MM-DD HH:mm') : '—'
}

/** 行情时间 HH:MM:SS：A 股 20261215161436 / 港股 2026/12/15 16:08:53 → 16:14:36。 */
export function quoteClock(asOf: string | null | undefined): string {
  if (!asOf) return ''
  let digits = ''
  for (const ch of asOf) {
    if (ch >= '0' && ch <= '9') digits += ch
  }
  if (digits.length < 14) return ''
  return digits.slice(8, 10) + ':' + digits.slice(10, 12) + ':' + digits.slice(12, 14)
}

/** 多条行情时间取最新一条的 HH:MM:SS（A 股 / 港股两种格式都按纯数字比较）。 */
export function latestQuoteClock(stamps: Array<string | null | undefined>): string {
  let best = ''
  for (const stamp of stamps) {
    if (!stamp) continue
    let digits = ''
    for (const ch of stamp) {
      if (ch >= '0' && ch <= '9') digits += ch
    }
    if (digits.length >= 14 && digits > best) best = digits
  }
  return best ? quoteClock(best) : ''
}

/** 公告标题统一格式「[级别] 名称：事项」，列表里名称单独展示，只取冒号后的事项。 */
export function alertHeadline(title: string): string {
  const index = title.lastIndexOf('：')
  return index >= 0 ? title.slice(index + 1) : title
}

/** 后端拼好的句子里的百分比：去掉 % 前的空格，最多 1 位小数，去掉末尾 .0。 */
export function normalizePct(text: string): string {
  return text.replace(/(-?\d+(?:\.\d+)?)\s*%/g, (_, raw: string) => {
    const value = Number(raw)
    if (!Number.isFinite(value)) return raw + '%'
    return pct(value, 1)
  })
}
