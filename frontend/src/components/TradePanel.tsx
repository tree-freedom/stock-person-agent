import { useCallback, useEffect, useState } from 'react'
import { App, Button, Card, Col, Empty, Row, Space, Statistic, Table, Upload, message } from 'antd'
import { EditOutlined, InboxOutlined, ReloadOutlined } from '@ant-design/icons'
import { api } from '../api'
import { useAuth } from '../auth'
import { date, pct } from '../format'
import type { PositionItem, ProfileView, TradeImportPreview, TradeItem } from '../types'
import RecordTradeModal from './RecordTradeModal'
import { StateTag } from './StateTag'

/** 动作的中文说法。 */
const SIDE_TEXT: Record<string, string> = {
  buy: '买入',
  add: '加仓',
  sell: '卖出',
  reduce: '减仓',
  hold: '持有',
  note: '记录',
  dividend: '分红',
  subscribe: '申购',
  split: '送转',
}

function sideTag(side: string) {
  const text = SIDE_TEXT[side] ?? side
  if (side === 'buy' || side === 'add') return <StateTag tone="ok">{text}</StateTag>
  if (side === 'sell' || side === 'reduce') return <StateTag tone="bad">{text}</StateTag>
  return <StateTag tone="neutral">{text}</StateTag>
}

const money = (value: number | null) =>
  value == null ? '—' : `${(value / 1e4).toFixed(1)} 万`

/** 修改弹窗里的五档动作；老记录里别的动作（如 note）只能删不能改，免得存一次被悄悄改成买入。 */
const EDITABLE_SIDES = new Set(['buy', 'add', 'sell', 'reduce', 'hold'])

/**
 * 我的交易：记事实的地方。
 *
 * 券商流水先预览再入库：认错了列、认错了方向，入库前就得看见。
 * 画像只说事实，不评价我该不该买。
 */
export default function TradePanel() {
  const { isGuest } = useAuth()
  const [profile, setProfile] = useState<ProfileView | null>(null)
  const [trades, setTrades] = useState<TradeItem[]>([])
  const [positions, setPositions] = useState<PositionItem[]>([])
  const [preview, setPreview] = useState<TradeImportPreview | null>(null)
  const [pendingFile, setPendingFile] = useState<File | null>(null)
  const [importing, setImporting] = useState(false)
  const [recording, setRecording] = useState(false)
  const [editing, setEditing] = useState<TradeItem | null>(null)
  const { modal } = App.useApp()

  const load = useCallback(async () => {
    try {
      const [profileBody, tradeBody, positionBody] = await Promise.all([
        api.profile(),
        api.trades(50),
        api.positions(),
      ])
      setProfile(profileBody)
      setTrades(tradeBody.items)
      setPositions(positionBody.items)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '加载失败')
    }
  }, [])

  useEffect(() => { void load() }, [load])

  /** 先预览：认成什么样、有没有认不出来的行，我看过再决定入库。 */
  const onFile = async (file: File) => {
    try {
      const body = await api.previewTrades(file)
      setPendingFile(file)
      setPreview(body)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '文件认不出来')
    }
    return false
  }

  const confirmImport = async () => {
    if (!pendingFile) return
    setImporting(true)
    try {
      const result = await api.importTrades(pendingFile)
      const claimedText = result.claimed ? `认领手动记录 ${result.claimed} 笔，` : ''
      message.success(`导入 ${result.inserted} 笔，${claimedText}跳过 ${result.skipped} 笔重复、${result.skipped_other} 笔非买卖`)
      setPreview(null)
      setPendingFile(null)
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '导入失败')
    } finally {
      setImporting(false)
    }
  }

  const removeTrade = async (row: TradeItem) => {
    try {
      await api.deleteTrade(row.id)
      message.success('已删掉')
      await load()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '删除失败')
    }
  }

  const confirmRemove = (row: TradeItem) => {
    modal.confirm({
      title: '删掉这笔交易？',
      // 被流水认领过的删掉后，下次同步同一笔流水还会回来，得说清楚
      content:
        row.source === 'manual'
          ? '删掉后持仓和画像会跟着变，恢复不了'
          : '删掉后持仓和画像会跟着变；它已被流水认领，下次导入还会出现',
      okText: '删掉',
      cancelText: '留着',
      onOk: () => removeTrade(row),
    })
  }

  const features = profile?.features
  const empty = !features?.trade_count

  const tradeColumns = [
    { title: '日期', dataIndex: 'trade_date', width: 116, render: (v: string) => date(v) },
    {
      title: '标的',
      dataIndex: 'code',
      width: 150,
      render: (value: string, row: TradeItem) => (
        <span className="trade-target">
          {row.name || value} <small>{value}</small>
        </span>
      ),
    },
    { title: '动作', dataIndex: 'side', width: 76, render: (value: string) => sideTag(value) },
    { title: '价格', dataIndex: 'price', width: 84, render: (v: number | null) => (v == null ? '—' : v.toFixed(2)) },
    {
      title: '股数',
      dataIndex: 'shares',
      width: 88,
      // 方向由「动作」列表达，股数只显示数量：券商导出的负号是它的记法
      render: (v: number | null) => (v == null ? '—' : Math.abs(v).toLocaleString()),
    },
    { title: '金额', dataIndex: 'amount', width: 96, render: (v: number | null) => money(v) },
    { title: '手续费', dataIndex: 'fee', width: 76, render: (v?: number | null) => (v == null ? '—' : v.toFixed(2)) },
    { title: '理由', dataIndex: 'reason', ellipsis: true, render: (v: string) => v || '—' },
    {
      title: '操作',
      key: 'actions',
      width: 116,
      // 只有手动记录（含被流水认领过的 manual+…）能改能删；导入的流水锁死
      render: (_: unknown, row: TradeItem) =>
        row.source?.startsWith('manual') ? (
          <Space size={0}>
            {EDITABLE_SIDES.has(row.side) ? (
              <Button type="text" size="small" onClick={() => setEditing(row)}>修改</Button>
            ) : null}
            <Button type="text" size="small" danger onClick={() => confirmRemove(row)}>删除</Button>
          </Space>
        ) : (
          '—'
        ),
    },
  ]

  // 访客只读：交易记录不显示修改 / 删除列
  const visibleTradeColumns = isGuest ? tradeColumns.filter((col) => col.key !== 'actions') : tradeColumns

  const positionColumns = [
    {
      title: '标的',
      dataIndex: 'code',
      width: 150,
      render: (value: string, row: PositionItem) => (
        <span className="trade-target">
          {row.name || value} <small>{value}</small>
        </span>
      ),
    },
    { title: '股数', dataIndex: 'shares', width: 96, render: (v: number) => v.toLocaleString() },
    { title: '成本', dataIndex: 'avg_cost', width: 88, render: (v: number | null) => (v == null ? '—' : v.toFixed(2)) },
    { title: '累计买入', dataIndex: 'invested', width: 108, render: (v: number) => money(v) },
    { title: '首次买入', dataIndex: 'first_buy_date', width: 104, render: (v: string) => date(v) },
    { title: '最近变动', dataIndex: 'last_date', width: 104, render: (v: string) => date(v) },
  ]

  return (
    <div className="trade-panel">
      <Card
        className="profile-card"
        title="我的画像"
        extra={
          <Button size="small" icon={<ReloadOutlined />} onClick={() => void load()}>刷新</Button>
        }
      >
        {empty ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有交易记录" />
        ) : (
          <>
            <Row gutter={[16, 10]} className="profile-stats">
              <Col xs={12} sm={8} lg={4}>
                <Statistic title="交易笔数" value={features?.trade_count ?? 0} />
              </Col>
              <Col xs={12} sm={8} lg={4}>
                <Statistic title="当前持有" value={features?.position_count ?? 0} suffix="只" />
              </Col>
              <Col xs={12} sm={8} lg={4}>
                <Statistic title="买入 PE 三年分位" value={pct(features?.pe_percentile_median)} />
              </Col>
              <Col xs={12} sm={8} lg={4}>
                <Statistic
                  title="平均持有"
                  value={features?.holding_days_median ?? '—'}
                  suffix={features?.holding_days_median == null ? '' : '天'}
                />
              </Col>
              <Col xs={12} sm={8} lg={4}>
                <Statistic title="卖出相对成本" value={pct(features?.realized_avg_pct)} />
              </Col>
              <Col xs={12} sm={8} lg={4}>
                <Statistic title="盈利占比" value={pct(features?.realized_win_rate)} />
              </Col>
            </Row>
            {Object.keys(features?.industries ?? {}).length ? (
              <div className="profile-industries">
                {Object.entries(features?.industries ?? {}).map(([name, count]) => (
                  <StateTag key={name} tone="neutral">
                    {name} {count}
                  </StateTag>
                ))}
              </div>
            ) : null}
          </>
        )}
      </Card>

      {!isGuest ? (
      <Card
        className="import-card"
        title="导入券商流水"
        extra={
          <Upload beforeUpload={onFile} showUploadList={false} accept=".csv,.txt,.xlsx,.xls">
            <Button size="small" icon={<InboxOutlined />}>选择文件</Button>
          </Upload>
        }
      >
        {preview ? (
          <div className="import-preview">
            <div className="import-line">
              {preview.filename} · 编码 {preview.encoding} · 表头在第 {preview.header_row} 行 · 共 {preview.total} 行
            </div>
            <div className="import-line">
              买入 {preview.counts.buy ?? 0} 笔 · 卖出 {preview.counts.sell ?? 0} 笔 · 非买卖 {preview.counts.other ?? 0} 笔
              {preview.has_deal_id ? ' · 有成交编号' : ' · 无成交编号'}
            </div>
            {preview.warnings.length ? (
              <ul className="import-warnings">
                {preview.warnings.slice(0, 5).map((text) => (
                  <li key={text}>{text}</li>
                ))}
              </ul>
            ) : null}
            <Table
              rowKey={(row, index) => `${row.code}-${index}`}
              size="small"
              tableLayout="fixed"
              pagination={false}
              dataSource={preview.preview.slice(0, 10)}
              columns={[
                { title: '日期', dataIndex: 'trade_date', width: 104 },
                { title: '代码', dataIndex: 'code', width: 76 },
                { title: '方向原文', dataIndex: 'raw_side', width: 100 },
                {
                  title: '认成',
                  dataIndex: 'side',
                  width: 76,
                  render: (value: string) => sideTag(value),
                },
                { title: '价格', dataIndex: 'price', width: 72, render: (v: number | null) => (v == null ? '—' : v.toFixed(2)) },
                {
                  title: '股数',
                  dataIndex: 'shares',
                  width: 80,
                  render: (v: number | null) => (v == null ? '—' : Math.abs(v).toLocaleString()),
                },
                {
                  title: '提示',
                  dataIndex: 'warning',
                  ellipsis: true,
                  render: (v?: string) => v || '—',
                },
              ]}
            />
            <Space>
              <Button type="primary" loading={importing} onClick={() => void confirmImport()}>
                入库
              </Button>
              <Button
                onClick={() => {
                  setPreview(null)
                  setPendingFile(null)
                }}
              >
                取消
              </Button>
            </Space>
          </div>
        ) : null}
      </Card>
      ) : null}

      <Card className="position-card" title="当前持仓">
        <Table
          rowKey="code"
          size="small"
          tableLayout="fixed"
          pagination={false}
          dataSource={positions}
          columns={positionColumns}
          scroll={{ x: 620 }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有持仓记录" /> }}
        />
      </Card>

      <Card
        className="trade-list-card"
        title="交易记录"
        extra={
          !isGuest ? (
            <Button size="small" type="primary" icon={<EditOutlined />} onClick={() => setRecording(true)}>
              记录交易
            </Button>
          ) : null
        }
      >
        <Table
          rowKey="id"
          size="small"
          tableLayout="fixed"
          dataSource={trades}
          columns={visibleTradeColumns}
          pagination={{ pageSize: 8, showSizeChanger: false }}
          scroll={{ x: 920 }}
          locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有交易记录" /> }}
        />
      </Card>
      <RecordTradeModal
        open={recording || editing !== null}
        trade={editing}
        onClose={() => {
          setRecording(false)
          setEditing(null)
        }}
        onSaved={() => void load()}
      />
    </div>
  )
}
