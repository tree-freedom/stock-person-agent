import { useEffect } from 'react'
import { Navigate, useNavigate, useSearchParams } from 'react-router-dom'
import { Button, Card } from 'antd'
import { ArrowLeftOutlined } from '@ant-design/icons'
import ModelSettings from '../components/ModelSettings'
import ModelSetupNotice from '../components/ModelSetupNotice'
import OpportunityMailPanel from '../components/OpportunityMailPanel'
import PreferencePanel from '../components/PreferencePanel'
import SecurityRegistrationPanel from '../components/SecurityRegistrationPanel'
import { StateTag } from '../components/StateTag'
import TasksPage from './TasksPage'
import { isOwner, useAuth } from '../auth'

/**
 * 设置：平时不看的都收在这里，一页放完。
 * 主人：左列记忆 + 研究模型，右列系统运行状态。
 * 非主人：只保留自己的「记忆」与退出登录；模型 / 系统设置由主人管理，入口直接隐藏。
 * 「我的交易」已经挪到「我的」页——旧链接 ?tab=trades 直接跳过去。
 */
export default function SettingsPage() {
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const { me, logout } = useAuth()
  const owner = isOwner(me)
  const focus = params.get('focus')
  // 「去配置」跳过来时滚到模型服务那一行；系统卡片是异步加载的，元素没出现就短轮询等待
  useEffect(() => {
    if (focus !== 'connection-llm' || !owner) return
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
  }, [focus, owner])

  if (params.get('tab') === 'trades') return <Navigate to="/me?tab=trades" replace />

  const roleLabel = me?.user?.role === 'test' ? '测试账号' : '普通账号'

  return (
    <div className="settings-page">
      <ModelSetupNotice />
      <div className="settings-head">
        <Button type="text" icon={<ArrowLeftOutlined />} onClick={() => navigate('/')} className="back-button">返回今天</Button>
        {me?.auth_enabled && me.user ? (
          <div className="settings-account">
            <span className="settings-account-name">{me.user.display_name || me.user.username}</span>
            {!owner ? (
              <StateTag tone={me.user.role === 'test' ? 'warn' : 'neutral'}>{roleLabel}</StateTag>
            ) : null}
            <Button type="text" size="small" onClick={() => void logout()}>退出登录</Button>
          </div>
        ) : null}
      </div>
      {!owner ? (
        <p className="settings-role-note">
          当前是{roleLabel}：研究模型与系统设置由主人管理，这里只保留你的个人记忆；本账号不会发送飞书 / Webhook 等外部通知。
        </p>
      ) : null}
      <div className={'settings-grid' + (owner ? '' : ' settings-grid--single')}>
        <div className="settings-col">
          <section className="settings-section">
            <h2 className="settings-section-title">记忆</h2>
            <PreferencePanel />
          </section>
          {owner ? (
            <section className="settings-section">
              <h2 className="settings-section-title">研究模型</h2>
              <Card className="settings-model-card">
                <ModelSettings />
              </Card>
            </section>
          ) : null}
          {owner ? (
            <section className="settings-section settings-opportunity-section">
              <h2 className="settings-section-title">机会邮件</h2>
              <Card className="settings-model-card">
                <OpportunityMailPanel />
              </Card>
            </section>
          ) : null}
        </div>
        {owner ? (
          <section className="settings-section">
            <h2 className="settings-section-title">系统</h2>
            <TasksPage />
          </section>
        ) : null}
      </div>
      {owner ? (
        <section className="settings-section settings-registration-section">
          <h2 className="settings-section-title">标的补登记记录</h2>
          <Card className="settings-model-card">
            <SecurityRegistrationPanel />
          </Card>
        </section>
      ) : null}
    </div>
  )
}
