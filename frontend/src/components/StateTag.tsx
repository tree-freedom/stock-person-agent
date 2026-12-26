import type { ReactNode } from 'react'

/**
 * 状态标签：全站唯一的语义标签。
 *
 * 颜色不在组件里定，交给 styles.css 的 --tone-* 变量（对应 DESIGN.md §3 色板）：
 * 浅底 + 同色文字，文字在浅底上对比度都 ≥4.5:1。
 * 不用 antd 的 color="green/red/gold"——那些预设色底色更深、对比度不足，
 * 而且每个页面各写一套，全站就没有同一套语义了。
 *
 * tone 的取舍：
 * - ok    成功 / 已完成 / 成立
 * - warn  运行中 / 待处理 / 待复核
 * - bad   失败 / 推翻 / 过期
 * - neutral 中性状态（已剔除、已暂停、分类标签）
 */
export type Tone = 'ok' | 'warn' | 'bad' | 'neutral' | 'market-a' | 'market-hk'

export function StateTag({ tone, children }: { tone: Tone; children: ReactNode }) {
  return <span className={`state-tag state-tag--${tone}`}>{children}</span>
}
