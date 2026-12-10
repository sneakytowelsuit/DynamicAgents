import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { MockApi } from '../api/mock'
import type { Notification } from '../api/types'
import { ToastProvider } from './Toasts'
import { Notifications, describe as text } from './Notifications'

const base: Notification = {
  id: 'n1', type: 'reminder', data: {}, created_at: 1, read_at: null, resolved_at: null,
  session_id: null, approval_id: 'a1', skill: 'deploy-prod', gate: 'g', summary: 'Wants to deploy.', remind_at: 100,
}
const html = (el: React.ReactElement) => renderToStaticMarkup(el)

describe('notifications bell', () => {
  const api = new MockApi()
  const bell = (items: Notification[]) =>
    html(
      <ToastProvider>
        <Notifications api={api} items={items} onOpen={() => {}} onRead={() => {}} />
      </ToastProvider>,
    )
  it('counts only unread notifications', () => {
    const out = bell([base, { ...base, id: 'n2', read_at: 5 }, { ...base, id: 'n3', type: 'waiting_for_user' }])
    expect(out).toContain('Notifications (2 unread)')
    expect(out).toContain('<span class="badge count">2</span>')
  })
  it('shows no badge when everything is read', () => {
    const out = bell([{ ...base, read_at: 5 }])
    expect(out).toContain('Notifications (0 unread)')
    expect(out).not.toContain('badge count')
  })
})

describe('notification text', () => {
  it('renders a reminder with its summary', () => {
    const out = html(<div>{text(base)}</div>)
    expect(out).toContain('Time to decide')
    expect(out).toContain('deploy-prod')
    expect(out).toContain('Wants to deploy.')
  })
  it('renders a waiting session with the tools it is waiting to run', () => {
    const out = html(
      <div>
        {text({ ...base, type: 'waiting_for_user', session_id: 's1', data: { calls: ['mcp__tickets__whoami'], title: 'Q4 report' } })}
      </div>,
    )
    expect(out).toContain('Session needs you')
    expect(out).toContain('Q4 report')
    expect(out).toContain('mcp__tickets__whoami')
  })
  it('renders a held skill update with source, skill and the diff', () => {
    const out = html(
      <div>
        {text({
          ...base,
          type: 'skill_update',
          data: { source: 'mcp:skills', skill: 'text-stats', summary: 'adds script scripts/w.py', from_digest: null, to_digest: 'abc123def456' },
        })}
      </div>,
    )
    expect(out).toContain('Skill update held for review')
    expect(out).toContain('mcp:skills/text-stats')
    expect(out).toContain('adds script scripts/w.py')
    expect(out).toContain('abc123def456')
  })
})
