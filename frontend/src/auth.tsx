import { createContext, useCallback, useContext, useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'
import { api, setGuestMode } from './api'
import type { AuthMe } from './types'

interface AuthContextValue {
  me: AuthMe | null
  loading: boolean
  isGuest: boolean
  refresh: () => Promise<AuthMe | null>
  login: (username: string, password: string) => Promise<void>
  enterGuest: () => Promise<void>
  logout: () => Promise<void>
}

const AuthContext = createContext<AuthContextValue | null>(null)

const LOGGED_OUT: AuthMe = { authenticated: false, auth_enabled: true, user: null, guest: null }

function applyGuest(payload: AuthMe | null) {
  setGuestMode(payload?.user?.role === 'guest')
  return payload
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [me, setMe] = useState<AuthMe | null>(null)
  const [loading, setLoading] = useState(true)

  const refresh = useCallback(async () => {
    try {
      const payload = applyGuest(await api.authMe())
      setMe(payload)
      return payload
    } catch {
      applyGuest(null)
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
        applyGuest(payload)
        setMe(payload)
      })
      .catch(() => {
        if (!alive) return
        applyGuest(null)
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
    const payload = applyGuest(await api.authLogin(username, password))
    setMe(payload)
  }, [])

  const enterGuest = useCallback(async () => {
    const payload = applyGuest(await api.authGuest())
    setMe(payload)
  }, [])

  const logout = useCallback(async () => {
    try {
      await api.authLogout()
    } catch {
      // 会话可能已经过期：照样回登录页
    }
    applyGuest(LOGGED_OUT)
    setMe(LOGGED_OUT)
  }, [])

  const isGuest = me?.user?.role === 'guest'
  const value = useMemo(
    () => ({ me, loading, isGuest, refresh, login, enterGuest, logout }),
    [me, loading, isGuest, refresh, login, enterGuest, logout],
  )
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error('useAuth 必须在 AuthProvider 内使用')
  return ctx
}
