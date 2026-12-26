import { useMemo, useState } from 'react'
import type { AssistantSource } from '../types'

const DEFAULT_VISIBLE = 3
const MAX_ITEMS = 14

interface AssistantSourcesProps {
  items?: AssistantSource[]
  sources: string[]
  onNavigate?: (target: string) => void
}

/** 旧消息只有字符串来源，新消息优先用带跳转目标与悬停说明的 source_items。 */
function normalize(items: AssistantSource[] | undefined, sources: string[]): AssistantSource[] {
  const raw: AssistantSource[] = items && items.length ? items : sources.map((label) => ({ label }))
  const seen = new Set<string>()
  const result: AssistantSource[] = []
  for (const item of raw) {
    const label = (item.label || '').trim()
    if (!label || seen.has(label)) continue
    seen.add(label)
    result.push({ ...item, label })
    if (result.length >= MAX_ITEMS) break
  }
  return result
}

/** 回答末尾的数据依据：默认只露前 3 项，可展开全部；能定位的来源点击跳到对应页面。 */
export default function AssistantSources({ items, sources, onNavigate }: AssistantSourcesProps) {
  const [expanded, setExpanded] = useState(false)
  const list = useMemo(() => normalize(items, sources), [items, sources])
  if (!list.length) return null
  const shown = expanded ? list : list.slice(0, DEFAULT_VISIBLE)
  const collapsible = list.length > DEFAULT_VISIBLE
  return (
    <div className="assistant-sources" aria-label="数据依据">
      <div className="assistant-sources-head">
        <span>数据依据 {list.length} 项</span>
        {collapsible ? (
          <button
            type="button"
            className="assistant-sources-toggle"
            aria-expanded={expanded}
            onClick={() => setExpanded((value) => !value)}
          >
            {expanded ? '收起' : `展开全部（${list.length}）`}
          </button>
        ) : null}
      </div>
      <div className="assistant-sources-list">
        {shown.map((item) => {
          const tip = item.hint || item.label
          const target = item.target
          if (target && onNavigate) {
            return (
              <button
                key={item.label}
                type="button"
                className="assistant-source link"
                title={tip}
                onClick={() => onNavigate(target)}
              >
                {item.label}
              </button>
            )
          }
          return (
            <span key={item.label} className="assistant-source" title={tip}>
              {item.label}
            </span>
          )
        })}
      </div>
    </div>
  )
}
