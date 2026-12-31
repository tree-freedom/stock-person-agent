import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Alert, Button, DatePicker, Empty, Input, Spin, message } from 'antd'
import { PlusOutlined } from '@ant-design/icons'
import dayjs, { type Dayjs } from 'dayjs'
import { api } from '../api'
import type { ResearchWatchItem } from '../types'

interface StudyWatchPanelProps {
  projectId: number
  securityId: number
  onChanged?: () => void
}

function sortItems(items: ResearchWatchItem[]): ResearchWatchItem[] {
  return [...items].sort((a, b) => {
    if (!a.due_date && !b.due_date) return a.id - b.id
    if (!a.due_date) return 1
    if (!b.due_date) return -1
    if (a.due_date !== b.due_date) return a.due_date < b.due_date ? -1 : 1
    return a.id - b.id
  })
}

interface WatchRowProps {
  item: ResearchWatchItem
  busy: boolean
  onUpdate: (
    id: number,
    payload: { content?: string; due_date?: string | null },
  ) => Promise<boolean>
  onDelete: (item: ResearchWatchItem) => Promise<boolean>
  onConvert: (item: ResearchWatchItem) => Promise<void>
  onOpenCheckpoint: () => void
}

function WatchRow({ item, busy, onUpdate, onDelete, onConvert, onOpenCheckpoint }: WatchRowProps) {
  const [text, setText] = useState(item.content)
  useEffect(() => {
    setText(item.content)
  }, [item.content])

  const commitText = async () => {
    const clean = text.trim()
    if (!clean) {
      setText(item.content)
      if (text.length) message.warning('要盯的事不能为空')
      return
    }
    if (clean === item.content) {
      if (text !== clean) setText(clean)
      return
    }
    const ok = await onUpdate(item.id, { content: clean })
    if (!ok) setText(item.content)
  }

  const changeDue = (value: Dayjs | null) => {
    const due = value ? value.format('YYYY-MM-DD') : null
    if (due === (item.due_date ?? null)) return
    void onUpdate(item.id, { due_date: due })
  }

  return (
    <div className="study-watch-row">
      <Input
        className="study-watch-input"
        value={text}
        onChange={(event) => setText(event.target.value)}
        onBlur={() => void commitText()}
        onPressEnter={() => void commitText()}
        maxLength={500}
        disabled={busy}
        aria-label={'要盯的事：' + item.content}
      />
      <div className="study-watch-row-side">
        <DatePicker
          className="study-watch-date"
          value={item.due_date ? dayjs(item.due_date) : null}
          onChange={changeDue}
          format="YYYY-MM-DD"
          placeholder="到期日（可选）"
          allowClear
          disabled={busy}
          aria-label={'到期日：' + item.content}
        />
        {item.converted_to_checkpoint ? (
          <Button
            type="link"
            size="small"
            className="study-watch-converted"
            onClick={onOpenCheckpoint}
          >
            已转判断点 · 去看
          </Button>
        ) : (
          <Button
            size="small"
            className="study-watch-convert"
            loading={busy}
            onClick={() => void onConvert(item)}
          >
            转成判断点
          </Button>
        )}
        <Button
          danger
          type="text"
          className="study-watch-delete"
          loading={busy}
          onClick={() => void onDelete(item)}
        >
          删除
        </Button>
      </div>
    </div>
  )
}

/**
 * 项目页「要盯的事」子块：一行一条，可填到期日；增删改即时保存。
 * 这一批只记录清单，「转成判断点」和到期提醒放到后续批次。
 */
export default function StudyWatchPanel({ projectId, securityId, onChanged }: StudyWatchPanelProps) {
  const navigate = useNavigate()
  const [items, setItems] = useState<ResearchWatchItem[]>([])
  const [loading, setLoading] = useState(true)
  const [failed, setFailed] = useState('')
  const [newContent, setNewContent] = useState('')
  const [newDue, setNewDue] = useState<Dayjs | null>(null)
  const [adding, setAdding] = useState(false)
  const [busyId, setBusyId] = useState<number | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setFailed('')
    try {
      const result = await api.researchWatchItems(projectId)
      setItems(sortItems(result.items || []))
    } catch (error) {
      setFailed(error instanceof Error ? error.message : '要盯的事加载失败')
    } finally {
      setLoading(false)
    }
  }, [projectId])

  useEffect(() => {
    void load()
  }, [load])

  const add = async () => {
    const content = newContent.trim()
    if (!content) {
      message.info('先写下要盯的事')
      return
    }
    if (adding) return
    setAdding(true)
    try {
      const item = await api.researchCreateWatchItem(projectId, {
        content,
        due_date: newDue ? newDue.format('YYYY-MM-DD') : null,
      })
      setItems((prev) => sortItems([...prev, item]))
      setNewContent('')
      setNewDue(null)
      onChanged?.()
      message.success('已加到要盯的事')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '添加失败')
    } finally {
      setAdding(false)
    }
  }

  const update = async (
    id: number,
    payload: { content?: string; due_date?: string | null },
  ): Promise<boolean> => {
    if (busyId !== null) return false
    setBusyId(id)
    try {
      const updated = await api.researchUpdateWatchItem(id, payload)
      setItems((prev) => sortItems(prev.map((row) => (row.id === id ? updated : row))))
      onChanged?.()
      return true
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败')
      return false
    } finally {
      setBusyId(null)
    }
  }

  const convert = async (item: ResearchWatchItem) => {
    if (busyId !== null) return
    setBusyId(item.id)
    try {
      const result = await api.researchConvertWatchItem(item.id)
      setItems((prev) =>
        sortItems(prev.map((row) => (row.id === item.id ? result.watch_item : row))),
      )
      onChanged?.()
      message.success(result.created ? '已转成个股页判断点' : '这条已经在判断点里了')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '转判断点失败')
    } finally {
      setBusyId(null)
    }
  }

  const remove = async (item: ResearchWatchItem): Promise<boolean> => {
    if (busyId !== null) return false
    setBusyId(item.id)
    try {
      await api.researchDeleteWatchItem(item.id)
      setItems((prev) => prev.filter((row) => row.id !== item.id))
      onChanged?.()
      message.success('已删除')
      return true
    } catch (error) {
      message.error(error instanceof Error ? error.message : '删除失败')
      return false
    } finally {
      setBusyId(null)
    }
  }

  if (loading) {
    return (
      <div className="study-note-state">
        <Spin size="small" /> 加载要盯的事…
      </div>
    )
  }
  if (failed) {
    return <Alert type="error" showIcon message="要盯的事加载失败" description={failed} />
  }

  return (
    <div className="study-watch">
      <div className="study-watch-add">
        <Input
          className="study-watch-new"
          value={newContent}
          onChange={(event) => setNewContent(event.target.value)}
          onPressEnter={() => void add()}
          maxLength={500}
          placeholder="要盯的事（一行一条）"
          aria-label="新要盯的事"
        />
        <DatePicker
          className="study-watch-date"
          value={newDue}
          onChange={(value) => setNewDue(value)}
          format="YYYY-MM-DD"
          placeholder="到期日（可选）"
          allowClear
          aria-label="新要盯的事到期日"
        />
        <Button
          type="primary"
          icon={<PlusOutlined />}
          loading={adding}
          className="study-watch-add-btn"
          onClick={() => void add()}
        >
          添加
        </Button>
      </div>
      {items.length ? (
        <div className="study-watch-list">
          {items.map((item) => (
            <WatchRow
              key={item.id}
              item={item}
              busy={busyId === item.id}
              onUpdate={update}
              onDelete={remove}
              onConvert={convert}
              onOpenCheckpoint={() => navigate('/security/' + securityId + '?tab=thesis')}
            />
          ))}
        </div>
      ) : (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={
            <span className="study-empty-text">
              还没有要盯的事。一行一条，可填到期日；改内容或到期日会直接保存。
            </span>
          }
        />
      )}
      <div className="study-watch-hint">
        一行一条，可填到期日；到期会在今天页提醒。点「转成判断点」进个股页判断清单，参加自动复核。
      </div>
    </div>
  )
}
