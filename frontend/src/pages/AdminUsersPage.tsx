import { useCallback, useEffect, useState } from 'react'
import { Navigate, useNavigate } from 'react-router-dom'
import type { TableProps } from 'antd'
import { Button, Card, Empty, Input, Modal, Select, Skeleton, Space, Table, message } from 'antd'
import { ArrowLeftOutlined, KeyOutlined, ReloadOutlined, UserAddOutlined } from '@ant-design/icons'
import { api } from '../api'
import { isOwner, useAuth } from '../auth'
import { dateTime } from '../format'
import { StateTag } from '../components/StateTag'
import type { AdminUser } from '../types'

const ROLE_LABEL: Record<string, string> = {
  owner: '主人',
  user: '普通账号',
  test: '测试账号',
}

const ROLE_OPTIONS = [
  { value: 'user', label: '普通账号' },
  { value: 'test', label: '测试账号' },
]

const USERNAME_RE = /^[A-Za-z0-9][A-Za-z0-9_.-]{1,63}$/
const PASSWORD_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%*-_'

function validateUsername(username: string): string {
  if (!USERNAME_RE.test(username)) {
    return '用户名需为 2-64 位字母、数字、点、下划线或连字符，且以字母或数字开头'
  }
  return ''
}

function validatePassword(password: string): string {
  if (password.length < 8) return '密码至少 8 位'
  if (password.length > 128) return '密码最多 128 位'
  return ''
}

/** 浏览器端生成随机密码填入掩码输入框；提交后清空，不写日志、不在界面回显。 */
function randomPassword(length = 20): string {
  const values = new Uint32Array(length)
  globalThis.crypto.getRandomValues(values)
  return Array.from(
    values,
    (value) => PASSWORD_ALPHABET[value % PASSWORD_ALPHABET.length],
  ).join('')
}

export default function AdminUsersPage() {
  const navigate = useNavigate()
  const { me } = useAuth()
  const owner = isOwner(me)
  const [users, setUsers] = useState<AdminUser[]>([])
  const [loading, setLoading] = useState(true)
  const [refreshing, setRefreshing] = useState(false)
  const [error, setError] = useState('')
  const [busyId, setBusyId] = useState<number | null>(null)

  const [createOpen, setCreateOpen] = useState(false)
  const [username, setUsername] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [createRole, setCreateRole] = useState<'user' | 'test'>('user')
  const [createPassword, setCreatePassword] = useState('')
  const [createError, setCreateError] = useState('')
  const [creating, setCreating] = useState(false)

  const [resetTarget, setResetTarget] = useState<AdminUser | null>(null)
  const [resetPassword, setResetPassword] = useState('')
  const [resetError, setResetError] = useState('')
  const [resetting, setResetting] = useState(false)

  const load = useCallback(async (quiet = false) => {
    if (quiet) setRefreshing(true)
    else setLoading(true)
    setError('')
    try {
      const payload = await api.adminUsers()
      setUsers(payload.items)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载失败')
    } finally {
      setLoading(false)
      setRefreshing(false)
    }
  }, [])

  useEffect(() => {
    if (!owner) return
    void load()
  }, [owner, load])

  const changeRole = async (user: AdminUser, nextRole: 'user' | 'test') => {
    setBusyId(user.id)
    try {
      const updated = await api.adminUpdateUser(user.id, { role: nextRole })
      setUsers((prev) => prev.map((item) => (item.id === updated.id ? updated : item)))
      message.success(`已将 ${user.username} 改为${ROLE_LABEL[nextRole]}`)
    } catch (err) {
      message.error(err instanceof Error ? err.message : '改角色失败')
    } finally {
      setBusyId(null)
    }
  }

  const toggleDisabled = async (user: AdminUser) => {
    const nextDisabled = !user.disabled
    setBusyId(user.id)
    try {
      const updated = await api.adminUpdateUser(user.id, { disabled: nextDisabled })
      setUsers((prev) => prev.map((item) => (item.id === updated.id ? updated : item)))
      message.success(
        nextDisabled
          ? `已停用 ${user.username}，该账号的登录会话已失效`
          : `已启用 ${user.username}`,
      )
    } catch (err) {
      message.error(err instanceof Error ? err.message : '操作失败')
    } finally {
      setBusyId(null)
    }
  }

  const openCreate = () => {
    setUsername('')
    setDisplayName('')
    setCreateRole('user')
    setCreatePassword('')
    setCreateError('')
    setCreateOpen(true)
  }

  const closeCreate = () => {
    setCreateOpen(false)
    setCreatePassword('')
    setCreateError('')
  }

  const submitCreate = async () => {
    const name = username.trim()
    const problem = validateUsername(name) || validatePassword(createPassword)
    if (problem) {
      setCreateError(problem)
      return
    }
    setCreateError('')
    setCreating(true)
    try {
      await api.adminCreateUser({
        username: name,
        password: createPassword,
        role: createRole,
        display_name: displayName.trim(),
      })
      closeCreate()
      message.success(`已创建${ROLE_LABEL[createRole]} ${name}`)
      await load(true)
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : '创建失败')
    } finally {
      setCreating(false)
    }
  }

  const openReset = (user: AdminUser) => {
    setResetTarget(user)
    setResetPassword('')
    setResetError('')
  }

  const closeReset = () => {
    setResetTarget(null)
    setResetPassword('')
    setResetError('')
  }

  const submitReset = async () => {
    if (!resetTarget) return
    const problem = validatePassword(resetPassword)
    if (problem) {
      setResetError(problem)
      return
    }
    setResetError('')
    setResetting(true)
    try {
      await api.adminResetPassword(resetTarget.id, resetPassword)
      const name = resetTarget.username
      closeReset()
      message.success(`已重置 ${name} 的密码，原有登录会话已失效`)
    } catch (err) {
      setResetError(err instanceof Error ? err.message : '重置失败')
    } finally {
      setResetting(false)
    }
  }

  if (!owner) return <Navigate to="/" replace />

  const columns: TableProps<AdminUser>['columns'] = [
    {
      title: '账号',
      key: 'account',
      width: 260,
      render: (_, user) => (
        <div className="admin-user-cell">
          <strong>{user.display_name || user.username}</strong>
          <span>
            @{user.username}
            {user.created_at ? ` · 创建于 ${dateTime(user.created_at)}` : ''}
          </span>
        </div>
      ),
    },
    {
      title: '角色',
      dataIndex: 'role',
      width: 150,
      render: (value: string, user) =>
        value === 'owner' ? (
          <StateTag tone="neutral">{ROLE_LABEL.owner}</StateTag>
        ) : (
          <Select
            size="small"
            className="admin-role-select"
            value={value}
            disabled={busyId === user.id}
            aria-label={`${user.username} 的角色`}
            options={ROLE_OPTIONS}
            onChange={(next) => void changeRole(user, next as 'user' | 'test')}
          />
        ),
    },
    {
      title: '状态',
      key: 'status',
      width: 96,
      render: (_, user) =>
        user.disabled ? (
          <StateTag tone="bad">已停用</StateTag>
        ) : (
          <StateTag tone="ok">正常</StateTag>
        ),
    },
    {
      title: '最近登录',
      dataIndex: 'last_login_at',
      width: 170,
      render: (value: string | null) =>
        value ? dateTime(value) : <span className="admin-muted">从未登录</span>,
    },
    {
      title: '操作',
      key: 'actions',
      width: 230,
      render: (_, user) =>
        user.role === 'owner' ? (
          <span className="admin-muted">主人账号受保护</span>
        ) : (
          <Space size={8} wrap>
            <Button
              size="small"
              danger={!user.disabled}
              loading={busyId === user.id}
              onClick={() => void toggleDisabled(user)}
            >
              {user.disabled ? '启用' : '停用'}
            </Button>
            <Button size="small" icon={<KeyOutlined />} onClick={() => openReset(user)}>
              重置密码
            </Button>
          </Space>
        ),
    },
  ]

  return (
    <div className="admin-page">
      <div className="settings-head">
        <Button
          type="text"
          icon={<ArrowLeftOutlined />}
          onClick={() => navigate('/')}
          className="back-button"
        >
          返回今天
        </Button>
        <Space wrap>
          <Button
            size="small"
            type="text"
            icon={<ReloadOutlined />}
            className="btn-quiet"
            loading={refreshing}
            onClick={() => void load(true)}
          >
            刷新
          </Button>
          <Button type="primary" size="small" icon={<UserAddOutlined />} onClick={openCreate}>
            新建账号
          </Button>
        </Space>
      </div>
      <div>
        <h1 className="admin-title">账号管理</h1>
        <p className="admin-sub">
          只由主人建号，不开放注册；可停用 / 启用、改角色与重置密码。停用或重置密码后，该账号已登录的会话立即失效。
        </p>
      </div>
      <Card className="workspace-card admin-card">
        {loading ? (
          <Skeleton active paragraph={{ rows: 5 }} />
        ) : error ? (
          <div className="admin-error-block" role="alert">
            <span>{error}</span>
            <Button size="small" onClick={() => void load()}>重试</Button>
          </div>
        ) : (
          <Table
            rowKey="id"
            size="small"
            columns={columns}
            dataSource={users}
            pagination={false}
            scroll={{ x: 900 }}
            locale={{
              emptyText: (
                <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="还没有账号" />
              ),
            }}
          />
        )}
      </Card>

      <Modal
        open={createOpen}
        title="新建账号"
        okText="创建"
        cancelText="取消"
        onOk={() => void submitCreate()}
        onCancel={closeCreate}
        confirmLoading={creating}
        destroyOnHidden
      >
        <div className="admin-form">
          <div className="admin-field">
            <label htmlFor="admin-create-username">用户名</label>
            <Input
              id="admin-create-username"
              value={username}
              maxLength={64}
              autoComplete="off"
              placeholder="2-64 位字母、数字、点、下划线或连字符"
              onChange={(event) => setUsername(event.target.value)}
            />
          </div>
          <div className="admin-field">
            <label htmlFor="admin-create-display">显示名（可选）</label>
            <Input
              id="admin-create-display"
              value={displayName}
              maxLength={64}
              placeholder="留空则与用户名相同"
              onChange={(event) => setDisplayName(event.target.value)}
            />
          </div>
          <div className="admin-field">
            <label htmlFor="admin-create-role">角色</label>
            <Select
              id="admin-create-role"
              value={createRole}
              options={ROLE_OPTIONS}
              onChange={(value) => setCreateRole(value as 'user' | 'test')}
            />
          </div>
          <div className="admin-field">
            <label htmlFor="admin-create-password">初始密码</label>
            <div className="admin-password-row">
              <Input.Password
                id="admin-create-password"
                value={createPassword}
                maxLength={128}
                autoComplete="new-password"
                placeholder="至少 8 位"
                onChange={(event) => setCreatePassword(event.target.value)}
              />
              <Button onClick={() => setCreatePassword(randomPassword())}>随机生成</Button>
            </div>
          </div>
          {createError ? (
            <div className="admin-form-error" role="alert">{createError}</div>
          ) : null}
          <p className="admin-form-note">
            密码只保存哈希，创建后列表与接口都不回显；请当场转交给账号使用者。
          </p>
        </div>
      </Modal>

      <Modal
        open={resetTarget !== null}
        title={resetTarget ? `重置密码 · ${resetTarget.username}` : '重置密码'}
        okText="重置密码"
        cancelText="取消"
        onOk={() => void submitReset()}
        onCancel={closeReset}
        confirmLoading={resetting}
        destroyOnHidden
      >
        <div className="admin-form">
          <div className="admin-field">
            <label htmlFor="admin-reset-password">新密码</label>
            <div className="admin-password-row">
              <Input.Password
                id="admin-reset-password"
                value={resetPassword}
                maxLength={128}
                autoComplete="new-password"
                placeholder="至少 8 位"
                onChange={(event) => setResetPassword(event.target.value)}
              />
              <Button onClick={() => setResetPassword(randomPassword())}>随机生成</Button>
            </div>
          </div>
          {resetError ? (
            <div className="admin-form-error" role="alert">{resetError}</div>
          ) : null}
          <p className="admin-form-note">
            重置后该账号全部登录会话立即失效，需用新密码重新登录；密码只保存哈希，提交后不再显示。
          </p>
        </div>
      </Modal>
    </div>
  )
}
