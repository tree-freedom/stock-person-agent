import type { Tone } from './components/StateTag'

/** 研究工作台页面的共用展示口径：状态色、资料分类顺序与「还没查到」解析。 */

export const PROJECT_STATUS_TONE: Record<string, Tone> = {
  collecting: 'warn',
  to_research: 'neutral',
  concluded: 'ok',
  recheck: 'warn',
}

export function projectStatusTone(status: string): Tone {
  return PROJECT_STATUS_TONE[status] ?? 'neutral'
}

export const EVIDENCE_TONE: Record<string, Tone> = {
  fact: 'ok',
  estimate: 'warn',
  unverified: 'bad',
}

export function evidenceTone(level: string): Tone {
  return EVIDENCE_TONE[level] ?? 'neutral'
}

/** 资料库分组顺序：公告 / 财报 / 新闻 / 行业同业 / 行情 / 指数 / 自己上传。 */
export const CATEGORY_ORDER = [
  'announcement',
  'financial_report',
  'news',
  'industry_peer',
  'market',
  'index',
  'upload',
]

export const CATEGORY_LABELS: Record<string, string> = {
  announcement: '公告',
  financial_report: '财报',
  news: '新闻',
  industry_peer: '行业同业',
  market: '行情',
  index: '指数',
  upload: '自己上传',
}

export function categoryLabel(category: string, fallback?: string): string {
  return CATEGORY_LABELS[category] ?? (fallback || category)
}

export function categoryRank(category: string): number {
  const index = CATEGORY_ORDER.indexOf(category)
  return index === -1 ? CATEGORY_ORDER.length : index
}

export interface MissingLine {
  text: string
  auto: boolean
}

/** 把 project.missing_note 拆成一行一条；自动行带【没核到】前缀，手写行原样保留。 */
export function parseMissingLines(note: string | null | undefined): MissingLine[] {
  return (note || '')
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const cleaned = line.replace(/^[-*]\s*/, '').trim()
      const auto = cleaned.startsWith('【没核到】')
      const text = auto ? cleaned.replace(/^【没核到】\s*/, '') : cleaned
      return { text, auto }
    })
}

export const COLLECT_STATUS_LABELS: Record<string, string> = {
  idle: '还没收集',
  running: '收集中',
  cancelling: '正在停止',
  success: '已完成',
  failed: '失败',
  cancelled: '已暂停',
  interrupted: '被中断',
}

export function collectStatusLabel(status: string): string {
  return COLLECT_STATUS_LABELS[status] ?? status
}

/** 笔记改动历史的来源标签（与后端 research.NOTE_SOURCES 一致）。 */
export const NOTE_SOURCE_LABELS: Record<string, string> = {
  manual: '手动编辑',
  assistant: '助理追加',
  import: '导入',
  restore: '恢复',
}

export function noteSourceLabel(source: string): string {
  return NOTE_SOURCE_LABELS[source] ?? (source || '手动编辑')
}
