import { useState } from 'react'
import type { FormEvent } from 'react'
import { Button, Input } from 'antd'
import { useAuth } from '../auth'

/** 登录页：站长账号密码登录；或一键进入只读访客示例。 */
export default function LoginPage() {
  const { login, enterGuest } = useAuth()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [guestBusy, setGuestBusy] = useState(false)

  const submit = async (event?: FormEvent) => {
    event?.preventDefault()
    if (busy || guestBusy) return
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

  const guest = async () => {
    if (busy || guestBusy) return
    setGuestBusy(true)
    setError('')
    try {
      await enterGuest()
    } catch (err) {
      setError(err instanceof Error ? err.message : '访客入口暂时不可用')
    } finally {
      setGuestBusy(false)
    }
  }

  return (
    <div className="login-page">
      <div className="login-card">
        <div className="login-brand">
          <span className="rail-mark">A</span>
          <div>
            <div className="login-name">AlphaDesk</div>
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
              placeholder="站长账号"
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
          <Button type="primary" htmlType="submit" block size="large" loading={busy} disabled={guestBusy}>
            登录
          </Button>
        </form>
        <div className="login-divider">
          <span>或</span>
        </div>
        <Button
          className="login-guest"
          block
          size="large"
          loading={guestBusy}
          disabled={busy}
          onClick={() => void guest()}
        >
          访客体验
        </Button>
        <div className="login-guest-note">只读示例数据 · AI 助理每日 3 次</div>
      </div>
    </div>
  )
}
