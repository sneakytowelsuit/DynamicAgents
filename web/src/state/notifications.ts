import type { Notification } from '../api/types'

/** Insert or replace by id (a push can repeat the backlog); resolved ones leave the list. */
export function upsertNotification(list: Notification[], n: Notification): Notification[] {
  const rest = list.filter((x) => x.id !== n.id)
  if (n.resolved_at !== null) return rest
  const prev = list.find((x) => x.id === n.id)
  // a stale replay must not un-read something the user already marked read
  const merged = prev && prev.read_at !== null && n.read_at === null ? { ...n, read_at: prev.read_at } : n
  return prev ? list.map((x) => (x.id === n.id ? merged : x)) : [...list, merged]
}

export const unreadOf = (list: Notification[]) => list.filter((n) => n.read_at === null)

/** Optimistic local mark-read (all when `ids` is undefined). */
export function markRead(list: Notification[], ids: string[] | undefined, at: number): Notification[] {
  const want = ids ? new Set(ids) : null
  return list.map((n) => (n.read_at === null && (want === null || want.has(n.id)) ? { ...n, read_at: at } : n))
}

/** Where a notification leads. */
export type Target = { kind: 'approvals' } | { kind: 'session'; id: string }

export function targetOf(n: Notification): Target {
  if (n.type === 'waiting_for_user' && n.session_id) return { kind: 'session', id: n.session_id }
  return { kind: 'approvals' }
}
