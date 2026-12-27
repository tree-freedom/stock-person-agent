import { useEffect, useState } from 'react'
import { Alert, Input, Modal, Select, Typography, message } from 'antd'
import { api } from '../api'
import type { ConnectionItem, LlmProfileView } from '../types'
import {
  CUSTOM_PRESET_KEY,
  DEFAULT_PRESET_KEY,
  MODEL_PRESETS,
  detectPresetKey,
  isLocalBaseUrl,
  presetByKey,
} from './modelPresets'

interface FieldDef {
  key: string
  label: string
  placeholder: string
  secret: boolean
}

/** 每种连接的表单字段：secret 字段永不回显，已保存时留空即不改。模型服务另走专用表单。 */
const FIELDS: Record<string, FieldDef[]> = {
  feishu: [
    { key: 'webhook_url', label: 'Webhook 地址', placeholder: 'https://open.feishu.cn/open-apis/bot/v2/hook/…', secret: true },
    { key: 'signing_secret', label: '签名密钥', placeholder: '可选：群机器人开启签名校验时填写', secret: true },
  ],
  wecom_bot: [
    { key: 'webhook_url', label: 'Webhook 地址', placeholder: 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…', secret: true },
  ],
  webhook: [{ key: 'url', label: 'Webhook 地址', placeholder: 'https://example.com/hook', secret: true }],
  ifind: [{ key: 'token', label: '访问令牌', placeholder: 'iFinD 访问令牌', secret: true }],
}

const HINTS: Record<string, string> = {
  feishu: '群自定义机器人的 Webhook 地址；开启签名校验时再填签名密钥。想用应用机器人请直接用「扫码连接」。',
  wecom_bot: '企业微信群 → 群机器人 → 添加机器人，复制 Webhook 地址。',
  webhook: '每次通知会向这个地址 POST JSON：{ source, title, body, link }。',
  ifind: '令牌只保存在本机，用于行业分类等增强数据；不做真实调用，避免消耗当日额度。',
}

export type ConnectionModalTarget =
  | { mode: 'connection'; item: ConnectionItem }
  | { mode: 'llm-new'; prefill?: { name?: string; base_url?: string; model?: string } }
  | { mode: 'llm-edit'; profile: LlmProfileView }

interface Props {
  target: ConnectionModalTarget | null
  open: boolean
  onClose: () => void
  onSaved: () => void | Promise<void>
}

export default function ConnectionModal({ target, open, onClose, onSaved }: Props) {
  const [values, setValues] = useState<Record<string, string>>({})
  const [presetKey, setPresetKey] = useState(DEFAULT_PRESET_KEY)
  const [savedKey, setSavedKey] = useState(false)
  const [errors, setErrors] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    if (!target) return
    setErrors({})
    if (target.mode === 'connection') {
      const next: Record<string, string> = {}
      for (const field of FIELDS[target.item.kind] ?? []) {
        next[field.key] = field.secret ? '' : target.item.config[field.key] ?? ''
      }
      setValues(next)
      return
    }
    if (target.mode === 'llm-edit') {
      const profile = target.profile
      const baseUrl = profile.config.base_url ?? ''
      setPresetKey(detectPresetKey(baseUrl))
      setSavedKey(Boolean(profile.secrets.api_key))
      setValues({
        name: profile.name ?? '',
        base_url: baseUrl,
        model: profile.config.model ?? '',
        api_key: '',
      })
      return
    }
    const prefill = target.prefill
    const baseUrl = (prefill?.base_url ?? '').trim()
    const detected = baseUrl ? detectPresetKey(baseUrl) : DEFAULT_PRESET_KEY
    const preset = presetByKey(detected)
    setPresetKey(detected)
    setSavedKey(false)
    setValues({
      name: prefill?.name?.trim() || (detected === CUSTOM_PRESET_KEY ? '' : preset.name),
      base_url: baseUrl || preset.baseUrl,
      model: prefill?.model?.trim() || (detected === CUSTOM_PRESET_KEY ? '' : preset.model),
      api_key: '',
    })
  }, [target])

  if (!target) return null

  const setField = (key: string, value: string) => {
    setValues((prev) => ({ ...prev, [key]: value }))
    if (errors[key]) {
      setErrors((prev) => {
        const next = { ...prev }
        delete next[key]
        return next
      })
    }
  }

  const selectPreset = (key: string) => {
    const next = presetByKey(key)
    const previous = presetByKey(presetKey)
    setPresetKey(key)
    setErrors({})
    setValues((prev) => {
      const currentName = (prev.name ?? '').trim()
      const autoName =
        target.mode === 'llm-new' && (!currentName || currentName === previous.name)
          ? next.name
          : prev.name ?? ''
      return {
        ...prev,
        name: autoName,
        base_url: key === CUSTOM_PRESET_KEY ? '' : next.baseUrl,
        model: key === CUSTOM_PRESET_KEY ? '' : next.model,
      }
    })
  }

  const saveConnection = async (item: ConnectionItem) => {
    const fields = FIELDS[item.kind] ?? []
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

  const saveLlmProfile = async (mode: 'llm-new' | 'llm-edit', profileId?: string) => {
    const baseUrl = (values.base_url ?? '').trim()
    const model = (values.model ?? '').trim()
    const apiKey = (values.api_key ?? '').trim()
    const nextErrors: Record<string, string> = {}
    if (!baseUrl) nextErrors.base_url = '请填写接口地址'
    else if (!/^https?:\/\//i.test(baseUrl)) nextErrors.base_url = '接口地址需以 http:// 或 https:// 开头'
    if (!model) nextErrors.model = '请填写默认模型名'
    if (!apiKey && !savedKey && !isLocalBaseUrl(baseUrl)) {
      nextErrors.api_key = '请填写 API Key（本地 Ollama 等本机地址可留空）'
    }
    setErrors(nextErrors)
    if (Object.keys(nextErrors).length) return
    setSaving(true)
    try {
      const payload = {
        name: (values.name ?? '').trim(),
        base_url: baseUrl,
        model,
        api_key: apiKey,
      }
      if (mode === 'llm-edit' && profileId) await api.updateLlmProfile(profileId, payload)
      else await api.createLlmProfile(payload)
      // 保存只写本机配置；不在这里发测试请求，由用户在档案行点「测试」确认能通
      message.success('模型服务已保存，点「测试」确认能通')
      await onSaved()
      onClose()
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const save = async () => {
    if (target.mode === 'connection') return saveConnection(target.item)
    return saveLlmProfile(target.mode, target.mode === 'llm-edit' ? target.profile.id : undefined)
  }

  if (target.mode !== 'connection') {
    const editing = target.mode === 'llm-edit' ? target.profile : null
    const preset = presetByKey(presetKey)
    const baseUrl = (values.base_url ?? '').trim()
    const localUrl = isLocalBaseUrl(baseUrl)
    const keyRequired = !savedKey && !localUrl
    return (
      <Modal
        title={editing ? `配置模型服务 · ${editing.name}` : '添加模型服务'}
        open={open}
        onCancel={onClose}
        onOk={() => void save()}
        okText="保存"
        cancelText="取消"
        confirmLoading={saving}
        width={520}
        destroyOnHidden
      >
        <div className="conn-form">
          <Typography.Paragraph type="secondary" className="conn-hint">
            选服务商预设会自动填好接口地址与常用模型名；保存只写本机配置，不会自动发请求，保存后点这一行的「测试」确认能通。
          </Typography.Paragraph>
          <label className="conn-field">
            <Typography.Text type="secondary">服务商</Typography.Text>
            <Select
              value={presetKey}
              options={MODEL_PRESETS.map((item) => ({ label: item.label, value: item.key }))}
              onChange={selectPreset}
            />
            <span className="conn-field-hint">{preset.hint}</span>
          </label>
          <label className="conn-field">
            <Typography.Text type="secondary">名称（可选）</Typography.Text>
            <Input
              value={values.name ?? ''}
              placeholder="例如：火山方舟 / DeepSeek"
              onChange={(event) => setField('name', event.target.value)}
            />
          </label>
          <label className="conn-field">
            <Typography.Text type="secondary">接口地址</Typography.Text>
            <Input
              value={values.base_url ?? ''}
              placeholder={preset.baseUrl || 'https://…/v1'}
              status={errors.base_url ? 'error' : undefined}
              onChange={(event) => setField('base_url', event.target.value)}
              onPressEnter={() => void save()}
            />
            {errors.base_url ? (
              <span className="conn-field-error">{errors.base_url}</span>
            ) : null}
          </label>
          <label className="conn-field">
            <Typography.Text type="secondary">默认模型</Typography.Text>
            <Input
              value={values.model ?? ''}
              placeholder={preset.model || '例如 deepseek-v4-pro'}
              status={errors.model ? 'error' : undefined}
              onChange={(event) => setField('model', event.target.value)}
              onPressEnter={() => void save()}
            />
            {errors.model ? <span className="conn-field-error">{errors.model}</span> : null}
          </label>
          <label className="conn-field">
            <Typography.Text type="secondary">API Key</Typography.Text>
            <Input.Password
              value={values.api_key ?? ''}
              placeholder={savedKey ? '已保存，留空不改' : keyRequired ? 'sk-…' : '本机地址可留空'}
              autoComplete="new-password"
              status={errors.api_key ? 'error' : undefined}
              onChange={(event) => setField('api_key', event.target.value)}
              onPressEnter={() => void save()}
            />
            {errors.api_key ? (
              <span className="conn-field-error">{errors.api_key}</span>
            ) : (
              <span className="conn-field-hint">
                {savedKey
                  ? '已保存的 Key 不回显；留空表示不改。'
                  : localUrl
                    ? '本机地址（localhost / 127.0.0.1）可不填 Key；保存后点「测试」。'
                    : 'Key 只保存在本机 data/connections.json，界面不回显。'}
              </span>
            )}
          </label>
        </div>
      </Modal>
    )
  }

  const item = target.item
  const fields = FIELDS[item.kind] ?? []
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
                onChange={(event) => setField(field.key, event.target.value)}
              />
            ) : (
              <Input
                value={values[field.key] ?? ''}
                placeholder={placeholder(field)}
                onChange={(event) => setField(field.key, event.target.value)}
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
