import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'
import { api } from './api'
import type { AuthMe } from './types'

interface AuthContextValue {
  me: AuthMe | null
  loading: boolean
  refresh: () => Promise<AuthMe | null>
  login: (username: string, password: string) => Promise<void>
  logout: () => Promise<void>
}

const AuthContext = createContext<AuthContextValue | null>(null)

const LOGGED_OUT: AuthMe = { authenticated: false, auth_enabled: true, user: null }

export function AuthProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<AuthMe | null>(null)
  const [loading, setLoading] = useState(true)

  const refresh = useCallback(async () => {
    try {
      const payload = await api.authMe()
      setMe(payload)
      return payload
    } catch {
      setMe(LOGGED_OUT)
      return null
    }
  }, [])

  useEffect(() => {
    let alive = true
    api
      .authMe()
      .then((payload) => {
        if (!alive) return
        setMe(payload)
      })
      .catch(() => {
        if (!alive) return
        setMe(LOGGED_OUT)
      })
      .finally(() => {
        if (alive) setLoading(false)
      })
    return () => {
      alive = false
    }
  }, [])

  useEffect(() => {
    const onExpired = () => {
      void refresh()
    }
    window.addEventListener('sa-unauthorized', onExpired)
    return () => window.removeEventListener('sa-unauthorized', onExpired)
  }, [refresh])

  const login = useCallback(async (username: string, password: string) => {
    const payload = await api.authLogin(username, password)
    setMe(payload)
  }, [])

  const logout = useCallback(async () => {
    try {
      await api.authLogout()
    } catch {
      // 会话可能已经过期：照样回登录页
    }
    setMe(LOGGED_OUT)
  }, [])

  const value = useMemo(
    () => ({ me, loading, refresh, login, logout }),
    [me, loading, refresh, login, logout],
  )
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth 必须在 AuthProvider 内使用')
  return ctx
}

/** 仅主人可管理账号与系统设置；本机未启用登录时后端返回本地主人角色。 */
export function isOwner(me: AuthMe | null): boolean {
  return me?.authenticated === true && me.user?.role === 'owner'
}
