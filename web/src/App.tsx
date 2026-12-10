import { useCallback, useEffect, useMemo, useState } from 'react'
import { HttpApi } from './api/client'
import { MockApi } from './api/mock'
import type { Api, Me, Notification, SessionSummary } from './api/types'
import { useAuthApi } from './auth'
import { config } from './config'
import { ApprovalsInbox } from './components/ApprovalsInbox'
import { ChatView } from './components/ChatView'
import { Header } from './components/Header'
import { Notifications } from './components/Notifications'
import { StandingPage } from './components/StandingPage'
import { Sidebar, type View } from './components/Sidebar'
import { markRead, upsertNotification } from './state/notifications'
import { ToastProvider, toastError, useToast } from './components/Toasts'

function Shell({ api, onLogout }: { api: Api; onLogout: () => void }) {
  const [me, setMe] = useState<Me | null>(null)
  const [sessions, setSessions] = useState<SessionSummary[] | null>(null)
  const [view, setView] = useState<View>({ kind: 'none' })
  const [count, setCount] = useState(0)
  const [notes, setNotes] = useState<Notification[]>([])
  const [refreshKey, setRefreshKey] = useState(0)
  const [creating, setCreating] = useState(false)
  const [fatal, setFatal] = useState<string | null>(null)
  const toast = useToast()

  useEffect(() => {
    api.me().then(setMe).catch((e: unknown) => setFatal(e instanceof Error ? e.message : String(e)))
    api
      .listSessions()
      .then((s) => {
        setSessions(s)
        setView((v) => (v.kind === 'none' && s[0] ? { kind: 'session', id: s[0].id } : v))
      })
      .catch((e: unknown) => {
        setSessions([])
        toastError(toast, e, 'Failed to load sessions')
      })
  }, [api, toast])

  const pollApprovals = useCallback(async () => {
    try {
      const list = await api.listApprovals('requested')
      setCount(list.filter((a) => a.can_decide === true).length)
      setNotes(await api.listNotifications())
    } catch {
      /* transient; next poll retries */
    }
  }, [api])

  // Live pushes (and the unread backlog on connect); the slow poll above still reconciles
  // anything resolved elsewhere (an approval decided, expired or superseded).
  useEffect(() => {
    const ctl = new AbortController()
    void api.streamNotifications((n) => setNotes((cur) => upsertNotification(cur, n)), ctl.signal)
    return () => ctl.abort()
  }, [api])

  useEffect(() => {
    // eslint-disable-next-line react-hooks/set-state-in-effect
    void pollApprovals()
    const t = setInterval(() => void pollApprovals(), config.approvalsPollMs)
    return () => clearInterval(t)
  }, [pollApprovals])

  const create = async () => {
    setCreating(true)
    try {
      const s = await api.createSession()
      setSessions((cur) => [s, ...(cur ?? [])])
      setView({ kind: 'session', id: s.id })
    } catch (e) {
      toastError(toast, e, 'Could not create session')
    } finally {
      setCreating(false)
    }
  }

  return (
    <div className="app">
      <Header me={me} onLogout={onLogout}>
        <Notifications
          api={api}
          items={notes}
          onOpen={(t) => setView(t)}
          onRead={(ids) => setNotes((cur) => markRead(cur, ids, Date.now() / 1000))}
        />
      </Header>
      <div className="body">
        <Sidebar sessions={sessions} view={view} approvalCount={count} onSelect={setView} onCreate={() => void create()} creating={creating} />
        <main className="main">
          {fatal && <p className="inline-error pad" role="alert">Cannot reach the API: {fatal}</p>}
          {view.kind === 'session' && <ChatView key={view.id} api={api} sessionId={view.id} />}
          {view.kind === 'approvals' && (
            <ApprovalsInbox api={api} refreshKey={refreshKey} onChanged={() => { setRefreshKey((k) => k + 1); void pollApprovals() }} />
          )}
          {view.kind === 'standing' && <StandingPage api={api} />}
          {view.kind === 'none' && <p className="muted pad">{sessions === null ? 'Loading…' : 'Create a session to get started.'}</p>}
        </main>
      </div>
    </div>
  )
}

export default function App() {
  const auth = useAuthApi()
  const api = useMemo<Api>(() => (config.mock ? new MockApi() : new HttpApi(auth)), [auth])
  return (
    <ToastProvider>
      <Shell api={api} onLogout={auth.logout} />
    </ToastProvider>
  )
}
