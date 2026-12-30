import { useEffect, useState } from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import { Alert, Button } from 'antd'
import { api } from '../api'
import { isOwner, useAuth } from '../auth'

/**
 * 未配置模型服务时固定在「今天」和设置页顶部的提示条。
 * 配置成功后 /api/health 返回 ark_configured=true，事件一到就自动收起。
 */
export default function ModelSetupNotice() {
  const navigate = useNavigate()
  const location = useLocation()
  const { me } = useAuth()
  const owner = isOwner(me)
  const [missing, setMissing] = useState(false)

  useEffect(() => {
    if (!owner) {
      setMissing(false)
      return
    }
    let alive = true
    const refresh = () => {
      api
        .health()
        .then((payload) => {
          if (alive) setMissing(!payload?.ark_configured)
        })
        .catch(() => {
          // 探活失败不打扰页面，保持原状态
        })
    }
    void refresh()
    window.addEventListener('sa-connections-changed', refresh)
    window.addEventListener('sa-settings-changed', refresh)
    return () => {
      alive = false
      window.removeEventListener('sa-connections-changed', refresh)
      window.removeEventListener('sa-settings-changed', refresh)
    }
  }, [owner])

  const goConfigure = () => {
    const onSettings = location.pathname === '/settings'
    navigate('/settings?focus=connection-llm')
    if (!onSettings) return
    // 已经在设置页且 URL 可能没变化：这里直接滚到模型服务卡片并短暂高亮
    window.setTimeout(() => {
      const target = document.getElementById('connection-llm')
      if (!target) return
      target.scrollIntoView({ behavior: 'smooth', block: 'center' })
      target.classList.add('conn-row-focus')
      window.setTimeout(() => target.classList.remove('conn-row-focus'), 2400)
    }, 60)
  }

  if (!owner || !missing) return null

  return (
    <div className="model-setup-notice" role="status">
      <Alert
        type="warning"
        showIcon
        title="还没有可用的模型服务"
        description="添加一条模型档案（接口地址、默认模型、API Key），保存后点「测试」确认能通；未配置时研究、助理和今日推荐不会工作。"
        action={
          <Button type="primary" size="small" onClick={goConfigure}>
            去配置
          </Button>
        }
      />
    </div>
  )
}
