import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useNavigate, useParams, useSearchParams } from 'react-router-dom'
import type { TableProps } from 'antd'
import {
  Alert,
  Button,
  Card,
  Checkbox,
  Drawer,
  Empty,
  Progress,
  Segmented,
  Skeleton,
  Space,
  Table,
  Typography,
  message,
} from 'antd'
import {
  ArrowLeftOutlined,
  FileTextOutlined,
  LinkOutlined,
  PauseOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
} from '@ant-design/icons'
import { ApiError, api } from '../api'
import { date, dateTime } from '../format'
import AssistantMarkdown from '../components/AssistantMarkdown'
import StudyNoteEditor from '../components/StudyNoteEditor'
import StudyWatchPanel from '../components/StudyWatchPanel'
import { StateTag, type Tone } from '../components/StateTag'
import type {
  ResearchCollectStatus,
  ResearchMaterial,
  ResearchProject,
  ResearchStep,
} from '../types'
import {
  categoryLabel,
  categoryRank,
  collectStatusLabel,
  evidenceTone,
  parseMissingLines,
  projectStatusTone,
} from '../studyShared'

const MATERIAL_PAGE_SIZE = 10

function elapsedText(seconds: number): string {
  const safe = Math.max(0, Math.round(seconds))
  if (safe < 60) return safe + ' 秒'
  return Math.floor(safe / 60) + ' 分 ' + (safe % 60) + ' 秒'
}

function progressTone(status: string): Tone {
  if (status === 'running' || status === 'cancelling') return 'warn'
  if (status === 'success') return 'ok'
  if (status === 'failed') return 'bad'
  return 'neutral'
}

function stageState(
  st: ResearchCollectStatus,
  index: number,
): 'done' | 'current' | 'paused' | 'failed' | 'todo' {
  if (st.status === 'idle') return 'todo'
  if (st.status === 'success') return 'done'
  const current = st.steps.indexOf(st.stage)
  if (current === -1) return 'todo'
  if (index < current) return 'done'
  if (index === current) {
    if (st.status === 'failed') return 'failed'
    if (st.status === 'cancelled' || st.status === 'interrupted') return 'paused'
    return 'current'
  }
  return 'todo'
}

function fileExt(path: string): string {
  const clean = (path || '').split('?')[0]
  const index = clean.lastIndexOf('.')
  return index >= 0 ? clean.slice(index + 1).toLowerCase() : ''
}

function formatBytes(value: number): string {
  if (!value || value < 0) return '0 B'
  if (value < 1024) return value + ' B'
  if (value < 1024 * 1024) return (value / 1024).toFixed(1) + ' KB'
  return (value / 1024 / 1024).toFixed(1) + ' MB'
}

const IMAGE_EXTS = ['png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp']
const VIDEO_EXTS = ['mp4', 'webm', 'ogg', 'mov']
const TEXT_EXTS = ['txt', 'csv', 'srt', 'tsv', 'json', 'log']

/** 附件（导入到 data/research/ 的文件）：站内看图片/视频/Markdown/文本，其他给下载。 */
function MaterialAttachment({ material }: { material: ResearchMaterial }) {
  const ext = fileExt(material.file_path)
  const inlineUrl = api.researchMaterialFileUrl(material.id)
  const downloadUrl = api.researchMaterialFileUrl(material.id, true)
  const isImage = IMAGE_EXTS.includes(ext)
  const isVideo = VIDEO_EXTS.includes(ext)
  const isMarkdown = ext === 'md' || ext === 'markdown'
  const isText = TEXT_EXTS.includes(ext)
  const asText = isMarkdown || isText
  const [text, setText] = useState('')
  const [textError, setTextError] = useState('')
  const [textLoading, setTextLoading] = useState(false)

  useEffect(() => {
    if (!asText) return
    let alive = true
    setTextLoading(true)
    setText('')
    setTextError('')
    fetch(inlineUrl, { credentials: 'same-origin' })
      .then(async (response) => {
        if (!response.ok) throw new Error('附件打不开（' + response.status + '）')
        return response.text()
      })
      .then((body) => {
        if (alive) setText(body)
      })
      .catch((err) => {
        if (alive) setTextError(err instanceof Error ? err.message : '附件打不开')
      })
      .finally(() => {
        if (alive) setTextLoading(false)
      })
    return () => {
      alive = false
    }
  }, [inlineUrl, asText])

  return (
    <div className="study-reader-attachment">
      <div className="study-reader-attachment-actions">
        <a className="study-reader-link" href={inlineUrl} target="_blank" rel="noreferrer">
          <FileTextOutlined /> 打开附件
        </a>
        <a className="study-reader-link" href={downloadUrl} download>
          <LinkOutlined /> 下载附件
        </a>
        <span className="study-reader-file">
          {material.file_path}
          {material.size_bytes ? ' · ' + formatBytes(material.size_bytes) : ''}
        </span>
      </div>
      {isImage ? <img className="study-reader-image" src={inlineUrl} alt={material.title} /> : null}
      {isVideo ? <video className="study-reader-video" src={inlineUrl} controls preload="metadata" /> : null}
      {asText ? (
        textLoading ? (
          <Skeleton active paragraph={{ rows: 6 }} />
        ) : textError ? (
          <Alert type="error" showIcon message="附件打不开" description={textError} />
        ) : isMarkdown ? (
          <MaterialContent content={text} />
        ) : (
          <pre className="study-reader-text">{text}</pre>
        )
      ) : null}
      {!isImage && !isVideo && !asText ? (
        <div className="study-muted study-reader-empty">
          这类文件（{ext || '未知格式'}）请在站内下载后查看；点击上面的「下载附件」保存。
        </div>
      ) : null}
    </div>
  )
}

/** 资料正文：行情 / 财报 / 同业这类是 JSON，排成缩进文本；其余按站内 Markdown 渲染。 */
function MaterialContent({ content }: { content: string }) {
  const trimmed = content.trim()
  if (trimmed.startsWith('{') || trimmed.startsWith('[')) {
    try {
      const pretty = JSON.stringify(JSON.parse(trimmed), null, 2)
      return <pre className="study-reader-json">{pretty}</pre>
    } catch {
      // 不是合法 JSON 就按普通文本 / Markdown 渲染
    }
  }
  return <AssistantMarkdown content={content} />
}

/**
 * 研究项目页（/study/:securityId）：按标的进入同一个项目（没有就建），
 * 展示收集进度与暂停、步骤清单、资料库与「还没查到」清单。
 * 从「深入研究」按钮进来时带 ?collect=1：这一下点击就是批准，直接发起收集，不再弹确认框。
 */
export default function StudyProjectPage() {
  const navigate = useNavigate()
  const params = useParams()
  const [searchParams] = useSearchParams()
  const securityId = Number(params.securityId)
  const initialQueryRef = useRef({
    collect: searchParams.get('collect') === '1',
    from: searchParams.get('from') || '',
  })

  const [project, setProject] = useState<ResearchProject | null>(null)
  const [steps, setSteps] = useState<ResearchStep[]>([])
  const [materials, setMaterials] = useState<ResearchMaterial[]>([])
  const [status, setStatus] = useState<ResearchCollectStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [refreshing, setRefreshing] = useState(false)
  const [starting, setStarting] = useState(false)
  const [cancelling, setCancelling] = useState(false)
  const [tab, setTab] = useState<'steps' | 'materials' | 'notes' | 'watch'>('steps')
  const [categoryFilter, setCategoryFilter] = useState('all')
  const [page, setPage] = useState(1)
  const [statusFetchedAt, setStatusFetchedAt] = useState(() => Date.now())
  const [, setClock] = useState(0)

  const [readingId, setReadingId] = useState<number | null>(null)
  const [reading, setReading] = useState<ResearchMaterial | null>(null)
  const [readingLoading, setReadingLoading] = useState(false)
  const [readingError, setReadingError] = useState('')

  const [narrow, setNarrow] = useState(() =>
    typeof window !== 'undefined' && window.matchMedia('(max-width: 720px)').matches,
  )

  const lastNewCountRef = useRef(0)

  useEffect(() => {
    const mq = window.matchMedia('(max-width: 720px)')
    const onChange = () => setNarrow(mq.matches)
    mq.addEventListener('change', onChange)
    return () => mq.removeEventListener('change', onChange)
  }, [])

  const refreshAll = useCallback(async (pid: number, quiet = true) => {
    if (!quiet) setRefreshing(true)
    try {
      const [p, st, mat, stp] = await Promise.all([
        api.researchProject(pid),
        api.researchCollectStatus(pid),
        api.researchMaterials(pid),
        api.researchSteps(pid),
      ])
      setProject(p)
      setStatus(st)
      setMaterials(mat.items)
      setSteps(stp.items)
      setStatusFetchedAt(Date.now())
      lastNewCountRef.current = st.new_count
    } catch (err) {
      if (!quiet) message.error(err instanceof Error ? err.message : '刷新失败')
    } finally {
      if (!quiet) setRefreshing(false)
    }
  }, [])

  // 进入项目：已有就返回已有，没有就新建；从「深入研究」进来时直接发起收集。
  useEffect(() => {
    let alive = true
    if (!Number.isFinite(securityId) || securityId <= 0) {
      setError('地址里的标的编号不对')
      setLoading(false)
      return
    }
    const boot = async () => {
      setLoading(true)
      setError('')
      try {
        const from = initialQueryRef.current.from
        const entered = await api.researchEnterProject({
          security_id: securityId,
          created_from: from === 'deep_research' ? 'deep_research' : 'manual',
        })
        if (!alive) return
        setProject(entered)
        const [stp, mat, st] = await Promise.all([
          api.researchSteps(entered.id),
          api.researchMaterials(entered.id),
          api.researchCollectStatus(entered.id),
        ])
        if (!alive) return
        setSteps(stp.items)
        setMaterials(mat.items)
        setStatus(st)
        setStatusFetchedAt(Date.now())
        lastNewCountRef.current = st.new_count
        setTab(stp.items.length || !mat.items.length ? 'steps' : 'materials')

        if (initialQueryRef.current.collect) {
          try {
            await api.researchStartCollect(entered.id)
            message.success('资料收集已开始')
          } catch (err) {
            if (!(err instanceof ApiError && err.status === 409)) {
              message.error(err instanceof Error ? err.message : '发起资料收集失败')
            }
          }
          if (!alive) return
          // 收集可能秒级结束：这里整组刷新 status / project / materials / steps
          await refreshAll(entered.id)
          if (!alive) return
          // 去掉 ?collect=1，刷新页面不会再次自动发起新一轮收集
          navigate('/study/' + securityId, { replace: true })
        }
      } catch (err) {
        if (!alive) return
        setError(err instanceof Error ? err.message : '打开研究项目失败')
      } finally {
        if (alive) setLoading(false)
      }
    }
    void boot()
    return () => {
      alive = false
    }
  }, [securityId, navigate, refreshAll])

  // 收集进行中：每 2 秒拉一次进度，有新资料入库就同步刷新资料库与项目计数
  useEffect(() => {
    if (!project?.id || !status?.running) return
    let stopped = false
    const pid = project.id
    const tick = async () => {
      try {
        const st = await api.researchCollectStatus(pid)
        if (stopped) return
        setStatus(st)
        setStatusFetchedAt(Date.now())
        if (st.new_count !== lastNewCountRef.current) {
          lastNewCountRef.current = st.new_count
          void refreshAll(pid)
        }
        if (!st.running) {
          void refreshAll(pid)
        }
      } catch {
        // 单次轮询失败不打扰：任务还在后台跑，下一轮会补上
      }
    }
    const timer = window.setInterval(() => {
      void tick()
    }, 2000)
    return () => {
      stopped = true
      window.clearInterval(timer)
    }
  }, [project?.id, status?.running, refreshAll])

  // 进度卡上的用时每秒走一格
  useEffect(() => {
    if (!status?.running) return
    const timer = window.setInterval(() => setClock((value) => value + 1), 1000)
    return () => window.clearInterval(timer)
  }, [status?.running])

  const refreshProject = useCallback(() => {
    if (!project?.id) return
    void api
      .researchProject(project.id)
      .then(setProject)
      .catch(() => undefined)
  }, [project?.id])

  const startCollect = async () => {
    if (!project || starting) return
    setStarting(true)
    try {
      await api.researchStartCollect(project.id)
      message.success('资料收集已开始')
      await refreshAll(project.id)
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        message.info(err.message)
        await refreshAll(project.id)
      } else {
        message.error(err instanceof Error ? err.message : '发起资料收集失败')
      }
    } finally {
      setStarting(false)
    }
  }

  const pauseCollect = async () => {
    if (!project || cancelling) return
    setCancelling(true)
    try {
      await api.researchCancelCollect(project.id)
      message.success('已请求暂停，当前步骤结束后退出')
      await refreshAll(project.id)
    } catch (err) {
      message.error(err instanceof Error ? err.message : '暂停失败')
      await refreshAll(project.id)
    } finally {
      setCancelling(false)
    }
  }

  const toggleStep = async (step: ResearchStep) => {
    const next = !step.done
    setSteps((prev) => prev.map((row) => (row.id === step.id ? { ...row, done: next } : row)))
    try {
      const updated = await api.researchUpdateStep(step.id, { done: next })
      setSteps((prev) => prev.map((row) => (row.id === step.id ? updated : row)))
      if (project) {
        const fresh = await api.researchProject(project.id)
        setProject(fresh)
      }
    } catch (err) {
      setSteps((prev) => prev.map((row) => (row.id === step.id ? step : row)))
      message.error(err instanceof Error ? err.message : '保存步骤状态失败')
    }
  }

  const openMaterial = async (material: ResearchMaterial) => {
    setReadingId(material.id)
    setReading(null)
    setReadingError('')
    setReadingLoading(true)
    try {
      setReading(await api.researchMaterial(material.id))
    } catch (err) {
      setReadingError(err instanceof Error ? err.message : '资料打不开')
    } finally {
      setReadingLoading(false)
    }
  }

  const closeMaterial = () => {
    setReadingId(null)
    setReading(null)
    setReadingError('')
    setReadingLoading(false)
  }

  const missingLines = useMemo(() => parseMissingLines(project?.missing_note), [project?.missing_note])

  const categoryOptions = useMemo(() => {
    const counts = new Map<string, number>()
    for (const item of materials) counts.set(item.category, (counts.get(item.category) || 0) + 1)
    const ordered = [...counts.keys()].sort((a, b) => categoryRank(a) - categoryRank(b))
    return [
      { label: '全部 ' + materials.length, value: 'all' },
      ...ordered.map((category) => {
        const sample = materials.find((item) => item.category === category)
        return {
          label: categoryLabel(category, sample?.category_label) + ' ' + (counts.get(category) || 0),
          value: category,
        }
      }),
    ]
  }, [materials])

  const filteredMaterials = useMemo(() => {
    if (categoryFilter === 'all') return materials
    return materials.filter((item) => item.category === categoryFilter)
  }, [materials, categoryFilter])

  const stepColumns: TableProps<ResearchStep>['columns'] = [
    {
      title: '#',
      dataIndex: 'position',
      width: 56,
      render: (_value, _row, index) => index + 1,
    },
    {
      title: '要回答的问题',
      dataIndex: 'question',
      width: 260,
      render: (value: string) => <span className="study-step-question">{value}</span>,
    },
    {
      title: '看哪份材料',
      dataIndex: 'material_hint',
      width: 190,
      render: (value: string) => value || '—',
    },
    {
      title: '去哪查',
      dataIndex: 'source_hint',
      width: 140,
      render: (value: string) => value || '—',
    },
    {
      title: '怎么判过关',
      dataIndex: 'pass_criteria',
      width: 210,
      render: (value: string) => value || '—',
    },
    {
      title: '已搞定',
      dataIndex: 'done',
      width: 86,
      render: (_value, row) => (
        <Checkbox
          checked={row.done}
          aria-label={'标记步骤已搞定：' + row.question}
          onChange={() => void toggleStep(row)}
        />
      ),
    },
  ]

  const materialColumns: TableProps<ResearchMaterial>['columns'] = [
    {
      title: '资料标题',
      dataIndex: 'title',
      width: 260,
      render: (_value, row) => (
        <button type="button" className="study-material-link" onClick={() => void openMaterial(row)}>
          {row.title}
        </button>
      ),
    },
    {
      title: '分类',
      dataIndex: 'category',
      width: 96,
      render: (_value, row) => categoryLabel(row.category, row.category_label),
    },
    {
      title: '来源',
      dataIndex: 'source',
      width: 140,
      ellipsis: true,
      render: (value: string) => value || '—',
    },
    {
      title: '抓取时间',
      dataIndex: 'fetched_at',
      width: 128,
      render: (value: string | null) => date(value),
    },
    {
      title: '标记',
      dataIndex: 'evidence_level',
      width: 84,
      render: (_value, row) => (
        <StateTag tone={evidenceTone(row.evidence_level)}>{row.evidence_label}</StateTag>
      ),
    },
    {
      title: '原文',
      dataIndex: 'url',
      width: 110,
      render: (_value, row) =>
        row.url ? (
          <a href={row.url} target="_blank" rel="noreferrer" onClick={(event) => event.stopPropagation()}>
            <LinkOutlined /> 原文
          </a>
        ) : (
          '—'
        ),
    },
    {
      title: '阅读',
      dataIndex: 'id',
      width: 76,
      render: (_value, row) => (
        <Button type="link" size="small" className="study-read-btn" onClick={() => void openMaterial(row)}>
          阅读
        </Button>
      ),
    },
  ]

  const security = project?.security ?? null
  const totalStages = status?.total || status?.steps.length || 0
  const percent =
    status?.status === 'success'
      ? 100
      : totalStages
        ? Math.min(100, Math.round(((status?.step || 0) / totalStages) * 100))
        : 0
  const elapsed = status
    ? status.running
      ? status.elapsed_seconds + Math.max(0, Math.floor((Date.now() - statusFetchedAt) / 1000))
      : status.elapsed_seconds
    : 0
  const progressStatus =
    status?.status === 'success' ? 'success' : status?.status === 'failed' ? 'exception' : status?.running ? 'active' : 'normal'
  const doneSteps = steps.filter((step) => step.done).length
  const readingSeed = readingId != null ? materials.find((item) => item.id === readingId) ?? null : null
  const readerData = reading ?? readingSeed
  const readerTitle = readerData?.title ?? '资料阅读'

  return (
    <div className="study-page">
      {loading ? (
        <Card className="workspace-card study-list-card">
          <Skeleton active paragraph={{ rows: 8 }} />
        </Card>
      ) : error ? (
        <Card className="workspace-card study-list-card">
          <Alert
            type="error"
            showIcon
            message="打不开研究项目"
            description={error}
            action={
              <Button onClick={() => navigate('/study')}>返回研究列表</Button>
            }
          />
        </Card>
      ) : project ? (
        <>
          <div className="study-head">
            <div className="study-head-row">
              <Button
                type="text"
                icon={<ArrowLeftOutlined />}
                className="back-button"
                onClick={() => navigate('/study')}
              >
                返回
              </Button>
              <Space size={8} wrap>
                <Button icon={<ReloadOutlined />} loading={refreshing} onClick={() => void refreshAll(project.id, false)}>
                  刷新
                </Button>
                {status?.running ? (
                  <Button
                    icon={<PauseOutlined />}
                    loading={cancelling}
                    disabled={Boolean(status.cancelling)}
                    onClick={() => void pauseCollect()}
                  >
                    {status.cancelling ? '正在停止…' : '暂停'}
                  </Button>
                ) : (
                  <Button
                    type={status?.status === 'success' ? 'default' : 'primary'}
                    icon={<PlayCircleOutlined />}
                    loading={starting}
                    onClick={() => void startCollect()}
                  >
                    {status?.status === 'idle'
                      ? '开始收集'
                      : status?.status === 'success'
                        ? '再收集一轮'
                        : '继续收集'}
                  </Button>
                )}
                <Button
                  icon={<FileTextOutlined />}
                  onClick={() => navigate('/security/' + project.security_id)}
                >
                  看个股
                </Button>
              </Space>
            </div>
            <div className="study-title-row">
              <Typography.Title level={2} className="study-name">
                {security?.name || '研究项目'}
              </Typography.Title>
              <span className="study-code">
                {security?.symbol || ''}
                {security?.industry ? ' · ' + security.industry : ''}
              </span>
              <StateTag tone={projectStatusTone(project.status)}>{project.status_label}</StateTag>
            </div>
          </div>

          <div className="study-layout">
            <div className="study-main">
              <Card className="workspace-card study-progress-card" title="资料收集进度">
                <div className="study-progress-body">
                  {!status || status.status === 'idle' ? (
                    <div className="study-progress-idle">
                      还没有收集过资料。点「开始收集」后，后台会自动收集公开公告、财报、行情、行业同业与指数；拿不到的写进「还没查到」。
                    </div>
                  ) : (
                    <>
                      <Progress
                        percent={percent}
                        status={progressStatus}
                        showInfo={false}
                        aria-label="资料收集进度"
                      />
                      <div className="study-progress-meta">
                        <StateTag tone={progressTone(status.status)}>
                          {collectStatusLabel(status.status)}
                        </StateTag>
                        <span className="study-progress-stage">
                          {status.stage || '准备'}
                          {totalStages ? ' · 阶段 ' + Math.min(status.step, totalStages) + '/' + totalStages : ''}
                        </span>
                        <span>用时 {elapsedText(elapsed)}</span>
                        {status.updated_at ? (
                          <span className="study-progress-time">更新于 {dateTime(status.updated_at)}</span>
                        ) : null}
                      </div>
                      <div className="study-progress-detail">{status.detail || '—'}</div>
                      <div className="study-progress-counts">
                        <span>新增 <b>{status.new_count}</b> 份</span>
                        <span>跳过（已存在） <b>{status.skipped_count}</b> 份</span>
                        <span className="study-progress-missing">还没查到 <b>{status.missing_count}</b> 项</span>
                      </div>
                      {status.steps.length ? (
                        <ol className="study-stages" aria-label="收集阶段">
                          {status.steps.map((label, index) => {
                            const state = stageState(status, index)
                            return (
                              <li key={label + '-' + index} className={'study-stage study-stage--' + state}>
                                {label}
                              </li>
                            )
                          })}
                        </ol>
                      ) : null}
                    </>
                  )}
                </div>
              </Card>

              <Card
                className="workspace-card study-missing-card"
                title={'还没查到' + (missingLines.length ? ' · ' + missingLines.length + ' 项' : '')}
              >
                {missingLines.length ? (
                  <ul className="study-missing-list">
                    {missingLines.map((line, index) => (
                      <li key={line.text + '-' + index}>
                        {line.auto ? <StateTag tone="warn">没核到</StateTag> : <StateTag tone="neutral">备注</StateTag>}
                        <span>{line.text}</span>
                      </li>
                    ))}
                  </ul>
                ) : (
                  <div className="study-muted">
                    {status?.status === 'idle'
                      ? '还没开始收集；收集完成后这里会列出没查到的资料。'
                      : '这轮收集没有记下缺口。'}
                  </div>
                )}
              </Card>

              <div className="study-tabs-scroll">
                <Segmented
                  className="study-tabs"
                  value={tab}
                  onChange={(value) =>
                    setTab(value as 'steps' | 'materials' | 'notes' | 'watch')
                  }
                  options={[
                    { label: '步骤 ' + doneSteps + '/' + steps.length, value: 'steps' },
                    { label: '资料库 ' + materials.length, value: 'materials' },
                    { label: '笔记', value: 'notes' },
                    { label: '要盯的事 ' + (project.counts?.watch_items ?? 0), value: 'watch' },
                  ]}
                />
              </div>

              {tab === 'steps' ? (
                <Card className="workspace-card study-content-card">
                  {steps.length ? (
                    <Table<ResearchStep>
                      className="study-table"
                      rowKey="id"
                      size="small"
                      columns={stepColumns}
                      dataSource={steps}
                      pagination={false}
                      scroll={{ x: 940 }}
                    />
                  ) : (
                    <Empty
                      image={Empty.PRESENTED_IMAGE_SIMPLE}
                      description={
                        <span className="study-empty-text">
                          还没有步骤清单。研究步骤会在后续批次按资料生成，现在可以先切到「资料库」查看已收集的资料。
                        </span>
                      }
                    />
                  )}
                </Card>
              ) : tab === 'materials' ? (
                <Card className="workspace-card study-content-card">
                  {materials.length ? (
                    <>
                      <div className="study-filter-scroll">
                        <Segmented
                          className="study-filter"
                          value={categoryFilter}
                          onChange={(value) => {
                            setCategoryFilter(String(value))
                            setPage(1)
                          }}
                          options={categoryOptions}
                        />
                      </div>
                      <Table<ResearchMaterial>
                        className="study-table"
                        rowKey="id"
                        size="small"
                        columns={materialColumns}
                        dataSource={filteredMaterials}
                        pagination={{
                          current: page,
                          pageSize: MATERIAL_PAGE_SIZE,
                          showSizeChanger: false,
                          hideOnSinglePage: true,
                          onChange: (next) => setPage(next),
                        }}
                        scroll={{ x: 920 }}
                      />
                    </>
                  ) : (
                    <Empty
                      image={Empty.PRESENTED_IMAGE_SIMPLE}
                      description={
                        <span className="study-empty-text">
                          {status?.running
                            ? '正在收集资料，收到的公告、财报、行情、行业同业与指数会逐条出现在这里。'
                            : '还没有资料。点「开始收集」自动收集公开资料；拿不到的会写进「还没查到」。'}
                        </span>
                      }
                    />
                  )}
                </Card>
              ) : tab === 'notes' ? (
                <Card className="workspace-card study-content-card study-note-card">
                  <StudyNoteEditor
                    key={project.id}
                    projectId={project.id}
                    stepCount={steps.length}
                    onChanged={refreshProject}
                  />
                </Card>
              ) : (
                <Card className="workspace-card study-content-card study-watch-card">
                  <StudyWatchPanel
                    key={project.id}
                    projectId={project.id}
                    securityId={project.security_id}
                    onChanged={refreshProject}
                  />
                </Card>
              )}
            </div>

            <aside className="study-side">
              <Card className="workspace-card study-side-card" title="项目概况">
                <dl className="study-facts">
                  <div>
                    <dt>资料</dt>
                    <dd>{materials.length} 份</dd>
                  </div>
                  <div>
                    <dt>步骤</dt>
                    <dd>{doneSteps}/{steps.length}</dd>
                  </div>
                  <div>
                    <dt>还没查到</dt>
                    <dd>{missingLines.length} 项</dd>
                  </div>
                  <div>
                    <dt>最近收集</dt>
                    <dd>{status?.updated_at ? dateTime(status.updated_at) : '—'}</dd>
                  </div>
                  <div>
                    <dt>上次研究</dt>
                    <dd>{dateTime(project.last_researched_at)}</dd>
                  </div>
                  <div>
                    <dt>下次复核</dt>
                    <dd>{project.next_review_date || '未定'}</dd>
                  </div>
                </dl>
                <Space direction="vertical" size={8} className="study-side-actions">
                  <Button block onClick={() => navigate('/security/' + project.security_id)}>
                    看个股页
                  </Button>
                  <Button block onClick={() => navigate('/security/' + project.security_id + '?tab=overview')}>
                    看研报
                  </Button>
                </Space>
              </Card>
            </aside>
          </div>

          <Drawer
            open={readingId != null}
            onClose={closeMaterial}
            placement="right"
            size={narrow ? '100%' : 720}
            rootClassName="study-material-drawer"
            title={readerTitle}
          >
            <div className="study-reader">
              {readingLoading ? (
                <Skeleton active paragraph={{ rows: 8 }} />
              ) : readingError ? (
                <Alert type="error" showIcon message="资料打不开" description={readingError} />
              ) : readerData ? (
                <>
                  <div className="study-reader-meta">
                    <StateTag tone="neutral">{categoryLabel(readerData.category, readerData.category_label)}</StateTag>
                    <StateTag tone={evidenceTone(readerData.evidence_level)}>{readerData.evidence_label}</StateTag>
                    {readerData.user_provided ? <StateTag tone="neutral">你自己提供</StateTag> : null}
                    {readerData.source ? <span>{readerData.source}</span> : null}
                    <span>{dateTime(readerData.fetched_at)}</span>
                  </div>
                  {readerData.url ? (
                    <a className="study-reader-link" href={readerData.url} target="_blank" rel="noreferrer">
                      <LinkOutlined /> 打开原文
                    </a>
                  ) : null}
                  {readerData.content ? (
                    <MaterialContent content={readerData.content} />
                  ) : readerData.file_path ? (
                    <MaterialAttachment material={readerData} />
                  ) : (
                    <div className="study-muted study-reader-empty">
                      {readerData.url
                        ? '这份资料登记了标题、来源与原文链接，正文请点上面的「打开原文」查看。'
                        : '这份资料没有正文内容。'}
                    </div>
                  )}
                  {readerData.sha256 ? (
                    <div className="study-reader-file">指纹：{readerData.sha256.slice(0, 16)}…</div>
                  ) : null}
                </>
              ) : null}
            </div>
          </Drawer>
        </>
      ) : null}
    </div>
  )
}
