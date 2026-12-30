import { useCallback, useEffect, useState } from 'react'
import { Empty, Popover, Skeleton, message } from 'antd'
import { api } from '../api'
import { dateTime } from '../format'
import type {
  FrameworkCandidate,
  FrameworkData,
  FrameworkLayer,
  FrameworkLookbackItem,
  FrameworkRule,
  FrameworkSuggestion,
} from '../types'

const SOURCE_CLASS: Record<string, string> = {
  '你的口径': 'mine',
  '已采纳': 'adopted',
  '从交易学到': 'learned',
  '系统默认': 'default',
}

const SUGGESTION_SOURCE_CLASS: Record<string, string> = {
  criteria: 'mine',
  training: 'adopted',
  candidate: 'learned',
}

function sourceClass(source: string) {
  return SOURCE_CLASS[source] ?? 'default'
}

/** 一条规则：编号 + 标题 + 来源徽标 + 更新时间，下面是规则原文（只读）。 */
function RuleRow({ item }: { item: FrameworkRule }) {
  return (
    <li className="framework-rule">
      <div className="framework-rule-line">
        <span className="framework-rule-id">{item.id}</span>
        <span className="framework-rule-title">{item.title}</span>
        <span className={`framework-source ${sourceClass(item.source)}`}>{item.source}</span>
        <span className="framework-rule-detail">{item.detail}</span>
      </div>
      {item.updated_at ? <span className="framework-rule-time">{dateTime(item.updated_at)}</span> : null}
    </li>
  )
}

function LayerCard({ layer }: { layer: FrameworkLayer }) {
  return (
    <section className={`framework-layer framework-layer-${layer.key}`}>
      <header className="framework-layer-head">
        <span className="framework-layer-title">{layer.title}</span>
        <span className="framework-layer-count">{layer.count} 条</span>
      </header>
      {layer.items.length ? (
        <ul className="framework-rules">
          {layer.items.map((item) => (
            <RuleRow key={item.id} item={item} />
          ))}
        </ul>
      ) : (
        <div className="framework-layer-empty">暂无生效条目</div>
      )}
    </section>
  )
}

/** 旧的待确认候选只读弹层：由统一建议列表取代，函数保留不再渲染。 */
// eslint-disable-next-line @typescript-eslint/no-unused-vars -- 旧候选弹层保留待清理，当前不再渲染
function CandidateList({ items }: { items: FrameworkCandidate[] }) {
  return (
    <div className="framework-candidates-pop">
      {items.map((item) => (
        <div key={item.id} className="framework-candidate">
          <div className="framework-candidate-text">{item.text}</div>
          <div className="framework-candidate-meta">
            候选 #{item.id} · 来自助理 · {dateTime(item.created_at)}
          </div>
        </div>
      ))}
    </div>
  )
}

/** 统一待确认建议：口径建议 / 训练场草案 / 助理候选；只有点采纳才改真源。 */
function SuggestionList({
  items,
  busy,
  onAdopt,
  onDismiss,
}: {
  items: FrameworkSuggestion[]
  busy: string | null
  onAdopt: (item: FrameworkSuggestion) => void
  onDismiss: (item: FrameworkSuggestion) => void
}) {
  return (
    <div className="framework-suggestions-pop">
      {items.map((item) => (
        <div key={item.id} className="framework-suggestion">
          <div className="framework-suggestion-head">
            <span className={`framework-source ${SUGGESTION_SOURCE_CLASS[item.source] ?? 'default'}`}>
              {item.source_label}
            </span>
            <span className="framework-suggestion-title">{item.title}</span>
          </div>
          <div className="framework-suggestion-detail">{item.detail}</div>
          <div className="framework-suggestion-meta">
            {item.sample} · {item.effect}
          </div>
          {item.evidence.length > 0 || item.event_ids.length > 0 ? (
            <div className="framework-suggestion-evidence">
              {item.evidence.length > 0 ? `证据：${item.evidence.join('；')}` : '证据'}
              {item.event_ids.length > 0
                ? `（事件 ${item.event_ids.map((id) => `#${id}`).join('、')}）`
                : ''}
            </div>
          ) : null}
          <div className="framework-suggestion-acts">
            <button
              type="button"
              className="my-act primary"
              disabled={busy === item.id}
              onClick={() => onAdopt(item)}
            >
              采纳
            </button>
            <button
              type="button"
              className="my-act"
              disabled={busy === item.id}
              onClick={() => onDismiss(item)}
            >
              不要
            </button>
          </div>
        </div>
      ))}
    </div>
  )
}

/** 近 90 天回看弹层：按层分组列每条现行规则的事实回看（只读）。 */
function LookbackList({ items }: { items: FrameworkLookbackItem[] }) {
  const groups: Array<{ layer: string; items: FrameworkLookbackItem[] }> = []
  for (const item of items) {
    const last = groups[groups.length - 1]
    if (last && last.layer === item.layer) last.items.push(item)
    else groups.push({ layer: item.layer, items: [item] })
  }
  return (
    <div className="framework-lookback-pop">
      {groups.map((group) => (
        <div key={group.layer} className="framework-lookback-group">
          <div className="framework-lookback-layer">{group.layer}</div>
          <ul className="framework-lookback-list">
            {group.items.map((item) => (
              <li key={item.id} className="framework-lookback-item">
                <div className="framework-lookback-head">
                  <span className="framework-rule-id">{item.id}</span>
                  <span className="framework-lookback-title">{item.title}</span>
                </div>
                <div className="framework-lookback-text">{item.text}</div>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </div>
  )
}

/** 我的 · 框架：当前生效标准的只读快照 + 待确认建议的确认闭环。 */
export default function FrameworkPanel() {
  const [data, setData] = useState<FrameworkData | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      setData(await api.framework())
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const decide = async (item: FrameworkSuggestion, action: 'adopt' | 'dismiss') => {
    if (busy) return
    setBusy(item.id)
    try {
      const next =
        action === 'adopt'
          ? await api.adoptSuggestion(item.id)
          : await api.dismissSuggestion(item.id)
      setData(next)
      message.success(action === 'adopt' ? `已采纳，框架 v${next.version}` : '已记下')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setBusy(null)
    }
  }

  if (loading) return <Skeleton active />
  if (!data) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="框架加载不出来" />
  const counts = data.layers.map((layer) => `${layer.title} ${layer.count}`).join(' · ')
  return (
    <div className="framework-panel">
      <div className="framework-head">
        <div className="framework-head-main">
          <span className="framework-version">框架 v{data.version}</span>
          <span className="framework-head-sep">·</span>
          <span className="framework-generated">生成于 {dateTime(data.created_at)}</span>
        </div>
        <div className="framework-head-side">
          <Popover
            trigger="click"
            placement="bottomRight"
            rootClassName="framework-pop"
            content={<LookbackList items={data.lookback?.items ?? []} />}
          >
            <button type="button" className="framework-lookback-btn">
              近 {data.lookback?.window_days ?? 90} 天回看
            </button>
          </Popover>
          {data.suggestions.length > 0 && (
            <Popover
              trigger="click"
              placement="bottomRight"
              rootClassName="framework-pop"
              content={
                <SuggestionList
                  items={data.suggestions}
                  busy={busy}
                  onAdopt={(item) => void decide(item, 'adopt')}
                  onDismiss={(item) => void decide(item, 'dismiss')}
                />
              }
            >
              <button type="button" className="framework-candidates-btn">
                待确认建议 {data.suggestions.length}
              </button>
            </Popover>
          )}
          <span className="framework-counts">{counts}</span>
        </div>
      </div>
      <div className="framework-grid">
        {data.layers.map((layer) => (
          <LayerCard key={layer.key} layer={layer} />
        ))}
      </div>
    </div>
  )
}
