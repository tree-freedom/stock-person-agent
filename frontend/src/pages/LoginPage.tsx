import { useState } from 'react'
import type { FormEvent } from 'react'
import { Button, Input } from 'antd'
import { useAuth } from '../auth'

/** 登录页：项目自己的单账号登录（账号 + 密码），没有访客入口。 */
export default function LoginPage() {
  const { login } = useAuth()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const submit = async (event?: FormEvent) => {
    event?.preventDefault()
    if (busy) return
    if (!username.trim() || !password) {
      setError('请输入账号和密码')
      return
    }
    setBusy(true)
    setError('')
    try {
      await login(username.trim(), password)
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败')
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="login-page">
      <div className="login-card">
        <div className="login-brand">
          <span className="rail-mark">S</span>
          <div>
            <div className="login-name">stock-person-agent</div>
            <div className="login-sub">投研终端</div>
          </div>
        </div>
        <form
          className="login-form"
          onSubmit={(event) => {
            void submit(event)
          }}
        >
          <label className="login-field">
            <span>账号</span>
            <Input
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              placeholder="账号"
              autoComplete="username"
              size="large"
              autoFocus
            />
          </label>
          <label className="login-field">
            <span>密码</span>
            <Input.Password
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              placeholder="密码"
              autoComplete="current-password"
              size="large"
            />
          </label>
          {error ? <div className="login-error">{error}</div> : null}
          <Button type="primary" htmlType="submit" block size="large" loading={busy}>
            登录
          </Button>
        </form>
        <div className="login-note">
          仅用于研究与教育，不构成投资建议；不提供证券投资咨询或代客理财服务，不自动下单。
        </div>
      </div>
    </div>
  )
}
