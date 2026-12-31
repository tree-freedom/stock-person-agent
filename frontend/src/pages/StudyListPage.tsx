import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { Button, Card, Empty, Skeleton, Space } from 'antd'
import { ReloadOutlined } from '@ant-design/icons'
import { api } from '../api'
import { dateTime } from '../format'
import { StateTag } from '../components/StateTag'
import type { ResearchProject } from '../types'
import { parseMissingLines, projectStatusTone } from '../studyShared'

/**
 * 研究项目列表（/study）：每只正在研究的票一张卡，显示资料份数、步骤完成度与上次研究时间。
 * 点卡片进入同一个研究项目页（/study/:securityId）；空态引导去找股或今天页挑一只。
 */
export default function StudyListPage() {
  const navigate = useNavigate()
  const [projects, setProjects] = useState<ResearchProject[]>([])
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState('')

  const load = useCallback(async (quiet = false) => {
    if (quiet) setRefreshing(true)
    else setLoading(true)
    setError('')
    try {
      const payload = await api.researchProjects()
      setProjects(payload.items)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载研究项目失败')
    } finally {
      setLoading(false)
      setRefreshing(false)
    }
  }, [])

  useEffect(() => {
    void load()
  }, [load])

  const open = (project: ResearchProject) => {
    navigate('/study/' + project.security_id)
  }

  return (
    <div className="study-page">
      <div className="study-head">
        <div className="study-head-row">
          <div>
            <h2 className="study-title">研究项目</h2>
            <p className="study-sub">
              {loading ? '正在加载…' : projects.length ? '共 ' + projects.length + ' 只正在研究' : '还没有研究项目'}
            </p>
          </div>
          <Space size={8} wrap>
            <Button icon={<ReloadOutlined />} loading={refreshing} onClick={() => void load(true)}>
              刷新
            </Button>
            <Button type="primary" onClick={() => navigate('/discover')}>
              去挑一只
            </Button>
          </Space>
        </div>
      </div>

      {loading ? (
        <Card className="workspace-card study-list-card">
          <Skeleton active paragraph={{ rows: 5 }} />
        </Card>
      ) : error ? (
        <Card className="workspace-card study-list-card">
          <div className="study-error-block">
            <span>{error}</span>
            <Button onClick={() => void load()}>重试</Button>
          </div>
        </Card>
      ) : !projects.length ? (
        <Card className="workspace-card study-empty-card">
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description={
              <span className="study-empty-text">
                还没有研究项目。在「找股」或「今天」里点「深入研究」，或者在个股页点「研究资料」，就会为这只票建立研究项目并开始收集公开资料。
              </span>
            }
          >
            <Space wrap>
              <Button type="primary" onClick={() => navigate('/discover')}>
                去「找股」挑一只
              </Button>
              <Button onClick={() => navigate('/')}>去「今天」看看</Button>
            </Space>
          </Empty>
        </Card>
      ) : (
        <div className="study-grid">
          {projects.map((project) => {
            const security = project.security
            const missingCount = parseMissingLines(project.missing_note).length
            const collecting = project.status === 'collecting'
            return (
              <button
                key={project.id}
                type="button"
                className="study-card"
                onClick={() => open(project)}
                aria-label={'打开 ' + (security?.name || '研究项目') + ' 的研究项目'}
              >
                <div className="study-card-head">
                  <div className="study-card-name">
                    <strong>{security?.name || '未命名标的'}</strong>
                    <span>
                      {security?.symbol || ''}
                      {security?.industry ? ' · ' + security.industry : ''}
                    </span>
                  </div>
                  <StateTag tone={collecting ? 'warn' : projectStatusTone(project.status)}>
                    {collecting ? '收集中' : project.status_label}
                  </StateTag>
                </div>
                <div className="study-card-stats">
                  <span>资料 <b>{project.counts.materials}</b> 份</span>
                  <span>步骤 <b>{project.counts.steps_done}/{project.counts.steps_total}</b></span>
                  {missingCount ? <span className="study-card-warn">还没查到 <b>{missingCount}</b> 项</span> : null}
                </div>
                <div className="study-card-meta">
                  <span>上次研究 {dateTime(project.last_researched_at)}</span>
                  <span>下次复核 {project.next_review_date || '未定'}</span>
                </div>
              </button>
            )
          })}
        </div>
      )}
    </div>
  )
}
