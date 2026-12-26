import { useCallback, useState } from 'react'
import { Button, Card, Popconfirm, Space, Typography, message } from 'antd'
import { DisconnectOutlined, QrcodeOutlined, SettingOutlined } from '@ant-design/icons'
import { api } from '../api'
import type { ConnectionItem } from '../types'
import ConnectionModal from './ConnectionModal'
import FeishuConnectModal from './FeishuConnectModal'
import { StateTag } from './StateTag'

const CATEGORY_LABEL: Record<string, string> = {
  notification: '通知渠道',
  model: '模型服务',
  datasource: '数据源',
}

interface Props {
  items: ConnectionItem[]
  onChanged: () => void | Promise<void>
}

/**
 * 连接中心：通知渠道 / 模型服务 / 数据源的统一配置入口。
 * 优先级：连接里配了就用连接，没配再用环境变量兜底；密钥只存本机、不回显。
 */
export default function ConnectionsPanel({ items, onChanged }: Props) {
  const [editing, setEditing] = useState<ConnectionItem | null>(null)
  const [scanOpen, setScanOpen] = useState(false)
  const [busy, setBusy] = useState('')

  const test = async (item: ConnectionItem) => {
    setBusy(`${item.kind}:test`)
    try {
      const result = await api.testConnection(item.kind)
      message.success(result.message || `${item.label}测试消息已发送`)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '测试失败')
    } finally {
      setBusy('')
    }
  }

  const disconnect = async (item: ConnectionItem) => {
    setBusy(`${item.kind}:remove`)
    try {
      if (item.kind === 'feishu' && item.source === 'app') await api.disconnectFeishu()
      else await api.deleteConnection(item.kind)
      message.success(`已断开「${item.label}」`)
      await onChanged()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '断开失败')
    } finally {
      setBusy('')
    }
  }

  /** 环境变量 / 密钥库来的连接不在连接里存密钥，界面上不给「断开」，只给测试与覆盖配置。 */
  const canDisconnect = (item: ConnectionItem) =>
    item.connected &&
    (item.kind === 'feishu'
      ? item.source === 'app' || item.source === 'webhook'
      : item.source === 'connection')

  /** 飞书扫码应用已连接时，应用机器人优先于 Webhook，不再给 Webhook 配置入口。 */
  const showConfig = (item: ConnectionItem) => !(item.kind === 'feishu' && item.source === 'app')

  const disconnectHint = (item: ConnectionItem) => {
    if (item.kind === 'feishu' && item.source === 'app') return '本机保存的飞书应用凭证将被删除。'
    if (item.kind === 'llm') return '删除后回退到环境变量（如果配置过）。'
    return '删除后该连接不再生效。'
  }

  const handleScanConnected = useCallback(() => {
    void onChanged()
  }, [onChanged])

  return (
    <Card
      title="连接"
      className="workspace-card"
      extra={<Typography.Text type="secondary" className="card-meta">连接优先，未配置时回退环境变量</Typography.Text>}
    >
      <div className="conn-list">
        {items.map((item) => (
          <div className="conn-row" key={item.kind}>
            <i className={`conn-dot ${item.connected ? 'ok' : ''}`} />
            <div className="conn-main">
              <div className="conn-title">
                <span className="conn-name">{item.label}</span>
                {CATEGORY_LABEL[item.category] && CATEGORY_LABEL[item.category] !== item.label && (
                  <span className="conn-category">{CATEGORY_LABEL[item.category]}</span>
                )}
                <StateTag tone={item.connected ? 'ok' : 'neutral'}>{item.connected ? '已连接' : '未连接'}</StateTag>
              </div>
              <div className="conn-note">{item.detail || item.description}</div>
            </div>
            <Space size={4} className="conn-actions" wrap>
              {item.testable && item.connected && (
                <Button
                  size="small"
                  type="text"
                  className="btn-quiet"
                  loading={busy === `${item.kind}:test`}
                  onClick={() => void test(item)}
                >
                  测试
                </Button>
              )}
              {item.scannable && item.source !== 'app' && (
                <Button
                  size="small"
                  type="text"
                  icon={<QrcodeOutlined />}
                  className="btn-quiet"
                  onClick={() => setScanOpen(true)}
                >
                  扫码连接
                </Button>
              )}
              {showConfig(item) && (
                <Button
                  size="small"
                  type="text"
                  icon={<SettingOutlined />}
                  className="btn-quiet"
                  onClick={() => setEditing(item)}
                >
                  {item.connected ? '配置' : '连接'}
                </Button>
              )}
              {canDisconnect(item) && (
                <Popconfirm
                  title={`断开「${item.label}」连接？`}
                  description={disconnectHint(item)}
                  okText="断开"
                  cancelText="取消"
                  onConfirm={() => disconnect(item)}
                >
                  <Button
                    size="small"
                    type="text"
                    icon={<DisconnectOutlined />}
                    className="btn-quiet"
                    loading={busy === `${item.kind}:remove`}
                  >
                    断开
                  </Button>
                </Popconfirm>
              )}
            </Space>
          </div>
        ))}
      </div>
      <Typography.Paragraph type="secondary" className="conn-foot">
        密钥只保存在本机 data/connections.json（仅当前用户可读），界面上不回显明文；填了连接就优先用连接。
      </Typography.Paragraph>
      <ConnectionModal item={editing} open={editing !== null} onClose={() => setEditing(null)} onSaved={onChanged} />
      <FeishuConnectModal open={scanOpen} onClose={() => setScanOpen(false)} onConnected={handleScanConnected} />
    </Card>
  )
}
