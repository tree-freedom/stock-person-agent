import { useCallback, useEffect, useRef, useState } from 'react'
import { Alert, Button, Modal, Spin, message } from 'antd'
import { HistoryOutlined, TableOutlined } from '@ant-design/icons'
import { api } from '../api'
import { dateTime } from '../format'
import type { ResearchNote, ResearchNoteRevision } from '../types'
import { noteSourceLabel } from '../studyShared'

/** 停手后多久自动保存（毫秒）；失焦、切走页签或离开页面会立刻保存。 */
const SAVE_DELAY_MS = 800
const MAX_CHARS_FALLBACK = 20000

interface StudyNoteEditorProps {
  projectId: number
  stepCount: number
  onChanged?: () => void
}

/**
 * 项目页「笔记」子块：一个大文本框，点进去就写，停手自动保存，留改动历史。
 * 上方「插入步骤表」把当前项目的步骤清单生成 Markdown 表格，插到光标处。
 */
export default function StudyNoteEditor({ projectId, stepCount, onChanged }: StudyNoteEditorProps) {
  const [content, setContent] = useState('')
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState('')
  const [saving, setSaving] = useState(false)
  const [savedAt, setSavedAt] = useState('')
  const [justSaved, setJustSaved] = useState(false)
  const [maxChars, setMaxChars] = useState(MAX_CHARS_FALLBACK)
  const [historyCount, setHistoryCount] = useState(0)
  const [inserting, setInserting] = useState(false)
  const [historyOpen, setHistoryOpen] = useState(false)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [revisions, setRevisions] = useState<ResearchNoteRevision[]>([])
  const [expanded, setExpanded] = useState<number | null>(null)
  const [expandedContent, setExpandedContent] = useState('')
  const [expanding, setExpanding] = useState(false)

  const textareaRef = useRef<HTMLTextAreaElement | null>(null)
  const latest = useRef('')
  const saved = useRef('')
  const timer = useRef<number | null>(null)
  const inFlight = useRef(false)
  const savePromise = useRef<Promise<void> | null>(null)
  const pendingSelection = useRef<[number, number] | null>(null)
  const mounted = useRef(true)
  const onChangedRef = useRef(onChanged)
  onChangedRef.current = onChanged
  // 记下当前挂载对应的项目：保存请求在途时如果切到了别的项目，回来就不再写旧项目
  const projectIdRef = useRef(projectId)
  projectIdRef.current = projectId

  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])

  const applyNote = useCallback((note: ResearchNote) => {
    latest.current = note.content
    saved.current = note.content
    setContent(note.content)
    setMaxChars(note.max_chars || MAX_CHARS_FALLBACK)
    setHistoryCount(note.history_count || 0)
    setSavedAt(note.updated_at || '')
    setJustSaved(false)
  }, [])

  useEffect(() => {
    let alive = true
    setLoading(true)
    setFailed('')
    api.researchNote(projectId)
      .then((note) => {
        if (alive && projectIdRef.current === projectId) applyNote(note)
      })
      .catch((error) => {
        if (!alive) return
        setFailed(error instanceof Error ? error.message : '笔记加载失败')
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [projectId, applyNote])

  const clearTimer = useCallback(() => {
    if (timer.current !== null) {
      window.clearTimeout(timer.current)
      timer.current = null
    }
  }, [])

  const persist = useCallback(async () => {
    clearTimer()
    const targetProject = projectId
    if (inFlight.current && savePromise.current) {
      await savePromise.current.catch(() => undefined)
      if (projectIdRef.current !== targetProject) return
    }
    if (inFlight.current || latest.current === saved.current) return
    if (projectIdRef.current !== targetProject) return
    inFlight.current = true
    if (mounted.current) setSaving(true)
    const run = (async () => {
      const stillSameProject = () => projectIdRef.current === targetProject
      try {
        while (latest.current !== saved.current) {
          if (!stillSameProject()) break
          const value = latest.current
          const note = await api.researchSaveNote(targetProject, {
            content: value,
            source: 'manual',
          })
          // 请求回来时已经切到别的项目：不要用旧请求结果改当前项目的 saved 状态
          if (!stillSameProject()) break
          saved.current = note.content
          if (mounted.current) {
            setHistoryCount(note.history_count || 0)
            setSavedAt(note.updated_at || '')
          }
        }
        if (mounted.current && stillSameProject()) {
          setJustSaved(true)
          onChangedRef.current?.()
        }
      } catch (error) {
        if (mounted.current && stillSameProject()) {
          message.error(error instanceof Error ? error.message : '保存失败')
        }
      } finally {
        inFlight.current = false
        savePromise.current = null
        if (mounted.current && stillSameProject()) setSaving(false)
      }
    })()
    savePromise.current = run
    await run
  }, [clearTimer, projectId])

  // 切走页签 / 离开页面时把还没保存的改动补发出去
  useEffect(
    () => () => {
      clearTimer()
      if (latest.current !== saved.current && !inFlight.current) {
        void api
          .researchSaveNote(projectId, { content: latest.current, source: 'manual' })
          .catch(() => undefined)
      }
    },
    [clearTimer, projectId],
  )

  const scheduleSave = useCallback(() => {
    clearTimer()
    timer.current = window.setTimeout(() => {
      timer.current = null
      void persist()
    }, SAVE_DELAY_MS)
  }, [clearTimer, persist])

  const onChange = (value: string) => {
    latest.current = value
    setContent(value)
    setJustSaved(false)
    scheduleSave()
  }

  // 插入步骤表后把光标挪到插入内容末尾（等 React 把新 value 写到 textarea 之后）
  useEffect(() => {
    if (!pendingSelection.current) return
    const [start, end] = pendingSelection.current
    pendingSelection.current = null
    const textarea = textareaRef.current
    if (!textarea) return
    textarea.focus()
    textarea.setSelectionRange(start, end)
  }, [content])

  const insertStepsTable = async () => {
    if (inserting) return
    setInserting(true)
    try {
      const table = await api.researchStepsTable(projectId)
      if (!table.markdown) {
        message.info(
          stepCount > 0
            ? '步骤清单暂时生成不了表格，请刷新后再试。'
            : '还没有步骤清单：等资料收集出步骤后再插入步骤表。',
        )
        return
      }
      const textarea = textareaRef.current
      const value = latest.current
      const start = textarea?.selectionStart ?? value.length
      const end = textarea?.selectionEnd ?? value.length
      const before = value.slice(0, start)
      const after = value.slice(end)
      const prefix = !before
        ? ''
        : before.endsWith('\n\n')
          ? ''
          : before.endsWith('\n')
            ? '\n'
            : '\n\n'
      const suffix = !after ? '' : after.startsWith('\n\n') ? '' : after.startsWith('\n') ? '\n' : '\n\n'
      const insert = prefix + table.markdown + suffix
      const next = before + insert + after
      if (next.length > maxChars) {
        message.error('插入步骤表后会超过笔记上限 ' + maxChars + ' 字，请先精简笔记')
        return
      }
      const caret = (before + insert).length
      latest.current = next
      setContent(next)
      setJustSaved(false)
      pendingSelection.current = [caret, caret]
      scheduleSave()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '生成步骤表失败')
    } finally {
      setInserting(false)
    }
  }

  const openHistory = async () => {
    setHistoryOpen(true)
    setExpanded(null)
    setExpandedContent('')
    setHistoryLoading(true)
    try {
      if (latest.current !== saved.current) await persist()
      const result = await api.researchNoteRevisions(projectId)
      setRevisions(result.items || [])
    } catch (error) {
      message.error(error instanceof Error ? error.message : '历史加载失败')
    } finally {
      setHistoryLoading(false)
    }
  }

  const toggleRevision = async (item: ResearchNoteRevision) => {
    if (expanded === item.version) {
      setExpanded(null)
      setExpandedContent('')
      return
    }
    setExpanded(item.version)
    setExpandedContent('')
    setExpanding(true)
    try {
      const detail = await api.researchNoteRevision(projectId, item.version)
      setExpandedContent(detail.content || '')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '版本加载失败')
    } finally {
      setExpanding(false)
    }
  }

  if (loading) {
    return (
      <div className="study-note-state">
        <Spin size="small" /> 加载笔记…
      </div>
    )
  }
  if (failed) {
    return <Alert type="error" showIcon message="笔记加载失败" description={failed} />
  }

  const statusText = saving
    ? '保存中…'
    : justSaved
      ? '已保存'
      : savedAt
        ? '已保存 · ' + dateTime(savedAt)
        : latest.current !== saved.current
          ? '改动待保存'
          : '点进去就写，停手自动保存'

  return (
    <div className="study-note">
      <div className="study-note-toolbar">
        <div className="study-note-toolbar-actions">
          <Button
            icon={<TableOutlined />}
            loading={inserting}
            className="study-note-insert"
            onClick={() => void insertStepsTable()}
          >
            插入步骤表
          </Button>
          <Button
            type="text"
            icon={<HistoryOutlined />}
            className="study-note-history-btn"
            onClick={() => void openHistory()}
          >
            改动历史{historyCount ? ' ' + historyCount : ''}
          </Button>
        </div>
        <span className="study-note-counter">
          {content.length} / {maxChars}
        </span>
      </div>
      <textarea
        ref={textareaRef}
        className="study-note-input"
        value={content}
        onChange={(event) => onChange(event.target.value)}
        onBlur={() => void persist()}
        maxLength={maxChars}
        rows={18}
        spellCheck={false}
        placeholder="写这只票的研究过程：假设、核对过的数字、还没核到的缺口…（停手自动保存）"
        aria-label="研究笔记"
      />
      <div className="study-note-foot" aria-live="polite">
        <span className="study-note-status">{statusText}</span>
        <span className="study-note-hint">上方「插入步骤表」把当前项目的步骤清单生成 Markdown 表格，插到光标处</span>
      </div>
      <Modal
        open={historyOpen}
        title="笔记改动历史"
        footer={null}
        width={640}
        onCancel={() => setHistoryOpen(false)}
        destroyOnHidden
      >
        {historyLoading ? (
          <div className="study-note-state">
            <Spin size="small" /> 加载历史…
          </div>
        ) : revisions.length === 0 ? (
          <div className="study-note-state">还没有改动历史：第一次保存后会出现 v1。</div>
        ) : (
          <div className="study-note-history-list">
            {revisions.map((item) => (
              <div key={item.version} className="study-note-history-row">
                <div className="study-note-history-head">
                  <button
                    type="button"
                    className="study-note-history-toggle"
                    aria-expanded={expanded === item.version}
                    onClick={() => void toggleRevision(item)}
                  >
                    <span className="study-note-history-version">v{item.version}</span>
                    <span className="study-note-history-time">{dateTime(item.created_at)}</span>
                    <span className="study-note-history-tag">{noteSourceLabel(item.source)}</span>
                    {item.summary ? (
                      <span className="study-note-history-summary">{item.summary}</span>
                    ) : null}
                  </button>
                  <span className="study-note-history-chars">{item.chars} 字</span>
                </div>
                {expanded === item.version ? (
                  <pre className="study-note-history-content">
                    {expanding ? '加载中…' : expandedContent || item.preview || '（空）'}
                  </pre>
                ) : (
                  <div className="study-note-history-preview">{item.preview || '（空）'}</div>
                )}
              </div>
            ))}
          </div>
        )}
      </Modal>
    </div>
  )
}
