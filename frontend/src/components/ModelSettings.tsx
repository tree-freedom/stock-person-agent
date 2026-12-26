import { useCallback, useEffect, useState } from 'react'
import { Alert, Select, Typography, message } from 'antd'
import { api } from '../api'
import type { SettingsData } from '../types'

// 推理等级：默认档不传参数，由模型自己决定思考量；其余三档对应 reasoning_effort
const EFFORT_LABEL: Record<string, string> = { '': '默认', low: '低', medium: '中', high: '高' }

/** 研究用的模型和推理强度：改完对下一个研究任务生效，已完成的研报不受影响。 */
export default function ModelSettings() {
  const [settings, setSettings] = useState<SettingsData | null>(null)
  const [saving, setSaving] = useState(false)

  const refresh = useCallback(() => {
    api.settings().then(setSettings).catch(() => setSettings(null))
  }, [])

  useEffect(() => {
    void refresh()
    // 连接中心存了 / 删了模型连接后重新拉设置，避免左列还显示旧的未配置/旧模型清单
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
          ? { ...prev, research_model: result.research_model, research_effort: result.research_effort }
          : prev,
      )
      message.success(done)
    } catch (error) {
      message.error(error instanceof Error ? error.message : '切换失败')
    } finally {
      setSaving(false)
    }
  }

  if (!settings?.ark_configured) {
    return (
      <Alert
        type="warning"
        showIcon
        title="研究模型未配置"
        description="在右侧「系统 → 连接」里配置模型服务（Base URL / API Key / 默认模型）；也可以用 ARK_API_KEY 环境变量。"
      />
    )
  }

  return (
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
  )
}
