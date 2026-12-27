import { useCallback, useEffect, useRef, useState } from 'react'
import { Button, Input, Modal, Spin, message } from 'antd'
import { api } from '../api'
import { dateTime } from '../format'
import type { MemoryDocument, MemoryRevision } from '../types'

/** 停手后多久自动保存（毫秒）；失焦 / 离开页面会立刻保存，不用等。 */
const SAVE_DELAY_MS = 800
/** 与后端 memory_document.MAX_CHARS 一致。 */
const MAX_CHARS = 20000
/** 页面闲置时多久拉一次最新文档：自动整理写进来后能同步显示。 */
const SYNC_INTERVAL_MS = 60000

type SaveStatus = 'idle' | 'saving' | 'saved'
type MemoryMeta = Pick<
  MemoryDocument,
  'updated_at' | 'updated_by' | 'updated_by_label' | 'auto_updated_at' | 'revision_count'
>

const EMPTY_META: MemoryMeta = {
  updated_at: '',
  updated_by: '',
  updated_by_label: '',
  auto_updated_at: '',
  revision_count: 0,
}

function metaOf(doc: MemoryDocument): MemoryMeta {
  return {
    updated_at: doc.updated_at,
    updated_by: doc.updated_by,
    updated_by_label: doc.updated_by_label,
    auto_updated_at: doc.auto_updated_at,
    revision_count: doc.revision_count,
  }
}

/**
 * 记忆：一份可点击编辑的文档（只有一个文本域，没有卡片和条目）。
 * 点进去直接改，停手或失焦自动保存；后台 agent 会按事实自动整理并留历史版本。
 */
export default function PreferencePanel() {
  const [content, setContent] = useState('')
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState(false)
  const [status, setStatus] = useState<SaveStatus>('idle')
  const [meta, setMeta] = useState<MemoryMeta>(EMPTY_META)
  const [refreshing, setRefreshing] = useState(false)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [historyItems, setHistoryItems] = useState<MemoryRevision[]>([])
  const [expandedId, setExpandedId] = useState<number | null>(null)
  const [expandedContent, setExpandedContent] = useState('')
  const [restoringId, setRestoringId] = useState<number | null>(null)
  const latest = useRef('')
  const saved = useRef('')
  const timer = useRef<number | null>(null)
  const inFlight = useRef(false)
  const savePromise = useRef<Promise<void> | null>(null)
  const syncing = useRef(false)

  const applyDoc = useCallback((doc: MemoryDocument) => {
    latest.current = doc.content
    saved.current = doc.content
    setContent(doc.content)
    setMeta(metaOf(doc))
  }, [])

  useEffect(() => {
    let alive = true
    api.memoryDocument()
      .then((doc) => {
        if (alive) applyDoc(doc)
      })
      .catch((error) => {
        if (!alive) return
        setFailed(true)
        message.error(error instanceof Error ? error.message : '加载失败')
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => { alive = false }
  }, [applyDoc])

  const clearTimer = useCallback(() => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current)
      timer.current = null
    }
  }, [])

  const persist = useCallback(async () => {
    clearTimer()
    if (inFlight.current && savePromise.current) {
      await savePromise.current.catch(() => undefined)
    }
    if (inFlight.current || latest.current === saved.current) return
    inFlight.current = true
    setStatus('saving')
    const run = (async () => {
      try {
        while (latest.current !== saved.current) {
          const value = latest.current
          const doc = await api.updateMemoryDocument(value)
          saved.current = doc.content
          setMeta(metaOf(doc))
        }
        setStatus('saved')
      } catch (error) {
        setStatus('idle')
        message.error(error instanceof Error ? error.message : '保存失败')
      } finally {
        inFlight.current = false
        savePromise.current = null
      }
    })()
    savePromise.current = run
    await run
  }, [clearTimer])

  useEffect(() => () => {
    clearTimer()
    if (latest.current !== saved.current && !inFlight.current) {
      void api.updateMemoryDocument(latest.current).catch(() => undefined)
    }
  }, [clearTimer])

  // 页面开着时自动整理可能写进新版本：没有未保存改动就静默同步
  useEffect(() => {
    let alive = true
    const sync = async () => {
      if (syncing.current || inFlight.current || latest.current !== saved.current) return
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
      syncing.current = true
      try {
        const doc = await api.memoryDocument()
        if (alive && latest.current === saved.current && doc.content !== saved.current) {
          latest.current = doc.content
          saved.current = doc.content
          setContent(doc.content)
          setMeta(metaOf(doc))
        }
      } catch {
        // 轮询失败不打扰编辑，下一次再试
      } finally {
        syncing.current = false
      }
    }
    const timerId = window.setInterval(() => void sync(), SYNC_INTERVAL_MS)
    const onFocus = () => void sync()
    window.addEventListener('focus', onFocus)
    return () => {
      alive = false
      window.clearInterval(timerId)
      window.removeEventListener('focus', onFocus)
    }
  }, [])

  const onChange = (value: string) => {
    latest.current = value
    setContent(value)
    setStatus('idle')
    clearTimer()
    timer.current = window.setTimeout(() => {
      timer.current = null
      void persist()
    }, SAVE_DELAY_MS)
  }

  const refreshNow = async () => {
    if (refreshing) return
    await persist()
    if (latest.current !== saved.current) return
    setRefreshing(true)
    try {
      const result = await api.refreshMemoryDocument()
      applyDoc(result)
      if (result.updated) {
        message.success(result.change_summary ? `已整理：${result.change_summary}` : '已整理进记忆')
      } else {
        message.info('没有新变化需要整理')
      }
    } catch (error) {
      message.error(error instanceof Error ? error.message : '整理失败')
    } finally {
      setRefreshing(false)
    }
  }

  const openHistory = async () => {
    setHistoryOpen(true)
    setExpandedId(null)
    setExpandedContent('')
    setHistoryLoading(true)
    try {
      const result = await api.memoryRevisions()
      setHistoryItems(result.items)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '历史加载失败')
    } finally {
      setHistoryLoading(false)
    }
  }

  const toggleRevision = async (item: MemoryRevision) => {
    if (expandedId === item.id) {
      setExpandedId(null)
      setExpandedContent('')
      return
    }
    setExpandedId(item.id)
    setExpandedContent('')
    try {
      const detail = await api.memoryRevision(item.id)
      setExpandedContent(detail.content ?? '')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '版本加载失败')
    }
  }

  const restore = async (item: MemoryRevision) => {
    if (restoringId !== null) return
    setRestoringId(item.id)
    try {
      const doc = await api.restoreMemoryRevision(item.id)
      if (doc.restored) {
        applyDoc(doc)
        message.success('已恢复到这个版本')
      } else {
        message.info('当前已是这个版本')
      }
      setHistoryOpen(false)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '恢复失败')
    } finally {
      setRestoringId(null)
    }
  }

  if (loading || failed) return null

  const footNote = status === 'saving'
    ? '保存中…'
    : status === 'saved'
      ? '已保存'
      : meta.auto_updated_at
        ? `自动整理 ${dateTime(meta.auto_updated_at)}`
        : meta.updated_at
          ? `${meta.updated_by_label || '手动编辑'} ${dateTime(meta.updated_at)}`
          : ''

  return (
    <div className="memory-doc">
      <div className="memory-doc-sections" role="list" aria-label="记忆固定分区">
        {['关于我', '偏好与纠正', '研究约定', '不碰什么'].map((name) => (
          <span key={name} role="listitem" className="memory-doc-section">
            {name}
          </span>
        ))}
      </div>
      <Input.TextArea
        className="memory-doc-input"
        value={content}
        onChange={(event) => onChange(event.target.value)}
        onBlur={() => void persist()}
        maxLength={MAX_CHARS}
        rows={15}
        spellCheck={false}
        placeholder="点这里写…"
        aria-label="记忆"
      />
      <div className="memory-doc-foot" aria-live="polite">
        <span className="memory-doc-status">{footNote}</span>
        <span className="memory-doc-actions">
          <Button type="text" size="small" onClick={() => void openHistory()}>
            历史{meta.revision_count ? ` ${meta.revision_count}` : ''}
          </Button>
          <Button type="text" size="small" loading={refreshing} onClick={() => void refreshNow()}>
            立即整理
          </Button>
        </span>
      </div>
      <Modal
        open={historyOpen}
        title="记忆历史"
        footer={null}
        width={600}
        onCancel={() => setHistoryOpen(false)}
        destroyOnHidden
      >
        {historyLoading ? (
          <div className="memory-history-state"><Spin size="small" /></div>
        ) : historyItems.length === 0 ? (
          <div className="memory-history-state">还没有历史版本</div>
        ) : (
          <div className="memory-history-list">
            {historyItems.map((item) => (
              <div key={item.id} className="memory-history-row">
                <div className="memory-history-head">
                  <button
                    type="button"
                    className="memory-history-toggle"
                    onClick={() => void toggleRevision(item)}
                  >
                    <span className="memory-history-time">{dateTime(item.created_at)}</span>
                    <span className="memory-history-tag">{item.source_label}</span>
                    {item.summary && <span className="memory-history-summary">{item.summary}</span>}
                  </button>
                  <Button
                    size="small"
                    loading={restoringId === item.id}
                    disabled={restoringId !== null && restoringId !== item.id}
                    onClick={() => void restore(item)}
                  >
                    恢复
                  </Button>
                </div>
                {expandedId === item.id ? (
                  <pre className="memory-history-content">{expandedContent || item.preview || '（空）'}</pre>
                ) : (
                  <div className="memory-history-preview">{item.preview || '（空）'}</div>
                )}
              </div>
            ))}
          </div>
        )}
      </Modal>
    </div>
  )
}
