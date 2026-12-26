import type { SimAccount } from './types'

/** 理由标签：固定 14 个，前后端同一份顺序。 */
export const REASON_TAGS = [
  '估值便宜',
  '估值贵了',
  '看懂了业务',
  '基本面变好',
  '有催化事件',
  '逻辑变了',
  '止损',
  '止盈',
  '摊低成本',
  '减仓控风险',
  '换仓',
  '拿着等验证',
  '手痒试试',
  '其他',
] as const

export const A_LOT = 100

export function round2(value: number): number {
  return Math.round(value * 100) / 100
}

export function yuan(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return '—'
  return '¥' + value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

/** 表格里的金额：上万用「万」，免得列被挤爆。 */
export function compactMoney(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return '—'
  if (Math.abs(value) >= 1e4) return (value / 1e4).toFixed(2) + ' 万'
  return Math.round(value).toLocaleString('zh-CN')
}

/** 带正负号的收益：上万用「万」，其余两位小数。 */
export function signedMoney(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return '—'
  const sign = value > 0 ? '+' : value < 0 ? '-' : ''
  const abs = Math.abs(value)
  const body = abs >= 1e4 ? (abs / 1e4).toFixed(2) + ' 万' : abs.toFixed(2)
  return sign + body
}

/** 涨红跌绿：沿用全站颜色变量。 */
export function pnlClass(value: number | null | undefined): string {
  if (value == null || value === 0) return ''
  return value > 0 ? 'sim-up' : 'sim-down'
}

export function ratePct(rate: number): string {
  return Number((rate * 100).toFixed(4)) + '%'
}

/** 估算手续费：与后端同一公式（成交金额 × 费率，保留两位）。 */
export function calcFee(
  amount: number,
  side: 'buy' | 'sell',
  account: Pick<SimAccount, 'buy_fee_rate' | 'sell_fee_rate'>,
): number {
  if (!Number.isFinite(amount) || amount <= 0) return 0
  const rate = side === 'buy' ? account.buy_fee_rate : account.sell_fee_rate
  return round2(amount * rate)
}

export function lotSize(market: string): number {
  return market === 'HK' ? 1 : A_LOT
}

/** 最大可买：按含费用预留算，A 股向下取整到 100 股；与后端校验同一口径。 */
export function maxBuyShares(
  cash: number,
  price: number,
  feeRate: number,
  market: string,
): number {
  if (!(cash > 0) || !(price > 0)) return 0
  const lot = lotSize(market)
  let shares = Math.floor(cash / (price * (1 + feeRate)) / lot) * lot
  const cost = (qty: number) => round2(price * qty) + round2(price * qty * feeRate)
  while (shares > 0 && cost(shares) > cash + 1e-6) shares -= lot
  return Math.max(0, shares)
}

export function quickBuyShares(
  cash: number,
  price: number,
  feeRate: number,
  market: string,
  fraction: number,
): number {
  const max = maxBuyShares(cash, price, feeRate, market)
  if (fraction >= 1) return max
  const lot = lotSize(market)
  return Math.floor((max * fraction) / lot) * lot
}

export function quickSellShares(available: number, market: string, fraction: number): number {
  const lot = lotSize(market)
  const total = Math.floor(available / lot) * lot
  if (fraction >= 1) return total
  return Math.floor((total * fraction) / lot) * lot
}
