/** 模型服务商预设：只做前端填表辅助，保存的仍是地址 / 模型名 / Key，不改保存结构。 */
export interface ModelPreset {
  key: string
  label: string
  /** 新建档案时默认填进「名称」的短名字，用户可改 */
  name: string
  baseUrl: string
  model: string
  requiresKey: boolean
  hint: string
}

export const DEFAULT_PRESET_KEY = 'ark'
export const CUSTOM_PRESET_KEY = 'custom'

/** 地址与默认模型按各服务商官方文档（2026-12 核对）填写；换服务商时只切下拉、再填 Key 即可。 */
export const MODEL_PRESETS: ModelPreset[] = [
  {
    key: 'ark',
    label: '火山方舟',
    name: '火山方舟',
    baseUrl: 'https://ark.cn-beijing.volces.com/api/coding/v3',
    model: 'ark-code-latest',
    requiresKey: true,
    hint: '火山方舟 Coding 接口；常用模型 ark-code-latest。',
  },
  {
    key: 'deepseek',
    label: 'DeepSeek',
    name: 'DeepSeek',
    baseUrl: 'https://api.deepseek.com',
    model: 'deepseek-v4-pro',
    requiresKey: true,
    hint: 'DeepSeek 官方接口；常用模型 deepseek-v4-pro。',
  },
  {
    key: 'qwen',
    label: '通义千问（DashScope 兼容模式）',
    name: '通义千问',
    baseUrl: 'https://dashscope.aliyuncs.com/compatible-mode/v1',
    model: 'qwen-plus',
    requiresKey: true,
    hint: '阿里云百炼 DashScope 的 OpenAI 兼容模式；常用模型 qwen-plus。',
  },
  {
    key: 'moonshot',
    label: 'Moonshot（月之暗面）',
    name: 'Moonshot',
    baseUrl: 'https://api.moonshot.cn/v1',
    model: 'kimi-k3.1-pro',
    requiresKey: true,
    hint: 'Kimi 开放平台；常用模型 kimi-k3.1-pro。',
  },
  {
    key: 'openrouter',
    label: 'OpenRouter',
    name: 'OpenRouter',
    baseUrl: 'https://openrouter.ai/api/v1',
    model: 'openai/gpt-5-mini',
    requiresKey: true,
    hint: '聚合多家模型；模型名带厂商前缀，示例 openai/gpt-5-mini。',
  },
  {
    key: 'ollama',
    label: '本地 Ollama',
    name: '本地 Ollama',
    baseUrl: 'http://localhost:11434/v1',
    model: 'llama3.2',
    requiresKey: false,
    hint: '本机 Ollama 的 OpenAI 兼容接口；API Key 可留空（服务端会忽略）。',
  },
  {
    key: CUSTOM_PRESET_KEY,
    label: '自定义',
    name: '',
    baseUrl: '',
    model: '',
    requiresKey: true,
    hint: '任意 OpenAI 兼容接口；自己填写接口地址和默认模型名。',
  },
]

export function presetByKey(key: string): ModelPreset {
  return (
    MODEL_PRESETS.find((preset) => preset.key === key) ??
    MODEL_PRESETS.find((preset) => preset.key === DEFAULT_PRESET_KEY) ??
    MODEL_PRESETS[0]
  )
}

function normalizeUrl(value: string): string {
  return (value || '').trim().replace(/\/+$/, '').toLowerCase()
}

/** 编辑已有档案时按地址反推服务商；匹配不上就落到「自定义」。 */
export function detectPresetKey(baseUrl: string): string {
  const target = normalizeUrl(baseUrl)
  if (!target) return DEFAULT_PRESET_KEY
  const matched = MODEL_PRESETS.find(
    (preset) => preset.baseUrl && normalizeUrl(preset.baseUrl) === target,
  )
  return matched ? matched.key : CUSTOM_PRESET_KEY
}

/** 与后端 connections.is_local_llm_base_url 一致：本机地址可以不带 Key。 */
export function isLocalBaseUrl(baseUrl: string): boolean {
  try {
    const url = new URL((baseUrl || '').trim())
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return false
    const host = url.hostname.toLowerCase()
    return host === 'localhost' || host === '127.0.0.1' || host === '::1' || host === '[::1]'
  } catch {
    return false
  }
}
