import { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Card, Col, Empty, Popconfirm, Row, Skeleton, Space, Statistic, Table, Tooltip, Typography, message } from 'antd'
import { ApiOutlined, BellOutlined, CloudDownloadOutlined, DatabaseOutlined, DisconnectOutlined, QrcodeOutlined, ReloadOutlined, SyncOutlined } from '@ant-design/icons'
import { api } from '../api'
import { dateTime } from '../format'
import type { BackupInfo, DashboardData, DataSourceHealth, FeishuIntegrationStatus, JobItem, SettingsData } from '../types'
import FeishuConnectModal from '../components/FeishuConnectModal'
import { StateTag, type Tone } from '../components/StateTag'

const CARD_FILL = { height: '100%' } as const

const JOB_LABEL: Record<string, string> = {
  market_scan: '漏斗扫描',
  candidate_digest: '候选邮件',
  price_polling: '价格轮询',
  notification_dispatch: '通知派发',
  watchlist_monitor: '自选股监控',
  thesis_review: '判断复核',
  memory_maintenance: '记忆整理',
  agent_plan: '计划与阻碍',
  today_feed: '今日推荐',
  db_backup: '数据库备份',
  research_batch: '批量研究',
}

const jobLabel = (name: string) =>
  name.startsWith('deep_research:') ? `深度研究 #${name.split(':')[1]}` : JOB_LABEL[name] ?? name

/**
 * 状态标签用共享的 StateTag：浅底 + 同色文字，语义色取自 DESIGN.md §3 色板，
 * 不直接用 antd 预设色（那套底色更深、文字对比度不足）。
 */
const JOB_STATUS: Record<JobItem['status'], { text: string; tone: Tone }> = {
  running: { text: '运行中', tone: 'warn' },
  success: { text: '成功', tone: 'ok' },
  failed: { text: '失败', tone: 'bad' },
}

const DS_STATUS: Record<DataSourceHealth['status'], { text: string; tone: Tone }> = {
  ok: { text: '全部正常', tone: 'ok' },
  degraded: { text: '已降级', tone: 'warn' },
  down: { text: '不可用', tone: 'bad' },
  stale: { text: '体检数据旧', tone: 'warn' },
  unknown: { text: '尚未体检', tone: 'neutral' },
}

/** 0 ms 不是"最快"，是这项没有计时，统一显示 —；≥1 秒换算成秒，不与毫秒混排。 */
function formatLatency(ms: number | null | undefined) {
  if (!ms) return '—'
  return ms >= 1000 ? `${(ms / 1000).toFixed(ms >= 10000 ? 0 : 1)} s` : `${ms} ms`
}

const STATUS_TITLE = { fontSize: 11, color: '#62726a' } as const
const STATUS_VALUE = (ok: boolean) => ({ title: STATUS_TITLE, content: { fontSize: 20, color: ok ? '#0b6b50' : '#c23b31' } }) as const

export default function TasksPage() {
  const [data, setData] = useState<DashboardData | null>(null)
  const [feishu, setFeishu] = useState<FeishuIntegrationStatus | null>(null)
  const [sources, setSources] = useState<DataSourceHealth | null>(null)
  const [settings, setSettings] = useState<SettingsData | null>(null)
  const [probing, setProbing] = useState(false)
  const [connectOpen, setConnectOpen] = useState(false)
  const [backup, setBackup] = useState<BackupInfo | null>(null)
  const [backupKeep, setBackupKeep] = useState(7)
  const [backingUp, setBackingUp] = useState(false)
  const [refreshing, setRefreshing] = useState(false)

  const load = useCallback(async (quiet = false) => {
    if (!quiet) setRefreshing(true)
    try {
      const [dashboard, integration, health, modelSettings, backupState] = await Promise.all([
        api.dashboard(),
        api.feishuStatus(),
        api.datasourceHealth().catch(() => null),
        api.settings().catch(() => null),
        api.backupStatus().catch(() => null),
      ])
      setData(dashboard)
      setFeishu(integration)
      setSources(health)
      setSettings(modelSettings)
      setBackup(backupState?.latest ?? null)
      setBackupKeep(backupState?.keep ?? 7)
    } catch (error) { message.error(error instanceof Error ? error.message : '加载失败') }
    finally { setRefreshing(false) }
  }, [])
  useEffect(() => { void load() }, [])

  const runBackup = async () => {
    setBackingUp(true)
    try {
      const result = await api.backup()
      message.success(`备份完成：${result.file}`)
      await load(true)
    } catch (error) { message.error(error instanceof Error ? error.message : '备份失败') }
    finally { setBackingUp(false) }
  }

  const probeSources = async () => {
    setProbing(true)
    try {
      const next = await api.datasourceHealth(true)
      setSources(next)
      if (next.status === 'ok') message.success(next.message)
      else message.warning(next.message)
    } catch (error) { message.error(error instanceof Error ? error.message : '体检失败') }
    finally { setProbing(false) }
  }

  const testFeishu = async () => {
    try { await api.testFeishu(); message.success('飞书测试消息已发送') }
    catch (error) { message.error(error instanceof Error ? error.message : '发送失败') }
  }

  const disconnectFeishu = async () => {
    try {
      await api.disconnectFeishu()
      message.success('飞书连接已断开')
      await load(true)
    } catch (error) { message.error(error instanceof Error ? error.message : '断开失败') }
  }

  if (!data) return <Skeleton active paragraph={{ rows: 12 }} />
  /**
   * 页头（OPERATIONS / 系统）已去掉：顶栏已经写明在哪个页面，
   * 再来一行 24px 大标题只是把三张状态卡往下推一行。
   */
  const schedulerOn = data.status.scheduler_enabled
  const feishuOn = Boolean(feishu?.connected)
  const modelOn = Boolean(settings?.research_model ?? data.status.ark_configured)
  const brokenSources = (sources?.sources ?? []).filter((item) => !item.ok)

  return (
    <div>
      <Row gutter={[16, 16]}>
        <Col xs={24} md={8}>
          <Card style={CARD_FILL}>
            <Statistic
              title="研究模型"
              value={settings?.research_model ?? (data.status.ark_configured ? '已连接' : '未配置')}
              prefix={<ApiOutlined />}
             
              styles={STATUS_VALUE(modelOn)}
            />
          </Card>
        </Col>
        <Col xs={24} md={8}>
          <Card style={CARD_FILL}>
            <Statistic title="飞书机器人" value={feishuOn ? '已连接' : '未连接'} prefix={<BellOutlined />} styles={STATUS_VALUE(feishuOn)} />
            {feishuOn ? (
              <Space wrap style={{ marginTop: 14 }}>
                <Button size="small" icon={<BellOutlined />} onClick={testFeishu}>发送测试消息</Button>
                {feishu?.mode === 'app' && (
                  <Popconfirm title="断开飞书连接？" description="本机保存的应用凭证将被删除。" onConfirm={disconnectFeishu}>
                    <Button size="small" type="text" icon={<DisconnectOutlined />} className="btn-quiet">断开连接</Button>
                  </Popconfirm>
                )}
              </Space>
            ) : (
              <Button type="primary" size="small" icon={<QrcodeOutlined />} style={{ marginTop: 14 }} onClick={() => setConnectOpen(true)}>扫码连接飞书</Button>
            )}
          </Card>
        </Col>
        <Col xs={24} md={8}>
          <Card style={CARD_FILL}>
            <Statistic title="定时调度" value={schedulerOn ? '运行中' : '已关闭'} prefix={<SyncOutlined spin={schedulerOn} />} styles={STATUS_VALUE(schedulerOn)} />
          </Card>
        </Col>
      </Row>
      <Row gutter={[16, 16]} className="bottom-row">
        <Col xs={24}>
          <Card
            title="行情数据源"
            className="workspace-card"
            extra={
              <Space>
                {sources && <StateTag tone={DS_STATUS[sources.status].tone}>{DS_STATUS[sources.status].text}</StateTag>}
                <Button size="small" icon={<SyncOutlined />} loading={probing} onClick={probeSources}>立即体检</Button>
              </Space>
            }
          >
            {sources?.sources.length ? (
              <>
                <div className="ds-grid">
                  {sources.sources.map((item) => (
                    <div className="ds-row" key={item.source}>
                      <i className={`ds-dot ${item.ok ? 'ok' : 'bad'}`} />
                      <div className="ds-main">
                        <div className="ds-title">
                          <span className="ds-name">{item.label}</span>
                          <span className="ds-group">{item.group}</span>
                          {!item.ok && <span className="ds-broken">不可用</span>}
                        </div>
                        <div className="ds-note">{item.detail || '不可用'}</div>
                      </div>
                      <span className="ds-latency">{formatLatency(item.latency_ms)}</span>
                    </div>
                  ))}
                </div>
                {/* 汇总句按实际不可用的源生成，和上面的红点一一对应；全部正常时才用后端的总评 */}
                <Typography.Paragraph type="secondary" className="ds-foot">
                  {brokenSources.length
                    ? `${brokenSources.length} 项不可用：${brokenSources.map((item) => item.label).join('、')}`
                    : sources.message}
                  {sources.checked_at && ` · 最近体检 ${dateTime(sources.checked_at)}（${sources.age_minutes} 分钟前）`}
                </Typography.Paragraph>
              </>
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有体检记录，点右上角立即体检（约 40 秒）" />
            )}
          </Card>
        </Col>
      </Row>
      <Row gutter={[16, 16]} className="bottom-row" align="top">
        <Col xs={24} lg={9}>
          <Card
            title="数据库备份"
            className="workspace-card"
            extra={
              <Space>
                <Button size="small" type="text" icon={<ReloadOutlined />} className="btn-quiet" loading={refreshing} onClick={() => void load()}>刷新</Button>
                <Button size="small" icon={<CloudDownloadOutlined />} loading={backingUp} onClick={runBackup}>立即备份</Button>
              </Space>
            }
          >
            {backup ? (
              <Space orientation="vertical" size={6}>
                <Statistic
                  title="最近一份"
                  value={dateTime(backup.created_at)}
                  prefix={<DatabaseOutlined />}
                 
                  styles={STATUS_VALUE(true)}
                />
                <Tooltip title={backup.file}>
                  <Typography.Text type="secondary">
                    {(backup.size / 1e6).toFixed(1)} MB · 共 {backup.count} 份 / 保留 {backupKeep} 份
                  </Typography.Text>
                </Tooltip>
              </Space>
            ) : (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有备份，点右上角立即留一份" />
            )}
          </Card>
        </Col>
        <Col xs={24} lg={15}>
          <Card
            title="后台任务"
            className="workspace-card"
            extra={
              <Space>
                <Button size="small" type="text" icon={<ReloadOutlined />} className="btn-quiet" loading={refreshing} onClick={() => void load()}>刷新</Button>
                <Typography.Text type="secondary" className="card-meta">每个任务只留最近一次</Typography.Text>
              </Space>
            }
          >
            <Table
              rowKey="id"
              size="small"
              tableLayout="fixed"
              dataSource={data.jobs}
              pagination={{ pageSize: 8, showSizeChanger: false, hideOnSinglePage: true }}
              locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有任务记录" /> }}
              columns={[
                { title: '任务', dataIndex: 'job_name', width: 132, ellipsis: true, render: (value: string) => jobLabel(value) },
                {
                  title: '状态',
                  dataIndex: 'status',
                  width: 76,
                  render: (value: JobItem['status']) => <StateTag tone={JOB_STATUS[value].tone}>{JOB_STATUS[value].text}</StateTag>,
                },
                { title: '开始', dataIndex: 'started_at', width: 144, render: (value: string) => dateTime(value) },
                // 说明列是唯一弹性列：定宽下自动吃剩余宽度，省略号自带提示
                { title: '说明', dataIndex: 'detail', ellipsis: { showTitle: false } },
              ]}
            />
          </Card>
        </Col>
      </Row>
      {!feishu?.connected && <Alert className="integration-hint" type="info" showIcon icon={<QrcodeOutlined />} title="扫码即可连接飞书" />}
      <FeishuConnectModal open={connectOpen} onClose={() => setConnectOpen(false)} onConnected={load} />
    </div>
  )
}
