import { useEffect, useState } from 'react'
import { Alert, Input, Modal, Typography, message } from 'antd'
import { api } from '../api'
import type { ConnectionItem } from '../types'

interface FieldDef {
  key: string
  label: string
  placeholder: string
  secret: boolean
}

/** 每种连接的表单字段：secret 字段永不回显，已保存时留空即不改。 */
const FIELDS: Record<string, FieldDef[]> = {
  feishu: [
    { key: 'webhook_url', label: 'Webhook 地址', placeholder: 'https://open.feishu.cn/open-apis/bot/v2/hook/…', secret: true },
    { key: 'signing_secret', label: '签名密钥', placeholder: '可选：群机器人开启签名校验时填写', secret: true },
  ],
  wecom_bot: [
    { key: 'webhook_url', label: 'Webhook 地址', placeholder: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…', secret: true },
  ],
  webhook: [{ key: 'url', label: 'Webhook 地址', placeholder: 'https://example.com/hook', secret: true }],
  llm: [
    { key: 'base_url', label: 'Base URL', placeholder: 'https://ark.cn-beijing.volces.com/api/v3', secret: false },
    { key: 'model', label: '默认模型', placeholder: '例如 doubao-seed-1-6-250615', secret: false },
    { key: 'api_key', label: 'API Key', placeholder: 'sk-…', secret: true },
  ],
  ifind: [{ key: 'token', label: '访问令牌', placeholder: 'iFinD 访问令牌', secret: true }],
}

const HINTS: Record<string, string> = {
  feishu: '群自定义机器人的 Webhook 地址；开启签名校验时再填签名密钥。想用应用机器人请直接用「扫码连接」。',
  wecom_bot: '企业微信群 → 群机器人 → 添加机器人，复制 Webhook 地址。',
  webhook: '每次通知会向这个地址 POST JSON：{ source, title, body, link }。',
  llm: '任意 OpenAI 兼容接口；保存后会清掉模型缓存，「研究模型」下拉从网关重新拉取。',
  ifind: '令牌只保存在本机，用于行业分类等增强数据；不做真实调用，避免消耗当日额度。',
}

interface Props {
  item: ConnectionItem | null
  open: boolean
  onClose: () => void
  onSaved: () => void | Promise<void>
}

export default function ConnectionModal({ item, open, onClose, onSaved }: Props) {
  const [values, setValues] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (!item) return
    const next: Record<string, string> = {}
    for (const field of FIELDS[item.kind] ?? []) {
      next[field.key] = field.secret ? '' : item.config[field.key] ?? ''
    }
    setValues(next)
  }, [item])

  if (!item) return null
  const fields = FIELDS[item.kind] ?? []

  const save = async () => {
    const payload: Record<string, string> = {}
    for (const field of fields) {
      payload[field.key] = (values[field.key] ?? '').trim()
    }
    for (const field of fields) {
      if (field.secret && !item.secrets[field.key] && !payload[field.key]) {
        message.warning(`请填写 ${field.label}`)
        return
      }
    }
    setSaving(true)
    try {
      await api.saveConnection(item.kind, payload)
      message.success(`「${item.label}」已保存`)
      await onSaved()
      onClose()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const placeholder = (field: FieldDef) =>
    field.secret && item.secrets[field.key] ? '已保存，留空不改' : field.placeholder

  return (
    <Modal
      title={`${item.label} · ${item.connected ? '连接配置' : '新建连接'}`}
      open={open}
      onCancel={onClose}
      onOk={() => void save()}
      okText="保存"
      cancelText="取消"
      confirmLoading={saving}
      width={480}
      destroyOnHidden
    >
      <div className="conn-form">
        <Typography.Paragraph type="secondary" className="conn-hint">
          {HINTS[item.kind] ?? item.description}
        </Typography.Paragraph>
        {fields.map((field) => (
          <label key={field.key} className="conn-field">
            <Typography.Text type="secondary">{field.label}</Typography.Text>
            {field.secret ? (
              <Input.Password
                value={values[field.key] ?? ''}
                placeholder={placeholder(field)}
                autoComplete="new-password"
                onChange={(event) => setValues((prev) => ({ ...prev, [field.key]: event.target.value }))}
              />
            ) : (
              <Input
                value={values[field.key] ?? ''}
                placeholder={placeholder(field)}
                onChange={(event) => setValues((prev) => ({ ...prev, [field.key]: event.target.value }))}
                onPressEnter={() => void save()}
              />
            )}
          </label>
        ))}
        {item.kind === 'feishu' && item.source === 'app' && (
          <Alert
            type="info"
            showIcon
            title="已通过扫码连接应用机器人"
            description="应用机器人优先于 Webhook；想改用群机器人 Webhook，请先断开当前连接。"
          />
        )}
      </div>
    </Modal>
  )
}
