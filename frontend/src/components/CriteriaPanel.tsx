import { useCallback, useEffect, useState } from 'react'
import { Button, InputNumber, Skeleton, Switch, message } from 'antd'
import { api } from '../api'
import type { CriterionItem, CriterionSuggestion, CriterionUpdateResult } from '../types'

const OP_SYMBOL: Record<string, string> = { gt: '>', gte: '≥', lt: '<', lte: '≤' }

/** 后端真的重扫了才说「正在重扫」：同一个值又提交一遍不会触发扫描。 */
function savedText(row: CriterionUpdateResult): string {
  return row.rescan.started || row.rescan.queued
    ? `${row.label}已更新，正在重新扫描今天的推荐`
    : `${row.label}已更新`
}

/**
 * 我的口径：哨兵按这几条标签给全市场打分。
 * 改阈值或关掉一条，今天的推荐立刻按新口径重扫一遍——不用等 18:10。
 */
export default function CriteriaPanel() {
  const [items, setItems] = useState<CriterionItem[]>([])
  const [suggestions, setSuggestions] = useState<CriterionSuggestion[]>([])
  const [baseline, setBaseline] = useState<Record<number, number>>({})
  const [loading, setLoading] = useState(true)
  const [savingId, setSavingId] = useState<number | null>(null)
  const [dismissingId, setDismissingId] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const body = await api.criteria()
      setItems(body.items)
      setSuggestions(body.suggestions)
      setBaseline(Object.fromEntries(body.items.map((row) => [row.id, row.value])))
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void load() }, [load])

  const patch = async (row: CriterionItem, payload: { value?: number; enabled?: boolean }) => {
    setSavingId(row.id)
    try {
      const updated = await api.updateCriterion(row.id, payload)
      setItems((prev) => prev.map((item) => (item.id === row.id ? updated : item)))
      setBaseline((prev) => ({ ...prev, [row.id]: updated.value }))
      message.success(savedText(updated))
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败')
    } finally {
      setSavingId(null)
    }
  }

  /** 采纳：走统一建议接口（与框架面板同一条路），改口径 + 重扫 + 升版 + 记事件。 */
  const applySuggestion = async (suggestion: CriterionSuggestion) => {
    if (!suggestion.id) return
    setSavingId(suggestion.criterion_id)
    try {
      const next = await api.adoptSuggestion(suggestion.id)
      message.success(`${suggestion.label}已更新，框架 v${next.version}`)
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败')
    } finally {
      setSavingId(null)
    }
  }

  /** 先不改：记住这条建议，冷却期内刷新也不会再出现（走统一建议接口）。 */
  const dismissSuggestion = async (suggestion: CriterionSuggestion) => {
    if (!suggestion.id) return
    setDismissingId(suggestion.id)
    try {
      await api.dismissSuggestion(suggestion.id)
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setDismissingId(null)
    }
  }

  if (loading) return <Skeleton active paragraph={{ rows: 8 }} />

  const groups = items.reduce<{ name: string; rows: CriterionItem[] }[]>((acc, row) => {
    const group = acc.find((item) => item.name === row.dimension)
    if (group) group.rows.push(row)
    else acc.push({ name: row.dimension, rows: [row] })
    return acc
  }, [])

  return (
    <div className="criteria-panel">
      {suggestions.map((suggestion) => (
        <div className="criteria-suggestion" key={suggestion.tag_key}>
          <span className="criteria-suggestion-text">{suggestion.message}</span>
          <Button
            size="small"
            autoInsertSpace={false}
            loading={savingId === suggestion.criterion_id}
            onClick={() => void applySuggestion(suggestion)}
          >
            改成 1 亿
          </Button>
          <Button
            size="small"
            type="text"
            autoInsertSpace={false}
            loading={dismissingId === suggestion.id}
            disabled={!suggestion.id}
            onClick={() => void dismissSuggestion(suggestion)}
          >
            先不改
          </Button>
        </div>
      ))}
      {groups.map((group) => (
        <section key={group.name} className="criteria-group">
          <h3>{group.name}</h3>
          {group.rows.map((row) => {
            const isAmount = row.metric === 'amount'
            return (
            <div key={row.id} className={`criteria-row${row.enabled ? '' : ' off'}`}>
              <Switch
                size="small"
                checked={row.enabled}
                loading={savingId === row.id}
                onChange={(checked) => void patch(row, { enabled: checked })}
              />
              <span className="criteria-label">{row.label}</span>
              <span className="criteria-op">{OP_SYMBOL[row.op] ?? row.op}</span>
              {/* 成交额单位是元：面板上按万显示，否则要填一串零 */}
              <InputNumber
                size="small"
                value={isAmount ? row.value / 1e4 : row.value}
                disabled={!row.enabled}
                formatter={isAmount ? (text) => (text ? `${text} 万` : '') : undefined}
                parser={
                  isAmount
                    ? (text) => {
                        // 空输入必须给 NaN：Number('') 是 0，会把阈值悄悄写成 0
                        const cleaned = (text ?? '').replace(/[^\d.-]/g, '')
                        return cleaned === '' ? Number.NaN : Number(cleaned)
                      }
                    : undefined
                }
                onChange={(value) => {
                  // 清空输入框时 parser 会给出 NaN：typeof 是 number，放过去就会写进状态
                  if (typeof value !== 'number' || !Number.isFinite(value)) return
                  const next = isAmount ? value * 1e4 : value
                  setItems((prev) => prev.map((item) => (item.id === row.id ? { ...item, value: next } : item)))
                }}
                onBlur={() => {
                  if (baseline[row.id] !== row.value) void patch(row, { value: row.value })
                }}
              />
            </div>
            )
          })}
        </section>
      ))}
    </div>
  )
}
