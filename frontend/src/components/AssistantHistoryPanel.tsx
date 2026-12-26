import { useMemo, useState } from 'react'
import { Button, Input } from 'antd'
import dayjs from 'dayjs'
import type { AssistantConversation } from '../types'

const RENAME_MAX = 60

type GroupKey = '今天' | '昨天' | '更早'
const GROUP_ORDER: GroupKey[] = ['今天', '昨天', '更早']

function groupOf(updatedAt: string): GroupKey {
  const day = dayjs(updatedAt)
  const today = dayjs()
  if (day.isSame(today, 'day')) return '今天'
  if (day.isSame(today.subtract(1, 'day'), 'day')) return '昨天'
  return '更早'
}

interface AssistantHistoryPanelProps {
  items: AssistantConversation[]
  loading: boolean
  activeId: number | null
  isGuest: boolean
  onRefresh: () => void
  onOpen: (id: number) => void
  onDelete: (id: number) => void
  onRename: (id: number, title: string) => Promise<boolean>
}

/** 历史对话面板：按标题搜索、按最近时间分组、内联改名；访客只读不显示改名/删除。 */
export default function AssistantHistoryPanel({
  items,
  loading,
  activeId,
  isGuest,
  onRefresh,
  onOpen,
  onDelete,
  onRename,
}: AssistantHistoryPanelProps) {
  const [query, setQuery] = useState('')
  const [editingId, setEditingId] = useState<number | null>(null)
  const [draft, setDraft] = useState('')
  const [saving, setSaving] = useState(false)

  const groups = useMemo(() => {
    const keyword = query.trim().toLowerCase()
    const filtered = items.filter(
      (item) => !keyword || (item.title || '未命名对话').toLowerCase().includes(keyword),
    )
    const buckets: Record<GroupKey, AssistantConversation[]> = { 今天: [], 昨天: [], 更早: [] }
    for (const item of filtered) buckets[groupOf(item.updated_at)].push(item)
    return GROUP_ORDER.map((key) => ({ key, items: buckets[key] })).filter(
      (group) => group.items.length > 0,
    )
  }, [items, query])

  const startRename = (item: AssistantConversation) => {
    setEditingId(item.id)
    setDraft(item.title || '')
  }

  const cancelRename = () => {
    setEditingId(null)
    setDraft('')
  }

  const submitRename = async (id: number) => {
    const title = draft.trim()
    if (!title || saving) return
    setSaving(true)
    try {
      const ok = await onRename(id, title)
      if (ok) cancelRename()
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="assistant-history">
      <div className="assistant-history-head">
        <span>最近对话</span>
        <Button type="text" size="small" onClick={onRefresh}>
          刷新
        </Button>
      </div>
      <div className="assistant-history-search">
        <Input
          size="small"
          allowClear
          value={query}
          placeholder="搜索对话标题"
          onChange={(event) => setQuery(event.target.value)}
        />
      </div>
      {loading ? (
        <div className="assistant-history-empty">加载中…</div>
      ) : groups.length === 0 ? (
        <div className="assistant-history-empty">
          {query.trim() ? '没有匹配的对话' : '还没有对话'}
        </div>
      ) : (
        <div className="assistant-history-scroll">
          {groups.map((group) => (
            <div key={group.key} className="assistant-history-group">
              <div className="assistant-history-group-title">{group.key}</div>
              <ul className="assistant-history-list">
                {group.items.map((item) => (
                  <li
                    key={item.id}
                    className={
                      'assistant-history-item' + (item.id === activeId ? ' active' : '')
                    }
                  >
                    {editingId === item.id ? (
                      <div className="assistant-history-rename">
                        <Input
                          size="small"
                          autoFocus
                          maxLength={RENAME_MAX}
                          value={draft}
                          onChange={(event) => setDraft(event.target.value)}
                          onKeyDown={(event) => {
                            if (event.key === 'Enter' && !event.nativeEvent.isComposing) {
                              event.preventDefault()
                              void submitRename(item.id)
                            } else if (event.key === 'Escape') {
                              cancelRename()
                            }
                          }}
                        />
                        <span className="assistant-history-rename-actions">
                          <Button
                            type="text"
                            size="small"
                            loading={saving}
                            disabled={!draft.trim()}
                            onClick={() => void submitRename(item.id)}
                          >
                            保存
                          </Button>
                          <Button type="text" size="small" disabled={saving} onClick={cancelRename}>
                            取消
                          </Button>
                        </span>
                      </div>
                    ) : (
                      <>
                        <button
                          type="button"
                          className="assistant-history-open"
                          onClick={() => onOpen(item.id)}
                        >
                          <span className="assistant-history-title">
                            {item.title || '未命名对话'}
                          </span>
                          <span className="assistant-history-meta">
                            {item.message_count} 条 · {dayjs(item.updated_at).format('MM-DD HH:mm')}
                          </span>
                        </button>
                        {!isGuest ? (
                          <span className="assistant-history-actions">
                            <Button type="text" size="small" onClick={() => startRename(item)}>
                              改名
                            </Button>
                            <Button type="text" size="small" danger onClick={() => onDelete(item.id)}>
                              删除
                            </Button>
                          </span>
                        ) : null}
                      </>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}
