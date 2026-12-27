import { useCallback, useState } from 'react'
import { Button, Card, Popconfirm, Space, Typography, message } from 'antd'
import { DisconnectOutlined, PlusOutlined, QrcodeOutlined, SettingOutlined } from '@ant-design/icons'
import { api } from '../api'
import type { ConnectionItem, LlmProfileView } from '../types'
import ConnectionModal, { type ConnectionModalTarget } from './ConnectionModal'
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
  /** 当前研究模型名：让默认模型档案行跟着「研究模型」下拉切换同步显示 */
  researchModel?: string
}

/**
 * 连接中心：通知渠道 / 模型服务 / 数据源的统一配置入口。
 * 模型服务支持多条档案（名称、地址、模型名、Key 各自独立），默认全部跟随研究模型，也可按功能指定档案；
 * 优先级：连接里配了就用连接，没配再用环境变量兜底；密钥只存本机、不回显。
 */
export default function ConnectionsPanel({ items, onChanged, researchModel }: Props) {
  const [modal, setModal] = useState<ConnectionModalTarget | null>(null)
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

  const testLlmProfile = async (profileId: string) => {
    setBusy(`llm-test:${profileId}`)
    try {
      const result = await api.testLlmProfile(profileId)
      message.success(result.message || '连接成功，模型已响应')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '测试失败')
    } finally {
      setBusy('')
    }
  }

  const testEnvLlm = async () => {
    setBusy('llm-test:env')
    try {
      const result = await api.testConnection('llm')
      message.success(result.message || '连接成功，模型已响应')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '测试失败')
    } finally {
      setBusy('')
    }
  }

  const toggleLlmProfile = async (profile: LlmProfileView) => {
    setBusy(`llm-toggle:${profile.id}`)
    try {
      await api.updateLlmProfile(profile.id, { enabled: !profile.enabled })
      message.success(profile.enabled ? `已停用「${profile.name}」` : `已启用「${profile.name}」`)
      await onChanged()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '操作失败')
    } finally {
      setBusy('')
    }
  }

  const removeLlmProfile = async (profile: LlmProfileView) => {
    setBusy(`llm-remove:${profile.id}`)
    try {
      await api.deleteLlmProfile(profile.id)
      message.success(`已删除「${profile.name}」`)
      await onChanged()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '删除失败')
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
    return '删除后该连接不再生效。'
  }

  const handleScanConnected = useCallback(() => {
    void onChanged()
  }, [onChanged])

  const renderLlm = (item: ConnectionItem) => {
    const profiles = item.profiles ?? []
    const envProfile = item.env_profile
    const defaultId = item.default_profile_id ?? 'env'
    const defaultProfile = profiles.find((profile) => profile.id === defaultId)
    const envIsDefault = defaultId === 'env'
    const defaultName = defaultProfile ? defaultProfile.name : envProfile?.name ?? '默认（环境变量）'
    const defaultModel =
      researchModel ||
      defaultProfile?.config.model ||
      envProfile?.config.model ||
      ''
    const summary = item.connected
      ? `当前默认：${defaultName}${defaultModel ? ` · ${defaultModel}` : ''}`
      : '还没有可用的模型服务，点「添加模型」选服务商并填 Key'

    return (
      <div className="conn-llm" key={item.kind}>
        <div className="conn-row conn-row-llm" id="connection-llm">
          <i className={`conn-dot ${item.connected ? 'ok' : ''}`} />
          <div className="conn-main">
            <div className="conn-title">
              <span className="conn-name">{item.label}</span>
              {CATEGORY_LABEL[item.category] && CATEGORY_LABEL[item.category] !== item.label && (
                <span className="conn-category">{CATEGORY_LABEL[item.category]}</span>
              )}
              <StateTag tone={item.connected ? 'ok' : 'neutral'}>
                {item.connected ? '已连接' : '未连接'}
              </StateTag>
            </div>
            <div className="conn-note">{summary}</div>
          </div>
          <Space size={4} className="conn-actions" wrap>
            <Button
              size="small"
              type="text"
              icon={<PlusOutlined />}
              className="btn-quiet"
              onClick={() => setModal({ mode: 'llm-new' })}
            >
              添加模型
            </Button>
          </Space>
        </div>
        {profiles.length === 0 && (
          <div className="conn-note conn-llm-empty">
            还没有模型档案；点「添加模型」选择服务商并填 Key，或使用环境变量兜底。
          </div>
        )}
        {profiles.map((profile) => {
          const isDefault = profile.is_default
          const displayModel =
            isDefault && researchModel ? researchModel : profile.config.model
          const statusText = !profile.enabled
            ? '已停用'
            : profile.connected
              ? '已连接'
              : '待补全'
          return (
            <div
              className={`conn-profile${isDefault ? ' is-default' : ''}${profile.enabled ? '' : ' is-off'}`}
              key={profile.id}
            >
              <i className={`conn-dot ${profile.connected ? 'ok' : ''}`} />
              <div className="conn-main">
                <div className="conn-title">
                  <span className="conn-profile-name">{profile.name}</span>
                  {isDefault && <span className="conn-badge">默认</span>}
                  <StateTag tone={profile.enabled ? (profile.connected ? 'ok' : 'warn') : 'neutral'}>
                    {statusText}
                  </StateTag>
                </div>
                <div className="conn-note">
                  {profile.config.base_url || '未填接口地址'} · {displayModel || '未填模型'}
                </div>
              </div>
              <Space size={4} className="conn-actions" wrap>
                {profile.enabled && profile.connected && (
                  <Button
                    size="small"
                    type="text"
                    className="btn-quiet"
                    loading={busy === `llm-test:${profile.id}`}
                    onClick={() => void testLlmProfile(profile.id)}
                  >
                    测试
                  </Button>
                )}
                <Button
                  size="small"
                  type="text"
                  icon={<SettingOutlined />}
                  className="btn-quiet"
                  onClick={() => setModal({ mode: 'llm-edit', profile })}
                >
                  配置
                </Button>
                <Button
                  size="small"
                  type="text"
                  className="btn-quiet"
                  loading={busy === `llm-toggle:${profile.id}`}
                  onClick={() => void toggleLlmProfile(profile)}
                >
                  {profile.enabled ? '停用' : '启用'}
                </Button>
                <Popconfirm
                  title={`删除模型「${profile.name}」？`}
                  description="删除后不可恢复；如果它是默认档案，会自动回退到下一条可用档案或环境变量。"
                  okText="删除"
                  cancelText="取消"
                  onConfirm={() => void removeLlmProfile(profile)}
                >
                  <Button
                    size="small"
                    type="text"
                    icon={<DisconnectOutlined />}
                    className="btn-quiet"
                    loading={busy === `llm-remove:${profile.id}`}
                  >
                    删除
                  </Button>
                </Popconfirm>
              </Space>
            </div>
          )
        })}
        {envProfile && (
          <div className={`conn-profile conn-profile-env${envIsDefault ? ' is-default' : ''}`}>
            <i className={`conn-dot ${envProfile.connected ? 'ok' : ''}`} />
            <div className="conn-main">
              <div className="conn-title">
                <span className="conn-profile-name">{envProfile.name}</span>
                {envIsDefault && <span className="conn-badge">默认</span>}
                <StateTag tone={envProfile.connected ? 'ok' : 'neutral'}>
                  {envProfile.connected ? '已连接' : '未配置'}
                </StateTag>
              </div>
              <div className="conn-note">
                {envProfile.config.base_url
                  ? `${envProfile.config.base_url} · ${
                      envIsDefault && researchModel
                        ? researchModel
                        : envProfile.config.model || '未填模型'
                    }`
                  : '未设置 ARK_API_KEY 环境变量'}
              </div>
            </div>
            <Space size={4} className="conn-actions" wrap>
              {envIsDefault && envProfile.connected && (
                <Button
                  size="small"
                  type="text"
                  className="btn-quiet"
                  loading={busy === 'llm-test:env'}
                  onClick={() => void testEnvLlm()}
                >
                  测试
                </Button>
              )}
              <Button
                size="small"
                type="text"
                icon={<SettingOutlined />}
                className="btn-quiet"
                onClick={() =>
                  setModal({
                    mode: 'llm-new',
                    prefill: {
                      base_url: envProfile.config.base_url,
                      model: envProfile.config.model,
                    },
                  })
                }
              >
                配置覆盖
              </Button>
            </Space>
          </div>
        )}
      </div>
    )
  }

  return (
    <Card
      title="连接"
      className="workspace-card"
      extra={<Typography.Text type="secondary" className="card-meta">连接优先，未配置时回退环境变量</Typography.Text>}
    >
      <div className="conn-list">
        {items.map((item) =>
          item.kind === 'llm' ? renderLlm(item) : (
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
                    onClick={() => setModal({ mode: 'connection', item })}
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
          ),
        )}
      </div>
      <Typography.Paragraph type="secondary" className="conn-foot">
        密钥只保存在本机 data/connections.json（仅当前用户可读），界面上不回显明文；填了连接就优先用连接。
      </Typography.Paragraph>
      <ConnectionModal
        target={modal}
        open={modal !== null}
        onClose={() => setModal(null)}
        onSaved={onChanged}
      />
      <FeishuConnectModal open={scanOpen} onClose={() => setScanOpen(false)} onConnected={handleScanConnected} />
    </Card>
  )
}
