import { useEffect } from 'react'
import { Navigate, useNavigate, useSearchParams } from 'react-router-dom'
import { Button, Card } from 'antd'
import { ArrowLeftOutlined } from '@ant-design/icons'
import ModelSettings from '../components/ModelSettings'
import ModelSetupNotice from '../components/ModelSetupNotice'
import PreferencePanel from '../components/PreferencePanel'
import TasksPage from './TasksPage'
import { useAuth } from '../auth'

/**
 * 设置：平时不看的都收在这里，一页放完。
 * 左列是智能体记住的东西（记忆）和研究模型，右列是系统运行状态。
 * 「我的交易」已经挪到「我的」页——旧链接 ?tab=trades 直接跳过去。
 */
export default function SettingsPage() {
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const { me, logout } = useAuth()
  const focus = params.get('focus')
  // 「去配置」跳过来时滚到模型服务那一行；系统卡片是异步加载的，元素没出现就短轮询等待
  useEffect(() => {
    if (focus !== 'connection-llm') return
    let cancelled = false
    let attempts = 0
    let timer: number | undefined
    const tryScroll = () => {
      if (cancelled) return
      const target = document.getElementById('connection-llm')
      if (target) {
        target.scrollIntoView({ behavior: 'smooth', block: 'center' })
        target.classList.add('conn-row-focus')
        window.setTimeout(() => target.classList.remove('conn-row-focus'), 2400)
        return
      }
      if (attempts < 30) {
        attempts += 1
        timer = window.setTimeout(tryScroll, 150)
      }
    }
    timer = window.setTimeout(tryScroll, 150)
    return () => {
      cancelled = true
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [focus])

  if (params.get('tab') === 'trades') return <Navigate to="/me?tab=trades" replace />

  return (
    <div className="settings-page">
      <ModelSetupNotice />
      <div className="settings-head">
        <Button type="text" icon={<ArrowLeftOutlined />} onClick={() => navigate('/')} className="back-button">返回今天</Button>
        {me?.auth_enabled && me.user ? (
          <div className="settings-account">
            <span className="settings-account-name">{me.user.display_name || me.user.username}</span>
            <Button type="text" size="small" onClick={() => void logout()}>退出登录</Button>
          </div>
        ) : null}
      </div>
      <div className="settings-grid">
        <div className="settings-col">
          <section className="settings-section">
            <h2 className="settings-section-title">记忆</h2>
            <PreferencePanel />
          </section>
          <section className="settings-section">
            <h2 className="settings-section-title">研究模型</h2>
            <Card className="settings-model-card">
              <ModelSettings />
            </Card>
          </section>
        </div>
        <section className="settings-section">
          <h2 className="settings-section-title">系统</h2>
          <TasksPage />
        </section>
      </div>
    </div>
  )
}
