import { describeError } from '../api/types'
import { createContext, useCallback, useContext, useState, type ReactNode } from 'react'

interface Toast { id: number; text: string; detail?: string; kind: 'error' | 'info' }
/** `detail` is the second line (an RFC 9457 problem's detail); `text` is its title. */
type Push = (text: string, kind?: Toast['kind'], detail?: string) => void
const Ctx = createContext<Push>(() => {})
export const useToast = () => useContext(Ctx)

/** Toast an error: a ProblemError shows its title + detail. */
export function toastError(toast: Push, e: unknown, fallback: string) {
  const { title, detail } = describeError(e, fallback)
  toast(title, 'error', detail)
}

export function ToastProvider({ children }: { children: ReactNode }) {
  const [toasts, setToasts] = useState<Toast[]>([])
  const push = useCallback((text: string, kind: Toast['kind'] = 'info', detail?: string) => {
    const id = Date.now() + Math.random()
    setToasts((t) => [...t, { id, text, kind, detail }])
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 5000)
  }, [])
  return (
    <Ctx.Provider value={push}>
      {children}
      <div className="toasts" role="status" aria-live="polite">
        {toasts.map((t) => (
          <div key={t.id} className={`toast ${t.kind}`}>
            <strong>{t.text}</strong>
            {t.detail && <div className="toast-detail">{t.detail}</div>}
          </div>
        ))}
      </div>
    </Ctx.Provider>
  )
}
