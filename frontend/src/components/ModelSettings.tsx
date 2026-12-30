import { useCallback, useEffect, useState } from 'react'
import { Alert, Button, Input, InputNumber, Select, Typography, message } from 'antd'
import { api } from '../api'
import type { LlmRuntimeSettings, ModelRoleConfig, SettingsData } from '../types'

// 推理等级：默认档不传参数，由模型自己决定思考量；其余三档对应 reasoning_effort
export const EFFORT_LABEL: Record<string, string> = { '': '默认', low: '低', medium: '中', high: '高' }

const ROLE_ROWS: Array<{ key: string; label: string; hint: string }> = [
  { key: 'research', label: '研究', hint: '个股研究、深度研报' },
  { key: 'assistant', label: '助理', hint: 'AI 助理对话' },
  { key: 'background', label: '后台整理', hint: '今日推荐、计划、记忆整理等后台任务' },
  { key: 'rule_draft', label: '复盘草案', hint: '复盘规则草案' },
  { key: 'evaluation', label: '评测', hint: '离线评测与打分' },
]

interface RuntimeDraft {
  timeout_seconds: number | null
  max_retries: number | null
  research_context_chars: number | null
}

/** 研究用的模型、推理强度、按功能选模型与运行参数：改完对下一个任务生效，已完成的研报不受影响。 */
export default function ModelSettings() {
  const [settings, setSettings] = useState<SettingsData | null>(null)
  const [saving, setSaving] = useState(false)
  const [savingRuntime, setSavingRuntime] = useState(false)
  const [roleDraft, setRoleDraft] = useState<ModelRoleConfig>({})
  const [runtimeDraft, setRuntimeDraft] = useState<RuntimeDraft | null>(null)

  const refresh = useCallback(() => {
    api
      .settings()
      .then((data) => {
        setSettings(data)
        setRoleDraft(data.model_roles ?? {})
        setRuntimeDraft({
          timeout_seconds: data.llm_runtime?.timeout_seconds ?? null,
          max_retries: data.llm_runtime?.max_retries ?? null,
          research_context_chars: data.llm_runtime?.research_context_chars ?? null,
        })
      })
      .catch(() => setSettings(null))
  }, [])

  useEffect(() => {
    void refresh()
    // 连接中心存了 / 删了模型档案后重新拉设置，避免左列还显示旧的未配置 / 旧模型清单 / 旧可选档案
    window.addEventListener('sa-connections-changed', refresh)
    return () => window.removeEventListener('sa-connections-changed', refresh)
  }, [refresh])

  const change = async (
    payload: { research_model?: string; research_effort?: string },
    done: string,
  ) => {
    setSaving(true)
    try {
      const result = await api.updateSettings(payload)
      setSettings((prev) =>
        prev
          ? {
              ...prev,
              research_model: result.research_model,
              research_effort: result.research_effort,
              model_roles: result.model_roles ?? prev.model_roles,
              llm_runtime: result.llm_runtime ?? prev.llm_runtime,
            }
          : prev,
      )
      // 广播给顶部「研究模型」状态卡和连接行，模型名 / 推理等级同步更新
      window.dispatchEvent(new Event('sa-settings-changed'))
      message.success(done)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '切换失败')
    } finally {
      setSaving(false)
    }
  }

  const saveRole = async (role: string, nextRow: { profile: string; model: string }) => {
    setSaving(true)
    try {
      const result = await api.updateSettings({ model_roles: { [role]: nextRow } })
      setSettings((prev) => (prev ? { ...prev, model_roles: result.model_roles } : prev))
      setRoleDraft(result.model_roles ?? {})
      window.dispatchEvent(new Event('sa-settings-changed'))
      message.success('按功能选模型已更新')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败')
      void refresh()
    } finally {
      setSaving(false)
    }
  }

  const onRoleProfileChange = (role: string, profileId: string) => {
    const option = settings?.profile_options.find((item) => item.id === profileId)
    const nextRow = profileId
      ? { profile: profileId, model: option?.model ?? '' }
      : { profile: '', model: '' }
    setRoleDraft((prev) => ({ ...prev, [role]: nextRow }))
    void saveRole(role, nextRow)
  }

  const onRoleModelChange = (role: string, value: string) => {
    setRoleDraft((prev) => {
      const row = prev[role] ?? { profile: '', model: '' }
      return { ...prev, [role]: { ...row, model: value } }
    })
  }

  const commitRoleModel = (role: string) => {
    if (!settings) return
    const row = roleDraft[role] ?? { profile: '', model: '' }
    if (!row.profile) return
    const trimmed = row.model.trim()
    const saved = settings.model_roles[role]?.model ?? ''
    if (!trimmed) {
      const option = settings.profile_options.find((item) => item.id === row.profile)
      const restored = option?.model ?? ''
      message.warning('模型名不能为空，已恢复该档案的默认模型')
      setRoleDraft((prev) => ({ ...prev, [role]: { profile: row.profile, model: restored } }))
      if (restored && restored !== saved) void saveRole(role, { profile: row.profile, model: restored })
      return
    }
    if (trimmed === saved) return
    setRoleDraft((prev) => ({ ...prev, [role]: { profile: row.profile, model: trimmed } }))
    void saveRole(role, { profile: row.profile, model: trimmed })
  }

  const updateRuntime = (key: keyof LlmRuntimeSettings, value: number | null) => {
    setRuntimeDraft((prev) => (prev ? { ...prev, [key]: value } : prev))
  }

  const saveRuntime = async () => {
    if (!runtimeDraft) return
    const { timeout_seconds: timeout, max_retries: retries, research_context_chars: chars } = runtimeDraft
    if (timeout == null || retries == null || chars == null) {
      message.warning('请把三个运行参数都填上')
      return
    }
    setSavingRuntime(true)
    try {
      const result = await api.updateSettings({
        llm_runtime: {
          timeout_seconds: timeout,
          max_retries: retries,
          research_context_chars: chars,
        },
      })
      setSettings((prev) => (prev ? { ...prev, llm_runtime: result.llm_runtime } : prev))
      setRuntimeDraft({
        timeout_seconds: result.llm_runtime.timeout_seconds,
        max_retries: result.llm_runtime.max_retries,
        research_context_chars: result.llm_runtime.research_context_chars,
      })
      window.dispatchEvent(new Event('sa-settings-changed'))
      message.success('运行参数已保存，下一个任务生效')
    } catch (error) {
      message.error(error instanceof Error ? error.message : '保存失败')
    } finally {
      setSavingRuntime(false)
    }
  }

  if (!settings || !settings.ark_configured) {
    return (
      <Alert
        type="warning"
        showIcon
        title="研究模型未配置"
        description="在「系统 → 连接 → 模型服务」里添加一条模型档案（接口地址 / 默认模型 / API Key），保存后点「测试」确认能通；也可以用 ARK_API_KEY 环境变量。"
      />
    )
  }

  const runtime = runtimeDraft ?? settings.llm_runtime

  return (
    <div className="model-settings">
      <div className="settings-fields">
        <label className="settings-field">
          <Typography.Text type="secondary">模型</Typography.Text>
          <Select
            value={settings.research_model}
            options={settings.models.map((name) => ({ label: name, value: name }))}
            onChange={(value) => void change({ research_model: value }, `研究模型已切到 ${value}，下一个任务生效`)}
            disabled={saving}
            showSearch
          />
        </label>
        <label className="settings-field">
          <Typography.Text type="secondary">推理等级</Typography.Text>
          <Select
            value={settings.research_effort}
            options={settings.efforts.map((level) => ({ label: EFFORT_LABEL[level] ?? level, value: level }))}
            onChange={(value) => void change({ research_effort: value }, '推理等级已更新，下一个任务生效')}
            disabled={saving}
          />
        </label>
      </div>

      <div className="model-settings-block">
        <div className="model-settings-head">
          <Typography.Text strong>按功能选模型</Typography.Text>
          <Typography.Text type="secondary" className="model-settings-note">
            默认全部跟随研究模型；只有手动给某功能指定别的档案，该功能的数据才发给那家服务商。
          </Typography.Text>
        </div>
        {settings.profile_options.length === 0 && (
          <div className="conn-note">还没有启用的模型档案；先到「连接 → 模型服务」添加一条档案，才能给单个功能指定别的模型。</div>
        )}
        {ROLE_ROWS.map((rowInfo) => {
          const row = roleDraft[rowInfo.key] ?? settings.model_roles[rowInfo.key] ?? { profile: '', model: '' }
          const options = [
            { label: '跟随研究模型（默认）', value: '' },
            ...settings.profile_options.map((item) => ({
              label: `${item.name}${item.is_default ? '（默认档案）' : ''} · ${item.model}`,
              value: item.id,
            })),
          ]
          const stale =
            Boolean(row.profile) && !settings.profile_options.some((item) => item.id === row.profile)
          if (stale) {
            options.push({ label: '原档案已停用或被删除，请重选', value: row.profile })
          }
          return (
            <div className="model-role-row" key={rowInfo.key}>
              <div className="model-role-label">
                <Typography.Text strong>{rowInfo.label}</Typography.Text>
                <span className="model-role-hint">{stale ? '原档案不可用，已回退研究模型' : rowInfo.hint}</span>
              </div>
              <div className="model-role-controls">
                <Select
                  value={row.profile}
                  options={options}
                  status={stale ? 'warning' : undefined}
                  onChange={(value) => onRoleProfileChange(rowInfo.key, value)}
                  disabled={saving}
                />
                {row.profile && !stale && (
                  <Input
                    value={row.model}
                    placeholder="模型名，留空会恢复该档案默认模型"
                    disabled={saving}
                    onChange={(event) => onRoleModelChange(rowInfo.key, event.target.value)}
                    onBlur={() => commitRoleModel(rowInfo.key)}
                    onPressEnter={(event) => (event.target as HTMLInputElement).blur()}
                  />
                )}
              </div>
            </div>
          )
        })}
      </div>

      <div className="model-settings-block">
        <div className="model-settings-head">
          <Typography.Text strong>运行参数</Typography.Text>
          <Typography.Text type="secondary" className="model-settings-note">
            超时 1–3600 秒，失败重试 0–10 次，研究材料上限 500–500000 字符；保存后下一个任务生效。
          </Typography.Text>
        </div>
        <div className="runtime-fields">
          <label className="settings-field">
            <Typography.Text type="secondary">超时（秒）</Typography.Text>
            <InputNumber
              min={1}
              max={3600}
              value={runtime.timeout_seconds}
              onChange={(value) => updateRuntime('timeout_seconds', value)}
              style={{ width: '100%' }}
            />
          </label>
          <label className="settings-field">
            <Typography.Text type="secondary">失败重试（次）</Typography.Text>
            <InputNumber
              min={0}
              max={10}
              precision={0}
              value={runtime.max_retries}
              onChange={(value) => updateRuntime('max_retries', value)}
              style={{ width: '100%' }}
            />
          </label>
          <label className="settings-field">
            <Typography.Text type="secondary">研究材料上限（字符）</Typography.Text>
            <InputNumber
              min={500}
              max={500000}
              step={500}
              precision={0}
              value={runtime.research_context_chars}
              onChange={(value) => updateRuntime('research_context_chars', value)}
              style={{ width: '100%' }}
            />
          </label>
        </div>
        <div className="runtime-actions">
          <Button type="primary" loading={savingRuntime} onClick={() => void saveRuntime()}>
            保存运行参数
          </Button>
        </div>
      </div>
    </div>
  )
}
